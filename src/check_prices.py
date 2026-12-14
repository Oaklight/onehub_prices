"""
Price diff checker: fetches official pricing pages and diffs against local YAML files.

Pruning policy
--------------
- Official site no longer lists a model => **prune it from YAML** (delete the
  entry).  Do NOT move it to a ``deprecated`` section.  The git history is the
  archive; keeping stale entries bloats the file and hides real diffs.
- For providers whose official site is an SPA / not directly crawlable
  (e.g. Baidu, Tencent, Xiaomi, StepFun, Doubao-Seed, Moonshot, Mistral when
  the llms.txt pricing link is down), use the OpenRouter fallback
  (``get_openrouter_fallback.fetch_or_pricing_for_provider``).  Entries sourced
  from OR carry ``source=openrouter`` and, for RMB-native providers, a
  currency note.  Treat OR prices as advisory -- confirm against the provider
  console before updating YAML, because OR may lag or blend regional prices.
- OR fallback rule: if the official page *is* crawlable, the official price
  wins; OR is only a fallback when there is no ``pricing_md`` URL.

See Also:
    src/get_openrouter_fallback.py -- OR fetcher and PROVIDER_INFO table.
    llm_readable_pricing_urls.yaml -- per-provider crawl source of truth.
"""

import fnmatch
import os
import re
import sys

from _vendor import httpclient
from _vendor import yaml

# Optional OR fallback (imported lazily in check_or_fallback)

# Resolve project root relative to this script
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)

URLS_FILE = os.path.join(PROJECT_ROOT, "llm_readable_pricing_urls.yaml")
MANUAL_PRICES_DIR = os.path.join(PROJECT_ROOT, "manual_prices")

# Mapping from llm_readable_pricing_urls.yaml provider key to YAML filename
PROVIDER_YAML_MAP = {
    "OpenAI": "OpenAI.yaml",
    "Anthropic": "Anthropic.yaml",
    "Qwen": "Qwen.yaml",
    "MiniMax": "MiniMax.yaml",
    "xAI": "xAI.yaml",
    "Zhipu (智谱)": "Zhipu.yaml",
}

# Mapping from llm_readable_pricing_urls.yaml provider key to parser function name
PROVIDER_PARSER_MAP = {
    "OpenAI": "parse_openai",
    "Anthropic": "parse_anthropic",
    "xAI": "parse_xai",
    "Qwen": "parse_qwen",
    "MiniMax": "parse_minimax",
    "Zhipu (智谱)": "parse_zhipu",
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}


# ---------------------------------------------------------------------------
# Fetcher
# ---------------------------------------------------------------------------


def load_provider_urls():
    """Load provider pricing URLs from llm_readable_pricing_urls.yaml."""
    with open(URLS_FILE, "r", encoding="utf-8") as f:
        data = yaml.load(f.read())
    return data.get("providers", {})


def fetch_pricing_md(url):
    """Fetch markdown content from a pricing URL."""
    resp = httpclient.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.text


# ---------------------------------------------------------------------------
# Parsers — each returns list of dicts with unified schema:
#   { "model": str, "input": str|None, "output": str|None,
#     "cached_tokens": str|None, ... extra fields }
# Price strings use the format "X usd / M" or "0" or None (not listed).
# ---------------------------------------------------------------------------


def _extract_bracket_content(text, start_pos):
    """Extract content between balanced brackets starting at start_pos.

    Args:
        text: source text
        start_pos: position of the opening bracket '['

    Returns:
        The content between the outermost brackets, or None if unbalanced.
    """
    if text[start_pos] != "[":
        return None
    depth = 0
    for i in range(start_pos, len(text)):
        if text[i] == "[":
            depth += 1
        elif text[i] == "]":
            depth -= 1
            if depth == 0:
                return text[start_pos + 1 : i]
    return None


def _fmt_price(value, unit="usd / M"):
    """Format a numeric price value into a price string."""
    if value is None or value == "" or value == "-":
        return None
    if isinstance(value, str):
        if value.lower() == "free":
            return "0"
        return None
    if value == 0:
        return "0"
    # Remove trailing zeros for clean display
    s = f"{value:g}"
    return f"{s} {unit}"


def _parse_price_cell(cell):
    """Parse a price cell like '$5.00' or '$2.00 ' or '-' into float or None."""
    cell = cell.strip()
    if not cell or cell == "-":
        return None
    # Remove $ and any trailing annotation like superscript
    cell = re.sub(r"<[^>]+>", "", cell)  # strip HTML tags like <sup>
    m = re.search(r"\$?([\d.]+)", cell)
    if m:
        return float(m.group(1))
    return None


def parse_openai(md_text):
    """Parse OpenAI pricing.md markdown tables into unified price list.

    The current pricing.md uses standard markdown tables (not JSX).
    We extract the 'Standard pricing data' section's first table(s).
    Long-context columns are ignored; we use short-context input/output/cached.
    """
    results = []
    # Isolate the Standard pricing section (before Fast/Ultrafast/Batch)
    std_start = md_text.find("Standard pricing data")
    if std_start == -1:
        std_start = md_text.find("### Standard")
    fast_start = md_text.find("### Fast", std_start + 1) if std_start != -1 else -1
    section = md_text[std_start:fast_start] if fast_start != -1 else md_text[std_start:] if std_start != -1 else md_text

    seen = set()
    for line in section.split("\n"):
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.split("|")]
        cells = [c for c in cells if c]
        if not cells:
            continue
        # Skip header/separator
        if cells[0].lower() == "model" or cells[0].startswith("---"):
            continue
        model_raw = cells[0]
        # Clean model name: remove parenthetical suffix like " (<272K context length)"
        model_name = re.sub(r"\s*\([^)]*\)\s*$", "", model_raw).strip()
        if not model_name or model_name in seen:
            continue
        # Determine column layout:
        # Wide table: Model | Short input | Short output | Short cached | ... (11 cols)
        # Narrow table: Model | Input | Output | Cached input (4 cols)
        if len(cells) >= 4:
            if len(cells) >= 11:
                # Wide: input=cells[1], output=cells[2], cached=cells[3]
                inp_v = _parse_price_cell(cells[1])
                out_v = _parse_price_cell(cells[2])
                cached_v = _parse_price_cell(cells[3])
            else:
                inp_v = _parse_price_cell(cells[1])
                out_v = _parse_price_cell(cells[2])
                cached_v = _parse_price_cell(cells[3]) if len(cells) > 3 else None

            entry = {
                "model": model_name,
                "input": _fmt_price(inp_v) if inp_v is not None else None,
                "output": _fmt_price(out_v) if out_v is not None else None,
            }
            if cached_v is not None:
                entry["cached_tokens"] = _fmt_price(cached_v)
            # Only keep if at least input/output present
            if entry["input"] or entry["output"]:
                results.append(entry)
                seen.add(model_name)

    return results


def parse_anthropic(md_text):
    """Parse Anthropic pricing.md markdown table into unified price list.

    Expected table format:
    | Model | Base input tokens | 5m Cache Writes | 1h Cache Writes | Cache Hits & Refreshes | Output Tokens |
    | Claude Opus 4.6 | $5 / MTok | ... | ... | $0.50 / MTok | $25 / MTok |
    """
    results = []

    name_to_id = {
        "Claude Fable 5.2": "claude-fable-5-2",
        "Claude Mythos 5.2": "claude-mythos-5-2",
        "Claude Fable 5.1": "claude-fable-5-1",
        "Claude Mythos 5.1": "claude-mythos-5-1",
        "Claude Fable 5": "claude-fable-5",
        "Claude Mythos 5": "claude-mythos-5",
        "Claude Sonnet 5.5": "claude-sonnet-5-5",
        "Claude Opus 5.5": "claude-opus-5-5",
        "Claude Opus 5": "claude-opus-5",
        "Claude Opus 4.8": "claude-opus-4-8",
        "Claude Opus 4.7": "claude-opus-4-7",
        "Claude Opus 4.6": "claude-opus-4-6",
        "Claude Opus 4.5": "claude-opus-4-5",
        "Claude Opus 4.1": "claude-opus-4-1",
        "Claude Opus 4": "claude-opus-4",
        "Claude Sonnet 5": "claude-sonnet-5",
        "Claude Sonnet 4.6": "claude-sonnet-4-6",
        "Claude Sonnet 4.5": "claude-sonnet-4-5",
        "Claude Sonnet 4": "claude-sonnet-4",
        "Claude Sonnet 3.7": "claude-3-7-sonnet",
        "Claude Sonnet 3.5 v2": "claude-3-5-sonnet-v2",
        "Claude Sonnet 3.5": "claude-3-5-sonnet",
        "Claude Haiku 5.5": "claude-haiku-5-5",
        "Claude Haiku 4.5": "claude-haiku-4-5",
        "Claude Haiku 3.5": "claude-3-5-haiku",
        "Claude Opus 3": "claude-3-opus",
        "Claude Haiku 3": "claude-3-haiku",
    }

    # Find the main pricing table (stop before Cloud platform pricing)
    lines = md_text.split("\n")
    in_table = False
    seen_ids = set()
    for line in lines:
        # Stop at next major section after model pricing
        if line.startswith("## Cloud platform"):
            break
        line_stripped = line.strip()
        if not line_stripped.startswith("|"):
            if in_table and line_stripped and not line_stripped.startswith("*") and not line_stripped.startswith("<"):
                # Allow footnote lines between tables, but skip them
                pass
            continue
        cells = [c.strip() for c in line_stripped.split("|")]
        cells = [c for c in cells if c]

        if "Model" in cells[0] or cells[0].startswith("---"):
            in_table = True
            continue
        if not in_table:
            continue

        if len(cells) < 6:
            continue

        model_display = cells[0]
        base_input = cells[1]
        cache_hits = cells[4]
        output = cells[5]

        paren_idx = model_display.find(" (")
        model_clean = (
            model_display[:paren_idx].strip()
            if paren_idx != -1
            else model_display.strip()
        )

        model_id = name_to_id.get(model_clean)
        if not model_id:
            continue
        if model_id in seen_ids:
            # Haiku 5.5 appears twice (two prompt-length tiers); keep first (standard)
            continue
        seen_ids.add(model_id)

        entry = {
            "model": model_id,
            "input": _parse_anthropic_price(base_input),
            "output": _parse_anthropic_price(output),
        }
        cached = _parse_anthropic_price(cache_hits)
        if cached is not None:
            entry["cached_tokens"] = cached

        results.append(entry)

    return results


def _parse_anthropic_price(price_str):
    """Parse Anthropic price string like '$5 / MTok' into 'X usd / M'."""
    price_str = re.sub(r"<[^>]+>", "", price_str).strip()
    if not price_str or price_str == "-":
        return None
    m = re.match(r"\$?([\d.]+)\s*/\s*MTok", price_str)
    if m:
        val = float(m.group(1))
        return _fmt_price(val)
    return None


def parse_xai(md_text):
    """Parse xAI pricing.md Text API Pricing table.

    Uses the short-context tier (< 200k prompt tokens) for standard pricing.
    Long-context rows (> 200k) are skipped/deduped.
    """
    results = []
    # Isolate Text API Pricing section
    start = md_text.find("### Text API Pricing")
    end = md_text.find("### Image", start + 1) if start != -1 else -1
    section = md_text[start:end] if end != -1 else md_text[start:] if start != -1 else md_text

    seen = set()
    for line in section.split("\n"):
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.split("|")]
        cells = [c for c in cells if c]
        if not cells or cells[0] == "Model" or cells[0].startswith("---"):
            continue
        if len(cells) < 5:
            continue
        model_raw = cells[0]
        # Skip long-context rows (dedup: keep short-context only)
        if "\u2265" in model_raw or ">= 200k" in model_raw or "≥" in model_raw:
            continue
        # Model name is before parenthetical tier
        paren = model_raw.find(" (")
        model_name = model_raw[:paren].strip() if paren != -1 else model_raw.strip()
        if not model_name or model_name in seen:
            continue

        inp_v = _parse_price_cell(cells[2]) if len(cells) > 2 else None
        cached_v = _parse_price_cell(cells[3]) if len(cells) > 3 else None
        out_v = _parse_price_cell(cells[4]) if len(cells) > 4 else None

        entry = {
            "model": model_name,
            "input": _fmt_price(inp_v) if inp_v is not None else None,
            "output": _fmt_price(out_v) if out_v is not None else None,
        }
        if cached_v is not None:
            entry["cached_tokens"] = _fmt_price(cached_v)
        if entry["input"] or entry["output"]:
            results.append(entry)
            seen.add(model_name)

    return results



def parse_qwen(md_text):
    """Parse Qwen (Alibaba Bailian) HTML pricing tables.

    The page uses HTML tables inside markdown with tiered pricing.
    Takes the cheapest tier (first row) per model. Prices in RMB.
    Only parses the Qwen LLM section before third-party models.
    """
    results = []
    seen = set()

    # Limit to Qwen LLM text section (before third-party)
    start = md_text.find("## 文本生成-千问")
    end = md_text.find("## 文本生成-第三方模型")
    if start != -1:
        section = md_text[start:end] if end != -1 else md_text[start:]
    else:
        section = md_text

    tables = re.findall(r"<table.*?</table>", section, re.DOTALL)

    def _clean(html):
        s = re.sub(r"<[^>]+>", " ", html)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    def _qwen_price(s):
        if not s or s in ("无", "免费", "-", "Free"):
            return None
        m = re.search(r"([\d.]+)\s*元", s)
        if m:
            return float(m.group(1))
        return None

    def _model_name(raw):
        s = _clean(raw)
        m = re.match(r"([\w.\-]+)", s)
        return m.group(1) if m else None

    for t in tables:
        ths = re.findall(r"<th[^>]*>(.*?)</th>", t, re.DOTALL)
        hdrs = [_clean(th) for th in ths]
        joined = " ".join(hdrs)
        if "模型 ID" not in joined or "输入单价" not in joined:
            continue
        # Skip international deployment-range variants
        if "服务部署范围" in joined:
            continue

        # Find column indices
        model_idx = input_idx = output_idx = -1
        for hi, h in enumerate(hdrs):
            if "模型 ID" in h:
                model_idx = hi
            elif "输入单价" in h:
                input_idx = hi
            elif "输出单价" in h and "输入" not in h:
                output_idx = hi
        if model_idx == -1 or input_idx == -1 or output_idx == -1:
            continue

        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", t, re.DOTALL)
        for row in rows:
            if "<th" in row:
                continue
            tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
            if not tds:
                continue
            # Only parse full rows (tier continuation rows have fewer cells)
            if len(tds) != len(hdrs):
                continue
            name = _model_name(tds[model_idx]) if model_idx < len(tds) else None
            if not name or name in seen:
                continue
            # Skip non-qwen/tongyi/gui entries that leaked in (should not after section limit)
            if not re.match(r"^(qwen|qwq|qvq|tongyi|gui|multimodal|text-embedding|gte|qwen)[\w.\-]*$", name, re.I):
                continue

            inp = _qwen_price(_clean(tds[input_idx])) if input_idx < len(tds) else None
            out = _qwen_price(_clean(tds[output_idx])) if output_idx < len(tds) else None
            if inp is None and out is None:
                continue

            entry = {
                "model": name,
                "input": _fmt_price(inp, "rmb / M") if inp is not None else None,
                "output": _fmt_price(out, "rmb / M") if out is not None else None,
            }
            if entry["input"] or entry["output"]:
                results.append(entry)
                seen.add(name)

    return results


def parse_minimax(md_text):
    """Parse MiniMax pricing: LLM pipe table in ## 语言模型 section. Prices in RMB."""
    results = []
    seen = set()

    # Only LLM section
    start = md_text.find("## 语言模型")
    end = md_text.find("## 视频", start + 1) if start != -1 else -1
    section = md_text[start:end] if start != -1 and end != -1 else md_text

    for line in section.split("\n"):
        stripped = line.strip()
        # Skip blockquote-nested (history accordion)
        if line.lstrip().startswith(">"):
            continue
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.split("|")]
        cells = [c for c in cells if c]
        if not cells or "模型" in cells[0] or cells[0].startswith("---"):
            continue
        if len(cells) < 3:
            continue
        model = re.sub(r"\*+", "", cells[0]).strip()
        if not model or model in seen:
            continue

        def _rmb_price(s):
            s = re.sub(r"~~[^~]+~~\s*", "", s).strip()
            m = re.search(r"([\d.]+)", s)
            return float(m.group(1)) if m else None

        inp = _rmb_price(cells[1]) if len(cells) > 1 else None
        out = _rmb_price(cells[2]) if len(cells) > 2 else None
        cache = _rmb_price(cells[3]) if len(cells) > 3 else None

        entry = {
            "model": model,
            "input": _fmt_price(inp, "rmb / M") if inp is not None else None,
            "output": _fmt_price(out, "rmb / M") if out is not None else None,
        }
        if cache is not None:
            entry["cached_tokens"] = _fmt_price(cache, "rmb / M")
        if entry["input"] or entry["output"]:
            results.append(entry)
            seen.add(model)

    return results


def parse_zhipu(md_text):
    """Parse Zhipu (z.ai) pricing: markdown pipe tables with USD per 1M tokens."""
    results = []
    seen = set()

    def _usd_price(s):
        s = s.replace("\\", "").strip()
        if not s or s == "-" or s.lower() in ("free", "limited-time free"):
            return 0.0 if "free" in s.lower() else None
        # Extract $ value, e.g. $1.4 or $0.26
        m = re.search(r"\$?([\d.]+)", s)
        return float(m.group(1)) if m else None

    for line in md_text.split("\n"):
        # Strip blockquote prefix to handle accordion-collapsed tables
        stripped = re.sub(r"^\s*>\s*", "", line).strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.split("|")]
        cells = [c for c in cells if c]
        if not cells or cells[0] in ("Model", "Tool", "Agent") or cells[0].startswith("---"):
            continue
        # Token-model tables have 5 cols: Model | Input | Cached | Storage | Output
        if len(cells) < 5:
            continue
        # Heuristic: token tables contain $ in price cols
        if "$" not in cells[1] and "$" not in cells[4]:
            continue
        # Skip vision that has no cash value check - but include if it has $ pricing
        model = re.sub(r"\*+", "", cells[0]).strip()
        if not model or model in seen:
            continue

        inp = _usd_price(cells[1])
        cache = _usd_price(cells[2])
        out = _usd_price(cells[4])

        entry = {
            "model": model,
            "input": _fmt_price(inp) if inp is not None else None,
            "output": _fmt_price(out) if out is not None else None,
        }
        if cache is not None and cache != 0:
            entry["cached_tokens"] = _fmt_price(cache)
        elif cache == 0:
            entry["cached_tokens"] = "0"
        if entry["input"] or entry["output"]:
            results.append(entry)
            seen.add(model)

    return results


# ---------------------------------------------------------------------------
# YAML Loader + Alias Resolver# ---------------------------------------------------------------------------
# YAML Loader + Alias Resolver
# ---------------------------------------------------------------------------


def load_yaml_prices(provider_yaml_file):
    """Load pricing data from a single provider YAML file.

    Returns:
        dict: { model_name: { "input": str, "output": str, "aliases": list, "extra_ratios": dict } }
    """
    file_path = os.path.join(MANUAL_PRICES_DIR, provider_yaml_file)
    with open(file_path, "r", encoding="utf-8") as f:
        data = yaml.load(f.read())

    if not data or "models" not in data:
        return {}

    # Get the first (and usually only) provider key
    for provider_name, models in data["models"].items():
        if models:
            return models
    return {}


def build_alias_index(yaml_models):
    """Build a mapping from all known names (including aliases) to canonical model name.

    Returns:
        tuple: (name_to_canonical dict, wildcard_patterns list of (pattern, canonical))
    """
    name_to_canonical = {}
    wildcard_patterns = []

    for model_name, model_info in yaml_models.items():
        if model_info is None:
            continue
        name_to_canonical[model_name] = model_name
        name_to_canonical[model_name.lower()] = model_name

        aliases = model_info.get("aliases", [])
        if isinstance(aliases, str):
            aliases = [a.strip() for a in aliases.split(",")]

        for alias in aliases:
            alias = alias.strip()
            if "*" in alias:
                wildcard_patterns.append((alias, model_name))
                # Also add lowercase variant for case-insensitive matching
                wildcard_patterns.append((alias.lower(), model_name))
            else:
                name_to_canonical[alias] = model_name
                name_to_canonical[alias.lower()] = model_name

    return name_to_canonical, wildcard_patterns


def resolve_model_name(name, name_to_canonical, wildcard_patterns):
    """Resolve an official model name to the canonical YAML model name."""
    if name in name_to_canonical:
        return name_to_canonical[name]
    if name.lower() in name_to_canonical:
        return name_to_canonical[name.lower()]

    # Try wildcard matching (case-insensitive)
    for pattern, canonical in wildcard_patterns:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(name.lower(), pattern.lower()):
            return canonical

    return None


# ---------------------------------------------------------------------------
# Price comparison
# ---------------------------------------------------------------------------


def normalize_price(price_str):
    """Normalize a price string for comparison.

    Returns (float_value, currency) or None if not parseable.
    Normalizes M/K to per-million basis: X/K == X*1000/M.
    """
    if price_str is None:
        return None
    price_str = str(price_str).strip()
    if price_str == "0":
        return (0.0, "")

    m = re.match(r"^([\d.]+)\s*(.*)$", price_str.strip())
    if m:
        val = float(m.group(1))
        unit = m.group(2).strip().lower()
        # Normalize /K to /M (multiply by 1000)
        if "/k" in unit or "/ k" in unit:
            val = val * 1000
            unit = unit.replace("/k", "/m").replace("/ k", "/ m")
        currency = "rmb" if "rmb" in unit else ("usd" if "usd" in unit else unit)
        return (val, currency)
    return None


def prices_equal(a, b):
    """Compare two price strings for equality."""
    na = normalize_price(a)
    nb = normalize_price(b)

    if na is None and nb is None:
        return True
    if na is None or nb is None:
        return False

    # Compare numeric values with small tolerance
    return abs(na[0] - nb[0]) < 0.0001


def get_yaml_price_str(model_info, field):
    """Extract a price string from YAML model info for a given field.

    For top-level fields (input, output): return the value directly.
    For extra_ratios fields (cached_tokens, etc.): find in extra_ratios list.
    """
    if model_info is None:
        return None

    if field in ("input", "output"):
        val = model_info.get(field)
        if val is None:
            return None
        return str(val)

    # Look in extra_ratios
    extra_ratios = model_info.get("extra_ratios", [])
    if not extra_ratios:
        return None
    for item in extra_ratios:
        if isinstance(item, dict) and field in item:
            return str(item[field])
    return None


# ---------------------------------------------------------------------------
# Diff Engine
# ---------------------------------------------------------------------------


def diff_prices(official_prices, yaml_models):
    """Compare official prices against YAML data.

    Args:
        official_prices: list of dicts from parser
        yaml_models: dict from YAML loader

    Returns:
        dict with keys: matched, price_changed, new_models, yaml_only
    """
    name_to_canonical, wildcard_patterns = build_alias_index(yaml_models)

    matched = []
    price_changed = []
    new_models = []
    seen_canonical = set()

    for entry in official_prices:
        official_model = entry["model"]
        canonical = resolve_model_name(
            official_model, name_to_canonical, wildcard_patterns
        )

        if canonical is None:
            new_models.append(entry)
            continue

        seen_canonical.add(canonical)
        yaml_info = yaml_models.get(canonical)

        # Compare each price field
        diffs = []
        for field in ("input", "output", "cached_tokens"):
            official_val = entry.get(field)
            yaml_val = get_yaml_price_str(yaml_info, field)

            if official_val is None:
                continue

            if not prices_equal(official_val, yaml_val):
                diffs.append(
                    {
                        "field": field,
                        "official": official_val,
                        "yaml": yaml_val,
                    }
                )

        if diffs:
            price_changed.append(
                {
                    "official_name": official_model,
                    "canonical_name": canonical,
                    "diffs": diffs,
                }
            )
        else:
            matched.append(
                {"official_name": official_model, "canonical_name": canonical}
            )

    # Find YAML-only models (not seen in official data)
    yaml_only = []
    for model_name in yaml_models:
        if model_name not in seen_canonical:
            yaml_only.append(model_name)

    return {
        "matched": matched,
        "price_changed": price_changed,
        "new_models": new_models,
        "yaml_only": yaml_only,
    }


# ---------------------------------------------------------------------------
# Report Formatter
# ---------------------------------------------------------------------------


def print_report(provider_name, diff_result):
    """Print a formatted diff report for a provider."""
    matched = diff_result["matched"]
    changed = diff_result["price_changed"]
    new = diff_result["new_models"]
    yaml_only = diff_result["yaml_only"]

    print(f"\n{'=' * 60}")
    print(f"  {provider_name} Price Diff Report")
    print(f"{'=' * 60}")

    # Summary
    print(
        f"\n  MATCH: {len(matched)}  |  CHANGED: {len(changed)}  "
        f"|  NEW: {len(new)}  |  YAML_ONLY: {len(yaml_only)}"
    )

    # Price changes
    if changed:
        print(f"\n--- PRICE_CHANGED ({len(changed)}) ---")
        for item in changed:
            print(
                f"\n  {item['official_name']}"
                + (
                    f" -> {item['canonical_name']}"
                    if item["official_name"] != item["canonical_name"]
                    else ""
                )
            )
            for d in item["diffs"]:
                print(
                    f"    {d['field']:20s}  official: {d['official']!s:20s}  "
                    f"yaml: {d['yaml']!s}"
                )

    # New models
    if new:
        print(f"\n--- NEW_MODEL ({len(new)}) ---")
        for item in new:
            parts = [f"  {item['model']}:"]
            if item.get("input"):
                parts.append(f"input={item['input']}")
            if item.get("output"):
                parts.append(f"output={item['output']}")
            if item.get("cached_tokens"):
                parts.append(f"cached={item['cached_tokens']}")
            print("  ".join(parts))

    # YAML-only models
    if yaml_only:
        print(f"\n--- YAML_ONLY ({len(yaml_only)}) ---")
        print("  (Models in YAML but not found in official pricing page)")
        for name in yaml_only:
            print(f"  {name}")

    print()


# ---------------------------------------------------------------------------
# OpenRouter fallback helper
# ---------------------------------------------------------------------------


def check_or_fallback(provider_name: str, or_namespace: str):
    """Compare OR models for *or_namespace* against local YAML for *provider_name*.

    This is the fallback path for providers whose official site is an SPA or
    otherwise not crawlable (no ``pricing_md`` in llm_readable_pricing_urls.yaml).

    Args:
        provider_name: YAML channel key, e.g. ``"Baidu"``, ``"Mistral"``.
            Must exist in ``manual_prices/<name>.yaml``.
        or_namespace: OR namespace prefix, e.g. ``"baidu"``, ``"mistralai"``,
            ``"tencent"``, ``"xiaomi"``, ``"stepfun"``.

    Returns:
        diff dict (same shape as :func:`diff_prices`) or None on error.

    Side effect:
        Prints a report via :func:`print_report` with an ``[OR fallback]``
        prefix so the source is obvious in CI logs.

    Example::

        result = check_or_fallback("Baidu", "baidu")
        # result["yaml_only"] are stale models to prune
        # result["new_models"] are models OR lists that YAML is missing
    """
    try:
        from get_openrouter_fallback import fetch_or_pricing_for_provider
    except ImportError as e:
        print(f"[OR fallback] import failed: {e}")
        return None

    yaml_file = f"{provider_name}.yaml"
    yaml_path = os.path.join(MANUAL_PRICES_DIR, yaml_file)
    if not os.path.exists(yaml_path):
        print(f"[OR fallback] YAML not found: {yaml_file}")
        return None

    print(f"[OR fallback] {provider_name} <- OR namespace '{or_namespace}'")
    try:
        or_prices = fetch_or_pricing_for_provider(or_namespace)
    except Exception as e:
        print(f"[OR fallback] fetch failed for {or_namespace}: {e}")
        return None

    if not or_prices:
        print(f"[OR fallback] OR returned 0 models for {or_namespace}")
        return None

    print(f"[OR fallback] OR: {len(or_prices)} models for {or_namespace}")
    yaml_models = load_yaml_prices(yaml_file)
    print(f"[OR fallback] YAML: {len(yaml_models)} models in {yaml_file}")

    # Note currency caveat for RMB providers
    rmb_entries = [e for e in or_prices if e.get("native_currency") == "rmb"]
    if rmb_entries:
        print(
            f"[OR fallback] NOTE: {len(rmb_entries)} model(s) are RMB-native; "
            "OR quotes in USD (FX caveat, verify against console)."
        )
    tiered = [e for e in or_prices if e.get("tiered")]
    if tiered:
        print(f"[OR fallback] NOTE: {len(tiered)} model(s) have tiered overrides (using base price).")

    result = diff_prices(or_prices, yaml_models)
    # Annotate result with provenance
    result["source"] = "openrouter"
    result["or_namespace"] = or_namespace
    print_report(f"{provider_name} [OR fallback: {or_namespace}]", result)
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def check_provider(provider_key, provider_info):
    """Run price check for a single provider."""
    pricing_url = provider_info.get("pricing_md")
    if not pricing_url:
        print(f"[SKIP] {provider_key}: no pricing_md URL")
        return None

    # Get parser
    parser_name = PROVIDER_PARSER_MAP.get(provider_key)
    if not parser_name:
        print(f"[SKIP] {provider_key}: no parser implemented")
        return None

    parser_fn = globals().get(parser_name)
    if not parser_fn:
        print(f"[SKIP] {provider_key}: parser function {parser_name} not found")
        return None

    # Get YAML file
    yaml_file = PROVIDER_YAML_MAP.get(provider_key)
    if not yaml_file:
        print(f"[SKIP] {provider_key}: no YAML file mapping")
        return None

    yaml_path = os.path.join(MANUAL_PRICES_DIR, yaml_file)
    if not os.path.exists(yaml_path):
        print(f"[SKIP] {provider_key}: YAML file {yaml_file} not found")
        return None

    # Fetch official prices
    print(f"[FETCH] {provider_key}: {pricing_url}")
    try:
        md_text = fetch_pricing_md(pricing_url)
    except httpclient.HttpClientError as e:
        print(f"[ERROR] {provider_key}: failed to fetch pricing page: {e}")
        return None

    # Parse official prices
    official_prices = parser_fn(md_text)
    if not official_prices:
        print(f"[WARN] {provider_key}: parser returned no results")
        return None

    print(
        f"[PARSE] {provider_key}: {len(official_prices)} models parsed from official page"
    )

    # Load YAML prices
    yaml_models = load_yaml_prices(yaml_file)
    print(f"[YAML]  {provider_key}: {len(yaml_models)} models in YAML")

    # Diff
    result = diff_prices(official_prices, yaml_models)
    print_report(provider_key, result)
    return result


def main():
    provider_urls = load_provider_urls()

    # Determine which providers to check
    if len(sys.argv) > 1:
        requested = sys.argv[1:]
        # Match by key or partial key
        providers_to_check = {}
        for req in requested:
            for key, info in provider_urls.items():
                if req.lower() in key.lower():
                    providers_to_check[key] = info
                    break
            else:
                print(f"[WARN] Provider not found: {req}")
    else:
        providers_to_check = {
            k: v
            for k, v in provider_urls.items()
            if v.get("pricing_md") and k in PROVIDER_PARSER_MAP
        }

    if not providers_to_check:
        print("No providers to check.")
        return

    has_price_changes = False
    for provider_key, provider_info in providers_to_check.items():
        result = check_provider(provider_key, provider_info)
        if result and result["price_changed"]:
            has_price_changes = True

    # Exit 1 only for actual price discrepancies, not for new/missing models
    sys.exit(1 if has_price_changes else 0)


if __name__ == "__main__":
    main()
