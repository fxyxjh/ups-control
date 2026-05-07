#!/usr/bin/env python3
"""Debug the notification queue logic"""
import json
from pathlib import Path

HOME = Path.home()
QUEUE_FILE = HOME / ".ups_notify_queue.json"
SENT_FILE = HOME / ".ups_notify_sent_cron.json"

queue = json.loads(QUEUE_FILE.read_text() or "[]") if QUEUE_FILE.exists() else []
sent = json.loads(SENT_FILE.read_text() or "[]") if SENT_FILE.exists() else []

print(f"Queue: {len(queue)} entries")
print(f"Sent: {len(sent)} entries")

RELEVANT_TYPES = {"停电", "来电"}
recent_keys = {f"{e['time']}_{e['type']}" for e in queue}
sent = [s for s in sent if s in recent_keys]

for entry in queue:
    key = f"{entry['time']}_{entry['type']}"
    if key in sent:
        print(f"  ✓ SENT    {entry['time']} [{entry['type']}] {entry['message'][:50]}")
        continue
    etype = entry["type"]
    if etype in RELEVANT_TYPES:
        print(f"  >>> WOULD SEND  {entry['time']} [{etype}] {entry['message'][:50]}")
    else:
        print(f"  - MARK SKIP {entry['time']} [{etype}] {entry['message'][:50]}")
