#!/usr/bin/env python3
"""
APC Back-UPS BK650M2-CH 控制程序
=================================
支持多种后端：upower (D-Bus) / apcaccess (apcupsd) / NUT (upsc)

用法:
  python3 ups_control.py status                   查看 UPS 实时状态
  python3 ups_control.py status --json              JSON 格式输出状态
  python3 ups_control.py monitor                  持续监控 + 停电自动关机
  python3 ups_control.py dashboard                实时仪表盘（每 2 秒刷新）
  python3 ups_control.py history                  显示历史事件
  python3 ups_control.py config                   查看配置和远程主机
  python3 ups_control.py config set <键> <值>      修改配置值（支持点分隔嵌套）
  python3 ups_control.py web                      启动 Web 状态页和 API（端口 8081）
  python3 ups_control.py remote-hosts list        列出远程主机
  python3 ups_control.py remote-hosts add         交互式添加远程主机
  python3 ups_control.py remote-hosts remove <名称|序号>  删除远程主机
  python3 ups_control.py remote-hosts enable <名称|序号>  启用远程主机
  python3 ups_control.py remote-hosts disable <名称|序号>  禁用远程主机
  python3 ups_control.py install                  安装 systemd 服务（需要 root）
  python3 ups_control.py test-notify              测试通知管道
"""

import os
import sys
import json
import time
import signal
import logging
import argparse
import shlex
import subprocess
import shutil
import smtplib
import fcntl
import socket
import struct
import urllib.request
from datetime import datetime
from email.mime.text import MIMEText
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

# ============================================================
#  路径常量
# ============================================================

HOME = Path.home()
# systemd 服务以 root 运行，Path.home()=/root 没有用户配置，
# 需要找到实际用户的 HOME 目录
if os.geteuid() == 0 and not (HOME / ".ups_control.json").exists():
    # 优先通过 SUDO_USER 找到原始用户
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        p = Path("/home") / sudo_user
        if p.is_dir() and (p / ".ups_control.json").exists():
            HOME = p
        else:
            HOME = Path(os.path.expanduser(f"~{sudo_user}"))
            if not (HOME / ".ups_control.json").exists():
                HOME = Path.home()
    else:
        for p in sorted(Path("/home").iterdir()):
            if p.is_dir() and (p / ".ups_control.json").exists():
                HOME = p
                break

CONFIG_FILE = HOME / ".ups_control.json"
HISTORY_FILE = HOME / ".ups_history.json"
REMOTE_HOSTS_FILE = HOME / ".ups_remote_hosts.json"
LOG_FILE = Path("/var/log/ups-control.log") if os.geteuid() == 0 else HOME / ".ups_control.log"
NOTIFY_QUEUE = HOME / ".ups_notify_queue.json"
QEMU_URI = "qemu:///system"

# ============================================================
#  默认配置
# ============================================================

DEFAULT_CONFIG: Dict[str, Any] = {
    "backend": "auto",
    "poll_interval": 5,
    "shutdown_cmd": "/sbin/shutdown -h now",
    "low_battery_threshold": 60,
    "shutdown_vms": True,
    "vm_shutdown_delay": 30,       # 停电后 N 秒开始关闭 VM
    "vm_shutdown_timeout": 30,     # VM 关机等待超时（秒）
    "remote_shutdown_delay": 30,   # 停电后 N 秒开始关闭远程主机
    "startup_grace_seconds": 120,  # 启动冷静期（秒）：期间只同步状态，不做任何关机动作
    "offline_confirm_count": 3,    # 连续 N 次读到"电池供电"才确认为真停电
    "shutdown_order": "vms_first",
    "vm_names": [],
    "vm_auto_start_names": [],
    "remote_shutdown_timeout": 30,
    "restart_vms_on_ac_restore": True,
    "notify": {
        "enabled": False,
        "webhook_url": "",
        "webhook_payload_template": '{"msgtype": "text", "text": {"content": "【UPS {msg_type}】\\n{message}"}}',
        "webhook_cooldown": 30,
        "smtp_host": "",
        "smtp_port": 587,
        "smtp_user": "",
        "smtp_pass": "",
        "smtp_to": "",
        "smtp_starttls": True,
    },
    "history_max": 1000,
    "wol_enabled": False,
    "wol_interfaces": [],
    "wol_broadcast": "255.255.255.255",
}

# 默认关机命令（按 type）
DEFAULT_REMOTE_CMDS: Dict[str, str] = {
    "windows": 'shutdown /s /t 5 /c "UPS battery low, shutdown by ups_control"',
    "synology": "sudo poweroff",
    "linux": "sudo poweroff",
}

# 配置页面的配置项描述
CONFIG_FIELDS = [
    ("backend", "UPS 后端", "select", "auto", ["auto", "apcaccess", "upower", "nut"]),
    ("poll_interval", "轮询间隔（秒）", "number", 5),
    ("history_max", "历史记录最大条数", "number", 1000),
    ("", "──── 关机设置 ────", "sep"),
    ("low_battery_threshold", "低电量关机阈值（%）", "number", 60),
    ("shutdown_vms", "停电时关闭虚拟机", "bool", True),
    ("vm_shutdown_delay", "VM 关机延迟（停电后秒数）", "number", 30),
    ("vm_shutdown_timeout", "VM 关机等待超时（秒）", "number", 30),
    ("remote_shutdown_delay", "远程主机关机延迟（停电后秒数）", "number", 30),
    ("shutdown_order", "关机顺序", "select", "vms_first", ["vms_first", "remote_first"]),
    ("remote_shutdown_timeout", "远程主机关机超时（秒）", "number", 30),
    ("shutdown_cmd", "宿主机自定义关机命令", "text", "/sbin/shutdown -h now"),
    ("", "──── 市电恢复 ────", "sep"),
    ("restart_vms_on_ac_restore", "市电恢复后启动 VM", "bool", True),
    ("vm_names", "VM 名称列表（JSON 数组）", "text", "[]"),
    ("vm_auto_start_names", "自动启动的 VM 列表（JSON 数组）", "text", "[]"),
    ("", "──── WOL 网络唤醒 ────", "sep"),
    ("wol_enabled", "启用 WOL", "bool", False),
    ("wol_interfaces", "WOL 网口白名单（JSON 数组）", "text", "[]"),
    ("wol_broadcast", "WOL 广播地址", "text", "255.255.255.255"),
    ("", "──── 通知设置 ────", "sep"),
    ("notify.enabled", "启用通知", "bool", False),
    ("notify.webhook_url", "Webhook URL", "text", ""),
    ("notify.webhook_cooldown", "Webhook 限流间隔（秒）", "number", 30),
    ("notify.smtp_host", "SMTP 服务器", "text", ""),
    ("notify.smtp_port", "SMTP 端口", "number", 587),
    ("notify.smtp_starttls", "SMTP 使用 STARTTLS", "bool", True),
    ("notify.smtp_user", "SMTP 用户名", "text", ""),
    ("notify.smtp_to", "收件人（多个用逗号分隔）", "text", ""),
]


# ============================================================
#  日志
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("ups")


# ============================================================
#  UpsConfig — 配置管理
# ============================================================

def _deep_merge(base: dict, override: dict) -> dict:
    """深度合并两个字典，嵌套的 dict 递归合并而非覆盖"""
    result = {}
    for key in set(base) | set(override):
        if key in base and key in override:
            if isinstance(base[key], dict) and isinstance(override[key], dict):
                result[key] = _deep_merge(base[key], override[key])
            else:
                result[key] = override[key]
        elif key in base:
            result[key] = base[key]
        else:
            result[key] = override[key]
    return result


class UpsConfig:
    """UPS 控制程序配置管理"""

    _cache: Optional[dict] = None

    @classmethod
    def load(cls) -> dict:
        if cls._cache is not None:
            return cls._cache
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text())
                cls._cache = _deep_merge(DEFAULT_CONFIG, data)
                return cls._cache
            except Exception as e:
                log.warning(f"配置文件读取失败，使用默认配置: {e}")
        cls._cache = dict(DEFAULT_CONFIG)
        return cls._cache

    @classmethod
    def reload(cls) -> dict:
        """强制重新加载配置"""
        cls._cache = None
        return cls.load()

    @classmethod
    def save(cls, cfg: dict):
        cls._cache = cfg
        tmp = CONFIG_FILE.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
        os.replace(tmp, CONFIG_FILE)
        log.info(f"配置已保存到 {CONFIG_FILE}")

    @classmethod
    def _apply_value(cls, cfg: dict, key_path: str, value) -> bool:
        """在 cfg 字典上应用单值修改（不写文件），返回 True 表示成功"""
        keys = key_path.split(".")
        target = cfg
        for k in keys[:-1]:
            if k not in target:
                target[k] = {}
            target = target[k]
        last = keys[-1]
        old = target.get(last)
        if old is not None:
            if isinstance(old, bool):
                if isinstance(value, bool):
                    val = value
                else:
                    val = str(value).lower() in ("true", "1", "yes", "on")
            elif isinstance(old, (int, float)):
                if isinstance(value, bool):
                    log.error(f"无效的布尔值 '{value}'，期望类型 {type(old).__name__}")
                    return False
                if isinstance(value, str):
                    try:
                        val = type(old)(value)
                    except (ValueError, TypeError):
                        log.error(f"无效的值 '{value}'，期望类型 {type(old).__name__}")
                        return False
                else:
                    val = value
            elif isinstance(old, list) and isinstance(value, str):
                try:
                    parsed = json.loads(value)
                    if not isinstance(parsed, list):
                        log.error(f"无效的值 '{value}'，期望 JSON 数组")
                        return False
                    val = parsed
                except (json.JSONDecodeError, TypeError):
                    log.error(f"无效的值 '{value}'，期望 JSON 数组")
                    return False
            else:
                val = value
        else:
            val = value
        target[last] = val
        return True

    @classmethod
    def set_value(cls, key_path: str, value):
        """按点分隔路径设置配置值，如 notify.smtp_to 或 low_battery_threshold"""
        cfg = cls.load()
        if cls._apply_value(cfg, key_path, value):
            cls.save(cfg)
            log.info(f"配置已更新: {key_path}")

    @classmethod
    def batch_set(cls, changes: dict):
        """批量设置配置值，只写一次文件。changes: {key_path: value, ...}"""
        cfg = cls.load()
        for key_path, value in changes.items():
            if cls._apply_value(cfg, key_path, value):
                log.info(f"配置已更新: {key_path}")
        cls.save(cfg)
        log.info(f"批量配置已保存 ({len(changes)} 项)")

    @classmethod
    def show(cls):
        cfg = cls.load()
        hosts = RemoteHostsManager.load()
        print("╔═══════════════════════════════════════╗")
        print("║         UPS 控制程序 — 配置           ║")
        print("╚═══════════════════════════════════════╝")
        for k, v in cfg.items():
            if k == "notify":
                if v.get("enabled"):
                    print(f"  notify:  已启用, webhook={v.get('webhook_url','') or '未配置'}, smtp={v.get('smtp_host','') or '未配置'}:{v.get('smtp_port','')}")
                else:
                    print("  notify:  通知功能未启用")
            else:
                print(f"  {k}:  {v}")
        print()
        print("╔═══════════════════════════════════════╗")
        print("║         远程主机列表                   ║")
        print("╚═══════════════════════════════════════╝")
        if hosts:
            for h in hosts:
                status = "✅" if h.get("enabled") else "⏸"
                typ = h.get("type", "?").ljust(10)
                print(f"  {status} [{typ}] {h['name']} ({h['host']}:{h.get('port',22)})")
        else:
            print("  （无远程主机）")
        print(f"\n  配置文件路径: {CONFIG_FILE}")
        print(f"  远程主机文件: {REMOTE_HOSTS_FILE}")


# ============================================================
#  HistoryManager — 事件历史管理
# ============================================================

class HistoryManager:
    """UPS 事件历史记录管理"""

    MAX_DEFAULT = 1000

    @classmethod
    def load(cls) -> list:
        if HISTORY_FILE.exists():
            try:
                return json.loads(HISTORY_FILE.read_text())
            except Exception:
                return []
        return []

    @classmethod
    def save(cls, events: list):
        cfg = UpsConfig.load()
        max_items = cfg.get("history_max", cls.MAX_DEFAULT)
        events = events[-max_items:]
        tmp = HISTORY_FILE.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(events, indent=2, ensure_ascii=False))
        os.replace(tmp, HISTORY_FILE)

    @classmethod
    def add(cls, event_type: str, message: str, data: dict = None):
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        lock_file = HISTORY_FILE.with_suffix(".lock")
        try:
            with open(lock_file, "w") as lockf:
                fcntl.flock(lockf, fcntl.LOCK_EX)
                try:
                    events = cls.load()
                    events.append({
                        "time": datetime.now().isoformat(),
                        "type": event_type,
                        "message": message,
                        "data": data or {},
                    })
                    cls.save(events)
                finally:
                    fcntl.flock(lockf, fcntl.LOCK_UN)
        except Exception as e:
            log.error(f"写入历史记录失败: {e}")
            return
        log.info(f"[{event_type}] {message}")

    @classmethod
    def show(cls, limit=20):
        events = cls.load()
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
#  Notifier — 桌面通知 + 通知队列
# ============================================================

class Notifier:
    """发送桌面通知并写入通知队列"""
    _last_webhook_time: Dict[str, float] = {}

    @classmethod
    def send(cls, msg_type: str, message: str, info: Optional["UPSInfo"] = None):
        cfg = UpsConfig.load().get("notify", {})
        if not cfg.get("enabled", False):
            return

        # 桌面弹窗
        try:
            subprocess.run(
                ["notify-send", "-u", "critical", "-t", "10000",
                 f"UPS {msg_type}", message],
                timeout=5,
            )
        except Exception:
            pass

        # 邮件通知
        cls._send_email(msg_type, message)

        # Webhook 通知（微信/钉钉/企业微信等）
        cls._send_webhook(msg_type, message, info)

        # 写入队列文件（读-改-写全程加锁，避免与 debug_queue.py 竞态）
        try:
            NOTIFY_QUEUE.parent.mkdir(parents=True, exist_ok=True)
            with open(NOTIFY_QUEUE, "a+") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                try:
                    f.seek(0)
                    content = f.read() or "[]"
                    try:
                        queue = json.loads(content)
                    except json.JSONDecodeError:
                        queue = []
                    queue.append({
                        "time": datetime.now().isoformat(),
                        "type": msg_type,
                        "message": message,
                    })
                    queue = queue[-20:]
                    tmp = NOTIFY_QUEUE.with_suffix(f".tmp.{os.getpid()}")
                    tmp.write_text(json.dumps(queue, ensure_ascii=False, indent=2))
                    os.replace(tmp, NOTIFY_QUEUE)
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)
        except Exception as e:
            log.error(f"写入通知队列失败: {e}")

    @classmethod
    def _send_email(cls, msg_type: str, message: str):
        """发送邮件通知"""
        cfg = UpsConfig.load().get("notify", {})
        if not cfg.get("smtp_host") or not cfg.get("smtp_to"):
            return
        server = None
        try:
            subject = f"[UPS {msg_type}] {message.split(chr(10))[0] if message else msg_type}"
            msg = MIMEText(message, "plain", "utf-8")
            msg["Subject"] = subject
            from_addr = cfg.get("smtp_user", "").strip() or cfg["smtp_to"].split(",")[0].strip()
            msg["From"] = from_addr
            msg["To"] = cfg["smtp_to"]

            smtp_host = cfg["smtp_host"]
            smtp_port = cfg.get("smtp_port", 587)
            if cfg.get("smtp_starttls", True):
                server = smtplib.SMTP(smtp_host, smtp_port, timeout=15)
                server.starttls()
            else:
                server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15)

            user = cfg.get("smtp_user", "").strip()
            if not user:
                user = cfg["smtp_to"].split(",")[0].strip()
            passwd = cfg.get("smtp_pass", "").strip()
            if user and passwd:
                server.login(user, passwd)
            to_addrs = [a.strip() for a in cfg["smtp_to"].split(",") if a.strip()]
            server.sendmail(user, to_addrs, msg.as_string())
        except Exception as e:
            log.error(f"邮件发送失败: {e}")
        finally:
            if server:
                try:
                    server.quit()
                except Exception:
                    pass

    @classmethod
    def _send_webhook(cls, msg_type: str, message: str, info: Optional["UPSInfo"] = None):
        """发送 Webhook 通知（微信/钉钉/企业微信机器人等）"""
        cfg = UpsConfig.load().get("notify", {})
        webhook_url = cfg.get("webhook_url", "")
        if not webhook_url:
            return

        # 同类型消息限流（防抖动）
        cooldown = int(cfg.get("webhook_cooldown", 30))
        if cooldown > 0:
            now = time.time()
            last = cls._last_webhook_time.get(msg_type, 0)
            if now - last < cooldown:
                return
            cls._last_webhook_time[msg_type] = now

        # 构建动态字段
        extra = {}
        if info:
            extra["battery_charge"] = f"{info.battery_charge:.0f}"
            extra["runtime"] = f"{info.runtime_seconds:.0f}"
            extra["load"] = f"{info.load_percent:.0f}"
            extra["input_voltage"] = f"{info.input_voltage:.1f}"
            extra["output_voltage"] = f"{info.output_voltage:.1f}"
            extra["battery_voltage"] = f"{info.battery_voltage:.1f}"

        try:
            template_str = cfg.get("webhook_payload_template",
                '{"msgtype": "text", "text": {"content": "【UPS {msg_type}】\\n{message}"}}')
            template = json.loads(template_str)

            def _replace(obj):
                if isinstance(obj, str):
                    s = obj.replace("{msg_type}", msg_type).replace("{message}", message)
                    for k, v in extra.items():
                        s = s.replace(f"{{{k}}}", v)
                    return s
                if isinstance(obj, dict):
                    return {k: _replace(v) for k, v in obj.items()}
                if isinstance(obj, list):
                    return [_replace(v) for v in obj]
                return obj

            payload = json.dumps(_replace(template), ensure_ascii=False).encode()
            req = urllib.request.Request(webhook_url, data=payload,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception as e:
            log.error(f"Webhook 通知发送失败: {e}")

# ============================================================
#  RemoteHostsManager — 远程主机管理
# ============================================================

class RemoteHostsManager:
    """远程主机关机配置管理

    .ups_remote_hosts.json 格式:
      {
        "hosts": [{...}, ...]
      }
    兼容旧格式（纯列表），自动迁移。
    """

    _cache: Optional[dict] = None

    @classmethod
    def _load_raw(cls) -> dict:
        if cls._cache is not None:
            return cls._cache
        if REMOTE_HOSTS_FILE.exists():
            try:
                data = json.loads(REMOTE_HOSTS_FILE.read_text())
                if isinstance(data, list):
                    # 旧格式自动迁移
                    data = {"hosts": data}
                    cls._save_raw(data)
                cls._cache = data
                return data
            except Exception as e:
                log.warning(f"远程主机文件读取失败: {e}")
        default = {"hosts": []}
        cls._cache = default
        return default

    @classmethod
    def _save_raw(cls, data: dict):
        cls._cache = data
        tmp = REMOTE_HOSTS_FILE.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        os.replace(tmp, REMOTE_HOSTS_FILE)

    @classmethod
    def load(cls) -> list:
        return cls._load_raw().get("hosts", [])

    @classmethod
    def save(cls, hosts: list):
        data = cls._load_raw()
        data["hosts"] = hosts
        cls._save_raw(data)
        log.info(f"远程主机配置已保存到 {REMOTE_HOSTS_FILE}")

    @classmethod
    def add_interactive(cls):
        """交互式添加远程主机"""
        hosts = cls.load()
        print("╔═══════════════════════════════════════╗")
        print("║         添加远程主机                   ║")
        print("╚═══════════════════════════════════════╝")
        name = input("  名称: ").strip()
        if not name:
            print("  ❌ 名称不能为空")
            return
        if any(h["name"] == name for h in hosts):
            print(f"  ❌ 主机 '{name}' 已存在")
            return

        host = input("  主机地址 (IP/域名): ").strip()
        if not host:
            print("  ❌ 主机地址不能为空")
            return

        port_str = input("  SSH 端口 (默认 22): ").strip()
        port = int(port_str) if port_str else 22

        user = input("  SSH 用户名: ").strip()
        if not user:
            print("  ❌ 用户名不能为空")
            return

        ssh_key = input("  SSH 私钥路径 (默认 ~/.ssh/id_rsa): ").strip() or "~/.ssh/id_rsa"

        print("  系统类型:")
        print("    1) windows    — Windows 系统")
        print("    2) synology   — 群晖 NAS")
        print("    3) linux      — 通用 Linux")
        type_choice = input("  选择 (1/2/3, 默认 3): ").strip() or "3"
        type_map = {"1": "windows", "2": "synology", "3": "linux"}
        host_type = type_map.get(type_choice, "linux")

        custom_cmd = input("  自定义关机命令（留空按 type 自动选择）: ").strip() or ""

        delay_str = input("  关机延时秒数（收到指令后等待 N 秒关机，默认 0）: ").strip()
        shutdown_delay = int(delay_str) if delay_str else 0

        mac = input("  MAC 地址（可留空，用于 WOL 唤醒，格式 XX:XX:XX:XX:XX:XX）: ").strip() or ""

        entry = {
            "name": name,
            "host": host,
            "port": port,
            "user": user,
            "ssh_key": ssh_key,
            "type": host_type,
            "enabled": True,
            "shutdown_delay": shutdown_delay,
        }
        if mac:
            entry["mac"] = mac
        if custom_cmd:
            entry["shutdown_cmd"] = custom_cmd

        hosts.append(entry)
        cls.save(hosts)
        print(f"  ✅ 主机 '{name}' 已添加")

    @classmethod
    def remove(cls, identifier: str):
        """按名称或序号删除远程主机"""
        hosts = cls.load()
        if not hosts:
            print("  ❌ 没有远程主机")
            return

        # 先按名称匹配
        matched = [h for h in hosts if h["name"] == identifier]
        if matched:
            hosts.remove(matched[0])
            cls.save(hosts)
            print(f"  ✅ 已删除主机 '{identifier}'")
            return

        # 再按序号匹配
        try:
            idx = int(identifier) - 1
            if 0 <= idx < len(hosts):
                removed = hosts.pop(idx)
                cls.save(hosts)
                print(f"  ✅ 已删除主机 '{removed['name']}' (序号 {identifier})")
                return
        except ValueError:
            pass

        print(f"  ❌ 未找到主机 '{identifier}'")

    @classmethod
    def set_enabled(cls, identifier: str, enabled: bool):
        """按名称或序号启用/禁用远程主机"""
        hosts = cls.load()
        if not hosts:
            print("  ❌ 没有远程主机")
            return

        idx = None
        try:
            idx = int(identifier) - 1
            if 0 <= idx < len(hosts):
                hosts[idx]["enabled"] = enabled
                cls.save(hosts)
                action = "已启用" if enabled else "已禁用"
                print(f"  ✅ 主机 '{hosts[idx]['name']}' {action}")
                return
        except ValueError:
            pass

        # 按名称匹配
        matched = [h for h in hosts if h["name"] == identifier]
        if matched:
            matched[0]["enabled"] = enabled
            cls.save(hosts)
            action = "已启用" if enabled else "已禁用"
            print(f"  ✅ 主机 '{identifier}' {action}")
            return

        print(f"  ❌ 未找到主机 '{identifier}'")

    @classmethod
    def list_hosts(cls):
        """列出所有远程主机"""
        hosts = cls.load()
        print("╔══════════════════════════════════════════════════════╗")
        print("║              远程主机列表                           ║")
        print("╚══════════════════════════════════════════════════════╝")
        if not hosts:
            print("  （无远程主机）")
            print()
            print("  添加主机:")
            print("    python3 ups_control.py remote-hosts add")
            return

        for i, h in enumerate(hosts, 1):
            status = "✅ 启用" if h.get("enabled") else "⏸ 禁用"
            typ = h.get("type", "?").ljust(10)
            cmd = h.get("shutdown_cmd", "") or DEFAULT_REMOTE_CMDS.get(h.get("type", ""), "")
            host_delay = h.get("shutdown_delay", 0)
            print(f"  [{i}] {h['name']}")
            print(f"      主机:     {h['host']}:{h.get('port',22)}")
            print(f"      用户:     {h['user']}")
            print(f"      类型:     {typ}   {status}")
            print(f"      SSH 密钥: {h.get('ssh_key','')}")
            print(f"      关机命令: {cmd}")
            print(f"      关机延时: {host_delay}s（收到指令后等待）")
            if h.get("mac"):
                print(f"      MAC 地址: {h['mac']}")
            print()

    @classmethod
    def get_shutdown_cmd(cls, host: dict) -> str:
        """获取主机的关机命令"""
        cmd = host.get("shutdown_cmd", "")
        if cmd:
            return cmd
        return DEFAULT_REMOTE_CMDS.get(host.get("type", "linux"), "sudo poweroff")

    @classmethod
    def get_enabled(cls) -> list:
        """获取所有启用的远程主机"""
        return [h for h in cls.load() if h.get("enabled", True)]


# ============================================================
#  UPS 数据结构
# ============================================================

def _format_runtime(seconds: float) -> str:
    """将秒数格式化为人类可读字符串: 1h02m / 5m30s"""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


class UPSInfo:
    """统一 UPS 数据结构"""

    def __init__(self):
        self.online: bool = False
        self.battery_charge: float = 0
        self.battery_voltage: float = 0
        self.input_voltage: float = 0
        self.output_voltage: float = 0
        self.load_percent: float = 0
        self.runtime_seconds: float = 0
        self.temperature: float = 0
        self.model: str = ""
        self.serial: str = ""
        self.raw: dict = {}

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
            lines.append(f"   剩余时间: {_format_runtime(self.runtime_seconds)}")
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


# ============================================================
#  UPS 后端基类
# ============================================================

class UpsBackend:
    """UPS 后端基类"""

    def detect(self) -> bool:
        raise NotImplementedError

    def query(self) -> Optional[UPSInfo]:
        raise NotImplementedError

    @property
    def name(self) -> str:
        return self.__class__.__name__


class UpowerBackend(UpsBackend):
    """通过 upower D-Bus 接口获取 UPS 信息"""

    def __init__(self):
        self._ups_path = None

    def _get_ups_path(self) -> Optional[str]:
        if self._ups_path is not None:
            return self._ups_path or None
        try:
            result = subprocess.run(
                ["upower", "-e"], capture_output=True, text=True, timeout=10
            )
            for line in result.stdout.strip().split("\n"):
                if "ups" in line.lower():
                    self._ups_path = line.strip()
                    return self._ups_path
            self._ups_path = ""
            return None
        except Exception as e:
            self._ups_path = ""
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
                    info.online = val.lower() not in ("discharging", "empty", "pending-discharge")
                elif "percentage" in key:
                    info.battery_charge = float(val.replace("%", "").strip())
                elif "voltage" in key:
                    v = 0.0
                    try:
                        v = float(val.split()[0])
                    except ValueError:
                        pass
                    if "input" in key or "line" in key:
                        info.input_voltage = v
                    elif "output" in key:
                        info.output_voltage = v
                    else:
                        if info.battery_voltage == 0:
                            info.battery_voltage = v
                elif "load" in key:
                    try:
                        info.load_percent = float(val.replace("%", "").strip())
                    except ValueError:
                        pass
                elif "time to empty" in key or "time" in key:
                    try:
                        info.runtime_seconds = float(val.split()[0]) * 3600
                    except ValueError:
                        pass
                elif "temperature" in key:
                    try:
                        info.temperature = float(val.split()[0])
                    except ValueError:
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

    def __init__(self):
        self._binary_cache: Optional[str] = None

    def detect(self) -> bool:
        return bool(shutil.which("apcaccess") or os.path.exists("/usr/sbin/apcaccess"))

    def _binary(self) -> str:
        if self._binary_cache is None:
            self._binary_cache = shutil.which("apcaccess") or "/usr/sbin/apcaccess"
        return self._binary_cache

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
                    # apcupsd 的状态可能带后缀（如 "ONLINE NOBATT"、"ONBATT"、"COMMLOST"），
                    # 不能用精确匹配，否则 "ONLINE NOBATT" 会被误判为停电。
                    s = val.strip().upper()
                    info.online = (
                        s.startswith("ONLINE")
                        or s.startswith("OL")
                        or s.startswith("TRIM")
                        or s.startswith("BOOST")
                    )
                elif key == "BCHARGE":
                    try:
                        v = val.replace("%", "").replace("Percent", "").strip()
                        info.battery_charge = float(v)
                    except ValueError:
                        pass
                elif key == "LINEV":
                    try:
                        info.input_voltage = float(val.split()[0])
                    except (ValueError, IndexError):
                        pass
                elif key == "OUTPUTV":
                    try:
                        info.output_voltage = float(val.split()[0])
                    except (ValueError, IndexError):
                        pass
                elif key == "BATTV":
                    try:
                        info.battery_voltage = float(val.split()[0])
                    except (ValueError, IndexError):
                        pass
                elif key == "LOADPCT":
                    try:
                        v = val.replace("%", "").replace("Percent", "").strip()
                        info.load_percent = float(v)
                    except ValueError:
                        pass
                elif key == "TIMELEFT":
                    try:
                        mins = float(val.split()[0])
                        info.runtime_seconds = mins * 60
                    except (ValueError, IndexError):
                        pass
                elif key == "ITEMP":
                    try:
                        info.temperature = float(val.split()[0])
                    except (ValueError, IndexError):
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

    def __init__(self):
        self._ups_name_cache: Optional[str] = None
        self._ups_name_loaded = False

    def detect(self) -> bool:
        return bool(shutil.which("upsc"))

    def _get_first_ups(self) -> Optional[str]:
        if self._ups_name_loaded:
            return self._ups_name_cache
        try:
            result = subprocess.run(
                ["upsc", "-l"], capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.strip().split("\n"):
                if line.strip():
                    self._ups_name_cache = line.strip()
                    self._ups_name_loaded = True
                    return self._ups_name_cache
        except Exception:
            pass
        self._ups_name_cache = None
        self._ups_name_loaded = True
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
                    except ValueError:
                        pass
                elif key == "input.voltage":
                    try:
                        info.input_voltage = float(val.split()[0])
                    except (ValueError, IndexError):
                        pass
                elif key == "output.voltage":
                    try:
                        info.output_voltage = float(val.split()[0])
                    except (ValueError, IndexError):
                        pass
                elif key == "battery.voltage":
                    try:
                        info.battery_voltage = float(val.split()[0])
                    except (ValueError, IndexError):
                        pass
                elif key == "ups.load":
                    try:
                        info.load_percent = float(val)
                    except ValueError:
                        pass
                elif key == "battery.runtime":
                    try:
                        info.runtime_seconds = float(val)
                    except ValueError:
                        pass
                elif key == "ups.temperature":
                    try:
                        info.temperature = float(val)
                    except ValueError:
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
#  RemoteShutdown — 远程 SSH 关机
# ============================================================

class RemoteShutdown:
    """通过 SSH 远程关闭主机"""

    SSH_BASE = [
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=10",
        "-o", "UserKnownHostsFile=/dev/null",
    ]

    @classmethod
    def _ssh_cmd(cls, host_info: dict, shutdown_cmd: str) -> list:
        """构造 SSH 命令"""
        ssh_key = host_info.get("ssh_key", "~/.ssh/id_rsa")
        if ssh_key.startswith("~/"):
            key_path = str(HOME / ssh_key[2:])
        else:
            key_path = ssh_key
        cmd = [
            "ssh", "-i", key_path,
            "-p", str(host_info.get("port", 22)),
        ] + cls.SSH_BASE + [
            f"{host_info['user']}@{host_info['host']}",
            shutdown_cmd,
        ]
        return cmd

    @classmethod
    def _shutdown_one(cls, host_info: dict) -> Tuple[str, bool, str]:
        """关闭一台远程主机，返回 (name, success, detail)"""
        name = host_info["name"]
        shutdown_cmd = RemoteHostsManager.get_shutdown_cmd(host_info)
        host_type = host_info.get("type", "linux")
        delay = host_info.get("shutdown_delay", 0)
        # Windows 关机命令本身就是异步的，无需 nohup；Linux/Synology 用 nohup 避免 SSH 挂起
        if delay > 0:
            if host_type == "windows":
                bg_cmd = f'cmd /c "timeout /t {delay} /nobreak > nul && {shutdown_cmd}"'
            else:
                bg_cmd = f"nohup sh -c 'sleep {delay} && {shutdown_cmd}' > /dev/null 2>&1 &"
        elif host_type == "windows":
            bg_cmd = shutdown_cmd
        else:
            bg_cmd = f"nohup {shutdown_cmd} > /dev/null 2>&1 &"
        cmd = cls._ssh_cmd(host_info, bg_cmd)
        timeout = UpsConfig.load().get("remote_shutdown_timeout", 30)

        try:
            if delay > 0:
                log.info(f"  ⏳ {name} 延迟 {delay}s 后关机...")
            log.info(f"  🔌 发送关机指令 → {name}: {shutdown_cmd}")
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout
            )
            if result.returncode == 0:
                log.info(f"  ✅ {name} 关机指令已发送")
                return (name, True, "OK")
            else:
                err = result.stderr.strip() or result.stdout.strip() or "未知错误"
                log.warning(f"  ⚠ {name} 关机指令返回非零: {err}")
                return (name, False, err[:200])
        except subprocess.TimeoutExpired:
            log.warning(f"  ⚠ {name} 关机指令超时 ({timeout}s)")
            return (name, False, f"超时 ({timeout}s)")
        except FileNotFoundError:
            log.error(f"  ❌ SSH 命令未找到，请安装 openssh-client")
            return (name, False, "SSH 未安装")
        except Exception as e:
            log.error(f"  ❌ {name} 关机失败: {e}")
            return (name, False, str(e)[:200])

    @classmethod
    def shutdown_all(cls) -> List[Tuple[str, bool, str]]:
        """并行关闭所有启用的远程主机"""
        hosts = RemoteHostsManager.get_enabled()
        if not hosts:
            log.info("没有需要关闭的远程主机")
            return []

        log.info(f"═══ 开始关闭远程主机 ({len(hosts)} 台) ═══")
        results = []

        with ThreadPoolExecutor(max_workers=len(hosts)) as executor:
            futures = {executor.submit(cls._shutdown_one, h): h for h in hosts}
            for future in as_completed(futures):
                try:
                    results.append(future.result())
                except Exception as e:
                    h = futures[future]
                    results.append((h["name"], False, str(e)[:200]))

        # 汇总
        success = sum(1 for r in results if r[1])
        fail = len(results) - success
        log.info(f"远程主机关机汇总: ✅ {success} 成功, ❌ {fail} 失败")
        for name, ok, detail in results:
            icon = "✅" if ok else "❌"
            log.info(f"  {icon} {name}: {detail}")
            HistoryManager.add(
                "REMOTE_SHUTDOWN" if ok else "REMOTE_SHUTDOWN_FAIL",
                f"远程主机 {name}: {'成功' if ok else '失败: ' + detail}",
            )

        return results


# ============================================================
#  UpsController — 控制器
# ============================================================

class UpsController:
    """UPS 控制器 — 统一接口"""

    def __init__(self, config: dict):
        self.config = config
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
            bk = backend_map[user_choice]()
            if bk.detect():
                self._active_backend = bk
                log.info(f"使用指定后端: {bk.name}")
                return
            log.warning(f"指定后端 {user_choice} 不可用，尝试自动检测")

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

    # ----------------------------------------------------------
    #  监控循环
    # ----------------------------------------------------------

    def monitor(self):
        """持续监控 UPS，VM/远程提前关机，宿主机低电量关机"""
        poll = self.config.get("poll_interval", 5)
        low_bat = self.config.get("low_battery_threshold", 20)
        vm_delay = self.config.get("vm_shutdown_delay", self.config.get("vm_shutdown_lead", 30))
        remote_delay = self.config.get("remote_shutdown_delay", self.config.get("remote_shutdown_lead", 30))
        shutdown_order = self.config.get("shutdown_order", "vms_first")

        battery_seconds = 0
        prev_online = True
        first = True
        vms_shutdown_triggered = False
        remote_shutdown_triggered = False
        query_failures = 0
        disconnect_notified = False
        # 启动冷静期 + 连续确认计数（防止开机瞬间 apcupsd 未就绪导致误判停电）
        startup_grace_until = time.time() + float(self.config.get("startup_grace_seconds", 120))
        offline_confirm_count = max(1, int(self.config.get("offline_confirm_count", 3)))
        offline_streak = 0

        print("╔══════════════════════════════════════════╗")
        print("║     UPS 监控程序已启动                    ║")
        print("╚══════════════════════════════════════════╝")
        print(f"  后端: {self.backend_name}")
        print(f"  轮询间隔: {poll}s  低电量关机阈值: {low_bat}%")
        print(f"  宿主机: 仅在电池 ≤ {low_bat}% 时关机")
        if self.config.get("shutdown_vms", True):
            print(f"  VM 关机: 停电后 {vm_delay}s")
            if self.config.get("restart_vms_on_ac_restore", True):
                print(f"  VM 重启: 市电恢复后自动启动")
        remote_count = len(RemoteHostsManager.get_enabled())
        if remote_count > 0:
            print(f"  远程主机: {remote_count} 台（停电后 {remote_delay}s SSH 关机）")
        if shutdown_order == "remote_first":
            print(f"  关机顺序: 远程主机 → VM → 宿主机")
        else:
            print(f"  关机顺序: VM → 远程主机 → 宿主机")
        print(f"  按 Ctrl+C 停止监控")
        print()

        # 服务启动时自动 WOL 唤醒已配置的远程主机
        if self.config.get("wol_enabled", False):
            hosts = RemoteHostsManager.get_enabled()
            if any(h.get("type") == "synology" and h.get("mac") for h in hosts):
                log.info("服务启动，发送 WOL 唤醒...")
                self._wake_remote_hosts()
                HistoryManager.add("WOL_BOOT", "服务启动，发送 WOL 魔术包")

        def handle_signal(sig, frame):
            print()
            log.info("收到停止信号，监控循环即将退出...")
            self._stop_monitor = True

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

        self._stop_monitor = False
        config_mtime = CONFIG_FILE.stat().st_mtime if CONFIG_FILE.exists() else 0
        while not self._stop_monitor:
            # 检测配置文件是否被外部修改（如 Web 设置页），有变更时重新加载
            try:
                cur_mtime = CONFIG_FILE.stat().st_mtime
            except OSError:
                cur_mtime = 0
            if cur_mtime != config_mtime:
                config_mtime = cur_mtime
                self.config = UpsConfig.reload()
                poll = self.config.get("poll_interval", 5)
                low_bat = self.config.get("low_battery_threshold", 20)
                vm_delay = self.config.get("vm_shutdown_delay", self.config.get("vm_shutdown_lead", 30))
                remote_delay = self.config.get("remote_shutdown_delay", self.config.get("remote_shutdown_lead", 30))
                shutdown_order = self.config.get("shutdown_order", "vms_first")

            info = self.query()

            if info is None:
                query_failures += 1
                if first:
                    log.error("无法获取 UPS 状态 — 请检查连接")
                    first = False
                if query_failures == 3 and not disconnect_notified:
                    log.error("UPS 连接连续失败 3 次，可能已断开")
                    Notifier.send("连接断开", "⚠ UPS 后端查询连续失败，请检查 USB 连接或 apcaccess 服务")
                    disconnect_notified = True
                time.sleep(poll)
                continue
            first = False
            # 查询成功，重置失败计数
            if disconnect_notified:
                log.info("UPS 连接已恢复")
                Notifier.send("连接恢复", "✅ UPS 后端查询已恢复正常")
            query_failures = 0
            disconnect_notified = False

            now_online = info.online

            # ---- 启动冷静期：开机后 N 秒内只同步状态，绝不触发任何关机动作 ----
            if time.time() < startup_grace_until:
                prev_online = now_online
                time.sleep(poll)
                continue

            # ---- 连续确认：必须连续 N 次读到"电池供电"才认定为真停电 ----
            if now_online:
                offline_streak = 0
            else:
                offline_streak += 1
                if offline_streak < offline_confirm_count:
                    log.info(f"检测到疑似停电 ({offline_streak}/{offline_confirm_count})，等待确认...")
                    time.sleep(poll)
                    continue

            # 状态变化检测
            if prev_online and not now_online:
                HistoryManager.add("POWER_LOST", "⚠ 市电中断，切换到电池供电!", info.to_dict())
                log.warning("⚠ 市电中断！UPS 切换到电池供电")
                Notifier.send("停电", f"⚠ 市电中断！UPS 切换电池供电，电量 ≤{low_bat}% 时关机。当前电量: {info.battery_charge:.0f}%，负载: {info.load_percent:.0f}%", info)
            elif not prev_online and now_online:
                HistoryManager.add("POWER_RESTORED", "✅ 市电已恢复", info.to_dict())
                log.info("✅ 市电已恢复")
                Notifier.send("来电", "✅ 市电已恢复，系统正常运行", info)
                if self.config.get("restart_vms_on_ac_restore", True) and vms_shutdown_triggered:
                    self._start_vms()
                if remote_shutdown_triggered:
                    self._wake_remote_hosts()

            if now_online:
                battery_seconds = 0
                vms_shutdown_triggered = False
                remote_shutdown_triggered = False
                print(f"\r{' ' * 60}\r", end="", flush=True)
                print(f"\r🟢 市电正常 | 电量: {info.battery_charge:.0f}% | "
                      f"负载: {info.load_percent:.0f}% | "
                      f"输入: {info.input_voltage:.1f}V", end="", flush=True)
            else:
                battery_seconds += poll
                print(f"\r{' ' * 60}\r", end="", flush=True)

                # ---- 关机步骤 (根据 shutdown_order 决定先后) ----
                vm_ready = battery_seconds >= max(0, vm_delay)
                remote_ready = battery_seconds >= max(0, remote_delay)

                if shutdown_order == "remote_first":
                    if not remote_shutdown_triggered and remote_ready:
                        remote_shutdown_triggered = self._execute_remote_shutdown()
                    if (self.config.get("shutdown_vms", True)
                            and not vms_shutdown_triggered
                            and vm_ready):
                        self._execute_vm_shutdown(battery_seconds)
                        vms_shutdown_triggered = True
                else:
                    if (self.config.get("shutdown_vms", True)
                            and not vms_shutdown_triggered
                            and vm_ready):
                        self._execute_vm_shutdown(battery_seconds)
                        vms_shutdown_triggered = True
                    if not remote_shutdown_triggered and remote_ready:
                        remote_shutdown_triggered = self._execute_remote_shutdown()

                # ---- 步骤 3: 低电量检查（VM 和远程主机必须已关） ----
                if info.battery_charge <= low_bat:
                    vm_done = vms_shutdown_triggered or not self.config.get("shutdown_vms", True)
                    remote_done = remote_shutdown_triggered or len(RemoteHostsManager.get_enabled()) == 0

                    if not vm_done or not remote_done:
                        # 电量低了但 VM/远程还没关 → 不等计时器，立即触发
                        if not vm_done:
                            log.warning(f"低电量 ({info.battery_charge:.0f}%)，立即关闭虚拟机！")
                            self._shutdown_vms()
                            vms_shutdown_triggered = True
                        if not remote_done:
                            remote_hosts = RemoteHostsManager.get_enabled()
                            if remote_hosts:
                                log.warning(f"低电量 ({info.battery_charge:.0f}%)，立即关闭远程主机！")
                                # 内含"市电必须离线"的硬性校验，市电在线时会被拒绝
                                remote_shutdown_triggered = self._execute_remote_shutdown()
                        # 本轮不关宿主机，等下一轮确认 VM/远程全部关完
                        log.info(f"已触发关机，等待 VM/远程主机完成后下一轮检查")
                    else:
                        log.warning(f"⚠ 电池电量过低 ({info.battery_charge:.0f}%)，VM/远程已关闭，执行宿主机！")
                        HistoryManager.add("LOW_BATTERY", f"电池电量 {info.battery_charge:.0f}%，VM/远程已关闭，触发关机", info.to_dict())
                        Notifier.send("低电量", f"🔋 电池电量过低 ({info.battery_charge:.0f}%)，宿主机立即关机！", info)
                        self._do_shutdown(info)
                        return

                runtime_str = ""
                if info.runtime_seconds > 0:
                    runtime_str = f"续航: {_format_runtime(info.runtime_seconds)} | "

                print(f"\r🔴 电池供电 | 电量: {info.battery_charge:.0f}% | "
                      f"{runtime_str}"
                      f"负载: {info.load_percent:.0f}% | "
                      f"输入: {info.input_voltage:.1f}V", end="", flush=True)

            prev_online = now_online
            time.sleep(poll)

        # 停止循环后的清理
        print()
        HistoryManager.add("STOP", "用户停止监控")
        log.info("监控循环已退出")

    # ----------------------------------------------------------
    #  关机辅助方法
    # ----------------------------------------------------------

    def _execute_vm_shutdown(self, battery_seconds: int):
        """执行 VM 关机（含通知和历史记录）"""
        log.warning(f"═══ 电池供电已达 {battery_seconds}s，关闭虚拟机！═══")
        HistoryManager.add("VMS_SHUTDOWN_START", f"电池供电 {battery_seconds}s，开始关闭虚拟机")
        Notifier.send("关闭VM", f"🖥️ 电池供电 {battery_seconds}s，开始关闭虚拟机...")
        self._shutdown_vms()

    def _mains_offline_confirmed(self, checks: int = 2, gap: float = 2.0) -> bool:
        """★ 远程关机的硬性前提：必须确认市电不在线。

        连续 checks 次查询都必须明确报告"电池供电"；只要出现一次
        市电在线 / 查询失败 / COMMLOST、SELFTEST 等不可信状态，
        就返回 False —— 市电在线时绝不关闭远程主机（NAS 等）。
        """
        for i in range(checks):
            info = self.query()
            if info is None:
                log.warning("远程关机保护：UPS 状态查询失败，拒绝关闭远程主机")
                return False
            status = str(info.raw.get("STATUS", "")).strip().upper()
            if info.online:
                log.warning(f"远程关机保护：市电在线 (STATUS={status or 'N/A'})，拒绝关闭远程主机")
                return False
            s = status.replace(" ", "")
            on_battery = ("ONBATT" in s) or s.startswith("OB") or ("DISCHARG" in s)
            if not on_battery:
                log.warning(
                    f"远程关机保护：UPS 状态不是可靠的电池供电 (STATUS={status or 'N/A'})，拒绝关闭远程主机"
                )
                return False
            if i < checks - 1:
                time.sleep(gap)
        return True

    def _execute_remote_shutdown(self) -> bool:
        """执行远程主机关机（含通知），无远程主机时静默跳过。

        ★ 安全门：只有在确认市电离线后才会真正执行；市电在线时绝不关闭远程主机。
        返回值：True = 已完成或无需执行；False = 因市电在线/状态不可信被拒绝（可重试）。
        """
        remote_hosts = RemoteHostsManager.get_enabled()
        if not remote_hosts:
            return True
        if not self._mains_offline_confirmed():
            log.warning("✋ 已跳过远程主机关机（市电在线或 UPS 状态不可信）")
            HistoryManager.add("REMOTE_SHUTDOWN_SKIPPED", "市电在线/状态未知，已拒绝关闭远程主机")
            Notifier.send("跳过远程关机", "ℹ️ 市电在线，已取消远程主机（NAS 等）关机")
            return False
        log.warning(f"═══ 开始关闭远程主机 ({len(remote_hosts)} 台) ═══")
        Notifier.send("关闭远程主机", f"🌐 开始关闭 {len(remote_hosts)} 台远程主机...")
        RemoteShutdown.shutdown_all()
        low_bat = self.config.get("low_battery_threshold", 20)
        log.info(f"远程主机已全部关闭，宿主机继续运行，等待低电量 ({low_bat}%) 关机")
        return True

    # ----------------------------------------------------------
    #  关机流程
    # ----------------------------------------------------------

    def _do_shutdown(self, info: UPSInfo):
        """执行宿主机本机关机（VM 和远程主机已在 monitor 循环中提前关闭）"""
        # 通知所有登录用户
        try:
            subprocess.run(
                ["wall", "⚠ 系统即将关机（UPS 电池供电超时/低电量）"],
                capture_output=True, timeout=5
            )
        except Exception:
            pass

        log.info("等待 10 秒后关机（期间检测市电恢复）...")
        for _ in range(10):
            time.sleep(1)
            check = self.query()
            if check and check.online:
                log.info("✅ 市电已恢复，取消关机！")
                HistoryManager.add("SHUTDOWN_CANCELLED", "市电在关机等待期间恢复，取消关机")
                Notifier.send("取消关机", "✅ 市电已恢复，宿主机不关机")
                return

        cmd = self.config.get("shutdown_cmd", "/sbin/shutdown -h now")
        log.info(f"执行关机命令: {cmd}")

        # 尝试主关机命令，失败则尝试备用命令（去重，保持顺序）
        commands = list(dict.fromkeys([cmd, "/sbin/shutdown -h now", "/usr/sbin/shutdown -h now",
                                       "systemctl poweroff", "poweroff"]))

        shutdown_ok = False
        for attempt, shutdown_cmd in enumerate(commands):
            try:
                log.info(f"尝试关机 ({attempt + 1}): {shutdown_cmd}")
                subprocess.run(shlex.split(shutdown_cmd), capture_output=True, timeout=30)
                shutdown_ok = True
                break
            except Exception as e:
                log.error(f"关机命令失败 ({shutdown_cmd}): {e}")

        if not shutdown_ok:
            log.error("所有关机命令均失败！尝试强制断电...")
            try:
                subprocess.run(["systemctl", "poweroff", "-f"], timeout=30)
            except Exception as e:
                log.error(f"强制断电也失败: {e}")

    # ----------------------------------------------------------
    #  VM 关机
    # ----------------------------------------------------------

    def _shutdown_vms(self):
        """关闭所有运行中的虚拟机"""
        vm_names = self.config.get("vm_names", [])
        if not vm_names:
            # vm_names 为空时，检查是否是用户显式设为空列表（"不关任何 VM"）
            try:
                raw = json.loads(CONFIG_FILE.read_text())
                if "vm_names" in raw:
                    return  # 用户显式设为 []，不自动检测
            except Exception:
                pass
            try:
                result = subprocess.run(
                    ["virsh", "-c", QEMU_URI, "list", "--state-running", "--name"],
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

        # 第一轮：对所有 VM 发送一次 shutdown 信号
        for name in vm_names:
            try:
                log.info(f"  发送关机信号 → {name}")
                subprocess.run(["virsh", "-c", QEMU_URI, "shutdown", name],
                               capture_output=True, timeout=10)
            except Exception as e:
                log.error(f"  关闭 {name} 失败: {e}")

        # 轮询等待，对卡住的 VM 补发 shutdown
        timeout = self.config.get("vm_shutdown_timeout", 30)
        log.info(f"等待虚拟机完全关闭（最长 {timeout}s）...")
        deadline = time.time() + timeout
        retried: set = set()
        while time.time() < deadline:
            try:
                result = subprocess.run(
                    ["virsh", "-c", QEMU_URI, "list", "--state-running", "--name"],
                    capture_output=True, text=True, timeout=10
                )
                still_running = [n.strip() for n in result.stdout.strip().split("\n") if n.strip()]
            except Exception:
                time.sleep(2)
                continue

            if not still_running:
                log.info("所有虚拟机已关闭 ✅")
                HistoryManager.add("VMS_SHUTDOWN", f"虚拟机已全部关闭: {', '.join(vm_names)}")
                Notifier.send("VM已关闭", f"✅ 虚拟机已全部关闭: {', '.join(vm_names)}")
                return

            # 对还没关掉的 VM 补发一次 shutdown（仅一次）
            for name in still_running:
                if name not in retried:
                    log.info(f"  补发关机信号 → {name}")
                    try:
                        subprocess.run(["virsh", "-c", QEMU_URI, "shutdown", name],
                                       capture_output=True, timeout=10)
                    except Exception:
                        pass
                    retried.add(name)

            time.sleep(2)

        # 超时强制关闭仍在运行的 VM
        try:
            result = subprocess.run(
                ["virsh", "-c", QEMU_URI, "list", "--state-running", "--name"],
                capture_output=True, text=True, timeout=10
            )
            still_running = [n.strip() for n in result.stdout.strip().split("\n") if n.strip()]
            for name in still_running:
                log.warning(f"  {name} 未正常关闭，强制断电...")
                subprocess.run(["virsh", "-c", QEMU_URI, "destroy", name],
                               capture_output=True, timeout=10)
            if still_running:
                HistoryManager.add("VMS_FORCE_SHUTDOWN", f"强制关闭虚拟机: {', '.join(still_running)}")
                Notifier.send("强制关VM", f"⚠ 超时未正常关闭，强制断电: {', '.join(still_running)}")
        except Exception:
            pass

    # ----------------------------------------------------------
    #  VM 自动启动（恢复供电后）
    # ----------------------------------------------------------

    def _start_vms(self):
        """恢复供电后自动启动虚拟机（优先 vm_auto_start_names，否则回退 vm_names）"""
        vm_names = self.config.get("vm_auto_start_names", [])
        if not vm_names:
            # vm_auto_start_names 为空时，检查是否是用户显式设为空列表
            # （表示"不自动启动任何 VM"），还是未配置需要回退到 vm_names
            try:
                raw = json.loads(CONFIG_FILE.read_text())
                if "vm_auto_start_names" in raw:
                    return  # 用户显式设为 []，不自动启动
            except Exception:
                pass
            vm_names = self.config.get("vm_names", [])
            if not vm_names:
                return

        log.info(f"市电已恢复，尝试启动虚拟机: {', '.join(vm_names)}")
        started = []
        for name in vm_names:
            try:
                result = subprocess.run(
                    ["virsh", "-c", QEMU_URI, "start", name],
                    capture_output=True, text=True, timeout=10
                )
                if result.returncode == 0:
                    log.info(f"  ✅ VM {name} 已启动")
                    HistoryManager.add(f"VM_START_{name}", f"虚拟机 {name} 已启动（市电恢复）")
                    started.append(name)
                else:
                    err = result.stderr.strip()
                    log.warning(f"  ⚠ VM {name} 启动失败: {err}")
            except Exception as e:
                log.error(f"  ❌ VM {name} 启动异常: {e}")
        if started:
            Notifier.send("VM已启动", f"🖥️ 市电已恢复，已启动虚拟机: {', '.join(started)}")

    # ----------------------------------------------------------
    #  WOL 唤醒（市电恢复后）
    # ----------------------------------------------------------

    def _wake_remote_hosts(self):
        """市电恢复后发送 WOL 魔术包唤醒已配置的远程主机"""
        if not self.config.get("wol_enabled", False):
            return

        hosts = RemoteHostsManager.get_enabled()
        targets = [h for h in hosts if h.get("type") == "synology" and h.get("mac")]
        if not targets:
            return

        # 收集物理网口
        wol_ifs = self.config.get("wol_interfaces", [])
        if wol_ifs:
            # 白名单模式
            phys_ifs = [n for n in wol_ifs if os.path.isdir(f"/sys/class/net/{n}")]
        else:
            # 自动检测：优先选有 device 符号链接的物理网口
            phys_ifs = []
            skip_pfx = ("lo", "virbr", "docker", "veth", "br-", "vnet", "bonding_")
            for ifname in sorted(os.listdir("/sys/class/net")):
                if any(ifname.startswith(p) for p in skip_pfx):
                    continue
                if not os.path.isdir(f"/sys/class/net/{ifname}"):
                    continue
                # 有 device 符号链接的是物理设备（PCI/USB 网卡）
                if os.path.islink(f"/sys/class/net/{ifname}/device"):
                    phys_ifs.append(ifname)
            # 回退：如果没找到物理设备，用黑名单过滤后的全部接口
            if not phys_ifs:
                skip_pfx = ("lo", "virbr", "docker", "veth", "br-", "vnet", "bonding_")
                for ifname in sorted(os.listdir("/sys/class/net")):
                    if any(ifname.startswith(p) for p in skip_pfx):
                        continue
                    if not os.path.isdir(f"/sys/class/net/{ifname}"):
                        continue
                    phys_ifs.append(ifname)
        broadcast = self.config.get("wol_broadcast", "255.255.255.255")
        log.info(f"发送 WOL 魔术包（网口: {', '.join(phys_ifs) or '无'}，广播: {broadcast}）...")
        for h in targets:
            mac = h["mac"]
            try:
                # 魔术包: 6 字节 0xFF + 16 次 MAC 地址
                addr_bytes = [int(b, 16) for b in mac.split(":")]
                hw_addr = struct.pack("BBBBBB", *addr_bytes)
                packet = b"\xff" * 6 + hw_addr * 16
                for ifname in phys_ifs:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, ifname.encode())
                    sock.sendto(packet, (broadcast, 9))
                    sock.close()
                log.info(f"  ✅ WOL 魔术包已发送 → {h['name']} ({mac})")
                HistoryManager.add("WOL_SENT", f"WOL 魔术包已发送 → {h['name']} ({mac})")
            except Exception as e:
                log.error(f"  ❌ {h['name']} WOL 发送失败: {e}")
                HistoryManager.add("WOL_FAIL", f"WOL 发送失败 → {h['name']}: {e}")

    # ----------------------------------------------------------
    #  仪表盘
    # ----------------------------------------------------------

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
                    bar_len = 40
                    filled = int(info.battery_charge / 100 * bar_len)
                    bar = "█" * filled + "░" * (bar_len - filled)
                    print(f"  电池:     [{bar}] {info.battery_charge:.0f}%")
                    if info.runtime_seconds > 0:
                        print(f"  续航:     {_format_runtime(info.runtime_seconds)}")
                    print(f"  输入电压: {info.input_voltage:.1f}V")
                    print(f"  输出电压: {info.output_voltage:.1f}V")
                    print(f"  电池电压: {info.battery_voltage:.1f}V")
                    load_filled = int(info.load_percent / 100 * bar_len)
                    load_bar = "█" * load_filled + "░" * (bar_len - load_filled)
                    print(f"  负载:     [{load_bar}] {info.load_percent:.1f}%")
                    if info.temperature > 0:
                        print(f"  温度:     {info.temperature:.0f}°C")
                print(f"\n  刷新间隔: 2s  | 按 Ctrl+C 退出")
                time.sleep(2)
        except KeyboardInterrupt:
            print("\n  仪表盘已退出")


# ============================================================
#  systemd 服务安装
# ============================================================

def install_service():
    """安装 systemd 系统级监控服务（需要 root 权限）"""
    script_path = os.path.abspath(__file__)

    service_content = f"""[Unit]
Description=APC UPS Control Service (BK650M2-CH)
After=network.target
Conflicts=shutdown.target
Before=shutdown.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 {script_path} monitor
Restart=always
RestartSec=10
TimeoutStopSec=120
KillMode=process

[Install]
WantedBy=multi-user.target
"""

    service_dir = Path("/etc/systemd/system")
    service_path = service_dir / "ups-control.service"

    if os.geteuid() != 0:
        print("❌ 安装系统服务需要 root 权限，请使用 sudo 运行")
        print(f"   sudo python3 {script_path} install")
        print()
        print("或者手动创建用户级服务:")
        user_dir = HOME / ".config/systemd/user"
        user_dir.mkdir(parents=True, exist_ok=True)
        user_path = user_dir / "ups-control.service"
        user_path.write_text(service_content)
        print(f"   ✅ 已创建用户级服务: {user_path}")
        print(f"   systemctl --user daemon-reload")
        print(f"   systemctl --user enable ups-control.service")
        print(f"   systemctl --user start ups-control.service")
        print()
        print(f"   ⚠ 注意: 用户级服务可能无权执行关机命令")
        return

    service_path.write_text(service_content)
    print(f"✅ 系统级 systemd 服务已创建: {service_path}")
    print()
    print("启用并启动服务:")
    print(f"  sudo systemctl daemon-reload")
    print(f"  sudo systemctl enable ups-control.service")
    print(f"  sudo systemctl start ups-control.service")
    print()
    print("查看状态/日志:")
    print(f"  sudo systemctl status ups-control.service")
    print(f"  sudo journalctl -u ups-control.service -f")


# ============================================================
#  Web 状态页
# ============================================================

# ============================================================
#  Web 设置页 HTML
# ============================================================

SETTINGS_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UPS 设置</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
         background: #0f172a; color: #e2e8f0; min-height: 100vh; padding: 20px; }
  .container { max-width: 640px; margin: 0 auto; }
  h1 { font-size: 1.5rem; color: #38bdf8; margin-bottom: 4px; }
  .subtitle { color: #94a3b8; font-size: 0.9rem; margin-bottom: 24px; }
  .back-link { color: #64748b; text-decoration: none; font-size: 0.9rem; }
  .back-link:hover { color: #38bdf8; }
  .section { background: #1e293b; border-radius: 12px; padding: 20px; margin-bottom: 16px; }
  .section-title { font-size: 0.85rem; color: #38bdf8; font-weight: 600; margin-bottom: 16px;
                   text-transform: uppercase; letter-spacing: 0.5px; }
  .field { display: flex; justify-content: space-between; align-items: center;
           padding: 10px 0; border-bottom: 1px solid #334155; }
  .field:last-child { border-bottom: none; }
  .field-label { color: #94a3b8; font-size: 0.9rem; flex: 1; }
  .field input[type="text"], .field input[type="number"], .field select {
    background: #334155; border: 1px solid #475569; border-radius: 6px;
    color: #e2e8f0; padding: 6px 10px; font-size: 0.85rem; width: 200px; text-align: right; }
  .field input[type="text"]:focus, .field input[type="number"]:focus, .field select:focus {
    outline: none; border-color: #38bdf8; }
  .field select { cursor: pointer; }
  .toggle { position: relative; width: 44px; height: 24px; flex-shrink: 0; }
  .toggle input { opacity: 0; width: 0; height: 0; }
  .toggle .slider { position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0;
                     background: #475569; border-radius: 24px; transition: 0.3s; }
  .toggle .slider::before { content: ""; position: absolute; height: 18px; width: 18px;
    left: 3px; bottom: 3px; background: #e2e8f0; border-radius: 50%; transition: 0.3s; }
  .toggle input:checked + .slider { background: #22c55e; }
  .toggle input:checked + .slider::before { transform: translateX(20px); }
  .actions { display: flex; gap: 12px; margin-top: 16px; }
  .btn { padding: 10px 24px; border: none; border-radius: 8px; font-size: 0.9rem;
         cursor: pointer; font-weight: 600; }
  .btn-primary { background: #38bdf8; color: #0f172a; }
  .btn-primary:hover { background: #7dd3fc; }
  .btn-secondary { background: #334155; color: #e2e8f0; }
  .btn-secondary:hover { background: #475569; }
  .toast { position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%);
    background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 12px 24px;
    font-size: 0.9rem; display: none; z-index: 100; }
  .toast.success { border-color: #22c55e; color: #4ade80; }
  .toast.error { border-color: #ef4444; color: #f87171; }
  .loading { text-align: center; color: #64748b; padding: 40px; }
</style>
</head>
<body>
<div class="container">
  <a href="/" class="back-link">← 返回状态页</a>
  <h1>⚙️ UPS 设置</h1>
  <div class="subtitle">修改配置后点击保存</div>
  <div id="form"></div>
</div>
<div id="toast" class="toast"></div>
<script>
const FIELDS = [
  {key:"backend", label:"UPS 后端", type:"select", opts:["auto","apcaccess","upower","nut"]},
  {key:"poll_interval", label:"轮询间隔（秒）", type:"number"},
  {key:"history_max", label:"历史记录最大条数", type:"number"},
  {sep:true, label:"关机设置"},
  {key:"low_battery_threshold", label:"低电量关机阈值（%）", type:"number"},
  {key:"shutdown_vms", label:"停电时关闭虚拟机", type:"bool"},
  {key:"vm_shutdown_delay", label:"VM 关机延迟（停电后秒数）", type:"number"},
  {key:"vm_shutdown_timeout", label:"VM 关机等待超时（秒）", type:"number"},
  {key:"remote_shutdown_delay", label:"远程主机关机延迟（停电后秒数）", type:"number"},
  {key:"shutdown_order", label:"关机顺序", type:"select", opts:["vms_first","remote_first"]},
  {key:"remote_shutdown_timeout", label:"远程主机关机超时（秒）", type:"number"},
  {key:"shutdown_cmd", label:"宿主机自定义关机命令", type:"text"},
  {sep:true, label:"市电恢复"},
  {key:"restart_vms_on_ac_restore", label:"市电恢复后启动 VM", type:"bool"},
  {key:"vm_names", label:"VM 名称列表（JSON）", type:"text"},
  {key:"vm_auto_start_names", label:"自动启动 VM 列表（JSON）", type:"text"},
  {sep:true, label:"WOL 网络唤醒"},
  {key:"wol_enabled", label:"启用 WOL", type:"bool"},
  {key:"wol_interfaces", label:"WOL 网口白名单（JSON 数组）", type:"text"},
  {key:"wol_broadcast", label:"WOL 广播地址", type:"text"},
  {sep:true, label:"通知设置"},
  {key:"notify.enabled", label:"启用通知", type:"bool"},
  {key:"notify.webhook_url", label:"Webhook URL", type:"text"},
  {key:"notify.webhook_cooldown", label:"Webhook 限流间隔（秒）", type:"number"},
  {key:"notify.smtp_host", label:"SMTP 服务器", type:"text"},
  {key:"notify.smtp_port", label:"SMTP 端口", type:"number"},
  {key:"notify.smtp_starttls", label:"SMTP 使用 STARTTLS", type:"bool"},
  {key:"notify.smtp_user", label:"SMTP 用户名", type:"text"},
  {key:"notify.smtp_to", label:"收件人（多个用逗号分隔）", type:"text"},
];

let orig = {};

function fetchFlat(obj, prefix="") {
  let r = {};
  for (const [k,v] of Object.entries(obj)) {
    const pk = prefix ? prefix+"."+k : k;
    if (v && typeof v === "object" && !Array.isArray(v)) Object.assign(r, fetchFlat(v, pk));
    else r[pk] = v;
  }
  return r;
}

function setNested(obj, path, val) {
  const keys = path.split(".");
  let cur = obj;
  for (let i = 0; i < keys.length - 1; i++) {
    if (!(keys[i] in cur)) cur[keys[i]] = {};
    cur = cur[keys[i]];
  }
  cur[keys[keys.length-1]] = val;
}

async function loadConfig() {
  const r = await fetch("/api/config");
  const d = await r.json();
  orig = fetchFlat(d.config || {});
  render();
}

function render() {
  let html = "";
  let curSection = "";
  for (const f of FIELDS) {
    if (f.sep) {
      if (curSection) html += `</div>`;
      curSection = f.label;
      html += `<div class="section"><div class="section-title">${f.label}</div>`;
      continue;
    }
    const val = orig[f.key] ?? "";
    html += `<div class="field"><span class="field-label">${f.label}</span>`;
    if (f.type === "bool") {
      const chk = val ? "checked" : "";
      html += `<label class="toggle"><input type="checkbox" id="f_${f.key}" ${chk}
        onchange="update('${f.key}')"><span class="slider"></span></label>`;
    } else if (f.type === "select") {
      html += `<select id="f_${f.key}" onchange="update('${f.key}')">`;
      for (const o of f.opts) html += `<option value="${o}"${o===val?" selected":""}>${o}</option>`;
      html += `</select>`;
    } else if (f.type === "number") {
      html += `<input type="number" id="f_${f.key}" value="${val}"
        oninput="update('${f.key}')" step="1">`;
    } else {
      const sv = String(val).replace(/"/g,"&quot;");
      html += `<input type="text" id="f_${f.key}" value="${sv}"
        oninput="update('${f.key}')">`;
    }
    html += `</div>`;
  }
  if (curSection) html += `</div>`;
  html += `<div class="actions">
    <button class="btn btn-primary" onclick="save()">💾 保存</button>
    <button class="btn btn-secondary" onclick="loadConfig()">↺ 重置</button>
  </div>`;
  document.getElementById("form").innerHTML = html;
}

function toast(msg, type) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.className = "toast "+type; t.style.display = "block";
  setTimeout(() => t.style.display = "none", 3000);
}

async function save() {
  const changes = {};
  for (const f of FIELDS) {
    if (f.sep) continue;
    const el = document.getElementById("f_"+f.key);
    if (!el) continue;
    let val;
    if (f.type === "bool") val = el.checked;
    else if (f.type === "number") val = parseInt(el.value, 10);
    else if (f.type === "select") val = el.value;
    else val = el.value;
    const oval = orig[f.key];
    const isArr = Array.isArray(oval) || (f.key.includes("names") || f.key === "wol_interfaces");
    if (isArr && typeof val === "string") {
      try { val = JSON.parse(val); } catch(e) { val = val.split(",").map(s=>s.trim()).filter(Boolean); }
    }
    if (JSON.stringify(val) !== JSON.stringify(oval)) {
      changes[f.key] = val;
    }
  }
  if (Object.keys(changes).length === 0) {
    toast("没有需要保存的更改", "error");
    return;
  }
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(changes)
    });
    const d = await r.json();
    if (d.ok) {
      toast("✅ 已保存 " + d.updated.length + " 项配置", "success");
      await loadConfig();
    } else {
      toast("❌ 保存失败: " + (d.error || "未知错误"), "error");
    }
  } catch(e) {
    toast("❌ 连接失败", "error");
  }
}

loadConfig();
</script>
</body>
</html>"""

def serve_web(controller: UpsController, args):
    """启动简易 Web 状态页"""
    port = args.port
    bind = args.bind

    try:
        from http.server import HTTPServer, BaseHTTPRequestHandler

        class UpsHandler(BaseHTTPRequestHandler):

            def _send_json(self, data, status=200):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(json.dumps(data, ensure_ascii=False).encode())

            def _send_html(self, html, status=200):
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode())

            def do_GET(self):
                if self.path == "/api/status":
                    info = self.controller.query()
                    self._send_json(info.to_dict() if info else {"error": "UPS not available"})
                    return

                if self.path.startswith("/api/history"):
                    from urllib.parse import urlparse, parse_qs
                    qs = parse_qs(urlparse(self.path).query)
                    limit = int(qs.get("limit", ["50"])[0])
                    self._send_json({"events": HistoryManager.load()[-limit:]})
                    return

                if self.path == "/api/config":
                    cfg = UpsConfig.load()
                    safe = {k: v for k, v in cfg.items() if k != "_cache"}
                    if "notify" in safe and isinstance(safe["notify"], dict):
                        safe["notify"] = {k: v for k, v in safe["notify"].items()
                                          if k not in ("smtp_pass",)}
                    self._send_json({"config": safe})
                    return

                if self.path == "/settings":
                    self._send_html(SETTINGS_HTML)
                    return

                if self.path == "/favicon.ico":
                    self.send_response(404)
                    self.end_headers()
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
  .card-header { display: flex; justify-content: space-between; align-items: flex-start; }
  h1 { font-size: 1.5rem; margin-bottom: 8px; color: #38bdf8; }
  .subtitle { color: #94a3b8; font-size: 0.9rem; margin-bottom: 24px; }
  .time-display { color: #64748b; font-size: 0.85rem; font-variant-numeric: tabular-nums; white-space: nowrap; }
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
  .section-title { font-size: 1rem; color: #38bdf8; margin-top: 24px; margin-bottom: 8px; }
  .history-item { font-size: 0.8rem; padding: 4px 0; border-bottom: 1px solid #334155; display: flex; justify-content: space-between; }
  .history-item:last-child { border-bottom: none; }
  .history-time { color: #64748b; }
  .history-type { color: #94a3b8; }
  .history-msg { color: #e2e8f0; text-align: right; max-width: 55%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .trend-up { color: #facc15; }
  .trend-down { color: #f87171; }
  .settings-btn { color: #64748b; text-decoration: none; font-size: 1.3rem; cursor: pointer; }
  .settings-btn:hover { color: #38bdf8; }
  .trend-flat { color: #64748b; }
</style>
</head>
<body>
<div class="card">
  <div class="card-header">
    <div>
      <h1>🔋 APC UPS 状态</h1>
      <div class="subtitle">Back-UPS BK650M2-CH</div>
    </div>
    <div style="display:flex;align-items:center;gap:12px;">
      <a href="/settings" class="settings-btn" title="设置">⚙️</a>
      <div class="time-display" id="time">--</div>
    </div>
  </div>
  <div id="status">
    <div class="loading">正在获取数据...</div>
  </div>
  <div class="section-title">最近事件</div>
  <div id="history">
    <div class="loading">加载中...</div>
  </div>
</div>
<script>
let prevCharge = null;
async function fetchHistory() {
  try {
    const r = await fetch('/api/history?limit=10');
    const data = await r.json();
    const events = (data && data.events) || [];
    if (events.length === 0) return;
    document.getElementById('history').innerHTML = events.reverse().map(ev =>
      `<div class="history-item">
        <span class="history-time">${(ev.time||'').slice(0,19)}</span>
        <span class="history-type">[${ev.type}]</span>
        <span class="history-msg" title="${(ev.message||'').replace(/"/g,'&quot;')}">${ev.message||''}</span>
      </div>`
    ).join('');
  } catch(e) {}
}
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
    let trend = '';
    if (prevCharge !== null) {
      if (charge > prevCharge) trend = ' <span class="trend-up">↑</span>';
      else if (charge < prevCharge) trend = ' <span class="trend-down">↓</span>';
      else trend = ' <span class="trend-flat">→</span>';
    }
    prevCharge = charge;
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
      <div class="status-line"><span class="label">电池电量</span><span class="value">${charge}%${trend}</span></div>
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
function updateTime() {
  const now = new Date();
  document.getElementById('time').textContent =
    now.getFullYear()+'-'+
    String(now.getMonth()+1).padStart(2,'0')+'-'+
    String(now.getDate()).padStart(2,'0')+' '+
    String(now.getHours()).padStart(2,'0')+':'+
    String(now.getMinutes()).padStart(2,'0')+':'+
    String(now.getSeconds()).padStart(2,'0');
}
updateTime();
setInterval(updateTime, 1000);
fetchStatus();
fetchHistory();
setInterval(fetchStatus, 3000);
setInterval(fetchHistory, 10000);
</script>
</body>
</html>"""
                self._send_html(html)

            def do_POST(self):
                if self.path == "/api/config":
                    length = int(self.headers.get("Content-Length", 0))
                    body = self.rfile.read(length)
                    try:
                        data = json.loads(body)
                        UpsConfig.batch_set(data)
                        self._send_json({"ok": True, "updated": list(data.keys())})
                    except Exception as e:
                        self._send_json({"ok": False, "error": str(e)}, 400)
                    return
                self._send_json({"error": "not found"}, 404)

        UpsHandler.controller = controller
        server = HTTPServer((bind, port), UpsHandler)
        log.info(f"Web 状态页启动: http://{bind}:{port}")
        log.info(f"API 接口: http://{bind}:{port}/api/status")
        log.info(f"历史 API: http://{bind}:{port}/api/history?limit=50")
        log.info(f"配置管理: http://{bind}:{port}/settings")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            log.info("Web 服务已停止")
            server.server_close()

    except ImportError:
        log.error("无法启动 Web 服务（缺少标准库 http.server）")
    except OSError as e:
        log.error(f"端口 {port} 绑定失败: {e}")


# ============================================================
#  CLI 命令
# ============================================================

def cmd_status(controller: UpsController, args):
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
    if args.json:
        print()
        print("--- JSON ---")
        print(json.dumps(info.to_dict(), indent=2, ensure_ascii=False))


def cmd_monitor(controller: UpsController, args):
    """启动持续监控"""
    if not controller.available:
        log.error("UPS 后端不可用，无法启动监控")
        sys.exit(1)
    controller.monitor()


def cmd_dashboard(controller: UpsController, args):
    """启动实时仪表盘"""
    controller.dashboard()


def cmd_history(controller: UpsController, args):
    """显示历史事件"""
    HistoryManager.show(args.limit)


def cmd_test_notify(controller: UpsController, args):
    """测试通知功能"""
    cfg = UpsConfig.load()
    notify_cfg = cfg.get("notify", {})

    if not notify_cfg.get("enabled"):
        log.info("通知功能未启用，请在配置中启用 notify.enabled")
        return

    # 直接用 Notifier.send 走完整链路（桌面+邮件+webhook+队列）
    Notifier.send("测试", "🧪 UPS 控制程序测试通知")
    log.info("通知测试已完成（桌面弹窗 / 邮件 / Webhook / 队列）")


def cmd_config(args):
    """配置管理"""
    if args.config_cmd == "set":
        if args.value:
            UpsConfig.set_value(args.key, args.value)
        else:
            val = input(f"请输入 {args.key} 的值: ").strip()
            if val:
                UpsConfig.set_value(args.key, val)
            else:
                print("已取消")
    else:
        UpsConfig.show()


def cmd_remote_hosts(args):
    """远程主机管理"""
    if not args.remote_cmd:
        RemoteHostsManager.list_hosts()
        return

    if args.remote_cmd == "list":
        RemoteHostsManager.list_hosts()
    elif args.remote_cmd == "add":
        RemoteHostsManager.add_interactive()
    elif args.remote_cmd == "remove":
        if not args.id:
            print("用法: python3 ups_control.py remote-hosts remove <名称|序号>")
            return
        RemoteHostsManager.remove(args.id)
    elif args.remote_cmd in ("enable", "disable"):
        if not args.id:
            print(f"用法: python3 ups_control.py remote-hosts {args.remote_cmd} <名称|序号>")
            return
        RemoteHostsManager.set_enabled(args.id, args.remote_cmd == "enable")
    else:
        print(f"未知子命令: {args.remote_cmd}")
        print("可用命令: list, add, remove, enable, disable")


# ============================================================
#  主入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="APC Back-UPS BK650M2-CH 控制程序",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="支持后端: upower / apcaccess / NUT (upsc)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="详细日志输出")

    sub = parser.add_subparsers(dest="command", help="可用命令")

    p = sub.add_parser("status", help="查看 UPS 实时状态")
    p.add_argument("-j", "--json", action="store_true", help="JSON 格式输出")

    sub.add_parser("monitor", help="持续监控 UPS 状态（停电超时自动关机）")

    sub.add_parser("dashboard", help="实时仪表盘（每 2 秒刷新）")

    p = sub.add_parser("history", help="显示历史事件")
    p.add_argument("-n", "--limit", type=int, default=20, help="显示条数 (默认 20)")

    p = sub.add_parser("config", help="查看配置")
    cs = p.add_subparsers(dest="config_cmd", help="子命令")
    cp = cs.add_parser("set", help="修改配置值")
    cp.add_argument("key", help="配置键（支持点分隔嵌套，如 notify.smtp_to）")
    cp.add_argument("value", nargs="?", help="配置值（省略时交互式输入）")

    p = sub.add_parser("web", help="启动 Web 状态页和 API")
    p.add_argument("-p", "--port", type=int, default=8081, help="监听端口 (默认 8081)")
    p.add_argument("-b", "--bind", default="127.0.0.1", help="绑定地址 (默认 127.0.0.1)")

    sub.add_parser("install", help="安装 systemd 服务（需要 root）")

    sub.add_parser("test-notify", help="测试通知功能")

    p = sub.add_parser("remote-hosts", help="远程主机管理")
    rsub = p.add_subparsers(dest="remote_cmd", help="子命令")
    rsub.add_parser("list", help="列出远程主机")
    rsub.add_parser("add", help="添加远程主机")
    rp = rsub.add_parser("remove", help="删除远程主机")
    rp.add_argument("id", nargs="?", help="主机名称或序号")
    for cmd in ("enable", "disable"):
        rp = rsub.add_parser(cmd, help=f"{'启用' if cmd == 'enable' else '禁用'}远程主机")
        rp.add_argument("id", nargs="?", help="主机名称或序号")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    cfg = UpsConfig.load()
    if args.verbose:
        log.setLevel(logging.DEBUG)

    # 日志文件（带轮转：单文件 10MB，保留 3 个备份）
    try:
        fh = RotatingFileHandler(
            str(LOG_FILE), maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        log.addHandler(fh)
    except Exception:
        pass

    # 不需要 controller 的命令
    if args.command == "config":
        cmd_config(args)
        return
    if args.command == "remote-hosts":
        cmd_remote_hosts(args)
        return
    if args.command == "install":
        install_service()
        return

    # 需要 controller 的命令
    controller = UpsController(cfg)

    if args.command == "status":
        cmd_status(controller, args)
    elif args.command == "monitor":
        cmd_monitor(controller, args)
    elif args.command == "dashboard":
        cmd_dashboard(controller, args)
    elif args.command == "history":
        cmd_history(controller, args)
    elif args.command == "web":
        serve_web(controller, args)
    elif args.command == "test-notify":
        cmd_test_notify(controller, args)
    else:
        print(f"未知命令: {args.command}")
        parser.print_help()


if __name__ == "__main__":
    main()
