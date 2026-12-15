"""OpenRouter fallback fetcher for providers without direct crawl coverage.

Uses https://openrouter.ai/api/v1/models as the data source.  Each model on
OR is namespaced as ``<provider>/<model>`` (e.g. ``baidu/ernie-4.5-turbo``).
Pricing is per-token in USD; we convert to the internal ``X usd / M`` format
using SCALE_FACTOR_USD so that check_prices can compare it against YAML.

Tiered pricing
--------------
Some models publish ``pricing.overrides`` with higher per-token rates above a
``min_prompt_tokens`` threshold.  We always use the *base* price (lowest
tier, i.e. the top-level ``prompt``/``completion`` fields) and annotate the
entry with ``tiered: True`` + ``note`` so a reviewer can decide whether a
higher tier should be budgeted.

RMB providers
-------------
OR always quotes in USD even for Chinese providers (Baidu, Tencent, etc.).
The returned entries carry ``currency: "usd"`` and a ``source`` field so
downstream code knows the price is an OR-derived USD figure, not an official
RMB quote.

Usage::

    from get_openrouter_fallback import fetch_or_pricing_for_provider
    entries = fetch_or_pricing_for_provider("baidu")
    # entries[0] -> {"model": "ernie-4.5-turbo", "input": "0.56 usd / M", ...}

    # With channel_type for downstream JSON generation:
    entries = fetch_or_pricing_for_provider("baidu", channel_type=15)

    # Raw price JSON (onehub internal format):
    entries = fetch_or_pricing_for_provider("mistralai", channel_type=30)
"""

from __future__ import annotations

import json

try:
    from _vendor import httpclient
    from utils import SCALE_FACTOR_USD, round_to_five
except ImportError:
    from src._vendor import httpclient
    from src.utils import SCALE_FACTOR_USD, round_to_five

OR_MODELS_URL = "https://openrouter.ai/api/v1/models"

# OR namespace -> (YAML channel name, ownedby channel_type, currency)
# currency is informational; OR always quotes USD but we note the provider's
# native currency so reviewers can reason about FX.
PROVIDER_INFO: dict[str, dict] = {
    "baidu": {"channel": "Baidu", "channel_type": 15, "native_currency": "rmb"},
    "tencent": {"channel": "Tencent", "channel_type": 23, "native_currency": "rmb"},
    "hunyuan": {"channel": "Tencent", "channel_type": 23, "native_currency": "rmb"},
    "mistralai": {"channel": "Mistral", "channel_type": 30, "native_currency": "usd"},
    "xiaomi": {"channel": "Xiaomi MiMo", "channel_type": 1015, "native_currency": "rmb"},
    "stepfun": {"channel": "StepFun", "channel_type": 1005, "native_currency": "rmb"},
    "bytedance": {"channel": "Doubao-Seed", "channel_type": 1002, "native_currency": "rmb"},
    "bytedance-seed": {"channel": "Doubao-Seed", "channel_type": 1002, "native_currency": "rmb"},
    "moonshotai": {"channel": "Moonshot", "channel_type": 29, "native_currency": "rmb"},
    "minimax": {"channel": "MiniMax", "channel_type": 27, "native_currency": "rmb"},
    "qwen": {"channel": "Qwen", "channel_type": 17, "native_currency": "rmb"},
    "deepseek": {"channel": "Deepseek", "channel_type": 28, "native_currency": "rmb"},
    "inclusionai": {"channel": "InclusionAI", "channel_type": 1016, "native_currency": "rmb"},
}


def _fmt_usd_per_m(per_token_usd: float) -> str | None:
    """Convert OR per-token USD price to ``'X usd / M'`` display string."""
    if per_token_usd is None:
        return None
    # OR pricing is per-token; convert to per-million display
    # Same formula as get_openrouter_prices.py: price * 1e6 / 1e6 * SCALE?
    # Actually: internal JSON uses  price_per_token * 1000 / SCALE_FACTOR_USD
    # For display we want "X usd / M" where X = per_token * 1e6
    val = per_token_usd * 1_000_000
    if val == 0:
        return "0"
    s = f"{val:g}"
    return f"{s} usd / M"


def _internal_price(per_token_usd: float) -> float:
    """Convert OR per-token USD to internal normalised price (for JSON output)."""
    return round_to_five(float(per_token_usd) * 1000 / SCALE_FACTOR_USD)


def fetch_or_models() -> list[dict]:
    """Fetch the full OR /api/v1/models list (cached per call)."""
    resp = httpclient.get(
        OR_MODELS_URL,
        headers={"Content-Type": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    body = json.loads(resp.text)
    return body["data"]


def fetch_or_pricing_for_provider(
    provider_hint: str,
    channel_type: int | None = None,
    raw: bool = False,
) -> list[dict]:
    """Fetch OR pricing for a single provider namespace.

    Args:
        provider_hint: OR namespace prefix, e.g. ``"baidu"``, ``"mistralai"``,
            ``"tencent"``.  Matching is case-insensitive and also strips any
            trailing ``/``.
        channel_type: If given, include ``type``/``channel_type``/``input``/
            ``output`` in the internal JSON shape (for merge_prices).  If
            ``None``, entries use the display shape (``input``/``output`` as
            ``"X usd / M"`` strings) suitable for ``check_prices`` diffing.
        raw: If True, return raw OR model dicts (filtered only).

    Returns:
        List of dicts, one per model.  Each entry contains:

        - ``model``: model id without namespace prefix
        - ``input`` / ``output``: price strings (display) or floats (internal)
        - ``source``: always ``"openrouter"``
        - ``or_id``: full OR model id (``<ns>/<model>``)
        - ``tiered`` / ``note``: present when overrides exist

        Tiered models use the base price and are annotated.

    Raises:
        httpclient.HttpClientError: on fetch failure.
    """
    hint = provider_hint.strip().lower().rstrip("/")
    prefix = hint + "/"

    all_models = fetch_or_models()
    matched = [m for m in all_models if m["id"].lower().startswith(prefix)]

    if raw:
        return matched

    info = PROVIDER_INFO.get(hint, {})
    use_internal = channel_type is not None
    resolved_ct = channel_type if use_internal else None

    results: list[dict] = []
    for m in matched:
        pricing = m.get("pricing") or {}
        prompt_raw = pricing.get("prompt")
        completion_raw = pricing.get("completion")
        # Skip models with no usable pricing (e.g. image-only)
        if prompt_raw is None and completion_raw is None:
            continue
        try:
            prompt_f = float(prompt_raw) if prompt_raw is not None else None
            completion_f = float(completion_raw) if completion_raw is not None else None
        except (TypeError, ValueError):
            continue

        has_overrides = bool(pricing.get("overrides"))

        if use_internal:
            # Internal JSON shape (for onehub price files)
            entry: dict = {
                "model": m["id"].split("/", 1)[1],
                "or_id": m["id"],
                "source": "openrouter",
                "type": "tokens",
                "channel_type": resolved_ct,
                "currency": "usd",
            }
            if prompt_f is not None:
                entry["input"] = _internal_price(prompt_f)
            else:
                entry["input"] = 0
            if completion_f is not None:
                entry["output"] = _internal_price(completion_f)
            else:
                entry["output"] = 0
            # Copy cached_tokens if present
            cache_read = pricing.get("input_cache_read")
            if cache_read is not None:
                try:
                    entry["cached_input"] = _internal_price(float(cache_read))
                except (TypeError, ValueError):
                    pass
        else:
            entry = {
                "model": m["id"].split("/", 1)[1],
                "or_id": m["id"],
                "source": "openrouter",
                "input": _fmt_usd_per_m(prompt_f) if prompt_f is not None else None,
                "output": _fmt_usd_per_m(completion_f) if completion_f is not None else None,
            }
            cache_read = pricing.get("input_cache_read")
            if cache_read is not None:
                try:
                    entry["cached_tokens"] = _fmt_usd_per_m(float(cache_read))
                except (TypeError, ValueError):
                    pass

        if has_overrides:
            entry["tiered"] = True
            entry["note"] = (
                f"OR lists {len(pricing['overrides'])} tiered override(s); "
                "using base price (lowest tier)"
            )

        # Annotate RMB-native providers
        native = info.get("native_currency")
        if native == "rmb":
            entry["native_currency"] = "rmb"
            entry["currency_note"] = "OR quotes in USD; official price is in RMB"

        results.append(entry)

    # Stable sort by model name
    results.sort(key=lambda x: x["model"])
    return results


if __name__ == "__main__":
    import sys

    hint = sys.argv[1] if len(sys.argv) > 1 else "baidu"
    entries = fetch_or_pricing_for_provider(hint)
    print(f"Provider namespace: {hint}  ->  {len(entries)} models")
    for e in entries[:20]:
        print(json.dumps(e, ensure_ascii=False))
    if len(entries) > 20:
        print(f"... and {len(entries) - 20} more")
