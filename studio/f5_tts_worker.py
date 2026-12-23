#!/usr/bin/env python3
# Copyright (c) 2026 杨冉 (https://github.com/a916791360)
# SPDX-License-Identifier: MIT
"""
OpenScreen Studio · 常驻懒加载 F5-TTS 推理 Worker (V4.0)
- 首次使用时加载模型常驻内存，消除每次试听/出片 10~30 秒冷启动与 1.3GB 权重重复加载开销；
- 闲置超时（默认 600 秒）自动退出释放 RAM / MPS / CUDA 显存；
- 使用专用行前缀 `F5_RES:` 通过 stdout 返回 JSON，完全免疫 PyTorch/tqdm 日志干扰。
"""

import argparse
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from custom_voice_tts import F5TTSEngine

PROTOCOL_PREFIX = "F5_RES:"


def emit_response(payload: dict) -> None:
    line = PROTOCOL_PREFIX + json.dumps(payload, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--idle-timeout", type=int, default=600, help="空闲自动退出秒数")
    args = parser.parse_args()

    idle_timeout = max(60, int(args.idle_timeout or 600))
    engine = F5TTSEngine()
    state = {"last_active": time.monotonic(), "busy": False}
    state_lock = threading.Lock()

    def _idle_watchdog() -> None:
        while True:
            time.sleep(15)
            with state_lock:
                busy = state["busy"]
                idle_s = time.monotonic() - state["last_active"]
            if not busy and idle_s >= idle_timeout:
                os._exit(0)

    threading.Thread(target=_idle_watchdog, name="f5-idle-watchdog", daemon=True).start()
    emit_response({"ok": True, "ready": True, "pid": os.getpid()})

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = ""
        try:
            req = json.loads(line)
            req_id = str(req.get("req_id") or "")
            cmd = str(req.get("cmd") or "").strip()
            with state_lock:
                state["busy"] = True
                state["last_active"] = time.monotonic()

            if cmd == "ping":
                emit_response({"req_id": req_id, "ok": True, "warm": engine.ema_model is not None, "device": engine.device})
            elif cmd == "shutdown":
                emit_response({"req_id": req_id, "ok": True})
                break
            elif cmd == "synthesize":
                text = str(req.get("text") or "")
                out_audio = Path(str(req.get("output_audio") or ""))
                out_srt = Path(str(req.get("output_srt") or ""))
                speed = float(req.get("speed") or 1.0)
                ref_audio = Path(str(req.get("ref_audio"))) if req.get("ref_audio") else None
                ref_text = req.get("ref_text")
                nfe_step = int(req.get("nfe_step") or 16)
                stats = engine.synthesize(
                    text=text,
                    output_audio=out_audio,
                    output_srt=out_srt,
                    speed=speed,
                    ref_audio=ref_audio,
                    ref_text=ref_text,
                    nfe_step=nfe_step,
                )
                emit_response({"req_id": req_id, "ok": True, "stats": stats})
            else:
                emit_response({"req_id": req_id, "ok": False, "error": f"Unknown command: {cmd}"})
        except Exception as e:
            tb_tail = traceback.format_exc().strip().splitlines()[-1] if traceback.format_exc() else str(e)
            emit_response({"req_id": req_id, "ok": False, "error": str(e) or tb_tail})
        finally:
            with state_lock:
                state["busy"] = False
                state["last_active"] = time.monotonic()


if __name__ == "__main__":
    main()
