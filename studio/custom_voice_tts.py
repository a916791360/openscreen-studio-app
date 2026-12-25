#!/usr/bin/env python3
# Copyright (c) 2026 杨冉 (https://github.com/a916791360)
# SPDX-License-Identifier: MIT
"""
OpenScreen Studio 专属音色高保真合成与时间轴对齐引擎
Copyright (c) 2026 杨冉 (https://github.com/a916791360)
SPDX-License-Identifier: MIT
- 基于 F5-TTS 内存级自适应神经推理
- 独创【原文原生时间轴对齐 (Verbatim Native Alignment)】：
  杜绝传统 ASR 语音识别带来的同音错别字（如将“工单”识别为“供丹”）与吞字漏字问题，
  100% 忠实还原用户输入的原文，毫秒级音画同步。
- 内置广播级人声母带增强链（Vocal Master Chain）。
"""

import argparse
import glob
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path
import numpy as np
from subproc_utils import hidden_subprocess_kwargs

# 动态确保当前虚拟环境 site-packages 在优先搜索路径 (同时兼容 macOS/Linux 与 Windows)
BASE_DIR = Path(__file__).resolve().parent
for vname in [".venv_tts", ".venv"]:
    vdir = BASE_DIR / vname
    if vdir.exists():
        for sp in vdir.glob("lib/python*/site-packages"):
            if str(sp) not in sys.path:
                sys.path.insert(0, str(sp))
        win_sp = vdir / "Lib" / "site-packages"
        if win_sp.exists() and str(win_sp) not in sys.path:
            sys.path.insert(0, str(win_sp))

import soundfile as sf
import torch
import torchaudio

# Monkeypatch torchaudio.load / save with soundfile (规避 macOS torchcodec 动态库加载冲突)
def _safe_load_audio(filepath, *args, **kwargs):
    data, sr = sf.read(filepath)
    t = torch.from_numpy(data).float()
    return (t.unsqueeze(0) if t.ndim == 1 else t.t()), sr

def _safe_save_audio(filepath, tensor, sample_rate, *args, **kwargs):
    data = tensor.squeeze().cpu().numpy()
    sf.write(filepath, data, sample_rate)

torchaudio.load = _safe_load_audio
torchaudio.save = _safe_save_audio

from importlib.resources import files
from omegaconf import OmegaConf
from hydra.utils import get_class
from cached_path import cached_path
from f5_tts.infer.utils_infer import load_model, load_vocoder, infer_process, preprocess_ref_audio_text
from f5_tts.model import DiT

_DATA_DIR_ENV = os.environ.get("OPENSCREEN_STUDIO_DATA_DIR", "").strip()
DATA_DIR = Path(_DATA_DIR_ENV) if _DATA_DIR_ENV else BASE_DIR
CUSTOM_VOICE_DIR = DATA_DIR / "custom_voice"
SEG_CACHE_DIR = DATA_DIR / "cache" / "tts_segments"
DEFAULT_REF_AUDIO = CUSTOM_VOICE_DIR / "ref_clip_engineer.wav"
DEFAULT_REF_TEXT = "工程师接单后，移动端会立即收到推送提醒，包括精准的客户地址。"
_SEG_CACHE_MAX_FILES = 600


def _hf_hub_cache_dirs() -> list:
    dirs = []
    for env_k in ("HUGGINGFACE_HUB_CACHE", "HF_HUB_CACHE"):
        v = os.environ.get(env_k, "").strip()
        if v:
            dirs.append(Path(v))
    hf_home = os.environ.get("HF_HOME", "").strip()
    if hf_home:
        dirs.append(Path(hf_home) / "hub")
    dirs.append(Path.home() / ".cache" / "huggingface" / "hub")
    seen = set()
    out = []
    for d in dirs:
        k = str(d)
        if k not in seen and d.is_dir():
            seen.add(k)
            out.append(d)
    return out


def _find_local_f5_assets() -> tuple:
    """检查本机 HF 缓存是否已完整存放 F5-TTS 与 Vocos 权重；命中则离线直读，0 网络等待。"""
    ckpt_local = ""
    vocos_local = ""
    for hub in _hf_hub_cache_dirs():
        if not ckpt_local:
            for cand in sorted(glob.glob(str(hub / "models--SWivid--F5-TTS/snapshots/*/F5TTS_Base/model_1200000.safetensors")), reverse=True):
                if Path(cand).is_file() and Path(cand).stat().st_size > 10_000_000:
                    ckpt_local = cand
                    break
        if not vocos_local:
            for snap in sorted(glob.glob(str(hub / "models--charactr--vocos-mel-24khz/snapshots/*")), reverse=True):
                sp = Path(snap)
                if (sp / "config.yaml").is_file() and (sp / "pytorch_model.bin").is_file():
                    vocos_local = str(sp)
                    break
    return ckpt_local, vocos_local


def _compute_ref_signature(ref_audio: Path, ref_text: str) -> str:
    h = hashlib.sha256()
    try:
        h.update(ref_audio.read_bytes())
    except Exception:
        h.update(str(ref_audio).encode("utf-8"))
    h.update(b"\0")
    h.update(str(ref_text or "").strip().encode("utf-8"))
    return h.hexdigest()[:16]


def _compute_polyphone_signature() -> str:
    """将内置多音字表与用户自定义词典内容纳入分段波形缓存指纹，改完多音字后自动失效旧错音缓存"""
    h = hashlib.sha256()
    try:
        from pronunciation_dict import BUILTIN_POLYPHONE_PINYIN, DU1_WHITELIST
        h.update(str(sorted(BUILTIN_POLYPHONE_PINYIN.items())).encode("utf-8"))
        h.update(str(sorted(DU1_WHITELIST.items())).encode("utf-8"))
    except Exception:
        pass
    custom_p = DATA_DIR / "pronunciation_custom.json"
    try:
        if custom_p.is_file():
            h.update(custom_p.read_bytes())
    except Exception:
        pass
    return h.hexdigest()[:12]


def _prune_segment_cache() -> None:
    try:
        if not SEG_CACHE_DIR.exists():
            return
        files_list = list(SEG_CACHE_DIR.glob("*.wav"))
        if len(files_list) <= _SEG_CACHE_MAX_FILES:
            return
        files_list.sort(key=lambda p: p.stat().st_mtime)
        for stale in files_list[: len(files_list) - _SEG_CACHE_MAX_FILES]:
            stale.unlink(missing_ok=True)
    except Exception:
        pass

def get_optimal_device() -> str:
    try:
        if sys.platform == "darwin" and torch.backends.mps.is_available():
            return "mps"
        elif torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    return "cpu"

def format_timestamp(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    msecs = int(round((seconds - int(seconds)) * 1000))
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{msecs:03d}"

from pronunciation_dict import (
    install_f5_tts_polyphone_patch,
    normalize_chinese_numbers_for_tts,
)

def normalize_text_for_tts(seg_text: str) -> str:
    """【V3.5】仅将中文语境数字转为汉字读法，多音字交由底层 convert_char_to_pinyin 精准拼音补丁处理（零生造词、字幕原样保留）"""
    return normalize_chinese_numbers_for_tts(seg_text)


def split_script_into_segments(text: str):
    """
    智能将用户文案切分为适合字幕展示的单句/分镜，
    既保留用户手动换行意图，又兼顾字幕单行可读性与 F5-TTS 推理合并效率。
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    segments = []
    for l in lines:
        if len(l) > 36:
            # 依标点自然断句，避免切成十余字的碎片导致推理次数翻倍
            sub = re.split(r'([，,。；;！!？?]+)', l)
            buf = ""
            for p in sub:
                buf += p
                if re.match(r'[，,。；;！!？?]+', p) and len(buf) >= 20:
                    segments.append(buf.strip())
                    buf = ""
            if buf.strip():
                tail = buf.strip()
                if segments and len(tail) < 10 and len(segments[-1]) + len(tail) <= 42:
                    segments[-1] = segments[-1] + tail
                else:
                    segments.append(tail)
        else:
            segments.append(l)
    return segments

class F5TTSEngine:
    """
    【V4.0 可复用常驻推理引擎】
    - 模型与 Vocoder 只加载一次常驻内存（支持本地 HF 缓存离线直读，免联网校验）；
    - 参考音频预处理按指纹内存缓存；
    - 逐句音频结果按内容指纹落盘缓存，局部改稿重出片直接复用未改段落（提速 10x~30x）。
    """

    def __init__(self):
        self.device = None
        self.vocoder = None
        self.ema_model = None
        self._ref_cache = {}
        self._polyphone_mtime = -1.0

    def _ensure_polyphone_patch(self) -> None:
        custom_dict_p = DATA_DIR / "pronunciation_custom.json"
        try:
            cur_mtime = custom_dict_p.stat().st_mtime if custom_dict_p.exists() else 0.0
        except Exception:
            cur_mtime = 0.0
        if cur_mtime != self._polyphone_mtime:
            try:
                patched_cnt = install_f5_tts_polyphone_patch()
                self._polyphone_mtime = cur_mtime
                print(f"🗣️ [V3.5] 已激活软件教程多音字精准拼音纠偏引擎 (生效词条: {patched_cnt} 条)", flush=True)
            except Exception as pe:
                print(f"⚠️ 多音字拼音引擎挂载跳过: {pe}", flush=True)

    def ensure_loaded(self) -> str:
        self._ensure_polyphone_patch()
        if self.ema_model is not None and self.vocoder is not None:
            return self.device

        self.device = get_optimal_device()
        print(f"🎙️ [1/3] 正在加载 F5-TTS 专属模型 (设备: {self.device})...", flush=True)
        model_cfg = OmegaConf.load(str(files("f5_tts").joinpath("configs/F5TTS_Base.yaml")))
        model_cls = get_class(f"f5_tts.model.{model_cfg.model.backbone}")
        model_arc = model_cfg.model.arch

        ckpt_local, vocos_local = _find_local_f5_assets()
        if ckpt_local and vocos_local:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            ckpt_file = ckpt_local
            self.vocoder = load_vocoder(vocoder_name="vocos", is_local=True, local_path=vocos_local, device=self.device)
        else:
            ckpt_file = ckpt_local or str(cached_path("hf://SWivid/F5-TTS/F5TTS_Base/model_1200000.safetensors"))
            if vocos_local:
                self.vocoder = load_vocoder(vocoder_name="vocos", is_local=True, local_path=vocos_local, device=self.device)
            else:
                self.vocoder = load_vocoder(vocoder_name="vocos", is_local=False, local_path="", device=self.device)

        self.ema_model = load_model(model_cls, model_arc, ckpt_file, mel_spec_type="vocos", device=self.device)
        return self.device

    def _get_preprocessed_ref(self, ref_sig: str, ref_audio: Path, ref_text: str) -> tuple:
        cached = self._ref_cache.get(ref_sig)
        if cached:
            pre_audio, pre_text = cached
            if pre_audio and Path(pre_audio).is_file():
                return pre_audio, pre_text
        pre_ref_audio, pre_ref_text = preprocess_ref_audio_text(str(ref_audio), ref_text)
        if len(self._ref_cache) > 16:
            self._ref_cache.clear()
        self._ref_cache[ref_sig] = (pre_ref_audio, pre_ref_text)
        return pre_ref_audio, pre_ref_text

    def synthesize(
        self,
        text: str,
        output_audio: Path,
        output_srt: Path,
        speed: float = 1.0,
        ref_audio: Path = None,
        ref_text: str = None,
        nfe_step: int = 16,
    ) -> dict:
        t0 = time.time()
        output_audio = Path(output_audio)
        output_srt = Path(output_srt)
        output_audio.parent.mkdir(parents=True, exist_ok=True)
        SEG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        temp_wav = output_audio.with_suffix(".raw.wav")

        active_ref_audio = Path(ref_audio) if ref_audio else DEFAULT_REF_AUDIO
        active_ref_text = ref_text if ref_text is not None else DEFAULT_REF_TEXT
        nfe_val = max(8, min(32, int(nfe_step or 16)))
        ref_sig = _compute_ref_signature(active_ref_audio, active_ref_text)
        poly_sig = _compute_polyphone_signature()
        segments = split_script_into_segments(text)

        # 检查是否所有分段全部命中磁盘波形缓存（全部命中甚至无需加载模型！）
        seg_plan = []
        all_cached = True
        for seg_text in segments:
            tts_text = normalize_text_for_tts(seg_text)
            seg_key = hashlib.sha256(f"{ref_sig}|{poly_sig}|{speed:.3f}|{nfe_val}|{tts_text}".encode("utf-8")).hexdigest()[:24]
            cache_wav = SEG_CACHE_DIR / f"{seg_key}.wav"
            hit = cache_wav.is_file() and cache_wav.stat().st_size > 200
            if not hit:
                all_cached = False
            seg_plan.append((seg_text, tts_text, cache_wav, hit))

        pre_ref_audio, pre_ref_text = None, None
        if not all_cached:
            self.ensure_loaded()
            pre_ref_audio, pre_ref_text = self._get_preprocessed_ref(ref_sig, active_ref_audio, active_ref_text)

        print(f"✨ [2/3] 开始逐句精准合成与原生字轨时间轴锚定 (共 {len(segments)} 段)...", flush=True)

        waves = []
        srt_lines = []
        current_time = 0.0
        target_sr = 24000
        pause_sec = 0.18
        cached_hits = 0

        with torch.inference_mode():
            for idx, (seg_text, tts_text, cache_wav, hit) in enumerate(seg_plan):
                wave = None
                sr = target_sr
                if hit:
                    try:
                        data, sr_read = sf.read(str(cache_wav), dtype="float32")
                        if data is not None and len(data) > 0:
                            wave = data if data.ndim == 1 else data[:, 0]
                            sr = int(sr_read)
                            cached_hits += 1
                    except Exception:
                        wave = None

                if wave is None:
                    if self.ema_model is None:
                        self.ensure_loaded()
                    if pre_ref_audio is None:
                        pre_ref_audio, pre_ref_text = self._get_preprocessed_ref(ref_sig, active_ref_audio, active_ref_text)
                    print(f"   [{idx + 1}/{len(segments)}] 正在生成: {seg_text[:24]}...", flush=True)
                    wave, sr, _ = infer_process(
                        pre_ref_audio,
                        pre_ref_text,
                        tts_text,
                        self.ema_model,
                        self.vocoder,
                        mel_spec_type="vocos",
                        nfe_step=nfe_val,
                        speed=speed,
                        device=self.device,
                    )
                    try:
                        tmp_c = cache_wav.with_suffix(".tmp.wav")
                        sf.write(str(tmp_c), wave, sr)
                        os.replace(str(tmp_c), str(cache_wav))
                    except Exception:
                        pass

                target_sr = sr
                dur = len(wave) / float(target_sr)
                start_ts = current_time
                end_ts = current_time + dur

                srt_lines.append(
                    f"{idx + 1}\n{format_timestamp(start_ts)} --> {format_timestamp(end_ts)}\n{seg_text}\n"
                )
                waves.append(wave)
                pause_samples = np.zeros(int(pause_sec * target_sr), dtype=wave.dtype)
                waves.append(pause_samples)
                current_time = end_ts + pause_sec

        final_wave = np.concatenate(waves) if waves else np.zeros(int(0.2 * target_sr), dtype=np.float32)
        sf.write(str(temp_wav), final_wave, target_sr)

        output_srt.write_text("\n".join(srt_lines) + "\n", encoding="utf-8")
        print(f"✅ 原生字幕时间轴已对齐 (共 {len(segments)} 条, 命中缓存 {cached_hits} 条): {output_srt}", flush=True)

        print("🎵 [3/3] 正在通过广播级人声母带链增强清晰度并压制 MP3...", flush=True)
        vocal_master_filter = (
            "highpass=f=80,"
            "equalizer=f=3200:t=q:w=1.2:g=3.2,"
            "treble=g=4.5:f=6500,"
            "compand=attacks=0.03:decays=0.3:points=-80/-80|-40/-28|-20/-12|0/-5:soft-knee=6,"
            "loudnorm=I=-16:TP=-1.5:LRA=8"
        )
        ffmpeg_cmd = [
            "ffmpeg", "-y",
            "-i", str(temp_wav),
            "-af", vocal_master_filter,
            "-b:a", "192k",
            str(output_audio),
        ]
        subprocess.run(
            ffmpeg_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            **hidden_subprocess_kwargs(),
        )
        if temp_wav.exists():
            temp_wav.unlink(missing_ok=True)

        _prune_segment_cache()
        try:
            if self.device == "mps" and hasattr(torch, "mps") and hasattr(torch.mps, "empty_cache"):
                torch.mps.empty_cache()
            elif self.device == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

        elapsed = round(time.time() - t0, 2)
        print(f"🎉 专属配音成片音频已完成 ({elapsed}s, 缓存 {cached_hits}/{len(segments)}): {output_audio}", flush=True)
        return {
            "device": self.device or "cache",
            "total_segments": len(segments),
            "cached_segments": cached_hits,
            "elapsed_sec": elapsed,
        }


_DEFAULT_ENGINE = None


def synthesize_custom_voice(
    text: str,
    output_audio: Path,
    output_srt: Path,
    speed: float = 1.0,
    ref_audio: Path = None,
    ref_text: str = None,
    nfe_step: int = 16,
):
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        _DEFAULT_ENGINE = F5TTSEngine()
    return _DEFAULT_ENGINE.synthesize(
        text=text,
        output_audio=output_audio,
        output_srt=output_srt,
        speed=speed,
        ref_audio=ref_audio,
        ref_text=ref_text,
        nfe_step=nfe_step,
    )

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--text", required=True)
    parser.add_argument("--output-audio", required=True)
    parser.add_argument("--output-srt", required=True)
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--ref-audio", default=None, help="参考音频路径")
    parser.add_argument("--ref-text", default=None, help="参考音频文本")
    parser.add_argument("--nfe-step", type=int, default=16, help="扩散推理步数 (默认 16，样音可用 12)")
    args = parser.parse_args()

    ref_audio_p = Path(args.ref_audio) if args.ref_audio else None
    synthesize_custom_voice(
        args.text,
        Path(args.output_audio),
        Path(args.output_srt),
        args.speed,
        ref_audio_p,
        args.ref_text,
        nfe_step=args.nfe_step,
    )
