#!/bin/bash
# 小桌 - UPS 状态监控通知脚本
# 检测市电变化，输出通知信息供上游使用

STATE_FILE="$HOME/.ups_power_state"
CMD="python3 /home/xzxy/git/ups_control/ups_control.py status --json"

# 获取当前 UPS 状态
OUTPUT=$(timeout 10 $CMD 2>/dev/null)
JSON=$(echo "$OUTPUT" | sed -n '/--- JSON ---/,$ p' | tail -n +2)

if [ -z "$JSON" ]; then
    exit 1
fi

# 解析关键字段
ONLINE=$(echo "$JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('online',''))" 2>/dev/null)
CHARGE=$(echo "$JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('battery_charge_pct',0))" 2>/dev/null)
RUNTIME=$(echo "$JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('runtime_seconds',0))" 2>/dev/null)
INPUTV=$(echo "$JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('input_voltage',0))" 2>/dev/null)
LOAD=$(echo "$JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('load_pct',0))" 2>/dev/null)

if [ -z "$ONLINE" ]; then
    exit 1
fi

# 当前状态文字
if [ "$ONLINE" = "True" ]; then
    CURRENT="ONLINE"
else
    CURRENT="BATTERY"
fi

# 读取上一次状态
PREV=""
if [ -f "$STATE_FILE" ]; then
    PREV=$(cat "$STATE_FILE")
fi

# 保存当前状态
echo "$CURRENT" > "$STATE_FILE"

# 第一次运行或状态没变 → 不通知
if [ -z "$PREV" ] || [ "$PREV" = "$CURRENT" ]; then
    exit 0
fi

# 状态变化了！输出通知内容
if [ "$CURRENT" = "BATTERY" ]; then
    # 计算续航时间（去掉浮点小数部分）
    RUNTIME_INT=${RUNTIME%.*}
    M=$(( RUNTIME_INT / 60 ))
    S=$(( RUNTIME_INT % 60 ))
    H=$(( M / 60 ))
    M=$(( M % 60 ))
    if [ "$H" -gt 0 ]; then
        RT="${H}h${M}m"
    else
        RT="${M}m${S}s"
    fi
    echo "NOTIFY:【小由】⚠️ UPS 切换到电池供电！"
    echo "NOTIFY:电量：${CHARGE}%"
    echo "NOTIFY:续航：${RT}"
    echo "NOTIFY:输入电压：${INPUTV}V"
    echo "NOTIFY:负载：${LOAD}%"
else
    echo "NOTIFY:【小由】✅ 市电已恢复"
fi
