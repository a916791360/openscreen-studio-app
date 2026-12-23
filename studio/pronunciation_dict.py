#!/usr/bin/env python3
# Copyright (c) 2026 杨冉 (https://github.com/a916791360)
# SPDX-License-Identifier: MIT
"""
OpenScreen Studio V3.5 · 软件教程多音字智能纠偏引擎
彻底解决 F5-TTS (rjieba + pypinyin) 与 Edge-TTS 在软件讲解场景下的多音字误读痛点：
  - 如：弹窗(dan4->tan2)、大都是/都是(du1->dou1)、微调(diao4->tiao2)、时长/很长(zhang3->chang2)、
        重跑/重做/重压/重置(zhong4->chong2)、一行/多行/空行(xing2->hang2)、切换/切回(qie4->qie1) 等。
设计原则：
  1. 仅作用于语音合成声学发声层，SRT / ASS 画面字幕 100% 保留用户原始正确汉字与数字排版；
  2. 对 F5-TTS：直接接管 convert_char_to_pinyin，在 rjieba 切词前进行最长词优先锁定，彻底避免 rjieba 拆碎词组导致单字读错；
  3. 支持用户在工作台自定义扩展词典 (pronunciation_custom.json)，支持写「同音字」或「带声调拼音 (如 tan2 chuang1)」。
"""

import json
import os
import re
import threading
from pathlib import Path

_PRON_WRITE_LOCK = threading.Lock()

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("OPENSCREEN_STUDIO_DATA_DIR") or BASE_DIR)
DATA_DIR.mkdir(parents=True, exist_ok=True)
CUSTOM_DICT_FILE = DATA_DIR / "pronunciation_custom.json"

# ==============================================================================
# 1. 内置软件教程高频多音字精准拼音词典 (Style.TONE3 格式，列表每项对应一个汉字)
#    涵盖 120+ 个经 rjieba + pypinyin 实测极易误读的软件讲解高频词
# ==============================================================================
BUILTIN_POLYPHONE_PINYIN = {
    # --- 【弹 tan2 vs dan4】 ---
    "弹窗": ["tan2", "chuang1"],
    "弹出": ["tan2", "chu1"],
    "弹框": ["tan2", "kuang4"],
    "弹层": ["tan2", "ceng2"],
    "弹开": ["tan2", "kai1"],
    "弹起": ["tan2", "qi3"],
    "回弹": ["hui2", "tan2"],
    "弹簧": ["tan2", "huang2"],

    # --- 【都 dou1 vs du1】 ---
    "都是": ["dou1", "shi4"],
    "大都是": ["da4", "dou1", "shi4"],
    "全都是": ["quan2", "dou1", "shi4"],
    "全部都是": ["quan2", "bu4", "dou1", "shi4"],
    "也都是": ["ye3", "dou1", "shi4"],
    "都能": ["dou1", "neng2"],
    "都会": ["dou1", "hui4"],
    "都要": ["dou1", "yao4"],
    "都有": ["dou1", "you3"],
    "都可": ["dou1", "ke3"],
    "都可以": ["dou1", "ke2", "yi3"],
    "都支持": ["dou1", "zhi1", "chi2"],
    "全都": ["quan2", "dou1"],
    "也都": ["ye3", "dou1"],
    "大都": ["da4", "dou1"],

    # --- 【调 tiao2 vs diao4】 ---
    "微调": ["wei1", "tiao2"],
    "调整": ["tiao2", "zheng3"],
    "调试": ["tiao2", "shi4"],
    "调优": ["tiao2", "you1"],
    "联调": ["lian2", "tiao2"],
    "调小": ["tiao2", "xiao3"],
    "调大": ["tiao2", "da4"],
    "调低": ["tiao2", "di1"],
    "调高": ["tiao2", "gao1"],
    "调快": ["tiao2", "kuai4"],
    "调慢": ["tiao2", "man4"],
    "调回": ["tiao2", "hui2"],
    "调准": ["tiao2", "zhun3"],
    "调节": ["tiao2", "jie2"],
    "协调": ["xie2", "tiao2"],
    "调度": ["diao4", "du4"],
    "调取": ["diao4", "qu3"],
    "调用": ["diao4", "yong4"],
    "调出": ["diao4", "chu1"],
    "回调": ["hui2", "diao4"],

    # --- 【长 chang2 vs zhang3】 (pypinyin 极易误读为 zhang3) ---
    "时长": ["shi2", "chang2"],
    "总长": ["zong3", "chang2"],
    "片长": ["pian4", "chang2"],
    "最长": ["zui4", "chang2"],
    "更长": ["geng4", "chang2"],
    "偏长": ["pian1", "chang2"],
    "略长": ["lve4", "chang2"],
    "较长": ["jiao4", "chang2"],
    "很长": ["hen3", "chang2"],
    "太长": ["tai4", "chang2"],
    "过长": ["guo4", "chang2"],
    "超长": ["chao1", "chang2"],
    "拉长": ["la1", "chang2"],
    "延长": ["yan2", "chang2"],
    "长按": ["chang2", "an4"],
    "长视频": ["chang2", "shi4", "pin2"],
    "长截图": ["chang2", "jie2", "tu2"],
    "长文本": ["chang2", "wen2", "ben3"],
    "长镜头": ["chang2", "jing4", "tou2"],
    "长特写": ["chang2", "te4", "xie3"],
    "中长": ["zhong1", "chang2"],
    "长度": ["chang2", "du4"],

    # --- 【重 chong2 vs zhong4】 ---
    "重做": ["chong2", "zuo4"],
    "重跑": ["chong2", "pao3"],
    "重试": ["chong2", "shi4"],
    "重压": ["chong2", "ya1"],
    "重录": ["chong2", "lu4"],
    "重配": ["chong2", "pei4"],
    "重绘": ["chong2", "hui4"],
    "重画": ["chong2", "hua4"],
    "重传": ["chong2", "chuan2"],
    "重连": ["chong2", "lian2"],
    "重置": ["chong2", "zhi4"],
    "重命名": ["chong2", "ming4", "ming2"],
    "重渲染": ["chong2", "xuan4", "ran3"],
    "重载": ["chong2", "zai4"],
    "重选": ["chong2", "xuan3"],
    "重开": ["chong2", "kai1"],
    "重启": ["chong2", "qi3"],
    "重新": ["chong2", "xin1"],
    "重复": ["chong2", "fu4"],
    "重叠": ["chong2", "die2"],
    "重合": ["chong2", "he2"],

    # --- 【行 hang2 vs xing2】 (排版/字幕/代码行数重灾区) ---
    "一行": ["yi1", "hang2"],
    "两行": ["liang3", "hang2"],
    "三行": ["san1", "hang2"],
    "多行": ["duo1", "hang2"],
    "单行": ["dan1", "hang2"],
    "双行": ["shuang1", "hang2"],
    "首行": ["shou3", "hang2"],
    "尾行": ["wei3", "hang2"],
    "主行": ["zhu3", "hang2"],
    "副行": ["fu4", "hang2"],
    "上行": ["shang4", "hang2"],
    "下行": ["xia4", "hang2"],
    "每行": ["mei3", "hang2"],
    "空行": ["kong1", "hang2"],
    "折行": ["zhe2", "hang2"],
    "换行": ["huan4", "hang2"],
    "行数": ["hang2", "shu4"],
    "行号": ["hang2", "hao4"],
    "行高": ["hang2", "gao1"],
    "行距": ["hang2", "ju4"],
    "同行": ["tong2", "hang2"],

    # --- 【切 qie1 vs qie4】 ---
    "切换": ["qie1", "huan4"],
    "切回": ["qie1", "hui2"],
    "切到": ["qie1", "dao4"],
    "切至": ["qie1", "zhi4"],
    "切分": ["qie1", "fen1"],
    "切片": ["qie1", "pian4"],
    "切镜": ["qie1", "jing4"],
    "切页": ["qie1", "ye4"],
    "剪切": ["jian3", "qie1"],
    "裁切": ["cai2", "qie1"],
    "一切": ["yi1", "qie4"],
    "密切": ["mi4", "qie4"],

    # --- 【校 jiao4 vs xiao4】 ---
    "精校": ["jing1", "jiao4"],
    "校对": ["jiao4", "dui4"],
    "校准": ["jiao4", "zhun3"],
    "校验": ["jiao4", "yan4"],
    "校正": ["jiao4", "zheng4"],

    # --- 【地 de vs di4 (副词状语助词)】 ---
    "快速地": ["kuai4", "su4", "de"],
    "准确地": ["zhun3", "que4", "de"],
    "精准地": ["jing1", "zhun3", "de"],
    "自动地": ["zi4", "dong4", "de"],
    "轻轻地": ["qing1", "qing1", "de"],
    "清晰地": ["qing1", "xi1", "de"],
    "直观地": ["zhi2", "guan1", "de"],
    "顺畅地": ["shun4", "chang4", "de"],
    "自然地": ["zi4", "ran2", "de"],
    "平滑地": ["ping2", "hua2", "de"],
    "实时地": ["shi2", "shi2", "de"],

    # --- 【其他软件教程高频多音字】 ---
    "模板": ["mo2", "ban3"],
    "模版": ["mo2", "ban3"],
    "时差": ["shi2", "cha1"],
    "温差": ["wen1", "cha1"],
    "差值": ["cha1", "zhi2"],
    "偏差": ["pian1", "cha1"],
    "误差": ["wu4", "cha1"],
    "变为": ["bian4", "wei2"],
    "改为": ["gai3", "wei2"],
    "设为": ["she4", "wei2"],
    "转为": ["zhuan3", "wei2"],
    "分为": ["fen1", "wei2"],
    "称为": ["cheng1", "wei2"],
    "视为": ["shi4", "wei2"],
    "作为": ["zuo4", "wei2"],
    "成为": ["cheng2", "wei2"],
    "数一数": ["shu3", "yi1", "shu3"],
    "两只": ["liang3", "zhi1"],
    "角色": ["jue2", "se4"],
    "视角": ["shi4", "jiao3"],
    "右上角": ["you4", "shang4", "jiao3"],
    "左上角": ["zuo3", "shang4", "jiao3"],
    "右下角": ["you4", "xia4", "jiao3"],
    "左下角": ["zuo3", "xia4", "jiao3"],
    "角标": ["jiao3", "biao1"],
    "卡点": ["ka3", "dian3"],
    "卡片": ["ka3", "pian4"],
    "卡顿": ["ka3", "dun4"],
    "选项卡": ["xuan3", "xiang4", "ka3"],
    "下载": ["xia4", "zai4"],
    "加载": ["jia1", "zai4"],
    "卸载": ["xie4", "zai4"],
    "回载": ["hui2", "zai4"],
    "挂载": ["gua4", "zai4"],
    "露脸": ["lou4", "lian3"],
    "露出": ["lu4", "chu1"],
    "暴露": ["bao4", "lu4"],
    "供应": ["gong1", "ying4"],
    "供应链": ["gong1", "ying4", "lian4"],
    "处理": ["chu3", "li3"],
}

# 明确保留 du1 读音的地名/专名白名单（防误伤）
DU1_WHITELIST = {
    "首都": ["shou3", "du1"],
    "都市": ["du1", "shi4"],
    "成都": ["cheng2", "du1"],
    "京都": ["jing1", "du1"],
    "古都": ["gu3", "du1"],
    "都城": ["du1", "cheng2"],
    "都会区": ["du1", "hui4", "qu1"],
    "大都会": ["da4", "du1", "hui4"],
}

# Edge-TTS 极易错的精选同音替换（仅覆盖微软在线语音也会念偏的极高频词，保持语义自然）
BUILTIN_EDGE_TTS_REPLACEMENTS = {
    "弹窗": "谈窗",
    "弹框": "谈框",
    "弹层": "谈层",
    "精校": "精教",
}


def load_custom_pronunciation_rules() -> list:
    """读取用户自定义的发音纠偏规则列表: [{"word": "弹窗", "reading": "tan2 chuang1" | "谈窗", "note": "..."}]"""
    if not CUSTOM_DICT_FILE.exists():
        return []
    try:
        data = json.loads(CUSTOM_DICT_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            clean = []
            for item in data:
                if isinstance(item, dict):
                    w = str(item.get("word") or "").strip()
                    r = str(item.get("reading") or "").strip()
                    if w and r:
                        clean.append({"word": w, "reading": r, "note": str(item.get("note") or "").strip()})
            return clean
    except Exception:
        pass
    return []


def save_custom_pronunciation_rules(rules: list) -> list:
    """持久化用户自定义发音纠偏词典"""
    clean = []
    seen = set()
    for item in (rules or []):
        if not isinstance(item, dict):
            continue
        w = str(item.get("word") or "").strip()
        r = str(item.get("reading") or "").strip()
        if not w or not r or w in seen:
            continue
        seen.add(w)
        clean.append({"word": w, "reading": r, "note": str(item.get("note") or "").strip()})
    CUSTOM_DICT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CUSTOM_DICT_FILE.with_name(f".{CUSTOM_DICT_FILE.name}.{os.getpid()}.tmp")
    with _PRON_WRITE_LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(clean, ensure_ascii=False, indent=2))
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            os.replace(str(tmp), str(CUSTOM_DICT_FILE))
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return clean


def _is_pinyin_reading(reading: str) -> bool:
    """判断用户填写的 reading 是拼音格式（如 'tan2 chuang1'）还是同音汉字（如 '谈窗'）"""
    return bool(re.fullmatch(r"[a-zA-Z0-5vüÜ\s,'-]+", reading.strip()))


def _reading_to_pinyin_list(word: str, reading: str) -> list:
    """将用户自定义规则（拼音或同音汉字）转为标准 Style.TONE3 拼音列表"""
    r = reading.strip()
    if _is_pinyin_reading(r):
        tokens = [t.lower().replace("ü", "v") for t in re.split(r"[\s,]+", r) if t]
        return tokens
    # 同音汉字：借 pypinyin 转为带声调拼音
    try:
        from pypinyin import lazy_pinyin, Style
        return lazy_pinyin(r, style=Style.TONE3, tone_sandhi=True)
    except Exception:
        return []


def build_merged_pinyin_dict() -> dict:
    """合并内置白名单 + 内置 120+ 软件教程多音字词典 + 用户自定义词典"""
    merged = {}
    merged.update(DU1_WHITELIST)
    merged.update(BUILTIN_POLYPHONE_PINYIN)
    for rule in load_custom_pronunciation_rules():
        w = rule["word"]
        pys = _reading_to_pinyin_list(w, rule["reading"])
        if pys:
            merged[w] = pys
    return merged


def apply_edge_tts_pronunciation(text: str) -> tuple:
    """
    为 Edge-TTS 生成发声专用文本（仅用于语音合成输入，SRT 字幕仍保留原始正确文本）：
    返回 (tts_text, restore_pairs) 以便合成后精准还原 SRT 字幕汉字。
    """
    out = str(text or "")
    rep_map = dict(BUILTIN_EDGE_TTS_REPLACEMENTS)
    for rule in load_custom_pronunciation_rules():
        w, r = rule["word"], rule["reading"]
        if not _is_pinyin_reading(r):
            rep_map[w] = r
    used_pairs = []
    for k in sorted(rep_map.keys(), key=len, reverse=True):
        if k in out and rep_map[k] != k:
            out = out.replace(k, rep_map[k])
            used_pairs.append((rep_map[k], k))
    return out, used_pairs


def restore_srt_after_edge_tts(srt_text: str, restore_pairs: list) -> str:
    """将 Edge-TTS 吐出的 SRT 字幕还原回原始正确汉字（如 谈窗 -> 弹窗）"""
    out = str(srt_text or "")
    for spoken, orig in (restore_pairs or []):
        if spoken in out:
            out = out.replace(spoken, orig)
    return out


def _int_to_cn(n: int) -> str:
    """将 0~9999 整数转为自然中文读法（如 11->十一, 25->二十五）"""
    digits = "零一二三四五六七八九"
    if n < 0:
        return "负" + _int_to_cn(-n)
    if n < 10:
        return digits[n]
    if n < 20:
        return "十" + ("" if n == 10 else digits[n % 10])
    if n < 100:
        tens, ones = divmod(n, 10)
        return digits[tens] + "十" + ("" if ones == 0 else digits[ones])
    if n < 1000:
        h, rem = divmod(n, 100)
        if rem == 0:
            return digits[h] + "百"
        if rem < 10:
            return digits[h] + "百零" + digits[rem]
        if rem < 20:
            return digits[h] + "百一" + _int_to_cn(rem)
        return digits[h] + "百" + _int_to_cn(rem)
    return "".join(digits[int(ch)] for ch in str(n))


def normalize_chinese_numbers_for_tts(seg_text: str) -> str:
    """
    【防日期/数字误读成英文】
    F5-TTS 遇到中文句中的阿拉伯数字（尤其是 "11 月 25 日"、"3 个"、"100%"、"V3.5"）容易切英文发音。
    仅在喂给 F5-TTS 发声前转中文读法，SRT 字幕仍保留原始优雅排版。
    """
    s = str(seg_text or "")
    if not re.search(r"[\u4e00-\u9fff]", s):
        return s
    digits_map = str.maketrans("0123456789", "零一二三四五六七八九")
    s = re.sub(r"(\d{4})\s*年", lambda m: m.group(1).translate(digits_map) + "年", s)
    s = re.sub(r"(\d{1,3})\s*%", lambda m: "百分之" + _int_to_cn(int(m.group(1))), s)
    s = re.sub(
        r"(?<![A-Za-z0-9._-])(\d{1,3})\s*(月|日|号|点|分|秒|个|次|名|条|处|页|步|种|类|项|款|套|台|张|段|镜|块|行|轮|端)",
        lambda m: _int_to_cn(int(m.group(1))) + m.group(2),
        s
    )
    s = re.sub(r"(\d+)\.(\d+)", lambda m: _int_to_cn(int(m.group(1))) + "点" + m.group(2).translate(digits_map), s)
    return s


def install_f5_tts_polyphone_patch() -> int:
    """
    【V3.5 核心黑科技】直接升级 F5-TTS 的 convert_char_to_pinyin：
    1. 向 pypinyin 注入全套词库；
    2. 在 rjieba.cut 分词前，先用最长词优先匹配锁定所有多音词（如 弹窗/大都是/微调/时长/重跑/一行/切换 等），
       直接输出 100% 精准的带调拼音，彻底免疫 rjieba 乱拆词；
    3. 同步替换 f5_tts.model.utils 与 f5_tts.infer.utils_infer 中的引用。
    返回生效词条数。
    """
    import rjieba
    from pypinyin import lazy_pinyin, load_phrases_dict, Style
    import f5_tts.model.utils as mutils
    import f5_tts.infer.utils_infer as uinfer

    merged = build_merged_pinyin_dict()

    # 同步向 pypinyin 注入词典（双保险）
    try:
        py_dict = {k: [[p] for p in v] for k, v in merged.items() if len(k) == len(v)}
        load_phrases_dict(py_dict)
    except Exception:
        pass

    # 构造最长词优先正则，用于拦截 rjieba 拆碎多音词
    sorted_words = sorted(merged.keys(), key=len, reverse=True)
    word_pattern = re.compile("|".join(re.escape(w) for w in sorted_words)) if sorted_words else None

    custom_trans = str.maketrans({";": ",", "“": '"', "”": '"', "‘": "'", "’": "'"})

    def is_chinese(c: str) -> bool:
        return "\u3100" <= c <= "\u9fff"

    def _convert_regular_chunk(chunk: str, char_list: list, polyphone: bool):
        for seg in rjieba.cut(chunk):
            seg_byte_len = len(bytes(seg, "UTF-8"))
            if seg_byte_len == len(seg):
                if char_list and seg_byte_len > 1 and char_list[-1] not in " :'\"":
                    char_list.append(" ")
                char_list.extend(seg)
            elif polyphone and seg_byte_len == 3 * len(seg):
                seg_ = lazy_pinyin(seg, style=Style.TONE3, tone_sandhi=True)
                for i, c in enumerate(seg):
                    if is_chinese(c):
                        char_list.append(" ")
                    py = seg_[i]
                    # 额外兜底：非地名白名单中的孤立单字「都」在教程语境下统一读 dou1
                    if c == "都" and seg not in DU1_WHITELIST:
                        py = "dou1"
                    char_list.append(py)
            else:
                for c in seg:
                    if ord(c) < 256:
                        char_list.extend(c)
                    elif is_chinese(c):
                        char_list.append(" ")
                        py_list = lazy_pinyin(c, style=Style.TONE3, tone_sandhi=True)
                        if c == "都":
                            py_list = ["dou1"]
                        char_list.extend(py_list)
                    else:
                        char_list.append(c)

    def patched_convert_char_to_pinyin(text_list, polyphone=True):
        final_text_list = []
        for text in text_list:
            char_list = []
            text = text.translate(custom_trans)
            if not word_pattern:
                _convert_regular_chunk(text, char_list, polyphone)
                final_text_list.append(char_list)
                continue

            pos = 0
            for m in word_pattern.finditer(text):
                if m.start() > pos:
                    _convert_regular_chunk(text[pos:m.start()], char_list, polyphone)
                matched_word = m.group(0)
                pys = merged.get(matched_word, [])
                for py in pys:
                    char_list.append(" ")
                    char_list.append(py)
                pos = m.end()
            if pos < len(text):
                _convert_regular_chunk(text[pos:], char_list, polyphone)
            final_text_list.append(char_list)
        return final_text_list

    mutils.convert_char_to_pinyin = patched_convert_char_to_pinyin
    if hasattr(uinfer, "convert_char_to_pinyin"):
        uinfer.convert_char_to_pinyin = patched_convert_char_to_pinyin
    return len(merged)


def get_builtin_preview_list() -> list:
    """返回前端展示用的分组内置多音字纠偏清单"""
    return [{"word": k, "pinyin": " ".join(v)} for k, v in BUILTIN_POLYPHONE_PINYIN.items()]
