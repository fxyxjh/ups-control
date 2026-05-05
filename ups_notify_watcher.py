#!/usr/bin/env python3
"""监控 UPS 通知队列，转发到 Hermes（通过文件触发）"""
import json, time, os, signal, sys
from pathlib import Path

QUEUE_FILE = Path.home() / ".ups_notify_queue.json"
SENT_FILE = Path.home() / ".ups_notify_sent.json"
POLL = 10  # 每10秒检查一次

shutdown_flag = False

def _handle_signal(sig, frame):
    global shutdown_flag
    print(f"\n收到信号 {sig}，正在退出...")
    shutdown_flag = True

signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)

last_size = 0

while not shutdown_flag:
    try:
        if QUEUE_FILE.exists():
            current_size = QUEUE_FILE.stat().st_size
            if current_size != last_size and current_size > 2:  # > "[]"
                queue = json.loads(QUEUE_FILE.read_text() or "[]")
                sent = json.loads(SENT_FILE.read_text() or "[]") if SENT_FILE.exists() else []
                
                for entry in queue:
                    key = f"{entry['time']}_{entry['type']}"
                    if key not in sent:
                        # 写入通知触发文件，Hermes 主会话会检测到并发送
                        trigger = Path.home() / ".ups_alert.txt"
                        msg = f"【UPS {entry['type']}】{entry['message']}\n{entry['time']}\n"
                        with open(trigger, "a") as f:
                            f.write(msg)
                        sent.append(key)
                
                SENT_FILE.write_text(json.dumps(sent))
                # 清理已发送的
                recent_keys = {f"{e['time']}_{e['type']}" for e in queue}
                sent = [s for s in sent if s in recent_keys]
                SENT_FILE.write_text(json.dumps(sent))
            
            last_size = current_size
    except Exception as e:
        print(f"Error: {e}")
    
    time.sleep(POLL)
