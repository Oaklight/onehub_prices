#!/bin/bash

# 定义红色文本输出函数
print_red() {
    echo -e "\033[31m$1\033[0m"
}

print_yellow() {
    echo -e "\033[33m$1\033[0m"
}

# 定义检查命令执行结果的函数
run_command() {
    local cmd="$1"
    local description="$2"

    echo "执行: $description"
    $cmd
    local exit_code=$?

    if [ $exit_code -ne 0 ]; then
        print_red "错误: $description 执行失败 (退出码: $exit_code)"
        exit $exit_code
    fi
    echo "$description 执行成功"
    echo "----------------------------------------"
}

# 与 OneAPI 实例相关的步骤视为可选（oneapi.service.oaklight.cn 已下线）。
# 失败只告警，不中断：价格 JSON 的生成与发布不依赖这些步骤。
run_optional() {
    local cmd="$1"
    local description="$2"

    echo "执行 (可选): $description"
    $cmd
    local exit_code=$?

    if [ $exit_code -ne 0 ]; then
        print_yellow "警告: $description 失败 (退出码: $exit_code)，已跳过，继续。"
    else
        echo "$description 执行成功"
    fi
    echo "----------------------------------------"
}

# 可选：刷新 ownedby 快照（远程不可用时保留本地文件）
run_optional "python src/get_ownedby.py" "获取 ownedby 价格数据"

# 可选：同步 ownedby 到 OneAPI（远程不可用时跳过）
run_optional "python src/sync_ownedby.py --source_json ownedby.json --manual_json ownedby_manual.json" "同步 ownedby 数据"

# 可选：SiliconFlow 价格（key 过期时保留旧 JSON）
run_optional "python src/get_siliconflow_prices.py" "获取 Siliconflow 价格数据"

# 必需：OpenRouter 价格（公开 API，无需 key）
run_command "python src/get_openrouter_prices.py" "获取 OpenRouter 价格数据"

# 必需：合并生成 oneapi_prices.json / onehub_only_prices.json
run_command "python src/merge_prices.py" "合并价格数据"

# 可选：同步定价到 OneAPI（远程不可用时跳过，JSON 已生成）
run_optional "python src/sync_pricing.py" "同步定价数据"

echo "所有步骤执行完成！"
