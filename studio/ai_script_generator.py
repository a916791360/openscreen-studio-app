#!/usr/bin/env python3
# Copyright (c) 2026 杨冉 (https://github.com/a916791360)
# SPDX-License-Identifier: MIT
"""
AI 视频教程解说词智能生成与时长自适应引擎
Copyright (c) 2026 杨冉 (https://github.com/a916791360)
SPDX-License-Identifier: MIT
核心哲学：
  1. 真实操作由用户主导：绝不脱离用户操作要点胡编乱造菜单或步骤
  2. 严卡时间轴预算：根据视频物理秒数，智能执行双向拟合（短文本扩写润色 / 长文本脱水压缩）
  3. 支持真正的大模型 (LLM) 深度润色与自定义提示词（支持 DeepSeek / OpenAI / 智谱 / 硅基流动等）
  4. 保障音画严丝合缝：配音念完时画面刚好播完，杜绝视频截断或发呆
"""

import array
import base64
import concurrent.futures
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections import OrderedDict
from pathlib import Path
from subproc_utils import hidden_subprocess_kwargs

# 中文自然朗读语速（字/秒，包含字间停顿，以 Edge-TTS 神经网络男/女声为实测基准）
CHARS_PER_SECOND = 4.3
# 英文自然朗读语速（词/秒，约 145 WPM）
WORDS_PER_SECOND = 2.4

def get_openscreen_base_dirs() -> list:
    """【V4.0 跨平台】枚举当前操作系统下所有可能的 OpenScreen / OpenScreen Studio 应用数据根目录"""
    cands = []
    for env_name in ("OPENSCREEN_USER_DATA_DIR", "OPENSCREEN_DIR"):
        env_dir = os.environ.get(env_name, "").strip()
        if env_dir:
            cands.append(Path(env_dir))
    studio_data_env = os.environ.get("OPENSCREEN_STUDIO_DATA_DIR", "").strip()
    if studio_data_env:
        cands.append(Path(studio_data_env).parent)
    if sys.platform == "win32":
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            val = os.environ.get(env_key)
            if val:
                cands.append(Path(val) / "openscreen")
                cands.append(Path(val) / "OpenScreen")
                cands.append(Path(val) / "OpenScreen Studio")
        cands.append(Path.home() / "AppData/Roaming/openscreen")
        cands.append(Path.home() / "AppData/Roaming/OpenScreen")
        cands.append(Path.home() / "AppData/Roaming/OpenScreen Studio")
        cands.append(Path.home() / "AppData/Local/openscreen")
    elif sys.platform == "darwin":
        cands.append(Path.home() / "Library/Application Support/openscreen")
        cands.append(Path.home() / "Library/Application Support/OpenScreen")
        cands.append(Path.home() / "Library/Application Support/OpenScreen Studio")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            cands.append(Path(xdg) / "openscreen")
            cands.append(Path(xdg) / "OpenScreen")
            cands.append(Path(xdg) / "OpenScreen Studio")
        cands.append(Path.home() / ".config/openscreen")
        cands.append(Path.home() / ".config/OpenScreen")
        cands.append(Path.home() / ".config/OpenScreen Studio")
    # 去重（忽略大小写重复）
    seen = set()
    result = []
    for p in cands:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            result.append(p)
    return result

def get_openscreen_recordings_dir() -> Path:
    """【V4.0 跨平台】优先使用 Electron 同步传入的自定义录屏目录，其次回退默认 recordings 目录"""
    env_rec = os.environ.get("OPENSCREEN_RECORDINGS_DIR", "").strip()
    if env_rec:
        ep = Path(env_rec)
        if ep.exists():
            return ep
    bases = get_openscreen_base_dirs()
    for b in bases:
        rec = b / "recordings"
        if rec.exists():
            return rec
    return Path(env_rec) if env_rec else ((bases[0] / "recordings") if bases else (Path.home() / "openscreen/recordings"))

def get_openscreen_project_dirs() -> list:
    """
    【V3.3 跨平台 & 新旧 OpenScreen 目录兼容】
    新版 OpenScreen 将 .openscreen 工程文件存放在 projects/，录屏 MP4 与 .cursor.json 存放在 recordings/；
    旧版则全部平铺在 recordings/。此处同时返回存在的 projects/、recordings/ 与根目录！
    """
    dirs = []
    seen = set()
    for base in get_openscreen_base_dirs():
        for sub in (base / "projects", base / "recordings", base):
            if sub.exists() and sub.is_dir():
                try:
                    rk = str(sub.resolve()).lower()
                except Exception:
                    rk = str(sub).lower()
                if rk not in seen:
                    seen.add(rk)
                    dirs.append(sub)
    return dirs

OPENSCREEN_RECORDINGS_DIR = get_openscreen_recordings_dir()
DATA_DIR = Path(os.environ.get("OPENSCREEN_STUDIO_DATA_DIR") or Path(__file__).resolve().parent)
DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR = DATA_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA_DIR / "llm_config.json"

_ATOMIC_IO_LOCK = threading.Lock()
_DURATION_CACHE_LOCK = threading.Lock()
_DURATION_CACHE = OrderedDict()
_PROJECT_CACHE_LOCK = threading.Lock()
_PROJECT_FILE_CACHE = OrderedDict()
_SCENE_CACHE_LOCK = threading.Lock()
_SCENE_CUTS_CACHE = OrderedDict()
_SCENE_CACHE_FILE = CACHE_DIR / "scene_cuts_cache.json"
_SCENE_DISK_LOADED = False
_BILINGUAL_CACHE_LOCK = threading.Lock()
_BILINGUAL_MEM_CACHE = None
_BILINGUAL_CACHE_FILE = CACHE_DIR / "bilingual_cache.json"
_HTTP_POOL_LOCAL = threading.local()

def _lru_get(cache: OrderedDict, lock: threading.Lock, key):
    with lock:
        if key in cache:
            cache.move_to_end(key)
            return True, cache[key]
    return False, None

def _lru_set(cache: OrderedDict, lock: threading.Lock, key, value, max_size: int = 1024):
    with lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)

def _file_sig(p: Path):
    try:
        st = p.stat()
        return (str(p.resolve()), st.st_mtime_ns, st.st_size)
    except Exception:
        return None

def atomic_write_json(path: Path, data) -> None:
    """线程安全原子写 JSON（同目录临时文件 + fsync + os.replace，彻底杜绝半截损坏文件）"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _ATOMIC_IO_LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            os.replace(str(tmp), str(target))
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

def safe_duration(val, default: float = 42.5) -> float:
    """安全解析视频时长，防御 None / NaN / Inf / 非法字符串"""
    try:
        d = float(val)
        return d if math.isfinite(d) and d > 0 else default
    except (TypeError, ValueError):
        return default

def normalize_api_url(url: str) -> str:
    """自动纠正/补齐 standard OpenAI 兼容接口地址"""
    u = str(url or "").strip().rstrip('/')
    if not u:
        return "https://api.deepseek.com/v1/chat/completions"
    if not u.endswith('/chat/completions'):
        if u.endswith('/v1') or u.endswith('/v4'):
            u = f"{u}/chat/completions"
        else:
            u = f"{u}/v1/chat/completions"
    return u

def load_llm_config() -> dict:
    default_cfg = {
        "provider": "deepseek",
        "apiUrl": "https://api.deepseek.com/v1",
        "apiKey": "",
        "model": "deepseek-chat",
        "systemPrompt": "你是一名资深的软件教程解说导演。请根据用户提供的系统真实操作记录，将其润色为一段口语自然、清晰易懂、节奏舒适的教程旁白解说词。",
        "stylePrompt": "要求：\n1. 语言风格：口语自然、清晰易懂、像同事在身边指引讲解，杜绝机械播音腔与大而无当的公文套话；\n2. 事实边界：100% 严格依照用户给定的真实操作，绝不脑补或虚构未提及的菜单与功能；\n3. 步骤结构：开场简短引入 -> 步骤自然衔接 -> 操作结果收尾；\n4. 节奏把控：紧扣视频时间节奏，按自然口语流畅表达，无需机械计算字数。"
    }
    if CONFIG_FILE.exists():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            default_cfg.update(saved)
        except Exception:
            pass
    return default_cfg

def save_llm_config(cfg: dict):
    atomic_write_json(CONFIG_FILE, cfg)

def test_llm_connection(api_config: dict) -> tuple:
    """测试大模型 API 连通性"""
    if not isinstance(api_config, dict):
        api_config = {}
    raw_url = str(api_config.get("apiUrl") or "https://api.deepseek.com/v1")
    api_url = normalize_api_url(raw_url)
    api_key = str(api_config.get("apiKey") or "").strip()
    model = str(api_config.get("model") or "deepseek-chat").strip() or "deepseek-chat"

    if not api_key:
        return False, "请先填入有效的 API Key！"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept": "application/json"
    }

    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": "请回复四个字：连接成功"}
        ],
        "max_tokens": 250
    }

    try:
        req = urllib.request.Request(api_url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))
            choices = res_data.get("choices") if isinstance(res_data, dict) else None
            if not choices or not isinstance(choices, list) or not isinstance(choices[0], dict):
                return False, "接口返回格式异常：缺少有效的 choices 字段"
            msg = choices[0].get("message") or {}
            if not isinstance(msg, dict):
                msg = {}
            reply = str(msg.get("content") or "").strip()
            reasoning = str(msg.get("reasoning_content") or "").strip()
            if not reply and reasoning:
                reply = "连接成功 (推理就绪)"
            elif not reply:
                reply = "连接成功"
            return True, f"测试成功！模型已正常就绪并响应：{reply}"
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        return False, f"HTTP {e.code} 错误: {err_body[:200]}"
    except urllib.error.URLError as e:
        return False, f"网络连接失败: 无法连接至 {api_url} ({e.reason})"
    except Exception as e:
        return False, f"连接异常: {str(e)}"

def call_llm_api(
    prompt: str,
    system_prompt: str,
    api_config: dict,
    max_tokens: int = 2048,
    timeout: int = 40,
    temperature: float = 0.4,
    images_b64: list = None
) -> tuple:
    """调用用户配置的大模型 API (兼容 OpenAI / DeepSeek / 智谱 GLM 等标准接口，V3.6 支持多模态 Vision 图像输入)"""
    if not isinstance(api_config, dict):
        api_config = {}
    raw_url = str(api_config.get("apiUrl") or "https://api.deepseek.com/v1")
    api_url = normalize_api_url(raw_url)
    api_key = str(api_config.get("apiKey") or "").strip()
    model = str(api_config.get("model") or "deepseek-chat").strip() or "deepseek-chat"

    if not api_key:
        return None, "未配置 API Key"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept": "application/json"
    }

    if images_b64:
        user_content = [{"type": "text", "text": prompt}]
        for b64 in images_b64:
            if b64:
                user_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "auto"}
                })
    else:
        user_content = prompt

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ],
        "temperature": temperature,
        "max_tokens": max_tokens
    }

    body_bytes = json.dumps(payload).encode("utf-8")
    has_proxy = bool(urllib.request.getproxies())
    parsed_url = urllib.parse.urlparse(api_url)
    max_attempts = 3

    def _post_once() -> tuple:
        # 直连场景复用线程级 HTTPS Keep-Alive 连接池，免去每批次重复 TLS 握手；存在代理时回退 urllib 保持 100% 兼容
        if not has_proxy and parsed_url.scheme in ("http", "https") and parsed_url.hostname:
            pool = getattr(_HTTP_POOL_LOCAL, "conns", None)
            if pool is None:
                pool = {}
                _HTTP_POOL_LOCAL.conns = pool
            conn_key = (parsed_url.scheme, parsed_url.hostname, parsed_url.port)
            req_path = parsed_url.path or "/"
            if parsed_url.query:
                req_path += "?" + parsed_url.query
            req_headers = {**headers, "Connection": "keep-alive", "Content-Length": str(len(body_bytes))}
            for reuse_try in range(2):
                conn = pool.get(conn_key)
                if conn is None:
                    if parsed_url.scheme == "https":
                        conn = http.client.HTTPSConnection(
                            parsed_url.hostname, parsed_url.port, timeout=timeout, context=ssl.create_default_context()
                        )
                    else:
                        conn = http.client.HTTPConnection(parsed_url.hostname, parsed_url.port, timeout=timeout)
                    pool[conn_key] = conn
                else:
                    conn.timeout = timeout
                try:
                    conn.request("POST", req_path, body=body_bytes, headers=req_headers)
                    resp = conn.getresponse()
                    raw_resp = resp.read()
                    status = resp.status
                    retry_after = resp.getheader("Retry-After")
                    if resp.will_close:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        pool.pop(conn_key, None)
                    return status, raw_resp, retry_after
                except (http.client.RemoteDisconnected, http.client.CannotSendRequest, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError):
                    try:
                        conn.close()
                    except Exception:
                        pass
                    pool.pop(conn_key, None)
                    if reuse_try == 0:
                        continue
                    raise
        req = urllib.request.Request(api_url, data=body_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read(), resp.headers.get("Retry-After")
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers.get("Retry-After") if e.headers else None

    last_error = "调用失败"
    for attempt in range(max_attempts):
        try:
            status, raw_resp, retry_after = _post_once()
            if status in (429, 500, 502, 503, 504):
                err_body = raw_resp.decode("utf-8", errors="ignore")
                last_error = f"HTTP {status}: {err_body[:200]}"
                if attempt + 1 < max_attempts:
                    wait_s = 0.8 * (2 ** attempt)
                    if retry_after:
                        try:
                            wait_s = min(5.0, max(0.5, float(retry_after)))
                        except Exception:
                            pass
                    time.sleep(min(5.0, wait_s))
                    continue
                return None, last_error
            if status >= 400:
                err_body = raw_resp.decode("utf-8", errors="ignore")
                return None, f"HTTP {status}: {err_body[:200]}"

            res_data = json.loads(raw_resp.decode("utf-8"))
            choices = res_data.get("choices") if isinstance(res_data, dict) else None
            if not choices or not isinstance(choices, list) or not isinstance(choices[0], dict):
                return None, "接口未返回有效 choices 数据"
            msg = choices[0].get("message") or {}
            if not isinstance(msg, dict):
                msg = {}
            content = str(msg.get("content") or "").strip()
            reasoning = str(msg.get("reasoning_content") or "").strip()
            finish_reason = str(choices[0].get("finish_reason") or "")

            if not content:
                if finish_reason == "length":
                    return None, "模型深度思考消耗过多 Token 导致正文截断，已自动切换为安全规则"
                if reasoning:
                    return None, "模型仅输出了思考过程但未生成正文"
                return None, "模型返回了空内容"

            return content, ""
        except urllib.error.URLError as e:
            last_error = f"网络连接失败: {e.reason}"
            if attempt + 1 < max_attempts:
                time.sleep(0.8 * (2 ** attempt))
                continue
            return None, last_error
        except (TimeoutError, ConnectionError, OSError) as e:
            last_error = f"网络连接异常: {str(e)}"
            if attempt + 1 < max_attempts:
                time.sleep(0.8 * (2 ** attempt))
                continue
            return None, last_error
        except Exception as e:
            return None, f"调用异常: {str(e)}"
    return None, last_error

def clean_llm_script_output(text: str) -> list:
    """清理大模型可能输出的开场废话、Markdown 代码块/标题或分段前缀"""
    cleaned_raw = clean_script_text(str(text or ""))
    lines = [line.strip() for line in cleaned_raw.split("\n") if line.strip()]
    filtered_lines = []
    for l in lines:
        if re.match(r"^```", l):
            continue
        if re.search(r"^(好的，)?(以下是|为您生成|为您润色|为您准备|改写后的).*?[：:]\s*$", l):
            continue
        filtered_lines.append(l)

    cleaned_paras = []
    for l in filtered_lines:
        t = re.sub(r"^#+\s*", "", l)
        t = re.sub(r"\*\*|\*", "", t).strip()
        # 过滤纯标题行，如 "第一段 · 开场说明" 或 "分镜 1: 开场"
        if re.match(r"^(第[一二三四五六七八九十\d]+[段幕部分]|分镜\s*\d+|步骤\s*\d+|[Pp]hase\s*\d+)[\s·:：、.-]*([\u4e00-\u9fa5\w\s]{0,15})[：:]?$", t):
            continue
        # 去除行首的段落标记，如 "第一段：大家好..." -> "大家好..."
        t = re.sub(r"^(第[一二三四五六七八九十\d]+[段幕部分]|分镜\s*\d+|步骤\s*\d+|[Pp]hase\s*\d+)[\s·:：、.-]*", "", t).strip()
        # 去除行首序号，如 "1. " 或 "1、"
        t = re.sub(r"^\d+[\.、\s]+", "", t).strip()
        if t:
            cleaned_paras.append(t)
    return cleaned_paras

def smart_offline_distribute(text: str, num_phases: int = 4) -> list:
    """
    离线分镜自适应分布算法：
    将用户原本的操作文本，按真实语义句子和标点符号自然划分为 num_phases 段，
    绝不无中生有添加假菜单、假动作或机械套话（杜绝“随后仔细核对并...”等机械模板）。
    """
    num_phases = max(1, int(num_phases or 1))
    clean = str(text or "").strip()
    if not clean:
        return ["操作开始。"] * num_phases

    # 按自然标点与换行切分
    raw_clauses = [c.strip() for c in re.split(r"([。！？\n；;]+)", clean) if c.strip()]
    merged_sents = []
    i = 0
    while i < len(raw_clauses):
        c = raw_clauses[i]
        if i + 1 < len(raw_clauses) and re.match(r"^[。！？\n；;]+$", raw_clauses[i+1]):
            merged_sents.append(c + raw_clauses[i+1].strip())
            i += 2
        else:
            merged_sents.append(c)
            i += 1

    # 如果整句少于分镜数，仅在逗号处且累计字数达标时拆分子句
    if len(merged_sents) < num_phases:
        expanded = []
        for s in merged_sents:
            parts = [p.strip() for p in re.split(r"([，,])", s) if p.strip()]
            cur = ""
            for p in parts:
                cur += p
                if p in ["，", ","] and len(cur) >= 10:
                    expanded.append(cur)
                    cur = ""
            if cur:
                if expanded and len(cur) < 6:
                    expanded[-1] += cur
                else:
                    expanded.append(cur)
        if len(expanded) >= len(merged_sents):
            merged_sents = expanded

    # 规范化每个单元：去除首尾各种标点
    norm_units = []
    for s in merged_sents:
        t = re.sub(r"^[，,；;、\s]+", "", s)
        t = re.sub(r"[，,；;、\s。！？]+$", "", t).strip()
        if t:
            norm_units.append(t)

    if not norm_units:
        norm_units = [clean]

    # 当单元数仍少于分镜数时，按长度对最长单元进行自然拆半，严禁注入假套话
    while len(norm_units) < num_phases:
        longest_idx = max(range(len(norm_units)), key=lambda idx: len(norm_units[idx]))
        target = norm_units[longest_idx]
        if len(target) < 4:
            break
        # 优先在中间附近的逗号/顿号/空格处切分，否则取中点
        mid = len(target) // 2
        split_pos = mid
        for offset in range(min(6, mid)):
            for candidate in (mid + offset, mid - offset):
                if 1 < candidate < len(target) - 1 and target[candidate] in "，,、 ":
                    split_pos = candidate + 1
                    break
            else:
                continue
            break
        left = re.sub(r"[，,；;、\s]+$", "", target[:split_pos]).strip()
        right = re.sub(r"^[，,；;、\s]+", "", target[split_pos:]).strip()
        if left and right:
            norm_units[longest_idx:longest_idx + 1] = [left, right]
        else:
            break

    # 放入桶
    buckets = [[] for _ in range(num_phases)]
    if len(norm_units) <= num_phases:
        for idx, u in enumerate(norm_units):
            buckets[min(idx, num_phases - 1)].append(u)
        for idx in range(num_phases):
            if not buckets[idx]:
                buckets[idx].append(norm_units[-1])
    else:
        step_chunk = len(norm_units) / num_phases
        for i, u in enumerate(norm_units):
            b_idx = min(num_phases - 1, int(i / step_chunk))
            buckets[b_idx].append(u)

    result = []
    for b in buckets:
        p_text = "，".join(b).strip()
        p_text = re.sub(r"^[，,；;、\s]+", "", p_text)
        p_text = re.sub(r"[，,；;、\s]+$", "", p_text)
        if p_text and not re.search(r"[。！？]$", p_text):
            p_text += "。"
        result.append(p_text or (clean if clean.endswith("。") else clean + "。"))

    return result

def _count_spoken_units(text: str, voice_lang: str = "zh") -> int:
    """统计朗读计量单位：英文按单词数，中文按去空白字数"""
    s = str(text or "").strip()
    if not s:
        return 0
    if voice_lang == "en":
        return len(re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", s))
    return len(re.sub(r"\s+", "", s))


def extract_phase_contact_sheets(
    video_path: Path,
    phases: list,
    batch_size: int = 6,
    total_duration: float = 0.0
) -> list:
    """
    【V3.6 视觉看图逐镜抽帧引擎】
    按每个分镜时间窗提取代表画面帧，拼成带清晰 P1 [0.0s-12.5s] 编号角标的缩略网格图（JPEG Base64）。
    每张网格图承载最多 batch_size (默认 6) 个分镜，兼顾多模态识图清晰度 (640x360/镜) 与 Token/耗时开销。
    返回: [{"phases": [...], "sheet_b64": str|None}, ...]
    """
    if not phases:
        return []
    batches = [phases[i:i + batch_size] for i in range(0, len(phases), batch_size)]
    vp = Path(video_path) if video_path else None
    if not vp or not vp.exists() or not shutil.which("ffmpeg"):
        return [{"phases": b, "sheet_b64": None} for b in batches]

    dur = max(1.0, safe_duration(total_duration, get_file_duration(vp) or 60.0))
    tmp_dir = Path(tempfile.mkdtemp(prefix="openscreen_vision_"))
    results = []
    try:
        # 并发抽取所有分镜关键帧（避免 30 镜串行拉起 30 次 FFmpeg）
        frame_map = {}

        def _grab_phase_frame(p):
            p_idx = int(p.get("index", 1))
            st = max(0.0, float(p.get("start", 0.0)))
            ed = max(st + 0.5, float(p.get("end", st + 3.0)))
            p_dur = ed - st
            sample_t = min(max(0.2, st + min(1.8, p_dur * 0.42)), max(0.2, dur - 0.25))
            fp = tmp_dir / f"p{p_idx:03d}.jpg"
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-ss", f"{sample_t:.2f}", "-i", str(vp),
                        "-an", "-sn", "-dn", "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "5", str(fp)
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    **hidden_subprocess_kwargs(),
                )
                if fp.exists() and fp.stat().st_size > 100:
                    return p_idx, fp
            except Exception:
                pass
            return p_idx, None

        workers = min(6, max(1, os.cpu_count() or 4), len(phases))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for p_idx, fp in pool.map(_grab_phase_frame, phases):
                if fp is not None:
                    frame_map[p_idx] = fp

        # 逐批拼装带编号的网格图
        for b_idx, batch in enumerate(batches):
            valid_items = [(p, frame_map[int(p["index"])]) for p in batch if int(p["index"]) in frame_map]
            if not valid_items:
                results.append({"phases": batch, "sheet_b64": None})
                continue

            sheet_path = tmp_dir / f"sheet_{b_idx}.jpg"
            b64_str = None
            try:
                from PIL import Image, ImageDraw
                n = len(valid_items)
                cols = 2 if n >= 2 else 1
                rows = (n + cols - 1) // cols
                tw, th = 640, 360
                sheet = Image.new("RGB", (cols * tw, rows * th), (15, 18, 24))
                draw = ImageDraw.Draw(sheet)
                for idx_i, (p, fp) in enumerate(valid_items):
                    im = Image.open(fp).convert("RGB")
                    # 等比缩放并居中贴合 640x360，保留完整画面内容
                    im.thumbnail((tw, th), Image.LANCZOS)
                    ox = (idx_i % cols) * tw + (tw - im.width) // 2
                    oy = (idx_i // cols) * th + (th - im.height) // 2
                    sheet.paste(im, (ox, oy))
                    bx = (idx_i % cols) * tw
                    by = (idx_i // cols) * th
                    label = f"P{p['index']} [{p['start']}s-{p['end']}s]"
                    draw.rectangle([bx + 8, by + 8, bx + 225, by + 34], fill=(15, 23, 42))
                    draw.rectangle([bx, by, bx + tw - 1, by + th - 1], outline=(59, 130, 246), width=2)
                    draw.text((bx + 16, by + 15), label, fill=(248, 250, 252))
                sheet.save(str(sheet_path), format="JPEG", quality=78)
                b64_str = base64.b64encode(sheet_path.read_bytes()).decode("ascii")
            except ImportError:
                # 无 Pillow 时退化为 FFmpeg tile 拼图
                try:
                    n = len(valid_items)
                    cols = 2 if n >= 2 else 1
                    rows = (n + cols - 1) // cols
                    seq_dir = tmp_dir / f"seq_{b_idx}"
                    seq_dir.mkdir(exist_ok=True)
                    for s_i, (_, fp) in enumerate(valid_items, 1):
                        shutil.copyfile(fp, seq_dir / f"f_{s_i:03d}.jpg")
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-i", str(seq_dir / "f_%03d.jpg"),
                            "-vf", f"scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2,tile={cols}x{rows}",
                            "-frames:v", "1", "-q:v", "4", str(sheet_path)
                        ],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True,
                        **hidden_subprocess_kwargs(),
                    )
                    if sheet_path.exists():
                        b64_str = base64.b64encode(sheet_path.read_bytes()).decode("ascii")
                except Exception:
                    b64_str = None
            except Exception:
                b64_str = None

            results.append({"phases": batch, "sheet_b64": b64_str})
        return results
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def adapt_script_to_duration(
    user_summary: str,
    duration_sec: float,
    video_path: Path = None,
    api_config: dict = None,
    phases: list = None,
    rate_pct: int = 0,
    voice_lang: str = "zh"
) -> dict:
    """
    【V3.6 看图多模态逐镜拟合 + 结构化 JSON 精准卡点引擎】
    核心升级：
      1. 优先复用前端已解析/手工微调的分镜列表；若未传入，则完整传入 video_path 启用视觉切换检测补锚点。
      2. 自动按分镜抽帧拼成带 P1/P2 编号的网格图发给多模态大模型，先看清每镜界面再结合操作要点逐镜写词；
         若用户模型不支持识图，自动无感降级为纯文本结构化 JSON 拟合，绝不报错中断。
      3. 长视频自动按每批 6 镜分批生成（带上下文衔接），彻底消除 max_tokens 截断与少写一段导致全篇打乱的问题。
      4. 严格按当前音色语种（中/英）与语速滑块计算每镜字数/词数硬红线，超长段落自动执行定向精简。
    """
    dur = max(5.0, safe_duration(duration_sec, 42.5))
    is_en = str(voice_lang or "zh").lower().startswith("en")
    try:
        r_pct = max(-30, min(50, int(rate_pct or 0)))
    except Exception:
        r_pct = 0
    speed_mult = 1.0 + (r_pct / 100.0)
    unit_per_sec = (WORDS_PER_SECOND if is_en else CHARS_PER_SECOND) * speed_mult
    unit_name = "词" if is_en else "字"

    target_chars = int(round(dur * unit_per_sec))
    clean_text = str(user_summary or "").strip()
    if not clean_text:
        return {"script": "", "source": "none", "phases": [], "paragraphs": [], "message": "输入内容为空"}

    # 1. 优先采用前端当前分镜（保留手工改过的秒数与视觉补锚点），否则用完整 video_path 重新分析
    norm_phases = []
    if isinstance(phases, list) and len(phases) > 0:
        for idx, p in enumerate(phases):
            if not isinstance(p, dict):
                continue
            st = round(max(0.0, float(p.get("start", 0.0))), 1)
            ed = round(max(st + 0.5, float(p.get("end", st + 3.0))), 1)
            p_dur = round(ed - st, 1)
            norm_phases.append({
                "index": idx + 1,
                "start": st,
                "end": ed,
                "duration": p_dur,
                "type": p.get("type", "action"),
                "label": p.get("label", "操作分镜"),
                "hint": p.get("hint", "结合当前画面讲解核心操作"),
                "char_budget": max(4, int(round(p_dur * unit_per_sec * 0.90))),
                "max_budget": max(5, int(round(p_dur * unit_per_sec * 1.04)))
            })
    if not norm_phases:
        beats = extract_openscreen_beats(video_path) if video_path else []
        raw_phases = analyze_telemetry_phases(beats, dur, video_path=video_path)
        for idx, p in enumerate(raw_phases):
            p_dur = max(0.5, float(p.get("duration", float(p.get("end", 3.0)) - float(p.get("start", 0.0)))))
            p_copy = dict(p)
            p_copy["index"] = idx + 1
            p_copy["char_budget"] = max(4, int(round(p_dur * unit_per_sec * 0.90)))
            p_copy["max_budget"] = max(5, int(round(p_dur * unit_per_sec * 1.04)))
            norm_phases.append(p_copy)

    phases = norm_phases

    # 加载已保存的大模型配置
    cfg = api_config if isinstance(api_config, dict) else load_llm_config()

    # 2. 如果已配置大模型 API Key，执行多模态看图 / 结构化 JSON 分批拟合
    if cfg and cfg.get("apiKey") and str(cfg.get("apiKey")).strip():
        sys_dir = cfg.get("systemPrompt", "你是一名资深的软件教程解说导演。请根据视频画面与用户提供的系统真实操作记录，编写口语自然、清晰易懂、严卡时间节奏的教程旁白解说词。")
        style_dir = cfg.get("stylePrompt", "要求：\n1. 口语自然、像同事在身边指引讲解，严禁官话套话与机械播音腔；\n2. 100% 严格依照真实画面与操作要点，绝不脑补虚构菜单；\n3. 话说到哪画面就在哪，严禁抢跑剧透后续镜头的操作。")

        lang_directive = (
            "Output ALL narration in natural, clear, conversational English suitable for a SaaS software tutorial (no Chinese characters). Respect exact word-count budgets."
            if is_en else
            "所有解说词必须使用自然流畅的简体中文口语（产品英文缩写如 ASC/API/SaaS 等保持原样），严控每镜字数红线。"
        )

        # 抽帧生成看图网格批次（每批最多 6 镜；<= 8 镜则单批一次完成）
        batch_size = 8 if len(phases) <= 8 else 6
        contact_batches = extract_phase_contact_sheets(video_path, phases, batch_size=batch_size, total_duration=dur)

        vision_enabled = any(b.get("sheet_b64") for b in contact_batches)
        vision_actually_used = False
        generated_map = {}
        last_err = ""
        prev_context_lines = []

        for b_i, batch_obj in enumerate(contact_batches):
            b_phases = batch_obj["phases"]
            sheet_b64 = batch_obj.get("sheet_b64") if vision_enabled else None

            phase_spec_lines = []
            for p in b_phases:
                phase_spec_lines.append(
                    f'- "{p["index"]}": [{p["start"]}s ~ {p["end"]}s] 时长 {p["duration"]}s｜{p["label"]}｜'
                    f'建议 {p["char_budget"]} {unit_name}（硬上限 ≤ {p["max_budget"]} {unit_name}）'
                )
            phase_spec_text = "\n".join(phase_spec_lines)

            all_outline = "、".join(f'P{p["index"]}({p["start"]}~{p["end"]}s)' for p in phases)
            prev_ctx = (
                "\n【前文已写完的最后两镜（请自然衔接，不要重复前文讲过的内容）】：\n"
                + "\n".join(prev_context_lines[-2:]) + "\n"
            ) if prev_context_lines else ""

            vision_instruction = (
                "\n【视觉看图硬规范】：\n"
                "附图按从左到右、从上到下排列了本批次每个分镜的真实录屏截图（左上角蓝框标有 P编号 与秒数区间）。\n"
                "请逐一看清每张图里当前打开的页面、弹窗标题、输入框或高亮按钮，再把用户操作要点精准对号入座到对应 P编号！\n"
                "如果某个操作发生在 P4 的截图里，绝对不要提前在 P2/P3 说出来！\n"
            ) if sheet_b64 else ""

            full_sys_prompt = (
                f"{sys_dir}\n\n{style_dir}\n\n"
                f"【语言与节奏硬指标】：\n"
                f"1. {lang_directive}\n"
                f"2. 全片总时长 {round(dur, 1)}s，共 {len(phases)} 镜（全片结构：{all_outline}）。当前正在生成第 {b_i + 1}/{len(contact_batches)} 批。\n"
                f"3. 严卡字数红线：每一镜台词必须落在建议{unit_name}数附近，**绝对不得超过硬上限**，确保配音能在该镜头结束前自然念完，不抢跑、不挤压下一镜。\n"
                f"4. 语义完整闭合：每镜结尾必须是一句自然完整的话（带规范句末标点），禁止半截截断。\n"
                f"5. 严格 JSON 输出：必须且仅输出一个合法 JSON 对象，Key 为分镜编号字符串（如 \"{b_phases[0]['index']}\"），Value 为该镜纯解说词正文；不要输出任何 Markdown 解释、前缀、编号或时间戳。"
                f"{vision_instruction}"
            )

            user_prompt = (
                f"用户提供的全片操作要点 / 背景说明：\n"
                f"--------------------\n"
                f"{clean_text}\n"
                f"--------------------\n"
                f"{prev_ctx}\n"
                f"请严格针对以下 {len(b_phases)} 个分镜（编号 {b_phases[0]['index']} ~ {b_phases[-1]['index']}），"
                f"输出严格一一对应的 JSON 对象：\n"
                f"{phase_spec_text}"
            )

            raw_res, err_msg = call_llm_api(
                user_prompt,
                full_sys_prompt,
                cfg,
                max_tokens=4096,
                timeout=75,
                temperature=0.35,
                images_b64=[sheet_b64] if sheet_b64 else None
            )

            # 如果模型不支持图片输入或识图报错，自动降级为纯文本重试当前批次与后续批次
            if not raw_res and sheet_b64:
                vision_enabled = False
                full_sys_text = full_sys_prompt.replace(vision_instruction, "")
                raw_res, err_msg = call_llm_api(
                    user_prompt,
                    full_sys_text,
                    cfg,
                    max_tokens=4096,
                    timeout=75,
                    temperature=0.35,
                    images_b64=None
                )
            elif raw_res and sheet_b64:
                vision_actually_used = True

            if raw_res:
                parsed = _extract_json_dict(raw_res)
                if not parsed:
                    # 兼容极少数未输出 JSON 但按段落输出的模型响应
                    fallback_lines = clean_llm_script_output(raw_res)
                    for p_obj, ln in zip(b_phases, fallback_lines):
                        parsed[str(p_obj["index"])] = ln
                for p_obj in b_phases:
                    k = str(p_obj["index"])
                    val = str(parsed.get(k) or "").strip()
                    if val:
                        # 清除可能误带的 P1: / 第1段：前缀
                        val = re.sub(r"^(第[一二三四五六七八九十\d]+[段镜幕]|分镜\s*\d+|P\d+)[\s·:：、.-]+", "", val, flags=re.IGNORECASE).strip()
                        generated_map[k] = val
                        prev_context_lines.append(f'P{k} [{p_obj["start"]}~{p_obj["end"]}s]: {val}')
            else:
                last_err = err_msg or "大模型调用失败"

        # 补漏检查：若有零星分镜漏生成，定向单次补齐（绝不破坏已生成的分镜）
        missing_phases = [p for p in phases if not generated_map.get(str(p["index"]))]
        if generated_map and missing_phases and len(missing_phases) <= 8:
            miss_lines = "\n".join(
                f'- "{p["index"]}": [{p["start"]}s ~ {p["end"]}s] {p["label"]}（建议 {p["char_budget"]} {unit_name}，硬上限 ≤ {p["max_budget"]} {unit_name}）'
                for p in missing_phases
            )
            miss_prompt = (
                f"基于以下操作要点，请仅补齐缺失的 {len(missing_phases)} 个分镜解说词，严格返回 JSON 对象：\n"
                f"操作要点：{clean_text}\n\n待补齐分镜：\n{miss_lines}"
            )
            m_res, _ = call_llm_api(
                miss_prompt,
                f"{sys_dir}\n{lang_directive}\n仅输出合法 JSON 对象，Key 为分镜编号字符串，Value 为纯解说词。",
                cfg, max_tokens=2048, timeout=50, temperature=0.3
            )
            if m_res:
                for k, v in _extract_json_dict(m_res).items():
                    if v and not generated_map.get(k):
                        generated_map[k] = v.strip()

        # 单镜超长红线自动精简：若有分镜明显超出硬上限（> 1.22x），做一次定向压缩
        if generated_map:
            over_items = {}
            for p in phases:
                k = str(p["index"])
                txt = generated_map.get(k, "")
                cnt = _count_spoken_units(txt, "en" if is_en else "zh")
                if txt and cnt > max(p["max_budget"] + (3 if is_en else 6), int(p["max_budget"] * 1.22)):
                    over_items[k] = {"text": txt, "max_budget": p["max_budget"], "duration": p["duration"]}
            if over_items:
                tight_lines = "\n".join(
                    f'- "{k}" (时长 {info["duration"]}s，必须压到 ≤ {info["max_budget"]} {unit_name}): {info["text"]}'
                    for k, info in over_items.items()
                )
                tight_res, _ = call_llm_api(
                    f"以下 {len(over_items)} 段解说词超过对应镜头的物理时长，请保留核心操作信息并精简到硬上限以内，返回 JSON 对象：\n{tight_lines}",
                    f"你是教程台词精简专家。{lang_directive}\n仅输出合法 JSON 对象，Key 保持原编号，Value 为精简后的自然口语句子。",
                    cfg, max_tokens=3072, timeout=55, temperature=0.2
                )
                if tight_res:
                    for k, v in _extract_json_dict(tight_res).items():
                        if k in over_items and v.strip():
                            generated_map[k] = v.strip()

        if generated_map:
            # 极少数仍缺失的分镜用离线片段兜底，绝不影响已对齐的分镜
            offline_backup = smart_offline_distribute(clean_text, len(phases))
            final_paras = []
            for idx, ph in enumerate(phases):
                k = str(ph["index"])
                p_text = (generated_map.get(k) or (offline_backup[idx] if idx < len(offline_backup) else "")).strip()
                if p_text and not re.search(r'[。！？.!?]$', p_text):
                    p_text = re.sub(r'[，,；;、\s]+$', '', p_text) + ('.' if is_en else '。')
                final_paras.append(p_text)

            cleaned_script = "\n\n".join(final_paras)
            paragraphs_stats = []
            for idx, ph in enumerate(phases):
                p_text = final_paras[idx] if idx < len(final_paras) else ""
                c_len = _count_spoken_units(p_text, "en" if is_en else "zh")
                tol = 4 if is_en else 8
                paragraphs_stats.append({
                    "index": ph["index"],
                    "start": ph["start"],
                    "end": ph["end"],
                    "label": ph["label"],
                    "text": p_text,
                    "char_count": c_len,
                    "target_chars": ph["char_budget"],
                    "status": "fit" if abs(c_len - ph["char_budget"]) <= tol else ("over" if c_len > ph["max_budget"] else "under")
                })

            total_units = sum(p["char_count"] for p in paragraphs_stats)
            mode_tag = "👁️ 视觉看图逐镜拟合" if vision_actually_used else "📝 文本结构化逐镜拟合"
            msg = f"✓ {mode_tag}完成（{cfg.get('model', '大模型')} · {len(phases)} 镜对齐 · 共 {total_units} {unit_name}）"
            return {
                "script": cleaned_script,
                "source": "llm",
                "vision_used": vision_actually_used,
                "phases": phases,
                "paragraphs": paragraphs_stats,
                "message": msg
            }
        else:
            fallback_text = run_local_engine(clean_text, target_chars, dur, phases)
            split_paras = [p.strip() for p in re.split(r'\n\s*\n', fallback_text) if p.strip()]
            paragraphs_stats = []
            for idx, ph in enumerate(phases):
                p_text = split_paras[idx] if idx < len(split_paras) else ""
                c_len = _count_spoken_units(p_text, "en" if is_en else "zh")
                paragraphs_stats.append({
                    "index": ph["index"],
                    "start": ph["start"],
                    "end": ph["end"],
                    "label": ph["label"],
                    "text": p_text,
                    "char_count": c_len,
                    "target_chars": ph["char_budget"],
                    "status": "fit"
                })
            return {
                "script": fallback_text,
                "source": "rule_fallback",
                "vision_used": False,
                "phases": phases,
                "paragraphs": paragraphs_stats,
                "message": f"⚠️ 大模型调用未成功 ({last_err})，已按真实文意自适应对齐分镜"
            }

    # 3. 未配置大模型，使用本地轻量自适应拟合引擎
    rule_text = run_local_engine(clean_text, target_chars, dur, phases)
    split_paras = [p.strip() for p in re.split(r'\n\s*\n', rule_text) if p.strip()]
    paragraphs_stats = []
    for idx, ph in enumerate(phases):
        p_text = split_paras[idx] if idx < len(split_paras) else ""
        c_len = _count_spoken_units(p_text, "en" if is_en else "zh")
        paragraphs_stats.append({
            "index": ph["index"],
            "start": ph["start"],
            "end": ph["end"],
            "label": ph["label"],
            "text": p_text,
            "char_count": c_len,
            "target_chars": ph["char_budget"],
            "status": "fit"
        })
    return {
        "script": rule_text,
        "source": "rule",
        "vision_used": False,
        "phases": phases,
        "paragraphs": paragraphs_stats,
        "message": f"提示：当前使用本地分镜自适应引擎（已联动 {len(phases)} 个分镜）。配置多模态大模型 API Key 后即可启用「看图精准卡点拟合」。"
    }

def run_local_engine(clean_text: str, target_chars: int, dur: float, phases: list = None) -> str:
    """本地自适应拟合引擎（按真实文意自然对齐分镜）"""
    chars_count = len(re.sub(r'\s+', '', clean_text))

    if phases and len(phases) >= 2:
        return "\n\n".join(smart_offline_distribute(clean_text, len(phases)))

    if abs(chars_count - target_chars) <= 12:
        return format_clean_paragraphs(clean_text)

    if chars_count > target_chars + 12:
        return compress_text_to_target(clean_text, target_chars)

    return expand_summary_to_target(clean_text, target_chars, dur)

def format_clean_paragraphs(text: str) -> str:
    parts = [s.strip() for s in re.split(r'([。！？\n])', text) if s.strip()]
    lines = []
    cur = ""
    for s in parts:
        cur += s
        if s in ['。', '！', '？', '\n']:
            if len(cur.strip()) >= 18:
                lines.append(cur.strip())
                cur = ""
    if cur.strip():
        lines.append(cur.strip())
    return "\n".join(lines) if lines else text

def compress_text_to_target(text: str, target_chars: int) -> str:
    processed = re.sub(r'(众所周知|在日常工作中|为了进一步提升|总的来说|毋庸置疑|值得一提的是|可以看到的是)[，,]*', '', text)
    parts = re.split(r'([。！？\n])', processed)
    sentences = []
    for i in range(0, len(parts) - 1, 2):
        s = (parts[i].strip() + parts[i+1]).strip()
        s = re.sub(r'^[，,、\s]+', '', s)
        if s: sentences.append(s)
    if len(parts) % 2 == 1 and parts[-1].strip():
        s = re.sub(r'^[，,、\s]+', '', parts[-1].strip())
        if s: sentences.append(s)

    action_keywords = ["点击", "进入", "选择", "输入", "录入", "新建", "提交", "确认", "保存", "更新", "派单", "派发", "状态", "指派"]
    scored = []
    for idx, s in enumerate(sentences):
        hits = [kw for kw in action_keywords if kw in s]
        score = len(hits) * 3
        if idx == 0: score += 4
        if idx == len(sentences) - 1: score += 3
        scored.append((score, idx, s))

    scored.sort(key=lambda x: x[0], reverse=True)
    selected_indices = set()
    accum_chars = 0
    for score, idx, s in scored:
        s_len = len(re.sub(r'\s+', '', s))
        if accum_chars + s_len <= target_chars:
            selected_indices.add(idx)
            accum_chars += s_len

    result = [sentences[i] for i in sorted(selected_indices)]
    if not result and sentences:
        result = [sentences[0]]
    return "\n".join(result)

def expand_summary_to_target(text: str, target_chars: int, dur: float) -> str:
    raw_steps = [s.strip() for s in re.split(r'[，,。；;\n\t]+', text) if s.strip()]
    if not raw_steps:
        raw_steps = [text]

    first_clean = re.sub(r'^(在|进入|点击)', '', raw_steps[0])
    topic_hint = first_clean[:12] if len(first_clean) > 12 else first_clean

    intros = [
        f"大家好，本期演示{topic_hint}。",
        f"大家好，欢迎观看操作指南，本期为您演示{topic_hint}的核心处理流程。",
        f"大家好，欢迎观看系统实操指南，本期我们将针对{topic_hint}，带来完整的业务流程演示。"
    ]

    outros = [
        "操作演示完毕。",
        "可以看到流程已实时生效，演示完毕。",
        "核对确认后业务已即刻流转并生效，工程师端将同步收到提醒，操作演示完毕。"
    ]

    step_connectors = [
        ("首先，", "首先在主界面导航中，", "首先进入系统主界面，定位并"),
        ("接着，", "接着在操作面板中，", "接着进入对应功能模块，"),
        ("随后，", "随后根据业务要求，", "随后仔细核对并"),
        ("在此步骤中，", "在当前表单区域中，", "在此环节中依次"),
        ("核对无误后，", "核对各项关键信息无误后，", "确认各项字段与参数无误后，点击"),
    ]

    step_options = []
    for i, st in enumerate(raw_steps):
        conn = step_connectors[min(i, len(step_connectors)-1)]
        clean_st = re.sub(r'^(首先|接着|随后|然后|最后|在此步骤中)[，,]*', '', st)
        opt1 = f"{conn[0]}{clean_st}。"
        opt2 = f"{conn[1]}{clean_st}。"
        opt3 = f"{conn[2]}{clean_st}。"
        
        opt1 = re.sub(r'(点击|进入)\s*\1', r'\1', opt1)
        opt2 = re.sub(r'(点击|进入)\s*\1', r'\1', opt2)
        opt3 = re.sub(r'(点击|进入)\s*\1', r'\1', opt3)
        step_options.append([opt1, opt2, opt3])

    best_text = ""
    best_diff = 999999

    for intro in intros:
        for outro in outros:
            chosen = [opts[0] for opts in step_options]
            cand = [intro] + chosen + [outro]
            cand_text = "\n".join(cand)
            cand_len = len(re.sub(r'\s+', '', cand_text))

            step_idx = 0
            while cand_len < target_chars - 8 and step_idx < len(step_options):
                if chosen[step_idx] == step_options[step_idx][0]:
                    chosen[step_idx] = step_options[step_idx][1]
                elif chosen[step_idx] == step_options[step_idx][1]:
                    chosen[step_idx] = step_options[step_idx][2]
                cand = [intro] + chosen + [outro]
                cand_text = "\n".join(cand)
                cand_len = len(re.sub(r'\s+', '', cand_text))
                step_idx = (step_idx + 1) % len(step_options)
                if all(c == opts[2] for c, opts in zip(chosen, step_options)):
                    break

            diff = abs(target_chars - cand_len)
            if cand_len > target_chars:
                diff += (cand_len - target_chars) * 3

            if diff < best_diff:
                best_diff = diff
                best_text = cand_text

    return best_text

def clean_script_text(text: str) -> str:
    t = text.strip()
    t = re.sub(r'^(台词|解说词|脚本)[：:\n]+', '', t)
    t = re.sub(r'^```[\w]*\n', '', t)
    t = re.sub(r'\n```$', '', t)
    return t.strip()

def _parse_mp4_duration_pure_python(p: Path) -> float:
    """
    【V3.3 零依赖纯 Python MP4/MOV 时长解析器】
    直接读取 ISO BMFF 容器中的 moov -> mvhd atom（支持 32 位 version 0 与 64 位 version 1）。
    即使本机未安装 ffprobe / ffmpeg，也能毫秒级精准获取任何 MP4/MOV 的物理时长。
    """
    try:
        file_size = p.stat().st_size
        with open(p, "rb") as f:
            def _scan(start: int, end: int, depth: int = 0) -> float:
                if depth > 4:
                    return 0.0
                pos = start
                while pos + 8 <= end:
                    f.seek(pos)
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        break
                    box_size, box_type = struct.unpack(">I4s", hdr)
                    hdr_len = 8
                    if box_size == 1:
                        ext = f.read(8)
                        if len(ext) < 8:
                            break
                        box_size = struct.unpack(">Q", ext)[0]
                        hdr_len = 16
                    elif box_size == 0:
                        box_size = end - pos
                    if box_size < hdr_len or pos + box_size > end:
                        break

                    if box_type == b"mvhd":
                        f.seek(pos + hdr_len)
                        body = f.read(min(36, box_size - hdr_len))
                        if len(body) >= 20:
                            ver = body[0]
                            if ver == 0 and len(body) >= 20:
                                timescale, duration = struct.unpack(">II", body[12:20])
                                if timescale > 0:
                                    return duration / float(timescale)
                            elif ver == 1 and len(body) >= 32:
                                timescale, duration = struct.unpack(">IQ", body[20:32])
                                if timescale > 0:
                                    return duration / float(timescale)
                    elif box_type == b"moov":
                        res = _scan(pos + hdr_len, pos + box_size, depth + 1)
                        if res > 0:
                            return res
                    pos += box_size
                return 0.0

            return _scan(0, file_size)
    except Exception:
        return 0.0


def get_file_duration(p: Path) -> float:
    """
    【V4.0 高性能时长解析 + LRU 缓存】
    1. 命中 (realpath, mtime_ns, size) 内存缓存时 < 0.01ms 直接返回；
    2. 对 MP4/MOV/M4V/M4A 优先纯 Python 二进制解析 mvhd atom（< 0.3ms，零子进程）；
    3. 非 MP4 或分段 MP4 降级 ffprobe -> ffmpeg -i，兼顾速度与 100% 兼容性。
    """
    if not p:
        return 0.0
    p = Path(p)
    sig = _file_sig(p)
    if not sig:
        return 0.0
    hit, cached_val = _lru_get(_DURATION_CACHE, _DURATION_CACHE_LOCK, sig)
    if hit:
        return cached_val

    val = 0.0
    # Layer 1 (Fastest): Pure Python MP4/MOV mvhd atom parser (0 subprocess)
    if p.suffix.lower() in (".mp4", ".mov", ".m4v", ".m4a"):
        parsed = _parse_mp4_duration_pure_python(p)
        if math.isfinite(parsed) and parsed > 0:
            val = parsed

    # Layer 2: ffprobe (fallback for webm/mkv/mp3/wav/fragmented mp4)
    if val <= 0 and shutil.which("ffprobe"):
        try:
            cmd = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(p)]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5, **hidden_subprocess_kwargs())
            parsed = float(res.stdout.strip())
            if math.isfinite(parsed) and parsed > 0:
                val = parsed
        except Exception:
            pass

    # Layer 3: ffmpeg -i stderr Duration: HH:MM:SS.xx
    if val <= 0 and shutil.which("ffmpeg"):
        try:
            res = subprocess.run(['ffmpeg', '-hide_banner', '-i', str(p)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5, **hidden_subprocess_kwargs())
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
            if m:
                parsed = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                if math.isfinite(parsed) and parsed > 0:
                    val = parsed
        except Exception:
            pass

    if val > 0:
        _lru_set(_DURATION_CACHE, _DURATION_CACHE_LOCK, sig, val, max_size=2048)
    return val


def _collect_all_openscreen_projects() -> list:
    """【V3.3】跨目录枚举所有 OpenScreen 工程文件（兼容 projects/ 与 recordings/ 以及 .openscreen / .openscreen.json）"""
    found = []
    seen = set()
    for d in get_openscreen_project_dirs():
        for pat in ("*.openscreen", "*.openscreen.json"):
            for fp in d.glob(pat):
                if not fp.is_file():
                    continue
                try:
                    rk = str(fp.resolve()).lower()
                except Exception:
                    rk = str(fp).lower()
                if rk not in seen:
                    seen.add(rk)
                    found.append(fp)
    return found


def _resolve_project_media_and_cursor(proj_file: Path, data: dict = None) -> tuple:
    """
    【V3.3 跨目录媒体与光标遥测关联】
    新版 OpenScreen 将工程放在 projects/xxx.openscreen，而源录屏放在 recordings/xxx.mp4。
    依次通过：1) JSON 内 videoPath/recordingPath 字段；2) 同目录同名 .mp4；3) 任意 recordings/ 目录下同名 .mp4 精准找回！
    """
    cand_mp4 = None
    if isinstance(data, dict):
        # 检查顶层及嵌套字典中的路径字段
        path_keys = ("videoPath", "recordingPath", "sourceVideoPath", "sourcePath", "mediaPath", "videoFile")
        containers = [data]
        for k in ("video", "recording", "media", "source", "editor", "meta"):
            if isinstance(data.get(k), dict):
                containers.append(data[k])
        for box in containers:
            for pk in path_keys:
                raw = box.get(pk)
                if isinstance(raw, str) and raw.strip():
                    cleaned = raw.strip()
                    if cleaned.startswith("file://"):
                        cleaned = urllib.request.url2pathname(cleaned[7:])
                    p_try = Path(cleaned)
                    if p_try.exists() and p_try.is_file():
                        cand_mp4 = p_try
                        break
                    # 相对路径兜底：相对于工程目录或 recordings 目录
                    for rel_base in [proj_file.parent] + get_openscreen_project_dirs():
                        p_rel = rel_base / p_try.name
                        if p_rel.exists() and p_rel.is_file():
                            cand_mp4 = p_rel
                            break
                    if cand_mp4:
                        break
            if cand_mp4:
                break

    # 剥离 .openscreen 或 .openscreen.json 得到基础名
    stem = proj_file.name
    for suf in (".openscreen.json", ".openscreen"):
        if stem.lower().endswith(suf):
            stem = stem[:-len(suf)]
            break

    if not cand_mp4:
        same_dir_mp4 = proj_file.parent / f"{stem}.mp4"
        if same_dir_mp4.exists():
            cand_mp4 = same_dir_mp4
        else:
            for d in get_openscreen_project_dirs():
                try_mp4 = d / f"{stem}.mp4"
                if try_mp4.exists():
                    cand_mp4 = try_mp4
                    break

    # 查找配套 .cursor.json
    cursor_file = None
    cursor_cands = []
    if cand_mp4:
        cursor_cands.append(Path(str(cand_mp4) + ".cursor.json"))
        cursor_cands.append(cand_mp4.with_suffix(".cursor.json"))
    cursor_cands.append(proj_file.parent / f"{stem}.mp4.cursor.json")
    cursor_cands.append(proj_file.parent / f"{stem}.cursor.json")
    for d in get_openscreen_project_dirs():
        cursor_cands.append(d / f"{stem}.mp4.cursor.json")
        cursor_cands.append(d / f"{stem}.cursor.json")
    for cc in cursor_cands:
        if cc.exists() and cc.is_file():
            cursor_file = cc
            break

    return cand_mp4, cursor_file


def _parse_range_ms(item: dict, ref_dur_sec: float = 0.0) -> tuple:
    """
    【V3.3 统一时间区间解析】兼容新旧 OpenScreen 的 startMs/endMs 与 start/end（秒或毫秒智能判定），统一返回 (start_ms, end_ms)
    """
    if not isinstance(item, dict):
        return 0.0, 0.0
    ms_pairs = (("startMs", "endMs"), ("startTimeMs", "endTimeMs"), ("fromMs", "toMs"))
    for ks, ke in ms_pairs:
        if ks in item or ke in item:
            return float(item.get(ks, 0) or 0), float(item.get(ke, 0) or 0)

    gen_pairs = (("start", "end"), ("startTime", "endTime"), ("from", "to"))
    for ks, ke in gen_pairs:
        if ks in item or ke in item:
            s_val = float(item.get(ks, 0) or 0)
            e_val = float(item.get(ke, 0) or 0)
            # 智能单位判定：若已有参考视频秒数且数值超过参考秒数 1.5 倍，或任一值 > 1000 且未显式标秒，则本身已是毫秒
            is_ms = False
            if ref_dur_sec > 0 and max(s_val, e_val) > ref_dur_sec * 1.5:
                is_ms = True
            elif ref_dur_sec <= 0 and max(s_val, e_val) > 3600:
                is_ms = True
            if is_ms:
                return s_val, e_val
            return s_val * 1000.0, e_val * 1000.0
    return 0.0, 0.0


def _extract_project_zooms_and_trims(data: dict, ref_dur_sec: float = 0.0) -> tuple:
    """
    【V3.3 全版本 OpenScreen 工程结构解析】
    兼容：
    - 旧版：editor.zoomRegions / editor.trimRegions (startMs/endMs)
    - 新版：顶层 zoomRanges / zoomRegions / trimRanges / trimRegions（以及 timeline.* / editor.zoomRanges）
    返回归一化后的 (zooms, trims)，每项均包含标准 startMs、endMs 与 focus {cx, cy}。
    """
    if not isinstance(data, dict):
        return [], []
    ed = data.get("editor") if isinstance(data.get("editor"), dict) else {}
    tl = data.get("timeline") if isinstance(data.get("timeline"), dict) else {}

    raw_zooms = (
        ed.get("zoomRegions")
        or data.get("zoomRanges")
        or ed.get("zoomRanges")
        or data.get("zoomRegions")
        or tl.get("zoomRanges")
        or tl.get("zoomRegions")
        or data.get("zooms")
        or ed.get("zooms")
        or []
    )
    raw_trims = (
        ed.get("trimRegions")
        or data.get("trimRanges")
        or ed.get("trimRanges")
        or data.get("trimRegions")
        or tl.get("trimRanges")
        or tl.get("trimRegions")
        or data.get("trims")
        or ed.get("trims")
        or []
    )

    # 先判断整个数组的尺度（避免第一条 0.5s 被误判而后面是 15000ms）
    def _infer_array_is_ms(arr: list) -> bool:
        max_v = 0.0
        has_ms_key = False
        for it in arr:
            if not isinstance(it, dict):
                continue
            if any(k in it for k in ("startMs", "endMs", "startTimeMs", "endTimeMs", "fromMs", "toMs")):
                has_ms_key = True
                break
            for k in ("start", "end", "startTime", "endTime", "from", "to"):
                if k in it and it.get(k) is not None:
                    try:
                        max_v = max(max_v, float(it.get(k)))
                    except Exception:
                        pass
        if has_ms_key:
            return True
        if ref_dur_sec > 0 and max_v > ref_dur_sec * 1.5:
            return True
        if ref_dur_sec <= 0 and max_v > 1000:
            return True
        return False

    def _norm_items(arr: list, keep_focus: bool = False) -> list:
        if not isinstance(arr, list):
            return []
        arr_is_ms = _infer_array_is_ms(arr)
        out = []
        for it in arr:
            if not isinstance(it, dict):
                continue
            if any(k in it for k in ("startMs", "endMs", "startTimeMs", "endTimeMs", "fromMs", "toMs")):
                s_ms, e_ms = _parse_range_ms(it, ref_dur_sec)
            else:
                s_raw = e_raw = None
                for ks, ke in (("start", "end"), ("startTime", "endTime"), ("from", "to")):
                    if ks in it or ke in it:
                        s_raw = float(it.get(ks, 0) or 0)
                        e_raw = float(it.get(ke, 0) or 0)
                        break
                if s_raw is None:
                    continue
                s_ms = s_raw if arr_is_ms else s_raw * 1000.0
                e_ms = e_raw if arr_is_ms else e_raw * 1000.0
            rec = {"startMs": s_ms, "endMs": e_ms}
            if keep_focus:
                foc = it.get("focus") or it.get("target") or it.get("position") or {}
                if isinstance(foc, dict):
                    cx = foc.get("cx", foc.get("x", it.get("cx", it.get("x", 0.5))))
                    cy = foc.get("cy", foc.get("y", it.get("cy", it.get("y", 0.5))))
                else:
                    cx = it.get("cx", it.get("x", 0.5))
                    cy = it.get("cy", it.get("y", 0.5))
                try:
                    rec["focus"] = {"cx": float(cx), "cy": float(cy)}
                except Exception:
                    rec["focus"] = {"cx": 0.5, "cy": 0.5}
            out.append(rec)
        return out

    return _norm_items(raw_zooms, keep_focus=True), _norm_items(raw_trims, keep_focus=False)


def _get_cached_project_record(cand: Path) -> dict:
    """按文件指纹 (realpath, mtime_ns, size) 缓存 .openscreen 工程解析结果，消除重复 JSON 读取与时长探测"""
    sig = _file_sig(cand)
    if sig:
        hit, cached = _lru_get(_PROJECT_FILE_CACHE, _PROJECT_CACHE_LOCK, sig)
        if hit:
            return cached

    data = {}
    try:
        data = json.loads(cand.read_text(encoding="utf-8"))
    except Exception:
        pass

    cand_mp4, c_file = _resolve_project_media_and_cursor(cand, data)
    cand_dur = get_file_duration(cand_mp4) if (cand_mp4 and cand_mp4.exists()) else 0.0
    if cand_dur <= 0 and isinstance(data, dict):
        raw_d = data.get("durationMs") or (data.get("video") or {}).get("durationMs")
        if raw_d:
            cand_dur = float(raw_d) / 1000.0
        else:
            raw_s = data.get("duration") or (data.get("video") or {}).get("duration")
            if raw_s:
                raw_s_f = float(raw_s)
                cand_dur = (raw_s_f / 1000.0) if raw_s_f > 7200 else raw_s_f

    zooms, trims = _extract_project_zooms_and_trims(data, ref_dur_sec=cand_dur)
    trim_dur = sum(max(0.0, t["endMs"] - t["startMs"]) / 1000.0 for t in trims)
    effective_dur = max(0.0, cand_dur - trim_dur) if cand_dur > 0 else 0.0
    rec_m = re.search(r'(?:recording|project)-(\d+)', cand.name)
    try:
        st_mtime = cand.stat().st_mtime
    except Exception:
        st_mtime = 0.0
    rec_ts = int(rec_m.group(1)) if rec_m else int(st_mtime * 1000)

    rec = {
        "cand": cand,
        "cand_mp4": cand_mp4,
        "cand_mp4_name": cand_mp4.name if cand_mp4 else "",
        "cursor": c_file if (c_file and c_file.exists()) else None,
        "cand_dur": cand_dur,
        "effective_dur": effective_dur,
        "zooms_count": len(zooms),
        "rec_ts": rec_ts,
        "mtime": st_mtime,
    }
    if sig:
        _lru_set(_PROJECT_FILE_CACHE, _PROJECT_CACHE_LOCK, sig, rec, max_size=512)
    return rec


def build_openscreen_project_index() -> list:
    """单次构建全部 OpenScreen 工程索引（复用文件指纹缓存），把 O(N×M) 扫描降为 O(N+M)"""
    return [_get_cached_project_record(cand) for cand in _collect_all_openscreen_projects()]


def find_matching_openscreen_project(video_path: Path, override_proj: str = None, project_index: list = None) -> tuple:
    """
    【V4.0 高性能 O(1) 缓存索引版】智能多维加权匹配 OpenScreen 项目 (.openscreen) 与鼠标遥测文件 (.cursor.json)
    支持传入预构建的 project_index（由 /api/recordings 单次生成复用），彻底消除重复扫描与 ffprobe 风暴。
    返回: (proj_file, cursor_file, match_info)
    """
    if not video_path:
        return None, None, {"matched": False, "reason": "未指定视频路径"}
    video_path = Path(video_path)

    # 1. 用户显式指定优先（在所有工程目录中查找）
    if override_proj:
        target = None
        ov_p = Path(override_proj)
        if ov_p.exists() and ov_p.is_file():
            target = ov_p
        else:
            for d in get_openscreen_project_dirs():
                cand_t = d / override_proj
                if cand_t.exists() and cand_t.is_file():
                    target = cand_t
                    break
        if target and target.exists():
            rec = _get_cached_project_record(target)
            return target, rec["cursor"], {
                "matched": True, "projectName": target.name, "confidence": "100%", "reason": "用户手动指定匹配工程"
            }

    # 2. 同目录下匹配
    for suf in (".openscreen", ".openscreen.json"):
        proj_file = video_path.with_suffix(suf)
        if proj_file.exists():
            rec = _get_cached_project_record(proj_file)
            return proj_file, rec["cursor"], {
                "matched": True, "projectName": proj_file.name, "confidence": "100%", "reason": "同目录下同名工程文件匹配"
            }

    index_items = project_index if project_index is not None else build_openscreen_project_index()
    if not index_items:
        return None, None, {"matched": False, "reason": "未检测到 OpenScreen 工程（已扫描 projects 与 recordings 目录）"}

    v_dur = get_file_duration(video_path)
    exp_ts_match = re.search(r'export-(\d+)', video_path.name)
    exp_ts = int(exp_ts_match.group(1)) if exp_ts_match else None

    scored_cands = []
    for rec in index_items:
        effective_dur = rec["effective_dur"]
        dur_diff = abs(effective_dur - v_dur) if (v_dur > 0 and effective_dur > 0) else 999.0
        rec_ts = rec["rec_ts"]
        zooms_count = rec["zooms_count"]
        has_cursor = rec["cursor"] is not None

        score = 0
        reasons = []

        if rec["cand_mp4_name"] and rec["cand_mp4_name"] == video_path.name:
            score += 120
            reasons.append("工程记录视频文件名直接匹配")

        if dur_diff < 0.05:
            score += 100
            reasons.append(f"时长微秒级完全吻合 (差值 {dur_diff:.3f}s)")
        elif dur_diff < 0.4:
            score += 70
            reasons.append(f"时长高度契合 (差值 {dur_diff:.2f}s)")
        elif dur_diff < 1.2:
            score += 30
            reasons.append(f"时长近似 (差值 {dur_diff:.1f}s)")

        if exp_ts and rec_ts <= exp_ts:
            time_gap_min = (exp_ts - rec_ts) / 60000
            if time_gap_min < 180:
                score += 30
                reasons.append(f"导出时间因果回溯 (录制后 {int(time_gap_min)} 分钟内导出)")
            else:
                score += 15
        elif exp_ts and rec_ts > exp_ts:
            score -= 50

        if zooms_count > 0:
            score += 20
            reasons.append(f"包含 {zooms_count} 处运镜特写")

        if has_cursor:
            score += 10
            reasons.append("包含完整鼠标点击遥测")

        scored_cands.append({
            "cand": rec["cand"],
            "cursor": rec["cursor"],
            "score": score,
            "dur_diff": dur_diff,
            "reasons": reasons,
            "zooms_count": zooms_count
        })

    scored_cands.sort(key=lambda x: x["score"], reverse=True)
    best = scored_cands[0]

    if best["score"] < 120 and (best["dur_diff"] >= 0.4 or (exp_ts is None and best["dur_diff"] >= 0.08)):
        return None, None, {
            "matched": False,
            "reason": "外部录屏视频（自动启用 V3.3 视觉场景切换智能分镜）",
            "durDiff": round(best["dur_diff"], 3)
        }

    confidence = "100%" if best["score"] >= 120 else ("85%" if best["score"] >= 80 else "60%")
    match_info = {
        "matched": True,
        "projectName": best["cand"].name,
        "score": best["score"],
        "confidence": confidence,
        "durDiff": round(best["dur_diff"], 3),
        "reasons": best["reasons"],
        "zoomsCount": best["zooms_count"]
    }
    return best["cand"], best["cursor"], match_info

def list_available_openscreen_projects() -> list:
    """【V4.0】枚举当前系统中的所有 OpenScreen 录制工程（复用缓存索引，毫秒级响应）"""
    projs = []
    for rec in sorted(build_openscreen_project_index(), key=lambda x: x["mtime"], reverse=True):
        projs.append({
            "name": rec["cand"].name,
            "duration": round(rec["cand_dur"], 1),
            "zooms": rec["zooms_count"],
            "mtime": rec["mtime"]
        })
    return projs

def _adjust_ms_for_trims(raw_ms: float, trims: list, is_trimmed_export: bool):
    """若当前视频为经过剪辑裁剪的导出成片，扣除该时间点之前的 trimRegions 裁剪时长"""
    if not is_trimmed_export or not trims:
        return round(raw_ms / 1000.0, 1)
    deducted_ms = 0.0
    for tr in trims:
        t_start = float(tr.get("startMs", 0))
        t_end = float(tr.get("endMs", 0))
        if t_end <= t_start:
            continue
        if t_start <= raw_ms <= t_end:
            return None
        if t_end < raw_ms:
            deducted_ms += (t_end - t_start)
    return round(max(0.0, raw_ms - deducted_ms) / 1000.0, 1)

def extract_beats_from_handoff(handoff_path: Path, video_path: Path) -> tuple:
    """
    【V4.0 桌面一体版】直接读取编辑器内存导出的工程快照 JSON（AxcutDocument + zoomRanges + trims + cursorPath），
    实现 100% 确定性节拍提取，彻底消除文件名/时长模糊匹配误差。
    返回 (beats, match_info)
    """
    hp = Path(handoff_path)
    if not hp.exists():
        return [], {}
    try:
        payload = json.loads(hp.read_text(encoding="utf-8"))
        doc = payload.get("document") if isinstance(payload.get("document"), dict) else payload
        title = str(payload.get("projectTitle") or doc.get("title") or hp.stem)
        v_dur = get_file_duration(video_path) if (video_path and Path(video_path).exists()) else 0.0

        # Build clip source-offset lookup across multiclip timeline
        assets = doc.get("assets") or []
        asset_by_id = {str(a.get("id")): a for a in assets if isinstance(a, dict) and a.get("id")}
        clips = doc.get("clips") or (doc.get("timeline") or {}).get("clips") or []
        if not isinstance(clips, list):
            clips = []

        zooms, trims = _extract_project_zooms_and_trims(doc, ref_dur_sec=v_dur)
        beats = []
        for z in zooms:
            s_sec = _adjust_ms_for_trims(float(z.get("startMs", 0)), trims, False)
            e_sec = _adjust_ms_for_trims(float(z.get("endMs", 0)), trims, False)
            if s_sec is None and e_sec is None:
                continue
            if s_sec is None:
                s_sec = max(0.0, (e_sec or 1.5) - 1.5)
            if e_sec is None or e_sec <= s_sec:
                e_sec = round(s_sec + 2.1, 1)
            if v_dur > 0 and s_sec > v_dur + 0.5:
                continue
            beats.append({
                "start": round(s_sec, 1),
                "end": round(min(e_sec, v_dur) if v_dur > 0 else e_sec, 1),
                "type": "zoom",
                "label": "镜头特写",
                "focus": z.get("focus") or {}
            })

        # Extract click telemetry from paired .cursor.json for each unique screen asset
        cursor_candidates = []
        for a in assets:
            if not isinstance(a, dict):
                continue
            raw_cursor = a.get("cursorPath") or (a.get("metadata") or {}).get("cursorPath")
            if raw_cursor:
                cursor_candidates.append((Path(str(raw_cursor)), 0.0))
            raw_screen = a.get("screenPath") or a.get("path") or a.get("filePath") or (a.get("metadata") or {}).get("screenPath")
            if raw_screen:
                cursor_candidates.append((Path(str(raw_screen) + ".cursor.json"), 0.0))
        extra_cursors = payload.get("cursorPaths") or []
        if isinstance(extra_cursors, list):
            for c_entry in extra_cursors:
                if isinstance(c_entry, str):
                    cursor_candidates.append((Path(c_entry), 0.0))
                elif isinstance(c_entry, dict) and c_entry.get("path"):
                    cursor_candidates.append((Path(str(c_entry["path"])), float(c_entry.get("timelineOffsetSec") or 0.0)))

        seen_cursor = set()
        click_count = 0
        for c_path, offset_sec in cursor_candidates:
            key = str(c_path).lower()
            if key in seen_cursor or not c_path.exists():
                continue
            seen_cursor.add(key)
            try:
                cdata = json.loads(c_path.read_text(encoding="utf-8"))
                samples = cdata.get("samples") or []
                last_t = -999.0
                for s in samples:
                    if s.get("interactionType") not in ("down", "click"):
                        continue
                    t = _adjust_ms_for_trims(float(s.get("timeMs", 0)), trims, bool(trims))
                    if t is None:
                        continue
                    t = round(t + offset_sec, 1)
                    if v_dur > 0 and t > v_dur + 0.5:
                        continue
                    if abs(t - last_t) >= 0.3:
                        beats.append({
                            "start": t,
                            "type": "click",
                            "label": "鼠标点击",
                            "cx": round(float(s.get("cx", 0.5)), 2),
                            "cy": round(float(s.get("cy", 0.5)), 2)
                        })
                        last_t = t
                        click_count += 1
            except Exception:
                continue

        beats.sort(key=lambda x: x["start"])
        zoom_count = sum(1 for b in beats if b["type"] == "zoom")
        match_info = {
            "matched": True,
            "projectName": title,
            "score": 999,
            "confidence": "100% 直连",
            "durDiff": 0.0,
            "reasons": [
                "桌面一体版直接读取编辑器工程数据（零模糊匹配）",
                f"包含 {zoom_count} 处运镜特写",
                f"包含 {click_count} 次鼠标点击遥测" if click_count else "无附加点击轨迹（将结合视觉场景切换补锚点）",
            ],
            "zoomsCount": zoom_count,
            "handoff": True,
        }
        return beats, match_info
    except Exception:
        return [], {}

def extract_openscreen_beats_with_info(video_path: Path, override_proj: str = None) -> tuple:
    """【V4.0】单次匹配并提取 OpenScreen 节拍与匹配元数据，消除 /api/beats 二次扫描"""
    beats = []
    if not video_path:
        return beats, {}

    video_path = Path(video_path)
    proj_file, cursor_file, match_info = find_matching_openscreen_project(video_path, override_proj)
    trims = []
    is_trimmed_export = False

    if proj_file and proj_file.exists():
        try:
            data = json.loads(proj_file.read_text(encoding="utf-8"))
            v_dur = get_file_duration(video_path)
            cand_mp4, _ = _resolve_project_media_and_cursor(proj_file, data)
            cand_dur = get_file_duration(cand_mp4) if (cand_mp4 and cand_mp4.exists()) else 0.0
            zooms, trims = _extract_project_zooms_and_trims(data, ref_dur_sec=cand_dur or v_dur)
            if trims:
                trim_dur = sum(max(0.0, t["endMs"] - t["startMs"]) / 1000.0 for t in trims)
                effective_dur = max(0.0, cand_dur - trim_dur)
                if v_dur > 0 and cand_dur > 0 and abs(v_dur - effective_dur) < abs(v_dur - cand_dur):
                    is_trimmed_export = True

            for z in zooms:
                s_sec = _adjust_ms_for_trims(float(z.get("startMs", 0)), trims, is_trimmed_export)
                e_sec = _adjust_ms_for_trims(float(z.get("endMs", 0)), trims, is_trimmed_export)
                if s_sec is None and e_sec is None:
                    continue
                if s_sec is None:
                    s_sec = max(0.0, e_sec - 1.5)
                if e_sec is None or e_sec <= s_sec:
                    e_sec = round(s_sec + 2.1, 1)
                beats.append({
                    "start": s_sec,
                    "end": e_sec,
                    "type": "zoom",
                    "label": "镜头特写",
                    "focus": z.get("focus") or {}
                })
        except Exception:
            pass

    if cursor_file and cursor_file.exists():
        try:
            cdata = json.loads(cursor_file.read_text(encoding="utf-8"))
            samples = cdata.get("samples", [])
            clicks = [s for s in samples if s.get("interactionType") in ["down", "click"]]
            last_t = -999.0
            for c in clicks:
                t = _adjust_ms_for_trims(float(c.get("timeMs", 0)), trims, is_trimmed_export)
                if t is None:
                    continue
                if abs(t - last_t) >= 0.3:
                    beats.append({
                        "start": t,
                        "type": "click",
                        "label": "鼠标点击",
                        "cx": round(float(c.get("cx", 0.5)), 2),
                        "cy": round(float(c.get("cy", 0.5)), 2)
                    })
                    last_t = t
        except Exception:
            pass

    beats.sort(key=lambda x: x["start"])
    return beats, match_info


def extract_openscreen_beats(video_path: Path, override_proj: str = None):
    """【V3.3】提取视频相关的 OpenScreen 动作节拍"""
    beats, _ = extract_openscreen_beats_with_info(video_path, override_proj)
    return beats


def _ensure_scene_disk_cache_loaded() -> None:
    global _SCENE_DISK_LOADED
    with _SCENE_CACHE_LOCK:
        if _SCENE_DISK_LOADED:
            return
        _SCENE_DISK_LOADED = True
        if _SCENE_CACHE_FILE.exists():
            try:
                loaded = json.loads(_SCENE_CACHE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if isinstance(v, list):
                            _SCENE_CUTS_CACHE[str(k)] = v
            except Exception:
                pass


def _save_scene_disk_cache() -> None:
    with _SCENE_CACHE_LOCK:
        while len(_SCENE_CUTS_CACHE) > 500:
            _SCENE_CUTS_CACHE.popitem(last=False)
        snapshot = dict(_SCENE_CUTS_CACHE)
    try:
        atomic_write_json(_SCENE_CACHE_FILE, snapshot)
    except Exception:
        pass


def detect_visual_scene_changes(video_path: Path, threshold: float = 0.24, min_gap: float = 3.5) -> list:
    """
    【V4.0 极速视觉场景切换检测 + 磁盘持久化指纹缓存】
    - 长视频 (>45s) 使用 `-skip_frame nokey` 仅解码关键帧（6分38秒 224MB 视频从 >60s 降至 ~1.8s，提速 30x+）；
    - 短视频 (<=45s) 保持 `fps=2` 细粒度扫描（<1s）；
    - 结果持久化至 `DATA_DIR/cache/scene_cuts_cache.json`，重启应用后同视频 <1ms 秒出。
    """
    vp = Path(video_path)
    if not vp.exists() or not shutil.which("ffmpeg"):
        return []
    _ensure_scene_disk_cache_loaded()
    sig = _file_sig(vp)
    cache_key = f"{sig[0]}|{sig[1]}|{sig[2]}|{round(float(threshold), 3)}|{round(float(min_gap), 2)}" if sig else None
    if cache_key:
        hit, cached = _lru_get(_SCENE_CUTS_CACHE, _SCENE_CACHE_LOCK, cache_key)
        if hit:
            return list(cached)
    try:
        v_dur = get_file_duration(vp) or 60.0
        scan_timeout = max(25, min(60, int(v_dur * 0.25)))
        if v_dur > 45.0:
            cmd = [
                "ffmpeg", "-hide_banner", "-skip_frame", "nokey", "-i", str(vp),
                "-an", "-sn", "-dn", "-vf", f"scale=320:-1,select='gt(scene,{threshold})',showinfo",
                "-f", "null", "-"
            ]
        else:
            cmd = [
                "ffmpeg", "-hide_banner", "-i", str(vp),
                "-an", "-sn", "-dn", "-vf", f"fps=2,scale=320:-1,select='gt(scene,{threshold})',showinfo",
                "-f", "null", "-"
            ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=scan_timeout, **hidden_subprocess_kwargs())
        raw_times = []
        for line in (res.stderr or "").splitlines():
            if "pts_time:" in line:
                m = re.search(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)", line)
                if m:
                    t = float(m.group(1))
                    if t >= 2.0:
                        raw_times.append(t)
        filtered = []
        for t in sorted(raw_times):
            if not filtered or (t - filtered[-1]) >= min_gap:
                filtered.append(round(t, 1))
        if cache_key:
            _lru_set(_SCENE_CUTS_CACHE, _SCENE_CACHE_LOCK, cache_key, list(filtered), max_size=500)
            _save_scene_disk_cache()
        return filtered
    except Exception:
        return []


def analyze_telemetry_phases(beats: list, total_duration: float, video_path: Path = None) -> list:
    """
    【V3.2 运镜 + 视觉突变融合分镜引擎】
    根据 OpenScreen 遥测节拍 + FFmpeg 视觉页面切换检测，将视频智能划分为连贯的导演分镜阶段 (Phases)。
    每个阶段包含起始时间、时长、运镜类型、视觉聚焦提示以及严格的字数预算。
    """
    dur = max(5.0, safe_duration(total_duration, 42.5))
    zooms = [b for b in beats if b.get('type') == 'zoom']
    clicks = [b for b in beats if b.get('type') == 'click']
    scene_cuts = detect_visual_scene_changes(video_path) if video_path else []

    if not zooms:
        # 无镜头缩放数据时，若检测到视觉页面切换，优先按视觉切换点切分分镜
        valid_cuts = [t for t in scene_cuts if 2.5 <= t <= dur - 2.5]
        if valid_cuts:
            pts = [0.0] + valid_cuts + [round(dur, 1)]
            phases = []
            for idx in range(len(pts) - 1):
                st, ed = round(pts[idx], 1), round(pts[idx + 1], 1)
                if ed - st < 1.2:
                    continue
                is_first = (idx == 0)
                is_last = (idx == len(pts) - 2)
                p_type = 'intro' if is_first else ('outro' if is_last else 'scene')
                p_label = '开场引入' if is_first else ('结果展示与收尾' if is_last else '画面切换 · 新场景')
                p_hint = '开门见山点出本期操作任务' if is_first else ('展示最终执行结果并收尾' if is_last else '检测到页面跳转或弹窗打开，讲解新画面操作')
                phases.append({
                    'start': st, 'end': ed, 'duration': round(ed - st, 1),
                    'type': p_type, 'label': p_label, 'hint': p_hint,
                    'char_budget': max(12, int(round((ed - st) * 4.2)))
                })
            if phases:
                for idx, p in enumerate(phases):
                    p['index'] = idx + 1
                return phases
        # 兜底生成通用 3-4 分镜
        if dur <= 15:
            phases = [
                {'start': 0.0, 'end': round(dur*0.3, 1), 'duration': round(dur*0.3, 1), 'type': 'intro', 'label': '开场引入', 'hint': '开门见山点出本期操作任务与背景', 'char_budget': max(10, int(dur*0.3*3.8))},
                {'start': round(dur*0.3, 1), 'end': round(dur*0.8, 1), 'duration': round(dur*0.5, 1), 'type': 'action', 'label': '核心功能操作', 'hint': '讲解关键操作步骤与功能体验', 'char_budget': max(15, int(dur*0.5*3.8))},
                {'start': round(dur*0.8, 1), 'end': round(dur, 1), 'duration': round(dur*0.2, 1), 'type': 'outro', 'label': '总结收尾', 'hint': '说明使用效果或体感总结并收尾', 'char_budget': max(8, int(dur*0.2*3.5))}
            ]
        else:
            phases = [
                {'start': 0.0, 'end': 5.0, 'duration': 5.0, 'type': 'intro', 'label': '开场引入', 'hint': '开门见山点出本期演示任务与背景', 'char_budget': 19},
                {'start': 5.0, 'end': round(dur*0.45, 1), 'duration': round(dur*0.45 - 5.0, 1), 'type': 'action', 'label': '定位与入口', 'hint': '找到并进入对应功能模块或页面', 'char_budget': max(15, int((dur*0.45 - 5.0)*3.8))},
                {'start': round(dur*0.45, 1), 'end': round(dur - 6.0, 1), 'duration': round(dur - 6.0 - dur*0.45, 1), 'type': 'action', 'label': '核心功能操作', 'hint': '演示核心操作步骤与交互细节', 'char_budget': max(20, int((dur - 6.0 - dur*0.45)*3.8))},
                {'start': round(dur - 6.0, 1), 'end': round(dur, 1), 'duration': 6.0, 'type': 'outro', 'label': '总结与收尾', 'hint': '总结使用体感与操作效果并收尾', 'char_budget': 22}
            ]
        for idx, p in enumerate(phases):
            p['index'] = idx + 1
        return phases

    # 有 zoom 数据时，按镜头聚类（控制单段合并上限 <= 12s，避免将多处独立特写糊成 30s 大包导致内部失步）
    clusters = []
    for z in sorted(zooms, key=lambda x: x['start']):
        z_start = max(0.0, float(z.get('start', 0)))
        z_end = min(dur, float(z.get('end', z_start + 2.1)))
        cx = z.get('focus', {}).get('cx', 0.5)
        cy = z.get('focus', {}).get('cy', 0.5)
        if (
            not clusters
            or z_start - clusters[-1]['end'] > 1.8
            or (max(clusters[-1]['end'], z_end) - clusters[-1]['start']) > 12.0
        ):
            clusters.append({
                'start': z_start,
                'end': z_end,
                'zooms': [z],
                'avg_cx': cx,
                'avg_cy': cy
            })
        else:
            clusters[-1]['end'] = max(clusters[-1]['end'], z_end)
            clusters[-1]['zooms'].append(z)
            n = len(clusters[-1]['zooms'])
            clusters[-1]['avg_cx'] = (clusters[-1]['avg_cx'] * (n-1) + cx) / n
            clusters[-1]['avg_cy'] = (clusters[-1]['avg_cy'] * (n-1) + cy) / n

    phases = []
    cur_t = 0.0
    for idx, c in enumerate(clusters):
        c_start = c['start']
        c_end = min(dur, c['end'])
        cx = c['avg_cx']
        cy = c['avg_cy']

        loc = '中央区域'
        if cx < 0.35: loc = '左侧导航/菜单'
        elif cx > 0.65 and cy > 0.6: loc = '右下角操作区'
        elif cx > 0.65: loc = '右侧操作面板'
        elif cy < 0.35: loc = '顶部工具栏'

        # 如果两个镜头之间有平视间隙
        if c_start > cur_t + 1.2:
            sub_clicks = [clk for clk in clicks if cur_t <= clk.get('start', 0) < c_start]
            click_desc = f'（含 {len(sub_clicks)} 次交互）' if sub_clicks else ''
            p_dur = c_start - cur_t
            phases.append({
                'start': round(cur_t, 1),
                'end': round(c_start, 1),
                'duration': round(p_dur, 1),
                'type': 'action',
                'label': f'主操作区{click_desc}',
                'hint': '正常全景视角，进行页面功能操作与交互'
            })
            cur_t = c_start

        p_dur = c_end - cur_t
        tag = '开场特写' if cur_t < 2.0 else f'特写聚焦 [{loc}]'
        hint = '开场总览，点出本期操作任务' if cur_t < 2.0 else f'镜头拉近放大至{loc}，突出当前关键动作'
        phases.append({
            'start': round(cur_t, 1),
            'end': round(c_end, 1),
            'duration': round(p_dur, 1),
            'type': 'zoom',
            'label': tag,
            'hint': hint
        })
        cur_t = c_end

    if cur_t < dur - 0.5:
        p_dur = dur - cur_t
        phases.append({
            'start': round(cur_t, 1),
            'end': round(dur, 1),
            'duration': round(p_dur, 1),
            'type': 'outro',
            'label': '结果展示与收尾',
            'hint': '全景视角，展示最终执行结果与状态确认'
        })

    # 【V3.2 视觉场景切换自动补锚点】：对于长度 >= 7.5s 且内部发生页面/弹窗跳变的分镜，自动按画面跳变点拆细
    if scene_cuts:
        refined = []
        for p in phases:
            st, ed = float(p['start']), float(p['end'])
            if ed - st < 7.5:
                refined.append(p)
                continue
            inner_cuts = [t for t in scene_cuts if (st + 3.0) <= t <= (ed - 3.0)]
            if not inner_cuts:
                refined.append(p)
                continue
            sub_pts = [st] + inner_cuts + [ed]
            for s_i in range(len(sub_pts) - 1):
                s0, s1 = round(sub_pts[s_i], 1), round(sub_pts[s_i + 1], 1)
                if s1 - s0 < 1.5:
                    continue
                if s_i == 0:
                    refined.append({
                        **p,
                        'start': s0, 'end': s1, 'duration': round(s1 - s0, 1)
                    })
                else:
                    refined.append({
                        'start': s0, 'end': s1, 'duration': round(s1 - s0, 1),
                        'type': 'scene',
                        'label': '画面切换 · 自动补锚点',
                        'hint': '检测到页面跳转或全屏弹窗切换，自动切分防止跨页串词'
                    })
        phases = refined

    # 为每个阶段计算字数预算（黄金语速 4.2 字/秒）与序号（短过渡镜头如 1.2s 不再虚高保底 12 字）
    for idx, p in enumerate(phases):
        p['index'] = idx + 1
        p['char_budget'] = max(4, int(round(p['duration'] * 4.2)))

    return phases

def extract_openscreen_beats_legacy(video_path: Path):
    return extract_openscreen_beats(video_path)

def generate_script(video_path: Path, duration_sec: float, user_topic: str = "", api_config: dict = None):
    res = adapt_script_to_duration(user_topic, duration_sec, video_path, api_config)
    return res.get("script", "")

def compress_script_to_duration(text: str, duration_sec: float, api_config: dict = None):
    res = adapt_script_to_duration(text, duration_sec, None, api_config)
    return res.get("script", "")

def parse_srt_timestamp(ts_str: str) -> float:
    """将 SRT 时间戳 HH:MM:SS,mmm 解析为浮点秒数"""
    m = re.match(r'^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})$', str(ts_str or '').strip())
    if not m:
        return 0.0
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
    ms = int(m.group(4).ljust(3, '0')[:3])
    return h * 3600.0 + mi * 60.0 + s + ms / 1000.0

def format_srt_timestamp(seconds: float) -> str:
    """将浮点秒数格式化为标准 SRT 时间戳 HH:MM:SS,mmm"""
    sec = max(0.0, float(seconds or 0.0))
    hrs = int(sec // 3600)
    mins = int((sec % 3600) // 60)
    secs = int(sec % 60)
    msecs = int(round((sec - int(sec)) * 1000))
    if msecs >= 1000:
        msecs -= 1000
        secs += 1
        if secs >= 60:
            secs -= 60
            mins += 1
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{msecs:03d}"

def parse_srt_blocks(srt_text: str) -> list:
    """将标准 SRT 文本解析为带序号与时间戳的条目列表（保留多行双语文本行）"""
    blocks = re.split(r'\n\s*\n', str(srt_text or '').strip())
    items = []
    for b in blocks:
        lines = [l.strip() for l in b.splitlines() if l.strip()]
        time_idx = next((i for i, l in enumerate(lines) if '-->' in l), -1)
        if time_idx == -1:
            continue
        time_line = lines[time_idx].replace('.', ',')
        parts = [p.strip() for p in time_line.split('-->')]
        start_sec = parse_srt_timestamp(parts[0]) if len(parts) >= 1 else 0.0
        end_sec = parse_srt_timestamp(parts[1]) if len(parts) >= 2 else start_sec + 1.5
        text_lines = [l for l in lines[time_idx + 1:] if not l.isdigit()]
        text_body = " ".join(text_lines).strip()
        if text_body:
            items.append({
                "index": len(items) + 1,
                "time": time_line,
                "start": start_sec,
                "end": max(start_sec + 0.1, end_sec),
                "text": text_body,
                "lines": text_lines
            })
    return items

def _norm_cjk(s: str) -> str:
    return re.sub(r'[\s\W_]+', '', str(s or ''), flags=re.UNICODE).lower()

def _map_cues_to_paragraphs(cues: list, paras: list) -> list:
    """
    将 SRT 的各个单句条目精准归属到用户以空行分隔的各个分镜段落 (0 .. len(paras)-1)。
    支持单语或双语 SRT（自动提取含中文行或全文比对）。
    """
    if not paras or not cues:
        return [0] * len(cues)
    m = len(paras)
    if m == 1:
        return [0] * len(cues)

    para_norms = [_norm_cjk(p) for p in paras]
    para_lens = [max(1, len(pn)) for pn in para_norms]

    assignments = []
    cur_p = 0
    consumed_in_p = 0

    for idx, c in enumerate(cues):
        # 若为双语字幕，优先取包含中文字符的那一行做原文长度匹配
        c_lines = c.get("lines") or [c.get("text", "")]
        zh_lines = [l for l in c_lines if re.search(r'[\u4e00-\u9fff]', l)]
        match_line = " ".join(zh_lines) if zh_lines else c.get("text", "")
        c_norm = _norm_cjk(match_line)
        c_len = max(1, len(c_norm))

        # 判断当前 cue 是否属于 cur_p 或已进入 cur_p + 1
        while cur_p < m - 1:
            rem_cues = len(cues) - idx
            rem_paras = m - 1 - cur_p
            if rem_cues <= rem_paras:
                cur_p += 1
                consumed_in_p = 0
                continue
            # 若当前段落已消耗超过 88%，或文本直接匹配下一段开头
            next_norm = para_norms[cur_p + 1]
            cur_norm = para_norms[cur_p]
            probe = c_norm[:min(8, len(c_norm))]
            if consumed_in_p > 0 and (
                (probe and next_norm.startswith(probe) and not cur_norm[min(len(cur_norm), consumed_in_p):].startswith(probe))
                or (consumed_in_p >= para_lens[cur_p] * 0.92)
            ):
                cur_p += 1
                consumed_in_p = 0
            else:
                break

        assignments.append(cur_p)
        consumed_in_p += c_len

    return assignments

def _coerce_phase_windows(phases: list, target_count: int, total_duration: float) -> list:
    """将分镜时间窗列表适配到与段落数 target_count 一一对应"""
    valid = []
    for p in (phases or []):
        st = float(p.get("start", 0.0))
        ed = float(p.get("end", st + 3.0))
        if ed > st:
            valid.append([st, ed])
    if not valid:
        dur = max(5.0, float(total_duration or 60.0))
        step = dur / max(1, target_count)
        return [[round(i * step, 2), round((i + 1) * step, 2)] for i in range(target_count)]

    # 确保首尾覆盖
    if total_duration > valid[-1][1]:
        valid[-1][1] = float(total_duration)

    while len(valid) > target_count and len(valid) > 1:
        # 合并最短的相邻分镜
        min_idx = min(range(len(valid) - 1), key=lambda i: (valid[i][1] - valid[i][0]) + (valid[i + 1][1] - valid[i + 1][0]))
        valid[min_idx] = [valid[min_idx][0], valid[min_idx + 1][1]]
        valid.pop(min_idx + 1)

    while len(valid) < target_count:
        # 拆分最长的分镜
        max_idx = max(range(len(valid)), key=lambda i: valid[i][1] - valid[i][0])
        st, ed = valid[max_idx]
        mid = round((st + ed) / 2.0, 2)
        valid[max_idx] = [st, mid]
        valid.insert(max_idx + 1, [mid, ed])

    return valid

def align_tts_to_phases(
    audio_path: Path,
    srt_path: Path,
    script: str,
    phases: list,
    total_duration: float = 0.0,
    cue_anchors: dict = None,
    keep_wav_path: Path = None
) -> dict:
    """
    【V3.0 分镜级闭环时间轴硬锚定引擎 (Phase-Locked Audio & Subtitle Aligner)】
    核心能力：
      1. 彻底消除长视频 TTS 语速偏差导致的滚雪球抢跑/滞后：将每段台词严格锚定在对应分镜的物理时间窗 [p.start, p.end]。
      2. 自动静音等待 (Silence Padding)：若前一段配音比画面先念完，自动插入精确静音等待画面到达下一分镜起点再开口。
      3. 单段智能微变速 (Adaptive Atempo)：若某段配音比该分镜时间窗略长，仅对该段做 1.02x~1.26x 无损变速塞入窗口，绝不挤压后续分镜。
      4. 分镜内句间自然呼吸配速：区分句中逗号（紧凑 0.18~0.28s）与句末句号（吸收分镜内富余时间或对齐子锚点），杜绝句中卡顿与句末长留白。
    """
    audio_path = Path(audio_path)
    srt_path = Path(srt_path)
    if not audio_path.exists() or not srt_path.exists() or not shutil.which("ffmpeg"):
        return {"aligned": False, "reason": "missing_files_or_ffmpeg"}

    raw_srt = srt_path.read_text(encoding="utf-8")
    cues = parse_srt_blocks(raw_srt)
    if not cues:
        return {"aligned": False, "reason": "empty_cues"}

    paras = [p.strip() for p in re.split(r'\n\s*\n', str(script or '').strip()) if p.strip()]
    if not paras:
        paras = ["\n".join(c["text"] for c in cues)]

    windows = _coerce_phase_windows(phases, len(paras), total_duration)
    assignments = _map_cues_to_paragraphs(cues, paras)
    cue_anchors = cue_anchors or {}

    tmp_dir = Path(tempfile.mkdtemp(prefix="openscreen_align_"))
    try:
        src_wav = tmp_dir / "src.wav"
        sr = 24000
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(audio_path), "-ac", "1", "-ar", str(sr), "-sample_fmt", "s16", str(src_wav)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            **hidden_subprocess_kwargs(),
        )

        with wave.open(str(src_wav), "rb") as wf:
            n_frames = wf.getnframes()
            raw_bytes = wf.readframes(n_frames)
        pcm = array.array("h")
        pcm.frombytes(raw_bytes)
        total_samples = len(pcm)

        def _extract_slice(st_sec: float, ed_sec: float) -> array.array:
            i0 = max(0, min(total_samples, int(round(st_sec * sr))))
            i1 = max(i0, min(total_samples, int(round(ed_sec * sr))))
            sl = array.array("h", pcm[i0:i1])
            # 寻找首尾静音边缘外扩 20ms，并用 12ms 渐入渐出消除切音爆音
            fade = min(int(0.012 * sr), len(sl) // 4)
            for k in range(fade):
                gain = k / float(fade)
                sl[k] = int(sl[k] * gain)
                sl[-1 - k] = int(sl[-1 - k] * gain)
            return sl

        def _stretch_slice(samples: array.array, speed_ratio: float, tag: str) -> array.array:
            if abs(speed_ratio - 1.0) < 0.02 or len(samples) < int(0.2 * sr):
                return samples
            spd = max(0.85, min(1.28, float(speed_ratio)))
            in_w = tmp_dir / f"in_{tag}.wav"
            out_w = tmp_dir / f"out_{tag}.wav"
            with wave.open(str(in_w), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(samples.tobytes())
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(in_w), "-af", f"atempo={spd:.4f}", "-ac", "1", "-ar", str(sr), "-sample_fmt", "s16", str(out_w)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                **hidden_subprocess_kwargs(),
            )
            with wave.open(str(out_w), "rb") as wf:
                out_arr = array.array("h")
                out_arr.frombytes(wf.readframes(wf.getnframes()))
            return out_arr

        # 按段落分组 cues
        para_groups = [[] for _ in range(len(windows))]
        for c, p_idx in zip(cues, assignments):
            para_groups[min(len(windows) - 1, max(0, p_idx))].append(c)

        out_pcm = array.array("h")
        new_srt_blocks = []
        phase_metrics = []
        cursor_sec = 0.0

        for p_idx, (w_start, w_end) in enumerate(windows):
            g_cues = para_groups[p_idx]
            if not g_cues:
                continue

            # 提取该分镜内所有单句的原始音频切片
            slices = []
            for c in g_cues:
                sl = _extract_slice(c["start"], c["end"])
                if len(sl) < int(0.15 * sr):
                    sl = array.array("h", [0] * int(0.25 * sr))
                slices.append(sl)

            # 区分句中逗号停顿与句末句号停顿
            base_gaps = []
            is_sentence_end = []
            for i_c, c in enumerate(g_cues[:-1]):
                txt = c["text"].strip()
                if txt.endswith(("。", "！", "？", ".", "!", "?")):
                    base_gaps.append(0.28)
                    is_sentence_end.append(True)
                else:
                    base_gaps.append(0.16)
                    is_sentence_end.append(False)

            # 硬锚定分镜起点：若当前音频游标早于分镜物理起点 w_start，插入静音等待画面！
            first_cue_anchor = cue_anchors.get(g_cues[0]["index"])
            target_p_start = float(first_cue_anchor) if first_cue_anchor is not None else float(w_start)
            waited_sec = 0.0
            if target_p_start > cursor_sec + 0.02:
                waited_sec = round(target_p_start - cursor_sec, 2)
                pad_samples = int(round((target_p_start - cursor_sec) * sr))
                out_pcm.extend([0] * pad_samples)
                cursor_sec = len(out_pcm) / float(sr)

            p_actual_start = round(cursor_sec, 2)
            raw_speech_dur = sum(len(s) / float(sr) for s in slices)
            min_gaps_dur = sum(base_gaps)
            avail_window = max(0.8, float(w_end) - cursor_sec - 0.10)
            applied_speed = 1.0

            # 若该分镜总语音超过可用时间窗，并发对该分镜内各句做轻量无损加速 (1.02x ~ 1.26x)
            if raw_speech_dur + min_gaps_dur > avail_window + 0.15:
                need_spd = (raw_speech_dur) / max(0.5, avail_window - min_gaps_dur * 0.75)
                spd = min(1.26, max(1.0, need_spd))
                if spd > 1.02:
                    applied_speed = round(spd, 2)
                    if len(slices) > 1:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(slices))) as pool:
                            slices = list(pool.map(
                                lambda args: _stretch_slice(args[1], spd, f"p{p_idx}_{args[0]}"),
                                enumerate(slices)
                            ))
                    else:
                        slices = [_stretch_slice(s, spd, f"p{p_idx}_{k}") for k, s in enumerate(slices)]
                    base_gaps = [g * 0.8 for g in base_gaps]
                    raw_speech_dur = sum(len(s) / float(sr) for s in slices)
                    min_gaps_dur = sum(base_gaps)

            # 若分镜时间窗有富余且包含多个完整句子，将富余时间适度分配给句号边界（句中逗号保持紧凑不卡顿）
            slack = avail_window - (raw_speech_dur + min_gaps_dur)
            if slack > 0.35 and len(base_gaps) > 0:
                sent_breaks = sum(1 for flag in is_sentence_end if flag)
                if sent_breaks > 0:
                    add_per_sent = min(1.35, (slack * 0.65) / sent_breaks)
                    for g_i in range(len(base_gaps)):
                        if is_sentence_end[g_i]:
                            base_gaps[g_i] += add_per_sent
                else:
                    add_per_comma = min(0.18, (slack * 0.3) / len(base_gaps))
                    base_gaps = [g + add_per_comma for g in base_gaps]

            # 逐句写入波形并记录精确锁定后的 SRT 时间戳
            for i_c, (c, sl) in enumerate(zip(g_cues, slices)):
                explicit_anchor = cue_anchors.get(c["index"])
                if explicit_anchor is not None and float(explicit_anchor) > cursor_sec + 0.02:
                    pad_samples = int(round((float(explicit_anchor) - cursor_sec) * sr))
                    out_pcm.extend([0] * pad_samples)
                    cursor_sec = len(out_pcm) / float(sr)

                c_start_sec = len(out_pcm) / float(sr)
                out_pcm.extend(sl)
                c_end_sec = len(out_pcm) / float(sr)
                cursor_sec = c_end_sec

                time_str = f"{format_srt_timestamp(c_start_sec)} --> {format_srt_timestamp(c_end_sec)}"
                body_str = "\n".join(c.get("lines") or [c["text"]])
                new_srt_blocks.append(f"{c['index']}\n{time_str}\n{body_str}")

                if i_c < len(base_gaps):
                    # 若下一句有显式锚点，优先让下一句锚点接管等待
                    next_anchor = cue_anchors.get(g_cues[i_c + 1]["index"])
                    gap_sec = base_gaps[i_c]
                    if next_anchor is not None:
                        gap_sec = max(0.14, min(gap_sec, float(next_anchor) - cursor_sec))
                    gap_samples = max(int(0.10 * sr), int(round(gap_sec * sr)))
                    out_pcm.extend([0] * gap_samples)
                    cursor_sec = len(out_pcm) / float(sr)

            phase_metrics.append({
                "phase": p_idx + 1,
                "window_start": round(float(w_start), 1),
                "window_end": round(float(w_end), 1),
                "actual_start": p_actual_start,
                "actual_end": round(cursor_sec, 2),
                "waited_sec": waited_sec,
                "speed": applied_speed,
                "warn": applied_speed >= 1.15,
                "sample_text": g_cues[0]["text"][:28]
            })

        # 导出对齐后的音频与 SRT（若指定 keep_wav_path 则直接保留无损 WAV 供最终视频压制直读，避免 MP3 二次有损编码）
        aligned_wav = Path(keep_wav_path) if keep_wav_path else (tmp_dir / "aligned.wav")
        aligned_wav.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(aligned_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(out_pcm.tobytes())

        subprocess.run(
            ["ffmpeg", "-y", "-i", str(aligned_wav), "-b:a", "192k", str(audio_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            **hidden_subprocess_kwargs(),
        )
        srt_path.write_text("\n\n".join(new_srt_blocks) + "\n", encoding="utf-8")
        return {
            "aligned": True,
            "cues_count": len(new_srt_blocks),
            "phases_count": len(windows),
            "final_audio_duration": round(len(out_pcm) / float(sr), 2),
            "phase_metrics": phase_metrics,
            "wav_path": str(aligned_wav) if keep_wav_path else ""
        }
    except Exception as e:
        return {"aligned": False, "reason": str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

def _extract_json_dict(raw_text: str) -> dict:
    """从大模型返回文本中健壮抽取 JSON 映射字典（兼容 Markdown 代码块、尾随逗号及半截截断 JSON）"""
    text = str(raw_text or "").strip()
    if not text:
        return {}
    candidates = [text]
    m_code = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', text, re.IGNORECASE)
    if m_code:
        candidates.insert(0, m_code.group(1))
    first_brace = text.find('{')
    last_brace = text.rfind('}')
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace:last_brace + 1])

    for cand in candidates:
        for variant in (cand, re.sub(r',\s*\}', '}', cand)):
            try:
                obj = json.loads(variant)
                if isinstance(obj, dict):
                    return {str(k).strip(): str(v).strip() for k, v in obj.items() if v is not None}
            except Exception:
                continue

    # 兜底：若输出在尾部被截断，正则回收已完整生成的 "index": "value" 条目
    recovered = {}
    for k, raw_val in re.findall(r'"(\d+)"\s*:\s*"((?:\\.|[^"\\])*)"', text):
        try:
            recovered[k.strip()] = json.loads(f'"{raw_val}"').strip()
        except Exception:
            recovered[k.strip()] = raw_val.strip()
    return recovered

def _load_bilingual_cache() -> dict:
    global _BILINGUAL_MEM_CACHE
    with _BILINGUAL_CACHE_LOCK:
        if _BILINGUAL_MEM_CACHE is not None:
            return _BILINGUAL_MEM_CACHE
        data = {}
        if _BILINGUAL_CACHE_FILE.exists():
            try:
                loaded = json.loads(_BILINGUAL_CACHE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        _BILINGUAL_MEM_CACHE = data
        return _BILINGUAL_MEM_CACHE


def _bilingual_cache_key(lang_label: str, model: str, text: str) -> str:
    raw = f"{lang_label}\0{model}\0{text.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _save_bilingual_cache_entries(new_entries: dict) -> None:
    if not new_entries:
        return
    with _BILINGUAL_CACHE_LOCK:
        cache = _BILINGUAL_MEM_CACHE if _BILINGUAL_MEM_CACHE is not None else {}
        cache.update(new_entries)
        # 限制上限 4000 条防止无限增长
        if len(cache) > 4000:
            drop_keys = list(cache.keys())[: len(cache) - 4000]
            for dk in drop_keys:
                cache.pop(dk, None)
        snapshot = dict(cache)
    try:
        atomic_write_json(_BILINGUAL_CACHE_FILE, snapshot)
    except Exception:
        pass


def translate_srt_bilingual(
    srt_text: str,
    target_lang: str = "English",
    bilingual_order: str = "orig_top",
    api_config: dict = None
) -> tuple:
    """
    【V4.0 并发批处理 + 持久化译文缓存】
    基于当前绑定的 AI 大模型，将单语 SRT 字幕并发批量翻译为双语对照字幕：
      - 命中本地持久化译文缓存的条目 0ms 直接复用，修改样式/局部重出片零重复等待；
      - 未命中条目按每批 10 条使用 4 并发线程加速，并内置截断/缺键自动拆细补翻。
    返回: (bilingual_srt_text, bilingual_items, warning_msg)
    """
    items = parse_srt_blocks(srt_text)
    if not items:
        return srt_text, [], "字幕内容为空，无法生成双语字幕"

    cfg = api_config if isinstance(api_config, dict) else load_llm_config()
    api_key = str(cfg.get("apiKey") or "").strip()
    if not api_key:
        fallback_items = [{"index": it["index"], "time": it["time"], "primary": it["text"], "secondary": ""} for it in items]
        return srt_text, fallback_items, "未配置大模型 API Key，双语字幕已跳过并保留单语"

    lang_label = str(target_lang or "English").strip() or "English"
    model_name = str(cfg.get("model") or "deepseek-chat").strip() or "deepseek-chat"
    sys_prompt = (
        f"你是一名资深的软件操作教程本地化字幕专家。请将用户提供的编号字幕列表逐条翻译为自然、地道、精炼易读的【{lang_label}】字幕。\n"
        f"要求：\n"
        f"1. 字幕体风格：译文应简洁口语化、自然流畅，适合视频底部双语展示，避免冗长书面从句。\n"
        f"2. 专有名词保护：产品名称、英文缩写及技术术语（如 ASC、AI、SaaS、UI、API、PC、TTS 等）请保持原始大写或规范拼写。\n"
        f"3. 严格映射输出：必须且仅输出一个合法的 JSON 对象，Key 为对应字幕的编号字符串（如 \"1\", \"2\"），Value 为对应的 {lang_label} 译文字符串；编号与条目数量必须与输入 100% 一一对应，不要合并或遗漏任何一条。"
    )

    translations = {}
    trans_lock = threading.Lock()
    new_cache_entries = {}
    last_err = [""]

    # 1. 先检查持久化译文缓存
    disk_cache = _load_bilingual_cache()
    uncached_items = []
    with _BILINGUAL_CACHE_LOCK:
        for it in items:
            ck = _bilingual_cache_key(lang_label, model_name, it["text"])
            hit_val = disk_cache.get(ck)
            if hit_val:
                translations[str(it["index"])] = str(hit_val)
            else:
                uncached_items.append(it)

    def _call_batch(batch_items: list, max_tokens: int, timeout: int) -> tuple:
        payload_dict = {str(it["index"]): it["text"] for it in batch_items}
        user_prompt = (
            f"请将以下 {len(batch_items)} 条软件教程字幕结合上下文翻译为【{lang_label}】，并严格以 JSON 对象格式返回：\n"
            f"{json.dumps(payload_dict, ensure_ascii=False, indent=2)}"
        )
        raw_res, err = call_llm_api(
            user_prompt,
            sys_prompt,
            cfg,
            max_tokens=max_tokens,
            timeout=timeout,
            temperature=0.2
        )
        if raw_res:
            parsed = _extract_json_dict(raw_res)
            if parsed:
                return parsed, ""
            return {}, "模型未返回有效 JSON 译文结构"
        return {}, (err or "大模型调用失败")

    def _translate_with_split(batch_items: list, depth: int = 0):
        if not batch_items:
            return
        max_tok = 4096 if len(batch_items) > 4 else 2048
        parsed, err = _call_batch(batch_items, max_tokens=max_tok, timeout=75)
        if not parsed:
            time.sleep(0.8)
            parsed, err = _call_batch(batch_items, max_tokens=max_tok, timeout=75)
        if parsed:
            text_by_idx = {str(it["index"]): it["text"] for it in batch_items}
            with trans_lock:
                for k, v in parsed.items():
                    clean_v = str(v or "").replace("\n", " ").strip()
                    if clean_v and not translations.get(k):
                        translations[k] = clean_v
                        if k in text_by_idx:
                            new_cache_entries[_bilingual_cache_key(lang_label, model_name, text_by_idx[k])] = clean_v
        elif err:
            with trans_lock:
                last_err[0] = err

        with trans_lock:
            missing = [it for it in batch_items if not translations.get(str(it["index"]))]
        if not missing or depth >= 2:
            return

        sub_size = 4 if len(missing) > 4 else 1
        for s in range(0, len(missing), sub_size):
            _translate_with_split(missing[s:s + sub_size], depth=depth + 1)

    # 2. 对未命中的字幕分批并发翻译（最多 4 并发，避免触发第三方限流同时提速 3~4x）
    if uncached_items:
        chunk_size = 10
        batches = [uncached_items[i:i + chunk_size] for i in range(0, len(uncached_items), chunk_size)]
        if len(batches) == 1:
            _translate_with_split(batches[0], depth=0)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(batches))) as pool:
                futs = [pool.submit(_translate_with_split, b, 0) for b in batches]
                for fut in futs:
                    fut.result()
        _save_bilingual_cache_entries(new_cache_entries)

    bilingual_items = []
    srt_blocks = []
    translated_count = 0

    for it in items:
        idx_str = str(it["index"])
        orig_text = it["text"]
        trans_text = str(translations.get(idx_str, "")).replace("\n", " ").strip()
        if trans_text:
            translated_count += 1

        if bilingual_order == "trans_top" and trans_text:
            primary_line = trans_text
            secondary_line = orig_text
        else:
            primary_line = orig_text
            secondary_line = trans_text

        bilingual_items.append({
            "index": it["index"],
            "time": it["time"],
            "primary": primary_line,
            "secondary": secondary_line
        })

        if secondary_line:
            srt_blocks.append(f"{it['index']}\n{it['time']}\n{primary_line}\n{secondary_line}")
        else:
            srt_blocks.append(f"{it['index']}\n{it['time']}\n{primary_line}")

    bilingual_srt = "\n\n".join(srt_blocks) + "\n"
    warning_msg = ""
    if translated_count == 0:
        warning_msg = f"双语翻译未成功 ({last_err[0]})，已安全回退为单语字幕"
    elif translated_count < len(items):
        warning_msg = f"部分字幕翻译缺失 ({translated_count}/{len(items)} 条已译)，其余条目已保留原文"

    return bilingual_srt, bilingual_items, warning_msg

def _srt_time_to_ass(ts: str) -> str:
    """将 SRT 时间戳 HH:MM:SS,mmm 转为 ASS 格式 H:MM:SS.cs"""
    m = re.match(r'^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})$', ts.strip())
    if not m:
        return "0:00:00.00"
    h = int(m.group(1))
    mi = int(m.group(2))
    s = int(m.group(3))
    ms_str = m.group(4).ljust(3, '0')[:3]
    cs = min(99, round(int(ms_str) / 10))
    return f"{h}:{mi:02d}:{s:02d}.{cs:02d}"

def _escape_ass_text(text: str) -> str:
    """转义文本中的花括号与反斜杠，避免误触发 ASS 样式标签解析"""
    t = str(text or "").replace("\\", "/").replace("{", "(").replace("}", ")")
    return re.sub(r'\s+', ' ', t).strip()

def compute_dock_height(video_h: int, is_bilingual: bool = True) -> int:
    """【V3.6 瘦身独立字幕槽高度计算】1080p 下双语精确 96px (-37%)，单语精确 64px (-44%)，保证为偶数像素"""
    vh = max(240, int(video_h or 1080))
    ratio = 0.089 if is_bilingual else 0.060
    min_h = 76 if is_bilingual else 56
    return max(min_h, int(round((vh * ratio) / 2.0)) * 2)


def build_bilingual_ass(
    bilingual_items: list,
    font_name: str,
    font_size: float = 10.5,
    margin_v: int = 18,
    dock_mode: bool = False,
    video_w: int = 0,
    video_h: int = 0,
    dock_h: int = 0
) -> str:
    """
    构建电影级单/双语分级排版 ASS 字幕文件：
    - 常规覆盖模式：清晰纯白 + 细腻深色半透明底框（384x288 虚拟分辨率，与 FFmpeg 默认 SRT 尺度一致）
    - 【V3.6 96px 瘦身独立字幕槽模式 (dock_mode=True)】：
      当提供真实 video_w / video_h / dock_h 时，启用 1:1 真实像素坐标系 + 垂直绝对居中 (\\an5\\pos)，
      无论 1 行单语、2 行双语还是极端 3 行折行长句，均稳稳居于黑条正中，零遮挡、不越界、上下不空旷。
    """
    raw_fs = max(7.0, float(font_size or 10.5))
    safe_font = str(font_name or "PingFang SC").replace(",", " ")

    use_real_px_dock = bool(dock_mode and video_w > 0 and video_h > 0 and dock_h > 0)
    if use_real_px_dock:
        total_h = int(video_h) + int(dock_h)
        cx = int(video_w) // 2
        cy = int(video_h) + int(dock_h) // 2
        scale = float(video_h) / 1080.0
        fs_ratio = max(0.85, min(1.14, raw_fs / 10.5))
        has_any_secondary = any(str(it.get("secondary") or "").strip() for it in bilingual_items)
        if has_any_secondary:
            main_fs = max(18, int(round(31 * scale * fs_ratio)))
            sub_fs = max(15, int(round(26 * scale * fs_ratio)))
        else:
            main_fs = max(20, int(round(32 * scale * fs_ratio)))
            sub_fs = max(16, int(round(26 * scale * fs_ratio)))
        margin_lr = max(24, int(round(int(video_w) * 0.025)))
        play_res_x = int(video_w)
        play_res_y = total_h
        style_line = (
            f"Style: Default,{safe_font},{main_fs},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,0.6,1.2,5,{margin_lr},{margin_lr},0,1\n\n"
        )
    else:
        play_res_x = 384
        play_res_y = 288
        main_fs = round(min(9.4, raw_fs * 0.88), 1) if dock_mode else raw_fs
        sub_fs = round(max(6.2, main_fs * 0.80), 1)
        safe_margin_v = 5 if dock_mode else max(10, int(margin_v or 18))
        if dock_mode:
            style_line = (
                f"Style: Default,{safe_font},{main_fs},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
                f"0,0,0,0,100,100,0,0,1,0.3,0.6,2,16,16,{safe_margin_v},1\n\n"
            )
        else:
            style_line = (
                f"Style: Default,{safe_font},{main_fs},&H00FFFFFF,&H00FFFFFF,&HFF000000,&H75000000,"
                f"0,0,0,0,100,100,0,0,4,0,2.2,2,14,14,{safe_margin_v},1\n\n"
            )

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {play_res_x}\n"
        f"PlayResY: {play_res_y}\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        + style_line +
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events = []
    pos_prefix = f"{{\\an5\\pos({cx},{cy})}}" if use_real_px_dock else ""
    for item in bilingual_items:
        time_range = str(item.get("time") or "")
        if "-->" not in time_range:
            continue
        start_raw, end_raw = [part.strip() for part in time_range.split("-->", 1)]
        start_ass = _srt_time_to_ass(start_raw)
        end_ass = _srt_time_to_ass(end_raw)
        primary = _escape_ass_text(item.get("primary", ""))
        secondary = _escape_ass_text(item.get("secondary", ""))
        if not primary and not secondary:
            continue

        if secondary:
            # 副行采用柔和浅银蓝（ASS BGR: &H00EDE4D8&）
            line_text = f"{pos_prefix}{primary}\\N{{\\fs{sub_fs}\\c&H00EDE4D8&}}{secondary}"
        else:
            line_text = f"{pos_prefix}{primary}"
        events.append(f"Dialogue: 0,{start_ass},{end_ass},Default,,0,0,0,,{line_text}")

    return header + "\n".join(events) + "\n"


def generate_sync_check_grid(
    video_path: Path,
    phase_metrics: list,
    out_jpg: Path,
    max_panels: int = 12
) -> dict:
    """
    【V3.2 导出前音画同步自检九宫格】
    在最终压制好的成片上，抽取每个分镜起点的画面帧（已自带烧录字幕），拼成一张高清巡检拼图。
    """
    vp = Path(video_path)
    out_jpg = Path(out_jpg)
    if not vp.exists() or not shutil.which("ffmpeg") or not phase_metrics:
        return {"generated": False, "reason": "missing_inputs"}

    # 若分镜超过 max_panels，均匀采样覆盖首尾
    selected = list(phase_metrics)
    if len(selected) > max_panels:
        step = (len(selected) - 1) / float(max_panels - 1)
        idxs = sorted(set(int(round(i * step)) for i in range(max_panels)))
        selected = [selected[i] for i in idxs]

    tmp_dir = Path(tempfile.mkdtemp(prefix="openscreen_grid_"))
    try:
        def _grab_grid_panel(pm):
            ts = max(0.2, float(pm.get("actual_start", pm.get("window_start", 0.0))) + 0.6)
            p_num = pm.get("phase", 1)
            spd = pm.get("speed", 1.0)
            warn = pm.get("warn", False)
            frame_p = tmp_dir / f"p{p_num:02d}.jpg"
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-ss", f"{ts:.2f}", "-i", str(vp), "-an", "-sn", "-dn", "-frames:v", "1", "-q:v", "4", str(frame_p)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                    **hidden_subprocess_kwargs(),
                )
            except Exception:
                return None
            if frame_p.exists():
                m, s = divmod(int(ts), 60)
                badge = f"P{p_num} {m:02d}:{s:02d} ({spd:.2f}x)" + (" !" if warn else "")
                return (frame_p, badge, warn)
            return None

        workers = min(6, max(1, os.cpu_count() or 4), len(selected))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            frame_files = [item for item in pool.map(_grab_grid_panel, selected) if item is not None]

        if not frame_files:
            return {"generated": False, "reason": "no_frames_extracted"}

        # 优先使用 Pillow 拼图（带清晰角标），无 Pillow 时用 FFmpeg xstack/tile 兜底
        try:
            from PIL import Image, ImageDraw
            cols = 3 if len(frame_files) >= 3 else len(frame_files)
            rows = (len(frame_files) + cols - 1) // cols
            tw, th = 640, 360
            sheet = Image.new("RGB", (cols * tw, rows * th), (18, 20, 24))
            draw = ImageDraw.Draw(sheet)
            for idx, (fp, badge, warn) in enumerate(frame_files):
                im = Image.open(fp).convert("RGB").resize((tw, th))
                x = (idx % cols) * tw
                y = (idx // cols) * th
                sheet.paste(im, (x, y))
                bg_col = (180, 45, 30) if warn else (15, 23, 42)
                fg_col = (255, 240, 120) if warn else (74, 222, 128)
                draw.rectangle([x + 10, y + 10, x + 220, y + 40], fill=bg_col)
                draw.text((x + 18, y + 18), badge, fill=fg_col)
            out_jpg.parent.mkdir(parents=True, exist_ok=True)
            sheet.save(str(out_jpg), quality=86)
            return {"generated": True, "path": str(out_jpg), "panels": len(frame_files)}
        except ImportError:
            # FFmpeg tile fallback
            cols = 3 if len(frame_files) >= 3 else len(frame_files)
            rows = (len(frame_files) + cols - 1) // cols
            # 重命名为连续序列供 image2 读取
            seq_dir = tmp_dir / "seq"
            seq_dir.mkdir(exist_ok=True)
            for i, (fp, _, _) in enumerate(frame_files, 1):
                shutil.copyfile(fp, seq_dir / f"f_{i:03d}.jpg")
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(seq_dir / "f_%03d.jpg"),
                    "-vf", f"scale=640:360,tile={cols}x{rows}",
                    "-frames:v", "1", "-q:v", "3", str(out_jpg)
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=True,
                **hidden_subprocess_kwargs(),
            )
            return {"generated": True, "path": str(out_jpg), "panels": len(frame_files)}
    except Exception as e:
        return {"generated": False, "reason": str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

