#!/usr/bin/env python3
"""
UPS 状态变化检测脚本
配合 Hermes cron job 使用，检测市电变化后输出变更信息
"""
import json
import subprocess
import sys
from pathlib import Path

STATE_FILE = Path.home() / ".ups_power_state"

def get_ups_status():
    """调用 ups_control.py 获取 UPS 状态"""
    try:
        import os as _os
        script_dir = _os.path.dirname(_os.path.abspath(__file__))
        result = subprocess.run(
            ["python3", _os.path.join(script_dir, "ups_control.py"), "status", "--json"],
            capture_output=True, text=True, timeout=15
        )
        # 从输出中提取 JSON 部分
        output = result.stdout
        if "--- JSON ---" in output:
            json_str = output.split("--- JSON ---\n")[1].strip()
            data = json.loads(json_str)
            return data
        return None
    except Exception as e:
        print(f"ERROR:{e}", file=sys.stderr)
        return None

def main():
    data = get_ups_status()
    if not data or "online" not in data:
        return

    current_online = data["online"]
    current_status = "ONLINE" if current_online else "BATTERY"

    # 读取之前的状态
    previous = ""
    if STATE_FILE.exists():
        previous = STATE_FILE.read_text().strip()

    # 保存当前状态
    STATE_FILE.write_text(current_status)

    # 如果是第一次运行，只保存状态，不发通知
    if not previous:
        return

    # 状态变化检测
    if previous != current_status:
        if current_status == "BATTERY":
            charge = data.get("battery_charge_pct", 0)
            runtime = data.get("runtime_seconds", 0)
            m, s = divmod(int(runtime), 60)
            h, m = divmod(m, 60)
            rt = f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"
            input_v = data.get("input_voltage", 0)

            print(f"CHANGE:BATTERY")
            print(f"电量:{charge:.0f}%")
            print(f"续航:{rt}")
            print(f"输入电压:{input_v}V")
            print(f"负载:{data.get('load_pct', 0):.0f}%")
        else:
            print("CHANGE:ONLINE")

if __name__ == "__main__":
    main()
