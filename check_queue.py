#!/usr/bin/env python3
"""
检查 UPS 通知队列，输出尚未发送的停电/来电通知。
供 Hermes cron 任务调用，每 1 分钟执行一次。
"""
import json
from pathlib import Path

HOME = Path.home()
QUEUE_FILE = HOME / ".ups_notify_queue.json"
SENT_FILE = HOME / ".ups_notify_sent_cron.json"

# 只关心的通知类型
RELEVANT_TYPES = {"停电", "来电"}

queue = json.loads(QUEUE_FILE.read_text() or "[]") if QUEUE_FILE.exists() else []
sent = json.loads(SENT_FILE.read_text() or "[]") if SENT_FILE.exists() else []

# 清理 sent 中已不在队列的旧记录（避免文件无限膨胀）
recent_keys = {f"{e['time']}_{e['type']}" for e in queue}
sent = [s for s in sent if s in recent_keys]

new_lines = []
for entry in queue:
    key = f"{entry['time']}_{entry['type']}"
    if key in sent:
        continue
    etype = entry["type"]
    # 只发停电和来电
    if etype not in RELEVANT_TYPES:
        sent.append(key)
        continue
    msg = entry["message"]
    if etype == "来电":
        new_lines.append(f"NOTIFY:【小由】✅ 市电已恢复")
    else:
        new_lines.append(f"NOTIFY:【小由】⚠️ {msg}")
    sent.append(key)

if new_lines:
    for line in new_lines:
        print(line)

# 保存 sent 状态（即使没有新通知也清理旧记录）
SENT_FILE.write_text(json.dumps(sent, ensure_ascii=False))
