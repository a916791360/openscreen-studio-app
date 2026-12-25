#!/usr/bin/env python3
# Copyright (c) 2026 杨冉 (https://github.com/a916791360)
# SPDX-License-Identifier: MIT
"""
OpenScreen Studio · 软件教程自动化视频工作台
Copyright (c) 2026 杨冉 (https://github.com/a916791360)
SPDX-License-Identifier: MIT
Hallmark Macrostructure: 05 · Workbench
Tone: Utilitarian / Technical Slate
Anti-AI-slop design: 零塑料渐变 · 严格时间轴字数拟合 · 精密工业级控制台

运行方式:
  python3 video_tools/studio.py
  (访问 http://localhost:8765)
"""

import atexit
import base64
from collections import OrderedDict
import hmac
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

# 【V4.0 桌面一体版】在导入业务模块前解析 --data-dir / --ffmpeg-dir，确保路径与 FFmpeg 全局生效
def _bootstrap_sidecar_env():
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--data-dir" and i + 1 < len(argv):
            os.environ["OPENSCREEN_STUDIO_DATA_DIR"] = argv[i + 1]
            i += 2
            continue
        if a.startswith("--data-dir="):
            os.environ["OPENSCREEN_STUDIO_DATA_DIR"] = a.split("=", 1)[1]
        elif a == "--ffmpeg-dir" and i + 1 < len(argv):
            os.environ["OPENSCREEN_STUDIO_FFMPEG_DIR"] = argv[i + 1]
            i += 2
            continue
        elif a.startswith("--ffmpeg-dir="):
            os.environ["OPENSCREEN_STUDIO_FFMPEG_DIR"] = a.split("=", 1)[1]
        elif a == "--no-browser":
            os.environ["OPENSCREEN_STUDIO_NO_BROWSER"] = "1"
        i += 1
    ff_dir = os.environ.get("OPENSCREEN_STUDIO_FFMPEG_DIR", "").strip()
    if ff_dir and os.path.isdir(ff_dir):
        os.environ["PATH"] = ff_dir + os.pathsep + os.environ.get("PATH", "")

_bootstrap_sidecar_env()

# 引入我们创建的 AI 解说词引擎与大模型配置管理
from ai_script_generator import (
    atomic_write_json,
    build_openscreen_project_index,
    extract_beats_from_handoff,
    extract_openscreen_beats_with_info,
    adapt_script_to_duration,
    load_llm_config,
    save_llm_config,
    test_llm_connection,
    extract_openscreen_beats,
    analyze_telemetry_phases,
    find_matching_openscreen_project,
    list_available_openscreen_projects,
    generate_script,
    compress_script_to_duration,
    compress_text_to_target,
    translate_srt_bilingual,
    build_bilingual_ass,
    compute_dock_height,
    parse_srt_blocks,
    align_tts_to_phases,
    generate_sync_check_grid,
    get_file_duration,
    get_openscreen_recordings_dir,
    safe_duration,
    CHARS_PER_SECOND,
    WORDS_PER_SECOND
)
from pronunciation_dict import (
    load_custom_pronunciation_rules,
    save_custom_pronunciation_rules,
    get_builtin_preview_list,
    apply_edge_tts_pronunciation,
    restore_srt_after_edge_tts,
)
from subproc_utils import (
    ensure_windows_fontconfig_env,
    hidden_subprocess_kwargs,
    terminate_process_tree,
)

PORT = int(os.environ.get("PORT", 8765))
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("OPENSCREEN_STUDIO_DATA_DIR") or BASE_DIR)
DATA_DIR.mkdir(parents=True, exist_ok=True)
ensure_windows_fontconfig_env(DATA_DIR)
STUDIO_VERSION = "4.0.0"
STUDIO_AUTH_TOKEN = os.environ.get("OPENSCREEN_STUDIO_TOKEN", "").strip()
REGISTERED_MEDIA_FILES = OrderedDict()
REGISTERED_MEDIA_LOCK = threading.Lock()
MAX_REGISTERED_MEDIA = 200
MAX_JSON_BODY_BYTES = 32 * 1024 * 1024
MAX_UPLOAD_BYTES = 4 * 1024 * 1024 * 1024
ALLOWED_VIDEO_UPLOAD_EXTS = {".mp4", ".mov", ".webm", ".mkv"}

def _mask_api_key(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) >= 10:
        return f"{s[:4]}••••{s[-4:]}"
    return "••••"

def register_media_file(raw_path: str):
    try:
        rp = Path(raw_path).resolve()
        if rp.exists() and rp.is_file():
            key = str(rp)
            with REGISTERED_MEDIA_LOCK:
                REGISTERED_MEDIA_FILES[key] = True
                REGISTERED_MEDIA_FILES.move_to_end(key)
                while len(REGISTERED_MEDIA_FILES) > MAX_REGISTERED_MEDIA:
                    REGISTERED_MEDIA_FILES.popitem(last=False)
            return rp
    except Exception:
        pass
    return None

def get_subtitle_font() -> str:
    """根据操作系统选用最优中文字体，避免 Windows/Linux 缺少苹方产生乱码"""
    if sys.platform == 'win32':
        return 'Microsoft YaHei'
    elif sys.platform == 'darwin':
        return 'PingFang SC'
    return 'Noto Sans CJK SC'

def load_voice_ext_config() -> dict:
    """动态读取桌面版扩展配置文件（无需重启 sidecar 即可即时生效）"""
    cfg_path = DATA_DIR / "voice_ext.json"
    if not cfg_path.exists():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def get_custom_tts_python() -> str:
    """跨平台寻找专属音色模型运行环境 (优先读取扩展配置，其次环境变量、数据目录、用户目录与开发目录 .venv_tts)"""
    cfg = load_voice_ext_config()
    linked_py = str(cfg.get("linkedPython") or "").strip()
    if linked_py and Path(linked_py).exists():
        return linked_py
    env_py = os.environ.get("OPENSCREEN_STUDIO_VOICE_PYTHON", "").strip()
    if env_py and Path(env_py).exists():
        return env_py
    roots = [DATA_DIR, Path.home() / ".openscreen-studio", BASE_DIR]
    for root in roots:
        for rel in (
            ".venv_tts/bin/python",
            ".venv_tts/Scripts/python.exe",
            ".venv/bin/python",
            ".venv/Scripts/python.exe",
        ):
            cand = root / rel
            if cand.exists():
                return str(cand)
    return sys.executable

def get_custom_tts_env() -> dict:
    """为 F5-TTS 子进程注入可写数据目录与镜像加速变量"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["OPENSCREEN_STUDIO_DATA_DIR"] = str(DATA_DIR)
    cfg = load_voice_ext_config()
    use_mirror = cfg.get("useMirror", True)
    hf_ep = str(cfg.get("hfEndpoint") or "").strip()
    if use_mirror:
        env["HF_ENDPOINT"] = hf_ep or "https://hf-mirror.com"
    elif "HF_ENDPOINT" in env and not hf_ep:
        env.pop("HF_ENDPOINT", None)
    return env

_TTS_AVAIL_LOCK = threading.Lock()
_TTS_AVAIL_CACHE = {"key": None, "ok": False, "msg": "", "ts": 0.0}

def _path_mtime_safe(p: Path) -> float:
    try:
        return p.stat().st_mtime if p.exists() else 0.0
    except Exception:
        return 0.0

def check_custom_tts_available(force: bool = False) -> tuple:
    """自检本地专属音色推理环境 (PyTorch + F5-TTS)，带指纹缓存，避免每次操作重复冷起 Python"""
    py_bin = get_custom_tts_python()
    if not force and _F5_WORKER.is_alive_for(py_bin):
        return True, ""
    cfg_mtime = _path_mtime_safe(DATA_DIR / "voice_ext.json")
    py_mtime = _path_mtime_safe(Path(py_bin)) if os.path.isabs(py_bin) else 0.0
    venv_mtime = _path_mtime_safe(DATA_DIR / ".venv_tts")
    cache_key = (py_bin, py_mtime, cfg_mtime, venv_mtime)
    now = time.monotonic()
    with _TTS_AVAIL_LOCK:
        if not force and _TTS_AVAIL_CACHE["key"] == cache_key:
            ttl = 120.0 if _TTS_AVAIL_CACHE["ok"] else 10.0
            if (now - _TTS_AVAIL_CACHE["ts"]) < ttl:
                return _TTS_AVAIL_CACHE["ok"], _TTS_AVAIL_CACHE["msg"]
    try:
        res = subprocess.run(
            [py_bin, "-c", "import torch, f5_tts"],
            capture_output=True,
            timeout=25,
            **hidden_subprocess_kwargs(),
        )
        if res.returncode != 0:
            ok, msg = False, "尚未安装专属声音克隆引擎 (PyTorch + F5-TTS)。请点击音色卡片右上角「管理克隆音色 → 扩展引擎」一键安装或关联已有环境，或先使用内置标准音色。"
        else:
            ok, msg = True, ""
    except Exception as e:
        ok, msg = False, f"专属音色环境检查异常: {str(e)}"
    with _TTS_AVAIL_LOCK:
        _TTS_AVAIL_CACHE.update({"key": cache_key, "ok": ok, "msg": msg, "ts": time.monotonic()})
    return ok, msg

_CUSTOM_VOICES_LOCK = threading.Lock()

def read_custom_voices_raw() -> list:
    v_json = CUSTOM_VOICE_DIR / "voices.json"
    if not v_json.exists():
        return []
    try:
        data = json.loads(v_json.read_text(encoding="utf-8"))
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except Exception:
        return []

def write_custom_voices_raw(entries: list) -> None:
    CUSTOM_VOICE_DIR.mkdir(parents=True, exist_ok=True)
    v_json = CUSTOM_VOICE_DIR / "voices.json"
    atomic_write_json(v_json, entries)


class JobCancelledError(RuntimeError):
    pass


_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS = set()


def _popen_group_kwargs() -> dict:
    return hidden_subprocess_kwargs(new_group=True)


def run_tracked_subprocess(
    cmd: list,
    env: dict = None,
    timeout: float = 600.0,
    cancel_event: threading.Event = None,
    job_record: dict = None,
    cwd: str = None,
) -> subprocess.CompletedProcess:
    """带进程组追踪、实时取消与超时清理的子进程执行器，杜绝退出/取消时遗留孤儿 ffmpeg/python 进程"""
    if cancel_event and cancel_event.is_set():
        raise JobCancelledError("用户已取消当前渲染任务")

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_popen_group_kwargs(),
    )
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)
    if job_record is not None:
        job_record["active_proc"] = proc

    out_chunks = []
    err_chunks = []

    def _drain(stream, bucket):
        try:
            if stream:
                bucket.append(stream.read())
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + float(timeout) if timeout else None
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                terminate_process_tree(proc)
                raise JobCancelledError("用户已取消当前渲染任务")
            if deadline is not None and time.monotonic() > deadline:
                terminate_process_tree(proc)
                raise subprocess.TimeoutExpired(cmd, timeout)
            time.sleep(0.15)
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("用户已取消当前渲染任务")
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        return subprocess.CompletedProcess(
            cmd, proc.returncode, "".join(out_chunks), "".join(err_chunks)
        )
    finally:
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.discard(proc)
        if job_record is not None and job_record.get("active_proc") is proc:
            job_record["active_proc"] = None


class PersistentF5WorkerManager:
    """
    【V4.0 常驻懒加载 F5-TTS Worker 管理器】
    - 首次使用时拉起常驻进程并保持 1.3GB 模型权重在显存/内存中；
    - 空闲 10 分钟自动退出释放内存；
    - 取消渲染时立即中断 Worker 进程组，异常时自动重启或降级单次 CLI 执行。
    """

    def __init__(self):
        self._call_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._proc = None
        self._py_bin = None
        self._res_queue = None
        self._stderr_tail = []

    def is_alive_for(self, py_bin: str) -> bool:
        with self._proc_lock:
            return bool(self._proc and self._proc.poll() is None and self._py_bin == py_bin)

    def stop(self) -> None:
        with self._proc_lock:
            proc = self._proc
            self._proc = None
            self._py_bin = None
            self._res_queue = None
        if proc:
            try:
                if proc.stdin and proc.poll() is None:
                    proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
            except Exception:
                pass
            terminate_process_tree(proc)

    def _start_locked(self, py_bin: str) -> bool:
        if self._proc and self._proc.poll() is None and self._py_bin == py_bin:
            return True
        self.stop()
        worker_script = BASE_DIR / "f5_tts_worker.py"
        if not worker_script.is_file():
            return False
        res_q = queue.Queue()
        stderr_tail = []
        proc = subprocess.Popen(
            [py_bin, "-u", str(worker_script), "--idle-timeout", "600"],
            env=get_custom_tts_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **_popen_group_kwargs(),
        )
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.add(proc)

        def _read_stdout():
            try:
                for line in proc.stdout:
                    s = line.strip()
                    if s.startswith("F5_RES:"):
                        try:
                            res_q.put(json.loads(s[7:]))
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                res_q.put({"_eof": True})
                with _ACTIVE_PROCS_LOCK:
                    _ACTIVE_PROCS.discard(proc)

        def _read_stderr():
            try:
                for line in proc.stderr:
                    s = line.strip()
                    if s:
                        stderr_tail.append(s)
                        if len(stderr_tail) > 40:
                            del stderr_tail[:20]
            except Exception:
                pass

        threading.Thread(target=_read_stdout, name="f5-worker-out", daemon=True).start()
        threading.Thread(target=_read_stderr, name="f5-worker-err", daemon=True).start()

        # 等待握手 ready（最多 30s）
        deadline = time.monotonic() + 30.0
        ready = False
        while time.monotonic() < deadline:
            try:
                msg = res_q.get(timeout=0.3)
                if msg.get("_eof"):
                    break
                if msg.get("ready"):
                    ready = True
                    break
            except queue.Empty:
                if proc.poll() is not None:
                    break
        if not ready:
            terminate_process_tree(proc)
            return False

        with self._proc_lock:
            self._proc = proc
            self._py_bin = py_bin
            self._res_queue = res_q
            self._stderr_tail = stderr_tail
        return True

    def synthesize(
        self,
        text: str,
        output_audio: Path,
        output_srt: Path,
        speed: float,
        ref_audio: Path,
        ref_text: str,
        nfe_step: int = 16,
        timeout: float = 180.0,
        cancel_event: threading.Event = None,
    ) -> tuple:
        """调用常驻 Worker 合成；若 Worker 不可用则自动回退单次 CLI。返回 (ok, err_msg, stats)"""
        py_bin = get_custom_tts_python()
        with self._call_lock:
            if cancel_event and cancel_event.is_set():
                raise JobCancelledError("用户已取消当前渲染任务")
            if self._start_locked(py_bin):
                req_id = uuid.uuid4().hex[:12]
                payload = {
                    "req_id": req_id,
                    "cmd": "synthesize",
                    "text": text,
                    "output_audio": str(output_audio),
                    "output_srt": str(output_srt),
                    "speed": float(speed),
                    "ref_audio": str(ref_audio),
                    "ref_text": str(ref_text or ""),
                    "nfe_step": int(nfe_step or 16),
                }
                with self._proc_lock:
                    proc = self._proc
                    res_q = self._res_queue
                    stderr_tail = self._stderr_tail
                try:
                    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                    deadline = time.monotonic() + float(timeout)
                    while True:
                        if cancel_event and cancel_event.is_set():
                            self.stop()
                            raise JobCancelledError("用户已取消当前渲染任务")
                        if time.monotonic() > deadline:
                            self.stop()
                            return False, f"专属音色推理超时（超过 {int(timeout)} 秒）", {}
                        try:
                            msg = res_q.get(timeout=0.2)
                        except queue.Empty:
                            if proc.poll() is not None:
                                tail = " ".join(stderr_tail[-3:])
                                self.stop()
                                return False, f"常驻推理进程异常退出: {tail[:180]}" if tail else "常驻推理进程异常退出", {}
                            continue
                        if msg.get("_eof"):
                            tail = " ".join(stderr_tail[-3:])
                            self.stop()
                            if cancel_event and cancel_event.is_set():
                                raise JobCancelledError("用户已取消当前渲染任务")
                            break
                        if msg.get("req_id") == req_id:
                            if msg.get("ok"):
                                return True, "", msg.get("stats") or {}
                            return False, str(msg.get("error") or "专属音色合成失败"), {}
                except JobCancelledError:
                    raise
                except Exception:
                    self.stop()

        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("用户已取消当前渲染任务")

        # 安全回退：单次 CLI 执行
        custom_runner = BASE_DIR / "custom_voice_tts.py"
        cmd = [
            py_bin, str(custom_runner),
            "--text", text,
            "--output-audio", str(output_audio),
            "--output-srt", str(output_srt),
            "--speed", str(speed),
            "--ref-audio", str(ref_audio),
            "--ref-text", str(ref_text or ""),
            "--nfe-step", str(int(nfe_step or 16)),
        ]
        try:
            proc_res = run_tracked_subprocess(
                cmd, env=get_custom_tts_env(), timeout=timeout, cancel_event=cancel_event
            )
            if proc_res.returncode != 0:
                detail = extract_subprocess_error(proc_res.stderr, proc_res.stdout)
                return False, detail or "专属音色合成失败", {}
            return True, "", {}
        except subprocess.TimeoutExpired:
            return False, f"专属音色推理超时（超过 {int(timeout)} 秒）", {}


_F5_WORKER = PersistentF5WorkerManager()


def cleanup_all_subprocesses() -> None:
    try:
        _F5_WORKER.stop()
    except Exception:
        pass
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for p in procs:
        terminate_process_tree(p)


atexit.register(cleanup_all_subprocesses)


_HW_ENC_LOCK = threading.Lock()
_HW_ENC_CACHE = None


def detect_hw_video_encoder() -> tuple:
    """
    【V4.0 硬件视频编码器自动探测（带缓存）】
    macOS 优先 h264_videotoolbox；Windows 依次探测 h264_nvenc / h264_qsv / h264_amf（做 1 帧空跑验证驱动可用）；
    全部不可用时安全回退 libx264。返回 (encoder_name, ffmpeg_video_args)。
    """
    global _HW_ENC_CACHE
    with _HW_ENC_LOCK:
        if _HW_ENC_CACHE is not None:
            return _HW_ENC_CACHE

    sw_fallback = ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"])
    if not shutil.which("ffmpeg"):
        return sw_fallback

    try:
        enc_out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=5,
            **hidden_subprocess_kwargs(),
        ).stdout or ""
    except Exception:
        enc_out = ""

    candidates = []
    if sys.platform == "darwin":
        if "h264_videotoolbox" in enc_out:
            candidates.append((
                "h264_videotoolbox",
                ["-c:v", "h264_videotoolbox", "-q:v", "62", "-allow_sw", "1", "-pix_fmt", "yuv420p"],
            ))
    elif sys.platform == "win32":
        if "h264_nvenc" in enc_out:
            candidates.append(("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "22", "-pix_fmt", "yuv420p"]))
        if "h264_qsv" in enc_out:
            candidates.append(("h264_qsv", ["-c:v", "h264_qsv", "-global_quality", "22", "-pix_fmt", "nv12"]))
        if "h264_amf" in enc_out:
            candidates.append(("h264_amf", ["-c:v", "h264_amf", "-quality", "balanced", "-pix_fmt", "yuv420p"]))

    chosen = sw_fallback
    for name, v_args in candidates:
        try:
            probe_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=160x90:d=0.04",
                "-frames:v", "1", *v_args, "-f", "null", "-",
            ]
            pr = subprocess.run(
                probe_cmd,
                capture_output=True,
                text=True,
                timeout=6,
                **hidden_subprocess_kwargs(),
            )
            if pr.returncode == 0:
                chosen = (name, v_args)
                break
        except Exception:
            continue

    with _HW_ENC_LOCK:
        _HW_ENC_CACHE = chosen
    return chosen

RECORDINGS_DIR = get_openscreen_recordings_dir()
DOWNLOADS_DIR = Path.home() / "Downloads"
UPLOADS_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "output"
CUSTOM_VOICE_DIR = DATA_DIR / "custom_voice"

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
CUSTOM_VOICE_DIR.mkdir(parents=True, exist_ok=True)


def _dir_bytes_safe(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    try:
        for p in root.rglob("*"):
            if p.is_file() and not p.is_symlink():
                try:
                    total += p.stat().st_size
                except Exception:
                    pass
    except Exception:
        pass
    return total


def _protected_output_names(keep_projects: int = 5) -> set:
    keep = set()
    if OUTPUT_DIR.exists():
        projs = sorted(OUTPUT_DIR.glob("project_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for pf in projs[:keep_projects]:
            keep.add(pf.name)
            try:
                pdata = json.loads(pf.read_text(encoding="utf-8"))
                rid = str(pdata.get("runId") or "").strip()
                if rid:
                    for cand in (
                        f"tutorial_{rid}_final.mp4",
                        f"tutorial_{rid}.mp3",
                        f"tutorial_{rid}.srt",
                        f"tutorial_{rid}.ass",
                        f"checkgrid_{rid}.jpg",
                    ):
                        keep.add(cand)
            except Exception:
                pass
    # 永远保留已添加克隆音色的试听样音，避免清理后需要重新渲染
    for cv in read_custom_voices_raw():
        svid = safe_voice_id(cv.get("id") or "")
        if svid:
            keep.add(f"preview_{svid}.mp3")
            keep.add(f"preview_{svid}.srt")
    return keep


def compute_studio_storage_stats() -> dict:
    output_bytes = _dir_bytes_safe(OUTPUT_DIR)
    uploads_bytes = _dir_bytes_safe(UPLOADS_DIR)
    tts_seg_dir = DATA_DIR / "cache" / "tts_segments"
    cache_bytes = _dir_bytes_safe(tts_seg_dir)
    scene_cache = DATA_DIR / "cache" / "scene_cuts_cache.json"
    if scene_cache.is_file():
        try:
            cache_bytes += scene_cache.stat().st_size
        except Exception:
            pass

    keep_names = _protected_output_names(keep_projects=5)
    reclaim_output = 0
    if OUTPUT_DIR.exists():
        for f in OUTPUT_DIR.iterdir():
            if f.is_file() and f.name not in keep_names:
                try:
                    reclaim_output += f.stat().st_size
                except Exception:
                    pass
    reclaim_total = reclaim_output + uploads_bytes + cache_bytes
    return {
        "outputBytes": output_bytes,
        "uploadsBytes": uploads_bytes,
        "cacheBytes": cache_bytes,
        "totalBytes": output_bytes + uploads_bytes + cache_bytes,
        "reclaimableBytes": reclaim_total,
    }


def cleanup_studio_storage(active_video_path: str = "", keep_projects: int = 5) -> dict:
    freed = 0
    removed = 0
    keep_names = _protected_output_names(keep_projects=keep_projects)
    active_resolved = ""
    if active_video_path:
        try:
            active_resolved = str(Path(active_video_path).resolve())
        except Exception:
            active_resolved = active_video_path

    # 1. 清理超出最近 keep_projects 个项目的旧成片与临时文件
    if OUTPUT_DIR.exists():
        for f in list(OUTPUT_DIR.iterdir()):
            if not f.is_file() or f.name in keep_names:
                continue
            try:
                sz = f.stat().st_size
                f.unlink()
                freed += sz
                removed += 1
            except Exception:
                pass

    # 2. 清理未在使用的历史导入视频副本
    if UPLOADS_DIR.exists():
        for f in list(UPLOADS_DIR.iterdir()):
            if not f.is_file():
                continue
            try:
                if active_resolved and str(f.resolve()) == active_resolved:
                    continue
                sz = f.stat().st_size
                f.unlink()
                freed += sz
                removed += 1
            except Exception:
                pass

    # 3. 清理可重建的语音片段 WAV 与画面切点缓存（保留双语翻译缓存与克隆参考录音）
    tts_seg_dir = DATA_DIR / "cache" / "tts_segments"
    if tts_seg_dir.exists():
        for f in list(tts_seg_dir.glob("*.wav")):
            try:
                sz = f.stat().st_size
                f.unlink()
                freed += sz
                removed += 1
            except Exception:
                pass
    scene_cache = DATA_DIR / "cache" / "scene_cuts_cache.json"
    if scene_cache.is_file():
        try:
            sz = scene_cache.stat().st_size
            scene_cache.unlink()
            freed += sz
            removed += 1
        except Exception:
            pass

    return {"freedBytes": freed, "removedCount": removed}

CUSTOM_PREVIEW_LOCK = threading.Lock()
CUSTOM_PREVIEW_JOBS = {}
_CUSTOM_PREVIEW_SEQ = 0

def safe_voice_id(raw_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "", str(raw_id or "")) or "default"

def get_custom_preview_path(voice_id: str) -> Path:
    return OUTPUT_DIR / f"preview_{safe_voice_id(voice_id)}.mp3"

def is_preview_file_ready(path: Path) -> bool:
    try:
        return bool(path and path.is_file() and path.stat().st_size > 1000)
    except Exception:
        return False

def extract_subprocess_error(stderr_text: str, stdout_text: str = "") -> str:
    for blob in (stderr_text or "", stdout_text or ""):
        lines = [ln.strip() for ln in blob.splitlines() if ln.strip()]
        for ln in reversed(lines):
            if set(ln) <= set("^~- "):
                continue
            return ln[:180]
    return ""

def remove_preview_files(voice_id: str) -> None:
    safe_vid = safe_voice_id(voice_id)
    if not safe_vid:
        return
    p_mp3 = OUTPUT_DIR / f"preview_{safe_vid}.mp3"
    p_mp3.unlink(missing_ok=True)
    p_mp3.with_suffix(".srt").unlink(missing_ok=True)

def remove_unshared_ref_audio(ref_name: str, kept_entries: list) -> None:
    ref_clean = str(ref_name or "").strip()
    if not ref_clean:
        return
    ref_p = (CUSTOM_VOICE_DIR / ref_clean).resolve()
    try:
        if ref_p.parent == CUSTOM_VOICE_DIR.resolve() and ref_p.exists():
            still_used = any(str(cv.get("ref_audio") or "").strip() == ref_clean for cv in kept_entries)
            if not still_used:
                ref_p.unlink(missing_ok=True)
    except Exception:
        pass

def get_custom_voice_render_state(voice_id: str) -> dict:
    preview_file = get_custom_preview_path(voice_id)
    with CUSTOM_PREVIEW_LOCK:
        job = dict(CUSTOM_PREVIEW_JOBS.get(voice_id) or {})
    if job.get("status") == "rendering":
        return {"previewReady": False, "previewStatus": "rendering", "previewError": "", "previewUrl": ""}
    if is_preview_file_ready(preview_file):
        try:
            mtime_ms = int(preview_file.stat().st_mtime * 1000)
        except Exception:
            mtime_ms = int(time.time() * 1000)
        return {
            "previewReady": True,
            "previewStatus": "ready",
            "previewError": "",
            "previewUrl": f"/media?path={urllib.parse.quote(str(preview_file))}&v={mtime_ms}",
        }
    if job.get("status") == "error":
        return {
            "previewReady": False,
            "previewStatus": "error",
            "previewError": str(job.get("error") or "试听样音渲染失败"),
            "previewUrl": "",
        }
    return {"previewReady": False, "previewStatus": "pending", "previewError": "", "previewUrl": ""}

def cancel_custom_voice_preview_job(voice_id: str) -> None:
    with CUSTOM_PREVIEW_LOCK:
        CUSTOM_PREVIEW_JOBS.pop(voice_id, None)

def render_custom_voice_preview_sync(voice_entry: dict, gen: int = 0) -> tuple:
    voice_id = str(voice_entry.get("id") or "")
    safe_vid = safe_voice_id(voice_id)
    preview_file = get_custom_preview_path(voice_id)
    ok, err_msg = check_custom_tts_available()
    if not ok:
        return False, err_msg, preview_file
    ref_name = str(voice_entry.get("ref_audio") or "").strip()
    ref_audio = (CUSTOM_VOICE_DIR / ref_name) if ref_name else None
    if not ref_audio or not ref_audio.is_file():
        return False, "参考音频文件缺失，请重新编辑上传参考音频。", preview_file

    nonce = f"{gen}_{os.getpid()}_{uuid.uuid4().hex[:4]}"
    tmp_mp3 = OUTPUT_DIR / f"preview_{safe_vid}_tmp_{nonce}.mp3"
    tmp_srt = tmp_mp3.with_suffix(".srt")
    tmp_raw = tmp_mp3.with_suffix(".raw.wav")
    try:
        syn_ok, syn_err, _ = _F5_WORKER.synthesize(
            text=f"你好，我是{voice_entry.get('name') or '专属音色'}，很高兴为您带来本期教程解说。",
            output_audio=tmp_mp3,
            output_srt=tmp_srt,
            speed=1.0,
            ref_audio=ref_audio,
            ref_text=str(voice_entry.get("ref_text") or ""),
            nfe_step=12,
            timeout=180.0,
        )
        if not syn_ok or not is_preview_file_ready(tmp_mp3):
            return False, (f"样音渲染失败：{syn_err}" if syn_err else "样音渲染失败，请确认参考音频与参考文本匹配后重试。"), preview_file
        if gen > 0:
            with CUSTOM_PREVIEW_LOCK:
                cur = CUSTOM_PREVIEW_JOBS.get(voice_id)
                still_current = bool(cur and cur.get("gen") == gen)
            still_exists = any(str(cv.get("id") or "") == voice_id for cv in read_custom_voices_raw())
            if not still_current or not still_exists:
                return False, "任务已取消或被新修改替代", preview_file
        os.replace(str(tmp_mp3), str(preview_file))
        if tmp_srt.exists():
            os.replace(str(tmp_srt), str(preview_file.with_suffix(".srt")))
        return True, "", preview_file
    except subprocess.TimeoutExpired:
        return False, "样音渲染超时（超过 180 秒），请稍后重试。", preview_file
    except Exception as e:
        return False, f"样音渲染异常: {str(e)}", preview_file
    finally:
        for leftover in (tmp_mp3, tmp_srt, tmp_raw):
            leftover.unlink(missing_ok=True)

def start_custom_voice_preview_job(voice_entry: dict, force: bool = False) -> dict:
    global _CUSTOM_PREVIEW_SEQ
    voice_id = str(voice_entry.get("id") or "")
    if not voice_id:
        return {"previewReady": False, "previewStatus": "error", "previewError": "缺少音色 id", "previewUrl": ""}
    with CUSTOM_PREVIEW_LOCK:
        cur = CUSTOM_PREVIEW_JOBS.get(voice_id)
        if cur and cur.get("status") == "rendering" and not force:
            return {"previewReady": False, "previewStatus": "rendering", "previewError": "", "previewUrl": ""}
        _CUSTOM_PREVIEW_SEQ += 1
        gen = int(time.time() * 1000) * 1000 + _CUSTOM_PREVIEW_SEQ
        CUSTOM_PREVIEW_JOBS[voice_id] = {
            "status": "rendering",
            "error": "",
            "gen": gen,
            "startedAt": time.time(),
            "updatedAt": time.time(),
        }

    entry_snapshot = dict(voice_entry)

    def _worker():
        ok, err_msg, _ = render_custom_voice_preview_sync(entry_snapshot, gen=gen)
        with CUSTOM_PREVIEW_LOCK:
            cur_job = CUSTOM_PREVIEW_JOBS.get(voice_id)
            if not cur_job or cur_job.get("gen") != gen:
                return
            if ok:
                CUSTOM_PREVIEW_JOBS.pop(voice_id, None)
            else:
                cur_job["status"] = "error"
                cur_job["error"] = err_msg or "试听样音渲染失败"
                cur_job["updatedAt"] = time.time()

    threading.Thread(target=_worker, name=f"preview-{safe_voice_id(voice_id)}", daemon=True).start()
    return {"previewReady": False, "previewStatus": "rendering", "previewError": "", "previewUrl": ""}

def transcode_custom_ref_audio(voice_id: str, filename: str, audio_b64: str, out_name: str) -> tuple:
    if "," in audio_b64 and audio_b64.startswith("data:"):
        audio_b64 = audio_b64.split(",", 1)[1]
    raw_bytes = base64.b64decode(audio_b64)
    if len(raw_bytes) > 20 * 1024 * 1024:
        raise ValueError("参考音频不能超过 20 MB")
    ext = Path(filename or "sample.wav").suffix.lower()
    if ext not in (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".webm", ".aac"):
        raise ValueError("仅支持 wav / mp3 / m4a / flac / ogg / webm / aac 格式")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("未检测到 FFmpeg，无法转码参考音频")

    safe_vid = safe_voice_id(voice_id)
    tmp_in = UPLOADS_DIR / f"{safe_vid}_{uuid.uuid4().hex[:6]}{ext}"
    out_wav = CUSTOM_VOICE_DIR / out_name
    tmp_out = CUSTOM_VOICE_DIR / f".{safe_vid}_{uuid.uuid4().hex[:6]}.tmp.wav"
    tmp_in.write_bytes(raw_bytes)
    try:
        conv = subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(tmp_in),
                "-ac", "1", "-ar", "24000", "-sample_fmt", "s16",
                str(tmp_out),
            ],
            capture_output=True, text=True, timeout=45,
            **hidden_subprocess_kwargs(),
        )
        if conv.returncode != 0 or not tmp_out.exists():
            raise RuntimeError("音频转码失败，请确认文件未损坏")
        dur = get_video_duration(str(tmp_out))
        if dur < 1.5:
            raise ValueError(f"参考音频太短（仅 {dur:.1f}s），请提供 5~15 秒的清晰人声")
        if dur > 45.0:
            raise ValueError(f"参考音频太长（{dur:.1f}s），请裁剪到 5~15 秒（最多 45 秒）")
        os.replace(str(tmp_out), str(out_wav))
        return out_name, out_wav, dur
    finally:
        tmp_in.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)

# 桌面一体版首次启动：把只读模板示例复制到可写 DATA_DIR/custom_voice
for _seed_name in ("README.md", "voices.example.json"):
    _src_seed = BASE_DIR / "custom_voice" / _seed_name
    _dst_seed = CUSTOM_VOICE_DIR / _seed_name
    if _src_seed.exists() and not _dst_seed.exists():
        try:
            shutil.copy2(_src_seed, _dst_seed)
        except Exception:
            pass

def get_all_voices(include_unready: bool = False):
    voices = []
    # 动态载入 custom_voice/voices.json（仅在样音渲染就绪后上架主列表）
    for raw_cv in read_custom_voices_raw():
        cv = dict(raw_cv)
        cv_id = str(cv.get("id") or "")
        state = get_custom_voice_render_state(cv_id)
        if not include_unready and not state["previewReady"]:
            continue
        cv["type"] = "custom"
        cv["previewReady"] = state["previewReady"]
        cv["previewStatus"] = state["previewStatus"]
        voices.append(cv)

    DEFAULT_VOICES = [
        {"id": "xiaoxiao", "name": "晓晓", "role": "知性亲和女声", "tag": "SaaS / 功能演示", "voice_id": "zh-CN-XiaoxiaoNeural", "lang": "zh"},
        {"id": "yunxi", "name": "云希", "role": "阳光活力男声", "tag": "技术架构 / 新特性", "voice_id": "zh-CN-YunxiNeural", "lang": "zh"},
        {"id": "yunjian", "name": "云健", "role": "沉稳专业男声", "tag": "业务规范 / 培训", "voice_id": "zh-CN-YunjianNeural", "lang": "zh"},
        {"id": "xiaoyi", "name": "晓伊", "role": "温柔讲解女声", "tag": "操作指引 / 客服", "voice_id": "zh-CN-XiaoyiNeural", "lang": "zh"},
        {"id": "yunxia", "name": "云夏", "role": "清亮青年男声", "tag": "敏捷快闪 / 提纲", "voice_id": "zh-CN-YunxiaNeural", "lang": "zh"},
        {"id": "christopher", "name": "Christopher", "role": "美式沉稳男声", "tag": "商务规范 / 企业培训", "voice_id": "en-US-ChristopherNeural", "lang": "en"},
        {"id": "ryan", "name": "Ryan", "role": "英式专业男声", "tag": "海外演示 / 国际交付", "voice_id": "en-GB-RyanNeural", "lang": "en"},
        {"id": "ava", "name": "Ava", "role": "美式亲和女声", "tag": "SaaS 教程 / 产品讲解", "voice_id": "en-US-AvaMultilingualNeural", "lang": "en"},
        {"id": "sonia", "name": "Sonia", "role": "英式知性女声", "tag": "高端解说 / 国际培训", "voice_id": "en-GB-SoniaNeural", "lang": "en"},
    ]
    voices.extend(DEFAULT_VOICES)
    return voices

HTML_WORKBENCH = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>OpenScreen Studio</title>
  <style>
    :root, [data-theme="dark"] {
      --bg-base: #0a0d12;
      --bg-grad: radial-gradient(ellipse at 50% 0%, #13171f 0%, #0a0d12 60%);
      --bg-surface: #14181f;
      --bg-surface-raised: #1c2029;
      --bg-surface-hover: #252a35;
      --bg-well: #10141b;
      --bg-header: #191d26;

      --text-primary: #e6e9ef;
      --text-secondary: #8b95a3;
      --text-muted: #7a8491;

      --border-subtle: #1c2029;
      --border-default: #252a35;
      --border-tag: #2c3342;
      --border-focus: #10b981;

      --card-shadow: 0 0 0 1px #252a35, 0 1px 2px rgba(0, 0, 0, 0.40), 0 4px 12px -4px rgba(0, 0, 0, 0.50);
      --card-shadow-hover: 0 0 0 1px #3a4150, 0 6px 20px -4px rgba(0, 0, 0, 0.55);

      --color-accent: #10b981;
      --color-accent-hover: #34d399;
      --color-accent-on: #0a0d12;
      --color-accent-subtle: rgba(16, 185, 129, 0.14);
      --color-accent-border: rgba(16, 185, 129, 0.28);
      --color-accent-glow: rgba(16, 185, 129, 0.35);
      --color-accent-text: #34d399;

      --color-success: #10b981;
      --color-success-subtle: rgba(16, 185, 129, 0.14);
      --color-warning: #fbbf24;
      --color-warning-subtle: rgba(251, 191, 36, 0.14);
      --color-danger: #f87171;
      --color-danger-subtle: rgba(248, 113, 113, 0.14);

      --font-display: "Geist", system-ui, -apple-system, "PingFang SC", "Segoe UI", "Helvetica Neue", Arial, sans-serif;
      --font-mono: "Geist Mono", ui-monospace, "SF Mono", Menlo, Monaco, Consolas, monospace;

      /* Nested-radius rhythm mirrored 1:1 from OpenScreen Editor (design-tokens.css + radii.css) */
      --r-panel: 16px;
      --r-card: 12px;
      --r-control: 10px;
      --r-tile: 8px;
      --r-pill: 9999px;
      --r-round: 50%;
      --seg-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
      --backdrop-modal: rgba(10, 13, 18, 0.72);
      --backdrop-picker: rgba(10, 13, 18, 0.86);
      --bg-overlay: rgba(10, 13, 18, 0.88);
    }

    [data-theme="light"] {
      --bg-base: #eaeef3;
      --bg-grad: radial-gradient(ellipse 1200px 800px at 50% -200px, #ffffff 0%, #f1f5f9 80%);
      --bg-surface: #ffffff;
      --bg-surface-raised: #f1f5f9;
      --bg-surface-hover: #e2e8f0;
      --bg-well: #f8fafc;
      --bg-header: #ffffff;

      --text-primary: #0f172a;
      --text-secondary: #334155;
      --text-muted: #64748b;

      --border-subtle: #e6eaef;
      --border-default: #cbd5e1;
      --border-tag: #e2e8f0;
      --border-focus: #10b981;

      --card-shadow: 0 0 0 1px #e2e8f0, 0 1px 2px rgba(15, 23, 42, 0.03), 0 2px 8px -2px rgba(15, 23, 42, 0.05);
      --card-shadow-hover: 0 0 0 1px #cbd5e1, 0 4px 12px -2px rgba(15, 23, 42, 0.08);

      --color-accent: #10b981;
      --color-accent-hover: #059669;
      --color-accent-on: #04221a;
      --color-accent-subtle: rgba(16, 185, 129, 0.10);
      --color-accent-border: rgba(16, 185, 129, 0.28);
      --color-accent-glow: rgba(16, 185, 129, 0.28);
      --color-accent-text: #059669;

      --color-success: #10b981;
      --color-success-subtle: rgba(16, 185, 129, 0.10);
      --color-warning: #d97706;
      --color-warning-subtle: rgba(217, 119, 6, 0.10);
      --color-danger: #dc2626;
      --color-danger-subtle: rgba(220, 38, 38, 0.10);

      --seg-shadow: 0 1px 3px rgba(15, 23, 42, 0.12);
      --backdrop-modal: rgba(15, 23, 42, 0.42);
      --backdrop-picker: rgba(15, 23, 42, 0.72);
      --bg-overlay: rgba(234, 238, 243, 0.92);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body { overflow-x: clip; }
    body {
      background-color: var(--bg-base);
      background-image: var(--bg-grad);
      background-attachment: fixed;
      color: var(--text-primary);
      font-family: var(--font-display);
      font-size: 13px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }
    .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-thumb { background: var(--border-default); border-radius: var(--r-pill); }

    :is(button, a, input, select, textarea, summary, .seg-tab, .voice-card, .media-lib-card, .storyboard-phase-card, .phase-storyboard-block):focus-visible {
      outline: 2px solid var(--color-accent);
      outline-offset: 2px;
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        animation-duration: 0.01ms !important;
        transition-duration: 0.01ms !important;
      }
    }

    /* SVG Icons */
    .icon {
      width: 14px;
      height: 14px;
      stroke-width: 1.75;
      stroke: currentColor;
      fill: none;
      stroke-linecap: round;
      stroke-linejoin: round;
      flex-shrink: 0;
      display: inline-block;
      vertical-align: -2px;
    }

    /* Buttons */
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      min-height: 32px;
      padding: 0 12px;
      border-radius: var(--r-control);
      font-size: 12px;
      font-weight: 500;
      border: 1px solid var(--border-default);
      background: var(--bg-surface);
      color: var(--text-primary);
      cursor: pointer;
      white-space: nowrap;
      flex-shrink: 0;
      transition-property: transform, background-color, border-color, box-shadow, color;
      transition-duration: 150ms;
      transition-timing-function: ease-out;
      user-select: none;
      outline: none;
    }
    .btn:hover:not(:disabled) {
      background: var(--bg-surface-hover);
      border-color: var(--text-muted);
    }
    .btn:active:not(:disabled) {
      transform: scale(0.97);
    }
    .btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }
    .btn-sm {
      min-height: 30px;
      padding: 0 11px;
      font-size: 11.5px;
    }
    .btn-primary {
      background: var(--color-accent);
      color: var(--color-accent-on);
      border-color: var(--color-accent);
      font-weight: 600;
      box-shadow: 0 2px 8px -2px var(--color-accent-glow);
    }
    .btn-primary:hover:not(:disabled) {
      background: var(--color-accent-hover);
      border-color: var(--color-accent-hover);
    }
    .btn-subtle {
      background: var(--color-accent-subtle);
      border-color: var(--color-accent-border);
      color: var(--color-accent-text);
      font-weight: 600;
    }
    .btn-subtle:hover:not(:disabled) {
      background: var(--color-accent);
      color: var(--color-accent-on);
      border-color: var(--color-accent);
    }

    /* Concentric Surface Cards (16px outer panel matching Editor .inspector / .recPanel) */
    .card {
      background: var(--bg-surface);
      border-radius: var(--r-panel);
      box-shadow: var(--card-shadow);
      position: relative;
    }
    .card-header {
      padding: 12px 16px;
      border-bottom: 1px solid var(--border-subtle);
      background: var(--bg-header);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      border-top-left-radius: var(--r-panel);
      border-top-right-radius: var(--r-panel);
    }

    /* Segmented Tabs (12px track + 9px active segment matching Editor .paneTabs) */
    .seg-tabs {
      display: inline-flex;
      gap: 2px;
      padding: 3px;
      background: var(--bg-surface-raised);
      border-radius: var(--r-card);
    }
    .seg-tab {
      min-height: 30px;
      padding: 0 16px;
      border: 0;
      background: transparent;
      border-radius: calc(var(--r-card) - 3px);
      font: 500 12.5px/1 var(--font-display);
      color: var(--text-muted);
      cursor: pointer;
      transition-property: background-color, color, box-shadow;
      transition-duration: 120ms;
      transition-timing-function: ease-out;
    }
    .seg-tab:hover:not(.active) {
      color: var(--text-primary);
    }
    .seg-tab.active {
      background: var(--bg-surface);
      color: var(--text-primary);
      font-weight: 600;
      box-shadow: var(--seg-shadow);
    }

    /* Tags & Pills (full pill matching Editor .chip / --radius-pill) */
    .tag {
      font-family: var(--font-mono);
      font-size: 10.5px;
      line-height: 1.2;
      font-variant-numeric: tabular-nums;
      padding: 3px 9px;
      border-radius: var(--r-pill);
      background: var(--bg-surface-raised);
      color: var(--text-secondary);
      border: 1px solid var(--border-tag);
      display: inline-flex;
      align-items: center;
      gap: 4px;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .storyboard-phase-card .tag:not(.tag-active) {
      background: var(--bg-surface);
    }
    .tag-active {
      background: var(--color-accent-subtle);
      color: var(--color-accent-text);
      border-color: var(--color-accent-border);
      font-weight: 600;
    }

    /* Interactive Voice Card (12px nested card matching Editor .mediaCard) */
    .voice-card {
      padding: 11px 13px;
      border-radius: var(--r-card);
      cursor: pointer;
      border: 1px solid var(--border-subtle);
      background: var(--bg-surface-raised);
      transition-property: border-color, background-color, transform;
      transition-duration: 120ms;
      transition-timing-function: ease-out;
      user-select: none;
    }
    .voice-card:hover {
      border-color: var(--border-default);
      background: var(--bg-surface-hover);
    }
    .voice-card:active {
      transform: scale(0.98);
    }
    .voice-card.active {
      border-color: var(--color-accent);
      background: var(--color-accent-subtle);
    }

    /* Audio Play Button (Optically Centered) */
    .play-btn {
      width: 24px;
      height: 24px;
      border-radius: var(--r-round);
      border: 1px solid var(--border-default);
      background: var(--bg-surface);
      color: var(--text-primary);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      outline: none;
      transition-property: transform, background-color, border-color;
      transition-duration: 120ms;
    }
    .play-btn:hover {
      background: var(--color-accent);
      color: var(--color-accent-on);
      border-color: var(--color-accent);
    }
    .play-btn:active {
      transform: scale(0.92);
    }
    @keyframes spin { to { transform: rotate(360deg); } }
    .spin { animation: spin 0.8s linear infinite; }
    .play-glyph {
      width: 9px;
      height: 9px;
      fill: currentColor;
      transform: translateX(1px); /* Optical center nudge */
    }

    /* Grid Layout */
    .workbench-grid {
      display: grid;
      grid-template-columns: 480px minmax(0, 1fr);
      gap: 20px;
      max-width: 1440px;
      margin: 0 auto;
      padding: 20px 24px 48px;
    }
    @media (max-width: 1080px) {
      .workbench-grid { grid-template-columns: minmax(0, 1fr); }
    }
  </style>
</head>
<body>

  <!-- Top Tool Header -->
  <header id="studio-sub-header" style="background: var(--bg-header); border-bottom: 1px solid var(--border-subtle); position: sticky; top: 0; z-index: 100;">
    <div style="max-width: 1400px; margin: 0 auto; padding: 10px 20px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;">
      <div style="display: flex; align-items: center; gap: 10px;">
        <button class="btn btn-sm" id="btn-back-to-editor" onclick="returnToDesktopEditor()" style="display: none; gap: 5px; font-weight: 600;">
          <svg class="icon" viewBox="0 0 24 24"><polyline points="15 18 9 12 15 6"/></svg>
          <span>返回编辑器</span>
        </button>
        <span id="studio-brand-text" style="font-weight: 700; font-size: 13px; letter-spacing: 0.5px; color: var(--text-primary);">OPENSCREEN STUDIO</span>
        <select id="history-project-select" onchange="loadHistoryProject(this.value)" title="一键回载历史项目快照（还原视频、文案、分镜秒数、打码区间与音色）" style="background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 4px 10px; font-size: 11.5px; max-width: 240px; min-height: 28px; outline: none; cursor: pointer;">
          <option value="">📂 历史项目回载 (0)</option>
        </select>
      </div>
      <div style="display: flex; align-items: center; gap: 12px; font-size: 11px; color: var(--text-muted);">
        <button class="btn btn-sm" id="theme-toggle-btn" onclick="toggleTheme()" style="gap: 5px;">
          <span id="theme-icon">
            <svg class="icon" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
          </span>
          <span id="theme-text">深色模式</span>
        </button>
        <span class="mono">Engine: F5-TTS · Edge-TTS · OpenScreen</span>
        <span style="display: inline-block; width: 6px; height: 6px; border-radius: var(--r-round); background: var(--color-success);" title="服务在线"></span>
      </div>
    </div>
  </header>

  <!-- Unexported Editor Project Guidance Banner -->
  <div id="editor-handoff-banner" style="display: none; max-width: 1440px; margin: 16px auto -4px; padding: 0 24px;">
    <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding: 11px 16px; border-radius: var(--r-card); background: var(--bg-surface); border: 1px solid var(--color-accent-border); box-shadow: var(--card-shadow);">
      <div style="display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1;">
        <span class="tag tag-active mono">编辑器工程未导出</span>
        <span id="editor-handoff-banner-text" style="font-size: 12.5px; color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">当前编辑器工程尚未导出带运镜成片，建议先导出再配音。</span>
      </div>
      <div style="display: flex; align-items: center; gap: 8px; flex-shrink: 0;">
        <button type="button" class="btn btn-sm btn-primary" onclick="requestEditorExportFromBanner()">去导出带运镜成片</button>
        <button type="button" class="btn btn-sm" id="btn-load-raw-from-banner" onclick="loadRawClipFromBanner()">直接载入原片配音</button>
        <button type="button" class="btn btn-sm" onclick="dismissEditorHandoffBanner()" aria-label="忽略提示">✕</button>
      </div>
    </div>
  </div>

  <main class="workbench-grid">
    <!-- LEFT COLUMN: Video Monitor & Ingestion -->
    <div style="display: flex; flex-direction: column; gap: 20px; min-width: 0;">
      
      <!-- Video Stage Card -->
      <section class="card" style="overflow: hidden;">
        <div class="card-header">
          <div style="display: flex; align-items: center; gap: 8px;">
            <span style="font-weight: 600; font-size: 12px; color: var(--text-primary);">录屏预览与运镜</span>
            <span id="video-timer-badge" class="tag mono">00:00.0 / 00:00.0</span>
            <span id="video-motion-tag" class="tag mono tag-active" style="font-size: 10px;">带运镜动效</span>
          </div>
          <button class="btn btn-sm" onclick="triggerFilePicker()">
            <svg class="icon" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
            <span>导入视频</span>
          </button>
          <input type="file" id="file-input" accept="video/mp4,video/quicktime,video/webm" style="display:none;" onchange="handleFileSelect(this.files)">
        </div>

        <div id="video-stage-wrap" style="background: #000; position: relative; min-height: 240px; display: flex; align-items: center; justify-content: center; outline: 1px solid var(--border-subtle); overflow: hidden;">
          <video id="stage-player" controls style="width: 100%; max-height: 320px; object-fit: contain; outline: none;"></video>
          <div id="drop-overlay" style="display: none; position: absolute; inset: 0; background: var(--bg-overlay); border: 2px dashed var(--color-accent); align-items: center; justify-content: center; flex-direction: column; gap: 8px;">
            <span style="font-weight: 500; font-size: 13px; color: var(--text-primary);">松开鼠标以载入视频文件</span>
          </div>
        </div>

        <!-- V3.2 Privacy Blur Interval Bar -->
        <div style="padding: 12px 16px; background: var(--bg-surface); border-top: 1px solid var(--border-subtle);">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 10px;">
            <span style="font-size: 11.5px; font-weight: 600; color: var(--text-secondary);">🛡️ 区间隐私高斯模糊 (人脸/邮箱脱敏)</span>
            <div style="display: flex; gap: 8px; flex-shrink: 0;">
              <button class="btn btn-sm btn-primary" id="btn-draw-blur" onclick="openBlurModal()" style="font-size: 11px;">⛶ 放大画面精准框选</button>
              <button class="btn btn-sm" onclick="addQuickBlurZone()" style="font-size: 11px;">+ 手动填区间</button>
            </div>
          </div>
          <div id="privacy-blur-list" style="display: flex; flex-direction: column; gap: 6px; margin-top: 8px;">
            <!-- Dynamic blur rules -->
          </div>
        </div>

        <!-- Video Beat Strip -->
        <div style="padding: 16px; background: var(--bg-header); border-top: 1px solid var(--border-subtle);">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 10px;">
            <div style="display: flex; flex-direction: column; gap: 2px; min-width: 0;">
              <span class="mono" style="font-size: 11.5px; font-weight: 600; color: var(--text-primary); white-space: nowrap;">OpenScreen 运镜与交互节拍</span>
              <span id="beats-breakdown-text" class="mono" style="font-size: 10.5px; color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">检测中...</span>
            </div>
            <span id="beats-count-badge" class="tag mono tag-active" style="font-size: 10.5px;">0 处动作</span>
          </div>

          <!-- Interactive Timeline Track -->
          <div id="beats-timeline-bar" 
               style="height: 28px; background: var(--bg-well); border-radius: var(--r-control); position: relative; overflow: hidden; border: 1px solid var(--border-subtle); cursor: pointer;"
               title="点击时间轴任意位置可跳转播放">
            <div id="timeline-playhead" style="position: absolute; top:0; bottom:0; width: 2px; background: var(--color-danger); z-index: 10; pointer-events: none; left: 0%; box-shadow: 0 0 6px var(--color-danger);"></div>
          </div>

          <!-- Interactive Storyboard Phases Track -->
          <div id="phases-storyboard-bar" style="display: flex; gap: 6px; margin-top: 8px; min-height: 26px; overflow-x: auto;" title="分镜阶段条：点击分镜可跳转播放">
            <!-- Dynamic phase blocks -->
          </div>

          <!-- Mini Beat Chips Row -->
          <div id="beats-chips-container" style="display: flex; gap: 6px; overflow-x: auto; margin-top: 10px; padding-bottom: 2px;">
            <!-- Dynamic chips -->
          </div>
        </div>
      </section>

      <!-- Video Library Drawer -->
      <section class="card" style="padding: 16px;">
        <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px;">
          <span style="font-weight: 600; font-size: 12.5px; color: var(--text-primary);">录屏媒体库</span>
          <div style="display: flex; align-items: center; gap: 6px; flex-shrink: 0;">
            <button type="button" class="btn btn-sm" id="btn-cleanup-storage" onclick="cleanupStudioStorage()" title="清理旧成片、历史导入副本与临时语音缓存（保留最近 5 个项目与全部克隆音色）">
              <span id="storage-cleanup-label">清理缓存</span>
            </button>
            <button class="btn btn-sm" onclick="fetchRecordings()">
              <svg class="icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
              <span>刷新</span>
            </button>
          </div>
        </div>
        <div style="font-size: 11px; color: var(--text-muted); margin-bottom: 12px; line-height: 1.5;">
          自动读取下载目录的 OpenScreen 导出成片与已导入视频，点击直接切换载入
        </div>
        <div id="media-library-list" style="max-height: 220px; overflow-y: auto; padding-right: 4px;">
          <!-- Dynamically populated -->
        </div>
      </section>

      <!-- Voice Calibration Rack -->
      <section class="card" style="padding: 16px;">
        <div style="display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px;">
          <span style="font-weight: 600; font-size: 12.5px; color: var(--text-primary); white-space: nowrap;">解说音色与语速</span>
          <div style="display: flex; align-items: center; gap: 8px; flex-shrink: 0;">
            <button type="button" class="btn btn-sm" id="btn-open-voice-ext" onclick="openVoiceExtModal()" title="安装或关联本地 F5-TTS 克隆引擎，管理专属克隆音色">管理克隆音色</button>
            <span class="tag mono" id="speed-meter">4.3 字/秒</span>
          </div>
        </div>

        <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px;" id="voice-rack">
          <!-- Dynamically populated -->
        </div>

        <div style="margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border-subtle); display: flex; align-items: center; justify-content: space-between; gap: 12px;">
          <span style="color: var(--text-secondary); font-size: 12px;">播报语速微调基准</span>
          <div style="display: flex; align-items: center; gap: 10px;">
            <input type="range" id="rate-slider" min="-20" max="30" step="5" value="0" style="accent-color: var(--color-accent); width: 120px; cursor: pointer;" oninput="updateSpeedMeter(this.value)">
            <span class="mono" id="rate-label" style="font-size: 11.5px; width: 38px; text-align: right;">0%</span>
          </div>
        </div>
      </section>

    </div>

    <!-- RIGHT COLUMN: AI Script Director & Synthesis Deck -->
    <div style="display: flex; flex-direction: column; gap: 20px; min-width: 0;">
      
      <!-- Script Director Console -->
      <section class="card" style="display: flex; flex-direction: column; flex: 1;">
        <div class="card-header">
          <div style="display: flex; align-items: center; gap: 8px;">
            <span style="font-weight: 600; font-size: 12px; color: var(--text-primary);">解说文案与分镜</span>
            <span class="tag mono" id="duration-target-pill">时长预算: --s</span>
          </div>
          <span id="fit-status-badge" class="tag" style="background: var(--bg-surface-raised); color: var(--text-muted);">待分析</span>
        </div>

        <!-- Command Bar -->
        <div style="padding: 12px 16px; background: var(--bg-header); border-bottom: 1px solid var(--border-subtle); display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;">
          <div style="display: flex; align-items: center; gap: 12px;">
            <button class="btn btn-primary" id="btn-adapt-script" onclick="triggerSmartAdaptScript()" disabled style="opacity: 0.45; cursor: not-allowed; font-weight: 600; padding: 0 16px; font-size: 12px;">
              智能拟合分镜文案
            </button>
            <span id="adapt-hint-badge" class="mono" style="font-size: 11px; color: var(--text-muted);">
              下方输入操作要点后激活
            </span>
          </div>
          <div style="display: flex; align-items: center; gap: 8px;">
            <button class="btn btn-sm" onclick="openPronunciationModal()" title="V3.5 多音字智能纠偏引擎：内置 130+ 教程高频多音词，支持自定义读音且不改字幕原文">
              <span>🗣️ 多音字纠偏</span>
              <span id="pron-count-pill" class="tag mono tag-active" style="font-size: 10px; padding: 2px 7px;">130+</span>
            </button>
            <button class="btn btn-sm" onclick="openLlmModal()" title="绑定大模型并控制提示词风格与限制">
              <svg class="icon" viewBox="0 0 24 24"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>
              <span>模型与提示词设置</span>
              <span id="llm-status-pill" class="tag mono" style="font-size: 10px; padding: 2px 7px;">读取中...</span>
            </button>
          </div>
        </div>

        <!-- Script Editor -->
        <div style="padding: 16px; flex: 1; display: flex; flex-direction: column; gap: 16px;">
          <!-- Storyboard & Narration Linkage Monitor Bar -->
          <div id="storyboard-sync-monitor" style="background: var(--bg-header); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 12px 14px; display: none;">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 10px;">
              <span class="mono" style="font-size: 11.5px; font-weight: 600; color: var(--text-primary); display: flex; align-items: center; gap: 6px;">
                <span>分镜音画同步状态</span>
              </span>
              <span id="storyboard-sync-summary" class="tag mono tag-active" style="font-size: 10.5px;">待润色拟合</span>
            </div>
            <div id="storyboard-phase-cards" style="display: grid; grid-template-columns: repeat(auto-fill, minmax(156px, 1fr)); gap: 8px;">
              <!-- Dynamic Cards -->
            </div>
          </div>

          <textarea id="script-textarea" 
                    placeholder="在此输入本段视频的操作要点草稿或步骤总结...&#10;例如：在左侧进入工单管理，点击新建工单，输入报修设备与故障现象，指定派发给张工并提交...&#10;&#10;输入后点击上方「智能拟合分镜文案」，系统将根据当前视频的运镜节奏与物理时长，自动生成音画严密卡点的分段解说词。"
                    style="flex: 1; min-height: 280px; width: 100%; background: var(--bg-well); border: 1px solid var(--border-default); border-radius: var(--r-card); padding: 14px 16px; font-size: 13px; line-height: 1.75; color: var(--text-primary); resize: vertical; outline: none; font-family: var(--font-display);"
                    oninput="handleScriptInput()"></textarea>

          <!-- Timeline Budget Monitor Bar -->
          <div style="display: flex; align-items: center; justify-content: space-between; padding: 10px 14px; background: var(--bg-header); border-radius: var(--r-card); border: 1px solid var(--border-subtle); flex-wrap: wrap; gap: 12px;">
            <div style="display: flex; gap: 16px; font-size: 11.5px;" class="mono">
              <span id="char-count-text">字数: 0 字</span>
              <span id="speech-sec-text">朗读预估: 0.0s</span>
              <span id="delta-sec-text">时间偏差: 0.0s</span>
            </div>
            <div style="display: flex; align-items: center; gap: 14px; flex-wrap: wrap;">
              <div style="display: flex; align-items: center; gap: 8px; font-size: 11.5px; color: var(--text-secondary);">
                <span>字幕样式</span>
                <select id="sub-fontsize-select" onchange="handleSubtitleModeChange()" style="background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 28px; padding: 0 8px; font-size: 11.5px; outline: none; cursor: pointer;">
                  <option value="9.5">微缩 (9.5pt)</option>
                  <option value="10.5" selected>标准 (10.5pt 推荐)</option>
                  <option value="12">放大 (12.0pt)</option>
                  <option value="none">不压制字幕 (仅导出 SRT)</option>
                </select>
              </div>
              <div id="sub-extra-options-wrap" style="display: flex; align-items: center; gap: 14px; flex-wrap: wrap;">
                <label style="display: flex; align-items: center; gap: 6px; font-size: 11.5px; cursor: pointer; user-select: none; color: var(--text-primary);" title="V3.6 零遮挡瘦身模式：原画面 100% 不缩放，底部外扩 96px 居中专属字幕槽，永不遮挡按钮与弹窗">
                  <input type="checkbox" id="subtitle-dock-toggle" style="accent-color: var(--color-accent);">
                  <span>底部独立字幕槽 (零遮挡)</span>
                </label>
                <label style="display: flex; align-items: center; gap: 6px; font-size: 11.5px; cursor: pointer; user-select: none; color: var(--text-primary);" title="开启后将自动调用已绑定的 AI 大模型，将同步字幕翻译为双语对照字幕">
                  <input type="checkbox" id="bilingual-sub-toggle" onchange="handleBilingualToggle()" style="accent-color: var(--color-accent);">
                  <span>双语字幕</span>
                </label>
                <div id="bilingual-options-wrap" style="display: none; align-items: center; gap: 8px; font-size: 11.5px; color: var(--text-secondary);">
                  <select id="bilingual-lang-select" onchange="saveBilingualPrefs()" title="选择副字幕目标语言" style="background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 28px; padding: 0 8px; font-size: 11.5px; outline: none; cursor: pointer;">
                    <option value="English">英语 (English)</option>
                    <option value="Japanese">日语 (日本語)</option>
                    <option value="Korean">韩语 (한국어)</option>
                    <option value="Traditional Chinese">繁体中文</option>
                    <option value="Spanish">西班牙语 (Español)</option>
                    <option value="French">法语 (Français)</option>
                    <option value="German">德语 (Deutsch)</option>
                    <option value="custom">自定义语言...</option>
                  </select>
                  <input type="text" id="bilingual-custom-lang" placeholder="如：泰语 / 印尼语" onchange="saveBilingualPrefs()" style="display: none; width: 120px; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 28px; padding: 0 8px; font-size: 11.5px; outline: none;">
                  <select id="bilingual-order-select" onchange="saveBilingualPrefs()" title="双语上下排布顺序" style="background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 28px; padding: 0 8px; font-size: 11.5px; outline: none; cursor: pointer;">
                    <option value="orig_top">上原文 · 下译文</option>
                    <option value="trans_top">上译文 · 下原文</option>
                  </select>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- Master Synthesis Deck -->
        <div style="padding: 16px; border-top: 1px solid var(--border-subtle); background: var(--bg-header); border-bottom-left-radius: var(--r-panel); border-bottom-right-radius: var(--r-panel); display: flex; flex-direction: column; gap: 10px;">
          <button id="render-master-btn" class="btn btn-primary" style="width: 100%; min-height: 40px; font-size: 13px;" onclick="startMasterSynthesis()">
            导出成片 (渲染视频 + AI配音 + 同步字幕)
          </button>
          <div id="render-progress-panel" style="display: none; flex-direction: column; gap: 8px; padding: 12px 14px; background: var(--bg-well); border: 1px solid var(--border-subtle); border-radius: var(--r-card);">
            <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 12px;">
              <div style="display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1;">
                <svg class="icon spin" viewBox="0 0 24 24" style="width: 13px; height: 13px; color: var(--color-accent);"><circle cx="12" cy="12" r="10" stroke="currentColor" stroke-width="3" fill="none" stroke-dasharray="31.4 31.4"/></svg>
                <span id="render-progress-label" style="color: var(--text-primary); font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">准备渲染…</span>
              </div>
              <div style="display: flex; align-items: center; gap: 8px; flex-shrink: 0;">
                <span id="render-progress-meta" class="tag mono">0% · 0s</span>
                <button type="button" id="render-cancel-btn" class="btn btn-sm" style="color: var(--color-danger);" onclick="cancelMasterSynthesis()">取消渲染</button>
              </div>
            </div>
            <div style="width: 100%; height: 4px; background: var(--border-default); border-radius: var(--r-pill); overflow: hidden;">
              <div id="render-progress-fill" style="width: 6%; height: 100%; background: var(--color-accent); transition: width 260ms ease-out;"></div>
            </div>
          </div>
        </div>
      </section>

      <!-- Synthesis Result Drawer -->
      <section id="result-deck" class="card" style="display: none; padding: 16px; border: 1px solid var(--color-success);">
        <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; flex-wrap: wrap; gap: 8px;">
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
            <span style="color: var(--color-success); font-weight: 700; font-size: 13px;">渲染完成</span>
            <span class="mono" id="result-filename-badge" style="font-size: 11px; color: var(--text-secondary);"></span>
            <span class="tag mono" id="result-bilingual-badge" style="display: none; font-size: 10px;"></span>
          </div>
          <div style="display: flex; gap: 8px; flex-wrap: wrap;">
            <button type="button" id="btn-reveal-video" class="btn btn-sm" onclick="revealResultVideoInFolder()" style="display: none;">打开所在文件夹</button>
            <a id="btn-dl-srt" href="#" download class="btn btn-sm">下载字幕 (SRT)</a>
            <a id="btn-dl-mp3" href="#" download class="btn btn-sm">下载音频 (MP3)</a>
            <a id="btn-dl-video" href="#" download class="btn btn-sm btn-primary">下载成片 (MP4)</a>
          </div>
        </div>
        <video id="final-playback-monitor" controls style="width: 100%; max-height: 340px; background: #000; border-radius: var(--r-card); outline: none;"></video>

        <!-- V3.2 Export Sync Self-Check Report & Verification Grid -->
        <div id="sync-check-report" style="display: none; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border-subtle);">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; flex-wrap: wrap; gap: 6px;">
            <span style="font-weight: 700; font-size: 12px; color: var(--text-primary);">🔍 导出音画卡点自检报告 & 分镜九宫格</span>
            <span id="sync-check-summary" class="tag mono tag-active" style="font-size: 10px;">全部达标</span>
          </div>
          <div id="sync-check-warnings" style="display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px;"></div>
          <div id="sync-check-grid-wrap" style="display: none;">
            <a id="sync-check-grid-link" href="#" onclick="openGridLightbox(event)" title="点击放大查看高清核验图（按 Esc 关闭）" style="display: block;">
              <img id="sync-check-grid-img" src="" alt="分镜卡点自检九宫格" style="width: 100%; border-radius: var(--r-card); border: 1px solid var(--border-default); cursor: zoom-in;">
            </a>
          </div>
        </div>
      </section>

    </div>
  </main>

  <!-- In-Page Sync Grid Lightbox Modal (avoids broken target=_blank popups in Electron) -->
  <div id="grid-lightbox-modal" onclick="if(event.target===this) closeGridLightbox()" style="position: fixed; inset: 0; background: var(--backdrop-picker); backdrop-filter: blur(6px); display: none; z-index: 1080; align-items: center; justify-content: center; padding: 24px;">
    <div class="card" style="max-width: 94vw; max-height: 92vh; display: flex; flex-direction: column; overflow: hidden; border: 1px solid var(--border-default);">
      <div class="card-header" style="padding: 10px 16px;">
        <span style="font-weight: 600; font-size: 12.5px; color: var(--text-primary);">分镜卡点自检九宫格（高清核验）</span>
        <button type="button" class="btn btn-sm" onclick="closeGridLightbox()">✕ 关闭</button>
      </div>
      <div style="padding: 12px; overflow: auto; background: var(--bg-well); display: flex; justify-content: center;">
        <img id="grid-lightbox-img" src="" alt="高清核验图" style="max-width: 100%; max-height: calc(92vh - 80px); object-fit: contain; border-radius: var(--r-control);">
      </div>
    </div>
  </div>

  <!-- LLM & Prompt Control Modal -->
  <div id="llm-modal" style="position: fixed; inset: 0; background: var(--backdrop-modal); backdrop-filter: blur(5px); display: none; z-index: 999; align-items: center; justify-content: center; padding: 20px;">
    <div class="card" style="width: 660px; max-width: 100%; max-height: 90vh; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 16px 50px rgba(0,0,0,0.35); border: 1px solid var(--border-default);">
      
      <!-- Modal Header -->
      <div class="card-header" style="padding: 12px 18px;">
        <div style="display: flex; align-items: center; gap: 8px;">
          <svg class="icon" viewBox="0 0 24 24"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>
          <span style="font-weight: 700; font-size: 13px; color: var(--text-primary);">模型与提示词设置</span>
        </div>
        <button class="btn btn-sm" onclick="closeLlmModal()" style="padding: 2px 8px; font-size: 12px;">✕</button>
      </div>

      <!-- Modal Body -->
      <div style="padding: 16px 18px; overflow-y: auto; display: flex; flex-direction: column; gap: 14px;">
        
        <!-- Section 1: Provider & Credentials -->
        <div style="background: var(--bg-header); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 12px 14px;">
          <div style="font-weight: 600; font-size: 12px; color: var(--text-primary); margin-bottom: 10px; display: flex; justify-content: space-between; align-items: center;">
            <span>1. 模型服务商与 API Key</span>
            <span class="mono" style="font-size: 10px; color: var(--text-muted);">兼容标准 OpenAI 协议</span>
          </div>

          <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px;">
            <div>
              <label style="display: block; font-size: 11px; color: var(--text-secondary); margin-bottom: 4px;">服务商预设：</label>
              <select id="llm-provider-select" onchange="handleProviderChange(this.value)" style="width: 100%; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 32px; padding: 0 10px; font-size: 12px; outline: none; cursor: pointer;">
                <option value="deepseek">DeepSeek (推荐 · 快速高质)</option>
                <option value="openai">OpenAI (GPT-4o / GPT-4o-mini)</option>
                <option value="zhipu">智谱 AI (GLM-4 / GLM-5)</option>
                <option value="siliconflow">硅基流动 SiliconFlow</option>
                <option value="moonshot">月之暗面 Kimi</option>
                <option value="qwen">阿里通义千问</option>
                <option value="custom">本地 Ollama / 自定义代理接口</option>
              </select>
            </div>
            <div>
              <label style="display: block; font-size: 11px; color: var(--text-secondary); margin-bottom: 4px;">模型名称 (Model)：</label>
              <input type="text" id="llm-model-input" placeholder="例如: glm-5.3-flash" style="width: 100%; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 32px; padding: 0 10px; font-size: 12px; outline: none;">
            </div>
          </div>

          <div style="margin-bottom: 10px;">
            <label style="display: block; font-size: 11px; color: var(--text-secondary); margin-bottom: 4px;">接口地址 (Base URL)：</label>
            <input type="text" id="llm-url-input" placeholder="https://api.deepseek.com/v1" style="width: 100%; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 32px; padding: 0 10px; font-size: 12px; outline: none;">
          </div>

          <div style="margin-bottom: 10px;">
            <label style="display: block; font-size: 11px; color: var(--text-secondary); margin-bottom: 4px;">API 密钥 (API Key)：</label>
            <div style="display: flex; gap: 8px;">
              <input type="password" id="llm-key-input" placeholder="sk-..." style="flex: 1; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); min-height: 32px; padding: 0 10px; font-size: 12px; outline: none; font-family: var(--font-mono);">
              <button class="btn btn-sm" type="button" onclick="toggleKeyVisibility()" style="padding: 0 10px;" title="显示/隐藏密钥">
                <svg class="icon" viewBox="0 0 24 24"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
              </button>
            </div>
          </div>

          <div style="display: flex; align-items: center; justify-content: space-between; margin-top: 8px; flex-wrap: wrap; gap: 6px;">
            <button class="btn btn-sm" id="btn-test-llm" type="button" onclick="testLlmConn()">
              测试连通性
            </button>
            <span id="test-conn-msg" class="mono" style="font-size: 11px;"></span>
          </div>
        </div>

        <!-- Section 2: System Role & Master Prompt -->
        <div style="background: var(--bg-header); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 12px 14px;">
          <div style="font-weight: 600; font-size: 12px; color: var(--text-primary); margin-bottom: 6px;">
            2. 系统人设与主提示词 (System Directive)
          </div>
          <textarea id="llm-sys-prompt" style="width: 100%; min-height: 68px; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 10px 12px; font-size: 12px; line-height: 1.5; outline: none; resize: vertical;"></textarea>
        </div>

        <!-- Section 3: Style Directives & Constraints -->
        <div style="background: var(--bg-header); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 12px 14px;">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
            <span style="font-weight: 600; font-size: 12px; color: var(--text-primary);">3. 文案风格与润色限制控制 (Style & Constraints)</span>
            <span style="font-size: 10px; color: var(--text-muted);">点击快捷注入规则</span>
          </div>

          <!-- Quick Tag Pills -->
          <div style="display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 8px;">
            <button class="btn btn-sm" type="button" onclick="appendStyleTag('口语自然流利，像同事在身边指引讲解')" style="min-height: 26px; font-size: 10.5px; padding: 0 10px; border-radius: var(--r-pill);">自然口语化</button>
            <button class="btn btn-sm" type="button" onclick="appendStyleTag('步骤明确清晰，避免歧义，小白也能看懂')" style="min-height: 26px; font-size: 10.5px; padding: 0 10px; border-radius: var(--r-pill);">清晰易懂</button>
            <button class="btn btn-sm" type="button" onclick="appendStyleTag('剔除大话套话，聚焦干练操作步骤')" style="min-height: 26px; font-size: 10.5px; padding: 0 10px; border-radius: var(--r-pill);">干练紧凑</button>
            <button class="btn btn-sm" type="button" onclick="appendStyleTag('用词规范标准，适合企业交付与培训')" style="min-height: 26px; font-size: 10.5px; padding: 0 10px; border-radius: var(--r-pill);">商务规范</button>
            <button class="btn btn-sm" type="button" onclick="appendStyleTag('100% 严格依照真实操作，严禁虚构未提及的功能')" style="min-height: 26px; font-size: 10.5px; padding: 0 10px; border-radius: var(--r-pill);">严禁虚构</button>
            <button class="btn btn-sm" type="button" onclick="appendStyleTag('去掉机械生硬的播音腔与公文腔调')" style="min-height: 26px; font-size: 10.5px; padding: 0 10px; border-radius: var(--r-pill);">去播音腔</button>
          </div>

          <textarea id="llm-style-prompt" style="width: 100%; min-height: 88px; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 10px 12px; font-size: 12px; line-height: 1.5; outline: none; resize: vertical;"></textarea>
        </div>

      </div>

      <!-- Modal Footer -->
      <div class="card-header" style="border-top: 1px solid var(--border-subtle); border-bottom: none; border-radius: 0; padding: 12px 18px; justify-content: flex-end; gap: 10px;">
        <button class="btn" onclick="closeLlmModal()">取消</button>
        <button class="btn btn-primary" onclick="saveLlmSettings()">保存配置</button>
      </div>

    </div>
  </div>

  <!-- V3.2 Fullscreen Privacy Blur Picker Modal -->
  <div id="blur-picker-modal" style="position: fixed; inset: 0; background: var(--backdrop-picker); backdrop-filter: blur(6px); display: none; z-index: 1050; align-items: center; justify-content: center; padding: 20px;">
    <div class="card" style="width: 92vw; max-width: 1280px; height: 88vh; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 20px 60px rgba(0,0,0,0.45); border: 1px solid var(--border-default);">
      <div class="card-header" style="padding: 10px 16px;">
        <div style="display: flex; align-items: center; gap: 10px;">
          <span style="font-weight: 700; font-size: 13px; color: var(--text-primary);">🛡️ 高清大图隐私打码框选器</span>
          <span class="tag mono" id="blur-modal-time-pill" style="font-size: 11px;">当前帧: 0.0s</span>
          <span style="font-size: 11px; color: var(--text-muted);">拖动下方进度条定位画面，然后在视频上按住鼠标左键拖拽框选</span>
        </div>
        <button class="btn btn-sm" onclick="closeBlurModal()" style="padding: 2px 8px; font-size: 12px;">✕ 关闭</button>
      </div>

      <!-- Large Interactive Video Stage -->
      <div id="blur-modal-stage" style="flex: 1; background: #000; position: relative; display: flex; align-items: center; justify-content: center; overflow: hidden; min-height: 0;">
        <div id="blur-video-box" style="position: relative; display: inline-flex; max-width: 100%; max-height: 100%; align-items: center; justify-content: center;">
          <video id="blur-modal-video" playsinline style="max-width: 100%; max-height: calc(88vh - 185px); display: block; object-fit: contain; pointer-events: none; user-select: none;"></video>
          <div id="blur-modal-draw-layer" style="position: absolute; inset: 0; cursor: crosshair; z-index: 10;">
            <!-- Existing blur zones preview on current frame -->
            <div id="blur-modal-existing-layer" style="position: absolute; inset: 0; pointer-events: none;"></div>
            <!-- Active selection box: pure borderless frosted-glass Gaussian blur preview -->
            <div id="blur-modal-active-box" style="display: none; position: absolute; border: none; border-radius: var(--r-tile); background: rgba(255, 255, 255, 0.04); backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px); box-shadow: 0 0 12px rgba(0, 0, 0, 0.14); pointer-events: none;"></div>
          </div>
        </div>
      </div>

      <!-- Scrubber & Time Range Controls -->
      <div style="padding: 12px 16px; background: var(--bg-header); border-top: 1px solid var(--border-subtle); display: flex; flex-direction: column; gap: 10px;">
        <div style="display: flex; align-items: center; gap: 10px;">
          <button class="btn btn-sm" id="blur-modal-play-btn" onclick="toggleBlurModalPlay()" style="min-width: 58px;">▶ 播放</button>
          <input type="range" id="blur-modal-scrubber" min="0" max="100" step="0.1" value="0" oninput="seekBlurModalVideo(this.value)" style="flex: 1; accent-color: var(--color-accent); cursor: pointer;">
          <span class="mono" id="blur-modal-dur-text" style="font-size: 11px; color: var(--text-secondary); min-width: 96px; text-align: right;">0.0s / 0.0s</span>
        </div>
        <div style="display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;">
          <div class="mono" style="display: flex; align-items: center; gap: 8px; font-size: 11px; flex-wrap: wrap;">
            <span>生效区间：</span>
            <input type="number" id="blur-modal-start" step="0.1" value="0" style="width: 68px; min-height: 28px; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 0 8px; font-size: 11px;">
            <button class="btn btn-sm" onclick="setBlurModalBound('start')" style="font-size: 10.5px;">设为当前秒</button>
            <span>至</span>
            <input type="number" id="blur-modal-end" step="0.1" value="10" style="width: 68px; min-height: 28px; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 0 8px; font-size: 11px;">
            <button class="btn btn-sm" onclick="setBlurModalBound('end')" style="font-size: 10px; padding: 2px 6px;">设为当前秒</button>
            <span id="blur-modal-rect-info" style="color: var(--text-muted); margin-left: 6px;">尚未框选区域（请在上方大图中拖拽画框）</span>
          </div>
          <div style="display: flex; align-items: center; gap: 8px;">
            <button class="btn btn-sm" onclick="clearBlurModalSelection()">重画</button>
            <button class="btn btn-primary" id="btn-confirm-blur-modal" onclick="confirmBlurModalZone()" disabled style="opacity: 0.5; padding: 6px 14px; font-size: 12px;">✓ 确认添加此打码区间</button>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- V3.5 Pronunciation / Polyphone Dictionary Modal -->
  <div id="pron-modal" style="position: fixed; inset: 0; background: var(--backdrop-modal); backdrop-filter: blur(5px); display: none; z-index: 1020; align-items: center; justify-content: center; padding: 20px;">
    <div class="card" style="width: 680px; max-width: 100%; max-height: 88vh; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 16px 50px rgba(0,0,0,0.35); border: 1px solid var(--border-default);">
      <div class="card-header" style="padding: 12px 18px;">
        <div style="display: flex; align-items: center; gap: 8px;">
          <span style="font-weight: 700; font-size: 13px; color: var(--text-primary);">🗣️ 多音字发音纠偏引擎 (V3.5)</span>
          <span class="tag mono tag-active" id="pron-modal-stats" style="font-size: 10px;">内置 130+ 条生效中</span>
        </div>
        <button class="btn btn-sm" onclick="closePronunciationModal()" style="padding: 2px 8px; font-size: 12px;">✕</button>
      </div>
      <div style="padding: 14px 18px; overflow-y: auto; display: flex; flex-direction: column; gap: 12px;">
        <div style="background: var(--bg-header); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 12px 14px; font-size: 11px; color: var(--text-secondary); line-height: 1.6;">
          <b>原理说明：</b>仅矫正配音发声，<b>画面字幕 100% 保持您的原始正确汉字</b>。已内置解决 <code>弹窗(tán)</code>、<code>大都是/都是(dōu)</code>、<code>微调/调优(tiáo)</code>、<code>时长/很长(cháng)</code>、<code>重跑/重做/重置(chóng)</code>、<code>一行/多行(háng)</code>、<code>切换/切回(qiē)</code> 等 130+ 软件讲解高频多音词。
        </div>

        <!-- Custom Rules Editor -->
        <div style="background: var(--bg-header); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 12px 14px;">
          <div style="font-weight: 600; font-size: 12px; color: var(--text-primary); margin-bottom: 8px;">
            自定义发音纠偏（支持写「带调拼音」如 <code>tan2 chuang1</code> 或「同音字」如 <code>谈窗</code>）
          </div>
          <div style="display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap;">
            <input type="text" id="pron-input-word" placeholder="易错原词，如：重压" style="flex: 1; min-width: 120px; min-height: 32px; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 0 10px; font-size: 12px; outline: none;">
            <input type="text" id="pron-input-reading" placeholder="目标读音，如：chong2 ya1 或 虫压" style="flex: 1.4; min-width: 180px; min-height: 32px; background: var(--bg-well); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 0 10px; font-size: 12px; outline: none;">
            <button class="btn btn-primary btn-sm" onclick="addCustomPronRule()" style="padding: 6px 14px;">+ 添加规则</button>
          </div>
          <div id="pron-custom-list" style="display: flex; flex-direction: column; gap: 6px; max-height: 180px; overflow-y: auto;"></div>
        </div>

        <!-- Builtin Preview -->
        <details style="background: var(--bg-header); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 12px 14px;">
          <summary style="cursor: pointer; font-weight: 600; font-size: 12px; color: var(--text-primary); user-select: none;">
            查看内置软件教程多音字词库（已自动拦截 rjieba 错切词）
          </summary>
          <div id="pron-builtin-grid" class="mono" style="margin-top: 10px; display: flex; flex-wrap: wrap; gap: 6px; max-height: 200px; overflow-y: auto;"></div>
        </details>
      </div>
      <div class="card-header" style="border-top: 1px solid var(--border-subtle); border-bottom: none; border-radius: 0; padding: 12px 16px; justify-content: flex-end; gap: 8px;">
        <button class="btn" onclick="closePronunciationModal()">关闭</button>
      </div>
    </div>
  </div>

  <!-- V4.0 Voice Cloning Extension & Custom Voices Modal -->
  <div id="voice-ext-modal" style="position: fixed; inset: 0; background: var(--backdrop-modal); backdrop-filter: blur(5px); display: none; z-index: 1030; align-items: center; justify-content: center; padding: 20px;">
    <div class="card" role="dialog" aria-modal="true" aria-labelledby="voice-ext-title" style="width: 680px; max-width: 100%; max-height: 88vh; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 16px 48px rgba(0,0,0,0.32); border: 1px solid var(--border-default);">
      <div class="card-header" style="padding: 12px 16px; flex-shrink: 0;">
        <div style="display: flex; align-items: center; gap: 10px; min-width: 0;">
          <span id="voice-ext-title" style="font-weight: 700; font-size: 13px; color: var(--text-primary); white-space: nowrap;">声音克隆扩展</span>
          <span id="voice-ext-header-badge" class="tag mono">检测中</span>
        </div>
        <button type="button" class="btn btn-sm" onclick="closeVoiceExtModal()" aria-label="关闭">✕</button>
      </div>

      <!-- Segmented Tabs (mirrored 1:1 from Editor .paneTabs) -->
      <div style="padding: 12px 16px; border-bottom: 1px solid var(--border-subtle); background: var(--bg-surface); flex-shrink: 0;">
        <div class="seg-tabs" role="tablist">
          <button type="button" role="tab" aria-selected="true" id="vext-tab-voices" class="seg-tab active" onclick="switchVoiceExtTab('voices')">我的音色</button>
          <button type="button" role="tab" aria-selected="false" id="vext-tab-engine" class="seg-tab" onclick="switchVoiceExtTab('engine')">扩展引擎</button>
        </div>
      </div>

      <!-- Modal Body -->
      <div style="padding: 16px; overflow-y: auto; display: flex; flex-direction: column; gap: 16px; flex: 1; min-height: 0;">
        <!-- Inline feedback banner -->
        <div id="vext-feedback" style="display: none; padding: 10px 12px; border-radius: var(--r-card); font-size: 12px; line-height: 1.5; border: 1px solid var(--border-subtle);"></div>

        <!-- TAB 1: My Custom Voices -->
        <div id="vext-panel-voices" style="display: flex; flex-direction: column; gap: 16px;">
          <div id="vext-engine-hint" style="display: none; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 14px; border-radius: var(--r-card); background: var(--color-warning-subtle); border: 1px solid var(--border-subtle); font-size: 12px; color: var(--text-secondary);">
            <span>当前尚未就绪本地克隆引擎（PyTorch + F5-TTS），添加后的音色需先配置引擎才可试听和合成。</span>
            <button type="button" class="btn btn-sm" onclick="switchVoiceExtTab('engine')">去配置引擎</button>
          </div>

          <!-- Existing custom voices -->
          <div style="display: flex; flex-direction: column; gap: 8px;">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px;">
              <div style="display: flex; flex-direction: column; gap: 2px; min-width: 0;">
                <span style="font-weight: 600; font-size: 12px; color: var(--text-primary);">已添加的克隆音色</span>
                <span style="font-size: 11px; color: var(--text-muted);">渲染出可试听的样音后，才会出现在左侧主音色列表供选择。</span>
              </div>
              <button type="button" class="btn btn-sm" id="vext-open-dir-btn" onclick="openVoiceCustomDir()" style="display: none;">打开素材目录</button>
            </div>
            <div id="vext-custom-list" style="display: flex; flex-direction: column; gap: 8px;"></div>
          </div>

          <!-- Add / Edit custom voice form -->
          <div style="background: var(--bg-well); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 16px; display: flex; flex-direction: column; gap: 12px;">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px;">
              <span id="vext-form-title" style="font-weight: 600; font-size: 12.5px; color: var(--text-primary);">新增克隆音色</span>
              <span id="vext-edit-badge" class="tag mono tag-active" style="display: none;">编辑中</span>
            </div>
            <div id="vext-edit-hint" style="display: none; font-size: 11.5px; color: var(--text-muted); line-height: 1.5;">修改名称、参考文本或替换录音后，保存时会自动重新渲染试听样音；渲染完成前暂不显示在主列表。</div>
            <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 12px;">
              <div style="display: flex; flex-direction: column; gap: 4px;">
                <label for="vext-name-input" style="font-size: 11.5px; color: var(--text-secondary);">音色名称</label>
                <input type="text" id="vext-name-input" placeholder="例如：张明" style="width: 100%; min-height: 32px; background: var(--bg-surface); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 0 10px; font-size: 12px; outline: none;">
              </div>
              <div style="display: flex; flex-direction: column; gap: 4px;">
                <label for="vext-role-input" style="font-size: 11.5px; color: var(--text-secondary);">角色简介（选填）</label>
                <input type="text" id="vext-role-input" placeholder="例如：产品讲师" style="width: 100%; min-height: 32px; background: var(--bg-surface); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 0 10px; font-size: 12px; outline: none;">
              </div>
            </div>
            <div style="display: flex; flex-direction: column; gap: 6px;">
              <label style="font-size: 11.5px; color: var(--text-secondary);">参考音频（建议 5~15 秒干净单人说话，自动转为 24kHz 单声道 WAV）</label>
              <div id="vext-audio-dropzone"
                   role="button"
                   tabindex="0"
                   onclick="document.getElementById('vext-audio-file').click()"
                   onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();document.getElementById('vext-audio-file').click();}"
                   style="display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 14px; border: 1px dashed var(--border-default); border-radius: var(--r-card); background: var(--bg-surface); cursor: pointer; transition: border-color 140ms ease, background-color 140ms ease;">
                <div style="display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1;">
                  <span class="btn btn-sm" style="pointer-events: none;">选择音频文件</span>
                  <span id="vext-audio-picked-info" class="mono" style="font-size: 11.5px; color: var(--text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">拖拽文件到此处，或点击选择（wav / mp3 / m4a / flac，≤ 20 MB）</span>
                </div>
                <input type="file" id="vext-audio-file" accept=".wav,.mp3,.m4a,.ogg,.flac,.webm,.aac" style="display: none;" onchange="handleVoiceAudioPick(this.files)">
              </div>
            </div>
            <div style="display: flex; flex-direction: column; gap: 4px;">
              <label for="vext-reftext-input" style="font-size: 11.5px; color: var(--text-secondary);">参考文本（必须与录音里说的话完全一致）</label>
              <textarea id="vext-reftext-input" placeholder="例如：工程师接单后，移动端会立即收到推送提醒，包括精准的客户地址。" style="width: 100%; min-height: 68px; background: var(--bg-surface); border: 1px solid var(--border-default); color: var(--text-primary); border-radius: var(--r-control); padding: 10px 12px; font-size: 12px; line-height: 1.5; resize: vertical; outline: none; font-family: var(--font-display);"></textarea>
            </div>
            <div style="display: flex; justify-content: flex-end; gap: 8px;">
              <button type="button" class="btn" id="vext-cancel-edit-btn" onclick="cancelEditCustomVoice()" style="display: none;">取消编辑</button>
              <button type="button" class="btn btn-primary" id="vext-save-voice-btn" onclick="submitCustomVoiceForm()">保存并渲染样音</button>
            </div>
          </div>
        </div>

        <!-- TAB 2: Extension Engine -->
        <div id="vext-panel-engine" style="display: none; flex-direction: column; gap: 16px;">
          <div style="background: var(--bg-well); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 16px; display: flex; flex-direction: column; gap: 10px;">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 12px;">
              <span style="font-weight: 600; font-size: 12.5px; color: var(--text-primary);">本地推理引擎状态</span>
              <span id="vext-status-pill" class="tag mono">检测中</span>
            </div>
            <div style="display: grid; grid-template-columns: 88px minmax(0, 1fr); gap: 6px 12px; font-size: 12px;">
              <span style="color: var(--text-muted);">来源模式</span>
              <span id="vext-meta-source" style="color: var(--text-primary);">—</span>
              <span style="color: var(--text-muted);">加速设备</span>
              <span id="vext-meta-device" class="mono" style="color: var(--text-primary);">—</span>
              <span style="color: var(--text-muted);">环境占用</span>
              <span id="vext-meta-size" class="mono" style="color: var(--text-primary);">—</span>
              <span style="color: var(--text-muted);">Python 路径</span>
              <span id="vext-meta-path" class="mono" style="color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">—</span>
            </div>
          </div>

          <!-- Progress steps -->
          <div id="vext-progress-wrap" style="display: none; background: var(--bg-well); border: 1px solid var(--border-subtle); border-radius: var(--r-card); padding: 14px 16px; flex-direction: column; gap: 10px;">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12px;">
              <span id="vext-progress-label" style="font-weight: 600; color: var(--text-primary);">准备安装…</span>
              <div style="display: flex; align-items: center; gap: 8px; flex-shrink: 0;">
                <span style="font-size: 11px; color: var(--text-muted);">可关闭弹窗，后台继续</span>
                <span id="vext-progress-step-tag" class="tag mono tag-active">1/3</span>
              </div>
            </div>
            <div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px;">
              <div id="vext-step-venv" style="height: 4px; border-radius: var(--r-pill); background: var(--border-default);"></div>
              <div id="vext-step-deps" style="height: 4px; border-radius: var(--r-pill); background: var(--border-default);"></div>
              <div id="vext-step-verify" style="height: 4px; border-radius: var(--r-pill); background: var(--border-default);"></div>
            </div>
            <pre id="vext-log-box" class="mono" style="max-height: 150px; overflow: auto; background: var(--bg-surface); border: 1px solid var(--border-subtle); border-radius: var(--r-control); padding: 10px 12px; font-size: 11px; line-height: 1.5; color: var(--text-secondary); white-space: pre-wrap; word-break: break-all;"></pre>
          </div>

          <!-- Mirror & Actions -->
          <div id="vext-controls-wrap" style="display: flex; flex-direction: column; gap: 12px;">
            <label style="display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--text-primary); cursor: pointer; user-select: none;">
              <input type="checkbox" id="vext-mirror-toggle" checked onchange="toggleVoiceExtMirror(this.checked)" style="accent-color: var(--color-accent);">
              <span>使用国内镜像加速（清华 PyPI + hf-mirror，推荐）</span>
            </label>
            <div style="display: flex; flex-wrap: wrap; gap: 8px; align-items: center;">
              <button type="button" class="btn btn-primary" id="vext-install-btn" onclick="startVoiceExtInstall()">一键安装克隆引擎（约 3 GB）</button>
              <button type="button" class="btn" id="vext-cancel-btn" onclick="cancelVoiceExtInstall()" style="display: none;">取消安装</button>
              <button type="button" class="btn" id="vext-link-btn" onclick="linkExistingVoiceEnv()">关联已有环境</button>
              <button type="button" class="btn" id="vext-unlink-btn" onclick="unlinkVoiceEnv()" style="display: none;">解除关联</button>
              <button type="button" class="btn" id="vext-remove-btn" onclick="confirmRemoveVoiceEnv()" style="display: none; color: var(--color-danger);">卸载扩展</button>
            </div>
          </div>

          <div style="font-size: 11.5px; color: var(--text-muted); line-height: 1.6; border-top: 1px solid var(--border-subtle); padding-top: 12px;">
            说明：引擎环境、参考录音与 <code>voices.json</code> 均保存在本机用户目录，不会上传云端，软件更新也不会覆盖；卸载扩展时会保留「我的音色」里的录音素材。无独立显卡的 Windows 笔记本推理较慢，日常建议优先使用内置标准音色。
          </div>
        </div>
      </div>

      <div class="card-header" style="border-top: 1px solid var(--border-subtle); border-bottom: none; border-radius: 0; padding: 12px 16px; justify-content: flex-end; gap: 8px; flex-shrink: 0;">
        <button type="button" class="btn" onclick="closeVoiceExtModal()">关闭</button>
      </div>
    </div>
  </div>

  <audio id="voice-previewer" style="display: none;"></audio>

  <script>

    const PROVIDER_PRESETS = {
      deepseek: { url: "https://api.deepseek.com/v1", model: "deepseek-chat" },
      openai: { url: "https://api.openai.com/v1", model: "gpt-4o-mini" },
      zhipu: { url: "https://open.bigmodel.cn/api/paas/v4", model: "glm-4-flash" },
      siliconflow: { url: "https://api.siliconflow.cn/v1", model: "deepseek-ai/DeepSeek-V3" },
      moonshot: { url: "https://api.moonshot.cn/v1", model: "moonshot-v1-8k" },
      qwen: { url: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-turbo" },
      custom: { url: "http://localhost:11434/v1", model: "llama3" }
    };

    let activeVideoPath = null;
    let activeHandoffPath = '';
    let activeDuration = 42.5;
    let activeVoice = "xiaoxiao";
    let activeBeats = [];
    let voicesList = [];
    let historyProjects = [];
    let privacyBlurs = [];

    const _urlParams = new URLSearchParams(window.location.search);
    const IS_EMBEDDED_DESKTOP = _urlParams.get('embedded') === '1';
    const HAS_DESKTOP_BAR = _urlParams.get('desktopBar') === '1';
    const _STUDIO_TOKEN = (_urlParams.get('token') || '').trim();
    function withStudioToken(url) {
      if (!url || !_STUDIO_TOKEN) return url;
      const s = String(url);
      if (!s.startsWith('/media') || /[?&]token=/.test(s)) return s;
      return s + (s.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(_STUDIO_TOKEN);
    }
    if (_STUDIO_TOKEN) {
      try {
        const cleanParams = new URLSearchParams(window.location.search);
        cleanParams.delete('token');
        const qs = cleanParams.toString();
        window.history.replaceState({}, '', window.location.pathname + (qs ? `?${qs}` : ''));
      } catch (e) {}
      const _origFetch = window.fetch.bind(window);
      window.fetch = (input, init) => {
        const urlStr = typeof input === 'string' ? input : (input && input.url ? input.url : '');
        if (urlStr.startsWith('/')) {
          const nextInit = init ? { ...init } : {};
          const hdrs = new Headers(nextInit.headers || (typeof input !== 'string' && input && input.headers ? input.headers : undefined));
          hdrs.set('X-Studio-Token', _STUDIO_TOKEN);
          nextInit.headers = hdrs;
          return _origFetch(input, nextInit);
        }
        return _origFetch(input, init);
      };
    }

    function returnToDesktopEditor() {
      if (window.parent && window.parent !== window) {
        window.parent.postMessage({ type: 'openscreen-studio:back-to-editor' }, '*');
      }
    }

    async function loadDesktopHandoff(videoPath, handoffPath, isExported) {
      if (!videoPath) return false;
      try {
        const regRes = await fetch('/api/register-media', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: videoPath })
        });
        const regData = await regRes.json();
        if (!regData.success) return false;
        activeHandoffPath = handoffPath || '';
        await selectVideo(regData.path, regData.duration || 0, isExported !== false, activeHandoffPath);
        return true;
      } catch (e) {
        return false;
      }
    }

    let _pendingEditorContext = null;
    window._lastResultFilePath = '';

    function showEditorHandoffBanner(ctx) {
      _pendingEditorContext = ctx || null;
      const bar = document.getElementById('editor-handoff-banner');
      const txt = document.getElementById('editor-handoff-banner-text');
      const rawBtn = document.getElementById('btn-load-raw-from-banner');
      if (!bar || !txt) return;
      if (!ctx || !ctx.hasProject) {
        bar.style.display = 'none';
        return;
      }
      const title = ctx.projectTitle ? `「${ctx.projectTitle}」` : '';
      txt.textContent = `编辑器工程${title}尚未导出带运镜成片：先导出可保留运镜与背景，也可直接载入原片快速配音。`;
      if (rawBtn) {
        rawBtn.style.display = ctx.rawVideoPath ? 'inline-flex' : 'none';
      }
      bar.style.display = 'block';
    }

    function dismissEditorHandoffBanner() {
      const bar = document.getElementById('editor-handoff-banner');
      if (bar) bar.style.display = 'none';
    }

    function requestEditorExportFromBanner() {
      dismissEditorHandoffBanner();
      if (window.parent && window.parent !== window) {
        window.parent.postMessage({ type: 'openscreen-studio:open-export' }, '*');
      }
    }

    async function loadRawClipFromBanner() {
      if (!_pendingEditorContext || !_pendingEditorContext.rawVideoPath) return;
      const ctx = _pendingEditorContext;
      dismissEditorHandoffBanner();
      await loadDesktopHandoff(ctx.rawVideoPath, ctx.handoffPath || '', false);
    }

    function revealResultVideoInFolder() {
      if (!window._lastResultFilePath || !IS_EMBEDDED_DESKTOP || !window.parent || window.parent === window) return;
      window.parent.postMessage({ type: 'openscreen-studio:reveal-file', path: window._lastResultFilePath }, '*');
    }

    function openGridLightbox(event) {
      if (event) event.preventDefault();
      const src = document.getElementById('sync-check-grid-img')?.src || '';
      if (!src) return;
      const modal = document.getElementById('grid-lightbox-modal');
      const img = document.getElementById('grid-lightbox-img');
      if (img) img.src = src;
      if (modal) modal.style.display = 'flex';
    }

    function closeGridLightbox() {
      const modal = document.getElementById('grid-lightbox-modal');
      if (modal) modal.style.display = 'none';
    }

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') closeGridLightbox();
    });

    async function refreshStorageStats() {
      const lbl = document.getElementById('storage-cleanup-label');
      if (!lbl) return;
      try {
        const res = await fetch('/api/storage-stats');
        if (!res.ok) return;
        const st = await res.json();
        const total = Number(st.totalBytes || 0);
        if (total >= 50 * 1024 * 1024) {
          lbl.textContent = `清理缓存 (${formatBytesHuman(total)})`;
        } else {
          lbl.textContent = '清理缓存';
        }
      } catch (e) {}
    }

    async function cleanupStudioStorage() {
      const btn = document.getElementById('btn-cleanup-storage');
      if (btn) btn.disabled = true;
      try {
        const stRes = await fetch('/api/storage-stats');
        const st = stRes.ok ? await stRes.json() : { totalBytes: 0, reclaimableBytes: 0 };
        const recBytes = Number(st.reclaimableBytes || 0);
        if (recBytes < 1024 * 1024) {
          alert('当前缓存占用很小，暂无可清理的历史文件（默认保留最近 5 个项目快照与全部克隆音色）。');
          return;
        }
        const ok = confirm(
          `确认清理历史缓存约 ${formatBytesHuman(recBytes)}？\n\n` +
          `将清理：超过最近 5 个项目的旧成片与临时文件、未在使用的导入视频副本及可重建语音片段缓存。\n` +
          `不会删除：你的声音克隆模型、专属参考录音、多音字词典、大模型配置及最近 5 个历史项目。`
        );
        if (!ok) return;
        const res = await fetch('/api/storage-cleanup', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ activeVideoPath: activeVideoPath || '' }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.error || '清理失败');
        alert(`已释放 ${formatBytesHuman(data.freedBytes || 0)} 磁盘空间（删除 ${data.removedCount || 0} 个旧文件）。`);
        await Promise.all([refreshStorageStats(), fetchRecordings(), fetchHistoryProjects()]);
      } catch (e) {
        alert('清理失败: ' + (e && e.message ? e.message : '未知错误'));
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    window.addEventListener('message', async (event) => {
      const msg = event.data;
      if (!msg || typeof msg !== 'object') return;
      if (msg.type === 'openscreen-studio:load-handoff' && msg.videoPath) {
        dismissEditorHandoffBanner();
        const loaded = await loadDesktopHandoff(msg.videoPath, msg.handoffPath || '', msg.isExported !== false);
        if (!loaded && msg.rawVideoPath) {
          showEditorHandoffBanner({
            hasProject: true,
            projectTitle: msg.projectTitle || '',
            rawVideoPath: msg.rawVideoPath,
            handoffPath: msg.handoffPath || '',
          });
        }
      } else if (msg.type === 'openscreen-studio:editor-context') {
        showEditorHandoffBanner(msg);
      } else if (msg.type === 'openscreen-studio:load-history' && msg.idx !== undefined) {
        await loadHistoryProject(String(msg.idx));
      } else if (msg.type === 'openscreen-studio:voice-ext-res' && msg.reqId) {
        const resolver = _voiceExtPending.get(msg.reqId);
        if (resolver) {
          _voiceExtPending.delete(msg.reqId);
          resolver(msg.result);
        }
      } else if (msg.type === 'openscreen-studio:voice-ext-event' && msg.event) {
        handleVoiceExtEvent(msg.event);
      } else if (msg.type === 'openscreen-studio:set-theme' && (msg.theme === 'dark' || msg.theme === 'light')) {
        document.documentElement.setAttribute('data-theme', msg.theme);
        try { localStorage.setItem('studio_theme', msg.theme); } catch (e) {}
        if (typeof updateThemeBtn === 'function') updateThemeBtn(msg.theme);
      } else if (msg.type === 'openscreen-studio:visibility' && msg.visible === false) {
        try {
          const sp = document.getElementById('stage-player');
          if (sp && !sp.paused) sp.pause();
          const fp = document.getElementById('final-playback-monitor');
          if (fp && !fp.paused) fp.pause();
          if (typeof stopMainVoicePreview === 'function') stopMainVoicePreview();
          if (typeof stopModalPreview === 'function') stopModalPreview();
        } catch (e) {}
      }
    });

    // 初始化
    async function initWorkbench() {
      initTheme();
      initBilingualPrefs();
      setupDragDrop();
      setupBlurBoxDrawing();
      if (IS_EMBEDDED_DESKTOP && !HAS_DESKTOP_BAR) {
        const backBtn = document.getElementById('btn-back-to-editor');
        if (backBtn) backBtn.style.display = 'inline-flex';
      } else if (HAS_DESKTOP_BAR) {
        const subHeader = document.getElementById('studio-sub-header');
        if (subHeader) subHeader.style.display = 'none';
      }
      const paramVideo = _urlParams.get('video') || '';
      const paramHandoff = _urlParams.get('handoff') || '';
      const initTasks = [
        loadLlmConfig(),
        loadVoices(),
        fetchHistoryProjects(),
        loadPronunciationDict(),
        refreshStorageStats(),
      ];
      if (paramVideo) {
        initTasks.push(loadDesktopHandoff(paramVideo, paramHandoff, true).then(() => fetchRecordings()));
      } else {
        initTasks.push(fetchRecordings());
      }
      await Promise.all(initTasks);
    }

    // ============ V4.0 声音克隆扩展管理 ============
    const _voiceExtPending = new Map();
    let _voiceExtReqSeq = 0;
    let _voiceExtStatus = null;
    let _voiceAudioPicked = null;
    let _voiceDeleteConfirmId = null;
    let _voiceEditingId = null;
    let _voiceEditingOrigRef = '';
    let _voiceCustomItems = [];
    let _voicePreviewPollTimer = null;
    let _voicePrevRenderingIds = new Set();
    let _modalPreviewVoiceId = null;
    let _modalPreviewReqId = 0;
    let _modalPreviewAudio = null;

    const VEXT_DEFAULT_PICK_HINT = '拖拽文件到此处，或点击选择（wav / mp3 / m4a / flac，≤ 20 MB）';

    function updateVoiceExtLauncherLabel() {
      const openExtBtn = document.getElementById('btn-open-voice-ext');
      if (!openExtBtn) return;
      if (_voiceExtStatus && _voiceExtStatus.installing) {
        openExtBtn.textContent = '管理克隆音色（安装中）';
      } else if (_voiceCustomItems.some(v => v.previewStatus === 'rendering')) {
        openExtBtn.textContent = '管理克隆音色（渲染中）';
      } else {
        openExtBtn.textContent = '管理克隆音色';
      }
    }

    function callHostVoiceExt(action, payload) {
      if (!IS_EMBEDDED_DESKTOP || !window.parent || window.parent === window) {
        return Promise.resolve({ ok: false, error: '当前为浏览器独立模式，请在桌面端使用扩展管理。' });
      }
      return new Promise((resolve) => {
        const reqId = `vext_${++_voiceExtReqSeq}_${Date.now()}`;
        _voiceExtPending.set(reqId, resolve);
        window.parent.postMessage({ type: 'openscreen-studio:voice-ext-req', reqId, action, payload: payload || {} }, '*');
        setTimeout(() => {
          if (_voiceExtPending.has(reqId)) {
            _voiceExtPending.delete(reqId);
            resolve({ ok: false, error: '请求超时，请重试。' });
          }
        }, action === 'install' ? 1800000 : 35000);
      });
    }

    function showVoiceExtFeedback(text, tone) {
      const box = document.getElementById('vext-feedback');
      if (!box) return;
      if (!text) {
        box.style.display = 'none';
        return;
      }
      box.style.display = 'block';
      box.textContent = text;
      if (tone === 'error') {
        box.style.background = 'var(--color-danger-subtle)';
        box.style.color = 'var(--color-danger)';
      } else if (tone === 'success') {
        box.style.background = 'var(--color-success-subtle)';
        box.style.color = 'var(--color-accent-text)';
      } else {
        box.style.background = 'var(--bg-well)';
        box.style.color = 'var(--text-secondary)';
      }
    }

    function switchVoiceExtTab(tab) {
      const isVoices = tab !== 'engine';
      document.getElementById('vext-panel-voices').style.display = isVoices ? 'flex' : 'none';
      document.getElementById('vext-panel-engine').style.display = isVoices ? 'none' : 'flex';
      const tv = document.getElementById('vext-tab-voices');
      const te = document.getElementById('vext-tab-engine');
      tv.classList.toggle('active', isVoices);
      tv.setAttribute('aria-selected', String(isVoices));
      te.classList.toggle('active', !isVoices);
      te.setAttribute('aria-selected', String(!isVoices));
      showVoiceExtFeedback('');
    }

    function formatBytesHuman(bytes) {
      const n = Number(bytes) || 0;
      if (n <= 0) return '—';
      if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
      if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
      return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    }

    function renderVoiceExtStatus(st) {
      _voiceExtStatus = st;
      const headBadge = document.getElementById('voice-ext-header-badge');
      const pill = document.getElementById('vext-status-pill');
      const hint = document.getElementById('vext-engine-hint');
      const srcEl = document.getElementById('vext-meta-source');
      const devEl = document.getElementById('vext-meta-device');
      const sizeEl = document.getElementById('vext-meta-size');
      const pathEl = document.getElementById('vext-meta-path');
      const openBtn = document.getElementById('vext-open-dir-btn');
      const mirrorBox = document.getElementById('vext-mirror-toggle');
      const instBtn = document.getElementById('vext-install-btn');
      const cancelBtn = document.getElementById('vext-cancel-btn');
      const linkBtn = document.getElementById('vext-link-btn');
      const unlinkBtn = document.getElementById('vext-unlink-btn');
      const remBtn = document.getElementById('vext-remove-btn');

      if (!st || st.ok === false) {
        if (headBadge) { headBadge.textContent = '桌面端可用'; headBadge.className = 'tag mono'; }
        if (pill) { pill.textContent = '独立模式'; pill.className = 'tag mono'; }
        if (openBtn) openBtn.style.display = 'none';
        if (instBtn) instBtn.style.display = 'none';
        if (linkBtn) linkBtn.style.display = 'none';
        return;
      }

      if (openBtn) openBtn.style.display = IS_EMBEDDED_DESKTOP ? 'inline-flex' : 'none';
      if (mirrorBox) mirrorBox.checked = st.useMirror !== false;

      const sourceLabel = { managed: '应用内扩展 (.venv_tts)', linked: '已关联本地环境', env: '环境变量指定', none: '未配置' }[st.source] || '未配置';
      const devLabel = st.device ? st.device.toUpperCase() : '—';
      if (srcEl) srcEl.textContent = sourceLabel;
      if (devEl) devEl.textContent = devLabel;
      if (sizeEl) sizeEl.textContent = formatBytesHuman(st.sizeBytes);
      if (pathEl) {
        pathEl.textContent = st.pythonPath || st.managedVenvDir || '—';
        pathEl.title = st.pythonPath || st.managedVenvDir || '';
      }

      if (st.installing) {
        if (headBadge) { headBadge.textContent = '安装中'; headBadge.className = 'tag mono tag-active'; }
        if (pill) { pill.textContent = '安装中'; pill.className = 'tag mono tag-active'; }
        if (hint) hint.style.display = 'none';
        if (instBtn) instBtn.style.display = 'none';
        if (cancelBtn) cancelBtn.style.display = 'inline-flex';
        if (linkBtn) linkBtn.disabled = true;
        if (unlinkBtn) unlinkBtn.style.display = 'none';
        if (remBtn) remBtn.style.display = 'none';
        setVoiceProgressStep(st.step || 'venv');
      } else if (st.installed) {
        const badgeText = st.device ? `已就绪 · ${devLabel}` : '已就绪';
        if (headBadge) { headBadge.textContent = badgeText; headBadge.className = 'tag mono tag-active'; }
        if (pill) { pill.textContent = badgeText; pill.className = 'tag mono tag-active'; }
        if (hint) hint.style.display = 'none';
        if (instBtn) instBtn.style.display = 'none';
        if (cancelBtn) cancelBtn.style.display = 'none';
        if (linkBtn) { linkBtn.disabled = false; linkBtn.textContent = '更换环境'; }
        if (unlinkBtn) unlinkBtn.style.display = st.source === 'linked' ? 'inline-flex' : 'none';
        if (remBtn) remBtn.style.display = st.sizeBytes > 0 ? 'inline-flex' : 'none';
      } else {
        if (headBadge) { headBadge.textContent = '未安装'; headBadge.className = 'tag mono'; }
        if (pill) { pill.textContent = '未安装'; pill.className = 'tag mono'; }
        if (hint) hint.style.display = 'flex';
        if (instBtn) { instBtn.style.display = 'inline-flex'; instBtn.disabled = false; }
        if (cancelBtn) cancelBtn.style.display = 'none';
        if (linkBtn) { linkBtn.disabled = false; linkBtn.textContent = '关联已有环境'; }
        if (unlinkBtn) unlinkBtn.style.display = 'none';
        if (remBtn) remBtn.style.display = st.sizeBytes > 0 ? 'inline-flex' : 'none';
      }
      updateVoiceExtLauncherLabel();
    }

    function setVoiceProgressStep(step, message) {
      const wrap = document.getElementById('vext-progress-wrap');
      const label = document.getElementById('vext-progress-label');
      const tag = document.getElementById('vext-progress-step-tag');
      const s1 = document.getElementById('vext-step-venv');
      const s2 = document.getElementById('vext-step-deps');
      const s3 = document.getElementById('vext-step-verify');
      if (!wrap) return;
      wrap.style.display = 'flex';
      const order = { venv: 1, deps: 2, verify: 3, done: 3, error: 0 };
      const idx = order[step] || 1;
      if (tag) tag.textContent = step === 'done' ? '完成' : (step === 'error' ? '失败' : `${idx}/3`);
      if (label && message) label.textContent = message;
      const doneCol = 'var(--color-accent)';
      const errCol = 'var(--color-danger)';
      const idleCol = 'var(--border-default)';
      if (s1) s1.style.background = step === 'error' ? errCol : (idx >= 1 ? doneCol : idleCol);
      if (s2) s2.style.background = step === 'error' ? idleCol : (idx >= 2 ? doneCol : idleCol);
      if (s3) s3.style.background = step === 'error' ? idleCol : (idx >= 3 ? doneCol : idleCol);
    }

    function handleVoiceExtEvent(evt) {
      const logBox = document.getElementById('vext-log-box');
      if (evt.type === 'step') {
        setVoiceProgressStep(evt.step, evt.message || '安装中…');
      } else if (evt.type === 'log' && evt.line) {
        if (logBox) {
          logBox.textContent += (logBox.textContent ? '\n' : '') + evt.line;
          if (logBox.textContent.length > 18000) {
            logBox.textContent = logBox.textContent.slice(-14000);
          }
          logBox.scrollTop = logBox.scrollHeight;
        }
      } else if (evt.type === 'done') {
        setVoiceProgressStep('done', evt.message || '克隆引擎已就绪');
        showVoiceExtFeedback('克隆引擎安装完成，现在可以添加或试听你的专属克隆音色了。', 'success');
        if (evt.status) renderVoiceExtStatus(evt.status);
        loadCustomVoicesList();
      } else if (evt.type === 'error') {
        setVoiceProgressStep('error', evt.message || '安装未完成');
        showVoiceExtFeedback(evt.message || '安装失败，请查看下方日志。', 'error');
        refreshVoiceExtStatus();
      }
    }

    async function refreshVoiceExtStatus() {
      const st = await callHostVoiceExt('status');
      renderVoiceExtStatus(st);
    }

    function stopModalPreview() {
      _modalPreviewReqId++;
      if (_modalPreviewAudio) {
        _modalPreviewAudio.pause();
        _modalPreviewAudio = null;
      }
      _modalPreviewVoiceId = null;
      renderCustomVoicesRows();
    }

    function scheduleCustomVoicesPoll() {
      const hasRendering = _voiceCustomItems.some(v => v.previewStatus === 'rendering');
      if (hasRendering && !_voicePreviewPollTimer) {
        _voicePreviewPollTimer = setInterval(() => {
          loadCustomVoicesList({ silent: true });
        }, 2000);
      } else if (!hasRendering && _voicePreviewPollTimer) {
        clearInterval(_voicePreviewPollTimer);
        _voicePreviewPollTimer = null;
      }
    }

    function renderCustomVoicesRows() {
      const list = document.getElementById('vext-custom-list');
      if (!list) return;
      if (_voiceCustomItems.length === 0) {
        list.innerHTML = '<div style="padding: 16px; border: 1px dashed var(--border-default); border-radius: var(--r-card); text-align: center; font-size: 12px; color: var(--text-muted);">还没有添加克隆音色。在下方上传一段 5~15 秒的干净人声即可创建。</div>';
        return;
      }
      list.innerHTML = _voiceCustomItems.map(v => {
        const safeId = escapeHtml(v.id);
        const isConfirm = _voiceDeleteConfirmId === v.id;
        const isEditing = _voiceEditingId === v.id;
        const isPlaying = _modalPreviewVoiceId === v.id && _modalPreviewAudio && !_modalPreviewAudio.paused;
        const isLoading = _modalPreviewVoiceId === v.id && !_modalPreviewAudio;
        const durTxt = v.duration > 0 ? `${v.duration.toFixed(1)}s` : (v.exists ? '有音频' : '缺少音频');

        let statusTag = '';
        let statusNote = '';
        let primaryAction = '';
        if (v.previewStatus === 'ready') {
          statusTag = '<span class="tag tag-active mono">已就绪 · 可选</span>';
          primaryAction = `<button type="button" class="btn btn-sm" onclick="previewCustomVoiceInModal('${safeId}')">${isLoading ? '加载中…' : (isPlaying ? '停止' : '试听')}</button>`;
        } else if (v.previewStatus === 'rendering') {
          statusTag = '<span class="tag tag-active mono"><svg class="icon spin" viewBox="0 0 24 24" style="width: 11px; height: 11px;"><circle cx="12" cy="12" r="10" stroke="currentColor" stroke-width="3" fill="none" stroke-dasharray="31.4 31.4"/></svg>渲染样音中</span>';
          statusNote = '<div style="font-size: 11px; color: var(--text-muted);">正在合成试听样音（首次加载模型约需 20~60 秒），完成后自动出现在主列表；可关闭弹窗后台继续。</div>';
          primaryAction = '<button type="button" class="btn btn-sm" disabled>渲染中…</button>';
        } else if (v.previewStatus === 'error') {
          statusTag = '<span class="tag mono" style="color: var(--color-danger); background: var(--color-danger-subtle); border-color: var(--color-danger);">渲染失败</span>';
          statusNote = `<div style="font-size: 11px; color: var(--color-danger); line-height: 1.4;">${escapeHtml(v.previewError || '试听样音渲染失败，请重试。')}</div>`;
          primaryAction = `<button type="button" class="btn btn-sm btn-subtle" onclick="triggerRenderCustomVoice('${safeId}')">重新渲染</button>`;
        } else {
          statusTag = '<span class="tag mono" style="color: var(--color-warning); background: var(--color-warning-subtle); border-color: var(--border-subtle);">待渲染</span>';
          statusNote = '<div style="font-size: 11px; color: var(--text-muted);">尚未渲染试听样音，暂不显示在主列表；请确认克隆引擎已就绪后点击「渲染样音」。</div>';
          primaryAction = `<button type="button" class="btn btn-sm btn-subtle" onclick="triggerRenderCustomVoice('${safeId}')">渲染样音</button>`;
        }

        const rowBorder = isEditing ? 'var(--color-accent)' : 'var(--border-subtle)';
        return `
          <div style="display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding: 12px 14px; background: var(--bg-well); border: 1px solid ${rowBorder}; border-radius: var(--r-card);">
            <div style="min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 4px;">
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
                <span style="font-weight: 600; font-size: 12.5px; color: var(--text-primary);">${escapeHtml(v.name)}</span>
                <span class="tag mono">${escapeHtml(durTxt)}</span>
                ${statusTag}
                <span style="font-size: 11px; color: var(--text-muted);">${escapeHtml(v.role || '')}</span>
              </div>
              <div style="font-size: 11.5px; color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${escapeHtml(v.ref_text || '')}">参考文本：${escapeHtml(v.ref_text || '')}</div>
              ${statusNote}
            </div>
            <div style="display: flex; align-items: center; gap: 6px; flex-shrink: 0;">
              ${isConfirm
                ? `<button type="button" class="btn btn-sm" onclick="_voiceDeleteConfirmId=null;renderCustomVoicesRows()">取消</button>
                   <button type="button" class="btn btn-sm" style="color: var(--color-danger); border-color: var(--color-danger);" onclick="confirmDeleteCustomVoice('${safeId}')">确认删除</button>`
                : `${primaryAction}
                   <button type="button" class="btn btn-sm" onclick="startEditCustomVoice('${safeId}')">编辑</button>
                   <button type="button" class="btn btn-sm" style="color: var(--color-danger);" onclick="_voiceDeleteConfirmId='${safeId}';renderCustomVoicesRows()">删除</button>`}
            </div>
          </div>`;
      }).join('');
    }

    let _lastCustomVoicesDigest = '';

    async function loadCustomVoicesList(opts) {
      const list = document.getElementById('vext-custom-list');
      const silent = Boolean(opts && opts.silent);
      try {
        const res = await fetch('/api/custom-voices');
        if (!res.ok) throw new Error('请求失败');
        const data = await res.json();
        const items = Array.isArray(data.voices) ? data.voices : [];

        const prevRendering = _voicePrevRenderingIds;
        const nextRendering = new Set(items.filter(v => v.previewStatus === 'rendering').map(v => v.id));
        const finishedReady = items.filter(v => prevRendering.has(v.id) && v.previewStatus === 'ready');
        const finishedError = items.filter(v => prevRendering.has(v.id) && v.previewStatus === 'error');
        _voicePrevRenderingIds = nextRendering;
        _voiceCustomItems = items;

        if (_voiceEditingId && !items.some(v => v.id === _voiceEditingId)) {
          cancelEditCustomVoice();
        }
        const nextDigest = JSON.stringify(items.map(v => [v.id, v.name, v.role, v.duration, v.previewStatus, v.previewError, v.ref_text])) + '|' + (_voiceEditingId || '') + '|' + (_voiceDeleteConfirmId || '') + '|' + (_modalPreviewVoiceId || '');
        if (list && (!silent || nextDigest !== _lastCustomVoicesDigest)) {
          _lastCustomVoicesDigest = nextDigest;
          renderCustomVoicesRows();
        }
        updateVoiceExtLauncherLabel();
        scheduleCustomVoicesPoll();

        if (finishedReady.length > 0) {
          await loadVoices();
          const names = finishedReady.map(v => v.name).join('、');
          showVoiceExtFeedback(`「${names}」样音已渲染完成，现在可以试听并已上架到主音色列表。`, 'success');
        } else if (finishedError.length > 0) {
          const firstErr = finishedError[0];
          showVoiceExtFeedback(`「${firstErr.name}」样音渲染未完成：${firstErr.previewError || '请重试'}`, 'error');
        }
      } catch (e) {
        if (!silent && list) {
          list.innerHTML = '<div style="font-size: 12px; color: var(--color-danger);">加载克隆音色列表失败</div>';
        }
      }
    }

    function openVoiceExtModal(defaultTab) {
      document.getElementById('voice-ext-modal').style.display = 'flex';
      _voiceDeleteConfirmId = null;
      cancelEditCustomVoice();
      setupVoiceAudioDropzone();
      switchVoiceExtTab(defaultTab || 'voices');
      loadCustomVoicesList();
      refreshVoiceExtStatus();
    }

    function closeVoiceExtModal() {
      stopModalPreview();
      document.getElementById('voice-ext-modal').style.display = 'none';
    }

    function handleVoiceAudioPick(files) {
      const info = document.getElementById('vext-audio-picked-info');
      if (!files || !files.length) return;
      const f = files[0];
      const extOk = /\.(wav|mp3|m4a|ogg|flac|webm|aac)$/i.test(f.name || '');
      if (!extOk) {
        _voiceAudioPicked = null;
        if (info) info.textContent = '格式不支持，请拖入 wav / mp3 / m4a / flac / ogg / webm / aac';
        showVoiceExtFeedback('不支持该文件格式，请选择或拖入常见音频文件。', 'error');
        return;
      }
      if (f.size > 20 * 1024 * 1024) {
        _voiceAudioPicked = null;
        if (info) info.textContent = '文件超过 20 MB，请换更短的片段';
        return;
      }
      _voiceAudioPicked = f;
      showVoiceExtFeedback('');
      if (info) {
        info.textContent = `${f.name} (${formatBytesHuman(f.size)})`;
        info.style.color = 'var(--text-primary)';
      }
    }

    function setupVoiceAudioDropzone() {
      const dz = document.getElementById('vext-audio-dropzone');
      if (!dz || dz.dataset.bound === '1') return;
      dz.dataset.bound = '1';
      const setActive = (on) => {
        dz.style.borderColor = on ? 'var(--color-accent)' : 'var(--border-default)';
        dz.style.background = on ? 'var(--color-accent-subtle)' : 'var(--bg-surface)';
      };
      ['dragenter', 'dragover'].forEach((evtName) => {
        dz.addEventListener(evtName, (e) => {
          e.preventDefault();
          e.stopPropagation();
          setActive(true);
        });
      });
      ['dragleave', 'drop'].forEach((evtName) => {
        dz.addEventListener(evtName, (e) => {
          e.preventDefault();
          e.stopPropagation();
          if (evtName === 'dragleave' && dz.contains(e.relatedTarget)) return;
          setActive(false);
        });
      });
      dz.addEventListener('drop', (e) => {
        const files = e.dataTransfer && e.dataTransfer.files;
        if (files && files.length > 0) handleVoiceAudioPick(files);
      });
    }

    function fileToBase64(file) {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ''));
        reader.onerror = () => reject(new Error('读取音频文件失败'));
        reader.readAsDataURL(file);
      });
    }

    function resetCustomVoiceFormFields() {
      const nameEl = document.getElementById('vext-name-input');
      const roleEl = document.getElementById('vext-role-input');
      const refEl = document.getElementById('vext-reftext-input');
      const fileEl = document.getElementById('vext-audio-file');
      const infoEl = document.getElementById('vext-audio-picked-info');
      if (nameEl) nameEl.value = '';
      if (roleEl) roleEl.value = '';
      if (refEl) refEl.value = '';
      if (fileEl) fileEl.value = '';
      _voiceAudioPicked = null;
      if (infoEl) {
        infoEl.textContent = VEXT_DEFAULT_PICK_HINT;
        infoEl.style.color = 'var(--text-muted)';
      }
    }

    function startEditCustomVoice(id) {
      const v = _voiceCustomItems.find(item => item.id === id);
      if (!v) return;
      _voiceEditingId = id;
      _voiceEditingOrigRef = v.ref_audio || '';
      _voiceDeleteConfirmId = null;
      _voiceAudioPicked = null;
      const fileEl = document.getElementById('vext-audio-file');
      if (fileEl) fileEl.value = '';
      document.getElementById('vext-name-input').value = v.name || '';
      document.getElementById('vext-role-input').value = v.role || '';
      document.getElementById('vext-reftext-input').value = v.ref_text || '';
      const infoEl = document.getElementById('vext-audio-picked-info');
      if (infoEl) {
        infoEl.textContent = _voiceEditingOrigRef
          ? `当前使用：${_voiceEditingOrigRef}（留空则保留原录音，也可拖入新文件替换）`
          : VEXT_DEFAULT_PICK_HINT;
        infoEl.style.color = 'var(--text-secondary)';
      }
      document.getElementById('vext-form-title').textContent = `编辑克隆音色：${v.name}`;
      document.getElementById('vext-edit-badge').style.display = 'inline-flex';
      document.getElementById('vext-edit-hint').style.display = 'block';
      document.getElementById('vext-cancel-edit-btn').style.display = 'inline-flex';
      document.getElementById('vext-save-voice-btn').textContent = '保存修改';
      showVoiceExtFeedback('');
      renderCustomVoicesRows();
      const nameEl = document.getElementById('vext-name-input');
      if (nameEl) {
        nameEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
        nameEl.focus();
      }
    }

    function cancelEditCustomVoice() {
      _voiceEditingId = null;
      _voiceEditingOrigRef = '';
      resetCustomVoiceFormFields();
      const titleEl = document.getElementById('vext-form-title');
      const badgeEl = document.getElementById('vext-edit-badge');
      const hintEl = document.getElementById('vext-edit-hint');
      const cancelEl = document.getElementById('vext-cancel-edit-btn');
      const saveEl = document.getElementById('vext-save-voice-btn');
      if (titleEl) titleEl.textContent = '新增克隆音色';
      if (badgeEl) badgeEl.style.display = 'none';
      if (hintEl) hintEl.style.display = 'none';
      if (cancelEl) cancelEl.style.display = 'none';
      if (saveEl) {
        saveEl.disabled = false;
        saveEl.textContent = '保存并渲染样音';
      }
      if (document.getElementById('vext-custom-list')) {
        renderCustomVoicesRows();
      }
    }

    async function submitCustomVoiceForm() {
      const name = document.getElementById('vext-name-input').value.trim();
      const role = document.getElementById('vext-role-input').value.trim();
      const refText = document.getElementById('vext-reftext-input').value.trim();
      const isEditing = Boolean(_voiceEditingId);
      if (!name) return showVoiceExtFeedback('请输入音色名称。', 'error');
      if (!isEditing && !_voiceAudioPicked) return showVoiceExtFeedback('请先选择一个参考音频文件。', 'error');
      if (!refText) return showVoiceExtFeedback('请输入与参考音频内容一致的文字。', 'error');

      const btn = document.getElementById('vext-save-voice-btn');
      btn.disabled = true;
      btn.textContent = _voiceAudioPicked ? '转码保存中…' : '保存修改中…';
      showVoiceExtFeedback('');
      try {
        const payload = {
          name,
          role: role || '专属克隆音色',
          refText,
        };
        if (isEditing) payload.id = _voiceEditingId;
        if (_voiceAudioPicked) {
          payload.filename = _voiceAudioPicked.name;
          payload.audioBase64 = await fileToBase64(_voiceAudioPicked);
        }
        const endpoint = isEditing ? '/api/custom-voices/update' : '/api/custom-voices';
        const res = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!res.ok || !data.success) {
          throw new Error(data.error || (isEditing ? '保存修改失败' : '添加失败'));
        }
        if (isEditing && _modalPreviewVoiceId === _voiceEditingId && data.needsRerender) {
          stopModalPreview();
        }
        cancelEditCustomVoice();
        if (data.previewStarted) {
          showVoiceExtFeedback(
            isEditing
              ? `已保存「${name}」修改，正在后台重新渲染试听样音；完成后会自动上架到主列表。`
              : `已保存「${name}」，正在后台渲染试听样音；渲染完成并可试听后会自动出现在主列表。`,
            'info'
          );
        } else if (isEditing && !data.needsRerender) {
          showVoiceExtFeedback(`已更新「${name}」信息。`, 'success');
        } else {
          showVoiceExtFeedback(
            data.previewMessage || `已保存「${name}」，但当前尚未就绪本地克隆引擎。请前往「扩展引擎」完成配置后再渲染样音。`,
            'error'
          );
        }
        await loadCustomVoicesList();
        await loadVoices();
      } catch (e) {
        showVoiceExtFeedback(e.message || (isEditing ? '保存修改失败' : '添加音色失败'), 'error');
      } finally {
        btn.disabled = false;
        btn.textContent = _voiceEditingId ? '保存修改' : '保存并渲染样音';
      }
    }

    async function triggerRenderCustomVoice(id) {
      if (!_voiceExtStatus || !_voiceExtStatus.installed) {
        switchVoiceExtTab('engine');
        showVoiceExtFeedback('请先安装或关联本地克隆引擎，再渲染试听样音。', 'error');
        return;
      }
      showVoiceExtFeedback('');
      try {
        const res = await fetch('/api/custom-voices/render-preview', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id, force: true }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) {
          throw new Error(data.error || '启动样音渲染失败');
        }
        showVoiceExtFeedback('已开始渲染试听样音（首次加载模型约需 20~60 秒），完成后自动出现在主列表。', 'info');
        await loadCustomVoicesList();
        await loadVoices();
      } catch (e) {
        showVoiceExtFeedback(e.message || '启动样音渲染失败', 'error');
      }
    }

    async function confirmDeleteCustomVoice(id) {
      _voiceDeleteConfirmId = null;
      if (_modalPreviewVoiceId === id) stopModalPreview();
      if (_voiceEditingId === id) cancelEditCustomVoice();
      try {
        const res = await fetch('/api/custom-voices/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.error || '删除失败');
        showVoiceExtFeedback('已删除克隆音色。', 'success');
        await loadCustomVoicesList();
        await loadVoices();
      } catch (e) {
        showVoiceExtFeedback(e.message || '删除失败', 'error');
      }
    }

    async function previewCustomVoiceInModal(id) {
      if (_modalPreviewVoiceId === id && _modalPreviewAudio) {
        stopModalPreview();
        return;
      }
      stopMainVoicePreview();
      stopModalPreview();
      const item = _voiceCustomItems.find(v => v.id === id);
      if (!item || item.previewStatus !== 'ready') {
        triggerRenderCustomVoice(id);
        return;
      }

      const reqId = ++_modalPreviewReqId;
      _modalPreviewVoiceId = id;
      showVoiceExtFeedback('');
      renderCustomVoicesRows();

      try {
        let audioUrl = item.previewUrl || '';
        if (!audioUrl) {
          const res = await fetch(`/api/preview-voice?voice=${encodeURIComponent(id)}`);
          const data = await res.json().catch(() => ({}));
          if (!res.ok || !data.url) throw new Error(data.error || '未获取到试听音频');
          audioUrl = data.url;
        }
        if (reqId !== _modalPreviewReqId) return;
        const audio = new Audio(withStudioToken(audioUrl));
        _modalPreviewAudio = audio;
        audio.onended = () => {
          if (reqId !== _modalPreviewReqId) return;
          stopModalPreview();
        };
        audio.onpause = () => {
          if (reqId !== _modalPreviewReqId) return;
          if (_modalPreviewAudio === audio) {
            _modalPreviewAudio = null;
            _modalPreviewVoiceId = null;
            renderCustomVoicesRows();
          }
        };
        audio.onerror = () => {
          if (reqId !== _modalPreviewReqId) return;
          stopModalPreview();
          showVoiceExtFeedback('试听音频播放失败，可尝试点击「重新渲染」。', 'error');
        };
        await audio.play();
        if (reqId !== _modalPreviewReqId) {
          audio.pause();
          return;
        }
        renderCustomVoicesRows();
      } catch (err) {
        if (reqId !== _modalPreviewReqId) return;
        stopModalPreview();
        showVoiceExtFeedback(`试听失败：${err.message || '音频无法播放'}`, 'error');
      }
    }

    async function startVoiceExtInstall() {
      const useMirror = document.getElementById('vext-mirror-toggle').checked;
      const logBox = document.getElementById('vext-log-box');
      if (logBox) logBox.textContent = '';
      showVoiceExtFeedback('');
      setVoiceProgressStep('venv', '正在创建独立 Python 环境…');
      const openExtBtn = document.getElementById('btn-open-voice-ext');
      const headBadge = document.getElementById('voice-ext-header-badge');
      const pill = document.getElementById('vext-status-pill');
      if (openExtBtn) openExtBtn.textContent = '管理克隆音色（安装中）';
      if (headBadge) { headBadge.textContent = '安装中'; headBadge.className = 'tag mono tag-active'; }
      if (pill) { pill.textContent = '安装中'; pill.className = 'tag mono tag-active'; }
      document.getElementById('vext-install-btn').style.display = 'none';
      document.getElementById('vext-cancel-btn').style.display = 'inline-flex';
      const res = await callHostVoiceExt('install', { useMirror });
      if (res && res.status) renderVoiceExtStatus(res.status);
      if (res && !res.ok) {
        showVoiceExtFeedback(res.error || '安装失败', 'error');
      }
    }

    async function cancelVoiceExtInstall() {
      await callHostVoiceExt('cancel');
      showVoiceExtFeedback('正在取消安装…', 'info');
    }

    async function linkExistingVoiceEnv() {
      showVoiceExtFeedback('');
      const btn = document.getElementById('vext-link-btn');
      btn.disabled = true;
      btn.textContent = '校验中…';
      try {
        const res = await callHostVoiceExt('link');
        if (res && res.canceled) return;
        if (res && res.ok) {
          if (res.status) renderVoiceExtStatus(res.status);
          showVoiceExtFeedback('已关联本地克隆环境，无需重启即可使用。', 'success');
        } else {
          showVoiceExtFeedback((res && res.error) || '关联失败', 'error');
        }
      } finally {
        btn.disabled = false;
        refreshVoiceExtStatus();
      }
    }

    async function unlinkVoiceEnv() {
      const res = await callHostVoiceExt('unlink');
      if (res && res.status) renderVoiceExtStatus(res.status);
      showVoiceExtFeedback('已解除外部环境关联（未删除原环境文件）。', 'info');
    }

    async function confirmRemoveVoiceEnv() {
      if (!confirm('确定卸载应用内安装的克隆引擎 (.venv_tts) 吗？\n\n「我的音色」里的参考录音和 voices.json 会完整保留。')) return;
      const res = await callHostVoiceExt('remove');
      if (res && res.ok) {
        if (res.status) renderVoiceExtStatus(res.status);
        showVoiceExtFeedback('已卸载克隆引擎，参考录音已保留。', 'success');
      } else {
        showVoiceExtFeedback((res && res.error) || '卸载失败', 'error');
      }
    }

    async function toggleVoiceExtMirror(checked) {
      await callHostVoiceExt('set-mirror', { useMirror: checked });
    }

    async function openVoiceCustomDir() {
      await callHostVoiceExt('open-dir');
    }

    // ============ V3.5 多音字发音纠偏词典管理 ============
    let customPronRules = [];
    let builtinPronList = [];

    async function loadPronunciationDict() {
      try {
        const res = await fetch('/api/pronunciation');
        const data = await res.json();
        customPronRules = data.custom || [];
        builtinPronList = data.builtin || [];
        updatePronPill();
      } catch (e) {}
    }

    function updatePronPill() {
      const total = builtinPronList.length + customPronRules.length;
      const pill = document.getElementById('pron-count-pill');
      const stats = document.getElementById('pron-modal-stats');
      if (pill) pill.innerText = `${total} 词`;
      if (stats) stats.innerText = `内置 ${builtinPronList.length} 条 + 自定义 ${customPronRules.length} 条`;
    }

    async function openPronunciationModal() {
      await loadPronunciationDict();
      renderPronModalLists();
      const m = document.getElementById('pron-modal');
      if (m) m.style.display = 'flex';
    }

    function closePronunciationModal() {
      const m = document.getElementById('pron-modal');
      if (m) m.style.display = 'none';
    }

    function renderPronModalLists() {
      const cBox = document.getElementById('pron-custom-list');
      const bBox = document.getElementById('pron-builtin-grid');
      if (cBox) {
        if (!customPronRules.length) {
          cBox.innerHTML = `<div style="font-size: 11px; color: var(--text-muted); padding: 6px 2px;">暂无自定义词条。如遇到项目专有词念错，可在上方快速添加。</div>`;
        } else {
          cBox.innerHTML = customPronRules.map((r, i) => `
            <div class="mono" style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 10px;background:var(--bg-well);border:1px solid var(--border-subtle);border-radius:var(--r-control);font-size:11px;">
              <div><b style="color:var(--text-primary);">${escapeHtml(r.word)}</b> <span style="color:var(--text-muted);">→</span> <span style="color:var(--color-accent-text);">${escapeHtml(r.reading)}</span></div>
              <button class="btn btn-sm" onclick="removeCustomPronRule(${i})" style="padding:1px 6px;font-size:10px;color:var(--color-danger);">删除</button>
            </div>
          `).join('');
        }
      }
      if (bBox) {
        bBox.innerHTML = builtinPronList.map(it =>
          `<span style="font-size:10px;padding:3px 9px;border-radius:var(--r-pill);background:var(--bg-well);border:1px solid var(--border-subtle);color:var(--text-secondary);">${escapeHtml(it.word)} <b style="color:var(--color-accent-text);">${escapeHtml(it.pinyin)}</b></span>`
        ).join('');
      }
      updatePronPill();
    }

    async function addCustomPronRule() {
      const wEl = document.getElementById('pron-input-word');
      const rEl = document.getElementById('pron-input-reading');
      const word = (wEl ? wEl.value : '').trim();
      const reading = (rEl ? rEl.value : '').trim();
      if (!word || !reading) {
        alert('请同时填写「易错原词」和「目标读音」');
        return;
      }
      customPronRules = customPronRules.filter(x => x.word !== word);
      customPronRules.unshift({ word, reading, note: '' });
      await savePronRulesToServer();
      if (wEl) wEl.value = '';
      if (rEl) rEl.value = '';
      renderPronModalLists();
    }

    async function removeCustomPronRule(idx) {
      customPronRules.splice(idx, 1);
      await savePronRulesToServer();
      renderPronModalLists();
    }

    async function savePronRulesToServer() {
      try {
        const res = await fetch('/api/pronunciation', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ rules: customPronRules })
        });
        const data = await res.json();
        if (data.success && Array.isArray(data.custom)) {
          customPronRules = data.custom;
        }
      } catch (e) {}
    }

    // ============ V3.2 历史项目一键回载 ============
    async function fetchHistoryProjects() {
      try {
        const res = await fetch('/api/projects');
        const data = await res.json();
        historyProjects = data.projects || [];
        const historyOptions = historyProjects.map((p, idx) => ({
          idx: String(idx),
          label: `${(p.createdAt || '').slice(5, 16)} · ${p.videoName || '未命名'} (${(p.phases || []).length}镜)`
        }));
        if (window.parent && window.parent !== window) {
          window.parent.postMessage({ type: 'openscreen-studio:history-updated', items: historyOptions }, '*');
        }
        const sel = document.getElementById('history-project-select');
        if (!sel) return;
        sel.innerHTML = `<option value="">📂 历史项目回载 (${historyProjects.length})</option>` +
          historyOptions.map(opt => `<option value="${escapeHtml(opt.idx)}">${escapeHtml(opt.label)}</option>`).join('');
      } catch (e) {}
    }

    function renderStoryboardPhasesBar(phases, duration) {
      const phasesBar = document.getElementById('phases-storyboard-bar');
      if (!phasesBar) return;
      if (!Array.isArray(phases) || phases.length === 0) {
        phasesBar.innerHTML = '';
        return;
      }
      phasesBar.innerHTML = phases.map(p => {
        const isZoom = p.type === 'zoom';
        const bg = isZoom ? 'var(--color-accent-subtle)' : 'var(--bg-surface-raised)';
        const border = isZoom ? 'var(--color-accent-border)' : 'var(--border-subtle)';
        const pIdxNum = Number(p.index) || 0;
        const pStartNum = Number(p.start) || 0;
        const pEndNum = Number(p.end) || 0;
        const dur = Number(p.duration) > 0 ? Number(p.duration) : Math.max(0.5, pEndNum - pStartNum || 4);
        const labelFirst = escapeHtml(String(p.label || '').split(' ')[0]);
        const titleTxt = escapeHtml(`分镜 P${pIdxNum} [${pStartNum}s~${pEndNum}s] ${p.label || ''}\n${p.hint || ''}\n预算 ${p.char_budget || '--'} 字 (点击跳转)`);
        return `
          <div class="phase-storyboard-block mono" data-index="${pIdxNum}"
               style="flex: ${dur}; min-width: 52px; background: ${bg}; border: 1px solid ${border}; border-radius: var(--r-tile); padding: 4px 8px; font-size: 9.5px; display: flex; flex-direction: column; justify-content: center; align-items: center; cursor: pointer; transition: transform 120ms ease, box-shadow 120ms ease; overflow: hidden; white-space: nowrap; text-overflow: ellipsis;"
               onclick="seekToPhase(${pIdxNum}, ${pStartNum})" title="${titleTxt}">
            <span style="font-weight: 600; color: ${isZoom ? 'var(--color-accent-text)' : 'var(--text-primary)'}; pointer-events: none;">P${pIdxNum} ${pStartNum}s</span>
            <span style="font-size: 8.5px; color: var(--text-muted); pointer-events: none;">${labelFirst}</span>
          </div>
        `;
      }).join('');
    }

    function clearActiveGridTimer() {
      if (window._activeGridTimer) {
        clearInterval(window._activeGridTimer);
        window._activeGridTimer = null;
      }
      window._gridRunSeq = (window._gridRunSeq || 0) + 1;
    }

    async function loadHistoryProject(idxStr) {
      if (idxStr === '') return;
      clearActiveGridTimer();
      const proj = historyProjects[parseInt(idxStr, 10)];
      if (!proj) return;
      if (proj.videoPath) {
        const libItems = window._mediaLibraryItems || [];
        const libMatch = libItems.find(it => it && it.path === proj.videoPath);
        const lastPhaseEnd = (Array.isArray(proj.phases) && proj.phases.length > 0)
          ? Number(proj.phases[proj.phases.length - 1].end)
          : 0;
        const resolvedDur = Number(proj.duration) > 0
          ? Number(proj.duration)
          : (libMatch && Number(libMatch.duration) > 0
            ? Number(libMatch.duration)
            : (lastPhaseEnd > 0 ? lastPhaseEnd : 42.5));
        const isExp = libMatch ? Boolean(libMatch.isExported) : true;
        await selectVideo(proj.videoPath, resolvedDur, isExp);
      }
      if (Array.isArray(proj.phases) && proj.phases.length > 0) {
        window.activePhases = proj.phases;
        renderStoryboardPhasesBar(window.activePhases, activeDuration);
        updateStoryboardMonitor();
      }
      if (proj.script) {
        const ta = document.getElementById('script-textarea');
        if (ta) {
          ta.value = proj.script;
          handleScriptInput();
        }
      }
      if (proj.voiceKey) {
        selectVoice(proj.voiceKey);
      }
      if (Array.isArray(proj.privacyBlurs)) {
        privacyBlurs = JSON.parse(JSON.stringify(proj.privacyBlurs));
        renderPrivacyBlurList();
      }
      if (proj.finalVideoUrl) {
        const deck = document.getElementById('result-deck');
        const player = document.getElementById('final-playback-monitor');
        const badge = document.getElementById('result-filename-badge');
        if (deck && player) {
          deck.style.display = 'block';
          const authFinalUrl = withStudioToken(proj.finalVideoUrl);
          player.src = authFinalUrl;
          window._lastResultFilePath = proj.finalVideoPath || '';
          const revealBtn = document.getElementById('btn-reveal-video');
          if (revealBtn) revealBtn.style.display = (IS_EMBEDDED_DESKTOP && window._lastResultFilePath) ? 'inline-flex' : 'none';
          if (badge) badge.innerText = (proj.videoName || '历史项目') + ' (历史回载)';
          document.getElementById('btn-dl-video').href = authFinalUrl;
          document.getElementById('btn-dl-mp3').href = proj.audioUrl ? withStudioToken(proj.audioUrl) : '#';
          document.getElementById('btn-dl-srt').href = proj.srtUrl ? withStudioToken(proj.srtUrl) : '#';
          renderSyncCheckReport(proj.phaseMetrics || [], proj.gridUrl || '');
        }
      }
    }

    // ============ V3.2 区间隐私高斯模糊（高清大图弹窗精准框选） ============
    let pendingBlurRect = null;

    function setupBlurBoxDrawing() {
      const layer = document.getElementById('blur-modal-draw-layer');
      const box = document.getElementById('blur-modal-active-box');
      if (!layer || !box) return;
      let drawing = false, startX = 0, startY = 0;

      layer.addEventListener('mousedown', (e) => {
        const rect = layer.getBoundingClientRect();
        if (rect.width < 10 || rect.height < 10) return;
        drawing = true;
        startX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
        startY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
        box.style.display = 'block';
        box.style.left = startX + 'px';
        box.style.top = startY + 'px';
        box.style.width = '0px';
        box.style.height = '0px';
      });

      window.addEventListener('mousemove', (e) => {
        if (!drawing) return;
        const rect = layer.getBoundingClientRect();
        const curX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
        const curY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
        const l = Math.min(startX, curX);
        const t = Math.min(startY, curY);
        const w = Math.abs(curX - startX);
        const h = Math.abs(curY - startY);
        box.style.left = l + 'px';
        box.style.top = t + 'px';
        box.style.width = w + 'px';
        box.style.height = h + 'px';
      });

      window.addEventListener('mouseup', () => {
        if (!drawing) return;
        drawing = false;
        const rect = layer.getBoundingClientRect();
        const bRect = box.getBoundingClientRect();
        if (bRect.width < 6 || bRect.height < 6 || rect.width < 10) {
          clearBlurModalSelection();
          return;
        }
        const nx = Math.max(0, Math.min(0.98, (bRect.left - rect.left) / rect.width));
        const ny = Math.max(0, Math.min(0.98, (bRect.top - rect.top) / rect.height));
        const nw = Math.max(0.02, Math.min(1 - nx, bRect.width / rect.width));
        const nh = Math.max(0.02, Math.min(1 - ny, bRect.height / rect.height));
        pendingBlurRect = {
          x: Number(nx.toFixed(4)),
          y: Number(ny.toFixed(4)),
          w: Number(nw.toFixed(4)),
          h: Number(nh.toFixed(4))
        };
        const info = document.getElementById('blur-modal-rect-info');
        if (info) {
          info.style.color = 'var(--color-success)';
          info.innerText = `已框选: 左 ${Math.round(nx*100)}% · 上 ${Math.round(ny*100)}% · 宽 ${Math.round(nw*100)}% × 高 ${Math.round(nh*100)}%（可直接重画微调）`;
        }
        const confirmBtn = document.getElementById('btn-confirm-blur-modal');
        if (confirmBtn) {
          confirmBtn.disabled = false;
          confirmBtn.style.opacity = '1';
        }
      });

      document.addEventListener('keydown', (e) => {
        const modal = document.getElementById('blur-picker-modal');
        if (e.key === 'Escape' && modal && modal.style.display === 'flex') {
          closeBlurModal();
        }
      });

      const mv = document.getElementById('blur-modal-video');
      if (mv) {
        mv.addEventListener('timeupdate', () => {
          updateBlurModalTimeUI();
          renderBlurModalExistingBoxes();
        });
        mv.addEventListener('loadedmetadata', () => {
          const sc = document.getElementById('blur-modal-scrubber');
          if (sc && mv.duration) sc.max = mv.duration.toFixed(1);
          updateBlurModalTimeUI();
          renderBlurModalExistingBoxes();
        });
      }
    }

    function openBlurModal() {
      const stageVid = document.getElementById('stage-player');
      const modal = document.getElementById('blur-picker-modal');
      const mv = document.getElementById('blur-modal-video');
      if (!stageVid || !stageVid.src || !modal || !mv) {
        alert('请先选择或导入视频');
        return;
      }
      if (!stageVid.paused) stageVid.pause();
      clearBlurModalSelection();

      const curT = Number((stageVid.currentTime || 0).toFixed(1));
      const dur = Number((stageVid.duration || activeDuration || 30).toFixed(1));
      document.getElementById('blur-modal-start').value = curT;
      document.getElementById('blur-modal-end').value = Number(Math.min(dur, curT + 10).toFixed(1));
      const sc = document.getElementById('blur-modal-scrubber');
      if (sc) { sc.max = dur; sc.value = curT; }

      modal.style.display = 'flex';
      if (mv.src !== stageVid.src) {
        mv.src = stageVid.src;
        mv.onloadeddata = () => {
          mv.currentTime = curT;
          updateBlurModalTimeUI();
          renderBlurModalExistingBoxes();
        };
      } else {
        mv.currentTime = curT;
        updateBlurModalTimeUI();
        renderBlurModalExistingBoxes();
      }
    }

    function closeBlurModal() {
      const modal = document.getElementById('blur-picker-modal');
      const mv = document.getElementById('blur-modal-video');
      if (mv && !mv.paused) mv.pause();
      const btn = document.getElementById('blur-modal-play-btn');
      if (btn) btn.innerText = '▶ 播放';
      if (modal) modal.style.display = 'none';
    }

    function toggleBlurModalPlay() {
      const mv = document.getElementById('blur-modal-video');
      const btn = document.getElementById('blur-modal-play-btn');
      if (!mv) return;
      if (mv.paused) {
        mv.play();
        if (btn) btn.innerText = '⏸ 暂停';
      } else {
        mv.pause();
        if (btn) btn.innerText = '▶ 播放';
      }
    }

    function seekBlurModalVideo(val) {
      const mv = document.getElementById('blur-modal-video');
      if (mv) mv.currentTime = parseFloat(val) || 0;
      updateBlurModalTimeUI();
      renderBlurModalExistingBoxes();
    }

    function updateBlurModalTimeUI() {
      const mv = document.getElementById('blur-modal-video');
      if (!mv) return;
      const cur = (mv.currentTime || 0).toFixed(1);
      const dur = (mv.duration || activeDuration || 0).toFixed(1);
      const pill = document.getElementById('blur-modal-time-pill');
      const txt = document.getElementById('blur-modal-dur-text');
      const sc = document.getElementById('blur-modal-scrubber');
      if (pill) pill.innerText = `当前帧: ${cur}s`;
      if (txt) txt.innerText = `${cur}s / ${dur}s`;
      if (sc && !mv.paused) sc.value = cur;
    }

    function setBlurModalBound(which) {
      const mv = document.getElementById('blur-modal-video');
      const cur = mv ? Number((mv.currentTime || 0).toFixed(1)) : 0;
      const el = document.getElementById(which === 'start' ? 'blur-modal-start' : 'blur-modal-end');
      if (el) el.value = cur;
    }

    function clearBlurModalSelection() {
      pendingBlurRect = null;
      const box = document.getElementById('blur-modal-active-box');
      if (box) box.style.display = 'none';
      const info = document.getElementById('blur-modal-rect-info');
      if (info) {
        info.style.color = 'var(--text-muted)';
        info.innerText = '尚未框选区域（请在上方大图中拖拽画框）';
      }
      const confirmBtn = document.getElementById('btn-confirm-blur-modal');
      if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.style.opacity = '0.5';
      }
    }

    function renderBlurModalExistingBoxes() {
      const wrap = document.getElementById('blur-modal-existing-layer');
      const mv = document.getElementById('blur-modal-video');
      if (!wrap || !mv) return;
      const cur = mv.currentTime || 0;
      wrap.innerHTML = privacyBlurs
        .map((b, i) => ({ ...b, idx: i + 1 }))
        .filter(b => cur >= b.start && cur <= b.end)
        .map(b => `
          <div style="position:absolute;left:${b.x*100}%;top:${b.y*100}%;width:${b.w*100}%;height:${b.h*100}%;border:none;border-radius:var(--r-tile);background:rgba(255,255,255,0.03);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);box-shadow:0 0 10px rgba(0,0,0,0.12);">
            <span class="mono" style="position:absolute;top:-16px;left:0;background:rgba(15,23,42,0.75);color:#fff;font-size:9px;padding:1px 6px;border-radius:var(--r-pill);">#${b.idx} (${b.start}~${b.end}s)</span>
          </div>
        `).join('');
    }

    function confirmBlurModalZone() {
      if (!pendingBlurRect) return;
      const st = parseFloat(document.getElementById('blur-modal-start').value) || 0;
      let ed = parseFloat(document.getElementById('blur-modal-end').value) || (st + 5);
      if (ed <= st) ed = Number((st + 1.0).toFixed(1));
      privacyBlurs.push({
        start: Number(st.toFixed(1)),
        end: Number(ed.toFixed(1)),
        ...pendingBlurRect
      });
      renderPrivacyBlurList();
      clearBlurModalSelection();
      renderBlurModalExistingBoxes();
      closeBlurModal();
    }

    function addQuickBlurZone() {
      const video = document.getElementById('stage-player');
      const curT = video ? Number((video.currentTime || 0).toFixed(1)) : 0;
      const endT = Number(Math.min(activeDuration || (curT + 15), curT + 15).toFixed(1));
      privacyBlurs.push({ start: curT, end: endT, x: 0.35, y: 0.25, w: 0.30, h: 0.35 });
      renderPrivacyBlurList();
    }

    function updateBlurRule(idx, field, val) {
      if (!privacyBlurs[idx]) return;
      const num = parseFloat(val);
      if (!isNaN(num)) privacyBlurs[idx][field] = num;
    }

    function removeBlurRule(idx) {
      privacyBlurs.splice(idx, 1);
      renderPrivacyBlurList();
    }

    function renderPrivacyBlurList() {
      const box = document.getElementById('privacy-blur-list');
      if (!box) return;
      if (!privacyBlurs.length) {
        box.innerHTML = `<div style="font-size: 10px; color: var(--text-muted);">未配置打码区间（如需对人脸或敏感信息脱敏，可点击右侧按钮在播放器上框选）</div>`;
        return;
      }
      box.innerHTML = privacyBlurs.map((b, i) => `
        <div class="mono" style="display: flex; align-items: center; gap: 6px; font-size: 10.5px; background: var(--bg-well); padding: 6px 10px; border-radius: var(--r-control); border: 1px solid var(--border-subtle); flex-wrap: wrap;">
          <span style="color: var(--color-warning); font-weight: 700;">#${i+1}</span>
          <span>起</span><input type="number" step="0.5" value="${b.start}" onchange="updateBlurRule(${i},'start',this.value)" style="width:52px;min-height:24px;background:var(--bg-surface);border:1px solid var(--border-default);color:var(--text-primary);border-radius:var(--r-tile);padding:0 6px;font-size:10.5px;">
          <span>止</span><input type="number" step="0.5" value="${b.end}" onchange="updateBlurRule(${i},'end',this.value)" style="width:52px;min-height:24px;background:var(--bg-surface);border:1px solid var(--border-default);color:var(--text-primary);border-radius:var(--r-tile);padding:0 6px;font-size:10.5px;">
          <span style="color:var(--text-muted);">区域(${Math.round(b.x*100)}%,${Math.round(b.y*100)}% · ${Math.round(b.w*100)}×${Math.round(b.h*100)}%)</span>
          <button class="btn btn-sm" onclick="removeBlurRule(${i})" style="margin-left:auto;padding:1px 5px;font-size:10px;color:var(--color-danger);">删</button>
        </div>
      `).join('');
    }

    // ============ V3.2 导出音画卡点自检报告 & 九宫格 ============
    function renderSyncCheckReport(metrics, gridUrl) {
      const wrap = document.getElementById('sync-check-report');
      const sumEl = document.getElementById('sync-check-summary');
      const warnEl = document.getElementById('sync-check-warnings');
      const gridWrap = document.getElementById('sync-check-grid-wrap');
      const gridImg = document.getElementById('sync-check-grid-img');
      const gridLink = document.getElementById('sync-check-grid-link');
      if (!wrap) return;
      if ((!metrics || !metrics.length) && !gridUrl) {
        wrap.style.display = 'none';
        return;
      }
      wrap.style.display = 'block';
      const warns = (metrics || []).filter(m => m.warn);
      if (sumEl) {
        if (warns.length > 0) {
          sumEl.innerText = `共 ${metrics.length} 镜 · ${warns.length} 镜偏长已自动微加速 (>1.15x)`;
          sumEl.style.background = 'var(--color-warning-subtle)';
          sumEl.style.color = 'var(--color-warning)';
        } else {
          sumEl.innerText = `共 ${metrics.length} 镜 · 全部自然语速精准卡点`;
          sumEl.style.background = '';
          sumEl.style.color = '';
        }
      }
      if (warnEl) {
        warnEl.innerHTML = (metrics || []).map(m => {
          const col = m.warn ? 'var(--color-warning)' : 'var(--text-secondary)';
          const bg = m.warn ? 'var(--color-warning-subtle)' : 'var(--bg-well)';
          const tip = m.warn ? `偏长(${m.speed}x)` : (m.waited_sec > 0.2 ? `等画面+${m.waited_sec}s` : '1.0x');
          return `<span class="mono" style="font-size:10px;padding:3px 9px;border-radius:var(--r-pill);background:${bg};color:${col};border:1px solid var(--border-subtle);" title="${escapeHtml(m.sample_text || '')}">P${Number(m.phase) || 0} ${Number(m.actual_start) || 0}s · ${escapeHtml(tip)}</span>`;
        }).join('');
      }
      if (gridWrap && gridImg && gridLink) {
        if (gridUrl) {
          const authGridUrl = withStudioToken(gridUrl);
          gridWrap.style.display = 'block';
          gridImg.src = authGridUrl;
          gridLink.href = authGridUrl;
        } else {
          gridWrap.style.display = 'none';
        }
      }
    }

    function initBilingualPrefs() {
      try {
        const enabled = localStorage.getItem('openscreen_bilingual_enabled') === '1';
        const lang = localStorage.getItem('openscreen_bilingual_lang') || 'English';
        const customLang = localStorage.getItem('openscreen_bilingual_custom_lang') || '';
        const order = localStorage.getItem('openscreen_bilingual_order') || 'orig_top';

        const toggle = document.getElementById('bilingual-sub-toggle');
        const langSel = document.getElementById('bilingual-lang-select');
        const customIn = document.getElementById('bilingual-custom-lang');
        const orderSel = document.getElementById('bilingual-order-select');

        if (toggle) toggle.checked = enabled;
        if (langSel) langSel.value = Array.from(langSel.options).some(o => o.value === lang) ? lang : 'English';
        if (customIn) customIn.value = customLang;
        if (orderSel) orderSel.value = (order === 'trans_top') ? 'trans_top' : 'orig_top';
        syncBilingualVisibility();
      } catch (e) {}
    }

    function syncBilingualVisibility() {
      const toggle = document.getElementById('bilingual-sub-toggle');
      const wrap = document.getElementById('bilingual-options-wrap');
      const langSel = document.getElementById('bilingual-lang-select');
      const customIn = document.getElementById('bilingual-custom-lang');
      if (wrap && toggle) {
        wrap.style.display = toggle.checked ? 'flex' : 'none';
      }
      if (customIn && langSel) {
        customIn.style.display = (toggle && toggle.checked && langSel.value === 'custom') ? 'inline-block' : 'none';
      }
    }

    function handleBilingualToggle() {
      syncBilingualVisibility();
      saveBilingualPrefs();
    }

    function saveBilingualPrefs() {
      syncBilingualVisibility();
      try {
        const toggle = document.getElementById('bilingual-sub-toggle');
        const langSel = document.getElementById('bilingual-lang-select');
        const customIn = document.getElementById('bilingual-custom-lang');
        const orderSel = document.getElementById('bilingual-order-select');
        if (toggle) localStorage.setItem('openscreen_bilingual_enabled', toggle.checked ? '1' : '0');
        if (langSel) localStorage.setItem('openscreen_bilingual_lang', langSel.value);
        if (customIn) localStorage.setItem('openscreen_bilingual_custom_lang', customIn.value.trim());
        if (orderSel) localStorage.setItem('openscreen_bilingual_order', orderSel.value);
      } catch (e) {}
    }

    function initTheme() {
      const paramTheme = _urlParams.get('theme');
      let saved = (paramTheme === 'dark' || paramTheme === 'light') ? paramTheme : 'light';
      if (paramTheme !== 'dark' && paramTheme !== 'light') {
        try { saved = localStorage.getItem('studio_theme') || 'light'; } catch (e) {}
      }
      document.documentElement.setAttribute('data-theme', saved);
      updateThemeBtn(saved);
    }

    // better-ui: Suppress transitions on theme switch
    function toggleTheme() {
      const cur = document.documentElement.getAttribute('data-theme') || 'light';
      const next = cur === 'dark' ? 'light' : 'dark';

      const style = document.createElement('style');
      style.textContent = '*,*::before,*::after{transition:none !important}';
      document.head.appendChild(style);

      document.documentElement.setAttribute('data-theme', next);
      try { localStorage.setItem('studio_theme', next); } catch (e) {}
      updateThemeBtn(next);

      const _reflow = document.body.offsetHeight;
      requestAnimationFrame(() => {
        requestAnimationFrame(() => style.remove());
      });
    }

    function updateThemeBtn(theme) {
      const icon = document.getElementById('theme-icon');
      const text = document.getElementById('theme-text');
      if (theme === 'light') {
        if (icon) icon.innerHTML = '<svg class="icon" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
        if (text) text.innerText = '深色模式';
      } else {
        if (icon) icon.innerHTML = '<svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>';
        if (text) text.innerText = '浅色模式';
      }
    }

    // 拖拽支持
    function setupDragDrop() {
      const overlay = document.getElementById('drop-overlay');
      const isVoiceModalOpen = () => {
        const m = document.getElementById('voice-ext-modal');
        return Boolean(m && m.style.display === 'flex');
      };

      window.addEventListener('dragover', (e) => {
        e.preventDefault();
        if (isVoiceModalOpen()) {
          overlay.style.display = 'none';
          return;
        }
        overlay.style.display = 'flex';
      });
      window.addEventListener('dragleave', (e) => {
        if (e.clientX <= 0 || e.clientY <= 0) overlay.style.display = 'none';
      });
      window.addEventListener('drop', (e) => {
        e.preventDefault();
        overlay.style.display = 'none';
        if (isVoiceModalOpen()) return;
        if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
          uploadLocalFile(e.dataTransfer.files[0]);
        }
      });
    }

    function triggerFilePicker() {
      document.getElementById('file-input').click();
    }

    function handleFileSelect(files) {
      if (files && files.length > 0) uploadLocalFile(files[0]);
    }

    async function uploadLocalFile(file) {
      const btn = document.querySelector('button[onclick="triggerFilePicker()"]');
      const originalText = btn.innerHTML;
      btn.innerHTML = '<span>载入中...</span>';
      try {
        const res = await fetch('/api/upload?filename=' + encodeURIComponent(file.name), {
          method: 'POST',
          body: file
        });
        const data = await res.json();
        if (!data.success) throw new Error(data.error);
        await fetchRecordings();
        selectVideo(data.path, data.duration);
      } catch (err) {
        alert('导入失败: ' + err.message);
      } finally {
        btn.innerHTML = originalText;
      }
    }

    function escapeHtml(str) {
      return String(str || '').replace(/[&<>"']/g, s => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[s]));
    }

    function getActiveVoiceObj() {
      return (voicesList || []).find(v => v.id === activeVoice) || null;
    }

    function getActiveVoiceLang() {
      const v = getActiveVoiceObj();
      return (v && v.lang === 'en') ? 'en' : 'zh';
    }

    function handleSubtitleModeChange() {
      const sel = document.getElementById('sub-fontsize-select');
      const extra = document.getElementById('sub-extra-options-wrap');
      if (!sel || !extra) return;
      extra.style.display = (sel.value === 'none') ? 'none' : 'flex';
    }

    async function loadVoices() {
      try {
        const res = await fetch('/api/voices');
        voicesList = await res.json();
      } catch (e) {
        voicesList = [];
      }

      // 读取本地持久化的音色偏好，若无则优先选中第一个有效音色
      let savedVoice = null;
      try { savedVoice = localStorage.getItem('openscreen_active_voice'); } catch (e) {}
      if (savedVoice && voicesList.some(v => v.id === savedVoice)) {
        activeVoice = savedVoice;
      } else if (!activeVoice || !voicesList.some(v => v.id === activeVoice)) {
        activeVoice = voicesList[0] ? voicesList[0].id : "xiaoxiao";
      }

      const rack = document.getElementById('voice-rack');
      if (!rack) return;
      rack.innerHTML = voicesList.map(v => {
        const safeId = escapeHtml(v.id);
        const badgeHtml = v.type === 'custom'
          ? '<span class="tag mono" style="font-size: 9.5px; padding: 2px 7px; background: var(--color-accent); color: var(--color-accent-on); border-color: var(--color-accent); font-weight: 600;">私有克隆</span>'
          : (v.lang === 'en' ? '<span class="tag mono tag-active" style="font-size: 9.5px; padding: 2px 7px;">EN</span>' : '');
        return `
        <div class="voice-card ${v.id === activeVoice ? 'active' : ''}"
             onclick="selectVoice('${safeId}')" data-voice="${safeId}">
          <div style="display: flex; justify-content: space-between; align-items: flex-start;">
            <div>
              <div style="font-weight: 600; font-size: 12px; color: var(--text-primary); display: flex; align-items: center; gap: 4px;">
                ${escapeHtml(v.name)}
                ${badgeHtml}
              </div>
              <div class="mono" style="font-size: 10px; color: var(--text-muted); margin-top: 2px;">${escapeHtml(v.role)}</div>
            </div>
            <button class="play-btn" onclick="previewVoiceAudio(event, '${safeId}')" title="试听声音">
              <svg class="play-glyph" viewBox="0 0 16 16"><polygon points="4,2 14,8 4,14"/></svg>
            </button>
          </div>
          <div style="margin-top: 4px; font-size: 10px; color: var(--text-secondary);">${escapeHtml(v.tag)}</div>
        </div>
      `;
      }).join('');
      const rateEl = document.getElementById('rate-slider');
      if (rateEl) updateSpeedMeter(rateEl.value);
    }

    function selectVoice(id) {
      activeVoice = id;
      try { localStorage.setItem('openscreen_active_voice', id); } catch(e){}
      document.querySelectorAll('#voice-rack .voice-card').forEach(el => {
        if (el.dataset.voice === id) {
          el.classList.add('active');
        } else {
          el.classList.remove('active');
        }
      });
      const rateEl = document.getElementById('rate-slider');
      if (rateEl) updateSpeedMeter(rateEl.value);
    }

    let _activeAudio = null;
    let _activePlayBtn = null;
    let _previewReqId = 0;
    let _previewAbortCtrl = null;

    function _resetPlayBtn(b) {
      if (!b) return;
      b.innerHTML = '<svg class="play-glyph" viewBox="0 0 16 16"><polygon points="4,2 14,8 4,14"/></svg>';
      b.style.opacity = '1';
      b.title = '试听声音';
    }

    function stopMainVoicePreview() {
      _previewReqId++;
      if (_previewAbortCtrl) {
        try { _previewAbortCtrl.abort(); } catch (e) {}
        _previewAbortCtrl = null;
      }
      if (_activeAudio) {
        _activeAudio.pause();
        _activeAudio = null;
      }
      if (_activePlayBtn) {
        _resetPlayBtn(_activePlayBtn);
        _activePlayBtn = null;
      }
    }

    async function previewVoiceAudio(e, voiceId) {
      e.stopPropagation();
      const btn = e.currentTarget;

      // 如果当前正在播放或加载同一个，再次点击则停止并取消请求
      if (_activePlayBtn === btn && (_activeAudio || _previewAbortCtrl)) {
        stopMainVoicePreview();
        return;
      }

      stopModalPreview();
      stopMainVoicePreview();
      const reqId = ++_previewReqId;
      const ctrl = new AbortController();
      _previewAbortCtrl = ctrl;
      const targetVoice = (voicesList || []).find(v => v.id === voiceId);
      const timeoutMs = (targetVoice && targetVoice.type === 'custom') ? 185000 : 35000;
      const timerId = setTimeout(() => ctrl.abort(), timeoutMs);

      _activePlayBtn = btn;
      btn.style.opacity = '0.7';
      btn.title = '正在加载试听音频…（再次点击可取消）';
      btn.innerHTML = '<svg class="icon spin" viewBox="0 0 24 24" style="width: 12px; height: 12px;"><circle cx="12" cy="12" r="10" stroke="currentColor" stroke-width="3" fill="none" stroke-dasharray="31.4 31.4"/></svg>';

      try {
        const res = await fetch('/api/preview-voice?voice=' + encodeURIComponent(voiceId), { signal: ctrl.signal });
        clearTimeout(timerId);
        if (reqId !== _previewReqId) return;
        _previewAbortCtrl = null;
        const data = await res.json().catch(() => ({}));
        if (reqId !== _previewReqId) return;
        if (!res.ok || !data.url) throw new Error(data.error || `未获取到试听音频 (HTTP ${res.status})`);

        const audio = new Audio(withStudioToken(data.url));
        _activeAudio = audio;

        audio.onended = () => {
          if (reqId !== _previewReqId) return;
          _resetPlayBtn(btn);
          _activeAudio = null;
          _activePlayBtn = null;
        };

        audio.onerror = () => {
          if (reqId !== _previewReqId) return;
          _resetPlayBtn(btn);
          _activeAudio = null;
          _activePlayBtn = null;
          alert('试听音频播放失败，请稍后重试或重新渲染样音。');
        };

        await audio.play();
        if (reqId !== _previewReqId) {
          audio.pause();
          return;
        }
        btn.style.opacity = '1';
        btn.title = '停止试听';
        btn.innerHTML = '<svg viewBox="0 0 16 16" style="width: 10px; height: 10px; fill: currentColor;"><rect x="3" y="2" width="3.5" height="12"/><rect x="9.5" y="2" width="3.5" height="12"/></svg>';
      } catch (err) {
        clearTimeout(timerId);
        if (reqId !== _previewReqId) return;
        _previewAbortCtrl = null;
        _resetPlayBtn(btn);
        _activeAudio = null;
        _activePlayBtn = null;
        if (err && err.name === 'AbortError') {
          alert('试听音频加载超时，请重试。');
        } else {
          alert('试听加载失败: ' + (err && err.message ? err.message : '未知错误'));
        }
      }
    }

    function _renderMediaCard(item, idx) {
      const isAct = (item.path === activeVideoPath);
      const typeTag = item.isExported
        ? '<span class="tag tag-active" style="font-size: 9.5px; padding: 2px 7px; flex-shrink: 0;">运镜成片</span>'
        : (item.category === 'uploaded'
            ? '<span class="tag" style="font-size: 9.5px; padding: 2px 7px; flex-shrink: 0;">外部导入</span>'
            : '<span class="tag" style="font-size: 9.5px; padding: 2px 7px; flex-shrink: 0;">原始底稿</span>');
      const timeStr = item.createdAt ? `${escapeHtml(item.createdAt)} · ` : '';
      return `
        <div class="media-lib-card" data-idx="${idx}" style="padding: 11px 14px; margin-bottom: 8px; border-radius: var(--r-card); cursor: pointer; display: flex; justify-content: space-between; align-items: center; gap: 10px; border: 1px solid ${isAct ? 'var(--color-accent)' : 'var(--border-subtle)'}; background: ${isAct ? 'var(--color-accent-subtle)' : 'var(--bg-surface-raised)'}; transition: transform 120ms ease-out, border-color 120ms ease-out;"
             onclick="selectVideoByIdx(${idx})">
          <div style="overflow: hidden; flex: 1; min-width: 0;">
            <div style="display: flex; align-items: center; gap: 6px;">
              <span style="font-weight: 600; font-size: 12px; text-overflow: ellipsis; white-space: nowrap; overflow: hidden; color: var(--text-primary);" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</span>
              ${typeTag}
            </div>
            <div class="mono" style="font-size: 10px; color: var(--text-muted); margin-top: 3px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap;">
              <span>${timeStr}${escapeHtml(item.size)} · ${escapeHtml(item.durationText)}</span>
              ${item.matchedProject ? `<span style="color: var(--color-accent-text); font-weight: 500;">· 工程已匹配 (${escapeHtml(item.matchConfidence)})</span>` : ''}
            </div>
          </div>
          <span class="tag mono lib-select-pill ${isAct ? 'tag-active' : ''}" style="flex-shrink: 0;">${isAct ? '当前' : '载入'}</span>
        </div>
      `;
    }

    async function fetchRecordings() {
      const listEl = document.getElementById('media-library-list');
      try {
        const res = await fetch('/api/recordings');
        const items = await res.json();
        window._mediaLibraryItems = items || [];
        if (items.length === 0) {
          listEl.innerHTML = '<div style="color: var(--text-muted); text-align: center; padding: 12px;">暂无视频。可点击上方「导入视频」或用 OpenScreen 导出后刷新。</div>';
          const bTxt = document.getElementById('beats-breakdown-text');
          if (bTxt) bTxt.innerText = '等待导入或选择视频';
          return;
        }

        const primaryHtml = [];
        const rawHtml = [];
        items.forEach((item, idx) => {
          if (item.category === 'raw') {
            rawHtml.push(_renderMediaCard(item, idx));
          } else {
            primaryHtml.push(_renderMediaCard(item, idx));
          }
        });

        let fullHtml = primaryHtml.join('');
        if (rawHtml.length > 0) {
          fullHtml += `
            <details style="margin-top: 6px;">
              <summary style="cursor: pointer; font-size: 10.5px; color: var(--text-muted); padding: 4px 2px; user-select: none;">
                展开未加运镜的 OpenScreen 原始底稿 (${rawHtml.length})
              </summary>
              <div style="margin-top: 6px;">${rawHtml.join('')}</div>
            </details>
          `;
        }
        listEl.innerHTML = fullHtml;

        if (!activeVideoPath && items.length > 0) {
          const preferred = items.find(it => it.isExported || it.name.startsWith('export-')) || items[0];
          selectVideo(preferred.path, preferred.duration, preferred.isExported);
        }
      } catch (err) {
        listEl.innerHTML = '<div style="color: var(--color-danger); padding: 8px;">拉取媒体失败</div>';
        const bTxt = document.getElementById('beats-breakdown-text');
        if (bTxt) bTxt.innerText = '媒体列表拉取失败';
      }
    }

    function selectVideoByIdx(idx) {
      const items = window._mediaLibraryItems || [];
      const it = items[idx];
      if (!it) return;
      selectVideo(it.path, it.duration, it.isExported);
    }

    async function selectVideo(path, duration, isExp, handoffPath) {
      activeVideoPath = path;
      activeHandoffPath = typeof handoffPath === 'string' ? handoffPath : '';
      activeDuration = Number(duration) > 0 ? Number(duration) : 42.5;

      const motionTag = document.getElementById('video-motion-tag');
      if (motionTag) {
        if (isExp) {
          motionTag.className = 'tag mono tag-active';
          motionTag.innerText = '带运镜动效';
          motionTag.title = '当前为 OpenScreen 导出的带缩放动效成片';
        } else {
          motionTag.className = 'tag mono';
          motionTag.innerText = '原始录制底稿';
          motionTag.title = '当前为未带缩放的原始录屏底稿';
        }
      }

      const libItems = window._mediaLibraryItems || [];
      document.querySelectorAll('#media-library-list .media-lib-card').forEach(c => {
        const cIdx = parseInt(c.dataset.idx, 10);
        const it = libItems[cIdx];
        const isSelected = Boolean(it && it.path === path);
        const pill = c.querySelector('.lib-select-pill');
        if (isSelected) {
          c.style.borderColor = 'var(--color-accent)';
          c.style.background = 'var(--color-accent-subtle)';
          if (pill) { pill.className = 'tag mono lib-select-pill tag-active'; pill.innerText = '当前'; }
        } else {
          c.style.borderColor = 'var(--border-subtle)';
          c.style.background = 'var(--bg-surface-raised)';
          if (pill) { pill.className = 'tag mono lib-select-pill'; pill.innerText = '载入'; }
        }
      });

      const player = document.getElementById('stage-player');
      player.src = withStudioToken('/media?path=' + encodeURIComponent(path));

      player.ontimeupdate = () => {
        const cur = formatTime(player.currentTime);
        const total = formatTime(player.duration || activeDuration);
        document.getElementById('video-timer-badge').innerText = `${cur} / ${total}`;

        const playhead = document.getElementById('timeline-playhead');
        if (playhead && activeDuration > 0) {
          playhead.style.left = Math.min(100, (player.currentTime / activeDuration) * 100) + '%';
        }

        // 实时音画分镜高亮联动
        const curSec = player.currentTime;
        const phases = window.activePhases || [];
        if (phases.length > 0) {
          const curPhase = phases.find(p => curSec >= p.start && curSec < p.end);
          const activeIdx = curPhase ? curPhase.index : (curSec >= phases[phases.length - 1].start ? phases[phases.length - 1].index : 1);

          document.querySelectorAll('.phase-storyboard-block').forEach(el => {
            const pIdx = parseInt(el.dataset.index, 10);
            if (pIdx === activeIdx) {
              el.style.border = '1px solid var(--color-accent)';
              el.style.boxShadow = '0 0 10px var(--color-accent-glow)';
              el.style.transform = 'translateY(-1px)';
            } else {
              el.style.border = '1px solid var(--border-subtle)';
              el.style.boxShadow = 'none';
              el.style.transform = 'none';
            }
          });

          document.querySelectorAll('.storyboard-phase-card').forEach(el => {
            const pIdx = parseInt(el.dataset.index, 10);
            if (pIdx === activeIdx) {
              el.style.outline = '1px solid var(--color-accent)';
              el.style.boxShadow = '0 0 8px var(--color-accent-border)';
            } else {
              el.style.outline = 'none';
              el.style.boxShadow = 'none';
            }
          });
        }
      };

      await fetchBeats(path, activeHandoffPath);

      const rateEl = document.getElementById('rate-slider');
      updateSpeedMeter(rateEl ? rateEl.value : 0);

      handleScriptInput();
    }

    function formatTime(sec) {
      if (isNaN(sec)) return "00:00.0";
      const m = Math.floor(sec / 60);
      const s = (sec % 60).toFixed(1);
      return `${String(m).padStart(2, '0')}:${String(s).padStart(4, '0')}`;
    }

    async function fetchBeats(videoPath, handoffPath) {
      const container = document.getElementById('beats-timeline-bar');
      const badge = document.getElementById('beats-count-badge');
      const breakdown = document.getElementById('beats-breakdown-text');
      const chips = document.getElementById('beats-chips-container');
      const phasesBar = document.getElementById('phases-storyboard-bar');
      
      container.innerHTML = '<div id="timeline-playhead" style="position: absolute; top:0; bottom:0; width: 2px; background: #ef4444; z-index: 10; pointer-events: none; left: 0%; box-shadow: 0 0 6px #ef4444;"></div>';
      if (chips) chips.innerHTML = '';
      if (phasesBar) phasesBar.innerHTML = '';

      try {
        const handoffQuery = handoffPath ? ('&handoff=' + encodeURIComponent(handoffPath)) : '';
        const res = await fetch('/api/beats?video=' + encodeURIComponent(videoPath) + handoffQuery);
        const data = await res.json();
        const beats = Array.isArray(data) ? data : (data.beats || []);
        const phases = Array.isArray(data) ? [] : (data.phases || []);

        activeBeats = beats;
        window.activePhases = phases;

        const zooms = beats.filter(b => b.type === 'zoom');
        const clicks = beats.filter(b => b.type === 'click');

        badge.innerText = `${beats.length} 处动作`;
        if (breakdown) {
          const mInfo = data.matchInfo || {};
          let matchNote = '';
          if (mInfo.projectName) {
            matchNote = ` · 已匹配 ${mInfo.projectName} (${mInfo.confidence || '100%'})`;
          }
          breakdown.innerText = `${zooms.length} 处特写 · ${clicks.length} 次交互${matchNote}`;
          if (mInfo.reasons && mInfo.reasons.length > 0) {
            breakdown.title = `匹配依据:
` + mInfo.reasons.join('\n');
          }
        }

        const duration = Math.max(1, activeDuration);

        // 渲染 10s 刻度标尺虚线
        for (let s = 10; s < duration; s += 10) {
          const tickPct = (s / duration) * 100;
          const tick = document.createElement('div');
          tick.style.cssText = `position: absolute; left: ${tickPct}%; top: 0; bottom: 0; width: 1px; background: var(--border-subtle); z-index: 1; pointer-events: none;`;
          const tickLabel = document.createElement('span');
          tickLabel.innerText = `${s}s`;
          tickLabel.className = 'mono';
          tickLabel.style.cssText = `position: absolute; left: ${tickPct}%; top: 2px; font-size: 8px; color: var(--text-muted); transform: translateX(-50%); pointer-events: none; z-index: 2;`;
          container.appendChild(tick);
          container.appendChild(tickLabel);
        }

        // 渲染动作标记 (特写色块 + 点击定位钉)
        beats.forEach((b, idx) => {
          const leftPct = Math.min(100, Math.max(0, (b.start / duration) * 100));

          if (b.type === 'zoom') {
            const endSec = b.end || (b.start + 2.1);
            const widthPct = Math.max(2.5, Math.min(100 - leftPct, ((endSec - b.start) / duration) * 100));
            
            const marker = document.createElement('div');
            marker.className = 'beat-marker beat-zoom';
            marker.style.cssText = `position: absolute; left: ${leftPct}%; width: ${widthPct}%; top: 4px; bottom: 4px; background: var(--color-accent-subtle); border: 1px solid var(--color-accent); border-radius: var(--r-tile); cursor: pointer; z-index: 4;`;
            marker.title = `镜头特写: ${b.start}s ~ ${endSec}s (点击跳转)`;
            marker.onclick = (e) => {
              e.stopPropagation();
              seekTo(b.start);
            };
            container.appendChild(marker);
          } else {
            const marker = document.createElement('div');
            marker.className = 'beat-marker beat-click';
            marker.style.cssText = `position: absolute; left: ${leftPct}%; width: 4px; top: 3px; bottom: 3px; background: var(--color-warning); border-radius: var(--r-pill); cursor: pointer; z-index: 5; transform: translateX(-50%); box-shadow: 0 0 4px rgba(251,191,36,0.6);`;
            marker.title = `鼠标交互: ${b.start}s (点击跳转)`;
            marker.onclick = (e) => {
              e.stopPropagation();
              seekTo(b.start);
            };
            container.appendChild(marker);
          }
        });

        container.onclick = (e) => {
          const rect = container.getBoundingClientRect();
          const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
          seekTo(ratio * duration);
        };

        // 渲染分镜阶段条
        renderStoryboardPhasesBar(phases, duration);

        // 渲染底部微缩动作标签栏
        if (chips) {
          if (beats.length > 0) {
            chips.innerHTML = beats.map((b, i) => `
              <button class="btn btn-sm mono" style="min-height: 26px; padding: 0 10px; font-size: 10.5px; border-radius: var(--r-pill); white-space: nowrap; background: var(--bg-surface-raised); border-color: var(--border-subtle);"
                      onclick="seekTo(${b.start})" title="${b.type === 'zoom' ? `特写镜头 (${b.start}s~${b.end||''}s)` : `鼠标点击 (${b.start}s)`}">
                ${b.start}s ${b.type === 'zoom' ? '特写' : '点击'}
              </button>
            `).join('');
          } else {
            chips.innerHTML = '<span class="mono" style="font-size: 10px; color: var(--text-muted);">未检测到遥测动作点</span>';
          }
        }

        updateStoryboardMonitor();

      } catch (err) {
        console.error('Fetch beats error:', err);
        badge.innerText = `0 处动作`;
        if (breakdown) breakdown.innerText = `遥测读取异常`;
      }
    }

    function seekTo(sec) {
      const player = document.getElementById('stage-player');
      if (player) {
        player.currentTime = Math.max(0, Math.min(player.duration || activeDuration, sec));
        player.play();
      }
    }

    function seekToPhase(idx, startSec) {
      seekTo(startSec);
      const textarea = document.getElementById('script-textarea');
      if (!textarea) return;
      const paragraphs = textarea.value.split(/\n\s*\n/);
      if (paragraphs.length >= idx) {
        let startPos = 0;
        for (let i = 0; i < idx - 1; i++) {
          startPos += paragraphs[i].length + 2;
        }
        const endPos = startPos + paragraphs[idx - 1].length;
        textarea.focus();
        textarea.setSelectionRange(startPos, endPos);
      }
    }

    function updateStoryboardMonitor() {
      const monitor = document.getElementById('storyboard-sync-monitor');
      const container = document.getElementById('storyboard-phase-cards');
      const summaryTag = document.getElementById('storyboard-sync-summary');
      if (!monitor || !container) return;

      const phases = window.activePhases || [];
      if (!phases || phases.length === 0) {
        monitor.style.display = 'none';
        return;
      }

      monitor.style.display = 'block';

      const text = document.getElementById('script-textarea').value.trim();
      const paras = text.split(/\n\s*\n/).map(p => p.trim()).filter(p => p.length > 0);
      const isEn = (getActiveVoiceLang() === 'en');
      const unitLabel = isEn ? '词' : '字';
      const rateVal = parseInt(document.getElementById('rate-slider').value, 10) || 0;
      const unitsPerSec = (isEn ? 2.4 : 4.3) * (1 + rateVal / 100);
      const tol = isEn ? 4 : 5;

      let fitCount = 0;
      let overCount = 0;

      container.innerHTML = phases.map((p, idx) => {
        const paraText = paras[idx] || "";
        const cCount = countSpokenUnits(paraText);
        const pDur = Math.max(0.5, Number(p.duration || (p.end - p.start) || 4));
        const budget = Math.max(3, Math.round(pDur * unitsPerSec * 0.92));

        let statusClass = "tag";
        let statusText = "待生成";
        let borderColor = "var(--border-subtle)";
        let bg = "var(--bg-surface-raised)";

        if (cCount > 0) {
          if (Math.abs(cCount - budget) <= tol) {
            statusClass = "tag tag-active";
            statusText = `${cCount}/${budget}${unitLabel}`;
            borderColor = "var(--color-success)";
            bg = "var(--color-success-subtle)";
            fitCount++;
          } else if (cCount > budget + tol) {
            statusClass = "tag";
            statusText = `偏长 ${cCount}/${budget}${unitLabel}`;
            borderColor = "var(--color-danger)";
            bg = "var(--color-danger-subtle)";
            overCount++;
          } else {
            statusClass = "tag";
            statusText = `稍短 ${cCount}/${budget}${unitLabel}`;
            borderColor = "var(--color-warning)";
            bg = "var(--color-warning-subtle)";
            fitCount++;
          }
        }

        return `
          <div class="storyboard-phase-card mono" data-index="${p.index}"
               style="padding: 9px 11px; border: 1px solid ${borderColor}; background: ${bg}; cursor: pointer; border-radius: var(--r-control); display: flex; flex-direction: column; gap: 4px; min-width: 0; transition: transform 120ms ease, border-color 120ms ease;"
               onclick="seekToPhase(${p.index}, ${p.start})"
               title="分镜 P${p.index} [${p.start}s~${p.end}s]
${p.hint}
台词: ${paraText || '(尚未生成)'}
点击视频跳转至该分镜">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 6px; min-width: 0;">
              <span style="font-weight: 700; font-size: 10.5px; color: var(--text-primary); border-bottom: 1px dashed var(--border-default); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;"
                    title="点击微调该分镜开口秒数（合成时将严格硬锚定至该时间点）"
                    onclick="event.stopPropagation(); editPhaseStartTime(${idx})">P${p.index} · ${p.start}s ✎</span>
              <span class="${statusClass}" style="font-size: 9.5px; padding: 2px 7px; white-space: nowrap; flex-shrink: 0;">${statusText}</span>
            </div>
            <div style="font-size: 10px; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">
              ${p.label}
            </div>
          </div>
        `;
      }).join('');

      if (summaryTag) {
        if (paras.length === 0) {
          summaryTag.innerText = `已解析 ${phases.length} 处分镜 · 等待拟合`;
          summaryTag.className = "tag mono";
        } else if (overCount === 0 && fitCount >= phases.length) {
          summaryTag.innerText = `${phases.length} 处分镜全对齐 (时间轴硬锚定)`;
          summaryTag.className = "tag mono tag-active";
        } else if (overCount > 0) {
          summaryTag.innerText = `${overCount} 段偏长 (合成将自动微加速卡点)`;
          summaryTag.className = "tag mono";
          summaryTag.style.color = "var(--color-warning)";
        } else {
          summaryTag.innerText = `已锚定 ${fitCount}/${phases.length} 分镜`;
          summaryTag.className = "tag mono tag-active";
        }
      }
    }

    function editPhaseStartTime(idx) {
      const phases = window.activePhases || [];
      if (!phases[idx]) return;
      const curStart = phases[idx].start;
      const minStart = idx === 0 ? 0.0 : +(phases[idx - 1].start + 0.5).toFixed(1);
      const maxStart = +(phases[idx].end - 0.5).toFixed(1);
      const input = prompt(`微调分镜 P${phases[idx].index} 的开口起始秒数 (范围 ${minStart}s ~ ${maxStart}s)：\n合成时配音将严格锚定在此秒数准时开口。`, curStart);
      if (input === null) return;
      const val = parseFloat(input);
      if (isNaN(val) || val < minStart || val > maxStart) {
        alert(`请输入 ${minStart} 到 ${maxStart} 之间的有效秒数`);
        return;
      }
      const newStart = +val.toFixed(1);
      phases[idx].start = newStart;
      phases[idx].duration = +(phases[idx].end - newStart).toFixed(1);
      phases[idx].char_budget = Math.max(10, Math.round(phases[idx].duration * 4.2));
      if (idx > 0) {
        phases[idx - 1].end = newStart;
        phases[idx - 1].duration = +(newStart - phases[idx - 1].start).toFixed(1);
        phases[idx - 1].char_budget = Math.max(10, Math.round(phases[idx - 1].duration * 4.2));
      }
      updateStoryboardMonitor();
      seekToPhase(phases[idx].index, newStart);
    }

    function countSpokenUnits(text) {
      const s = String(text || '').trim();
      if (!s) return 0;
      if (getActiveVoiceLang() === 'en') {
        const m = s.match(/[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*/g);
        return m ? m.length : 0;
      }
      return s.replace(/\s+/g, '').length;
    }

    function updateSpeedMeter(val) {
      const v = parseInt(val, 10) || 0;
      document.getElementById('rate-label').innerText = (v >= 0 ? `+${v}%` : `${v}%`);
      const isEn = (getActiveVoiceLang() === 'en');
      const baseRate = (isEn ? 2.4 : 4.3) * (1 + v / 100);
      document.getElementById('speed-meter').innerText = isEn ? `${baseRate.toFixed(1)} 词/秒` : `${baseRate.toFixed(1)} 字/秒`;
      const durPill = document.getElementById('duration-target-pill');
      if (durPill && activeDuration > 0) {
        const unitLabel = isEn ? '词' : '字';
        durPill.innerText = `视频时长: ${activeDuration.toFixed(1)}s (预算约 ${Math.round(activeDuration * baseRate)} ${unitLabel})`;
      }
      recalculateMetrics();
    }

    function recalculateMetrics() {
      const text = document.getElementById('script-textarea').value.trim();
      const isEn = (getActiveVoiceLang() === 'en');
      const unitLabel = isEn ? '词' : '字';
      const units = countSpokenUnits(text);
      
      const v = parseInt(document.getElementById('rate-slider').value, 10) || 0;
      const unitsPerSec = (isEn ? 2.4 : 4.3) * (1 + v / 100);
      const estSec = units > 0 ? (units / unitsPerSec) : 0;
      const delta = estSec - activeDuration;

      document.getElementById('char-count-text').innerText = isEn ? `词数: ${units} 词` : `字数: ${units} 字`;
      document.getElementById('speech-sec-text').innerText = `朗读预估: ${estSec.toFixed(1)}s`;

      const deltaEl = document.getElementById('delta-sec-text');
      const statusBadge = document.getElementById('fit-status-badge');

      if (units === 0) {
        deltaEl.innerText = "时间偏差: 0.0s";
        statusBadge.className = "tag";
        statusBadge.innerText = "无文本";
        statusBadge.style.color = "var(--text-muted)";
        return;
      }

      if (Math.abs(delta) <= 4.0) {
        deltaEl.innerText = `时间偏差: ${delta > 0 ? '+' : ''}${delta.toFixed(1)}s (契合)`;
        deltaEl.style.color = "var(--color-success)";
        statusBadge.className = "tag tag-active";
        statusBadge.innerText = "严丝合缝";
        statusBadge.style.background = "var(--color-success-subtle)";
        statusBadge.style.color = "var(--color-success)";
      } else if (delta > 4.0) {
        deltaEl.innerHTML = `时间偏差: +${delta.toFixed(1)}s (偏长) <button class="btn btn-sm" type="button" onclick="triggerSmartTrim()" style="min-height: 24px; padding: 0 9px; font-size: 10.5px; margin-left: 6px; background: var(--color-danger); color: #fff; border: none; border-radius: var(--r-pill); cursor: pointer;">一键裁剪</button>`;
        deltaEl.style.color = "var(--color-danger)";
        statusBadge.className = "tag";
        statusBadge.innerHTML = `超时 ${Math.round(delta)}s`;
        statusBadge.style.background = "var(--color-danger-subtle)";
        statusBadge.style.color = "var(--color-danger)";
      } else {
        deltaEl.innerText = `时间偏差: ${delta.toFixed(1)}s (空余)`;
        deltaEl.style.color = "var(--color-warning)";
        statusBadge.className = "tag";
        statusBadge.innerText = `空余 ${Math.round(-delta)}s`;
        statusBadge.style.background = "var(--color-warning-subtle)";
        statusBadge.style.color = "var(--color-warning)";
      }
      updateStoryboardMonitor();
    }

    function handleScriptInput() {
      const text = document.getElementById('script-textarea').value.trim();
      const btn = document.getElementById('btn-adapt-script');
      const hint = document.getElementById('adapt-hint-badge');
      
      if (text.length >= 4) {
        if (btn) {
          btn.disabled = false;
          btn.style.opacity = '1';
          btn.style.cursor = 'pointer';
        }
        if (hint) {
          hint.innerText = '准备就绪，点击执行分镜拟合';
          hint.style.color = 'var(--color-accent-text)';
        }
      } else {
        if (btn) {
          btn.disabled = true;
          btn.style.opacity = '0.45';
          btn.style.cursor = 'not-allowed';
        }
        if (hint) {
          hint.innerText = '下方输入操作要点后激活';
          hint.style.color = 'var(--text-muted)';
        }
      }
      recalculateMetrics();
    }

    function openLlmModal() {
      document.getElementById('llm-modal').style.display = 'flex';
      loadLlmConfig();
    }

    function closeLlmModal() {
      document.getElementById('llm-modal').style.display = 'none';
    }

    function handleProviderChange(val) {
      const preset = PROVIDER_PRESETS[val];
      if (preset) {
        document.getElementById('llm-url-input').value = preset.url;
        document.getElementById('llm-model-input').value = preset.model;
      }
    }

    function toggleKeyVisibility() {
      const el = document.getElementById('llm-key-input');
      el.type = el.type === 'password' ? 'text' : 'password';
    }

    function appendStyleTag(text) {
      const ta = document.getElementById('llm-style-prompt');
      if (!ta.value.includes(text)) {
        ta.value = ta.value.trim() ? `${ta.value.trim()}\n• ${text}` : `• ${text}`;
      }
    }

    async function loadLlmConfig() {
      try {
        const res = await fetch('/api/llm-config');
        const cfg = await res.json();
        window.currentLlmConfig = cfg;

        const pSel = document.getElementById('llm-provider-select');
        if (pSel && cfg.provider) pSel.value = cfg.provider;

        const uIn = document.getElementById('llm-url-input');
        if (uIn && cfg.apiUrl) uIn.value = cfg.apiUrl;

        const mIn = document.getElementById('llm-model-input');
        if (mIn && cfg.model) mIn.value = cfg.model;

        const kIn = document.getElementById('llm-key-input');
        if (kIn) {
          kIn.value = '';
          kIn.placeholder = cfg.hasApiKey
            ? `已配置密钥（${cfg.apiKeyMasked || '••••'}，留空保留原密钥）`
            : 'sk-xxxxxxxxxxxxxxxxxxxxxxxx';
        }

        const sPrompt = document.getElementById('llm-sys-prompt');
        if (sPrompt && cfg.systemPrompt) sPrompt.value = cfg.systemPrompt;

        const stPrompt = document.getElementById('llm-style-prompt');
        if (stPrompt && cfg.stylePrompt) stPrompt.value = cfg.stylePrompt;

        updateLlmStatusBadge(cfg);
      } catch (err) {
        console.error('加载大模型配置失败:', err);
      }
    }

    function updateLlmStatusBadge(cfg) {
      const pill = document.getElementById('llm-status-pill');
      if (!pill) return;
      const hasKey = Boolean(cfg && (cfg.hasApiKey || (cfg.apiKey && cfg.apiKey.trim())));
      if (hasKey) {
        pill.className = 'tag mono tag-active';
        const name = cfg.provider === 'deepseek' ? 'DeepSeek' : cfg.provider === 'openai' ? 'OpenAI' : (cfg.model || '大模型');
        pill.innerText = `${name} 就绪`;
      } else {
        pill.className = 'tag mono';
        pill.innerText = '未配置 Key';
      }
    }

    async function testLlmConn() {
      const btn = document.getElementById('btn-test-llm');
      const msg = document.getElementById('test-conn-msg');
      btn.disabled = true;
      btn.innerText = '测试中...';
      msg.innerText = '';

      const payload = {
        provider: document.getElementById('llm-provider-select').value,
        apiUrl: document.getElementById('llm-url-input').value.trim(),
        model: document.getElementById('llm-model-input').value.trim(),
        apiKey: document.getElementById('llm-key-input').value.trim()
      };

      try {
        const res = await fetch('/api/test-llm', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (data.success) {
          msg.style.color = 'var(--color-success)';
          msg.innerText = data.message;
        } else {
          msg.style.color = 'var(--color-danger)';
          msg.innerText = data.message;
        }
      } catch (err) {
        msg.style.color = 'var(--color-danger)';
        msg.innerText = '连接测试失败: ' + err.message;
      } finally {
        btn.disabled = false;
        btn.innerText = '测试连通性';
      }
    }

    async function saveLlmSettings() {
      const payload = {
        provider: document.getElementById('llm-provider-select').value,
        apiUrl: document.getElementById('llm-url-input').value.trim(),
        model: document.getElementById('llm-model-input').value.trim(),
        apiKey: document.getElementById('llm-key-input').value.trim(),
        systemPrompt: document.getElementById('llm-sys-prompt').value.trim(),
        stylePrompt: document.getElementById('llm-style-prompt').value.trim()
      };

      try {
        const res = await fetch('/api/llm-config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (data.success) {
          await loadLlmConfig();
          closeLlmModal();
          alert('大模型配置与提示词已保存。现在点击拟合按钮即可体验分镜深度润色。');
        } else {
          alert('保存失败');
        }
      } catch (err) {
        alert('保存异常: ' + err.message);
      }
    }

    async function triggerSmartAdaptScript() {
      const text = document.getElementById('script-textarea').value.trim();
      if (text.length < 4) {
        alert('请先在下方输入框中写下您的操作步骤或要点（哪怕一行背景说明也可以）！');
        return;
      }
      const btn = document.getElementById('btn-adapt-script');
      const hint = document.getElementById('adapt-hint-badge');
      const curPhases = window.activePhases || [];
      const ratePct = parseInt(document.getElementById('rate-slider').value, 10) || 0;
      const voiceLang = getActiveVoiceLang();

      btn.innerText = '正在抽帧看图拟合分镜...';
      btn.disabled = true;
      if (hint) {
        hint.innerText = `正在提取 ${curPhases.length || ''} 个分镜画面帧并按时间窗精准拟合，请稍候...`;
        hint.style.color = 'var(--color-warning)';
      }

      try {
        const res = await fetch('/api/ai-adapt-script', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            text: text,
            duration: activeDuration,
            videoPath: activeVideoPath,
            phases: curPhases,
            ratePercent: ratePct,
            voiceLang: voiceLang
          })
        });
        const data = await res.json();
        if (data.script) {
          document.getElementById('script-textarea').value = data.script;
          if (data.phases && data.phases.length > 0) {
            window.activePhases = data.phases;
          }
          handleScriptInput();
          updateStoryboardMonitor();
          if (hint) {
            hint.innerText = data.message || '分镜文案拟合完成';
            hint.style.color = data.source === 'llm' ? 'var(--color-accent-text)' : 'var(--color-success)';
          }
        } else {
          alert('拟合未能生成文案: ' + (data.message || '未知原因'));
        }
      } catch (err) {
        alert('拟合失败: ' + err.message);
      } finally {
        btn.innerText = '智能拟合分镜文案';
        btn.disabled = false;
      }
    }

    async function triggerSmartTrim() {
      const text = document.getElementById('script-textarea').value.trim();
      if (!text) return;
      try {
        const res = await fetch('/api/ai-trim', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            text: text,
            duration: activeDuration
          })
        });
        const data = await res.json();
        if (data.script) {
          document.getElementById('script-textarea').value = data.script;
          handleScriptInput();
        }
      } catch (err) {
        console.error('一键裁剪失败:', err);
      }
    }

    async function startMasterSynthesis() {
      const script = document.getElementById('script-textarea').value.trim();
      if (!script) {
        alert('请先编写或生成解说词台词！');
        return;
      }
      if (!activeVideoPath) {
        alert('请先选择一段录屏视频！');
        return;
      }

      const bilingualSubs = document.getElementById('bilingual-sub-toggle') ? document.getElementById('bilingual-sub-toggle').checked : false;
      const langSelVal = document.getElementById('bilingual-lang-select') ? document.getElementById('bilingual-lang-select').value : 'English';
      const customLangVal = document.getElementById('bilingual-custom-lang') ? document.getElementById('bilingual-custom-lang').value.trim() : '';
      const targetLang = (langSelVal === 'custom') ? (customLangVal || 'English') : langSelVal;
      const bilingualOrder = document.getElementById('bilingual-order-select') ? document.getElementById('bilingual-order-select').value : 'orig_top';

      if (bilingualSubs) {
        const hasLlmKey = Boolean(window.currentLlmConfig && (window.currentLlmConfig.hasApiKey || (window.currentLlmConfig.apiKey && window.currentLlmConfig.apiKey.trim())));
        if (!hasLlmKey) {
          alert('开启「双语字幕」需要借助大模型翻译能力。请先配置并保存您的 AI 大模型 API Key！');
          openLlmModal();
          return;
        }
        if (langSelVal === 'custom' && !customLangVal) {
          alert('请先填写自定义目标语言名称（如：泰语、阿拉伯语），或选择内置语种！');
          return;
        }
      }

      const btn = document.getElementById('render-master-btn');
      const panel = document.getElementById('render-progress-panel');
      const progLabel = document.getElementById('render-progress-label');
      const progMeta = document.getElementById('render-progress-meta');
      const progFill = document.getElementById('render-progress-fill');
      const cancelBtn = document.getElementById('render-cancel-btn');

      btn.disabled = true;
      btn.innerText = '渲染任务运行中…';
      if (panel) panel.style.display = 'flex';
      if (progLabel) progLabel.textContent = '正在提交合成任务…';
      if (progMeta) progMeta.textContent = '5% · 0s';
      if (progFill) progFill.style.width = '5%';
      if (cancelBtn) {
        cancelBtn.disabled = false;
        cancelBtn.textContent = '取消渲染';
      }

      const v = parseInt(document.getElementById('rate-slider').value, 10) || 0;
      const rateStr = v >= 0 ? `+${v}%` : `${v}%`;
      const subModeVal = document.getElementById('sub-fontsize-select').value || "10.5";
      const burnSubs = (subModeVal !== 'none');
      const subtitleDock = burnSubs && document.getElementById('subtitle-dock-toggle') ? document.getElementById('subtitle-dock-toggle').checked : false;
      const holdLastFrame = true;
      const fontSize = burnSubs ? subModeVal : "10.5";

      const applyRenderSuccess = (data, jobId) => {
        const deck = document.getElementById('result-deck');
        const player = document.getElementById('final-playback-monitor');
        const badge = document.getElementById('result-filename-badge');
        const biBadge = document.getElementById('result-bilingual-badge');

        const authVideoUrl = withStudioToken(data.videoUrl);
        const authAudioUrl = withStudioToken(data.audioUrl);
        const authSrtUrl = withStudioToken(data.srtUrl);

        deck.style.display = 'block';
        player.src = authVideoUrl;
        badge.innerText = data.encoder ? `${data.videoName} · ${data.encoder}` : data.videoName;

        if (biBadge) {
          if (data.bilingualWarning) {
            biBadge.style.display = 'inline-flex';
            biBadge.className = 'tag mono';
            biBadge.style.background = 'var(--color-warning-subtle)';
            biBadge.style.color = 'var(--color-warning)';
            biBadge.style.borderColor = 'var(--color-warning)';
            biBadge.innerText = '⚠ ' + data.bilingualWarning;
          } else if (data.bilingualApplied) {
            biBadge.style.display = 'inline-flex';
            biBadge.className = 'tag mono tag-active';
            biBadge.style.background = '';
            biBadge.style.color = '';
            biBadge.style.borderColor = '';
            biBadge.innerText = `双语字幕 (${targetLang})`;
          } else {
            biBadge.style.display = 'none';
          }
        }

        document.getElementById('btn-dl-video').href = authVideoUrl;
        document.getElementById('btn-dl-video').download = data.videoName;
        document.getElementById('btn-dl-mp3').href = authAudioUrl;
        document.getElementById('btn-dl-srt').href = authSrtUrl;
        window._lastResultFilePath = data.videoPath || '';
        const revealBtn = document.getElementById('btn-reveal-video');
        if (revealBtn) revealBtn.style.display = (IS_EMBEDDED_DESKTOP && window._lastResultFilePath) ? 'inline-flex' : 'none';

        renderSyncCheckReport(data.phaseMetrics || [], data.gridUrl || '');
        fetchHistoryProjects();
        refreshStorageStats();

        // 若九宫格正在后台异步生成，轻量轮询最多 20 秒自动补显（受全局句柄与序号保护，防旧任务覆盖）
        clearActiveGridTimer();
        if (jobId && data.gridPending && !data.gridUrl) {
          const mySeq = window._gridRunSeq;
          let tries = 0;
          window._activeGridTimer = setInterval(async () => {
            if (mySeq !== window._gridRunSeq) { clearActiveGridTimer(); return; }
            tries++;
            if (tries > 14) { clearActiveGridTimer(); return; }
            try {
              const gr = await fetch('/api/jobs?id=' + encodeURIComponent(jobId));
              const gj = await gr.json();
              if (mySeq !== window._gridRunSeq) { clearActiveGridTimer(); return; }
              if (gj && gj.job && gj.job.result && gj.job.result.gridUrl) {
                clearActiveGridTimer();
                renderSyncCheckReport(gj.job.result.phaseMetrics || [], gj.job.result.gridUrl);
              } else if (gj && gj.job && gj.job.result && !gj.job.result.gridPending) {
                clearActiveGridTimer();
              }
            } catch (e) {
              clearActiveGridTimer();
            }
          }, 1400);
        }

        deck.scrollIntoView({ behavior: 'smooth' });
        player.play().catch(() => {});
      };

      try {
        const res = await fetch('/api/generate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            videoPath: activeVideoPath,
            script: script,
            voice: activeVoice,
            rate: rateStr,
            burnSubtitles: burnSubs,
            subtitleDock: subtitleDock,
            fontSize: fontSize,
            holdLastFrame: holdLastFrame,
            bilingualSubtitles: bilingualSubs,
            targetLanguage: targetLang,
            bilingualOrder: bilingualOrder,
            phases: window.activePhases || [],
            phaseLock: true,
            privacyBlurs: privacyBlurs || [],
            asyncMode: true
          })
        });

        const initData = await res.json().catch(() => ({}));
        if (!res.ok || !initData.success) {
          throw new Error(initData.error || `提交渲染任务失败 (HTTP ${res.status})`);
        }

        if (!initData.async || !initData.jobId) {
          applyRenderSuccess(initData, null);
          return;
        }

        window._activeRenderJobId = initData.jobId;
        while (true) {
          await new Promise(r => setTimeout(r, 700));
          const jr = await fetch('/api/jobs?id=' + encodeURIComponent(initData.jobId));
          const jdata = await jr.json().catch(() => ({}));
          const job = jdata && jdata.job;
          if (!jr.ok || !job) {
            throw new Error((jdata && jdata.error) || '查询渲染任务状态失败');
          }
          const pct = Math.max(5, Math.min(100, Number(job.progress || 0)));
          const sec = Math.max(0, Math.round(Number(job.elapsedSec || 0)));
          if (progLabel) progLabel.textContent = job.stageLabel || '渲染处理中…';
          if (progMeta) progMeta.textContent = `${pct}% · ${sec}s`;
          if (progFill) progFill.style.width = `${pct}%`;

          if (job.status === 'done') {
            applyRenderSuccess(job.result, job.id);
            break;
          } else if (job.status === 'cancelled') {
            break;
          } else if (job.status === 'error') {
            throw new Error(job.error || '视频渲染失败');
          }
        }
      } catch (err) {
        alert('渲染失败: ' + (err && err.message ? err.message : '未知错误'));
      } finally {
        window._activeRenderJobId = null;
        if (panel) panel.style.display = 'none';
        btn.disabled = false;
        btn.innerText = '导出成片 (渲染视频 + AI配音 + 同步字幕)';
      }
    }

    async function cancelMasterSynthesis() {
      const jobId = window._activeRenderJobId;
      if (!jobId) return;
      const cancelBtn = document.getElementById('render-cancel-btn');
      const progLabel = document.getElementById('render-progress-label');
      if (cancelBtn) {
        cancelBtn.disabled = true;
        cancelBtn.textContent = '取消中…';
      }
      if (progLabel) progLabel.textContent = '正在中止任务并清理子进程…';
      try {
        await fetch('/api/jobs/cancel', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: jobId }),
        });
      } catch (e) {}
    }

    initWorkbench();
  
  </script>
</body>
</html>"""

def _edge_tts_extra_args() -> list:
    args = ["--no-progress"]
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            args.extend(["--proxy", val])
            break
    return args


def get_edge_tts_cmd():
    """获取 edge-tts 执行命令 (优先当前内置 Python 模块，再回退本地 .venv 与系统 PATH)"""
    try:
        import edge_tts  # noqa: F401
        return [sys.executable, "-m", "edge_tts"]
    except Exception:
        pass
    for cand in (
        BASE_DIR / ".venv/bin/edge-tts",
        BASE_DIR / ".venv/Scripts/edge-tts.exe",
        BASE_DIR / ".venv_tts/bin/edge-tts",
        BASE_DIR / ".venv_tts/Scripts/edge-tts.exe",
    ):
        if cand.exists():
            return [str(cand)]
    if shutil.which("edge-tts"):
        return ["edge-tts"]
    if shutil.which("uvx"):
        return ["uvx", "edge-tts"]
    return [sys.executable, "-m", "edge_tts"]


def _format_file_time(p: Path) -> str:
    """将文件修改/创建时间格式化为紧凑易读的时间戳（如 11-30 14:32）"""
    try:
        st = p.stat()
        ts = getattr(st, "st_birthtime", None) or st.st_mtime
        lt = time.localtime(ts)
        cur_year = time.localtime().tm_year
        if lt.tm_year == cur_year:
            return time.strftime("%m-%d %H:%M", lt)
        return time.strftime("%Y-%m-%d %H:%M", lt)
    except Exception:
        return ""

def get_video_duration(file_path):
    """【V3.3】复用三层降级时长解析（ffprobe -> ffmpeg -> 纯 Python MP4 mvhd 解析）"""
    return get_file_duration(Path(file_path)) if file_path else 0.0

_RES_CACHE_LOCK = threading.Lock()
_RES_CACHE = OrderedDict()


def get_video_resolution(file_path) -> tuple:
    """获取视频像素宽高 (width, height)，带文件指纹缓存"""
    try:
        p = Path(file_path)
        st = p.stat()
        key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
        with _RES_CACHE_LOCK:
            if key in _RES_CACHE:
                _RES_CACHE.move_to_end(key)
                return _RES_CACHE[key]
    except Exception:
        key = None
    dims = (0, 0)
    try:
        if shutil.which("ffprobe"):
            res = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(file_path)],
                capture_output=True, text=True, timeout=5,
                **hidden_subprocess_kwargs(),
            )
            parts = res.stdout.strip().split("x")
            if len(parts) == 2:
                dims = (int(parts[0]), int(parts[1]))
        if dims == (0, 0) and shutil.which("ffmpeg"):
            res = subprocess.run(
                ["ffmpeg", "-hide_banner", "-i", str(file_path)],
                capture_output=True, text=True, timeout=5,
                **hidden_subprocess_kwargs(),
            )
            m = re.search(r"Video:.*?,\s*(\d{3,5})x(\d{3,5})", res.stderr or "")
            if m:
                dims = (int(m.group(1)), int(m.group(2)))
    except Exception:
        pass
    if key and dims != (0, 0):
        with _RES_CACHE_LOCK:
            _RES_CACHE[key] = dims
            _RES_CACHE.move_to_end(key)
            while len(_RES_CACHE) > 512:
                _RES_CACHE.popitem(last=False)
    return dims


RENDER_JOBS_LOCK = threading.Lock()
RENDER_JOBS = OrderedDict()
_ACTIVE_RENDER_JOB_ID = None


def _serialize_render_job(job: dict) -> dict:
    return {
        "id": job["id"],
        "status": job["status"],
        "stage": job["stage"],
        "stageLabel": job["stageLabel"],
        "progress": job["progress"],
        "elapsedSec": round(
            (job.get("finishedAt") or time.monotonic()) - job["startedAt"], 1
        ),
        "encoder": job.get("encoder") or "",
        "result": job.get("result"),
        "error": job.get("error") or "",
    }


def _update_render_job(job: dict, **kwargs) -> None:
    with RENDER_JOBS_LOCK:
        job.update(kwargs)


def _execute_render_job(job: dict, data: dict) -> None:
    global _ACTIVE_RENDER_JOB_ID
    cancel_ev = job["cancel_event"]
    aligned_wav_path = None
    edge_txt_path = None

    def _check_cancel():
        if cancel_ev.is_set():
            raise JobCancelledError("用户已取消当前渲染任务")

    try:
        raw_vpath = str(data.get("videoPath") or "").strip()
        if not raw_vpath or not os.path.exists(raw_vpath):
            raise ValueError("未找到指定的源录屏视频文件，请重新选择视频")
        video_path = Path(raw_vpath)
        script = str(data.get("script") or "").strip()
        if not script:
            raise ValueError("解说词台词不能为空")
        voice_id = str(data.get("voice") or "xiaoxiao")
        rate = str(data.get("rate") or "+0%")
        burn_subs = bool(data.get("burnSubtitles", True))
        subtitle_dock = bool(data.get("subtitleDock", False))
        hold_last_frame = bool(data.get("holdLastFrame", True))
        bilingual_subs = bool(data.get("bilingualSubtitles", False))
        target_lang = str(data.get("targetLanguage") or "English").strip() or "English"
        bilingual_order = str(data.get("bilingualOrder") or "orig_top").strip()

        all_v = get_all_voices()
        voice_entry = next((v for v in all_v if v["id"] == voice_id), all_v[0])
        _update_render_job(job, voice_type=voice_entry.get("type") or "edge")

        ts = f"{int(time.time() * 1000)}_{os.getpid()}"
        prefix = OUTPUT_DIR / f"tutorial_{ts}"
        audio_path = prefix.with_suffix(".mp3")
        srt_path = prefix.with_suffix(".srt")
        ass_path = prefix.with_suffix(".ass")
        aligned_wav_path = prefix.with_suffix(".aligned.wav")
        final_video = prefix.with_name(f"tutorial_{ts}_final.mp4")

        font_size = safe_duration(data.get("fontSize"), 10.5)
        margin_v = 22 if font_size <= 11.5 else 26

        if not shutil.which("ffmpeg"):
            raise RuntimeError(
                "系统未检测到 FFmpeg 核心工具！音视频合成与字幕压制需要 FFmpeg。\n"
                "👉 Windows: 打开终端运行 `winget install Gyan.FFmpeg`\n"
                "👉 macOS: 终端运行 `brew install ffmpeg`\n"
                "安装完成后重新点击导出成片即可！"
            )

        _check_cancel()
        if voice_entry.get("type") == "custom":
            _update_render_job(job, stage="tts", stageLabel="1/4 专属音色本地推理中（已启用常驻模型与分段缓存）…", progress=15)
            ok, err_msg = check_custom_tts_available()
            if not ok:
                raise RuntimeError(err_msg)

            speed_factor = 1.0
            try:
                speed_pct = int(rate.replace("%", "").replace("+", ""))
                speed_factor = max(0.5, min(2.0, 1.0 + (speed_pct / 100.0)))
            except Exception:
                pass
            ref_audio = CUSTOM_VOICE_DIR / voice_entry.get("ref_audio", "my_recording.wav")
            ref_text = voice_entry.get("ref_text", "")
            custom_tts_timeout = max(900, min(3600, 300 + int(len(script) * 0.8)))
            syn_ok, syn_err, _ = _F5_WORKER.synthesize(
                text=script,
                output_audio=audio_path,
                output_srt=srt_path,
                speed=speed_factor,
                ref_audio=ref_audio,
                ref_text=ref_text,
                nfe_step=16,
                timeout=custom_tts_timeout,
                cancel_event=cancel_ev,
            )
            if not syn_ok:
                if "f5_tts" in syn_err or "torch" in syn_err or "No module named" in syn_err:
                    raise RuntimeError(
                        "检测到当前环境尚未安装专属声音克隆扩展 (PyTorch / F5-TTS)！\n"
                        "💡 建议在右侧「管理克隆音色 → 扩展引擎」一键安装，或先使用内置标准音色。"
                    )
                raise RuntimeError(f"专属音色合成失败: {syn_err[-400:]}")
        else:
            _update_render_job(job, stage="tts", stageLabel="1/4 正在合成 AI 语音与时间轴字幕…", progress=18)
            if voice_entry.get("lang") == "en":
                edge_tts_text, edge_restore_pairs = script, []
            else:
                edge_tts_text, edge_restore_pairs = apply_edge_tts_pronunciation(script)
            edge_txt_path = prefix.with_suffix(".edge.txt")
            edge_txt_path.write_text(edge_tts_text, encoding="utf-8")
            tts_cmd = get_edge_tts_cmd() + [
                "--voice", voice_entry["voice_id"],
                "--file", str(edge_txt_path),
                "--rate", rate,
                "--write-media", str(audio_path),
                "--write-subtitles", str(srt_path),
                *_edge_tts_extra_args(),
            ]
            try:
                tts_res = run_tracked_subprocess(tts_cmd, timeout=120, cancel_event=cancel_ev, job_record=job)
                if tts_res.returncode != 0:
                    detail = extract_subprocess_error(tts_res.stderr, tts_res.stdout)
                    raise RuntimeError(f"Edge-TTS 语音合成失败: {detail or '请检查网络连接'}")
            except subprocess.TimeoutExpired:
                raise RuntimeError("Edge-TTS 在线语音合成超时（超过 120 秒），请检查网络连接后重试")
            if edge_restore_pairs and srt_path.exists():
                restored_srt = restore_srt_after_edge_tts(srt_path.read_text(encoding="utf-8"), edge_restore_pairs)
                srt_path.write_text(restored_srt, encoding="utf-8")

        _check_cancel()
        _update_render_job(job, stage="align", stageLabel="2/4 正在执行分镜时间轴硬锚定对齐…", progress=48)

        bilingual_applied = False
        bilingual_warning = ""
        use_ass_file = False
        actual_v_dur = get_video_duration(video_path)
        vw, vh = get_video_resolution(video_path)
        align_res = {}
        req_phases = data.get("phases")
        bilingual_items = []
        mux_audio_path = audio_path
        if srt_path.exists():
            raw_srt = srt_path.read_text(encoding="utf-8")
            cleaned_srt = sanitize_srt(raw_srt)
            srt_path.write_text(cleaned_srt, encoding="utf-8")

            phase_lock = bool(data.get("phaseLock", True))
            if phase_lock and cleaned_srt.strip():
                if not isinstance(req_phases, list) or not req_phases:
                    req_phases = analyze_telemetry_phases(
                        extract_openscreen_beats(video_path),
                        actual_v_dur,
                        video_path=video_path
                    )
                align_res = align_tts_to_phases(
                    audio_path=audio_path,
                    srt_path=srt_path,
                    script=script,
                    phases=req_phases,
                    total_duration=actual_v_dur,
                    keep_wav_path=aligned_wav_path,
                )
                if align_res.get("aligned"):
                    cleaned_srt = srt_path.read_text(encoding="utf-8")
                    if aligned_wav_path.is_file():
                        mux_audio_path = aligned_wav_path

            _check_cancel()
            if bilingual_subs and cleaned_srt.strip():
                _update_render_job(job, stage="translate", stageLabel=f"3/4 正在并发翻译双语字幕 ({target_lang})…", progress=62)
                bilingual_srt, bilingual_items, bi_warn = translate_srt_bilingual(
                    cleaned_srt,
                    target_lang=target_lang,
                    bilingual_order=bilingual_order
                )
                bilingual_warning = bi_warn
                has_any_trans = any(it.get("secondary") for it in bilingual_items)
                if has_any_trans:
                    srt_path.write_text(bilingual_srt, encoding="utf-8")
                    bilingual_applied = True

        _check_cancel()
        actual_a_dur = get_video_duration(mux_audio_path)

        raw_blurs = data.get("privacyBlurs") or []
        blur_zones = []
        if isinstance(raw_blurs, list):
            for bz in raw_blurs:
                try:
                    b_st = max(0.0, float(bz.get("start", 0)))
                    b_ed = max(b_st + 0.1, float(bz.get("end", actual_v_dur)))
                    bx = max(0.0, min(0.98, float(bz.get("x", 0.3))))
                    by = max(0.0, min(0.98, float(bz.get("y", 0.3))))
                    bw = max(0.02, min(1.0 - bx, float(bz.get("w", 0.2))))
                    bh = max(0.02, min(1.0 - by, float(bz.get("h", 0.2))))
                    blur_zones.append({"start": b_st, "end": b_ed, "x": bx, "y": by, "w": bw, "h": bh})
                except Exception:
                    continue

        v_filters = []
        if hold_last_frame and actual_a_dur > actual_v_dur:
            pad_dur = round(actual_a_dur - actual_v_dur + 0.5, 2)
            v_filters.append(f"tpad=stop_mode=clone:stop_duration={pad_dur}")

        even_vw = (vw + (vw % 2)) if vw > 0 else 0
        even_vh = (vh + (vh % 2)) if vh > 0 else 0
        has_odd_dims = bool(vw > 0 and vh > 0 and (vw % 2 == 1 or vh % 2 == 1))

        dock_pad_filter = ""
        pad_h = 0
        if burn_subs and subtitle_dock and even_vw > 0 and even_vh > 0:
            pad_h = compute_dock_height(even_vh, is_bilingual=bilingual_applied)
            dock_pad_filter = f"pad={even_vw}:{even_vh + pad_h}:0:0:color=#0d1117,drawbox=x=0:y={even_vh}:w={even_vw}:h=1:color=white@0.10:t=fill"

        if burn_subs and bilingual_applied and bilingual_items:
            ass_content = build_bilingual_ass(
                bilingual_items,
                font_name=get_subtitle_font(),
                font_size=font_size,
                margin_v=max(14, margin_v - 4),
                dock_mode=subtitle_dock,
                video_w=even_vw if subtitle_dock else 0,
                video_h=even_vh if subtitle_dock else 0,
                dock_h=pad_h if subtitle_dock else 0
            )
            ass_path.write_text(ass_content, encoding="utf-8")
            use_ass_file = True
        elif burn_subs and subtitle_dock and pad_h > 0 and srt_path.exists():
            single_cues = parse_srt_blocks(srt_path.read_text(encoding="utf-8"))
            single_items = [
                {"index": c["index"], "time": c["time"], "primary": c["text"], "secondary": ""}
                for c in single_cues
            ]
            if single_items:
                ass_content = build_bilingual_ass(
                    single_items,
                    font_name=get_subtitle_font(),
                    font_size=font_size,
                    margin_v=0,
                    dock_mode=True,
                    video_w=even_vw,
                    video_h=even_vh,
                    dock_h=pad_h
                )
                ass_path.write_text(ass_content, encoding="utf-8")
                use_ass_file = True

        # 非字幕槽路径下，若视频本身是奇数宽高且触发了重编码（打码/烧录字幕/末尾定格），自动向上补偶像素防止 yuv420p/硬编崩溃
        if has_odd_dims and not dock_pad_filter and (blur_zones or v_filters or (burn_subs and (use_ass_file or srt_path.exists()))):
            v_filters.insert(0, "pad=ceil(iw/2)*2:ceil(ih/2)*2:0:0:color=#0d1117")

        sub_filter_str = ""
        # 使用相对于 OUTPUT_DIR 的纯 ASCII 文件名（如 tutorial_123.ass），配合 cwd=OUTPUT_DIR，
        # 彻底免疫 Windows 盘符冒号 (C:)、反斜杠、单引号及中文用户名路径引发的 libass 滤镜解析报错。
        if burn_subs and use_ass_file and ass_path.exists():
            sub_filter_str = f"subtitles={ass_path.name}"
        elif burn_subs and srt_path.exists():
            sub_font = get_subtitle_font()
            if subtitle_dock and dock_pad_filter:
                dock_fs = round(min(9.8, float(font_size) * 0.92), 1)
                sub_filter_str = (
                    f"subtitles={srt_path.name}:force_style="
                    f"'Fontname={sub_font},FontSize={dock_fs},PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
                    f"BackColour=&H00000000,BorderStyle=1,Outline=0.3,Shadow=0.6,MarginV=8'"
                )
            else:
                sub_filter_str = (
                    f"subtitles={srt_path.name}:force_style="
                    f"'Fontname={sub_font},FontSize={font_size},PrimaryColour=&H00FFFFFF,OutlineColour=&H75000000,"
                    f"BackColour=&H75000000,BorderStyle=3,Outline=2.5,Shadow=0,MarginV={margin_v}'"
                )

        enc_name, enc_args = detect_hw_video_encoder()
        sw_enc_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        video_path_abs = str(video_path.resolve())
        mux_audio_abs = str(Path(mux_audio_path).resolve())
        final_video_abs = str(final_video.resolve())

        def _build_ff_cmd(v_enc_args: list) -> list:
            if blur_zones:
                fc_parts = []
                prev_lbl = "[0:v]"
                if v_filters:
                    fc_parts.append(f"{prev_lbl}{','.join(v_filters)}[vbase]")
                    prev_lbl = "[vbase]"
                for b_i, bz in enumerate(blur_zones):
                    en = f"between(t,{bz['start']:.2f},{bz['end']:.2f})"
                    fc_parts.append(f"{prev_lbl}split[bm{b_i}][bc{b_i}]")
                    fc_parts.append(
                        f"[bc{b_i}]crop=iw*{bz['w']:.4f}:ih*{bz['h']:.4f}:iw*{bz['x']:.4f}:ih*{bz['y']:.4f},gblur=sigma=24[bl{b_i}]"
                    )
                    next_lbl = f"[vb{b_i}]"
                    fc_parts.append(
                        f"[bm{b_i}][bl{b_i}]overlay=W*{bz['x']:.4f}:H*{bz['y']:.4f}:enable='{en}'{next_lbl}"
                    )
                    prev_lbl = next_lbl
                tail_filters = [f for f in (dock_pad_filter, sub_filter_str) if f]
                if tail_filters:
                    fc_parts.append(f"{prev_lbl}{','.join(tail_filters)}[vout]")
                    prev_lbl = "[vout]"
                return [
                    "ffmpeg", "-y",
                    "-i", video_path_abs,
                    "-i", mux_audio_abs,
                    "-filter_complex", ";".join(fc_parts),
                    "-map", prev_lbl,
                    "-map", "1:a:0",
                    *v_enc_args,
                    "-c:a", "aac", "-b:a", "192k", "-af", "apad",
                    "-movflags", "+faststart",
                    "-shortest",
                    final_video_abs
                ]
            local_vf = list(v_filters)
            if dock_pad_filter:
                local_vf.append(dock_pad_filter)
            if sub_filter_str:
                local_vf.append(sub_filter_str)
            combined_vf = ",".join(local_vf)
            if combined_vf:
                return [
                    "ffmpeg", "-y",
                    "-i", video_path_abs,
                    "-i", mux_audio_abs,
                    "-vf", combined_vf,
                    *v_enc_args,
                    "-c:a", "aac", "-b:a", "192k", "-af", "apad",
                    "-movflags", "+faststart",
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-shortest",
                    final_video_abs
                ]
            return [
                "ffmpeg", "-y",
                "-i", video_path_abs,
                "-i", mux_audio_abs,
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k", "-af", "apad",
                "-movflags", "+faststart",
                "-map", "0:v:0", "-map", "1:a:0",
                "-shortest",
                final_video_abs
            ]

        is_stream_copy = (not blur_zones and not v_filters and not dock_pad_filter and not sub_filter_str)
        used_encoder = "copy" if is_stream_copy else enc_name
        _update_render_job(
            job,
            stage="render",
            stageLabel=f"4/4 正在压制最终成片（编码器：{used_encoder}）…",
            progress=76,
            encoder=used_encoder,
        )

        ff_timeout = max(600, min(2400, int(max(actual_v_dur, actual_a_dur) * 3.5)))
        ff_cmd = _build_ff_cmd(enc_args)
        try:
            ff_res = run_tracked_subprocess(
                ff_cmd, timeout=ff_timeout, cancel_event=cancel_ev, job_record=job, cwd=str(OUTPUT_DIR)
            )
            if ff_res.returncode != 0 and not is_stream_copy and enc_name != "libx264":
                # 硬件编码失败自动无感回退 libx264，保障 100% 出片成功率
                used_encoder = "libx264"
                _update_render_job(job, stageLabel="4/4 硬件编码回退为 libx264 渲染中…", encoder=used_encoder)
                ff_res = run_tracked_subprocess(
                    _build_ff_cmd(sw_enc_args), timeout=ff_timeout, cancel_event=cancel_ev, job_record=job, cwd=str(OUTPUT_DIR)
                )
            if ff_res.returncode != 0:
                detail = extract_subprocess_error(ff_res.stderr, ff_res.stdout)
                raise RuntimeError(f"FFmpeg 视频渲染失败: {detail or '请检查视频文件完整性'}")
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"FFmpeg 视频渲染合成超时（超过 {ff_timeout} 秒）")

        phase_metrics = align_res.get("phase_metrics") or []
        check_grid_path = OUTPUT_DIR / f"checkgrid_{ts}.jpg"
        proj_json_path = OUTPUT_DIR / f"project_{ts}.json"
        has_grid_task = bool(phase_metrics)

        proj_snapshot = {
            "runId": ts,
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "videoPath": str(video_path),
            "videoName": video_path.name,
            "finalVideoPath": str(final_video),
            "finalVideoUrl": f"/media?path={urllib.parse.quote(str(final_video))}",
            "audioUrl": f"/media?path={urllib.parse.quote(str(audio_path))}",
            "srtUrl": f"/media?path={urllib.parse.quote(str(srt_path))}",
            "gridUrl": "",
            "script": script,
            "voiceKey": voice_id,
            "rate": rate,
            "burnSubs": burn_subs,
            "bilingualSubs": bilingual_subs,
            "targetLang": target_lang,
            "bilingualOrder": bilingual_order,
            "phases": req_phases if isinstance(req_phases, list) else [],
            "privacyBlurs": blur_zones,
            "phaseMetrics": phase_metrics
        }
        try:
            atomic_write_json(proj_json_path, proj_snapshot)
        except Exception:
            pass

        resp = {
            "success": True,
            "videoUrl": f"/media?path={urllib.parse.quote(str(final_video))}",
            "videoPath": str(final_video.resolve()),
            "videoName": final_video.name,
            "audioUrl": f"/media?path={urllib.parse.quote(str(audio_path))}",
            "srtUrl": f"/media?path={urllib.parse.quote(str(srt_path))}",
            "gridUrl": "",
            "gridPending": has_grid_task,
            "encoder": used_encoder,
            "phaseMetrics": phase_metrics,
            "bilingualApplied": bilingual_applied,
            "bilingualWarning": bilingual_warning,
        }
        _update_render_job(
            job,
            status="done",
            stage="done",
            stageLabel="成片已生成",
            progress=100,
            finishedAt=time.monotonic(),
            result=resp,
            encoder=used_encoder,
        )

        # 后台异步生成巡检九宫格，不阻塞成片立即可播
        if has_grid_task:
            def _bg_grid():
                try:
                    grid_res = generate_sync_check_grid(final_video, phase_metrics, check_grid_path)
                    g_url = f"/media?path={urllib.parse.quote(str(check_grid_path))}" if grid_res.get("generated") else ""
                    with RENDER_JOBS_LOCK:
                        if job.get("result"):
                            job["result"]["gridUrl"] = g_url
                            job["result"]["gridPending"] = False
                    if g_url:
                        proj_snapshot["gridUrl"] = g_url
                        atomic_write_json(proj_json_path, proj_snapshot)
                except Exception:
                    with RENDER_JOBS_LOCK:
                        if job.get("result"):
                            job["result"]["gridPending"] = False
            threading.Thread(target=_bg_grid, name=f"grid-{job['id']}", daemon=True).start()
    except JobCancelledError:
        _update_render_job(
            job,
            status="cancelled",
            stage="cancelled",
            stageLabel="渲染已取消",
            finishedAt=time.monotonic(),
            error="用户已取消渲染",
        )
    except Exception as e:
        _update_render_job(
            job,
            status="error",
            stage="error",
            stageLabel="渲染失败",
            finishedAt=time.monotonic(),
            error=str(e),
        )
    finally:
        if aligned_wav_path and aligned_wav_path.exists():
            aligned_wav_path.unlink(missing_ok=True)
        if edge_txt_path and edge_txt_path.exists():
            edge_txt_path.unlink(missing_ok=True)
        with RENDER_JOBS_LOCK:
            if _ACTIVE_RENDER_JOB_ID == job["id"]:
                _ACTIVE_RENDER_JOB_ID = None
        job["done_event"].set()


def start_render_job(data: dict) -> dict:
    global _ACTIVE_RENDER_JOB_ID
    with RENDER_JOBS_LOCK:
        if _ACTIVE_RENDER_JOB_ID:
            cur = RENDER_JOBS.get(_ACTIVE_RENDER_JOB_ID)
            if cur and cur["status"] == "running":
                raise RuntimeError("当前已有成片正在渲染中，请等待完成或先点击「取消渲染」。")
        job_id = f"job_{uuid.uuid4().hex[:10]}"
        job = {
            "id": job_id,
            "status": "running",
            "stage": "init",
            "stageLabel": "准备渲染任务…",
            "progress": 5,
            "startedAt": time.monotonic(),
            "finishedAt": None,
            "encoder": "",
            "result": None,
            "error": "",
            "cancel_event": threading.Event(),
            "done_event": threading.Event(),
            "active_proc": None,
        }
        RENDER_JOBS[job_id] = job
        RENDER_JOBS.move_to_end(job_id)
        while len(RENDER_JOBS) > 40:
            RENDER_JOBS.popitem(last=False)
        _ACTIVE_RENDER_JOB_ID = job_id

    threading.Thread(
        target=_execute_render_job,
        args=(job, dict(data)),
        name=f"render-{job_id}",
        daemon=True,
    ).start()
    return job

def sanitize_srt(raw_text: str) -> str:
    """保证 SRT 格式纯净：精确递增编号、严谨时间戳、彻底剔除多余数字或空行"""
    import re
    blocks = re.split(r'\n\s*\n', raw_text.strip())
    clean_blocks = []
    idx = 1
    for b in blocks:
        lines = [l.strip() for l in b.splitlines() if l.strip()]
        time_line_idx = -1
        for i, l in enumerate(lines):
            if '-->' in l:
                time_line_idx = i
                break
        if time_line_idx == -1:
            continue
        
        time_line = lines[time_line_idx].replace('.', ',')
        text_lines = []
        for l in lines[time_line_idx + 1:]:
            # 彻底杜绝纯数字序号作为文本输出到画面
            if l.isdigit():
                continue
            text_lines.append(l)
        
        if text_lines:
            clean_blocks.append(f"{idx}\n{time_line}\n" + "\n".join(text_lines))
            idx += 1
            
    return "\n\n".join(clean_blocks) + "\n"

class WorkbenchHandler(SimpleHTTPRequestHandler):
    def _extract_cookie_token(self) -> str:
        raw_cookie = self.headers.get("Cookie") or ""
        for part in raw_cookie.split(";"):
            kv = part.strip().split("=", 1)
            if len(kv) == 2 and kv[0].strip() == "studio_session":
                return kv[1].strip()
        return ""

    def _check_security(self, path: str, query: dict, is_post: bool = False) -> bool:
        # 1. Host 白名单，阻断 DNS Rebinding 攻击
        raw_host = (self.headers.get("Host") or "").strip().lower()
        if raw_host:
            host_only = raw_host.split(":", 1)[0] if not raw_host.startswith("[") else raw_host.split("]", 1)[0] + "]"
            if host_only not in ("127.0.0.1", "localhost", "[::1]"):
                self.send_error(403, "Forbidden Host")
                return False

        # 2. POST 请求校验 Origin（阻断恶意网页跨站表单/fetch 攻击）
        if is_post:
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin:
                ok_origin = (
                    origin in ("http://127.0.0.1", "http://localhost", "http://[::1]")
                    or origin.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:"))
                )
                if not ok_origin:
                    self.send_error(403, "Forbidden Origin")
                    return False

        # 3. 桌面端每会话随机 Token 校验（OPENSCREEN_STUDIO_TOKEN 启用时生效）
        if STUDIO_AUTH_TOKEN:
            cand_hdr = (self.headers.get("X-Studio-Token") or "").strip()
            cand_cookie = self._extract_cookie_token()
            cand_q = (query.get("token", [""])[0] or "").strip()
            valid = any(
                c and hmac.compare_digest(c, STUDIO_AUTH_TOKEN)
                for c in (cand_hdr, cand_cookie, cand_q)
            )
            if not valid:
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": False, "error": "Unauthorized Studio Session"}).encode("utf-8"))
                return False
        return True

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if not self._check_security(path, query, is_post=False):
            return

        if path in ["/", "/index.html"]:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if STUDIO_AUTH_TOKEN:
                self.send_header("Set-Cookie", f"studio_session={STUDIO_AUTH_TOKEN}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(HTML_WORKBENCH.encode("utf-8"))
            return

        if path == "/api/health":
            has_edge = False
            try:
                import edge_tts  # noqa: F401
                has_edge = True
            except Exception:
                has_edge = bool(shutil.which("edge-tts"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({
                "ok": True,
                "version": STUDIO_VERSION,
                "ffmpeg": bool(shutil.which("ffmpeg")),
                "ffprobe": bool(shutil.which("ffprobe")),
                "edgeTts": has_edge,
                "dataDir": str(DATA_DIR),
            }, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/voices":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(get_all_voices(), ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/custom-voices":
            entries = read_custom_voices_raw()
            out = []
            for cv in entries:
                vid = str(cv.get("id") or "")
                ref_name = str(cv.get("ref_audio") or "").strip()
                ref_path = (CUSTOM_VOICE_DIR / ref_name) if ref_name else None
                exists = bool(ref_path and ref_path.is_file())
                dur = get_video_duration(str(ref_path)) if exists else 0.0
                rstate = get_custom_voice_render_state(vid)
                out.append({
                    "id": vid,
                    "name": str(cv.get("name") or ""),
                    "role": str(cv.get("role") or "专属克隆音色"),
                    "tag": str(cv.get("tag") or "F5-TTS · 本地克隆"),
                    "ref_audio": ref_name,
                    "ref_text": str(cv.get("ref_text") or ""),
                    "exists": exists,
                    "duration": round(dur, 1) if dur > 0 else 0.0,
                    "previewReady": rstate["previewReady"],
                    "previewStatus": rstate["previewStatus"],
                    "previewError": rstate["previewError"],
                    "previewUrl": rstate["previewUrl"],
                })
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"voices": out, "customVoiceDir": str(CUSTOM_VOICE_DIR)}, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/llm-config":
            cfg = load_llm_config()
            raw_key = str(cfg.get("apiKey") or "").strip()
            safe_cfg = {
                **cfg,
                "apiKey": "",
                "hasApiKey": bool(raw_key),
                "apiKeyMasked": _mask_api_key(raw_key),
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(safe_cfg, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/preview-voice":
            all_v = get_all_voices(include_unready=True)
            raw_vid = query.get("voice", [all_v[0]["id"]])[0]
            voice_entry = next((v for v in all_v if v["id"] == raw_vid), all_v[0])
            safe_vid = safe_voice_id(voice_entry["id"])
            preview_file = OUTPUT_DIR / f"preview_{safe_vid}.mp3"

            if not is_preview_file_ready(preview_file):
                try:
                    if voice_entry.get("type") == "custom":
                        ok, err_msg, _ = render_custom_voice_preview_sync(voice_entry, gen=0)
                        if not ok:
                            self.send_response(500)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self.end_headers()
                            self.wfile.write(json.dumps({"error": err_msg}, ensure_ascii=False).encode("utf-8"))
                            return
                    else:
                        if voice_entry.get("lang") == "en":
                            text = f"Hi! I'm {voice_entry['name']}, ready to narrate your software tutorial."
                        else:
                            text = f"你好，我是{voice_entry['name']}，很高兴为您带来本期功能教程解说。"
                        tmp_preview = OUTPUT_DIR / f"preview_{safe_vid}_tmp_{os.getpid()}_{uuid.uuid4().hex[:4]}.mp3"
                        cmd = get_edge_tts_cmd() + [
                            "--voice", voice_entry["voice_id"],
                            "--text", text,
                            "--write-media", str(tmp_preview),
                            *_edge_tts_extra_args(),
                        ]
                        proc = subprocess.run(
                            cmd,
                            capture_output=True,
                            text=True,
                            timeout=25,
                            **hidden_subprocess_kwargs(),
                        )
                        if proc.returncode == 0 and is_preview_file_ready(tmp_preview):
                            os.replace(str(tmp_preview), str(preview_file))
                        else:
                            tmp_preview.unlink(missing_ok=True)
                            detail = extract_subprocess_error(proc.stderr, proc.stdout)
                            raise RuntimeError(detail or "生成试听音频失败，请检查网络连接")
                except subprocess.TimeoutExpired:
                    self.send_response(504)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "试听音频合成超时，请检查网络连接"}, ensure_ascii=False).encode("utf-8"))
                    return
                except Exception as e:
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": f"试听合成异常: {str(e)}"}, ensure_ascii=False).encode("utf-8"))
                    return

            if not is_preview_file_ready(preview_file):
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "生成试听音频失败，请检查网络连接或运行依赖"}, ensure_ascii=False).encode("utf-8"))
                return

            mtime_ms = int(preview_file.stat().st_mtime * 1000)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"url": f"/media?path={urllib.parse.quote(str(preview_file))}&v={mtime_ms}"}).encode("utf-8"))
            return

        elif path == "/api/pronunciation":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({
                "custom": load_custom_pronunciation_rules(),
                "builtin": get_builtin_preview_list()
            }, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/jobs":
            job_id = query.get("id", [""])[0]
            with RENDER_JOBS_LOCK:
                job = RENDER_JOBS.get(job_id) if job_id else None
                payload = _serialize_render_job(job) if job else None
            if not payload:
                self.send_response(404)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": "未找到指定渲染任务"}, ensure_ascii=False).encode("utf-8"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "job": payload}, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/beats":
            video_path = query.get("video", [""])[0]
            override_proj = query.get("project", [""])[0]
            handoff_path = query.get("handoff", [""])[0]
            beats = []
            phases = []
            match_info = {}
            total_dur = 0.0
            if video_path and os.path.exists(video_path):
                v_path = Path(video_path)
                total_dur = get_video_duration(v_path)
                if handoff_path and os.path.exists(handoff_path):
                    beats, match_info = extract_beats_from_handoff(Path(handoff_path), v_path)
                if not match_info.get("handoff"):
                    beats, match_info = extract_openscreen_beats_with_info(v_path, override_proj)
                phases = analyze_telemetry_phases(beats, total_dur, video_path=v_path)

            avail_projs = list_available_openscreen_projects()

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({
                "beats": beats,
                "phases": phases,
                "matchedProject": match_info.get("projectName", ""),
                "matchInfo": match_info,
                "availableProjects": avail_projs,
                "duration": total_dur
            }, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/storage-stats":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(compute_studio_storage_stats(), ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/projects":
            projects = []
            if OUTPUT_DIR.exists():
                for pf in sorted(OUTPUT_DIR.glob("project_*.json"), key=os.path.getmtime, reverse=True)[:30]:
                    try:
                        p_data = json.loads(pf.read_text(encoding="utf-8"))
                        p_data["id"] = pf.stem
                        projects.append(p_data)
                    except Exception:
                        continue
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"projects": projects}, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/api/recordings":
            recordings = []
            seen_paths = set()
            # 【V4.0】单次构建缓存工程索引，所有 export-*.mp4 复用同一份索引，复杂度 O(N×M) -> O(N+M)
            project_index = build_openscreen_project_index()

            # 1. 扫描 Downloads 目录中 OpenScreen 导出的带运镜动效成片 (export-*.mp4)
            if DOWNLOADS_DIR.exists():
                for f in sorted(DOWNLOADS_DIR.glob("export-*.mp4"), key=os.path.getmtime, reverse=True):
                    resolved = str(f.resolve())
                    if resolved in seen_paths: continue
                    dur = get_video_duration(f)
                    mins, secs = int(dur // 60), int(dur % 60)
                    dur_text = f"{mins}分{secs}秒" if mins > 0 else f"{secs}秒"
                    size_mb = round(f.stat().st_size / (1024 * 1024), 1)
                    _, _, m_info = find_matching_openscreen_project(f, project_index=project_index)
                    recordings.append({
                        "name": f.name,
                        "path": resolved,
                        "size": f"{size_mb} MB",
                        "createdAt": _format_file_time(f),
                        "source": "OpenScreen 导出成片",
                        "category": "exported",
                        "isExported": True,
                        "duration": dur,
                        "durationText": dur_text,
                        "matchedProject": m_info.get("projectName", ""),
                        "matchConfidence": m_info.get("confidence", "")
                    })
                    seen_paths.add(resolved)

            # 2. 用户上传/导入的
            if UPLOADS_DIR.exists():
                for f in sorted(UPLOADS_DIR.glob("*.*"), key=os.path.getmtime, reverse=True):
                    if f.suffix.lower() in [".mp4", ".mov", ".webm", ".mkv"]:
                        resolved = str(f.resolve())
                        if resolved in seen_paths: continue
                        dur = get_video_duration(f)
                        mins, secs = int(dur // 60), int(dur % 60)
                        dur_text = f"{mins}分{secs}秒" if mins > 0 else f"{secs}秒"
                        size_mb = round(f.stat().st_size / (1024 * 1024), 1)
                        is_exp = f.name.startswith("export-")
                        recordings.append({
                            "name": f.name,
                            "path": resolved,
                            "size": f"{size_mb} MB",
                            "createdAt": _format_file_time(f),
                            "source": "OpenScreen 导出成片" if is_exp else "外部导入视频",
                            "category": "exported" if is_exp else "uploaded",
                            "isExported": is_exp,
                            "duration": dur,
                            "durationText": dur_text
                        })
                        seen_paths.add(resolved)

            # 3. OpenScreen 录屏目录 (动态读取，支持用户更改录屏保存位置)
            live_rec_dir = get_openscreen_recordings_dir()
            if live_rec_dir.exists():
                for f in sorted(live_rec_dir.glob("*.mp4"), key=os.path.getmtime, reverse=True):
                    resolved = str(f.resolve())
                    if resolved in seen_paths: continue
                    dur = get_video_duration(f)
                    mins, secs = int(dur // 60), int(dur % 60)
                    dur_text = f"{mins}分{secs}秒" if mins > 0 else f"{secs}秒"
                    size_mb = round(f.stat().st_size / (1024 * 1024), 1)
                    recordings.append({
                        "name": f.name,
                        "path": resolved,
                        "size": f"{size_mb} MB",
                        "createdAt": _format_file_time(f),
                        "source": "OpenScreen 原始底稿 (无运镜)",
                        "category": "raw",
                        "isExported": False,
                        "duration": dur,
                        "durationText": dur_text
                    })
                    seen_paths.add(resolved)

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(recordings, ensure_ascii=False).encode("utf-8"))
            return

        elif path == "/media":
            media_path = query.get("path", [""])[0]
            if not media_path or not os.path.exists(media_path):
                self.send_error(404, "File Not Found")
                return

            # 安全校验：严防路径穿越读取任意敏感文件（仅允许授权媒体目录与媒体后缀）
            try:
                req_path = Path(media_path).resolve()
                allowed_roots = [
                    DOWNLOADS_DIR.resolve(),
                    UPLOADS_DIR.resolve(),
                    get_openscreen_recordings_dir().resolve(),
                    OUTPUT_DIR.resolve()
                ]
                allowed_exts = {".mp4", ".mov", ".webm", ".mkv", ".mp3", ".wav", ".srt", ".jpg", ".jpeg", ".png"}
                with REGISTERED_MEDIA_LOCK:
                    is_registered = str(req_path) in REGISTERED_MEDIA_FILES
                is_in_allowed_dir = is_registered or any(
                    req_path == r or str(req_path).startswith(str(r) + os.sep)
                    for r in allowed_roots
                )
                if req_path.suffix.lower() not in allowed_exts or not is_in_allowed_dir or not req_path.is_file():
                    self.send_error(403, "Forbidden Media Path")
                    return
                media_path = str(req_path)
            except Exception:
                self.send_error(403, "Invalid Media Path")
                return

            file_size = os.path.getsize(media_path)
            low_p = media_path.lower()
            if low_p.endswith(".mp4"):
                mime = "video/mp4"
            elif low_p.endswith(".mp3"):
                mime = "audio/mpeg"
            elif low_p.endswith((".jpg", ".jpeg")):
                mime = "image/jpeg"
            elif low_p.endswith(".png"):
                mime = "image/png"
            else:
                mime = "text/plain; charset=utf-8"

            # 检查 Range 请求 (HTTP 206 Partial Content 支持，视频流拖拽与断点续传)
            range_header = self.headers.get("Range")
            if range_header and range_header.startswith("bytes="):
                try:
                    ranges = range_header[6:].split("-")
                    start = int(ranges[0]) if ranges[0] else 0
                    end = int(ranges[1]) if len(ranges) > 1 and ranges[1] else file_size - 1
                    end = min(end, file_size - 1)
                    if start < 0 or start > end:
                        start = 0
                    content_length = (end - start) + 1

                    self.send_response(206)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.send_header("Content-Length", str(content_length))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()

                    if self.command != "HEAD":
                        with open(media_path, "rb") as f:
                            f.seek(start)
                            remaining = content_length
                            while remaining > 0:
                                chunk = f.read(min(remaining, 64 * 1024))
                                if not chunk: break
                                try:
                                    self.wfile.write(chunk)
                                except (BrokenPipeError, ConnectionResetError):
                                    break
                                remaining -= len(chunk)
                    return
                except Exception:
                    pass

            # 正常完整响应
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(file_size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

            if self.command != "HEAD":
                with open(media_path, "rb") as f:
                    while chunk := f.read(64 * 1024):
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
            return

        self.send_error(404, "Not Found")

    def do_HEAD(self):
        self.do_GET()

    def _read_json_body(self) -> dict:
        try:
            length = max(0, int(self.headers.get("Content-Length", 0)))
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > MAX_JSON_BODY_BYTES:
            raise ValueError(f"请求体过大（超过 {MAX_JSON_BODY_BYTES // (1024 * 1024)} MB 上限）")
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if not self._check_security(path, query, is_post=True):
            return

        try:
            if path == "/api/upload":
                raw_filename = query.get("filename", ["video.mp4"])[0]
                clean_name = os.path.basename(urllib.parse.unquote(raw_filename)).strip() or "video.mp4"
                ext = Path(clean_name).suffix.lower()
                if ext not in ALLOWED_VIDEO_UPLOAD_EXTS:
                    raise ValueError("仅支持上传 mp4 / mov / webm / mkv 视频文件")
                safe_stem = re.sub(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]", "_", Path(clean_name).stem).strip("._") or "video"
                clean_name = f"{safe_stem[:120]}{ext}"
                target_path = UPLOADS_DIR / clean_name
                tmp_upload = UPLOADS_DIR / f".{clean_name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"

                try:
                    length = max(0, int(self.headers.get("Content-Length", 0)))
                except (TypeError, ValueError):
                    length = 0
                if length <= 0 or length > MAX_UPLOAD_BYTES:
                    raise ValueError("上传视频大小非法或超过 4 GB 上限")

                remaining = length
                written = 0
                try:
                    with open(tmp_upload, "wb") as f:
                        while remaining > 0:
                            chunk = self.rfile.read(min(remaining, 64 * 1024))
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > MAX_UPLOAD_BYTES:
                                raise ValueError("上传视频超过 4 GB 上限")
                            f.write(chunk)
                            remaining -= len(chunk)
                    if written != length:
                        raise RuntimeError("上传被中断，文件不完整")
                    os.replace(str(tmp_upload), str(target_path))
                finally:
                    if tmp_upload.exists():
                        tmp_upload.unlink(missing_ok=True)

                dur = get_video_duration(target_path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "success": True,
                    "path": str(target_path.resolve()),
                    "filename": clean_name,
                    "duration": dur
                }).encode("utf-8"))
                return

            elif path == "/api/storage-cleanup":
                data = self._read_json_body()
                active_vp = str(data.get("activeVideoPath") or "").strip()
                res_clean = cleanup_studio_storage(active_video_path=active_vp)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, **res_clean}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/set-recordings-dir":
                data = self._read_json_body()
                new_dir = str(data.get("dir") or "").strip()
                if new_dir:
                    os.environ["OPENSCREEN_RECORDINGS_DIR"] = new_dir
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "recordingsDir": str(get_openscreen_recordings_dir())}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/shutdown":
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))
                def _delayed_exit():
                    time.sleep(0.05)
                    cleanup_all_subprocesses()
                    os._exit(0)
                threading.Thread(target=_delayed_exit, daemon=True).start()
                return

            elif path == "/api/register-media":
                data = self._read_json_body()
                raw_path = str(data.get("path") or "").strip()
                rp = register_media_file(raw_path)
                if not rp or rp.suffix.lower() not in {".mp4", ".mov", ".webm", ".mkv"}:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"success": False, "error": "视频文件不存在或格式不支持"}, ensure_ascii=False).encode("utf-8"))
                    return
                dur = get_video_duration(rp)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "success": True,
                    "path": str(rp),
                    "name": rp.name,
                    "duration": dur
                }, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/llm-config":
                data = self._read_json_body()
                existing_cfg = load_llm_config()
                incoming_key = str(data.get("apiKey") or "").strip()
                if not incoming_key and not bool(data.get("clearApiKey", False)):
                    data["apiKey"] = str(existing_cfg.get("apiKey") or "").strip()
                data.pop("clearApiKey", None)
                data.pop("hasApiKey", None)
                data.pop("apiKeyMasked", None)
                save_llm_config(data)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True}).encode("utf-8"))
                return

            elif path == "/api/pronunciation":
                data = self._read_json_body()
                saved = save_custom_pronunciation_rules(data.get("rules") or [])
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "custom": saved}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/test-llm":
                data = self._read_json_body()
                if not str(data.get("apiKey") or "").strip():
                    data["apiKey"] = str(load_llm_config().get("apiKey") or "").strip()
                ok, msg = test_llm_connection(data)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": ok, "message": msg}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/custom-voices":
                data = self._read_json_body()
                name = str(data.get("name") or "").strip()[:32]
                role = str(data.get("role") or "专属克隆音色").strip()[:32] or "专属克隆音色"
                tag = str(data.get("tag") or "F5-TTS · 本地克隆").strip()[:32] or "F5-TTS · 本地克隆"
                ref_text = str(data.get("refText") or "").strip()
                filename = str(data.get("filename") or "sample.wav").strip()
                audio_b64 = str(data.get("audioBase64") or "").strip()
                if not name:
                    raise ValueError("请输入音色名称")
                if not ref_text:
                    raise ValueError("请输入参考音频里对应的文字内容")
                if not audio_b64:
                    raise ValueError("请先上传参考音频文件（建议 5~15 秒干净人声）")

                voice_id = f"clone_{uuid.uuid4().hex[:8]}"
                out_name, _, dur = transcode_custom_ref_audio(voice_id, filename, audio_b64, f"{voice_id}.wav")

                new_entry = {
                    "id": voice_id,
                    "name": name,
                    "role": role,
                    "tag": tag,
                    "ref_audio": out_name,
                    "ref_text": ref_text,
                }
                with _CUSTOM_VOICES_LOCK:
                    entries = read_custom_voices_raw()
                    entries.insert(0, new_entry)
                    write_custom_voices_raw(entries)

                engine_ok, engine_err = check_custom_tts_available()
                if engine_ok:
                    rstate = start_custom_voice_preview_job(new_entry, force=True)
                    preview_started = True
                    preview_msg = ""
                else:
                    rstate = get_custom_voice_render_state(voice_id)
                    preview_started = False
                    preview_msg = engine_err

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "success": True,
                    "previewStarted": preview_started,
                    "previewMessage": preview_msg,
                    "voice": {**new_entry, "exists": True, "duration": round(dur, 1), **rstate},
                }, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/custom-voices/update":
                data = self._read_json_body()
                target_id = str(data.get("id") or "").strip()
                name = str(data.get("name") or "").strip()[:32]
                role = str(data.get("role") or "专属克隆音色").strip()[:32] or "专属克隆音色"
                ref_text = str(data.get("refText") or "").strip()
                filename = str(data.get("filename") or "sample.wav").strip()
                audio_b64 = str(data.get("audioBase64") or "").strip()
                if not target_id:
                    raise ValueError("缺少音色 id")
                if not name:
                    raise ValueError("请输入音色名称")
                if not ref_text:
                    raise ValueError("请输入参考音频里对应的文字内容")

                # 先在锁外完成耗时音频转码，避免阻塞其他读/写操作
                transcoded_ref = None
                transcoded_dur = 0.0
                if audio_b64:
                    safe_vid = safe_voice_id(target_id)
                    transcoded_ref, _, transcoded_dur = transcode_custom_ref_audio(
                        target_id, filename, audio_b64, f"{safe_vid}_{uuid.uuid4().hex[:6]}.wav"
                    )

                with _CUSTOM_VOICES_LOCK:
                    entries = read_custom_voices_raw()
                    idx = next((i for i, cv in enumerate(entries) if str(cv.get("id") or "") == target_id), -1)
                    if idx < 0:
                        if transcoded_ref:
                            remove_unshared_ref_audio(transcoded_ref, entries)
                        raise ValueError("未找到指定克隆音色")

                    old_entry = entries[idx]
                    old_ref_name = str(old_entry.get("ref_audio") or "").strip()
                    tag = str(data.get("tag") or old_entry.get("tag") or "F5-TTS · 本地克隆").strip()[:32] or "F5-TTS · 本地克隆"
                    audio_replaced = bool(transcoded_ref)
                    new_ref_name = transcoded_ref if audio_replaced else old_ref_name
                    if audio_replaced:
                        dur = transcoded_dur
                    else:
                        old_ref_path = (CUSTOM_VOICE_DIR / old_ref_name) if old_ref_name else None
                        dur = get_video_duration(str(old_ref_path)) if (old_ref_path and old_ref_path.is_file()) else 0.0

                    updated_entry = {
                        **old_entry,
                        "id": target_id,
                        "name": name,
                        "role": role,
                        "tag": tag,
                        "ref_audio": new_ref_name,
                        "ref_text": ref_text,
                    }
                    entries[idx] = updated_entry
                    write_custom_voices_raw(entries)
                    if audio_replaced and old_ref_name and old_ref_name != new_ref_name:
                        remove_unshared_ref_audio(old_ref_name, entries)

                needs_rerender = (
                    name != str(old_entry.get("name") or "")
                    or ref_text != str(old_entry.get("ref_text") or "")
                    or audio_replaced
                )
                preview_started = False
                preview_msg = ""
                if needs_rerender or not is_preview_file_ready(get_custom_preview_path(target_id)):
                    cancel_custom_voice_preview_job(target_id)
                    remove_preview_files(target_id)
                    engine_ok, engine_err = check_custom_tts_available()
                    if engine_ok:
                        rstate = start_custom_voice_preview_job(updated_entry, force=True)
                        preview_started = True
                    else:
                        rstate = get_custom_voice_render_state(target_id)
                        preview_msg = engine_err
                else:
                    rstate = get_custom_voice_render_state(target_id)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "success": True,
                    "needsRerender": needs_rerender,
                    "previewStarted": preview_started,
                    "previewMessage": preview_msg,
                    "voice": {
                        **updated_entry,
                        "exists": bool(new_ref_name and (CUSTOM_VOICE_DIR / new_ref_name).is_file()),
                        "duration": round(dur, 1) if dur > 0 else 0.0,
                        **rstate,
                    },
                }, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/custom-voices/render-preview":
                data = self._read_json_body()
                target_id = str(data.get("id") or "").strip()
                force = bool(data.get("force", True))
                if not target_id:
                    raise ValueError("缺少音色 id")
                entries = read_custom_voices_raw()
                entry = next((cv for cv in entries if str(cv.get("id") or "") == target_id), None)
                if not entry:
                    raise ValueError("未找到指定克隆音色")
                engine_ok, engine_err = check_custom_tts_available()
                if not engine_ok:
                    raise RuntimeError(engine_err)
                ref_name = str(entry.get("ref_audio") or "").strip()
                if not ref_name or not (CUSTOM_VOICE_DIR / ref_name).is_file():
                    raise RuntimeError("参考音频文件缺失，请先点击「编辑」重新上传参考音频。")
                if force:
                    remove_preview_files(target_id)
                rstate = start_custom_voice_preview_job(entry, force=force)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, **rstate}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/custom-voices/delete":
                data = self._read_json_body()
                target_id = str(data.get("id") or "").strip()
                if not target_id:
                    raise ValueError("缺少音色 id")
                with _CUSTOM_VOICES_LOCK:
                    entries = read_custom_voices_raw()
                    kept = []
                    removed = None
                    for cv in entries:
                        if str(cv.get("id") or "") == target_id and removed is None:
                            removed = cv
                        else:
                            kept.append(cv)
                    if not removed:
                        raise ValueError("未找到指定克隆音色")
                    cancel_custom_voice_preview_job(target_id)
                    write_custom_voices_raw(kept)
                    remove_unshared_ref_audio(removed.get("ref_audio"), kept)
                    remove_preview_files(target_id)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/ai-adapt-script":
                data = self._read_json_body()
                text = str(data.get("text") or "")
                duration = safe_duration(data.get("duration"), 42.5)
                raw_vpath = str(data.get("videoPath") or "").strip()
                video_path = Path(raw_vpath) if raw_vpath else None
                req_phases = data.get("phases") if isinstance(data.get("phases"), list) else None
                rate_pct = int(data.get("ratePercent") or 0)
                voice_lang = str(data.get("voiceLang") or "zh").strip()

                res = adapt_script_to_duration(
                    text,
                    duration,
                    video_path,
                    phases=req_phases,
                    rate_pct=rate_pct,
                    voice_lang=voice_lang
                )

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "success": True,
                    "script": res.get("script", ""),
                    "source": res.get("source", "rule"),
                    "visionUsed": bool(res.get("vision_used", False)),
                    "phases": res.get("phases", []),
                    "paragraphs": res.get("paragraphs", []),
                    "message": res.get("message", "")
                }, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/ai-script":
                data = self._read_json_body()
                raw_vpath = str(data.get("videoPath") or "").strip()
                video_path = Path(raw_vpath) if raw_vpath else None
                duration = safe_duration(data.get("duration"), 42.5)
                topic = str(data.get("topic") or "新建工单与服务派发流程")

                script = generate_script(video_path, duration, topic)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "script": script}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/ai-compress":
                data = self._read_json_body()
                text = str(data.get("text") or "")
                duration = safe_duration(data.get("duration"), 42.5)

                compressed = compress_script_to_duration(text, duration)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "compressed": compressed}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/ai-trim":
                data = self._read_json_body()
                text = str(data.get("text") or "")
                duration = safe_duration(data.get("duration"), 42.5)
                target_chars = int(duration * CHARS_PER_SECOND)
                trimmed = compress_text_to_target(text, target_chars)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "script": trimmed}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/jobs/cancel":
                data = self._read_json_body()
                job_id = str(data.get("id") or "").strip()
                with RENDER_JOBS_LOCK:
                    job = RENDER_JOBS.get(job_id) if job_id else None
                if not job:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"success": False, "error": "未找到指定渲染任务"}, ensure_ascii=False).encode("utf-8"))
                    return
                job["cancel_event"].set()
                active_p = job.get("active_proc")
                if active_p:
                    terminate_process_tree(active_p)
                if job.get("stage") == "tts" and job.get("voice_type") == "custom":
                    _F5_WORKER.stop()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True}, ensure_ascii=False).encode("utf-8"))
                return

            elif path == "/api/generate":
                data = self._read_json_body()
                raw_vpath = str(data.get("videoPath") or "").strip()
                if not raw_vpath or not os.path.exists(raw_vpath):
                    raise ValueError("未找到指定的源录屏视频文件，请重新选择视频")
                if not str(data.get("script") or "").strip():
                    raise ValueError("解说词台词不能为空")

                job = start_render_job(data)
                if bool(data.get("asyncMode", False)):
                    self.send_response(202)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "success": True,
                        "async": True,
                        "jobId": job["id"],
                    }, ensure_ascii=False).encode("utf-8"))
                    return

                # 兼容非异步客户端（如脚本/外部调用）：等待同一个任务执行完并返回原格式
                job["done_event"].wait()
                if job["status"] == "done" and job.get("result"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps(job["result"], ensure_ascii=False).encode("utf-8"))
                    return
                raise RuntimeError(job.get("error") or "渲染未完成")
            else:
                self.send_error(404, "Endpoint Not Found")
        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"success": False, "error": str(e), "message": str(e)}, ensure_ascii=False).encode("utf-8"))


class StudioHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    target_port = PORT
    no_browser = os.environ.get("OPENSCREEN_STUDIO_NO_BROWSER") == "1"
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--port" and i + 1 < len(argv):
            target_port = int(argv[i + 1])
            i += 2
            continue
        if a.startswith("--port="):
            target_port = int(a.split("=", 1)[1])
        elif a == "--no-browser":
            no_browser = True
        elif a in ("--data-dir", "--ffmpeg-dir") and i + 1 < len(argv):
            i += 2
            continue
        elif a.isdigit():
            target_port = int(a)
        i += 1

    server = None
    actual_port = target_port

    if target_port == 0:
        server = StudioHTTPServer(("127.0.0.1", 0), WorkbenchHandler)
        actual_port = server.server_address[1]
    else:
        for p in range(target_port, target_port + 20):
            try:
                server = StudioHTTPServer(("127.0.0.1", p), WorkbenchHandler)
                actual_port = p
                break
            except OSError:
                continue

    if not server:
        print(f"❌ 错误: 端口 {target_port}~{target_port+19} 均被占用，请指定其他可用端口。", flush=True)
        sys.exit(1)

    def _graceful_exit(_signum, _frame):
        cleanup_all_subprocesses()
        os._exit(0)

    for sig_name in ("SIGTERM", "SIGINT"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _graceful_exit)
            except Exception:
                pass

    url = f"http://127.0.0.1:{actual_port}"
    print(f"STUDIO_READY {url}", flush=True)
    print(f"\n=======================================================", flush=True)
    print(f"🎬 OpenScreen Studio {STUDIO_VERSION} · 软件教程自动化工作台已启动!", flush=True)
    print(f"👉 访问地址: {url}", flush=True)
    print(f"📁 数据目录: {DATA_DIR}", flush=True)
    print(f"=======================================================\n", flush=True)

    if not no_browser:
        import webbrowser
        def _open_browser():
            time.sleep(1.0)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open_browser, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n工作台已停止。", flush=True)
    finally:
        cleanup_all_subprocesses()

if __name__ == "__main__":
    main()
