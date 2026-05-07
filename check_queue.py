#!/usr/bin/env python3
"""
检查 UPS 通知队列，写未发送通知到待发送文件。
Hermes 会话启动时检查该文件并自动发送。
"""
import json
from pathlib import Path

HOME = Path.home()
QUEUE_FILE = HOME / ".ups_notify_queue.json"
SENT_FILE = HOME / ".ups_notify_sent_cron.json"
PENDING_FILE = HOME / ".ups_pending_notify.txt"

RELEVANT_TYPES = {"停电", "来电"}

queue = json.loads(QUEUE_FILE.read_text() or "[]") if QUEUE_FILE.exists() else []
sent = json.loads(SENT_FILE.read_text() or "[]") if SENT_FILE.exists() else []

recent_keys = {f"{e['time']}_{e['type']}" for e in queue}
sent = [s for s in sent if s in recent_keys]

new_messages = []
for entry in queue:
    key = f"{entry['time']}_{entry['type']}"
    if key in sent:
        continue
    etype = entry["type"]
    if etype not in RELEVANT_TYPES:
        sent.append(key)
        continue
    msg = entry["message"]
    time_str = entry["time"][11:19]
    if etype == "来电":
        new_messages.append(f"✅ {time_str} 市电已恢复")
    else:
        new_messages.append(f"⚠️ {time_str} {msg}")
    sent.append(key)

if new_messages:
    PENDING_FILE.write_text("\n".join(new_messages))
else:
    # 如果没有新消息，清空待发送文件
    if PENDING_FILE.exists():
        PENDING_FILE.write_text("")

SENT_FILE.write_text(json.dumps(sent, ensure_ascii=False))
