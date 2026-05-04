#!/usr/bin/env python3
"""
APC Back-UPS BK650M2-CH 控制程序
=================================
支持多种后端：upower (D-Bus) / apcaccess (apcupsd) / NUT (upsc) / USB HID

用法:
  python3 ups_control.py status     查看 UPS 实时状态
  python3 ups_control.py monitor    持续监控 UPS 状态
  python3 ups_control.py dashboard  实时仪表盘（每 2 秒刷新）
  python3 ups_control.py history    显示历史事件
  python3 ups_control.py config     查看/修改配置
  python3 ups_control.py install    创建 systemd 服务
"""

import os
import sys
import json
import time
import signal
import logging
import subprocess
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List

# ============================================================
#  配置
# ============================================================

CONFIG_FILE = Path.home() / ".ups_control.json"
HISTORY_FILE = Path.home() / ".ups_history.json"
LOG_FILE = Path("/var/log/ups-control.log") if os.geteuid() == 0 else Path.home() / ".ups_control.log"
NOTIFY_QUEUE = Path.home() / ".ups_notify_queue.json"

DEFAULT_CONFIG = {
    "backend": "auto",           # auto / upower / apcaccess / nut / hid
    "poll_interval": 5,          # 轮询间隔（秒）
    "shutdown_delay": 60,        # 电池供电持续 N 秒后关机
    "shutdown_cmd": "/sbin/shutdown -h now",
    "low_battery_threshold": 20, # 电池电量低于此百分比时强制关机
    "shutdown_vms": True,        # 关机前先关闭虚拟机
    "vm_shutdown_lead": 30,      # 提前 N 秒开始关虚拟机（给 VM 留关机时间）
    "vm_names": [],              # 要关闭的虚拟机名（空=自动检测所有运行的）
    "notify": {
        "enabled": False,
        "webhook_url": "",
        "email": "",
    },
    "history_max": 1000,         # 保留的最大历史记录条数
    "verbose": False,
}

# ============================================================
#  日志
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger("ups")

# ============================================================
#  配置管理
# ============================================================

def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text())
            return {**DEFAULT_CONFIG, **data}
        except Exception as e:
            log.warning(f"配置文件读取失败，使用默认配置: {e}")
    return dict(DEFAULT_CONFIG)

def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    log.info(f"配置已保存到 {CONFIG_FILE}")

def show_config():
    cfg = load_config()
    print("╔═══════════════════════════════════════╗")
    print("║         UPS 控制程序 - 配置           ║")
    print("╚═══════════════════════════════════════╝")
    for k, v in cfg.items():
        if k == "notify" and not v.get("enabled"):
            print(f"  {k}: 通知功能未启用")
        elif k == "notify":
            print(f"  {k}: webhook={v.get('webhook_url','')}, email={v.get('email','')}")
        else:
            print(f"  {k}: {v}")
    print(f"\n  配置文件路径: {CONFIG_FILE}")

# ============================================================
#  历史记录管理
# ============================================================

def load_history() -> list:
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text())
        except:
            return []
    return []

def save_history(events: list):
    HISTORY_FILE.write_text(json.dumps(events[-DEFAULT_CONFIG["history_max"]:], indent=2, ensure_ascii=False))

def add_event(event_type: str, message: str, data: dict = None):
    events = load_history()
    events.append({
        "time": datetime.now().isoformat(),
        "type": event_type,
        "message": message,
        "data": data or {},
    })
    save_history(events)
    log.info(f"[{event_type}] {message}")

def push_notify(msg_type: str, message: str):
    """写入通知队列 + 发送桌面通知"""
    # 桌面弹窗
    try:
        subprocess.run(
            ["notify-send", "-u", "critical", "-t", "10000",
             f"UPS {msg_type}", message],
            timeout=5
        )
    except:
        pass
    
    # 写入队列文件
    try:
        import fcntl
        queue = []
        if NOTIFY_QUEUE.exists():
            queue = json.loads(NOTIFY_QUEUE.read_text() or "[]")
        queue.append({
            "time": datetime.now().isoformat(),
            "type": msg_type,
            "message": message,
        })
        queue = queue[-20:]
        with open(NOTIFY_QUEUE, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(queue, ensure_ascii=False, indent=2))
            fcntl.flock(f, fcntl.LOCK_UN)
    except Exception as e:
        log.error(f"写入通知队列失败: {e}")

def show_history(limit=20):
    events = load_history()
    if not events:
        print("暂无历史记录")
        return
    print("╔═══════════════════════════════════════╗")
    print("║         UPS 事件历史                  ║")
    print("╚═══════════════════════════════════════╝")
    for ev in reversed(events[-limit:]):
        t = ev["time"][:19]
        tp = ev["type"].ljust(10)
        print(f"  {t} [{tp}] {ev['message']}")

# ============================================================
#  UPS 后端 — 数据采集
# ============================================================

class UPSInfo:
    """统一 UPS 数据结构"""
    def __init__(self):
        self.online: bool = False          # 市电是否正常
        self.battery_charge: float = 0     # 电池电量 %
        self.battery_voltage: float = 0    # 电池电压
        self.input_voltage: float = 0      # 输入电压
        self.output_voltage: float = 0     # 输出电压
        self.load_percent: float = 0       # 负载 %
        self.runtime_seconds: float = 0    # 剩余时间（秒）
        self.temperature: float = 0        # 温度
        self.model: str = ""               # 型号
        self.serial: str = ""              # 序列号
        self.raw: dict = {}                # 原始数据

    def __str__(self) -> str:
        status = "🔴 电池供电" if not self.online else "🟢 市电正常"
        lines = [
            f"   型号: {self.model or 'N/A'}",
            f"   状态: {status}",
            f"   电池电量: {self.battery_charge:.0f}%",
            f"   输入电压: {self.input_voltage:.1f}V",
            f"   输出电压: {self.output_voltage:.1f}V",
            f"   电池电压: {self.battery_voltage:.1f}V",
            f"   负载: {self.load_percent:.1f}%",
        ]
        if self.runtime_seconds > 0:
            m, s = divmod(int(self.runtime_seconds), 60)
            h, m = divmod(m, 60)
            lines.append(f"   剩余时间: {h}h{m:02d}m" if h else f"   剩余时间: {m}m{s:02d}s")
        if self.temperature > 0:
            lines.append(f"   温度: {self.temperature:.0f}°C")
        lines.append(f"   序列号: {self.serial or 'N/A'}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "online": self.online,
            "battery_charge_pct": round(self.battery_charge, 1),
            "input_voltage": round(self.input_voltage, 1),
            "output_voltage": round(self.output_voltage, 1),
            "battery_voltage": round(self.battery_voltage, 1),
            "load_pct": round(self.load_percent, 1),
            "runtime_seconds": round(self.runtime_seconds, 1),
            "temperature": round(self.temperature, 1),
            "serial": self.serial,
        }


class UpsBackend:
    """UPS 后端基类"""
    def detect(self) -> bool:
        """检测后端是否可用"""
        raise NotImplementedError

    def query(self) -> Optional[UPSInfo]:
        """查询 UPS 状态"""
        raise NotImplementedError

    @property
    def name(self) -> str:
        return self.__class__.__name__


class UpowerBackend(UpsBackend):
    """通过 upower D-Bus 接口获取 UPS 信息"""

    def __init__(self):
        self._bus = None
        self._ups_path = None

    def _get_ups_path(self) -> Optional[str]:
        try:
            result = subprocess.run(
                ["upower", "-e"], capture_output=True, text=True, timeout=10
            )
            for line in result.stdout.strip().split("\n"):
                if "ups" in line.lower():
                    return line.strip()
            return None
        except Exception as e:
            log.debug(f"upower -e 失败: {e}")
            return None

    def detect(self) -> bool:
        return bool(shutil.which("upower") and self._get_ups_path())

    def query(self) -> Optional[UPSInfo]:
        path = self._get_ups_path()
        if not path:
            return None

        try:
            result = subprocess.run(
                ["upower", "-i", path], capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                return None

            info = UPSInfo()
            info.model = "APC Back-UPS BK650M2-CH"
            info.raw = {}

            for line in result.stdout.split("\n"):
                line = line.strip()
                if ":" not in line:
                    continue
                key, val = line.split(":", 1)
                key = key.strip().lower()
                val = val.strip()
                info.raw[key] = val

                if "state" in key:
                    info.online = val.lower() in ("fully-charged", "charging", "pending-charge")
                elif "percentage" in key:
                    info.battery_charge = float(val.replace("%", "").strip())
                elif "voltage" in key:
                    v = 0.0
                    try:
                        v = float(val.split()[0])
                    except:
                        pass
                    if "input" in key or "line" in key:
                        info.input_voltage = v
                    elif "output" in key:
                        info.output_voltage = v
                    else:
                        info.battery_voltage = v if info.battery_voltage == 0 else info.battery_voltage
                elif "load" in key:
                    try:
                        info.load_percent = float(val.replace("%", "").strip())
                    except:
                        pass
                elif "time to empty" in key or "time" in key:
                    try:
                        info.runtime_seconds = float(val.split()[0]) * 3600
                    except:
                        pass
                elif "temperature" in key:
                    try:
                        info.temperature = float(val.split()[0])
                    except:
                        pass
                elif "serial" in key:
                    info.serial = val

            return info

        except Exception as e:
            log.debug(f"upower -i 失败: {e}")
            return None

    @property
    def name(self) -> str:
        return "upower"


class ApcaccessBackend(UpsBackend):
    """通过 apcaccess (apcupsd) 获取 UPS 信息"""

    def detect(self) -> bool:
        return bool(shutil.which("apcaccess") or os.path.exists("/usr/sbin/apcaccess"))

    def _binary(self) -> str:
        return shutil.which("apcaccess") or "/usr/sbin/apcaccess"

    def query(self) -> Optional[UPSInfo]:
        try:
            result = subprocess.run(
                [self._binary(), "status"], capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                return None

            info = UPSInfo()
            info.raw = {}

            for line in result.stdout.split("\n"):
                line = line.strip()
                if ":" not in line:
                    continue
                key, val = line.split(":", 1)
                key = key.strip().upper()
                val = val.strip()
                info.raw[key] = val

                if key == "STATUS":
                    info.online = val == "ONLINE"
                elif key == "BCHARGE":
                    try:
                        v = val.replace("%", "").replace("Percent", "").strip()
                        info.battery_charge = float(v)
                    except:
                        pass
                elif key == "LINEV":
                    try:
                        info.input_voltage = float(val.split()[0])
                    except:
                        pass
                elif key == "OUTPUTV":
                    try:
                        info.output_voltage = float(val.split()[0])
                    except:
                        pass
                elif key == "BATTV":
                    try:
                        info.battery_voltage = float(val.split()[0])
                    except:
                        pass
                elif key == "LOADPCT":
                    try:
                        v = val.replace("%", "").replace("Percent", "").strip()
                        info.load_percent = float(v)
                    except:
                        pass
                elif key == "TIMELEFT":
                    try:
                        mins = float(val.split()[0])
                        info.runtime_seconds = mins * 60
                    except:
                        pass
                elif key == "ITEMP":
                    try:
                        info.temperature = float(val.split()[0])
                    except:
                        pass
                elif key == "MODEL":
                    info.model = val
                elif key == "SERIALNO":
                    info.serial = val

            if not info.model:
                info.model = "APC Back-UPS BK650M2-CH"

            return info

        except Exception as e:
            log.debug(f"apcaccess 失败: {e}")
            return None

    @property
    def name(self) -> str:
        return "apcaccess"


class NutBackend(UpsBackend):
    """通过 NUT (upsc) 获取 UPS 信息"""

    def detect(self) -> bool:
        return bool(shutil.which("upsc"))

    def _get_first_ups(self) -> Optional[str]:
        try:
            result = subprocess.run(
                ["upsc", "-l"], capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.strip().split("\n"):
                if line.strip():
                    return line.strip()
            return None
        except:
            return None

    def query(self) -> Optional[UPSInfo]:
        ups_name = self._get_first_ups()
        if not ups_name:
            return None

        try:
            result = subprocess.run(
                ["upsc", ups_name], capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                return None

            info = UPSInfo()
            info.model = "APC Back-UPS BK650M2-CH"
            info.raw = {}

            for line in result.stdout.split("\n"):
                line = line.strip()
                if ":" not in line:
                    continue
                key, val = line.split(":", 1)
                key = key.strip().lower()
                val = val.strip()
                info.raw[key] = val

                if key == "ups.status":
                    info.online = val.strip().startswith("OL")
                elif key == "battery.charge":
                    try:
                        info.battery_charge = float(val)
                    except:
                        pass
                elif key == "input.voltage":
                    try:
                        info.input_voltage = float(val.split()[0])
                    except:
                        pass
                elif key == "output.voltage":
                    try:
                        info.output_voltage = float(val.split()[0])
                    except:
                        pass
                elif key == "battery.voltage":
                    try:
                        info.battery_voltage = float(val.split()[0])
                    except:
                        pass
                elif key == "ups.load":
                    try:
                        info.load_percent = float(val)
                    except:
                        pass
                elif key == "battery.runtime":
                    try:
                        info.runtime_seconds = float(val)
                    except:
                        pass
                elif key == "ups.temperature":
                    try:
                        info.temperature = float(val)
                    except:
                        pass
                elif key == "device.model":
                    info.model = val
                elif key == "ups.serial":
                    info.serial = val

            return info

        except Exception as e:
            log.debug(f"upsc 失败: {e}")
            return None

    @property
    def name(self) -> str:
        return "nut"

# ============================================================
#  UPS 控制器
# ============================================================

class UpsController:
    """UPS 控制器 — 统一接口"""

    def __init__(self, config: dict):
        self.config = config
        self.backends: List[UpsBackend] = []
        self._active_backend: Optional[UpsBackend] = None
        self._init_backends()

    def _init_backends(self):
        backend_map = {
            "upower": UpowerBackend,
            "apcaccess": ApcaccessBackend,
            "nut": NutBackend,
        }

        user_choice = self.config.get("backend", "auto")

        if user_choice != "auto" and user_choice in backend_map:
            # 用户指定后端
            bk = backend_map[user_choice]()
            if bk.detect():
                self._active_backend = bk
                log.info(f"使用指定后端: {bk.name}")
                return
            else:
                log.warning(f"指定后端 {user_choice} 不可用，尝试自动检测")

        # 自动检测 — apcaccess > upower > nut
        for backend_cls in [ApcaccessBackend, UpowerBackend, NutBackend]:
            bk = backend_cls()
            if bk.detect():
                self._active_backend = bk
                log.info(f"自动检测后端: {bk.name}")
                return

        log.warning("未检测到任何可用的 UPS 后端")

    @property
    def available(self) -> bool:
        return self._active_backend is not None

    @property
    def backend_name(self) -> str:
        return self._active_backend.name if self._active_backend else "N/A"

    def query(self) -> Optional[UPSInfo]:
        if not self._active_backend:
            return None
        return self._active_backend.query()

    def monitor(self):
        """持续监控 UPS，电池供电超时后自动关机"""
        poll = self.config.get("poll_interval", 5)
        delay = self.config.get("shutdown_delay", 60)
        low_bat = self.config.get("low_battery_threshold", 20)
        vm_lead = self.config.get("vm_shutdown_lead", 30)

        battery_seconds = 0
        prev_online = True
        first = True
        vms_shutdown_triggered = False

        print("╔══════════════════════════════════════════╗")
        print("║     UPS 监控程序已启动                    ║")
        print("╚══════════════════════════════════════════╝")
        print(f"  后端: {self.backend_name}")
        print(f"  轮询间隔: {poll}s  关机延迟: {delay}s  低电量阈值: {low_bat}%")
        if self.config.get("shutdown_vms", True):
            print(f"  VM 关机: 提前 {vm_lead}s 关闭虚拟机")
        print(f"  按 Ctrl+C 停止监控")
        print()

        def handle_signal(sig, frame):
            print()
            add_event("STOP", "用户停止监控")
            sys.exit(0)

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

        while True:
            info = self.query()

            if info is None:
                if first:
                    log.error("无法获取 UPS 状态 — 请检查连接")
                    first = False
                time.sleep(poll)
                continue
            first = False

            now_online = info.online

            # 状态变化检测
            if prev_online and not now_online:
                add_event("POWER_LOST", "⚠ 市电中断，切换到电池供电!", info.to_dict())
                log.warning("⚠ 市电中断！UPS 切换到电池供电")
                push_notify("停电", f"⚠ 市电中断！UPS 切换电池供电，{delay}s 后关机。电量: {info.battery_charge:.0f}%，负载: {info.load_percent:.0f}%")
            elif not prev_online and now_online:
                add_event("POWER_RESTORED", "✅ 市电已恢复", info.to_dict())
                log.info("✅ 市电已恢复")
                push_notify("来电", "✅ 市电已恢复，系统正常运行")

            if now_online:
                battery_seconds = 0
                vms_shutdown_triggered = False
                print(f"\r{' ' * 60}\r", end="", flush=True)
                print(f"\r🟢 市电正常 | 电量: {info.battery_charge:.0f}% | "
                      f"负载: {info.load_percent:.0f}% | "
                      f"输入: {info.input_voltage:.1f}V", end="", flush=True)
            else:
                battery_seconds += poll
                remaining = max(0, delay - battery_seconds)
                print(f"\r{' ' * 60}\r", end="", flush=True)

                # 低电量检查
                if info.battery_charge <= low_bat:
                    log.warning(f"⚠ 电池电量过低 ({info.battery_charge:.0f}%)，准备关机！")
                    add_event("LOW_BATTERY", f"电池电量 {info.battery_charge:.0f}%，触发关机", info.to_dict())
                    push_notify("低电量", f"🔋 电池电量过低 ({info.battery_charge:.0f}%)，立即关机！")
                    self._shutdown(info)
                    return

                print(f"\r🔴 电池供电 | 电量: {info.battery_charge:.0f}% | "
                      f"剩余: {remaining}s | "
                      f"负载: {info.load_percent:.0f}% | "
                      f"输入: {info.input_voltage:.1f}V", end="", flush=True)

                # 提前关闭虚拟机
                if (self.config.get("shutdown_vms", True)
                        and not vms_shutdown_triggered
                        and battery_seconds >= delay - vm_lead):
                    log.warning(f"═══ 电池供电已达 {battery_seconds}s，提前关闭虚拟机！═══")
                    add_event("VMS_SHUTDOWN_START", f"电池供电 {battery_seconds}s，开始关闭虚拟机")
                    push_notify("关闭VM", f"🖥️ 电池供电 {battery_seconds}s，开始关闭虚拟机...")
                    self._shutdown_vms()
                    vms_shutdown_triggered = True

                if battery_seconds >= delay:
                    log.error(f"═══ 电池供电已达 {delay}s，执行关机！═══")
                    add_event("SHUTDOWN", f"电池供电超时 {delay}s，执行关机", info.to_dict())
                    push_notify("主机关机", f"🔻 电池供电已达 {delay}s，准备关闭宿主机...")
                    self._shutdown(info)
                    return

            prev_online = now_online
            time.sleep(poll)

    def _shutdown_vms(self):
        """关闭所有运行中的虚拟机"""
        vm_names = self.config.get("vm_names", [])
        if not vm_names:
            # 自动检测所有运行中的虚拟机
            try:
                result = subprocess.run(
                    ["virsh", "-c", "qemu:///system", "list", "--state-running", "--name"],
                    capture_output=True, text=True, timeout=10
                )
                vm_names = [n.strip() for n in result.stdout.strip().split("\n") if n.strip()]
            except Exception as e:
                log.error(f"无法获取运行中的虚拟机列表: {e}")
                return

        if not vm_names:
            log.info("没有运行中的虚拟机需要关闭")
            return

        log.info(f"开始关闭虚拟机: {', '.join(vm_names)}")
        for name in vm_names:
            try:
                log.info(f"  发送关机信号(1/2) → {name}")
                subprocess.run(["virsh", "-c", "qemu:///system", "shutdown", name], capture_output=True, timeout=10)
                time.sleep(5)
                log.info(f"  发送关机信号(2/2) → {name}")
                subprocess.run(["virsh", "-c", "qemu:///system", "shutdown", name], capture_output=True, timeout=10)
            except Exception as e:
                log.error(f"  关闭 {name} 失败: {e}")

        # 等待虚拟机完全关闭
        timeout = self.config.get("vm_shutdown_lead", 30)
        log.info(f"等待虚拟机完全关闭（最长 {timeout}s）...")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                result = subprocess.run(
                    ["virsh", "-c", "qemu:///system", "list", "--state-running", "--name"],
                    capture_output=True, text=True, timeout=10
                )
                still_running = [n.strip() for n in result.stdout.strip().split("\n") if n.strip()]
                if not still_running:
                    log.info("所有虚拟机已关闭 ✅")
                    add_event("VMS_SHUTDOWN", f"虚拟机已全部关闭: {', '.join(vm_names)}")
                    push_notify("VM已关闭", f"✅ 虚拟机已全部关闭: {', '.join(vm_names)}")
                    return
                time.sleep(2)
            except:
                time.sleep(2)

        # 超时，强制关闭剩余的
        try:
            result = subprocess.run(
                ["virsh", "-c", "qemu:///system", "list", "--state-running", "--name"],
                capture_output=True, text=True, timeout=10
            )
            still_running = [n.strip() for n in result.stdout.strip().split("\n") if n.strip()]
            for name in still_running:
                log.warning(f"  {name} 未正常关闭，强制断电...")
                subprocess.run(["virsh", "-c", "qemu:///system", "destroy", name], capture_output=True, timeout=10)
            add_event("VMS_FORCE_SHUTDOWN", f"强制关闭虚拟机: {', '.join(still_running)}")
            push_notify("强制关VM", f"⚠ 超时未正常关闭，强制断电: {', '.join(still_running)}")
        except:
            pass

    def _shutdown(self, info: UPSInfo):
        """执行关机"""
        # 先关闭虚拟机
        if self.config.get("shutdown_vms", True):
            self._shutdown_vms()

        try:
            subprocess.run(
                ["wall", "⚠ 系统即将关机（UPS 电池供电超时/低电量）"],
                capture_output=True, timeout=5
            )
        except:
            pass

        log.info("等待 10 秒后关机...")
        time.sleep(10)

        cmd = self.config.get("shutdown_cmd", "/sbin/shutdown -h now")
        log.info(f"执行关机命令: {cmd}")
        try:
            subprocess.run(cmd.split(), timeout=30)
        except Exception as e:
            log.error(f"关机命令执行失败: {e}")

    def dashboard(self):
        """实时仪表盘（每 2 秒刷新）"""
        try:
            while True:
                info = self.query()
                os.system("clear")
                print("╔══════════════════════════════════════════╗")
                print("║     APC Back-UPS BK650M2-CH 仪表盘       ║")
                print("╚══════════════════════════════════════════╝")
                print(f"  后端: {self.backend_name}")
                print(f"  时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

                if info is None:
                    print("\n  ⚠ 无法获取 UPS 数据 — 请检查连接")
                else:
                    print()
                    print(f"  状态:     {'🟢 市电正常' if info.online else '🔴 电池供电'}")
                    print(f"  型号:     {info.model}")
                    print(f"  序列号:   {info.serial or 'N/A'}")

                    # 电池电量条
                    bar_len = 40
                    filled = int(info.battery_charge / 100 * bar_len)
                    bar = "█" * filled + "░" * (bar_len - filled)
                    print(f"  电池:     [{bar}] {info.battery_charge:.0f}%")

                    if info.runtime_seconds > 0:
                        m, s = divmod(int(info.runtime_seconds), 60)
                        h, m = divmod(m, 60)
                        rt = f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"
                        print(f"  续航:     {rt}")

                    # 电压（输入/输出/电池）
                    print(f"  输入电压: {info.input_voltage:.1f}V")
                    print(f"  输出电压: {info.output_voltage:.1f}V")
                    print(f"  电池电压: {info.battery_voltage:.1f}V")

                    # 负载条
                    load_filled = int(info.load_percent / 100 * bar_len)
                    load_bar = "█" * load_filled + "░" * (bar_len - load_filled)
                    print(f"  负载:     [{load_bar}] {info.load_percent:.1f}%")

                    if info.temperature > 0:
                        temp_str = f"{info.temperature:.0f}°C"
                        print(f"  温度:     {temp_str}")

                print(f"\n  刷新间隔: 2s  | 按 Ctrl+C 退出")
                time.sleep(2)
        except KeyboardInterrupt:
            print("\n  仪表盘已退出")

# ============================================================
#  systemd 服务安装
# ============================================================

def install_service():
    """安装 systemd 监控服务"""
    script_path = os.path.abspath(__file__)

    service_content = f"""[Unit]
Description=APC UPS Control Service (BK650M2-CH)

[Service]
Type=simple
ExecStart=/usr/bin/python3 {script_path} monitor
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""

    service_path = Path.home() / ".config/systemd/user/ups-control.service"
    service_path.parent.mkdir(parents=True, exist_ok=True)
    service_path.write_text(service_content)

    print(f"✅ 用户级 systemd 服务已创建: {service_path}")
    print()
    print("启动服务:")
    print(f"  systemctl --user daemon-reload")
    print(f"  systemctl --user enable ups-control.service")
    print(f"  systemctl --user start ups-control.service")
    print()
    print("查看状态:")
    print(f"  systemctl --user status ups-control.service")
    print()
    print("查看日志:")
    print(f"  journalctl --user -u ups-control.service -f")

# ============================================================
#  CLI 入口
# ============================================================

def cmd_status(controller: UpsController):
    """显示 UPS 状态"""
    info = controller.query()

    print("╔══════════════════════════════════════════╗")
    print("║     APC Back-UPS BK650M2-CH 状态          ║")
    print("╚══════════════════════════════════════════╝")
    print(f"  后端: {controller.backend_name}")
    print()

    if info is None:
        print("  ⚠ 无法获取 UPS 数据")
        print()
        print("  可能的原因:")
        print("  1. UPS 未通过 USB 连接到本机")
        print("  2. 需要安装 apcupsd: sudo apt install apcupsd")
        print("  3. 检查 USB 连接: lsusb | grep -i ups")
        return

    print(info)

    # JSON 输出（方便脚本解析）
    if "-j" in sys.argv or "--json" in sys.argv:
        print()
        print("--- JSON ---")
        print(json.dumps(info.to_dict(), indent=2, ensure_ascii=False))


def cmd_monitor(controller: UpsController):
    """启动持续监控"""
    if not controller.available:
        log.error("UPS 后端不可用，无法启动监控")
        sys.exit(1)
    controller.monitor()


def cmd_dashboard(controller: UpsController):
    """启动实时仪表盘"""
    controller.dashboard()


def cmd_history(controller: UpsController):
    """显示历史事件"""
    limit = 20
    for i, arg in enumerate(sys.argv):
        if arg in ("-n", "--limit") and i + 1 < len(sys.argv):
            try:
                limit = int(sys.argv[i + 1])
            except:
                pass
    show_history(limit)


def cmd_test_notify(controller: UpsController):
    """测试通知功能"""
    cfg = load_config()
    if cfg["notify"]["enabled"]:
        webhook = cfg["notify"].get("webhook_url", "")
        if webhook:
            import urllib.request
            try:
                data = json.dumps({"text": "🧪 UPS 控制程序测试通知"}).encode()
                req = urllib.request.Request(webhook, data=data, 
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10)
                log.info("Webhook 通知测试成功")
            except Exception as e:
                log.error(f"Webhook 通知测试失败: {e}")
    else:
        log.info("通知功能未启用，请在配置中启用")


def cmd_web(controller: UpsController):
    """启动简易 Web 状态页"""
    port = 8080
    for i, arg in enumerate(sys.argv):
        if arg == "-p" and i + 1 < len(sys.argv):
            port = int(sys.argv[i + 1])

    try:
        from http.server import HTTPServer, BaseHTTPRequestHandler

        class UpsHandler(BaseHTTPRequestHandler):
            controller = controller

            def do_GET(self):
                if self.path == "/api/status":
                    info = self.controller.query()
                    if info:
                        data = info.to_dict()
                    else:
                        data = {"error": "UPS not available"}
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(json.dumps(data, ensure_ascii=False).encode())
                    return

                html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UPS 状态 - BK650M2-CH</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
         background: #0f172a; color: #e2e8f0; min-height: 100vh; display: flex;
         justify-content: center; align-items: center; }
  .card { background: #1e293b; border-radius: 16px; padding: 40px; max-width: 500px; width: 90%;
          box-shadow: 0 25px 50px -12px rgba(0,0,0,0.5); }
  h1 { font-size: 1.5rem; margin-bottom: 8px; color: #38bdf8; }
  .subtitle { color: #94a3b8; font-size: 0.9rem; margin-bottom: 24px; }
  .status-line { display: flex; justify-content: space-between; padding: 10px 0;
                 border-bottom: 1px solid #334155; }
  .status-line:last-child { border-bottom: none; }
  .label { color: #94a3b8; }
  .value { font-weight: 600; }
  .online { color: #4ade80; }
  .offline { color: #f87171; }
  .bar-bg { background: #334155; border-radius: 8px; height: 12px; width: 100%; margin-top: 6px; }
  .bar-fill { height: 100%; border-radius: 8px; transition: width 1s ease; }
  .green { background: linear-gradient(90deg, #4ade80, #22c55e); }
  .yellow { background: linear-gradient(90deg, #facc15, #eab308); }
  .red { background: linear-gradient(90deg, #f87171, #ef4444); }
  .loading { text-align: center; color: #64748b; padding: 40px 0; }
  .error { color: #f87171; text-align: center; padding: 20px; }
</style>
</head>
<body>
<div class="card">
  <h1>🔋 APC UPS 状态</h1>
  <div class="subtitle">Back-UPS BK650M2-CH</div>
  <div id="status">
    <div class="loading">正在获取数据...</div>
  </div>
</div>
<script>
async function fetchStatus() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    if (d.error) { document.getElementById('status').innerHTML =
      `<div class="error">⚠ UPS 不可用</div>`; return; }
    const charge = Math.round(d.battery_charge_pct);
    const load = Math.round(d.load_pct);
    const chargeColor = charge > 60 ? 'green' : charge > 20 ? 'yellow' : 'red';
    const loadColor = load < 50 ? 'green' : load < 80 ? 'yellow' : 'red';
    const onlineHtml = d.online ? '<span class="value online">🟢 市电正常</span>' :
                                  '<span class="value offline">🔴 电池供电</span>';
    let runtimeStr = 'N/A';
    if (d.runtime_seconds > 0) {
      const h = Math.floor(d.runtime_seconds / 3600);
      const m = Math.floor((d.runtime_seconds % 3600) / 60);
      const s = Math.floor(d.runtime_seconds % 60);
      runtimeStr = h ? h+'h'+String(m).padStart(2,'0')+'m' : m+'m'+String(s).padStart(2,'0')+'s';
    }
    document.getElementById('status').innerHTML = `
      <div class="status-line"><span class="label">状态</span>${onlineHtml}</div>
      <div class="status-line"><span class="label">电池电量</span><span class="value">${charge}%</span></div>
      <div class="bar-bg"><div class="bar-fill ${chargeColor}" style="width:${charge}%"></div></div>
      <div class="status-line"><span class="label">续航</span><span class="value">${runtimeStr}</span></div>
      <div class="status-line"><span class="label">输入电压</span><span class="value">${d.input_voltage}V</span></div>
      <div class="status-line"><span class="label">输出电压</span><span class="value">${d.output_voltage}V</span></div>
      <div class="status-line"><span class="label">电池电压</span><span class="value">${d.battery_voltage}V</span></div>
      <div class="status-line"><span class="label">负载</span><span class="value">${load}%</span></div>
      <div class="bar-bg"><div class="bar-fill ${loadColor}" style="width:${load}%"></div></div>
    `;
  } catch(e) { document.getElementById('status').innerHTML =
    `<div class="error">⚠ 连接失败</div>`; }
}
fetchStatus();
setInterval(fetchStatus, 3000);
</script>
</body>
</html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode())

        server = HTTPServer(("0.0.0.0", port), UpsHandler)
        log.info(f"Web 状态页启动: http://0.0.0.0:{port}")
        log.info(f"API 接口: http://localhost:{port}/api/status")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            log.info("Web 服务已停止")
            server.server_close()

    except ImportError:
        log.error("无法启动 Web 服务（缺少标准库 http.server）")
    except OSError as e:
        log.error(f"端口 {port} 绑定失败: {e}")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    # 设置日志级别
    cfg = load_config()
    if cfg.get("verbose"):
        log.setLevel(logging.DEBUG)

    # 尝试写入日志文件
    try:
        fh = logging.FileHandler(str(LOG_FILE))
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        log.addHandler(fh)
    except:
        pass

    command = sys.argv[1]
    controller = UpsController(cfg)

    commands = {
        "status":    cmd_status,
        "monitor":   cmd_monitor,
        "dashboard": cmd_dashboard,
        "history":   cmd_history,
        "config":    lambda c: show_config(),
        "web":       cmd_web,
        "install":   lambda c: install_service(),
        "test-notify": cmd_test_notify,
    }

    if command in commands:
        commands[command](controller)
    else:
        print(f"未知命令: {command}")
        print()
        print(__doc__)

if __name__ == "__main__":
    main()
