#!/usr/bin/env bash
# ============================================================
# UPS 电源监控脚本 — 检测 UPS 切换到电池供电时自动关机
# ============================================================
# 支持以下后端（自动检测）：
#   1. apcaccess  — APC UPS Daemon (apcupsd)
#   2. upsc        — Network UPS Tools (nut)
#   3. upower      — 通用电源管理（部分 USB HID 型 UPS 可用）
#   4. custom      — 用户自定义检测命令（通过 UPS_CUSTOM_CMD 环境变量）
# ============================================================

set -euo pipefail

# ---------- 可配置参数 ----------
# 电池供电持续多少秒后关机（默认 60 秒，避免短暂掉电误关）
SHUTDOWN_DELAY="${UPS_SHUTDOWN_DELAY:-60}"

# 轮询间隔（秒）
POLL_INTERVAL="${UPS_POLL_INTERVAL:-10}"

# 日志文件（留空则只输出到 stdout/stderr）
LOG_FILE="${UPS_LOG_FILE:-/var/log/ups-monitor.log}"

# 自定义检测命令（仅当 UPS_BACKEND=custom 时生效）
# 输出必须包含 "ONLINE" 或 "BATTERY" 字样
CUSTOM_CMD="${UPS_CUSTOM_CMD:-}"

# 关机命令
SHUTDOWN_CMD="${UPS_SHUTDOWN_CMD:-/sbin/shutdown -h now}"

# ---------- 颜色输出 ----------
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# ---------- 辅助函数 ----------
log() {
    local level="$1" msg="$2"
    local timestamp
    timestamp="$(date '+%Y-%m-%d %H:%M:%S')"
    echo -e "[$timestamp] [$level] $msg" | tee -a "$LOG_FILE" 2>/dev/null || true
}

info()  { log "INFO"  "$msg"; }
warn()  { log "WARN"  "${YELLOW}$msg${NC}"; }
error() { log "ERROR" "${RED}$msg${NC}"; }
ok()    { log "OK"    "${GREEN}$msg${NC}"; }

# ---------- UPS 状态检测 ----------
detect_backend() {
    # 用户指定后端
    if [[ -n "${UPS_BACKEND:-}" ]]; then
        echo "$UPS_BACKEND"
        return
    fi

    # 自动检测
    if command -v apcaccess &>/dev/null; then
        echo "apcaccess"
    elif command -v upsc &>/dev/null; then
        echo "upsc"
    elif command -v upower &>/dev/null; then
        echo "upower"
    elif [[ -n "$CUSTOM_CMD" ]]; then
        echo "custom"
    else
        echo "none"
    fi
}

get_ups_status_apcaccess() {
    local status
    status=$(apcaccess status 2>/dev/null | grep -i '^STATUS' | awk '{print $3}')
    case "$status" in
        ONLINE)  echo "ONLINE" ;;
        ONBATT|BATTERY) echo "BATTERY" ;;
        COMMLOST) echo "COMMLOST" ;;
        *)       echo "UNKNOWN:$status" ;;
    esac
}

get_ups_status_upsc() {
    local ups_list
    ups_list=$(upsc -l 2>/dev/null)
    if [[ -z "$ups_list" ]]; then
        echo "NO_UPS"
        return
    fi
    local first_ups
    first_ups=$(echo "$ups_list" | head -1)
    local status
    status=$(upsc "$first_ups" 2>/dev/null | grep 'ups.status:' | awk '{print $2}')
    case "$status" in
        OL)                     echo "ONLINE" ;;
        OB|OB\ LB|OB\ DISCHRG) echo "BATTERY" ;;
        *)                      echo "UNKNOWN:$status" ;;
    esac
}

get_ups_status_upower() {
    local ups_devices
    ups_devices=$(upower -e 2>/dev/null | grep -i ups || true)
    if [[ -z "$ups_devices" ]]; then
        echo "NO_UPS"
        return
    fi
    local first_ups
    first_ups=$(echo "$ups_devices" | head -1)
    local state
    state=$(upower -i "$first_ups" 2>/dev/null | grep 'state:' | awk '{print $2}')
    case "$state" in
        fully-charged|charging|pending-charge) echo "ONLINE" ;;
        discharging|pending-discharge)        echo "BATTERY" ;;
        *)                                    echo "UNKNOWN:$state" ;;
    esac
}

get_ups_status_custom() {
    if [[ -z "$CUSTOM_CMD" ]]; then
        echo "NO_CMD"
        return
    fi
    local output
    output=$(eval "$CUSTOM_CMD" 2>/dev/null || true)
    if echo "$output" | grep -qi "ONLINE"; then
        echo "ONLINE"
    elif echo "$output" | grep -qi "BATTERY"; then
        echo "BATTERY"
    else
        echo "UNKNOWN:$(echo "$output" | tr '\n' ' ' | head -c 100)"
    fi
}

get_ups_status() {
    local backend="$1"
    case "$backend" in
        apcaccess) get_ups_status_apcaccess ;;
        upsc)      get_ups_status_upsc ;;
        upower)    get_ups_status_upower ;;
        custom)    get_ups_status_custom ;;
        *)         echo "NO_BACKEND" ;;
    esac
}

# ---------- 信号处理 ----------
cleanup() {
    echo ""
    info "收到退出信号，UPS 监控停止"
    exit 0
}
trap cleanup SIGTERM SIGINT

# ---------- 主逻辑 ----------
main() {
    # 准备日志文件
    if [[ -n "$LOG_FILE" ]]; then
        touch "$LOG_FILE" 2>/dev/null || { echo "警告: 无法写入 $LOG_FILE，仅输出到终端"; LOG_FILE=""; }
    fi

    echo ""
    echo "╔══════════════════════════════════════════╗"
    echo "║    UPS 电源监控脚本                      ║"
    echo "╚══════════════════════════════════════════╝"
    echo ""

    # 检测后端
    BACKEND=$(detect_backend)
    if [[ "$BACKEND" == "none" ]]; then
        error "未检测到任何 UPS 监控工具！"
        echo ""
        echo "请安装以下之一："
        echo "  - APCUPSD (APC)： apt install apcupsd"
        echo "  - NUT (通用)：    apt install nut nut-client"
        echo "  - 或设置 UPS_CUSTOM_CMD 自定义检测命令"
        echo ""
        echo "示例（自定义命令）："
        echo "  export UPS_CUSTOM_CMD='echo STATUS: ONLINE'"
        echo "  export UPS_BACKEND=custom"
        exit 1
    fi

    info "检测到后端: $BACKEND"

    # 首次检查 UPS 是否可用
    FIRST_STATUS=$(get_ups_status "$BACKEND")
    if [[ "$FIRST_STATUS" == "NO_UPS" ]]; then
        warn "未找到 UPS 设备，进入等待检测模式..."
    elif [[ "$FIRST_STATUS" == NO_CMD ]]; then
        error "自定义命令未设置（UPS_CUSTOM_CMD 为空）"
        exit 1
    elif [[ "$FIRST_STATUS" == UNKNOWN:* ]]; then
        warn "UPS 状态未知: ${FIRST_STATUS#UNKNOWN:}，但将继续监控"
    else
        ok "UPS 状态: $FIRST_STATUS"
    fi

    info "轮询间隔: ${POLL_INTERVAL}s | 关机延迟: ${SHUTDOWN_DELAY}s"
    info "开始监控 UPS 状态..."
    echo ""

    # 电池计时器（秒）
    BATTERY_SECONDS=0
    PREV_STATUS="$FIRST_STATUS"
    local msg=""  # fix unbound variable for log func

    while true; do
        STATUS=$(get_ups_status "$BACKEND")

        case "$STATUS" in
            ONLINE)
                if [[ "$PREV_STATUS" == "BATTERY" ]]; then
                    info "市电已恢复 ✓"
                fi
                BATTERY_SECONDS=0
                PREV_STATUS="ONLINE"
                ;;

            BATTERY)
                if [[ "$PREV_STATUS" != "BATTERY" ]]; then
                    warn "⚠ UPS 切换到电池供电！"
                fi
                BATTERY_SECONDS=$((BATTERY_SECONDS + POLL_INTERVAL))
                REMAIN=$((SHUTDOWN_DELAY - BATTERY_SECONDS))
                if (( REMAIN > 0 )); then
                    warn "电池供电中... 剩余 ${REMAIN}s 后关机"
                fi
                PREV_STATUS="BATTERY"
                ;;

            COMMLOST|NO_UPS)
                warn "⚠ UPS 通信中断，跳过本轮"
                ;;

            NO_BACKEND)
                error "后端不可用，退出"
                exit 1
                ;;

            UNKNOWN:*)
                warn "未识别的状态: ${STATUS#UNKNOWN:}"
                ;;
        esac

        # 达到延迟阈值 → 关机
        if (( BATTERY_SECONDS >= SHUTDOWN_DELAY )); then
            echo ""
            error "═══════════════════════════════════════════"
            error "  UPS 电池供电已达 ${SHUTDOWN_DELAY}s，执行关机！"
            error "═══════════════════════════════════════════"

            # 广播通知所有登录用户
            wall "⚠ 系统将在 10 秒后关机（UPS 电池供电超时）" 2>/dev/null || true

            sleep 10
            info "执行: $SHUTDOWN_CMD"
            eval "$SHUTDOWN_CMD" || error "关机命令执行失败: $SHUTDOWN_CMD"
            exit 0
        fi

        sleep "$POLL_INTERVAL"
    done
}

main "$@"
