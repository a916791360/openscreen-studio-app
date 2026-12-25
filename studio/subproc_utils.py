#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""
Cross-platform subprocess helpers for OpenScreen Studio:
- Prevents black CMD console window flashing on Windows (CREATE_NO_WINDOW).
- Kills entire child process trees on Windows (taskkill /F /T /PID) and POSIX (killpg).
- Provides a lightweight Fontconfig fallback config on Windows so static libass builds
  always resolve Microsoft YaHei / CJK fonts without tofu boxes or missing fonts.conf errors.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape


def hidden_subprocess_kwargs(new_group: bool = False) -> dict:
    """Return platform kwargs that suppress Windows CMD popups and optionally start a process group."""
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        if new_group:
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        return {"creationflags": flags}
    if new_group:
        return {"start_new_session": True}
    return {}


def terminate_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a child process and all of its descendants cleanly on macOS, Linux, and Windows."""
    if not proc or proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                **hidden_subprocess_kwargs(),
            )
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass
        return

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=2.0)
        return
    except Exception:
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def ensure_windows_fontconfig_env(data_dir: Path) -> None:
    """
    Ensure FONTCONFIG_FILE points to a minimal Windows fonts.conf when running on win32.
    - DirectWrite-enabled libass builds ignore FONTCONFIG_FILE harmlessly (0 overhead).
    - Fontconfig-based static ffmpeg.exe builds use it to locate C:/Windows/Fonts (Microsoft YaHei)
      and store their cache inside data_dir/cache/fc_cache instead of failing with missing fonts.conf.
    """
    if sys.platform != "win32":
        return
    if os.environ.get("FONTCONFIG_FILE", "").strip():
        return
    try:
        windir = os.environ.get("WINDIR") or r"C:\Windows"
        fonts_dir = Path(windir) / "Fonts"
        if not fonts_dir.is_dir():
            return
        cache_root = Path(data_dir) / "cache"
        fc_cache = cache_root / "fc_cache"
        fc_cache.mkdir(parents=True, exist_ok=True)
        fc_conf = cache_root / "fonts.conf"
        fonts_dir_xml = xml_escape(fonts_dir.as_posix())
        fc_cache_xml = xml_escape(fc_cache.as_posix())
        content = (
            '<?xml version="1.0"?>\n'
            '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
            "<fontconfig>\n"
            f"  <dir>{fonts_dir_xml}</dir>\n"
            f"  <cachedir>{fc_cache_xml}</cachedir>\n"
            "</fontconfig>\n"
        )
        if not fc_conf.is_file() or fc_conf.read_text(encoding="utf-8", errors="ignore") != content:
            fc_conf.write_text(content, encoding="utf-8")
        os.environ["FONTCONFIG_FILE"] = str(fc_conf)
    except Exception:
        pass
