# -*- coding: utf-8 -*-
import os
import sys
import json
import re
import time
import bisect
import struct
import hashlib
import unicodedata
import urllib.request
import urllib.parse
import urllib.error
import zipfile
import io
import subprocess
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

CONFIG_PATH = os.path.expanduser(r"~/.gemini/config/subtitles.json")
DEFAULT_SUBS_DIR = os.path.expanduser(r"~\Downloads\Movies\Subtitles")

# Strict ban list: Never use OpenSubtitles or machine translations
BANNED_SUB_KEYWORDS = [
    "opensubtitles", "open subtitles", "osdb.link", "osdb",
    "google translate", "machine translated", "ai translated", "ai-translated",
    "translated by ai", "chatgpt", "ترجمة آلية", "ترجمة قوقل", "ترجمة جوجل", "ترجمة الذكاء"
]

# Ad/Watermark patterns inside SRT cues to strip automatically
AD_CUE_PATTERNS = [
    r"opensubtitles",
    r"osdb\.link",
    r"advertise\s+your\s+product",
    r"become\s+vip\s+member",
    r"support\s+us\s+and\s+become\s+vip",
    r"www\.opensubtitles\.org",
    r"subtitles\s+by\s+opensubtitles",
]


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "services": {
            "subdl": {"api_key": "", "api_url": "https://subdl.com/panel/api"},
            "subsource": {"api_key": "", "api_url": "https://subsource.net/dashboard/api"}
        },
        "autosubsync_path": os.path.expanduser(r"~\Downloads\AutoSubSync\AutoSubSync.exe"),
        "default_language": "ar",
        "preferred_encoding": "utf-8-sig"
    }


def normalize_fancy_unicode(text):
    """
    Converts fancy Unicode mathematical bold/italic letters and enclosed squared/negative squared letters
    (e.g. 🅽🅴🆃🅵🅻🅸🆇 -> netflix, 🅾🆂🅽+ -> osn+, 𝐁𝐥𝐮-𝐫𝐚𝐲 -> blu-ray) into standard lowercase ASCII/Arabic.
    """
    if not text:
        return ""
    out = []
    for ch in str(text):
        cp = ord(ch)
        # Squared Latin Capital Letters (🅰 U+1F130 .. 🅩 U+1F149)
        if 0x1F130 <= cp <= 0x1F149:
            out.append(chr(ord('a') + (cp - 0x1F130)))
        # Negative Squared Latin Capital Letters (🅰 U+1F170 .. 🆉 U+1F189)
        elif 0x1F170 <= cp <= 0x1F189:
            out.append(chr(ord('a') + (cp - 0x1F170)))
        # Regional Indicator Symbols (🇦 U+1F1E6 .. 🇿 U+1F1FF)
        elif 0x1F1E6 <= cp <= 0x1F1FF:
            out.append(chr(ord('a') + (cp - 0x1F1E6)))
        else:
            out.append(ch)
    joined = "".join(out)
    # Normalize mathematical bold/italic/script characters via NFKD
    normalized = unicodedata.normalize("NFKD", joined)
    return normalized.lower()


def clean_subtitle_ads(sub_text):
    """Removes any cue blocks containing OpenSubtitles or promotional watermarks."""
    if not sub_text:
        return sub_text
    ad_regex = re.compile("|".join(AD_CUE_PATTERNS), re.IGNORECASE)
    blocks = re.split(r'\n\s*\n', sub_text.strip())
    cleaned_blocks = []
    cue_num = 1
    ts_re = re.compile(r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}")

    for block in blocks:
        if ad_regex.search(block):
            continue
        lines = block.splitlines()
        if len(lines) >= 2 and lines[0].strip().isdigit() and ts_re.search(lines[1]):
            lines[0] = str(cue_num)
            cue_num += 1
            cleaned_blocks.append("\n".join(lines))
        else:
            cleaned_blocks.append(block)
    return "\n\n".join(cleaned_blocks) + "\n"


def _is_balanced_pair(s, o="(", c=")"):
    bal = 0
    for ch in s:
        if ch == o:
            bal += 1
        elif ch == c:
            bal -= 1
            if bal < 0:
                return False
    return bal == 0


def fix_arabic_rtl_text(sub_text):
    """
    Cleans OpenSubtitles ads/watermarks, strips ASS/WebVTT cue tags, un-reverses legacy
    LTR visual-hack punctuation/parentheses/dashes/quotes, and wraps Arabic lines with
    Unicode RLE (\u202B) + RLM (\u200F) + PDF (\u202C) so punctuation renders accurately.
    """
    sub_text = clean_subtitle_ads(sub_text)
    sub_text = re.sub(r"\{\\[^}]*\}", "", sub_text)
    # Strip WebVTT inline class/voice/lang tags like <c.white>, </c>, <v Name>, </v>
    sub_text = re.sub(r"</?(?:c(?:\.[^>]*)?|v(?:\s+[^>]*)?|lang(?:\s+[^>]*)?)>", "", sub_text, flags=re.I)
    RLM = "\u200F"
    RLE = "\u202B"
    PDF = "\u202C"
    BIDI_STRIP = " \t\u200E\u200F\u202A\u202B\u202C\u202D\u202E\u2066\u2067\u2068\u2069"
    lines = sub_text.splitlines()
    new_lines = []

    ts_pattern = re.compile(r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}")
    arabic_pattern = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
    trailing_punct = re.compile(r"([.!?؟:;،,\-\'\"\)\]\}]+)$")
    lead_el_re = re.compile(r"^(\.{2,3})(?:\s+|(?=[(\[\-–—ـ]))(.+)$")
    lead_punct_re = re.compile(r"^([.!؟:;،,]+)\s*(.+)$")

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.isdigit() or ts_pattern.match(stripped):
            new_lines.append(line)
            continue

        if not arabic_pattern.search(line):
            new_lines.append(line)
            continue

        l = line.strip(BIDI_STRIP)

        # Peel outer HTML formatting tags (e.g., <font ...>...</font>, <i>...</i>)
        prefix_tags = ""
        suffix_tags = ""
        core = l
        m_pre = re.match(r"^((?:<(?:font|i|b|u)\b[^>]*>\s*)+)", core, re.I)
        if m_pre:
            prefix_tags = m_pre.group(1).strip()
            core = core[m_pre.end():]
        m_suf = re.search(r"((?:\s*</(?:font|i|b|u)>)+)$", core, re.I)
        if m_suf:
            suffix_tags = m_suf.group(1).strip()
            core = core[:m_suf.start()]
        core = core.strip(BIDI_STRIP)
        if not core:
            new_lines.append(line)
            continue

        # Rule 1: Leading ellipsis + space moved from end (e.g. "... لكن" -> "لكن...")
        m_el = lead_el_re.match(core)
        if m_el and not re.search(r"(\.{2,3}|[.!؟:;،,])$", m_el.group(2)):
            core = f"{m_el.group(2)}{m_el.group(1)}"

        # Rule 2: Leading sentence punctuation moved from end (up to 2 passes)
        for _ in range(2):
            m_lead = lead_punct_re.match(core)
            if m_lead and m_lead.group(1) not in ("..", "..."):
                core = f"{m_lead.group(2).strip(BIDI_STRIP)}{m_lead.group(1)}"
            else:
                break

        # Rule 2b: Leading % moved from trailing number (e.g. "%على أتعابهم الـ 2" -> "على أتعابهم الـ 2%")
        if re.match(r"^%[\u0600-\u06FF]", core) and re.search(r"[\d\u0660-\u0669]$", core):
            core = f"{core[1:]}%"

        # Rule 3: Trailing dialogue dash moved from start (e.g. "ثانية -" -> "- ثانية")
        if not re.match(r"^[-–—ـ]", core):
            m_td = re.search(r"^(.+?)\s+([-–—])$", core)
            if m_td and arabic_pattern.search(m_td.group(1)):
                core = f"{m_td.group(2)} {m_td.group(1)}"

        # Rule 4: Peel optional leading dialogue dash (including tatweel 'ـ ' used as dialogue dash)
        m_ld = re.match(r"^((?:[-–—]\s*|ـ\s+))(.+)$", core)
        if m_ld:
            lead_dash, inner = m_ld.group(1), m_ld.group(2).strip(BIDI_STRIP)
        else:
            lead_dash, inner = "", core

        # Rule 5: Un-reverse LTR-hacked () and []
        for o, c in (("(", ")"), ("[", "]")):
            if not _is_balanced_pair(inner, o, c) and inner and inner[0] in (o, c):
                rest = inner[1:]
                if rest.count(o) == rest.count(c) + 1 and _is_balanced_pair(rest + c, o, c):
                    m_tp = re.search(r"(\.{2,3}|[.!؟:;،,]+)$", rest)
                    if m_tp:
                        inner = f"{rest[:m_tp.start()]}{c}{m_tp.group(1)}"
                    else:
                        inner = f"{rest}{c}"

            if not _is_balanced_pair(inner, o, c):
                m_end = re.search(r"([.!؟:;،,]*)" + re.escape(c) + r"(\.{2,3}|[.!؟:;،,]*)$", inner)
                if m_end:
                    cand_no_tail = inner[:m_end.start()] + m_end.group(1) + m_end.group(2)
                    cand_opts = [o + cand_no_tail]
                    if cand_no_tail and cand_no_tail[0] in ('"', "'"):
                        cand_opts.append(cand_no_tail[0] + o + cand_no_tail[1:])
                    for cand_fixed in cand_opts:
                        if _is_balanced_pair(cand_fixed, o, c):
                            inner = cand_fixed
                            break

            if inner.count(o) == inner.count(c) + 1 and _is_balanced_pair(inner + c, o, c):
                m_tp = re.search(r"(\.{2,3}|[.!؟:;،,]+)$", inner)
                if m_tp:
                    inner = f"{inner[:m_tp.start()]}{c}{m_tp.group(1)}"
                else:
                    inner = f"{inner}{c}"

        # Rule 6: Un-reverse LTR-hacked double quotes " (ONLY when first " is NOT followed by a letter/digit,
        # so Arabic attached prefixes like بـ"لويس رانيري"، / ﺒ"لويس رانيري"، remain intact!)
        if inner.count('"') == 2 and not re.search(r'(?:^|\s)"', inner):
            first_q = inner.find('"')
            next_ch = inner[first_q + 1] if (first_q >= 0 and first_q + 1 < len(inner)) else ""
            if first_q > 0 and not (next_ch.isalnum() or next_ch in "_ـ"):
                m_q = re.search(r'([.!؟:;،,]*)"(\.{2,3}|[.!؟:;،,]*)$', inner)
                if m_q:
                    inner = '"' + inner[:m_q.start()] + m_q.group(1) + m_q.group(2)

        # Rule 7: Re-attach dash (normalizing tatweel 'ـ ' to '- '), trailing RLM, and RLE/PDF inside outer HTML tags
        if lead_dash:
            dash_ch = "-" if lead_dash[0] == "ـ" else lead_dash[0]
            core = f"{RLM}{dash_ch} {inner.lstrip()}"
        else:
            core = inner

        if trailing_punct.search(core) and not core.endswith(RLM):
            core = f"{core}{RLM}"

        new_lines.append(f"{prefix_tags}{RLE}{core}{PDF}{suffix_tags}")

    return "\n".join(new_lines)


def fix_arabic_rtl_file(file_path):
    """Applies RTL punctuation fix and ad removal directly to a subtitle file."""
    return convert_to_utf8_bom(file_path, apply_rtl_fix=True)


# ==========================================
# Universal Subtitle I/O: any encoding (UTF-8/16/32, CP1256, CP1252) and any text format
# (SRT, ASS/SSA, WebVTT, MicroDVD, SubViewer) -> one clean list of cues -> clean SRT
# ==========================================
_ARABIC_CHAR_RE = re.compile(r"[؀-ۿ]")
_TL_RE = re.compile(
    r"^\s*(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})[,.:;](\d{1,3})\s*-{1,2}>\s*"
    r"(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})[,.:;](\d{1,3})"
)
_SUBVIEWER_RE = re.compile(r"^\s*(\d{1,2}):(\d{2}):(\d{2})\.(\d{2}),(\d{1,2}):(\d{2}):(\d{2})\.(\d{2})\s*$")
_MDVD_RE = re.compile(r"^\s*\{(\d+)\}\{(\d*)\}(.*)$")


def decode_subtitle_bytes(raw):
    """Decodes subtitle bytes whatever the encoding: BOMs, BOM-less UTF-16, UTF-8, CP1256 (Arabic), CP1252."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    head = raw[:4096]
    if head.count(b"\x00") > len(head) * 0.25:
        enc = "utf-16-le" if head[1::2].count(0) > head[0::2].count(0) else "utf-16-be"
        return raw.decode(enc, errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    lenient = raw.decode("utf-8", errors="replace")
    non_ascii = sum(1 for b in raw if b >= 0x80)
    if non_ascii and lenient.count("�") <= max(3, int(non_ascii * 0.01)):
        return lenient  # real UTF-8 with a few corrupt bytes
    try:
        txt = raw.decode("cp1256")
        letters = sum(1 for ch in txt if ord(ch) > 127 and ch.isalpha())
        if letters == 0 or len(_ARABIC_CHAR_RE.findall(txt)) >= 0.5 * letters:
            return txt
    except UnicodeDecodeError:
        pass
    for enc in ("cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return lenient


def read_subtitle_text(path):
    """Reads any subtitle file into text with clean \\n line endings ('' on failure)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return ""
    txt = decode_subtitle_bytes(raw)
    return txt.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")


def _tl_to_sec(h, m, s, frac):
    return (int(h) if h else 0) * 3600 + int(m) * 60 + int(s) + int(frac.ljust(3, "0")[:3]) / 1000.0


def _parse_timeline_cues(text):
    """Lenient SRT / WebVTT parser (missing indexes, missing blank lines, 1-digit hours, '.' or ',' ms)."""
    lines = text.split("\n")
    cues = []
    i, n = 0, len(lines)
    while i < n:
        m = _TL_RE.match(lines[i])
        if not m:
            i += 1
            continue
        g = m.groups()
        st, et = _tl_to_sec(*g[0:4]), _tl_to_sec(*g[4:8])
        i += 1
        body = []
        while i < n:
            ln = lines[i]
            if not ln.strip() or _TL_RE.match(ln):
                break
            if ln.strip().isdigit() and i + 1 < n and _TL_RE.match(lines[i + 1]):
                break
            body.append(ln.rstrip())
            i += 1
        txt = "\n".join(body)
        txt = re.sub(r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}>", "", txt)  # VTT karaoke timestamps
        cues.append((st, et, txt))
    return cues


def _parse_ass_cues(ass_text):
    lines = ass_text.splitlines()
    in_events = False
    format_fields = []
    cues = []

    def parse_ass_time(t_str):
        m = re.match(r"(\d+):(\d{1,2}):(\d{1,2})[.:](\d{1,3})", t_str.strip())
        if not m:
            return None
        frac = m.group(4)
        frac_s = int(frac) / (10 ** len(frac))
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + frac_s

    for line in lines:
        s = line.strip()
        if s.lower() == "[events]":
            in_events = True
            continue
        if not in_events:
            continue
        if s.startswith("[") and s.endswith("]"):
            break
        if s.lower().startswith("format:"):
            format_fields = [f.strip().lower() for f in s[7:].split(",")]
        elif s.lower().startswith("dialogue:"):
            fields = format_fields or ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
            vals = s[9:].split(",", len(fields) - 1)
            if len(vals) != len(fields):
                continue
            row = dict(zip(fields, vals))
            t_start = parse_ass_time(row.get("start", ""))
            t_end = parse_ass_time(row.get("end", ""))
            if t_start is None or t_end is None:
                continue
            raw_txt = row.get("text", "")
            if re.search(r"\\p[1-9]", raw_txt):  # vector drawings, not dialogue
                continue
            clean_txt = re.sub(r"\{[^}]*\}", "", raw_txt)
            clean_txt = clean_txt.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ").strip()
            if clean_txt and t_end > t_start:
                cues.append((t_start, t_end, clean_txt))
    return cues


def _parse_subviewer_cues(text):
    lines = text.split("\n")
    cues = []
    i = 0
    while i < len(lines):
        m = _SUBVIEWER_RE.match(lines[i])
        if not m:
            i += 1
            continue
        g = [int(x) for x in m.groups()]
        st = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 100.0
        et = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 100.0
        i += 1
        body = []
        while i < len(lines) and lines[i].strip() and not _SUBVIEWER_RE.match(lines[i]):
            body.append(lines[i].replace("[br]", "\n").replace("[BR]", "\n"))
            i += 1
        cues.append((st, et, "\n".join(body)))
    return cues


def _parse_microdvd_cues(text, fps=None):
    rows = [m for m in (_MDVD_RE.match(l) for l in text.split("\n")) if m]
    if len(rows) < 3:
        return []
    fps_val = float(fps or 23.976)
    try:
        cand = float(rows[0].group(3).strip().replace(",", "."))
        if rows[0].group(1) in ("0", "1") and 10.0 < cand < 61.0:
            fps_val = cand
            rows = rows[1:]
    except ValueError:
        pass
    cues = []
    for m in rows:
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a + int(fps_val * 3)
        txt = re.sub(r"\{[^}]*\}", "", m.group(3)).replace("|", "\n").strip()
        if txt and b > a:
            cues.append((a / fps_val, b / fps_val, txt))
    return cues


def parse_subtitle_cues(text, fps=None):
    """Parses SRT / VTT / ASS / SSA / SubViewer / MicroDVD text into a sorted list of (start_s, end_s, text)."""
    if not text:
        return []
    text = text.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    if "[Events]" in text and re.search(r"^\s*Dialogue\s*:", text, re.M | re.I):
        cues = _parse_ass_cues(text)
    else:
        cues = _parse_timeline_cues(text)
        if not cues:
            cues = _parse_subviewer_cues(text)
        if not cues:
            cues = _parse_microdvd_cues(text, fps)
    out = []
    for st, et, txt in cues:
        txt = txt.strip("\n")
        if not txt.strip():
            continue
        if et <= st:
            et = st + 2.0
        out.append((st, et, txt))
    out.sort(key=lambda c: c[0])
    return out


def _fmt_srt_ts(sec):
    ms = max(0, int(round(sec * 1000)))
    return f"{ms // 3600000:02d}:{(ms % 3600000) // 60000:02d}:{(ms % 60000) // 1000:02d},{ms % 1000:03d}"


def cues_to_srt(cues):
    blocks = []
    for i, c in enumerate(cues, 1):
        blocks.append(f"{i}\n{_fmt_srt_ts(c[0])} --> {_fmt_srt_ts(c[1])}\n{c[2]}")
    return "\n\n".join(blocks) + "\n"


def detect_subtitle_language(text):
    """Very small script detector: 'ar' when Arabic letters dominate, else 'en'."""
    sample = text[:200000]
    ar = len(_ARABIC_CHAR_RE.findall(sample))
    latin = len(re.findall(r"[A-Za-z]", re.sub(r"<[^>]+>|\{[^}]*\}", "", sample)))
    return "ar" if ar >= 0.3 * max(1, ar + latin) else "en"


def convert_to_utf8_bom(file_path, apply_rtl_fix=True, fps=None):
    """
    Normalizes ANY subtitle (any encoding, SRT/ASS/SSA/VTT/MicroDVD/SubViewer) into clean UTF-8-BOM SRT:
    sorted + renumbered cues, ads removed, Arabic RTL punctuation fixed. Returns True when cues were found.
    """
    if not os.path.exists(file_path):
        return False
    text = read_subtitle_text(file_path)
    cues = parse_subtitle_cues(text, fps=fps)
    if cues:
        text = cues_to_srt(cues)
    if apply_rtl_fix:
        text = fix_arabic_rtl_text(text)
    try:
        with open(file_path, "w", encoding="utf-8-sig", newline="\n") as out_f:
            out_f.write(text)
    except Exception:
        return False
    return bool(cues)


# ==========================================
# Dialogue Fingerprinting & Deduplication
# ==========================================
def extract_clean_dialogue_lines(sub_text):
    """
    Extracts normalized Arabic dialogue lines (ignoring timestamps, ASS/HTML tags, and translator credit lines)
    for accurate duplicate detection across SubSource and SubDL.
    """
    if not sub_text:
        return []
    ts_re = re.compile(r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->")
    credit_re = re.compile(r"(ترجمة|تعديل|تدقيق|إعداد|مزامنة|رفع|فريق|subsource|subdl|subscene|opensubtitles|@|http|www\.)", re.I)
    ar_word_re = re.compile(r"[\u0621-\u064A]+")

    # Handle ASS format
    if "[Events]" in sub_text and "Dialogue:" in sub_text:
        raw_lines = []
        for line in sub_text.splitlines():
            if line.startswith("Dialogue:"):
                parts = line.split(",", 9)
                if len(parts) == 10:
                    raw_lines.append(parts[9].replace("\\N", "\n").replace("\\n", "\n"))
        lines_to_scan = "\n".join(raw_lines).splitlines()
    else:
        lines_to_scan = sub_text.splitlines()

    clean_lines = []
    for line in lines_to_scan:
        s = line.strip()
        if not s or s.isdigit() or ts_re.search(s):
            continue
        # Remove ASS and HTML tags
        s = re.sub(r"\{[^}]*\}", "", s)
        s = re.sub(r"<[^>]*>", "", s)
        if credit_re.search(s):
            continue
        words = ar_word_re.findall(s)
        if len(words) >= 2:
            # Normalize alef/ya/ta-marbuta for robust matching
            norm = "".join(words)
            norm = re.sub(r"[أإآ]", "ا", norm)
            norm = re.sub(r"ة", "ه", norm)
            norm = re.sub(r"ى", "ي", norm)
            if len(norm) >= 5:
                clean_lines.append(norm)
    return clean_lines


def compute_dialogue_signature(sub_text_or_path, is_path=True):
    """Returns a set of sampled normalized dialogue lines and an exact hash for deduplication."""
    text = ""
    if is_path:
        if not os.path.exists(sub_text_or_path):
            return {"hash": "", "sample_set": set(), "line_count": 0}
        try:
            with open(sub_text_or_path, "r", encoding="utf-8-sig", errors="ignore") as f:
                text = f.read()
        except Exception:
            return {"hash": "", "sample_set": set(), "line_count": 0}
    else:
        text = sub_text_or_path or ""

    lines = extract_clean_dialogue_lines(text)
    if not lines:
        return {"hash": "", "sample_set": set(), "line_count": 0}

    # Sample up to 120 lines evenly across the subtitle (skipping first 2 and last 2 cues which may differ)
    core = lines[2:-2] if len(lines) > 10 else lines
    step = max(1, len(core) // 120)
    sampled = set(core[::step])
    full_hash = hashlib.md5("|".join(core[:80]).encode("utf-8")).hexdigest()
    return {
        "hash": full_hash,
        "sample_set": sampled,
        "line_count": len(lines)
    }


def are_signatures_duplicate(sig1, sig2, threshold=0.80):
    """Returns True if two subtitle signatures represent the exact same translation."""
    if not sig1 or not sig2:
        return False
    if sig1.get("hash") and sig1.get("hash") == sig2.get("hash"):
        return True
    s1 = sig1.get("sample_set") or set()
    s2 = sig2.get("sample_set") or set()
    if not s1 or not s2:
        return False
    smaller = min(len(s1), len(s2))
    if smaller < 3:
        return s1 == s2
    overlap = len(s1.intersection(s2)) / float(smaller)
    return overlap >= threshold


# ==========================================
# Smart Classification: Platform vs Translator
# ==========================================
PLATFORM_DEFINITIONS = [
    ("Netflix", [r"\bnf\b", r"\bnetflix\b", r"نتفلكس", r"نتفليكس"]),
    ("iTunes", [r"\bitunes\b", r"\batvp\b", r"\bapple\s*tv\+?\b", r"\bapple\b", r"ايتونز", r"آيتونز", r"ابل\s*تي\s*في"]),
    ("OSN+", [r"\bosn\+?\b", r"أو\s*إس\s*إن"]),
    ("Amazon", [r"\bamzn\b", r"\bamazon\b", r"\bprime\s*video\b", r"امازون", r"أمازون"]),
    ("Disney+", [r"\bdsnp\b", r"\bdisney\+?\b", r"ديزني"]),
    ("Max", [r"\bhmax\b", r"\bhbo\s*max\b", r"\bhbo\b", r"\bmax\b"]),
    ("Shahid", [r"\bshahid\b", r"شاهد"]),
    ("StarzPlay", [r"\bstarzplay\b", r"\bstarz\b", r"ستارز"]),
    ("Hulu", [r"\bhulu\b", r"هولو"]),
]


def classify_subtitle_entry(item):
    """
    Intelligently classifies a subtitle entry into:
    - category: 'platform' (Tier 1: Official Streaming/Retail Platform) or 'translator' (Tier 2: Individual/Team)
    - platform_name: e.g. 'Netflix', 'iTunes', 'OSN+', 'Amazon', 'Disney+', 'BluRay-Retail', or None
    - translator_name: e.g. 'Ali Talal', 'Haider Almadany', etc.
    """
    raw_name = item.get("name") or ""
    raw_comm = item.get("commentary") or ""
    raw_author = item.get("author") or ""
    prod_type = (item.get("production_type") or "").lower()
    rel_type = (item.get("release_type") or "").lower()
    preview = item.get("preview") or ""
    all_rels = " ".join(item.get("all_releases") or [])

    norm_comm = normalize_fancy_unicode(raw_comm)
    norm_name = normalize_fancy_unicode(raw_name)
    norm_preview = normalize_fancy_unicode(preview)

    # Check if commentary or preview explicitly declares a fan translation / team
    fan_credit_re = re.compile(r"(ترجمة\s*وتعديل|ترجمة\s*وتدقيق|تـرجـمـة|ترجمه\s*و\s*تعديل|ترجمة\s*:\s*|ترجمة\s+[^\s]+\s+[^\s]+)", re.I)
    has_fan_credits_in_preview = bool(fan_credit_re.search(norm_preview))
    has_fan_credits_in_comm = bool(
        re.search(r"(ترجمة\s*وتعديل|ترجمة\s*وتدقيق|فريق|ترجمة\s*حيدر|ترجمة\s*علي|ترجمة\s*أحمد|ترجمة\s*محمد|&)", norm_comm)
        and "ترجمة أصلية" not in norm_comm
        and "ترجمة المنصة" not in norm_comm
        and "ترجمة رسمية" not in norm_comm
    )

    # Detect platform from commentary first (most reliable on SubSource)
    detected_platform = None
    for plat_label, patterns in PLATFORM_DEFINITIONS:
        if any(re.search(p, norm_comm) for p in patterns):
            detected_platform = plat_label
            break

    # Check if commentary or productionType explicitly marks it as official/retail
    is_explicit_retail = (
        prod_type == "retail"
        or any(w in norm_comm for w in ["ترجمة أصلية", "ترجمة اصلية", "ترجمة المنصة", "ترجمة رسمية", "نسخة أصلية", "retail", "official"])
    )

    # If not found in commentary, check release name for explicit platform tags ONLY when retail or single clean release
    if not detected_platform and not has_fan_credits_in_comm and not has_fan_credits_in_preview:
        # Avoid false platform match on SubDL where uploaders concatenate 5+ release names (e.g. XviD...AMZN...YTS...PSA)
        is_concatenated_spam = len(raw_name) > 120 or sum(1 for tag in ["webrip", "x264", "x265", "bluray", "yts", "psa"] if tag in norm_name) >= 3
        if prod_type == "retail" or (prod_type != "translated" and not is_concatenated_spam and item.get("provider") == "subsource"):
            for plat_label, patterns in PLATFORM_DEFINITIONS:
                if any(re.search(p, norm_name) for p in patterns):
                    detected_platform = plat_label
                    break

    if not detected_platform and is_explicit_retail and not has_fan_credits_in_preview:
        if "bluray" in norm_comm or "blu-ray" in norm_comm or rel_type == "bluray":
            detected_platform = "BluRay-Retail"
        else:
            detected_platform = "Official-Retail"

    # Final category decision
    if detected_platform and (is_explicit_retail or (prod_type != "translated" and not has_fan_credits_in_comm and not has_fan_credits_in_preview)):
        category = "platform"
    else:
        category = "translator"
        detected_platform = None

    # Extract clean translator/team name for Tier 2
    translator_name = raw_author.strip()
    if norm_comm and category == "translator":
        # Clean decorative symbols from commentary to get team/translator names if present
        cleaned_comm = re.sub(r"[^\u0600-\u06FFa-zA-Z0-9\s&\-\.]", " ", raw_comm)
        cleaned_comm = re.sub(r"\b(web|bluray|blu-ray|remux|hdr|1080p|2160p|720p)\b", "", cleaned_comm, flags=re.I)
        cleaned_comm = re.sub(r"\s+", " ", cleaned_comm).strip(" -|.")
        if len(cleaned_comm) >= 3:
            translator_name = cleaned_comm[:50]

    return {
        "category": category,
        "platform": detected_platform,
        "translator": translator_name or "Unknown"
    }


def is_banned_subtitle(item):
    """Returns True if subtitle comes from OpenSubtitles or is machine-translated."""
    combined = " ".join([
        str(item.get("name") or ""),
        str(item.get("commentary") or ""),
        str(item.get("author") or ""),
        str(item.get("preview") or "")
    ])
    norm = normalize_fancy_unicode(combined)
    return any(b in norm for b in BANNED_SUB_KEYWORDS)


# ==========================================
# 1. SubDL API Integration (Official API Only)
# ==========================================
def search_subdl(query, imdb_id=None, season=None, episode=None, lang="ar", api_key=None):
    cfg = load_config()
    api_key = api_key or cfg.get("services", {}).get("subdl", {}).get("api_key")
    if not api_key:
        return {"error": True, "provider": "subdl", "message": "SubDL API key not configured"}

    params = {"api_key": api_key, "languages": lang, "subs_per_page": 30}
    if imdb_id:
        clean_imdb = imdb_id if str(imdb_id).startswith("tt") else f"tt{imdb_id}"
        params["imdb_id"] = clean_imdb
    else:
        params["film_name"] = query
    if season:
        params["season_number"] = season
    if episode:
        params["episode_number"] = episode

    url = f"https://api.subdl.com/api/v1/subtitles?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            subs_list = data.get("subtitles", [])
            if not subs_list and imdb_id and query:
                fparams = {"api_key": api_key, "languages": lang, "film_name": query, "subs_per_page": 30}
                if season:
                    fparams["season_number"] = season
                if episode:
                    fparams["episode_number"] = episode
                furl = f"https://api.subdl.com/api/v1/subtitles?{urllib.parse.urlencode(fparams)}"
                freq = urllib.request.Request(furl, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(freq, timeout=10) as fresp:
                    fdata = json.loads(fresp.read().decode("utf-8"))
                    subs_list = fdata.get("subtitles", [])

            results = []
            for s in subs_list:
                dl_url = s.get("url", "")
                if dl_url.startswith("/"):
                    dl_url = f"https://dl.subdl.com{dl_url}"
                item = {
                    "provider": "subdl",
                    "id": s.get("subtitlePage") or dl_url,
                    "name": s.get("release_name") or s.get("name") or "",
                    "author": s.get("author") or "",
                    "commentary": s.get("comment") or "",
                    "production_type": "",
                    "release_type": "",
                    "all_releases": [s.get("release_name") or ""],
                    "downloads": 0,
                    "rating_good": 0,
                    "preview": "",
                    "language": s.get("lang") or s.get("language") or "ar",
                    "download_url": dl_url,
                    "hi": bool(s.get("hi", False))
                }
                if not is_banned_subtitle(item):
                    results.append(item)
            return {"success": True, "provider": "subdl", "count": len(results), "subtitles": results}
    except Exception as e:
        return {"error": True, "provider": "subdl", "message": str(e)}


# ==========================================
# 2. SubSource API Integration (Official API Only)
# ==========================================
def search_subsource(query, imdb_id=None, season=None, episode=None, lang="arabic", api_key=None):
    cfg = load_config()
    api_key = api_key or cfg.get("services", {}).get("subsource", {}).get("api_key")
    if not api_key:
        return {"error": True, "provider": "subsource", "message": "SubSource API key not configured"}

    headers = {"User-Agent": "Mozilla/5.0", "X-API-Key": api_key}

    movie_id = None
    if imdb_id:
        clean_imdb = imdb_id if str(imdb_id).startswith("tt") else f"tt{imdb_id}"
        search_url = f"https://api.subsource.net/api/v1/movies/search?searchType=imdb&imdb={clean_imdb}"
    else:
        search_url = f"https://api.subsource.net/api/v1/movies/search?searchType=text&q={urllib.parse.quote(query)}"

    try:
        req = urllib.request.Request(search_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            mdata = json.loads(resp.read().decode("utf-8"))
            items = mdata.get("data", [])
            if items:
                if season:
                    for it in items:
                        if it.get("season") == int(season):
                            movie_id = it.get("movieId")
                            break
                if not movie_id:
                    movie_id = items[0].get("movieId")
            elif imdb_id and query:
                q_url = f"https://api.subsource.net/api/v1/movies/search?searchType=text&q={urllib.parse.quote(query)}"
                q_req = urllib.request.Request(q_url, headers=headers)
                with urllib.request.urlopen(q_req, timeout=10) as q_resp:
                    qmdata = json.loads(q_resp.read().decode("utf-8"))
                    qitems = qmdata.get("data", [])
                    if qitems:
                        movie_id = qitems[0].get("movieId")
    except Exception as e:
        return {"error": True, "provider": "subsource", "message": f"Search failed: {e}"}

    if not movie_id:
        return {"success": True, "provider": "subsource", "count": 0, "subtitles": []}

    sub_lang = "arabic" if lang.lower() in ["ar", "ara", "arabic"] else lang.lower()
    subs_url = f"https://api.subsource.net/api/v1/subtitles?movieId={movie_id}&language={sub_lang}"
    try:
        req = urllib.request.Request(subs_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            sdata = json.loads(resp.read().decode("utf-8"))
            results = []
            for item in sdata.get("data", []):
                sub_id = item.get("subtitleId")
                rel_info = item.get("releaseInfo") or []
                name = rel_info[0] if rel_info else f"Subtitle {sub_id}"
                contribs = item.get("contributors") or []
                author = contribs[0].get("displayname", "") if contribs else ""
                rating = item.get("rating") or {}
                entry = {
                    "provider": "subsource",
                    "id": str(sub_id),
                    "name": name,
                    "author": author,
                    "release_type": item.get("releaseType") or "",
                    "production_type": item.get("productionType") or "",
                    "all_releases": rel_info,
                    "downloads": item.get("downloads", 0),
                    "rating_good": rating.get("good", 0),
                    "rating_bad": rating.get("bad", 0),
                    "commentary": item.get("commentary") or "",
                    "preview": item.get("preview") or "",
                    "hi": bool(item.get("hearingImpaired", False)),
                    "download_url": f"https://api.subsource.net/api/v1/subtitles/{sub_id}/download",
                    "_api_key": api_key
                }
                if not is_banned_subtitle(entry):
                    results.append(entry)
            return {"success": True, "provider": "subsource", "count": len(results), "subtitles": results}
    except Exception as e:
        return {"error": True, "provider": "subsource", "message": f"Subtitles query failed: {e}"}


# ==========================================
# 3. Wyzie Subs API Integration (Optional User Key)
# ==========================================
def search_wyzie(imdb_id, season=None, episode=None, lang="ar", api_key=None):
    if not imdb_id:
        return {"error": True, "provider": "wyzie", "message": "IMDb ID required for Wyzie"}
    cfg = load_config()
    api_key = api_key or cfg.get("services", {}).get("wyzie", {}).get("api_key")
    if not api_key:
        return {"error": True, "provider": "wyzie", "message": "Wyzie API key not configured"}

    clean_imdb = imdb_id if str(imdb_id).startswith("tt") else f"tt{imdb_id}"
    params = {"id": clean_imdb, "language": "ar" if lang in ("ar", "ara", "arabic") else lang, "key": api_key}
    if season:
        params["season"] = season
    if episode:
        params["episode"] = episode

    url = f"https://sub.wyzie.io/search?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, list):
                return {"error": True, "provider": "wyzie", "message": "Unexpected Wyzie response"}
            results = []
            for s in data:
                dl_url = s.get("url") or ""
                if not dl_url:
                    continue
                src_tag = str(s.get("source") or "")
                rel_name = s.get("release") or s.get("media") or f"Wyzie-{src_tag}"
                item = {
                    "provider": "wyzie",
                    "id": dl_url,
                    "name": str(rel_name),
                    "author": src_tag,
                    "commentary": src_tag,
                    "production_type": "",
                    "release_type": "",
                    "all_releases": [str(rel_name)],
                    "downloads": 0,
                    "rating_good": 0,
                    "preview": "",
                    "language": s.get("language") or "ar",
                    "download_url": dl_url,
                    "hi": bool(s.get("isHearingImpaired", False)),
                }
                if not is_banned_subtitle(item):
                    results.append(item)
            return {"success": True, "provider": "wyzie", "count": len(results), "subtitles": results}
    except Exception as e:
        return {"error": True, "provider": "wyzie", "message": str(e)}


def deduce_release_type(name, all_releases=None, commentary=None):
    """Deduces if a subtitle is timed for BluRay/Remux, WEB-DL, or DVD (token-based, no 'nf' in 'info' false hits)."""
    text = (name or "").lower()
    if all_releases:
        text += " " + " ".join([str(r).lower() for r in all_releases])
    if commentary:
        text += " " + normalize_fancy_unicode(commentary)
    tokens = set(re.split(r"[^a-z0-9]+", text))
    bd_sub = ["bluray", "blu-ray", "bdrip", "brrip", "bdremux", "remux"]
    bd_tok = {"uhd", "bd", "framestor", "cinephiles", "epsilon", "fgt", "ctrlhd", "wildcat"}
    web_sub = ["web-dl", "webdl", "webrip", "itunes"]
    web_tok = {"web", "atvp", "amzn", "nf", "dsnp", "hmax", "max", "hbo", "flux", "ethel", "ntb", "pcok", "hulu"}
    has_bd = any(s in text for s in bd_sub) or bool(tokens & bd_tok)
    has_web = any(s in text for s in web_sub) or bool(tokens & web_tok)
    if has_bd and has_web:
        return "both"
    if has_bd:
        return "bluray"
    if has_web:
        return "web"
    return "other"


# ==========================================
# Parallel Search & Two-Tier Ranking (SubSource + SubDL ONLY)
# ==========================================
def _inspect_episode_match(text_blob, season, episode):
    """
    Checks if a subtitle release name/metadata matches the target (season, episode).
    Returns:
      - 'exact': Explicitly matches target episode (e.g. S01E05, 1x05, E05, Ep 5)
      - 'pack': Season pack / complete season without a conflicting episode number
      - 'conflict': Explicitly belongs to a DIFFERENT episode (e.g. S01E01 when target is E05)
      - 'unknown': No explicit episode markers found
    """
    if not episode:
        return "exact"
    s_int = int(season) if season else 1
    e_int = int(episode)
    norm = normalize_fancy_unicode(text_blob or "")

    # 1. Check all SxxExx or SxEx patterns
    se_matches = re.findall(r"(?:^|[^a-z0-9])s0*(\d{1,2})[._\-\s]*e0*(\d{1,3})(?:[._\-\s]*e?0*(\d{1,3}))?(?:$|[^a-z0-9])", norm)
    if se_matches:
        for ms, me1, me2 in se_matches:
            if int(ms) == s_int:
                e1 = int(me1)
                e2 = int(me2) if me2 else e1
                if e1 <= e_int <= e2:
                    return "exact"
        return "conflict"

    # 2. Check 1x05 patterns
    x_matches = re.findall(r"(?:^|[^a-z0-9])0*(\d{1,2})x0*(\d{1,3})(?:$|[^a-z0-9])", norm)
    if x_matches:
        for ms, me in x_matches:
            if int(ms) == s_int and int(me) == e_int:
                return "exact"
        return "conflict"

    # 3. Check standalone Episode / E05 / الحلقة 5 patterns
    ep_matches = re.findall(r"(?:^|[^a-z0-9])(?:ep|episode|e|حلقة|الحلقة)[._\-\s]*0*(\d{1,3})(?:$|[^a-z0-9])", norm)
    if ep_matches:
        if any(int(me) == e_int for me in ep_matches):
            return "exact"
        return "conflict"

    # 4. Check if it's a full season pack
    pack_signals = [
        rf"s0*{s_int}\b", rf"season\s*0*{s_int}\b", r"complete", r"pack",
        r"الموسم", r"موسم\s*كامل", r"كامل"
    ]
    if any(re.search(p, norm) for p in pack_signals):
        return "pack"

    return "unknown"


def search_all_subtitles(query, imdb_id=None, lang="ar", release_type=None, season=None, episode=None, subdl_key=None, subsource_key=None, wyzie_key=None):
    """
    Searches SubSource, SubDL, and optionally Wyzie in parallel,
    strictly filters out wrong episodes for TV series, classifies into Tier 1 (Official Platforms)
    and Tier 2 (Translators/Teams), and deduplicates previews.
    """
    results = {
        "query": query,
        "imdb_id": imdb_id,
        "language": lang,
        "release_type": release_type,
        "sources": {}
    }

    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_subsource = pool.submit(search_subsource, query, imdb_id, season, episode, "arabic" if lang in ["ar", "ara"] else lang, subsource_key)
        fut_subdl = pool.submit(search_subdl, query, imdb_id, season, episode, lang, subdl_key)
        fut_wyzie = pool.submit(search_wyzie, imdb_id, season, episode, lang, wyzie_key) if (wyzie_key or load_config().get("services", {}).get("wyzie", {}).get("api_key")) else None
        results["sources"]["subsource"] = fut_subsource.result()
        results["sources"]["subdl"] = fut_subdl.result()
        if fut_wyzie is not None:
            results["sources"]["wyzie"] = fut_wyzie.result()

    combined = []
    target_rel = (release_type or "").lower()
    target_tokens = set(re.split(r"[^a-z0-9]+", target_rel))
    want_bluray = any(k in target_rel for k in ["remux", "bluray", "blu-ray", "bdrip", "brrip"]) or "uhd" in target_tokens
    want_web = any(k in target_rel for k in ["web-dl", "webrip", "itunes"]) or bool(target_tokens & {"web", "amzn", "nf", "atvp", "dsnp", "hmax"})

    grp_match = re.search(r"-([a-zA-Z0-9_]{2,15})(?:\.[a-z0-9]{2,4})?$", target_rel)
    target_group = grp_match.group(1).lower() if grp_match else ""

    for prov in ["subsource", "subdl", "wyzie"]:
        data = results["sources"].get(prov, {})
        if not data.get("success"):
            continue
        for s in data.get("subtitles", []):
            all_rel_str = " ".join(s.get("all_releases") or [])
            full_blob = f"{s.get('name', '')} {all_rel_str} {s.get('commentary', '')}"

            ep_status = "exact"
            if episode is not None:
                ep_status = _inspect_episode_match(full_blob, season, episode)
                if ep_status == "conflict":
                    continue
            s["ep_match"] = ep_status

            cls_info = classify_subtitle_entry(s)
            s["category"] = cls_info["category"]
            s["platform"] = cls_info["platform"]
            s["translator"] = cls_info["translator"]

            deduced = deduce_release_type(s.get("name"), s.get("all_releases"), s.get("commentary"))
            raw_rel = (s.get("release_type") or "").lower()
            s["deduced_type"] = deduced if deduced != "other" else (raw_rel if raw_rel in ["bluray", "web"] else "other")

            score = 0
            if episode is not None:
                if ep_status == "exact":
                    score += 450
                elif ep_status == "pack":
                    score += 200

            if s["category"] == "platform":
                score += 1000
                if s.get("production_type") == "retail":
                    score += 200
            else:
                score += 300

            eff_type = s["deduced_type"]
            if want_bluray:
                if eff_type in ["bluray", "both"]:
                    score += 220
                elif eff_type == "web":
                    score -= 40
            elif want_web:
                if eff_type in ["web", "both"]:
                    score += 220
                elif eff_type == "bluray":
                    score -= 40

            norm_blob = full_blob.lower()
            if target_group and len(target_group) >= 3 and re.search(rf"\b{re.escape(target_group)}\b", norm_blob):
                score += 260
            blob_tokens = set(re.split(r"[^a-z0-9]+", norm_blob))
            for ptag in ["amzn", "nf", "netflix", "atvp", "itunes", "dsnp", "hmax", "bluray", "remux", "webdl", "webrip"]:
                if ptag in target_tokens and ptag in blob_tokens:
                    score += 90

            trans_lower = (s["translator"] + " " + (s.get("author") or "") + " " + (s.get("commentary") or "")).lower()
            trusted_names = [
                "علي طلال", "ali talal", "dr.ali", "فؤاد الخفاجي", "محمد النعيمي",
                "حيدر المدني", "haider", "زياد ياسر", "كريم الحاج", "أحمد السيد",
                "ahmed elsayed", "nizar", "loki", "عمر", "شيرين", "إسلام", "محمود"
            ]
            if any(t in trans_lower for t in trusted_names):
                score += 90

            score += min(int(s.get("downloads", 0)) // 20, 80)
            score += min(int(s.get("rating_good", 0)) * 5, 60)
            if s.get("rating_bad", 0) > s.get("rating_good", 0):
                score -= 100

            if s.get("hi"):
                score -= 25

            if s.get("preview"):
                s["preview_sig"] = compute_dialogue_signature(s["preview"], is_path=False)

            s["score"] = score
            combined.append(s)

    combined.sort(key=lambda x: x.get("score", 0), reverse=True)

    unique_ranked = []
    seen_preview_entries = []
    for item in combined:
        psig = item.pop("preview_sig", None)
        if psig and psig.get("sample_set"):
            dup_master = None
            for existing_sig, existing_item in seen_preview_entries:
                if are_signatures_duplicate(psig, existing_sig, threshold=0.85):
                    dup_master = existing_item
                    break
            if dup_master is not None:
                if item.get("platform") and item["platform"] not in ["BluRay-Retail", "Official-Retail"]:
                    if dup_master.get("platform") in [None, "BluRay-Retail", "Official-Retail"]:
                        dup_master["platform"] = item["platform"]
                        dup_master["category"] = "platform"
                continue
            seen_preview_entries.append((psig, item))
        unique_ranked.append(item)

    results["ranked_subtitles"] = unique_ranked
    results["platform_subtitles"] = [s for s in unique_ranked if s.get("category") == "platform"]
    results["translator_subtitles"] = [s for s in unique_ranked if s.get("category") == "translator"]
    return results


def vtt_to_srt(vtt_text):
    """Converts WebVTT format to standard SubRip SRT."""
    return cues_to_srt(parse_subtitle_cues(vtt_text))


def ass_to_srt(ass_text):
    """Converts an ASS/SSA subtitle file into clean SRT so all players and alass handle it uniformly."""
    return cues_to_srt(_parse_ass_cues(ass_text))


def download_subtitle_file(sub_item, output_dir, file_basename=None):
    os.makedirs(output_dir, exist_ok=True)
    provider = sub_item.get("provider")
    cfg = load_config()

    headers = {"User-Agent": "Mozilla/5.0"}
    if provider == "subsource":
        api_key = sub_item.get("_api_key") or cfg.get("services", {}).get("subsource", {}).get("api_key")
        if api_key:
            headers["X-API-Key"] = api_key

    dl_url = sub_item.get("download_url")
    if not dl_url:
        return {"error": True, "message": "No download URL found for subtitle"}

    try:
        req = urllib.request.Request(dl_url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            content = resp.read()
    except Exception as e:
        return {"error": True, "message": f"Download failed: {e}"}

    extracted_files = []
    if content.startswith(b"PK\x03\x04"):
        z = zipfile.ZipFile(io.BytesIO(content))
        valid_entries = [
            n for n in z.namelist()
            if n.lower().endswith((".srt", ".ass", ".ssa", ".vtt"))
            and not n.startswith("__MACOSX")
            and not os.path.basename(n).startswith(".")
        ]
        srt_entries = [n for n in valid_entries if n.lower().endswith(".srt")]
        pool_entries = srt_entries if srt_entries else valid_entries

        chosen_entry = None
        if file_basename and pool_entries:
            ep_match = re.search(r'(?:^|[^a-zA-Z0-9])[sS]0*(\d{1,2})[._\-\s]*[eE]0*(\d{1,3})(?:$|[^a-zA-Z0-9])', file_basename)
            if ep_match:
                s_int, e_int = int(ep_match.group(1)), int(ep_match.group(2))
                patterns = [
                    rf'(?:^|[^a-zA-Z0-9])[sS]0*{s_int}[._\-\s]*[eE]0*{e_int}(?!\d)',
                    rf'(?:^|[^0-9])0*{s_int}[xX]0*{e_int}(?!\d)',
                    rf'(?:^|[^a-zA-Z0-9])[eE][pP]?[._\-\s]*0*{e_int}(?!\d)',
                    rf'(?:episode|حلقة|الحلقة)[._\-\s]*0*{e_int}(?!\d)',
                    rf'(?:^|[/\\._\-\s])0*{s_int}{e_int:02d}(?!\d)',
                    rf'(?:^|[/\\._\-\s])0*{e_int:02d}(?=\.(?:srt|ass|ssa|vtt)$)',
                ]
                for p in patterns:
                    for ve in pool_entries:
                        if re.search(p, ve, re.IGNORECASE):
                            chosen_entry = ve
                            break
                    if chosen_entry:
                        break

                if not chosen_entry and len(pool_entries) > 1:
                    return {"error": True, "message": f"Episode S{s_int:02d}E{e_int:02d} not found inside ZIP archive"}
                if not chosen_entry and len(pool_entries) == 1:
                    if _inspect_episode_match(pool_entries[0], s_int, e_int) == "conflict":
                        return {"error": True, "message": f"Single file in ZIP belongs to a different episode: {pool_entries[0]}"}

        if not chosen_entry and pool_entries:
            chosen_entry = pool_entries[0]

        if chosen_entry:
            raw_bytes = z.read(chosen_entry)
            target_name = f"{file_basename}.srt" if file_basename else os.path.splitext(os.path.basename(chosen_entry))[0] + ".srt"
            target_name = re.sub(r'[\\/*?:"<>|\x00-\x1f]', '_', target_name).strip(" .") or "subtitle.srt"
            target_path = os.path.join(output_dir, target_name)
            with open(target_path, "wb") as out_f:
                out_f.write(raw_bytes)
            if convert_to_utf8_bom(target_path, apply_rtl_fix=True):
                extracted_files.append(target_path)
            else:
                try:
                    os.remove(target_path)
                except Exception:
                    pass
    else:
        target_name = f"{file_basename}.srt" if file_basename else "subtitle.srt"
        target_name = re.sub(r'[\\/*?:"<>|\x00-\x1f]', '_', target_name).strip(" .") or "subtitle.srt"
        target_path = os.path.join(output_dir, target_name)
        with open(target_path, "wb") as out_f:
            out_f.write(content)
        if convert_to_utf8_bom(target_path, apply_rtl_fix=True):
            extracted_files.append(target_path)
        else:
            try:
                os.remove(target_path)
            except Exception:
                pass

    primary_file = extracted_files[0] if extracted_files else None
    return {"success": bool(primary_file), "files": extracted_files, "file_path": primary_file}


# ==========================================
# Embedded Subtitle Inspection (Local or Remote URL)
# ==========================================
def check_embedded_arabic_sub(video_path_or_url, timeout=12):
    """
    Fast check using ffprobe (or mkvmerge for local files) to see if the movie
    already contains an embedded Arabic subtitle track.
    """
    try:
        cmd = [
            _ff_bin("ffprobe"), "-v", "error",
            "-select_streams", "s",
            "-show_entries", "stream=index,codec_name:stream_tags=language,title",
            "-of", "json",
            video_path_or_url
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            streams = data.get("streams", [])
            arabic_tracks = []
            for s in streams:
                tags = s.get("tags") or {}
                lang = str(tags.get("language") or "").lower()
                title = str(tags.get("title") or "").lower()
                if lang in ["ar", "ara", "arabic"] or "arabic" in title or "عربي" in title or "عربية" in title:
                    arabic_tracks.append({
                        "index": s.get("index"),
                        "codec": s.get("codec_name"),
                        "language": lang or "ara",
                        "title": tags.get("title") or "Arabic"
                    })
            return {
                "success": True,
                "has_embedded_arabic": len(arabic_tracks) > 0,
                "arabic_tracks": arabic_tracks,
                "all_subtitle_streams": streams
            }
    except Exception as e:
        return {"success": False, "has_embedded_arabic": False, "error": str(e)}
    return {"success": False, "has_embedded_arabic": False}


# ==========================================
# PGS (.sup) & Text Reference Subtitle Extractor for Instant alass
# ==========================================
def convert_pgs_sup_to_srt(sup_path, out_srt_path):
    """
    Parses a Blu-ray PGS (.sup) subtitle file's binary headers (magic 'PG' + 90kHz PTS)
    into a frame-accurate dummy SRT file in <0.05s so alass can align against Blu-ray Remuxes!
    """
    if not os.path.exists(sup_path):
        return None
    try:
        with open(sup_path, "rb") as f:
            data = f.read()
    except Exception:
        return None

    n = len(data)
    pos = 0
    cues = []
    active_start_ms = None

    while pos + 13 <= n:
        if data[pos:pos+2] != b"PG":
            next_pg = data.find(b"PG", pos + 1)
            if next_pg == -1:
                break
            pos = next_pg
            continue

        pts_ticks, _dts_ticks, seg_type, seg_size = struct.unpack(">IIBH", data[pos+2:pos+13])
        pts_ms = int(round((pts_ticks / 90.0)))
        payload_start = pos + 13
        payload_end = payload_start + seg_size

        # 0x16 = Presentation Composition Segment (PCS)
        if seg_type == 0x16 and payload_start + 11 <= n:
            num_objects = data[payload_start + 10]
            if num_objects > 0:
                if active_start_ms is None:
                    active_start_ms = pts_ms
                elif pts_ms - active_start_ms >= 400:
                    if pts_ms - active_start_ms <= 15000:
                        cues.append((active_start_ms, pts_ms))
                    active_start_ms = pts_ms
            else:
                if active_start_ms is not None and pts_ms > active_start_ms:
                    dur = pts_ms - active_start_ms
                    if 150 <= dur <= 15000:
                        cues.append((active_start_ms, pts_ms))
                    active_start_ms = None

        pos = payload_end

    if len(cues) < 20:
        return None

    def fmt_ms(ms):
        h = ms // 3600000
        mn = (ms % 3600000) // 60000
        s = (ms % 60000) // 1000
        rem = ms % 1000
        return f"{h:02d}:{mn:02d}:{s:02d},{rem:03d}"

    lines = []
    for idx, (st, et) in enumerate(cues, 1):
        lines.append(f"{idx}\n{fmt_ms(st)} --> {fmt_ms(et)}\nDialogue {idx}\n")

    with open(out_srt_path, "w", encoding="utf-8", newline="\n") as out_f:
        out_f.write("\n".join(lines))
    return out_srt_path if os.path.exists(out_srt_path) and os.path.getsize(out_srt_path) > 1000 else None


def extract_embedded_reference_sub(video_path, out_path=None):
    """
    Extracts an embedded English/foreign subtitle from MKV to serve as a 100% frame-accurate
    ground-truth reference for alass. Supports both Text (SRT/ASS) AND Blu-ray PGS (.sup) tracks!
    """
    if not os.path.exists(video_path):
        return None
    if not out_path:
        out_path = os.path.splitext(video_path)[0] + ".ref_eng.srt"

    mkvmerge_bin = shutil.which("mkvmerge") or r"C:\Program Files\MKVToolNix\mkvmerge.exe"
    mkvextract_bin = shutil.which("mkvextract") or r"C:\Program Files\MKVToolNix\mkvextract.exe"

    if os.path.exists(mkvmerge_bin) and os.path.exists(mkvextract_bin):
        try:
            res = subprocess.run([mkvmerge_bin, "-J", video_path], capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace")
            if res.returncode == 0:
                data = json.loads(res.stdout)
                # 4-tier priority: 1) eng/en/ara/ar TEXT, 2) any non-forced/commentary TEXT,
                # 3) eng/en/ara/ar PGS, 4) any non-forced/commentary PGS
                text_p1, text_p2 = None, None
                pgs_p3, pgs_p4 = None, None

                for t in data.get("tracks", []):
                    if t.get("type") != "subtitles":
                        continue
                    props = t.get("properties") or {}
                    lang = str(props.get("language") or "").lower()
                    tname = str(props.get("track_name") or "").lower()
                    codec = str(t.get("codec") or "").lower()
                    if props.get("forced_track") or "forced" in tname or "commentary" in tname or "signs" in tname:
                        continue
                    is_pref_lang = lang in ("eng", "en", "ara", "ar")
                    if ("subrip" in codec or "text" in codec or "utf8" in codec or "ass" in codec or "ssa" in codec):
                        if is_pref_lang and text_p1 is None:
                            text_p1 = (t.get("id"), codec)
                        elif text_p2 is None:
                            text_p2 = (t.get("id"), codec)
                    elif "pgs" in codec or "hdmv" in codec:
                        if is_pref_lang and pgs_p3 is None:
                            pgs_p3 = t.get("id")
                        elif pgs_p4 is None:
                            pgs_p4 = t.get("id")

                text_track_id = text_p1 or text_p2
                pgs_track_id = pgs_p3 or pgs_p4

                # 1. Prefer embedded text track (SRT/ASS)
                if text_track_id is not None:
                    tid, tcodec = text_track_id
                    raw_ext = out_path + (".ass" if ("ass" in tcodec or "ssa" in tcodec) else "")
                    ext_res = subprocess.run([mkvextract_bin, "tracks", video_path, f"{tid}:{raw_ext}"], capture_output=True, encoding="utf-8", errors="replace", timeout=90)
                    if ext_res.returncode == 0 and os.path.exists(raw_ext) and os.path.getsize(raw_ext) > 1000:
                        if raw_ext.endswith(".ass"):
                            with open(raw_ext, "r", encoding="utf-8-sig", errors="ignore") as f:
                                srt_conv = ass_to_srt(f.read())
                            try:
                                os.remove(raw_ext)
                            except Exception:
                                pass
                            if srt_conv.strip():
                                with open(out_path, "w", encoding="utf-8", newline="\n") as out_f:
                                    out_f.write(srt_conv)
                                return out_path
                        else:
                            return out_path

                # 2. Fallback to Blu-ray PGS (.sup) track -> convert timestamps to SRT for alass!
                if pgs_track_id is not None:
                    sup_temp = out_path + ".sup"
                    ext_res = subprocess.run([mkvextract_bin, "tracks", video_path, f"{pgs_track_id}:{sup_temp}"], capture_output=True, encoding="utf-8", errors="replace", timeout=120)
                    if ext_res.returncode == 0 and os.path.exists(sup_temp):
                        conv_res = convert_pgs_sup_to_srt(sup_temp, out_path)
                        try:
                            os.remove(sup_temp)
                        except Exception:
                            pass
                        if conv_res:
                            return conv_res
        except Exception:
            pass

    # Fallback with ffmpeg for text streams (e.g., MP4 mov_text)
    for map_spec in ("0:s:m:language:eng?", "0:s:0"):
        try:
            cmd = [_ff_bin("ffmpeg"), "-y", "-i", video_path, "-map", map_spec, "-c:s", "srt", out_path]
            subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
                return out_path
        except Exception:
            pass
    return None


# ==========================================
# Built-in Sync Engine (needs only numpy + ffmpeg)
#   1. Speech map of the movie audio (webrtcvad if installed, otherwise a speech-band energy detector),
#      or a cue map of the embedded reference subtitle.
#   2. Global FFT cross-correlation over every common FPS ratio (23.976 / 24 / 25) -> offset + FPS.
#   3. alass-style dynamic programming per cue (10 ms grid) -> handles cuts / ad breaks / different edits.
#   4. Independent verification: early / middle / late thirds must each be locally optimal.
# ==========================================
SYNC_FRAME_SEC = 0.01
FPS_RATIOS = [
    1.0,
    25.0 / (24000 / 1001), (24000 / 1001) / 25.0,
    24.0 / (24000 / 1001), (24000 / 1001) / 24.0,
    25.0 / 24.0, 24.0 / 25.0,
]
_SPEECH_CACHE = {}


def _get_np():
    try:
        import numpy as np
        return np
    except Exception:
        return None


def _ff_bin(name):
    found = shutil.which(name)
    if found:
        return found
    skill_dir = os.path.dirname(os.path.abspath(__file__))
    for cand in (
        os.path.join(skill_dir, "bin", "alass-windows64", "ffmpeg", "bin", f"{name}.exe"),
        os.path.join(skill_dir, "bin", "ffmpeg", "bin", f"{name}.exe"),
        rf"C:\ffmpeg\bin\{name}.exe",
        os.path.expanduser(rf"~\ffmpeg\bin\{name}.exe"),
        rf"C:\Program Files\ffmpeg\bin\{name}.exe",
    ):
        if os.path.exists(cand):
            return cand
    return name


def _pick_audio_stream(video_path):
    """Returns (relative audio index, channels) of the default audio track."""
    try:
        res = subprocess.run(
            [_ff_bin("ffprobe"), "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index,channels:stream_disposition=default", "-of", "json", video_path],
            capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")
        streams = json.loads(res.stdout or "{}").get("streams") or []
    except Exception:
        streams = []
    if not streams:
        return 0, 2
    pick = 0
    for i, st in enumerate(streams):
        if (st.get("disposition") or {}).get("default") == 1:
            pick = i
            break
    try:
        ch = int(streams[pick].get("channels") or 2)
    except Exception:
        ch = 2
    return pick, ch


def _energy_vad_features(np, pcm, sr):
    hop = int(sr * SYNC_FRAME_SEC)
    n = len(pcm) // hop
    if n <= 0:
        return np.zeros(0, np.float32), np.zeros(0, np.float32)
    frames = pcm[: n * hop].astype(np.float32).reshape(n, hop) * np.hanning(hop).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    freqs = np.fft.rfftfreq(hop, 1.0 / sr)
    band = (freqs >= 250) & (freqs <= 3500)
    be = spec[:, band].sum(axis=1)
    tot = spec.sum(axis=1) + 1e-9
    return np.log10(be + 1.0).astype(np.float32), (be / tot).astype(np.float32)


def _features_to_mask(np, loge, ratio):
    n = len(loge)
    if n == 0:
        return np.zeros(0, np.int8)
    g_lo, g_hi = np.percentile(loge, 15), np.percentile(loge, 97)
    g_thr = g_lo + 0.40 * (g_hi - g_lo)
    blk = 6000  # 60 s blocks: adapt to loud / quiet scenes
    thr = np.empty(n, np.float32)
    for b0 in range(0, n, blk):
        seg = loge[b0:b0 + blk]
        lo, hi = np.percentile(seg, 15), np.percentile(seg, 97)
        thr[b0:b0 + blk] = 0.5 * (lo + 0.40 * (hi - lo)) + 0.5 * g_thr
    raw = ((loge > thr) & (ratio > 0.35)).astype(np.float32)
    sm = np.convolve(raw, np.ones(15, np.float32) / 15.0, mode="same") > 0.4
    return sm.astype(np.int8)


def extract_speech_signal(video_path, timeout=1500):
    """
    Returns a numpy int8 array (1 = speech) with one value per 10 ms of the movie's main audio track.
    Cached in memory and on disk, so several subtitles for the same movie cost one audio pass.
    """
    np = _get_np()
    if np is None or not video_path or not os.path.exists(video_path):
        return None
    try:
        st = os.stat(video_path)
        key = f"{os.path.abspath(video_path)}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return None
    if key in _SPEECH_CACHE:
        return _SPEECH_CACHE[key]
    import tempfile
    cache_dir = os.path.join(tempfile.gettempdir(), "subsync_speech_cache")
    cache_file = os.path.join(cache_dir, hashlib.md5(key.encode("utf-8")).hexdigest() + ".npy")
    if os.path.exists(cache_file):
        try:
            arr = np.load(cache_file)
            _SPEECH_CACHE[key] = arr
            return arr
        except Exception:
            pass

    try:
        import webrtcvad
        vad = webrtcvad.Vad(3)
    except Exception:
        vad = None

    sr = 16000
    a_idx, channels = _pick_audio_stream(video_path)
    attempts = ([["-af", "pan=mono|c0=FC"]] if channels >= 6 else []) + [["-ac", "1"]]
    hop_bytes = int(sr * SYNC_FRAME_SEC) * 2
    for af in attempts:
        cmd = [_ff_bin("ffmpeg"), "-nostdin", "-v", "error", "-i", video_path, "-map", f"0:a:{a_idx}",
               "-vn", "-sn", "-dn", *af, "-ar", str(sr), "-acodec", "pcm_s16le", "-f", "s16le", "pipe:1"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except Exception:
            return None
        parts_e, parts_r, parts_v = [], [], []
        leftover = b""
        t0 = time.time()
        try:
            while True:
                buf = proc.stdout.read(hop_bytes * 3000)
                if not buf:
                    break
                buf = leftover + buf
                usable = len(buf) - (len(buf) % hop_bytes)
                leftover = buf[usable:]
                buf = buf[:usable]
                if not buf:
                    continue
                if vad is not None:
                    bits = bytearray(usable // hop_bytes)
                    for k in range(len(bits)):
                        try:
                            bits[k] = 1 if vad.is_speech(buf[k * hop_bytes:(k + 1) * hop_bytes], sr) else 0
                        except Exception:
                            bits[k] = 0
                    parts_v.append(np.frombuffer(bytes(bits), dtype=np.int8))
                else:
                    e, r = _energy_vad_features(np, np.frombuffer(buf, dtype="<i2"), sr)
                    parts_e.append(e)
                    parts_r.append(r)
                if time.time() - t0 > timeout:
                    proc.kill()
                    break
        finally:
            try:
                proc.stdout.close()
                proc.wait(timeout=30)
            except Exception:
                pass
        if vad is not None:
            if not parts_v:
                continue
            raw = np.concatenate(parts_v).astype(np.float32)
            mask = (np.convolve(raw, np.ones(5, np.float32) / 5.0, mode="same") > 0.5).astype(np.int8)
        else:
            if not parts_e:
                continue
            mask = _features_to_mask(np, np.concatenate(parts_e), np.concatenate(parts_r))
        if len(mask) < 6000 or mask.mean() < 0.01:
            continue
        _SPEECH_CACHE[key] = mask
        try:
            os.makedirs(cache_dir, exist_ok=True)
            np.save(cache_file, mask)
        except Exception:
            pass
        return mask
    return None


def _cues_to_mask(np, cues, n, ratio=1.0, offset=0.0):
    m = np.zeros(n, np.int8)
    for c in cues:
        a = int(round((c[0] * ratio + offset) / SYNC_FRAME_SEC))
        b = int(round((c[1] * ratio + offset) / SYNC_FRAME_SEC))
        if b <= 0 or a >= n:
            continue
        m[max(0, a):min(n, b)] = 1
    return m


def cues_signal(np, cues, pad_s=120.0):
    end = max(c[1] for c in cues)
    return _cues_to_mask(np, cues, int((end + pad_s) / SYNC_FRAME_SEC))


def _global_align(np, cues, sig01, ratios=None, max_offset_s=900.0, pm=None, point_cues=False):
    """FFT cross-correlation of +-1 maps for each FPS ratio. Returns (ratio, offset_s, details).
    pm: optional ready-made weight signal (+1 speech/cue, negative = known silence, 0 = unknown).
    point_cues: cues are single instants (start times only) -> subtitle map is impulses, not +-1 intervals."""
    ratios = ratios or FPS_RATIOS
    a = pm.astype(np.float32) if pm is not None else sig01.astype(np.float32) * 2.0 - 1.0
    n = len(a)
    max_end = max(c[1] for c in cues)
    m_max = int(max_end * max(ratios) / SYNC_FRAME_SEC) + 10
    nfft = 1 << int(np.ceil(np.log2(n + m_max + 1)))
    A = np.fft.rfft(a, nfft)
    K = min(int(max_offset_s / SYNC_FRAME_SEC), nfft // 2 - 1)
    lags = np.concatenate([np.arange(-K, 0), np.arange(0, K + 1)])
    details = []
    for r in ratios:
        m = int(max_end * r / SYNC_FRAME_SEC) + 10
        b = _cues_to_mask(np, cues, m, ratio=r).astype(np.float32)
        if not point_cues:
            b = b * 2.0 - 1.0
        corr = np.fft.irfft(A * np.conj(np.fft.rfft(b, nfft)), nfft)
        vals = np.concatenate([corr[nfft - K:], corr[:K + 1]])
        i = int(np.argmax(vals))
        details.append({"ratio": r, "offset": float(lags[i] * SYNC_FRAME_SEC), "score": float(vals[i])})
    base = details[0]
    best = max(details, key=lambda d: d["score"])
    margin = (0.02 * len(cues)) if point_cues else (0.004 * n)
    if best["ratio"] != 1.0 and best["score"] - base["score"] < margin:
        best = base
    return best["ratio"], best["offset"], details


def _cue_frames(np, cues, ratio):
    S = np.array([int(round(c[0] * ratio / SYNC_FRAME_SEC)) for c in cues], dtype=np.int64)
    E = np.array([int(round(c[1] * ratio / SYNC_FRAME_SEC)) for c in cues], dtype=np.int64)
    E = np.maximum(E, S + 1)
    return S, E


def _prefix_pm(np, sig01, pm=None):
    if pm is not None:
        P = np.zeros(len(pm) + 1, np.float64)
        np.cumsum(pm.astype(np.float64), out=P[1:])
        return P
    P = np.zeros(len(sig01) + 1, np.int64)
    np.cumsum(sig01.astype(np.int64) * 2 - 1, out=P[1:])
    return P


def _cue_offset_scores(np, P, n, s, e, offs, outside_w=1.0):
    """Speech agreement (+1 per speech frame, -1 otherwise and outside the movie) of one cue at every offset."""
    rs, re_ = s + offs, e + offs
    cs, ce = np.clip(rs, 0, n), np.clip(re_, 0, n)
    outside = (re_ - rs) - (ce - cs)
    return (P[ce] - P[cs] - outside_w * outside).astype(np.float64)


def _dp_refine(np, cues, sig01, ratio, base_off_s, window_s=45.0, penalty=None, pm=None, outside_w=1.0, max_runs=12):
    """alass-style DP: every cue picks an offset (10 ms grid); changing offset costs `penalty`."""
    n = len(pm) if pm is not None else len(sig01)
    P = _prefix_pm(np, sig01, pm)
    S, E = _cue_frames(np, cues, ratio)
    lens = E - S
    W = int(window_s / SYNC_FRAME_SEC)
    base = int(round(base_off_s / SYNC_FRAME_SEC))
    offs = np.arange(base - W, base + W + 1, dtype=np.int64)
    if penalty is None:
        penalty = float(np.clip(3.0 * np.median(lens), 300.0, 900.0)) if pm is None else 3.0
    m = len(cues)
    back_sw = np.zeros((m, len(offs)), dtype=bool)
    back_arg = np.zeros(m, dtype=np.int64)
    sc = _cue_offset_scores(np, P, n, S[0], E[0], offs, outside_w)
    dp = sc.copy()
    const_total = sc.copy()
    for j in range(1, m):
        sc = _cue_offset_scores(np, P, n, S[j], E[j], offs, outside_w)
        const_total += sc
        bi = int(np.argmax(dp))
        bv = dp[bi] - penalty
        sw = bv > dp
        dp = np.where(sw, bv, dp) + sc
        back_sw[j] = sw
        back_arg[j] = bi
    idx = int(np.argmax(dp))
    pw_total = float(dp[idx])
    chosen = np.empty(m, dtype=np.int64)
    for j in range(m - 1, -1, -1):
        chosen[j] = idx
        if j > 0 and back_sw[j, idx]:
            idx = int(back_arg[j])
    ci = int(np.argmax(const_total))
    const_off = float(offs[ci] * SYNC_FRAME_SEC)
    const_score = float(const_total[ci])
    per_cue = offs[chosen] * SYNC_FRAME_SEC

    runs = []
    for j, o in enumerate(per_cue):
        if runs and abs(runs[-1][2] - o) < 1e-9:
            runs[-1][1] = j
        else:
            runs.append([j, j, float(o)])
    gain_needed = penalty if pm is not None else max(2.0 * penalty, 0.01 * float(lens.sum()))  # sparse mode: penalty already paid inside pw_total
    if len(runs) > 1 and len(runs) <= max_runs and (pw_total - const_score) >= gain_needed:
        # Boundary refinement: best split cue between neighbouring runs, never letting a cue jump before its predecessor
        def _one(j, off_s):
            o = np.array([int(round(off_s / SYNC_FRAME_SEC))], dtype=np.int64)
            return float(_cue_offset_scores(np, P, n, S[j], E[j], o, outside_w)[0])
        for r_i in range(len(runs) - 1):
            ra, rb = runs[r_i], runs[r_i + 1]
            oa, ob = ra[2], rb[2]
            lo_j = max(ra[0] + 1, rb[0] - 15)
            hi_j = min(rb[1], rb[0] + 15)
            best_k, best_v = rb[0], None
            for k in range(lo_j, hi_j + 1):
                prev_end = cues[k - 1][1] * ratio + oa
                if cues[k][0] * ratio + ob < prev_end - 0.25:
                    continue
                v = sum(_one(j, oa) for j in range(lo_j - 1, k)) + sum(_one(j, ob) for j in range(k, hi_j + 1))
                if best_v is None or v > best_v:
                    best_v, best_k = v, k
            if best_v is not None and best_k != rb[0]:
                ra[1] = best_k - 1
                rb[0] = best_k
        per_cue = np.empty(m, dtype=np.float64)
        for a_j, b_j, o in runs:
            per_cue[a_j:b_j + 1] = o
        return [float(o) for o in per_cue], runs, pw_total
    return [const_off] * m, [[0, m - 1, const_off]], const_score


def signal_timing_check(np, cues, sig01, search_s=2.5, is_reference=False):
    """
    Independent verification: splits the subtitle into early / middle / late thirds and checks that each third
    is already at its best position (no shift within +-search_s improves it).
    Returns dict(matched, offset, drift, precision, lift, seg_deltas).
    """
    n = len(sig01)
    if not cues or n == 0:
        return {"matched": False, "offset": 0.0, "drift": 99.0, "precision": 0.0, "lift": 0.0, "seg_deltas": []}
    P = _prefix_pm(np, sig01)
    S, E = _cue_frames(np, cues, 1.0)
    cs, ce = np.clip(S, 0, n), np.clip(E, 0, n)
    lens = E - S
    speech_on = ((P[ce] - P[cs]) + (ce - cs)) // 2
    precision = float(speech_on.sum()) / max(1.0, float(lens.sum()))
    lo, hi = int(max(0, S.min())), int(min(n, E.max()))
    base_frac = float(sig01[lo:hi].mean()) if hi > lo else float(sig01.mean())
    lift = precision / max(1e-3, base_frac)

    K = int(search_s / SYNC_FRAME_SEC)
    offs = np.arange(-K, K + 1, dtype=np.int64)
    m = len(cues)
    thirds = [(0, m // 3), (m // 3, (2 * m) // 3), ((2 * m) // 3, m)] if m >= 9 else [(0, m)]
    deltas, oks = [], []
    for a, b in thirds:
        if b <= a:
            continue
        rs = S[a:b, None] + offs[None, :]
        re_ = E[a:b, None] + offs[None, :]
        c_s, c_e = np.clip(rs, 0, n), np.clip(re_, 0, n)
        tot = (P[c_e] - P[c_s] - ((re_ - rs) - (c_e - c_s))).sum(axis=0).astype(np.float64)
        bi = int(np.argmax(tot))
        d = float(offs[bi] * SYNC_FRAME_SEC)
        seg_frames = float(lens[a:b].sum())
        near_opt = tot[K] >= tot[bi] - 0.01 * seg_frames
        deltas.append(d)
        oks.append(abs(d) <= 0.20 or near_opt)
    med = sorted(deltas)[len(deltas) // 2] if deltas else 0.0
    drift = (max(deltas) - min(deltas)) if deltas else 0.0

    # Significance vs a null distribution: the same cues placed 30-300 s away. A subtitle of another movie / cut
    # can be "optimized" onto speech, but it never stands far above its own null distribution.
    null_offs = np.array([s * k for k in (31, 47, 63, 82, 101, 127, 151, 179, 211, 243, 277, 299) for s in (-1, 1)], dtype=np.float64)
    null_fr = np.round(null_offs / SYNC_FRAME_SEC).astype(np.int64)

    def _precision_at(a, b, offs_fr):
        rs = S[a:b, None] + offs_fr[None, :]
        re_ = E[a:b, None] + offs_fr[None, :]
        c_s, c_e = np.clip(rs, 0, n), np.clip(re_, 0, n)
        on = ((P[c_e] - P[c_s]) + (c_e - c_s)) // 2
        return on.sum(axis=0) / max(1.0, float(lens[a:b].sum()))

    def _signif(a, b):
        nulls = _precision_at(a, b, null_fr)
        cur = float(_precision_at(a, b, np.array([0], dtype=np.int64))[0])
        return (cur - float(nulls.mean())) / max(0.01, float(nulls.std()))

    z_all = _signif(0, m)
    z_thirds = [_signif(a, b) for a, b in thirds if b > a]
    min_lift = 1.5 if is_reference else 1.25
    matched = (bool(oks) and all(oks) and lift >= min_lift and z_all >= 6.0
               and all(z >= 3.0 for z in z_thirds))
    return {"matched": matched, "offset": round(med, 3), "drift": round(drift, 3), "precision": round(precision, 4),
            "lift": round(lift, 3), "significance": round(z_all, 1), "thirds_significance": [round(z, 1) for z in z_thirds],
            "seg_deltas": [round(d, 3) for d in deltas]}


def builtin_align_subtitle(sub_path, sig01, out_path, allow_fps=True, max_offset_s=900.0):
    """
    Aligns any subtitle to a timing signal (speech map or reference-cue map) and writes clean SRT to out_path.
    Returns info dict (mode, ratio, offset, segments) or None.
    """
    np = _get_np()
    if np is None or sig01 is None or len(sig01) < 6000:
        return None
    cues = parse_subtitle_cues(read_subtitle_text(sub_path))
    if len(cues) < 8:
        return None
    ratio, g_off, details = _global_align(np, cues, sig01, FPS_RATIOS if allow_fps else [1.0], max_offset_s)
    per_cue, runs, _ = _dp_refine(np, cues, sig01, ratio, g_off)
    new_cues = []
    for (st, et, txt), o in zip(cues, per_cue):
        ns, ne = st * ratio + o, et * ratio + o
        if ne <= 0.05:
            continue
        new_cues.append((max(0.0, ns), ne, txt))
    new_cues.sort(key=lambda c: c[0])
    if len(new_cues) < 5:
        return None
    with open(out_path, "w", encoding="utf-8-sig", newline="\n") as f:
        f.write(cues_to_srt(new_cues))

    if len(runs) > 1:
        mode = "piecewise"
    elif abs(ratio - 1.0) > 1e-6:
        mode = "affine"
    elif abs(runs[0][2]) < 0.05:
        mode = "natural"
    else:
        mode = "constant"
    segments = [{"from": round(cues[a][0], 2), "to": round(cues[b][1], 2), "offset": round(o, 3)} for a, b, o in runs]
    return {"mode": mode, "ratio": round(ratio, 7), "offset": round(runs[0][2], 3), "segments": segments, "path": out_path}


# ==========================================
# Timing Verification & alass Synchronization
# ==========================================
def get_alass_bin():
    skill_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        shutil.which("alass"),
        shutil.which("alass-cli"),
        os.path.join(skill_dir, "bin", "alass-windows64", "bin", "alass-cli.exe"),
        os.path.join(skill_dir, "bin", "alass-windows64", "alass.bat"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def parse_sub_timestamps(sub_path):
    """Returns (first_start_sec, last_end_sec, all_starts_list) from any subtitle file."""
    cues = parse_subtitle_cues(read_subtitle_text(sub_path))
    if not cues:
        return None, None, []
    return cues[0][0], max(c[1] for c in cues), [c[0] for c in cues]


def shift_subtitle_timestamps(sub_path, offset_seconds, output_path=None):
    """Shifts all timestamps in an SRT file by offset_seconds (+ for delay, - for advance)."""
    if not os.path.exists(sub_path):
        return {"error": True, "message": f"Subtitle file not found: {sub_path}"}

    with open(sub_path, "r", encoding="utf-8-sig", errors="ignore") as f:
        content = f.read()

    def shift_match(match):
        h1, m1, s1, ms1, h2, m2, s2, ms2 = match.groups()
        ms_start = (int(h1) * 3600 + int(m1) * 60 + int(s1)) * 1000 + int(ms1)
        ms_end = (int(h2) * 3600 + int(m2) * 60 + int(s2)) * 1000 + int(ms2)

        diff_ms = int(round(offset_seconds * 1000))
        new_start = max(0, ms_start + diff_ms)
        new_end = max(new_start + 500, ms_end + diff_ms)

        def fmt(ms_val):
            nh = ms_val // 3600000
            nm = (ms_val % 3600000) // 60000
            ns = (ms_val % 60000) // 1000
            nms = ms_val % 1000
            return f"{nh:02d}:{nm:02d}:{ns:02d},{nms:03d}"

        return f"{fmt(new_start)} --> {fmt(new_end)}"

    pattern = r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
    new_content = re.sub(pattern, shift_match, content)

    if not output_path:
        base, ext = os.path.splitext(sub_path)
        output_path = f"{base}.shifted{ext}"

    with open(output_path, "w", encoding="utf-8-sig", newline="\n") as out_f:
        out_f.write(new_content)

    return {
        "success": True,
        "output_file": output_path,
        "offset_applied": offset_seconds,
        "message": f"Shifted subtitle by {offset_seconds:+.3f}s successfully"
    }


def _nearest_sorted_val(sorted_vals, target):
    """Returns the closest value to target in a non-empty sorted list in O(log N)."""
    idx = bisect.bisect_left(sorted_vals, target)
    if idx == 0:
        return sorted_vals[0]
    if idx == len(sorted_vals):
        return sorted_vals[-1]
    before = sorted_vals[idx - 1]
    after = sorted_vals[idx]
    return before if (target - before) <= (after - target) else after


def check_timing_against_reference(sub_path, ref_sub_path):
    """
    Compares external Arabic subtitle timestamps against extracted reference subtitle (.ref_eng.srt)
    across 3 balanced segments (Early, Mid, Late) using 0.1s histogram cross-correlation
    + 1-to-1 per-reference-cue median refinement.
    Returns (is_matched, offset_seconds, drift_seconds).
    """
    _, _, sub_starts = parse_sub_timestamps(sub_path)
    _, _, ref_starts = parse_sub_timestamps(ref_sub_path)
    if not sub_starts or not ref_starts:
        return False, 0.0, 0.0

    sub_sorted = sorted(sub_starts)
    ref_sorted = sorted(ref_starts)
    t_min, t_max = ref_sorted[0], ref_sorted[-1]
    span = max(1.0, t_max - t_min)

    seg_early = [t for t in ref_sorted if (t_min + 0.05 * span) <= t <= (t_min + 0.33 * span)]
    seg_mid = [t for t in ref_sorted if (t_min + 0.33 * span) < t <= (t_min + 0.66 * span)]
    seg_late = [t for t in ref_sorted if (t_min + 0.66 * span) < t <= (t_min + 0.95 * span)]
    segs = [seg_early, seg_mid, seg_late]

    if any(len(s) < 8 for s in segs) and len(ref_sorted) >= 9:
        n_ref = len(ref_sorted)
        segs = [
            ref_sorted[: n_ref // 3],
            ref_sorted[n_ref // 3 : (2 * n_ref) // 3],
            ref_sorted[(2 * n_ref) // 3 :],
        ]

    nonempty_segs = [s for s in segs if s]
    if not nonempty_segs:
        return False, 0.0, 99.0

    def _solve_segment_peak(seg_ref):
        buckets = Counter()
        for r in seg_ref:
            lo = bisect.bisect_left(sub_sorted, r - 90.0)
            hi = bisect.bisect_right(sub_sorted, r + 90.0)
            for s in sub_sorted[lo:hi]:
                buckets[round(r - s, 1)] += 1
        if not buckets:
            return None, 0

        top_cands = [b for b, _ in buckets.most_common(5)]
        if 0.0 not in top_cands:
            top_cands.append(0.0)

        best_inliers = []
        best_med_abs = float("inf")
        for cand in top_cands:
            inliers = []
            for r in seg_ref:
                closest_s = _nearest_sorted_val(sub_sorted, r - cand)
                if abs((r - cand) - closest_s) <= 0.45:
                    inliers.append(r - closest_s)
            if inliers:
                med_val = sorted(inliers)[len(inliers) // 2]
                if len(inliers) > len(best_inliers) or (len(inliers) == len(best_inliers) and abs(med_val) < best_med_abs):
                    best_inliers = inliers
                    best_med_abs = abs(med_val)

        if not best_inliers:
            return None, 0

        best_inliers.sort()
        med_off = best_inliers[len(best_inliers) // 2]
        refined = []
        for r in seg_ref:
            closest_s = _nearest_sorted_val(sub_sorted, r - med_off)
            if abs((r - med_off) - closest_s) <= 0.45:
                refined.append(r - closest_s)
        if not refined:
            return None, 0
        refined.sort()
        return refined[len(refined) // 2], len(refined)

    valid_peaks = []
    inlier_cnts = []
    for seg_ref in nonempty_segs:
        pk, cnt = _solve_segment_peak(seg_ref)
        min_req = max(4, int(0.12 * len(seg_ref)))
        if pk is not None and cnt >= min_req:
            valid_peaks.append(pk)
            inlier_cnts.append(cnt)

    if len(valid_peaks) < min(2, len(nonempty_segs)):
        return False, 0.0, 99.0

    total_seg_cues = max(1, sum(len(seg) for seg in nonempty_segs))
    match_ratio = sum(inlier_cnts) / float(total_seg_cues)
    med_offset = sorted(valid_peaks)[len(valid_peaks) // 2]
    max_abs_off = max(abs(p) for p in valid_peaks)
    drift = max(valid_peaks) - min(valid_peaks)
    is_matched = (max_abs_off <= 0.35 and drift <= 0.25 and match_ratio >= 0.30)
    return is_matched, round(med_offset, 3), round(drift, 3)


def _build_local_ref_data_from_srt(ref_sub_path):
    """
    Builds a 5-window ref_data dict directly from a local reference SRT file (.ref_eng.srt)
    so _solve_stream_sync_model can solve constant, FPS affine, and piecewise shifts in <0.05s.
    """
    _, last_end, ref_starts = parse_sub_timestamps(ref_sub_path)
    if not ref_starts or len(ref_starts) < 15:
        return None

    ref_sorted = sorted(ref_starts)
    dur = float(last_end or ref_sorted[-1] or 0.0)
    if dur <= 30.0:
        return None

    fractions = (0.08, 0.27, 0.48, 0.68, 0.86)
    half_win = 22.5
    windows = []
    seen_cues = []

    for frac in fractions:
        center = dur * frac
        ws = max(0.0, center - half_win)
        we = min(dur + 5.0, center + half_win)
        cues_in_w = [r for r in ref_sorted if ws <= r <= we]

        # Expand window if sparse, or snap center to nearest dense cue cluster inside this quintile band
        if len(cues_in_w) < 4:
            ws_exp = max(0.0, center - 60.0)
            we_exp = min(dur + 5.0, center + 60.0)
            exp_cues = [r for r in ref_sorted if ws_exp <= r <= we_exp]
            if len(exp_cues) >= 4:
                ws, we = ws_exp, we_exp
                cues_in_w = exp_cues
            elif ref_sorted:
                nearest_r = _nearest_sorted_val(ref_sorted, center)
                ws = max(0.0, nearest_r - half_win)
                we = min(dur + 5.0, nearest_r + half_win)
                cues_in_w = [r for r in ref_sorted if ws <= r <= we]

        if len(cues_in_w) >= 2:
            # Ensure non-overlapping with previous window
            if windows and ws <= windows[-1][1]:
                ws = windows[-1][1] + 0.1
                cues_in_w = [r for r in ref_sorted if ws <= r <= we]
            if len(cues_in_w) >= 2:
                windows.append((round(ws, 2), round(we, 2)))
                seen_cues.extend(cues_in_w)

    if len(windows) < 2 or len(seen_cues) < 6:
        return None

    clean_times = []
    for val in sorted(seen_cues):
        if not clean_times or (val - clean_times[-1]) > 0.25:
            clean_times.append(val)

    return {
        "times": clean_times,
        "windows": windows,
        "duration": dur,
        "fps": 23.976,
        "source": "local_srt",
    }


def _get_lapse_bin():
    skill_dir = os.path.dirname(os.path.abspath(__file__))
    for candidate in [
        shutil.which("lapse"),
        os.path.join(skill_dir, "bin", "lapse", "lapse.exe"),
        os.path.expanduser(r"~\Downloads\AutoSubSync\_internal\resources\lapse\lapse.exe"),
    ]:
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def _get_ffsubsync_bin():
    for candidate in [
        shutil.which("ffsubsync"),
        os.path.expanduser(r"~\AppData\Local\Programs\Python\Python313\Scripts\ffsubsync.exe"),
        os.path.expanduser(r"~\AppData\Local\Programs\Python\Python311\Scripts\ffsubsync.EXE"),
    ]:
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def _get_autosubsync_bin():
    for candidate in [
        shutil.which("autosubsync"),
        shutil.which("subsync"),
        os.path.expanduser(r"~\AppData\Local\Programs\Python\Python311\Scripts\subsync.exe"),
    ]:
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def sync_subtitle_with_alass(video_path, subtitle_path, output_path=None, ref_sub_path=None, use_audio=True):
    """
    Fully automatic, verified synchronization of ANY subtitle (any format / encoding) to a local video.

    Timing truth, best first:
      a) embedded subtitle track of the video (text or Blu-ray PGS) -> exact,
      b) the movie's own audio (speech map) when no usable embedded track exists.

    Candidates, all verified against that truth:
      0. the original file (kept untouched when it is already in sync),
      1. built-in engine (FFT offset + FPS 23.976/24/25 + per-scene split DP),
      2. legacy multi-window math solver (reference only),
      3. alass, lapse, ffsubsync, autosubsync (when installed).
    The best verified candidate wins; if nothing beats the original, the original is kept (never made worse).
    The input file itself is never modified.
    """
    if not os.path.exists(subtitle_path):
        return {"error": True, "message": f"Subtitle file not found: {subtitle_path}"}
    if not output_path:
        base, _ = os.path.splitext(subtitle_path)
        output_path = f"{base}.synced.srt"
    base_out, _ = os.path.splitext(output_path)
    ext_out = ".srt"

    work_path = f"{base_out}.work{ext_out}"
    shutil.copy2(subtitle_path, work_path)
    if not convert_to_utf8_bom(work_path, apply_rtl_fix=True):
        try:
            os.remove(work_path)
        except Exception:
            pass
        return {"error": True, "message": "تعذر قراءة ملف الترجمة (الصيغة غير مدعومة أو الملف فارغ)"}

    np = _get_np()
    work_cues = parse_subtitle_cues(read_subtitle_text(work_path))
    orig_first = work_cues[0][0] if work_cues else None

    cleanup_ref = False
    if not ref_sub_path and os.path.exists(video_path):
        ref_sub_path = extract_embedded_reference_sub(video_path)
        cleanup_ref = True
    has_ref = bool(ref_sub_path and os.path.exists(ref_sub_path))

    ref_sig = None
    if has_ref:
        ref_cues = parse_subtitle_cues(read_subtitle_text(ref_sub_path))
        # A forced / signs-only / partial track is not a trustworthy reference -> use the audio instead
        if len(ref_cues) < max(40, int(0.30 * len(work_cues))):
            has_ref = False
        elif np is not None:
            ref_sig = cues_signal(np, ref_cues)

    speech_sig = None
    if not has_ref and use_audio and np is not None:
        speech_sig = extract_speech_signal(video_path)

    verify_sig = ref_sig if has_ref else speech_sig
    ref_type = "embedded_sub" if has_ref else ("audio" if speech_sig is not None else "audio_unverified")
    sync_source = ref_sub_path if has_ref else video_path

    best = {"c": None}
    tools_tried = []
    temp_paths = [work_path]

    def _cleanup():
        for p in temp_paths:
            if p and os.path.exists(p) and (best["c"] is None or p != best["c"]["path"]):
                try:
                    os.remove(p)
                except Exception:
                    pass
        if cleanup_ref and ref_sub_path and os.path.exists(ref_sub_path):
            try:
                os.remove(ref_sub_path)
            except Exception:
                pass

    def _evaluate(tool_name, cand_path, sync_mode=None, extra=None, bias=0.0):
        temp_paths.append(cand_path)
        if not os.path.exists(cand_path) or os.path.getsize(cand_path) < 100:
            return False
        convert_to_utf8_bom(cand_path, apply_rtl_fix=True)
        cues_c = parse_subtitle_cues(read_subtitle_text(cand_path))
        if len(cues_c) < 3 or len(cues_c) < 0.5 * max(1, len(work_cues)):
            return False
        shift = round(cues_c[0][0] - orig_first, 2) if orig_first is not None else 0.0
        precision = None
        if has_ref:
            matched, off, drift = check_timing_against_reference(cand_path, ref_sub_path)
            if ref_sig is not None:
                precision = signal_timing_check(np, cues_c, ref_sig, is_reference=True)["precision"]
            score = abs(off) + abs(drift) + (0.0 if matched else 5.0) + (2.0 * (1.0 - precision) if precision is not None else 0.0)
        elif speech_sig is not None:
            chk = signal_timing_check(np, cues_c, speech_sig)
            matched, off, drift, precision = chk["matched"], chk["offset"], chk["drift"], chk["precision"]
            score = abs(off) + drift + (0.0 if matched else 5.0) + 3.0 * (1.0 - precision)
        else:
            matched, off, drift = None, None, None
            score = 50.0 + len(tools_tried)
        score += bias
        cand = {"tool": tool_name, "sync_mode": sync_mode, "path": cand_path, "shift_seconds": shift,
                "verified_matched": bool(matched), "post_offset_seconds": off, "post_drift_seconds": drift,
                "precision": precision, "score": score, "extra": extra or {}}
        if best["c"] is None or score < best["c"]["score"]:
            best["c"] = cand
        return True if matched is None else bool(matched)

    def _return(cand):
        shutil.move(cand["path"], output_path)
        tool = cand["tool"]
        if tool == "already_matched" and not cand["verified_matched"]:
            tool = "kept_original"
        res = {
            "success": True,
            "output_file": output_path,
            "tool": tool,
            "sync_mode": cand.get("sync_mode") or ("natural" if tool in ("already_matched", "kept_original") else None),
            "shift_seconds": cand["shift_seconds"],
            "ref_type": ref_type,
            "verified_matched": cand["verified_matched"],
            "post_offset_seconds": cand["post_offset_seconds"],
            "post_drift_seconds": cand["post_drift_seconds"],
            "speech_precision": cand.get("precision"),
            "tools_tried": tools_tried,
        }
        if cand.get("extra"):
            res["details"] = {k: v for k, v in cand["extra"].items() if k != "path"}
        if tool == "already_matched":
            res["message"] = "التوقيت متطابق مسبقاً ولم يحتج أي تعديل"
        elif tool == "kept_original":
            res["message"] = "لم تتحسن الترجمة بأي أداة؛ أُبقي التوقيت الأصلي (تحقق يدوياً)"
        elif cand["verified_matched"]:
            res["message"] = f"تمت المزامنة والتحقق ({tool})"
        else:
            res["message"] = (f"ما قدرت أتأكد من التوقيت ({tool}) — غالباً الترجمة لنسخة/مونتاج مختلف أو لفلم ثاني؛ "
                              "جرّب ترجمة ثانية لو لاحظت عدم تطابق")
        return res

    try:
        # 0. Original file (never made worse than this)
        orig_c = None
        if has_ref or speech_sig is not None:
            cand0 = f"{base_out}.orig_cand{ext_out}"
            shutil.copy2(work_path, cand0)
            ok0 = _evaluate("already_matched", cand0, sync_mode="natural", bias=-0.03)
            c = best["c"]
            orig_c = c if ok0 else None
            if ok0 and has_ref and c and abs(c["post_offset_seconds"]) <= 0.15 and c["post_drift_seconds"] <= 0.18:
                return _return(c)

        # 1. Built-in engine against the strongest available signal
        builtin_info = None
        fps_pre = None
        if verify_sig is not None:
            tools_tried.append("builtin_engine")
            cand_b = f"{base_out}.builtin{ext_out}"
            try:
                builtin_info = builtin_align_subtitle(work_path, verify_sig, cand_b)
            except Exception:
                builtin_info = None
            if builtin_info:
                if abs(builtin_info["ratio"] - 1.0) > 1e-6:
                    fps_pre = f"{base_out}.fps_pre{ext_out}"
                    shutil.copy2(cand_b, fps_pre)
                    temp_paths.append(fps_pre)
                _evaluate(f"builtin_{builtin_info['mode']}", cand_b, sync_mode=builtin_info["mode"], extra=builtin_info)
                # Audio VAD has ~0.1-0.2 s uncertainty: an already-verified original is not nudged by less than that
                if (not has_ref and orig_c is not None and builtin_info["mode"] in ("natural", "constant")
                        and abs(builtin_info["offset"]) < 0.20):
                    best["c"] = orig_c
                if best["c"] and best["c"]["verified_matched"]:
                    return _return(best["c"])

        # 2. Legacy multi-window math solver (reference only)
        if has_ref:
            try:
                local_ref_data = _build_local_ref_data_from_srt(ref_sub_path)
                raw_sub_text = read_subtitle_text(work_path)
                if local_ref_data and raw_sub_text:
                    math_model = _solve_stream_sync_model(local_ref_data, _parse_srt_all_cues_from_text(raw_sub_text))
                    m_mode = math_model.get("mode")
                    if math_model.get("tier") in (0, 1) and m_mode in ("constant", "affine", "piecewise"):
                        tools_tried.append(f"math_solver_{m_mode}")
                        cand_math = f"{base_out}.math{ext_out}"
                        with open(cand_math, "w", encoding="utf-8-sig", newline="\n") as mf:
                            mf.write(_apply_stream_sync_model(raw_sub_text, math_model))
                        if m_mode == "affine" and not fps_pre:
                            fps_pre = f"{base_out}.fps_pre{ext_out}"
                            shutil.copy2(cand_math, fps_pre)
                            temp_paths.append(fps_pre)
                        _evaluate(f"math_solver_{m_mode}", cand_math, sync_mode=m_mode)
                        c = best["c"]
                        if c and c["verified_matched"] and abs(c["post_offset_seconds"]) <= 0.25 and c["post_drift_seconds"] <= 0.20:
                            return _return(c)
            except Exception:
                pass

        # 3. External tools
        alass_bin = get_alass_bin()
        if alass_bin:
            if fps_pre and os.path.exists(fps_pre):
                tools_tried.append("alass_post_fps")
                cand = f"{base_out}.alass_fps{ext_out}"
                try:
                    subprocess.run([alass_bin, sync_source, fps_pre, cand], capture_output=True, text=True, timeout=300, encoding="utf-8", errors="replace")
                    if _evaluate("alass_post_fps", cand, sync_mode="affine"):
                        return _return(best["c"])
                except Exception:
                    pass
            tools_tried.append("alass")
            cand = f"{base_out}.alass{ext_out}"
            try:
                subprocess.run([alass_bin, sync_source, work_path, cand], capture_output=True, text=True, timeout=300, encoding="utf-8", errors="replace")
                if _evaluate("alass", cand):
                    return _return(best["c"])
            except Exception:
                pass

        lapse_bin = _get_lapse_bin()
        if lapse_bin:
            tools_tried.append("lapse")
            cand = f"{base_out}.lapse{ext_out}"
            try:
                subprocess.run([lapse_bin, sync_source, work_path, "auto", "--output", cand, "--no-backup", "--no-sidecar", "--encoding", "utf8-bom", "--quiet"],
                               capture_output=True, text=True, timeout=300, encoding="utf-8", errors="replace")
                if _evaluate("lapse", cand):
                    return _return(best["c"])
            except Exception:
                pass

        ffs_bin = _get_ffsubsync_bin()
        if ffs_bin:
            tools_tried.append("ffsubsync")
            cand = f"{base_out}.ffsubsync{ext_out}"
            try:
                max_off = "180" if has_ref else "120"
                subprocess.run([ffs_bin, sync_source, "-i", work_path, "-o", cand, "--gss", "--max-offset-seconds", max_off],
                               capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
                if _evaluate("ffsubsync", cand):
                    return _return(best["c"])
            except Exception:
                pass

        auto_bin = _get_autosubsync_bin()
        if auto_bin:
            tools_tried.append("autosubsync")
            cand = f"{base_out}.autosubsync{ext_out}"
            try:
                subprocess.run([auto_bin, video_path, work_path, cand], capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
                if _evaluate("autosubsync", cand):
                    return _return(best["c"])
            except Exception:
                pass

        if best["c"] and os.path.exists(best["c"]["path"]):
            return _return(best["c"])
        if not tools_tried:
            return {"error": True, "message": "لا يوجد مرجع توقيت ولا أداة مزامنة: ثبّت numpy و ffmpeg (أو alass)"}
        return {"error": True, "message": f"تعذر ضبط التوقيت عبر الأدوات ({', '.join(tools_tried)})"}
    finally:
        _cleanup()


# Keep backwards-compatible alias
sync_subtitle_with_autosubsync = sync_subtitle_with_alass


def verify_and_auto_sync(video_path, sub_path, ref_sub_path=None):
    """Verifies subtitle timing against video and automatically runs alass if timing is off."""
    return sync_subtitle_with_alass(video_path, sub_path, ref_sub_path=ref_sub_path)


def compare_embedded_vs_external_sub(video_path, sub_path, auto_fix=False):
    """Checks embedded Arabic track first; otherwise compares timing and optionally fixes with alass."""
    emb = check_embedded_arabic_sub(video_path)
    if emb.get("has_embedded_arabic"):
        t0 = emb["arabic_tracks"][0]
        return {
            "has_embedded_arabic": True,
            "embedded_arabic_stream": t0,
            "status": "EMBEDDED_ARABIC_PRESENT",
            "message": f"الفلم يحتوي مسبقاً على ترجمة عربية مدمجة رسمياً (المسار #{t0.get('index')} - {t0.get('codec')})."
        }

    ref_sub = extract_embedded_reference_sub(video_path)
    if ref_sub and os.path.exists(ref_sub):
        is_matched, offset_s, drift_s = check_timing_against_reference(sub_path, ref_sub)
        if is_matched:
            try:
                os.remove(ref_sub)
            except Exception:
                pass
            return {
                "status": "PERFECT_MATCH",
                "offset_seconds": offset_s,
                "drift_seconds": drift_s,
                "message": f"الترجمة متطابقة تماماً مع توقيت الفلم (فرق {offset_s:+.2f} ثانية)."
            }
        elif auto_fix:
            sync_res = sync_subtitle_with_alass(video_path, sub_path, ref_sub_path=ref_sub)
            try:
                os.remove(ref_sub)
            except Exception:
                pass
            return {
                "status": "SYNCED_WITH_ALASS",
                "offset_before": offset_s,
                "drift_before": drift_s,
                "auto_sync": sync_res
            }
        else:
            try:
                os.remove(ref_sub)
            except Exception:
                pass
            return {
                "status": "TIMING_MISMATCH",
                "offset_seconds": offset_s,
                "drift_seconds": drift_s,
                "message": f"يوجد اختلاف في التوقيت ({offset_s:+.2f} ثانية). استخدم alass للمزامنة."
            }

    if auto_fix:
        return sync_subtitle_with_alass(video_path, sub_path)
    return {"status": "UNVERIFIED"}


# ==========================================
# Multi-Window Ground-Truth Stream Sync Engine (Text / PGS / Audio VAD)
# ==========================================
def extract_stream_reference_timestamps(media_url, is_series=False, timeout=28):
    """
    Extracts ground-truth reference timestamps directly from an HTTP stream (or local file)
    using ONE single ffprobe connection (respecting TorBox limits):
      - Single metadata probe detects embedded Arabic tracks + best Text or Blu-ray PGS stream.
      - Tier 1: Extracts packet PTS timestamps across 3 strategic 18s windows (filtering PGS DISPLAY size > 100).
      - Tier 2: Audio VAD fallback (2 x 25s sequential chunks with exact first-packet PTS alignment).
    """
    if not media_url:
        return None

    ffprobe_bin = _ff_bin("ffprobe")
    ffmpeg_bin = _ff_bin("ffmpeg")

    try:
        meta_cmd = [
            ffprobe_bin, "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", media_url
        ]
        meta_res = subprocess.run(
            meta_cmd, capture_output=True, text=True,
            timeout=max(12, min(timeout, 20)), encoding="utf-8", errors="replace"
        )
        if meta_res.returncode != 0 or not meta_res.stdout:
            return None
        meta = json.loads(meta_res.stdout)
    except Exception:
        return None

    fmt_info = meta.get("format") or {}
    all_streams = meta.get("streams") or []
    try:
        duration = float(fmt_info.get("duration") or 0.0)
    except Exception:
        duration = 0.0
    try:
        bit_rate = float(fmt_info.get("bit_rate") or 0.0)
    except Exception:
        bit_rate = 0.0

    video_fps = 23.976
    video_fps_set = False
    sub_streams = []
    has_embedded_arabic = False
    arabic_tracks = []

    for st in all_streams:
        ctype = st.get("codec_type")
        cname = str(st.get("codec_name") or "").lower()
        if ctype == "video" and not video_fps_set and cname not in ("mjpeg", "png", "bmp", "gif", "webp"):
            r_fps = st.get("r_frame_rate") or st.get("avg_frame_rate") or ""
            if "/" in r_fps:
                num, den = r_fps.split("/", 1)
                try:
                    if float(den) > 0:
                        video_fps = round(float(num) / float(den), 3)
                        video_fps_set = True
                except Exception:
                    pass
        elif ctype == "subtitle":
            sub_streams.append(st)
            tags = st.get("tags") or {}
            lang = str(tags.get("language") or "und").lower()
            title = str(tags.get("title") or "")
            if lang in ("ar", "ara", "arabic") or "arabic" in title.lower() or "عربي" in title.lower():
                has_embedded_arabic = True
                arabic_tracks.append({
                    "index": st.get("index"),
                    "codec": st.get("codec_name") or "",
                    "language": lang,
                    "title": title,
                })
        if not duration and st.get("duration"):
            try:
                duration = max(duration, float(st.get("duration")))
            except Exception:
                pass

    if has_embedded_arabic:
        return {
            "has_embedded_arabic": True,
            "arabic_tracks": arabic_tracks,
            "times": [],
            "windows": [],
            "duration": duration,
            "fps": video_fps,
            "source": "embedded_arabic",
        }

    eff_dur = duration or (2520.0 if is_series else 6600.0)
    text_codecs = {"subrip", "ass", "ssa", "webvtt", "mov_text", "srt"}
    pgs_codecs = {"hdmv_pgs_subtitle"}

    # Strict priority: 1) eng/en/ara/ar TEXT, 2) any TEXT, 3) eng/en/ara/ar PGS, 4) any PGS
    cand_p1, cand_p2, cand_p3, cand_p4 = None, None, None, None
    for pos, st in enumerate(sub_streams):
        codec = str(st.get("codec_name") or "").lower()
        tags = st.get("tags") or {}
        lang = str(tags.get("language") or "").lower()
        title = str(tags.get("title") or "").lower()
        if (st.get("disposition") or {}).get("forced") == 1 or "forced" in title or "commentary" in title or "signs" in title:
            continue
        is_pref_lang = lang in ("eng", "en", "ara", "ar")
        if codec in text_codecs:
            if is_pref_lang and cand_p1 is None:
                cand_p1 = (pos, False)
            elif cand_p2 is None:
                cand_p2 = (pos, False)
        elif codec in pgs_codecs:
            if is_pref_lang and cand_p3 is None:
                cand_p3 = (pos, True)
            elif cand_p4 is None:
                cand_p4 = (pos, True)

    chosen = cand_p1 or cand_p2 or cand_p3 or cand_p4

    # Tier 1: Text or Blu-ray PGS packet extraction in ONE single ffprobe connection
    if chosen is not None:
        chosen_pos, is_pgs = chosen
        if bit_rate > 50_000_000:
            win_dur = 12
        elif bit_rate > 20_000_000 or bit_rate <= 0:
            win_dur = 15
        else:
            win_dur = 18

        if is_series or eff_dur < 3600:
            raw_wins = [
                (max(75, int(eff_dur * 0.10)), win_dur),
                (int(eff_dur * 0.36), win_dur),
                (int(eff_dur * 0.62), win_dur),
                (int(eff_dur * 0.82), win_dur),
            ]
        else:
            raw_wins = [
                (max(150, int(eff_dur * 0.10)), win_dur),
                (int(eff_dur * 0.33), win_dur),
                (int(eff_dur * 0.56), win_dur),
                (int(eff_dur * 0.80), win_dur),
            ]
        intervals_arg = ",".join(f"{ws}%+{dur_w}" for ws, dur_w in raw_wins)
        try:
            pkt_cmd = [
                ffprobe_bin, "-v", "quiet", "-print_format", "json",
                "-select_streams", f"s:{chosen_pos}",
                "-show_packets", "-show_entries", "packet=pts_time,size",
                "-read_intervals", intervals_arg,
                media_url,
            ]
            pkt_res = subprocess.run(
                pkt_cmd, capture_output=True, text=True,
                timeout=max(75, timeout), encoding="utf-8", errors="replace"
            )
            if pkt_res.returncode == 0 and pkt_res.stdout:
                pkts = json.loads(pkt_res.stdout).get("packets") or []
                max_valid_t = eff_dur + 60.0
                pts_list = []
                for p in pkts:
                    if is_pgs and int(p.get("size") or 0) <= 100:
                        continue
                    t_val = p.get("pts_time")
                    if t_val is not None:
                        fv = float(t_val)
                        if 1.0 <= fv <= max_valid_t:
                            pts_list.append(fv)
                clean = []
                for val in sorted(pts_list):
                    if not clean or (val - clean[-1]) > 0.30:
                        clean.append(val)
                if len(clean) >= 8:
                    windows = [(max(0.0, ws - 5.0), ws + dur_w + 5.0) for ws, dur_w in raw_wins]
                    return {
                        "has_embedded_arabic": False,
                        "arabic_tracks": [],
                        "times": clean,
                        "windows": windows,
                        "duration": eff_dur,
                        "fps": video_fps,
                        "source": "pgs" if is_pgs else "text",
                    }
        except Exception:
            pass

    # Tier 2: Audio VAD fallback (ONLY when no Text/PGS stream yielded >= 8 cues)
    try:
        import tempfile
        import wave
        import webrtcvad
    except ImportError:
        return {
            "has_embedded_arabic": False,
            "arabic_tracks": [],
            "times": [],
            "windows": [],
            "duration": eff_dur,
            "fps": video_fps,
            "source": "none",
        }

    aud_dur = 16 if bit_rate > 50_000_000 else 20
    if is_series or eff_dur < 3600:
        aud_wins = [(60, aud_dur), (max(180, int(eff_dur * 0.62)), aud_dur)]
    else:
        aud_wins = [(150, aud_dur), (max(600, int(eff_dur * 0.65)), aud_dur)]

    all_onsets = []
    valid_windows = []
    vad = webrtcvad.Vad(2)
    frame_ms = 30
    frame_bytes = int(16000 * (frame_ms / 1000.0) * 2)

    for ws, dur_w in aud_wins:
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                mka_path = os.path.join(tmpdir, "chunk.mka")
                wav_path = os.path.join(tmpdir, "chunk.wav")
                fast_seek = max(0, int(ws) - 8)
                cmd = [
                    ffmpeg_bin, "-y", "-v", "quiet",
                    "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3",
                    "-ss", str(fast_seek), "-i", media_url,
                    "-copyts", "-ss", str(int(ws)), "-t", str(int(dur_w)),
                    "-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000",
                    "-c:a", "pcm_s16le", "-f", "matroska", mka_path,
                ]
                res = subprocess.run(cmd, capture_output=True, timeout=60)
                if res.returncode != 0 or not os.path.exists(mka_path) or os.path.getsize(mka_path) < 30000:
                    continue

                actual_start = float(ws)
                try:
                    p_pts = subprocess.run(
                        [ffprobe_bin, "-v", "error", "-select_streams", "a:0",
                         "-show_packets", "-read_intervals", "%+#1",
                         "-show_entries", "packet=pts_time", "-of", "csv=p=0", mka_path],
                        capture_output=True, text=True, timeout=8, encoding="utf-8", errors="replace"
                    )
                    pts_lines = [ln.strip() for ln in (p_pts.stdout or "").splitlines() if ln.strip()]
                    if pts_lines:
                        actual_start = float(pts_lines[0])
                    else:
                        p_fmt = subprocess.run(
                            [ffprobe_bin, "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0", mka_path],
                            capture_output=True, text=True, timeout=8, encoding="utf-8", errors="replace"
                        )
                        actual_start = float((p_fmt.stdout or "").strip())
                except Exception:
                    actual_start = float(ws)

                subprocess.run(
                    [ffmpeg_bin, "-y", "-v", "quiet", "-i", mka_path, "-c:a", "pcm_s16le", wav_path],
                    capture_output=True, timeout=15
                )
                if not os.path.exists(wav_path) or os.path.getsize(wav_path) < 30000:
                    continue

                win_onsets = []
                in_speech = False
                speech_run = 0
                silence_run = 0
                with wave.open(wav_path, "rb") as wf:
                    t_rel = 0.0
                    while True:
                        buf = wf.readframes(frame_bytes // 2)
                        if len(buf) < frame_bytes:
                            break
                        if vad.is_speech(buf, 16000):
                            speech_run += 1
                            silence_run = 0
                            if not in_speech and speech_run >= 4 and t_rel >= 0.5:
                                in_speech = True
                                onset = round(actual_start + t_rel - (3 * frame_ms / 1000.0), 3)
                                if not win_onsets or (onset - win_onsets[-1]) > 0.45:
                                    win_onsets.append(onset)
                        else:
                            silence_run += 1
                            speech_run = 0
                            if in_speech and silence_run >= 10:
                                in_speech = False
                        t_rel += frame_ms / 1000.0

                if len(win_onsets) >= 3:
                    all_onsets.extend(win_onsets)
                    valid_windows.append((max(0.0, actual_start - 5.0), actual_start + dur_w + 5.0))
        except Exception:
            continue

    if len(all_onsets) >= 5:
        return {
            "has_embedded_arabic": False,
            "arabic_tracks": [],
            "times": sorted(all_onsets),
            "windows": valid_windows,
            "duration": eff_dur,
            "fps": video_fps,
            "source": "audio",
        }
    return {
        "has_embedded_arabic": False,
        "arabic_tracks": [],
        "times": [],
        "windows": [],
        "duration": eff_dur,
        "fps": video_fps,
        "source": "none",
    }


def _parse_srt_all_cues_from_text(srt_text):
    """Returns list of (start_sec, end_sec) for all valid dialogue cues in any subtitle text."""
    return [(st, et) for st, et, _ in parse_subtitle_cues(srt_text or "") if st >= 0.5 and et > st]


def _find_window_offset_consensus(ref_w, sub_w, max_shift=90.0, tol=0.55):
    """Finds the best constant offset (ref - sub) inside a single time window using 1-to-1 consensus voting."""
    if len(ref_w) < 2 or len(sub_w) < 2:
        return 0.0, 0, 0.0

    sub_w_sorted = sorted(sub_w)
    candidates = []
    for r in ref_w:
        lo = bisect.bisect_left(sub_w_sorted, r - max_shift)
        hi = bisect.bisect_right(sub_w_sorted, r + max_shift)
        for s in sub_w_sorted[lo:hi]:
            candidates.append(r - s)

    if not candidates:
        return 0.0, 0, 0.0

    bins = Counter(round(c * 5) / 5.0 for c in candidates)
    top_centers = [b for b, _ in bins.most_common(8)]
    if 0.0 not in top_centers:
        top_centers.append(0.0)
    best_inliers = []
    best_med_abs = float("inf")

    for cand in top_centers:
        inliers = []
        for r in ref_w:
            closest_s = _nearest_sorted_val(sub_w_sorted, r - cand)
            if abs((r - cand) - closest_s) <= tol:
                inliers.append(r - closest_s)
        if inliers:
            med_abs = abs(sorted(inliers)[len(inliers) // 2])
            if len(inliers) > len(best_inliers) or (len(inliers) == len(best_inliers) and med_abs < best_med_abs):
                best_inliers = inliers
                best_med_abs = med_abs

    if not best_inliers:
        return 0.0, 0, 0.0

    best_inliers.sort()
    median_off = best_inliers[len(best_inliers) // 2]
    refined = []
    for r in ref_w:
        closest_s = _nearest_sorted_val(sub_w_sorted, r - median_off)
        if abs((r - median_off) - closest_s) <= tol:
            refined.append(r - closest_s)
    if refined:
        refined.sort()
        median_off = refined[len(refined) // 2]
        best_inliers = refined

    denom = max(1, min(len(ref_w), len(sub_w)))
    ratio = len(best_inliers) / float(denom)
    return round(median_off, 3), len(best_inliers), ratio


def _evaluate_transform_windows(ref_data, sub_starts, transform_fn, tol=0.55):
    """
    Evaluates a timestamp transformation f(t) across all sampled reference windows
    using 1-to-1 per-reference-cue matching (0 <= total_inliers <= len(ref_times)).
    Returns (total_inliers, matched_windows_count, active_windows_count, median_residual_ms).
    """
    ref_times = ref_data.get("times") or []
    windows = ref_data.get("windows") or [(10.0, 180.0)]
    transformed = [transform_fn(s) for s in sub_starts]

    total_inliers = 0
    matched_windows = 0
    active_windows = 0
    residuals = []

    for ws, we in windows:
        ref_w = [r for r in ref_times if ws <= r <= we]
        if len(ref_w) < 2:
            continue
        active_windows += 1
        sub_w = sorted(t for t in transformed if (ws - 1.5) <= t <= (we + 1.5))
        inliers = 0
        if sub_w:
            for r in ref_w:
                closest_t = _nearest_sorted_val(sub_w, r)
                err = abs(r - closest_t)
                if err <= tol:
                    inliers += 1
                    residuals.append(err * 1000.0)
        req_w = max(2, min(len(ref_w), max(2, len(sub_w))) // 3)
        if inliers >= req_w:
            matched_windows += 1
        total_inliers += inliers

    med_res_ms = round(sorted(residuals)[len(residuals) // 2], 1) if residuals else None
    return total_inliers, matched_windows, max(1, active_windows), med_res_ms


def _solve_stream_sync_model(ref_data, sub_cues):
    """
    Solves for the optimal full-video sync model across all sampled windows:
      - Model 0 ('natural' / micro-offset): 0 or tiny uniform shift verified across windows.
      - Model 1 ('constant'): t' = t + b verified across windows.
      - Model 2 ('affine'): t' = a * t + b (fixes 25fps <-> 23.976fps/24fps PAL/NTSC drift).
      - Model 3 ('piecewise'): per-act shifts snapped to scene gaps.
    Includes anti-damage guardrails for single-window fallback, audio VAD, natural sync, and affine fitting.
    """
    if not ref_data or not ref_data.get("times") or len(sub_cues) < 5:
        return {"mode": "none", "a": 1.0, "b": 0.0, "segments": [], "tier": 2, "score": 0, "win_ok": 0, "active_windows": 0, "post_inliers": 0, "median_residual_ms": None, "label": ""}

    ref_times = ref_data["times"]
    windows = ref_data.get("windows") or [(10.0, 180.0)]
    source = ref_data.get("source", "")
    is_sub_ref = source in ("text", "pgs", "local_srt")
    tight_tol = 0.35 if source == "audio" else 0.25
    loose_tol = 0.68 if source == "audio" else 0.48
    tol = loose_tol
    sub_starts = [c[0] for c in sub_cues]
    sub_starts_sorted = sorted(sub_starts)

    def _score_model(transform_fn):
        t_inl, t_wok, aw, t_res = _evaluate_transform_windows(ref_data, sub_starts, transform_fn, tol=tight_tol)
        l_inl, l_wok, _, l_res = _evaluate_transform_windows(ref_data, sub_starts, transform_fn, tol=loose_tol)
        res_pen = (l_res if l_res is not None else 500.0) / 50.0
        sc = round((t_inl * 4.0) + (l_inl * 1.5) + (t_wok * 12.0) + (l_wok * 6.0) - res_pen, 2)
        return t_inl, l_inl, t_wok, l_wok, aw, t_res, l_res, sc

    nat_t_inl, nat_inliers, nat_t_wok, nat_win_ok, active_wins, nat_t_res, nat_res_ms, nat_score = _score_model(
        lambda t: t
    )

    win_stats = []
    for ws, we in windows:
        ref_w = [r for r in ref_times if ws <= r <= we]
        if len(ref_w) < 2:
            continue
        sub_w = [s for s in sub_starts if (ws - 90.0) <= s <= (we + 90.0)]
        off_w, cnt_w, rat_w = _find_window_offset_consensus(ref_w, sub_w, max_shift=90.0, tol=tol)
        req_w = max(2, min(len(ref_w), 8) // 3)
        if cnt_w >= req_w:
            center_t = 0.5 * (ws + we) - off_w
            win_stats.append((center_t, off_w, cnt_w, rat_w, ws, we))

    if win_stats:
        all_small_offsets = all(abs(w[1]) <= 0.35 for w in win_stats)
        if all_small_offsets and len(win_stats) >= max(1, active_wins - 1):
            avg_off = sum(w[1] * w[2] for w in win_stats) / max(1, sum(w[2] for w in win_stats))
            if abs(avg_off) <= 0.12:
                return {
                    "mode": "natural",
                    "a": 1.0,
                    "b": 0.0,
                    "segments": [],
                    "tier": 0,
                    "score": nat_score + 50.0,
                    "win_ok": nat_win_ok,
                    "active_windows": active_wins,
                    "tight_inliers": nat_t_inl,
                    "post_inliers": nat_inliers,
                    "median_residual_ms": nat_res_ms,
                    "label": "✅ متزامنة أصلياً",
                }
            if active_wins >= 2 or (is_sub_ref and len(win_stats) >= 1 and abs(avg_off) <= 0.35):
                micro_off = round(avg_off, 3)
                m_t_inl, m_inl, _, m_ok, _, _, m_res, m_sc = _score_model(lambda t, b=micro_off: t + b)
                if m_sc >= nat_score and m_ok >= nat_win_ok:
                    return {
                        "mode": "constant",
                        "a": 1.0,
                        "b": micro_off,
                        "segments": [],
                        "tier": 0,
                        "score": m_sc + 50.0,
                        "win_ok": m_ok,
                        "active_windows": active_wins,
                        "tight_inliers": m_t_inl,
                        "post_inliers": m_inl,
                        "median_residual_ms": m_res,
                        "label": f"✅ متزامنة (ضبط دقيق {micro_off:+.2f}s)",
                    }

    best_model = {
        "mode": "natural",
        "a": 1.0,
        "b": 0.0,
        "segments": [],
        "tier": 0 if (nat_win_ok == active_wins and active_wins > 0) else 2,
        "score": nat_score,
        "win_ok": nat_win_ok,
        "active_windows": active_wins,
        "tight_inliers": nat_t_inl,
        "post_inliers": nat_inliers,
        "median_residual_ms": nat_res_ms,
        "label": "✅ متزامنة أصلياً" if nat_win_ok == active_wins else "",
    }

    nat_is_strong = (
        nat_win_ok == active_wins
        and active_wins >= 2
        and nat_t_inl >= max(5, int(0.30 * len(ref_times)))
        and nat_res_ms is not None
        and nat_res_ms <= 180.0
    )

    # Global Constant Consensus across ALL windows together
    cand_offsets = set(round(w[1], 3) for w in win_stats)
    if win_stats:
        weighted_b = sum(w[1] * w[2] for w in win_stats) / max(1, sum(w[2] for w in win_stats))
        cand_offsets.add(round(weighted_b, 3))

    global_diffs = []
    for r in ref_times:
        lo = bisect.bisect_left(sub_starts_sorted, r - 90.0)
        hi = bisect.bisect_right(sub_starts_sorted, r + 90.0)
        for s in sub_starts_sorted[lo:hi]:
            global_diffs.append(r - s)
    if global_diffs:
        g_bins = Counter(round(d * 10) / 10.0 for d in global_diffs)
        g_centers = [b for b, _ in g_bins.most_common(10)]
        if 0.0 not in g_centers:
            g_centers.append(0.0)
        for gc in g_centers:
            g_inliers = []
            for r in ref_times:
                closest_s = _nearest_sorted_val(sub_starts_sorted, r - gc)
                if abs((r - gc) - closest_s) <= tol:
                    g_inliers.append(r - closest_s)
            if g_inliers:
                g_inliers.sort()
                cand_offsets.add(round(g_inliers[len(g_inliers) // 2], 3))

    best_const_inliers = nat_inliers
    for b_cand in sorted(cand_offsets, key=lambda x: abs(x)):
        if active_wins < 2:
            if source == "audio" and abs(b_cand) > 1.0:
                continue
            if abs(b_cand) > 10.0:
                continue

        t_inl, inl, t_wok, w_ok, _, t_res, r_ms, sc = _score_model(lambda t, b=b_cand: t + b)
        if inl > best_const_inliers:
            best_const_inliers = inl

        if active_wins < 2:
            if abs(b_cand) > 0.005:
                req_single_inl = max(nat_inliers + 4, int(0.65 * len(ref_times)), 6)
                if inl < req_single_inl or r_ms is None or r_ms > 220.0:
                    continue
        elif source == "audio" and abs(b_cand) > 0.5:
            req_aud_inl = max(nat_inliers + 3, int(0.45 * len(ref_times)), 6)
            if w_ok < 2 or inl < req_aud_inl:
                continue

        if nat_is_strong and abs(b_cand) > 1.0:
            if sc <= (nat_score + 20.0) or t_inl < (nat_t_inl + 3):
                continue

        if source != "local_srt" and abs(b_cand) > 2.0:
            req_big_t = max(7, int(0.40 * len(ref_times)))
            req_big_l = max(10, int(0.55 * len(ref_times)))
            if (
                w_ok < max(2, active_wins - 1)
                or t_inl < req_big_t
                or inl < req_big_l
                or r_ms is None
                or r_ms > 190.0
            ):
                continue
            if nat_win_ok >= max(2, active_wins - 1) and sc <= (nat_score + 25.0):
                continue

        if w_ok >= min(2, active_wins) and inl >= nat_inliers:
            if w_ok == active_wins and abs(b_cand) <= 0.12 and nat_win_ok == active_wins and nat_score >= (sc - 2.0):
                if best_model["score"] <= nat_score:
                    best_model = {
                        "mode": "natural",
                        "a": 1.0,
                        "b": 0.0,
                        "segments": [],
                        "tier": 0,
                        "score": nat_score,
                        "win_ok": nat_win_ok,
                        "active_windows": active_wins,
                        "tight_inliers": nat_t_inl,
                        "post_inliers": nat_inliers,
                        "median_residual_ms": nat_res_ms,
                        "label": "✅ متزامنة أصلياً",
                    }
            elif sc > best_model["score"] or (w_ok > best_model["win_ok"] and t_inl >= best_model.get("tight_inliers", 0)):
                sign = "+" if b_cand >= 0 else ""
                is_micro = abs(b_cand) <= 0.35 and w_ok == active_wins
                best_model = {
                    "mode": "constant",
                    "a": 1.0,
                    "b": b_cand,
                    "segments": [],
                    "tier": 0 if is_micro else 1,
                    "score": sc,
                    "win_ok": w_ok,
                    "active_windows": active_wins,
                    "tight_inliers": t_inl,
                    "post_inliers": inl,
                    "median_residual_ms": r_ms,
                    "label": f"✅ متزامنة (ضبط دقيق {sign}{b_cand:.2f}s)" if is_micro else f"🔄 تمت المزامنة ({sign}{b_cand:.2f}s)",
                }

    # Strict Natural/Micro Protection Gate: ONLY protect genuine natural or <=0.50s micro-offset!
    # NEVER short-circuit affine for large shifts (like +20.49s or -69.87s).
    if (
        active_wins >= 2
        and abs(best_model.get("b", 0.0)) <= 0.50
        and best_model["win_ok"] == active_wins
        and best_model.get("tight_inliers", 0) >= max(5, int(0.30 * len(ref_times)))
        and best_model["post_inliers"] >= max(6, int(0.40 * len(ref_times)))
        and best_model["median_residual_ms"] is not None
        and best_model["median_residual_ms"] <= 200.0
    ):
        return best_model

    # Affine FPS (25fps <-> 23.976fps / 24fps) & Piecewise: strictly require >= 2 active windows
    if active_wins >= 2:
        fps_ratios = [
            25.0 / 23.976024,
            23.976024 / 25.0,
            24.0 / 23.976024,
            23.976024 / 24.0,
            25.0 / 24.0,
            24.0 / 25.0,
        ]
        affine_candidates = []
        for a_rat in fps_ratios:
            for ws, we in windows[:2]:
                ref_w = [r for r in ref_times if ws <= r <= we]
                sub_w = [a_rat * s for s in sub_starts if (ws - 90.0) <= (a_rat * s) <= (we + 90.0)]
                b_est, cnt_est, _ = _find_window_offset_consensus(ref_w, sub_w, max_shift=90.0, tol=tol)
                if cnt_est >= 2:
                    affine_candidates.append((a_rat, b_est))

            # Global consensus across all ref_times for a_rat within +-60s (protects against sparse window 1 + intro logo offset)
            scaled_subs = sorted(a_rat * s for s in sub_starts)
            g_aff_diffs = []
            for r in ref_times:
                lo = bisect.bisect_left(scaled_subs, r - 60.0)
                hi = bisect.bisect_right(scaled_subs, r + 60.0)
                for ss in scaled_subs[lo:hi]:
                    g_aff_diffs.append(r - ss)
            if g_aff_diffs and scaled_subs:
                aff_bins = Counter(round(d * 5) / 5.0 for d in g_aff_diffs)
                for pk, _ in aff_bins.most_common(3):
                    inl_b = []
                    for r in ref_times:
                        cs = _nearest_sorted_val(scaled_subs, r - pk)
                        if abs((r - pk) - cs) <= tol:
                            inl_b.append(r - cs)
                    if len(inl_b) >= 3:
                        inl_b.sort()
                        affine_candidates.append((a_rat, round(inl_b[len(inl_b) // 2], 3)))

        if len(win_stats) >= 3 and is_sub_ref:
            for i in range(len(win_stats)):
                for j in range(i + 1, len(win_stats)):
                    t1, off1 = win_stats[i][0], win_stats[i][1]
                    t2, off2 = win_stats[j][0], win_stats[j][1]
                    if (t2 - t1) >= 250.0 and abs(off2 - off1) >= 0.45:
                        a_emp = 1.0 + (off2 - off1) / (t2 - t1)
                        if 0.95 <= a_emp <= 1.05:
                            b_emp = off1 - (a_emp - 1.0) * t1
                            if abs(b_emp) <= 60.0:
                                affine_candidates.append((a_emp, round(b_emp, 3)))

        min_aff_wins = max(2, active_wins - 1)
        min_aff_tight = max(5, int(0.35 * len(ref_times)))
        min_aff_loose = max(nat_inliers + 3, int(0.45 * len(ref_times)), 6)
        seen_aff = set()
        for a_cand, b_cand in affine_candidates:
            if abs(b_cand) > 65.0:
                continue
            key_aff = (round(a_cand, 7), round(b_cand, 3))
            if key_aff in seen_aff:
                continue
            seen_aff.add(key_aff)
            t_inl, l_inl, t_wok, l_wok, _, t_res, l_res, sc = _score_model(
                lambda t, a=a_cand, b=b_cand: a * t + b
            )
            if (
                l_wok >= min_aff_wins
                and t_inl >= min_aff_tight
                and l_inl >= min_aff_loose
                and l_res is not None
                and l_res <= 200.0
                and sc > (best_model["score"] + 12.0)
            ):
                best_model = {
                    "mode": "affine",
                    "a": round(a_cand, 7),
                    "b": b_cand,
                    "segments": [],
                    "tier": 1,
                    "score": sc,
                    "win_ok": l_wok,
                    "active_windows": active_wins,
                    "tight_inliers": t_inl,
                    "post_inliers": l_inl,
                    "median_residual_ms": l_res,
                    "label": "🔄 تمت المزامنة (ضبط FPS + التوقيت)",
                }

        if is_sub_ref and (source == "local_srt" or len(ref_times) >= 40) and len(win_stats) >= 2 and best_model.get("win_ok", 0) < len(win_stats):
            offsets_seq = [w[1] for w in win_stats]
            if (max(offsets_seq) - min(offsets_seq)) >= 0.60:
                segments = []
                for idx, w in enumerate(win_stats):
                    seg_off = w[1]
                    if idx == 0:
                        seg_start = 0.0
                    else:
                        prev_we = win_stats[idx - 1][5] - win_stats[idx - 1][1]
                        curr_ws = w[4] - w[1]
                        best_gap_mid = 0.5 * (prev_we + curr_ws)
                        best_gap_dur = 0.0
                        for c_i in range(len(sub_cues) - 1):
                            end_curr = sub_cues[c_i][1]
                            start_next = sub_cues[c_i + 1][0]
                            if prev_we - 20.0 <= end_curr <= curr_ws + 20.0:
                                gap = start_next - end_curr
                                if gap > best_gap_dur:
                                    best_gap_dur = gap
                                    best_gap_mid = 0.5 * (end_curr + start_next)
                        seg_start = best_gap_mid
                    segments.append([seg_start, 999999.0, seg_off])
                    if idx > 0:
                        segments[idx - 1][1] = seg_start

                def _piecewise_fn(t, segs=segments):
                    for s_st, s_et, s_off in segs:
                        if s_st <= t < s_et:
                            return t + s_off
                    return t + segs[-1][2]

                t_inl, l_inl, t_wok, l_wok, _, t_res, l_res, sc = _score_model(_piecewise_fn)
                if (
                    l_wok >= 2
                    and l_wok > best_model.get("win_ok", 0)
                    and l_inl >= max(nat_inliers, best_const_inliers) + 3
                    and sc > (best_model["score"] + 15.0)
                ):
                    best_model = {
                        "mode": "piecewise",
                        "a": 1.0,
                        "b": 0.0,
                        "segments": segments,
                        "tier": 1,
                        "score": sc,
                        "win_ok": l_wok,
                        "active_windows": active_wins,
                        "tight_inliers": t_inl,
                        "post_inliers": l_inl,
                        "median_residual_ms": l_res,
                        "label": "🔄 تمت المزامنة (متعددة الفصول)",
                    }

    return best_model


def _model_transform_fn(model):
    """Returns f(t) for any sync model (legacy constant/affine/piecewise, or builtin ratio + per-segment offsets)."""
    if not model or model.get("mode") in (None, "none", "natural", "unreadable"):
        return lambda t: t
    mode = model.get("mode")
    a = float(model.get("a", 1.0))
    b = float(model.get("b", 0.0))
    segments = model.get("segments") or []
    if model.get("engine") == "builtin":
        segs = sorted(segments, key=lambda x: x[0])

        def _f(t, a=a, segs=segs, b=b):
            off = b
            for s_st, s_off in segs:
                if t >= s_st:
                    off = s_off
                else:
                    break
            return a * t + off
        return _f
    if mode == "constant":
        return lambda t: t + b
    if mode == "affine":
        return lambda t: a * t + b
    if mode == "piecewise" and segments:
        def _pw(t):
            for s_st, s_et, s_off in segments:
                if s_st <= t < s_et:
                    return t + s_off
            return t + segments[-1][2]
        return _pw
    return lambda t: t


def _apply_stream_sync_model(srt_text, model):
    """Applies any sync model to all SRT timestamps, then applies fix_arabic_rtl_text."""
    if not model or model.get("mode") in (None, "none", "natural"):
        return fix_arabic_rtl_text(srt_text)
    if model.get("mode") == "constant" and model.get("engine") != "builtin" and abs(float(model.get("b", 0.0))) < 0.005:
        return fix_arabic_rtl_text(srt_text)
    fn = _model_transform_fn(model)

    def _shift_match(m):
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(x) for x in m.groups())
        st_sec = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        et_sec = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        new_st = fn(st_sec)
        new_et = new_st + (et_sec - st_sec) * float(model.get("a", 1.0))  # end follows its own start's segment
        new_st_ms = max(0, int(round(new_st * 1000)))
        new_et_ms = max(new_st_ms + 450, int(round(new_et * 1000)))
        return f"{_fmt_srt_ts(new_st_ms / 1000.0)} --> {_fmt_srt_ts(new_et_ms / 1000.0)}"

    pattern = r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})"
    return fix_arabic_rtl_text(re.sub(pattern, _shift_match, srt_text))


def solve_stream_sync_builtin(ref_data, sub_cues):
    """
    Built-in engine on sparse stream windows: reference cue starts (text / PGS) or speech onsets (audio) inside a few
    sampled windows vs subtitle cue starts. Exhaustive FFT search over +-15 min and every FPS ratio, then DP splits.
    """
    np = _get_np()
    if np is None or not ref_data or len(sub_cues) < 8:
        return None
    times = sorted(ref_data.get("times") or [])
    windows = ref_data.get("windows") or []
    if len(times) < 6 or not windows:
        return None
    is_audio = ref_data.get("source") == "audio"
    dur = max(float(ref_data.get("duration") or 0.0), max(c[1] for c in sub_cues), times[-1]) + 120.0
    n = int(dur / SYNC_FRAME_SEC)
    pm = np.zeros(n, np.float32)
    for ws, we in windows:
        a, b = max(0, int(ws / SYNC_FRAME_SEC)), min(n, int(we / SYNC_FRAME_SEC))
        pm[a:b] = -0.12
    tol_f = int((0.30 if is_audio else 0.20) / SYNC_FRAME_SEC)
    tri = (1.0 - np.abs(np.arange(-tol_f, tol_f + 1)) / float(tol_f + 1)).astype(np.float32)  # peaked: optimum at the exact time
    for t in times:
        c = int(t / SYNC_FRAME_SEC)
        lo, hi = c - tol_f, c + tol_f + 1
        a0, b0 = max(0, lo), min(n, hi)
        if b0 > a0:
            pm[a0:b0] = np.maximum(pm[a0:b0], tri[a0 - lo:b0 - lo])
    pts = [(c[0], c[0] + SYNC_FRAME_SEC) for c in sub_cues]
    ratio, off, _ = _global_align(np, pts, None, FPS_RATIOS, 900.0, pm=pm, point_cues=True)
    per_cue, runs, _ = _dp_refine(np, pts, None, ratio, off, window_s=45.0, pm=pm, outside_w=0.0, max_runs=4,
                                  penalty=(5.0 if is_audio else 3.0))
    # Every segment must be backed by >= 3 matched reference points, otherwise it merges into its neighbour
    if len(runs) > 1:
        P_ = _prefix_pm(np, None, pm)
        S_, E_ = _cue_frames(np, pts, ratio)

        def _hits(run):
            o = np.array([int(round(run[2] / SYNC_FRAME_SEC))], dtype=np.int64)
            return sum(1 for j in range(run[0], run[1] + 1)
                       if _cue_offset_scores(np, P_, n, S_[j], E_[j], o, 0.0)[0] > 0.3)
        merged = []
        for run in runs:
            if merged and _hits(run) < 3:
                merged[-1][1] = run[1]
            else:
                merged.append(list(run))
        if len(merged) > 1 and _hits(merged[0]) < 3:
            merged[1][0] = merged[0][0]
            merged = merged[1:]
        runs = merged

    # Splits can only be observed inside windows: put each boundary in the biggest dialogue gap between the
    # last observed cue of one run and the first observed cue of the next.
    def _observed(j, o):
        t = sub_cues[j][0] * ratio + o
        return any(ws <= t <= we for ws, we in windows)
    segments = [[float(sub_cues[0][0]), float(runs[0][2])]]
    for r_i in range(1, len(runs)):
        ra, rb = runs[r_i - 1], runs[r_i]
        obs_a = [j for j in range(ra[0], ra[1] + 1) if _observed(j, ra[2])]
        obs_b = [j for j in range(rb[0], rb[1] + 1) if _observed(j, rb[2])]
        lo = obs_a[-1] if obs_a else ra[1]
        hi = obs_b[0] if obs_b else rb[0]
        best_k, best_gap = rb[0], -1.0
        for k in range(lo + 1, max(lo + 1, hi) + 1):
            gap = sub_cues[k][0] - sub_cues[k - 1][1]
            if gap > best_gap:
                best_gap, best_k = gap, k
        cut = 0.5 * (sub_cues[best_k - 1][1] + sub_cues[best_k][0])
        segments.append([cut, float(rb[2])])

    model = {"engine": "builtin", "a": round(ratio, 7), "b": float(runs[0][2]), "segments": segments}
    fn = _model_transform_fn(dict(model, mode="x"))
    new_starts = [fn(c[0]) for c in sub_cues]
    tol = 0.35 if is_audio else 0.25
    t_inl, t_wok, aw, t_res = _evaluate_transform_windows(ref_data, new_starts, lambda t: t, tol=tol)
    l_inl, l_wok, _, l_res = _evaluate_transform_windows(ref_data, new_starts, lambda t: t, tol=tol * 2)
    if len(segments) > 1:
        mode = "piecewise"
    elif abs(ratio - 1.0) > 1e-6:
        mode = "affine"
    elif abs(model["b"]) < 0.05:
        mode = "natural"
    else:
        mode = "constant"
    good = t_wok >= max(2, aw - 1) and t_inl >= max(5, int(0.35 * len(times)))
    tier = (0 if mode in ("natural", "constant") and abs(model["b"]) <= 0.35 else 1) if good else 2
    labels = {"natural": "✅ متزامنة أصلياً", "constant": f"🔄 تمت المزامنة ({model['b']:+.2f}s)",
              "affine": "🔄 تمت المزامنة (ضبط FPS + التوقيت)", "piecewise": "🔄 تمت المزامنة (متعددة الفصول)"}
    model.update({"mode": mode, "tier": tier, "score": round(t_inl * 4.0 + l_inl * 1.5 + t_wok * 12.0, 2),
                  "win_ok": t_wok, "active_windows": aw, "tight_inliers": t_inl, "post_inliers": l_inl,
                  "median_residual_ms": t_res, "label": labels[mode] if tier < 2 else ""})
    return model


def _stream_lock_significance(ref_data, new_starts, tol):
    """How far the matched-cue count stands above the same subtitle shifted 20-240 s away (false-lock guard)."""
    inl0 = _evaluate_transform_windows(ref_data, new_starts, lambda t: t, tol=tol)[0]
    nulls = []
    for d in (-240, -173, -121, -83, -47, -23, 23, 47, 83, 121, 173, 240):
        nulls.append(_evaluate_transform_windows(ref_data, [t + d for t in new_starts], lambda t: t, tol=tol)[0])
    mean = sum(nulls) / len(nulls)
    std = (sum((x - mean) ** 2 for x in nulls) / len(nulls)) ** 0.5
    return inl0, (inl0 - mean) / max(1.0, std), max(nulls)


def _demote_if_insignificant(model, ref_data, sub_cues, tol):
    if not model or model.get("tier", 2) == 2:
        return model
    fn = _model_transform_fn(model)
    new_starts = [fn(c[0]) for c in sub_cues]
    inl0, z, null_max = _stream_lock_significance(ref_data, new_starts, tol)
    is_audio = (ref_data or {}).get("source") == "audio"
    min_ratio = 0.40 if is_audio else 0.55
    srt_sorted = sorted(new_starts)
    w_ok, aw = 0, 0
    for ws, we in (ref_data.get("windows") or []):
        ref_w = [r for r in ref_data.get("times") or [] if ws <= r <= we]
        if len(ref_w) < 2:
            continue
        aw += 1
        hit = sum(1 for r in ref_w if abs(_nearest_sorted_val(srt_sorted, r) - r) <= tol)
        if hit / float(len(ref_w)) >= min_ratio:
            w_ok += 1
    model["lock_significance"] = round(z, 1)
    model["windows_explained"] = f"{w_ok}/{aw}"
    # text/PGS: every sampled window but one must agree; audio (noisier): all of them, with a higher bar
    need_w = aw if (is_audio or aw < 3) else aw - 1
    if z < (5.0 if is_audio else 4.0) or inl0 < null_max + 2 or w_ok < need_w:
        model = dict(model, tier=2, label="", demoted="weak_lock")
    return model


def solve_stream_sync_best(ref_data, sub_cues):
    """
    Runs the legacy multi-window solver AND the built-in engine, rejects any result that is not statistically
    significant (a wrong shift is worse than no shift), and keeps whichever matches more reference cues.
    """
    if ref_data and ref_data.get("source") == "sub":
        ref_data = dict(ref_data, source="text")
    tol_sig = 0.35 if (ref_data or {}).get("source") == "audio" else 0.25
    legacy = _solve_stream_sync_model(ref_data, sub_cues)
    if legacy.get("mode") != "none":
        legacy = _demote_if_insignificant(legacy, ref_data, sub_cues, tol_sig)
    try:
        bi = solve_stream_sync_builtin(ref_data, sub_cues)
        if bi:
            bi = _demote_if_insignificant(bi, ref_data, sub_cues, tol_sig)
    except Exception:
        bi = None
    if not bi or bi.get("tier", 2) == 2:
        return legacy
    is_audio = (ref_data or {}).get("source") == "audio"
    tol = 0.35 if is_audio else 0.25
    fn_l = _model_transform_fn(legacy) if legacy.get("tier", 2) in (0, 1) else (lambda t: t)
    l_inl, l_wok, _, l_res = _evaluate_transform_windows(ref_data, [fn_l(c[0]) for c in sub_cues], lambda t: t, tol=tol)
    b_inl, b_wok, b_res = bi["tight_inliers"], bi["win_ok"], bi["median_residual_ms"]
    if legacy.get("tier", 2) == 2 or b_inl >= l_inl + 2 or (b_inl >= l_inl and b_wok >= l_wok and (b_res or 999) + 40 < (l_res or 999)):
        return bi
    return legacy

def solve_and_apply_stream_sync(sub_paths, ref_data):
    """
    Applies the multi-window sync model (Natural / Constant / FPS Affine / Piecewise)
    + cross-subtitle dense peer refinement + bulletproof Arabic RTL un-reverser
    across all downloaded stream subtitles.
    """
    if isinstance(sub_paths, str):
        sub_paths = [sub_paths]
    sub_paths = [s for s in sub_paths if s and os.path.exists(s)]
    if not sub_paths:
        return {"synced": False, "reason": "no_subtitles", "details": []}

    empty_model = {
        "mode": "none", "a": 1.0, "b": 0.0, "tier": 2,
        "win_ok": 0, "active_windows": 0, "tight_inliers": 0,
        "post_inliers": 0, "median_residual_ms": None, "label": ""
    }

    # Pass 1: Clean RTL, parse cues, and solve each subtitle against stream ref_data
    entries = []
    for sp in sub_paths:
        raw_text = None
        for enc in ("utf-8-sig", "utf-8", "windows-1256", "cp1256", "iso-8859-6"):
            try:
                with open(sp, "r", encoding=enc) as f:
                    raw_text = f.read().replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
                break
            except Exception:
                continue
        if not raw_text:
            entries.append({"path": sp, "unreadable": True, "model": dict(empty_model, mode="unreadable")})
            continue

        cleaned_text = fix_arabic_rtl_text(raw_text)
        cues = _parse_srt_all_cues_from_text(cleaned_text)
        model = solve_stream_sync_best(ref_data, cues) if (ref_data and ref_data.get("times")) else dict(empty_model)
        entries.append({
            "path": sp,
            "unreadable": False,
            "cleaned_text": cleaned_text,
            "cues": cues,
            "model": model,
        })

    # Pass 2: Cross-Subtitle Dense Peer Refinement
    # If any subtitle locked strongly onto the stream cues, build a 5-window dense (~200+ cue)
    # reference from it to rescue/refine any subtitle that had sparse overlap or tier 2.
    n_stream_cues = len((ref_data or {}).get("times") or [])
    if ref_data and n_stream_cues >= 5:
        anchor_candidates = []
        for idx, ent in enumerate(entries):
            if ent["unreadable"]:
                continue
            m = ent["model"]
            aw = max(1, m.get("active_windows", 0))
            if (
                m.get("tier") in (0, 1)
                and m.get("win_ok", 0) == aw
                and m.get("tight_inliers", 0) >= max(5, int(0.40 * n_stream_cues))
                and m.get("post_inliers", 0) >= max(7, int(0.50 * n_stream_cues))
                and (m.get("median_residual_ms") or 999) <= 180.0
            ):
                anchor_candidates.append((m.get("tight_inliers", 0), m.get("post_inliers", 0), -(m.get("median_residual_ms") or 999), idx))

        if anchor_candidates:
            anchor_candidates.sort(reverse=True)
            anchor_idx = anchor_candidates[0][3]
            anchor_ent = entries[anchor_idx]
            anchor_synced_txt = (
                _apply_stream_sync_model(anchor_ent["cleaned_text"], anchor_ent["model"])
                if anchor_ent["model"].get("tier") in (0, 1)
                else anchor_ent["cleaned_text"]
            )
            try:
                import tempfile
                with tempfile.NamedTemporaryFile("w", suffix=".srt", encoding="utf-8-sig", delete=False) as tf:
                    tf.write(anchor_synced_txt)
                    tmp_anchor_path = tf.name
                try:
                    dense_ref = _build_local_ref_data_from_srt(tmp_anchor_path)
                finally:
                    try:
                        os.remove(tmp_anchor_path)
                    except Exception:
                        pass

                if dense_ref and len(dense_ref.get("times", [])) >= 40:
                    for idx, ent in enumerate(entries):
                        if idx == anchor_idx or ent["unreadable"]:
                            continue
                        m = ent["model"]
                        needs_rescue = (
                            m.get("tier", 2) == 2
                            or m.get("win_ok", 0) < max(1, m.get("active_windows", 0))
                            or m.get("post_inliers", 0) < int(0.65 * n_stream_cues)
                        )
                        if not needs_rescue:
                            continue
                        dense_model = solve_stream_sync_best(dense_ref, ent["cues"])
                        d_aw = max(1, dense_model.get("active_windows", 0))
                        if (
                            dense_model.get("tier") in (0, 1)
                            and dense_model.get("win_ok", 0) >= max(4, d_aw - 1)
                            and (dense_model.get("median_residual_ms") or 999) <= 200.0
                        ):
                            dense_model["label"] = (dense_model.get("label") or "🔄 تمت المزامنة") + " [مرجع متكامل]"
                            ent["model"] = dense_model
            except Exception:
                pass

    details = []
    for ent in entries:
        sp = ent["path"]
        model = ent["model"]
        if ent["unreadable"]:
            details.append({"file": os.path.basename(sp), "path": sp, "mode": "unreadable", "tier": 2, "win_ok": 0})
            continue

        if model.get("tier") in (0, 1):
            final_text = _apply_stream_sync_model(ent["cleaned_text"], model)
        else:
            final_text = ent["cleaned_text"]

        with open(sp, "w", encoding="utf-8-sig", newline="\n") as out_f:
            out_f.write(final_text)

        details.append({
            "file": os.path.basename(sp),
            "path": sp,
            "mode": model.get("mode", "none"),
            "a": model.get("a", 1.0),
            "b": model.get("b", 0.0),
            "tier": model.get("tier", 2),
            "win_ok": model.get("win_ok", 0),
            "active_windows": model.get("active_windows", 0),
            "post_inliers": model.get("post_inliers", 0),
            "median_residual_ms": model.get("median_residual_ms"),
            "label": model.get("label", ""),
        })

    return {
        "synced": bool(ref_data and ref_data.get("times")),
        "source": (ref_data or {}).get("source", "none"),
        "windows_count": len((ref_data or {}).get("windows", [])),
        "ref_cues_count": len((ref_data or {}).get("times", [])),
        "details": details,
    }


# ==========================================
# Smart Multi-Subtitle Fetcher (All Platforms + Top Translators, Zero Duplicates)
# ==========================================
def smart_fetch_subtitles(query, imdb_id=None, output_dir=None, video_filename=None, release_type=None, season=None, episode=None, max_translators=3):
    """
    Executes the Smart Subtitle Selection Protocol from SubSource & SubDL ONLY:
    1. Searches SubSource & SubDL in parallel (~1s).
    2. Priority 1 (Official Platforms): Downloads ALL distinct official platform subtitles (e.g. Netflix, OSN+, iTunes, Amazon, Disney+, BluRay-Retail).
    3. Priority 2 (Translators/Teams): Downloads top distinct individual/team translations (up to max_translators).
    4. Content Deduplication: Verifies actual dialogue text of every downloaded file and deletes any duplicate translation!
    """
    if not output_dir:
        output_dir = DEFAULT_SUBS_DIR
    os.makedirs(output_dir, exist_ok=True)

    raw_stem = os.path.splitext(os.path.basename(video_filename))[0] if video_filename else query
    video_stem = re.sub(r'[\\/*?:"<>|]', '_', raw_stem).strip(" .") or "subtitle"

    search_res = search_all_subtitles(query, imdb_id=imdb_id, lang="ar", release_type=release_type, season=season, episode=episode)
    ranked = search_res.get("ranked_subtitles", [])

    if not ranked:
        return {"success": False, "message": "لم يتم العثور على ترجمات عربية في SubSource أو SubDL", "downloaded": []}

    # Filter by episode if this is a series
    if season and episode:
        ep_pats = [
            re.compile(rf"s0*{season}\s*e0*{episode}\b", re.I),
            re.compile(rf"{season}x0*{episode}\b", re.I),
            re.compile(rf"\be0*{episode}\b", re.I),
        ]
        ep_filtered = [
            s for s in ranked
            if any(p.search(s.get("name", "") + " " + " ".join(s.get("all_releases") or [])) for p in ep_pats)
        ]
        if ep_filtered:
            ranked = ep_filtered

    # Group Tier 1 (Official Platforms): Pick the best candidate for EACH distinct platform
    platform_candidates = []
    seen_platforms = set()
    for s in ranked:
        if s.get("category") == "platform" and s.get("platform"):
            plat = s["platform"]
            if plat not in seen_platforms:
                seen_platforms.add(plat)
                platform_candidates.append(s)

    # Group Tier 2 (Individual Translators / Teams): Pick top distinct translators
    translator_candidates = []
    seen_translators = set()
    for s in ranked:
        if s.get("category") == "translator":
            trans_key = re.sub(r"\s+", " ", (s.get("translator") or "").strip().lower())
            if trans_key and trans_key != "unknown" and trans_key in seen_translators:
                continue
            if trans_key and trans_key != "unknown":
                seen_translators.add(trans_key)
            translator_candidates.append(s)
            if len(translator_candidates) >= max_translators + 2:
                break

    # Download candidates and run strict post-download dialogue deduplication
    downloaded_items = []
    accepted_signatures = []
    kept_translators_count = 0

    candidates_queue = [("platform", c) for c in platform_candidates] + [("translator", c) for c in translator_candidates]

    for idx, (tier_type, cand) in enumerate(candidates_queue, 1):
        if tier_type == "translator" and kept_translators_count >= max_translators:
            continue

        temp_base = f"{video_stem}._cand_{idx}"
        dl_res = download_subtitle_file(cand, output_dir, file_basename=temp_base)
        if not dl_res.get("success") or not dl_res.get("file_path") or not os.path.exists(dl_res["file_path"]):
            continue

        temp_path = dl_res["file_path"]

        # Read downloaded content to verify it's valid Arabic and check if a "platform" candidate actually has fan translator credits inside
        try:
            with open(temp_path, "r", encoding="utf-8-sig", errors="ignore") as f:
                sub_text = f.read()
        except Exception:
            try:
                os.remove(temp_path)
            except Exception:
                pass
            continue

        sig = compute_dialogue_signature(sub_text, is_path=False)
        if sig.get("line_count", 0) < 15:
            # Corrupt or empty subtitle
            try:
                os.remove(temp_path)
            except Exception:
                pass
            continue

        # Check if this exact translation was already downloaded (content-level deduplication!)
        is_dup = any(are_signatures_duplicate(sig, existing_sig, threshold=0.80) for existing_sig in accepted_signatures)
        if is_dup:
            try:
                os.remove(temp_path)
            except Exception:
                pass
            continue

        # Re-verify platform vs translator based on full text content
        actual_category = cand.get("category", "translator")
        plat_name = cand.get("platform")
        trans_name = cand.get("translator") or cand.get("author") or "Translator"

        if actual_category == "platform" and cand.get("production_type") != "retail":
            first_cues = "\n".join(sub_text.splitlines()[:45])
            if re.search(r"(ترجمة\s*وتعديل|ترجمة\s*وتدقيق|تـرجـمـة\s*وتـعـديـل)", first_cues):
                actual_category = "translator"
                plat_name = None

        if actual_category == "translator":
            if kept_translators_count >= max_translators:
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
                continue
            kept_translators_count += 1

        # Build clean, descriptive filename & MKV track title
        if actual_category == "platform" and plat_name:
            safe_tag = re.sub(r'[^a-zA-Z0-9\u0600-\u06FF_\-+]', '', plat_name)
            track_label = f"Arabic [{plat_name} Official]"
        else:
            safe_tag = re.sub(r'[\\/*?:"<>|]', '', trans_name).strip()
            safe_tag = re.sub(r'\s+', '_', safe_tag)[:30] or f"Translator_{kept_translators_count}"
            track_label = f"Arabic [{trans_name}]"

        final_sub_path = os.path.join(output_dir, f"{video_stem}.{safe_tag}.ar.srt")
        # Avoid overwriting if same tag name
        if os.path.exists(final_sub_path) and os.path.abspath(final_sub_path) != os.path.abspath(temp_path):
            final_sub_path = os.path.join(output_dir, f"{video_stem}.{safe_tag}_{idx}.ar.srt")

        shutil.move(temp_path, final_sub_path)
        accepted_signatures.append(sig)

        downloaded_items.append({
            "file_path": final_sub_path,
            "filename": os.path.basename(final_sub_path),
            "category": actual_category,
            "platform": plat_name,
            "translator": trans_name if actual_category == "translator" else None,
            "provider": cand.get("provider"),
            "track_label": track_label,
            "release_name": cand.get("name"),
            "deduced_type": cand.get("deduced_type")
        })

    # Copy the #1 best subtitle to <video_stem>.srt and <video_stem>.ar.srt for instant auto-loading in any media player
    primary_srt = None
    if downloaded_items:
        best_sub_path = downloaded_items[0]["file_path"]
        exact_srt = os.path.join(output_dir, f"{video_stem}.srt")
        exact_ar_srt = os.path.join(output_dir, f"{video_stem}.ar.srt")
        try:
            shutil.copy2(best_sub_path, exact_srt)
            shutil.copy2(best_sub_path, exact_ar_srt)
            primary_srt = exact_srt
        except Exception:
            primary_srt = best_sub_path

    return {
        "success": len(downloaded_items) > 0,
        "primary_subtitle": primary_srt,
        "total_downloaded": len(downloaded_items),
        "platforms_count": sum(1 for d in downloaded_items if d["category"] == "platform"),
        "translators_count": sum(1 for d in downloaded_items if d["category"] == "translator"),
        "downloaded": downloaded_items
    }


# ==========================================
# Auto-Muxing (Embed Subtitles into MKV Container)
# ==========================================
def mux_subtitle_into_video(video_path, subtitle_items, output_path=None, replace_original=True):
    """
    Losslessly embeds one or multiple subtitles into an MKV container using MKVToolNix (mkvmerge) or ffmpeg.
    subtitle_items can be a list of file paths OR a list of dicts: [{"file_path": ..., "track_label": ...}]
    """
    if isinstance(subtitle_items, (str, dict)):
        subtitle_items = [subtitle_items]

    normalized_subs = []
    for item in subtitle_items:
        if isinstance(item, dict):
            fp = item.get("file_path") or item.get("path")
            lbl = item.get("track_label") or item.get("label") or "Arabic"
            if fp and os.path.exists(fp):
                normalized_subs.append((fp, lbl))
        elif isinstance(item, str) and os.path.exists(item):
            normalized_subs.append((item, "Arabic"))

    if not os.path.exists(video_path) or not normalized_subs:
        return {"error": True, "message": "Video or subtitle files do not exist"}

    base_no_ext, v_ext = os.path.splitext(video_path)
    out_ext = ".mkv" if v_ext.lower() != ".mkv" else v_ext
    cross_drive_tmp_dir = None

    if output_path:
        temp_output = output_path
    else:
        video_size_bytes = os.path.getsize(video_path)
        needed_bytes = video_size_bytes + (2 * 1024 ** 3)  # video + 2 GB safety buffer
        same_drive_free = shutil.disk_usage(os.path.dirname(os.path.abspath(video_path))).free
        if same_drive_free >= needed_bytes:
            temp_output = base_no_ext + ".mux_temp" + out_ext
        else:
            # Cross-Drive Temp Muxing: look for another fixed drive with enough space
            alt_root = None
            if sys.platform == "win32":
                import ctypes
                import string
                kernel32 = ctypes.windll.kernel32
                src_drive = os.path.splitdrive(os.path.abspath(video_path))[0].upper()
                best_free = -1
                for letter in string.ascii_uppercase:
                    root = f"{letter}:\\"
                    if root[:2].upper() == src_drive:
                        continue
                    if os.path.exists(root) and kernel32.GetDriveTypeW(root) == 3:
                        try:
                            u = shutil.disk_usage(root)
                            if u.total > 0 and u.free >= needed_bytes and u.free > best_free:
                                best_free = u.free
                                alt_root = root
                        except Exception:
                            pass
            if alt_root:
                cross_drive_tmp_dir = os.path.join(alt_root, ".torrentx_mux_tmp")
                os.makedirs(cross_drive_tmp_dir, exist_ok=True)
                temp_output = os.path.join(cross_drive_tmp_dir, os.path.basename(base_no_ext) + ".mux_temp" + out_ext)
            else:
                return {
                    "error": True,
                    "insufficient_space": True,
                    "fallback_mode": "companion_srt",
                    "message": "لا توجد مساحة كافية على أي قرص لإنشاء نسخة دمج مؤقتة؛ تم تفعيل خطة الطوارئ لحفظ الترجمة بجانب الفلم."
                }

    def _finalize_mux(tool_name):
        final_target = video_path
        if replace_original and not output_path:
            if v_ext.lower() != ".mkv":
                final_target = base_no_ext + ".mkv"
                if cross_drive_tmp_dir:
                    os.remove(video_path)
                    shutil.move(temp_output, final_target)
                else:
                    shutil.move(temp_output, final_target)
                    try:
                        os.remove(video_path)
                    except Exception:
                        pass
            else:
                if cross_drive_tmp_dir:
                    # Free space on original drive first (temp_output is already verified on other drive)
                    os.remove(video_path)
                    shutil.move(temp_output, video_path)
                else:
                    bak = video_path + ".orig_bak"
                    shutil.move(video_path, bak)
                    shutil.move(temp_output, video_path)
                    if os.path.exists(bak):
                        os.remove(bak)
        else:
            final_target = temp_output

        if cross_drive_tmp_dir and os.path.isdir(cross_drive_tmp_dir):
            try:
                if not os.listdir(cross_drive_tmp_dir):
                    os.rmdir(cross_drive_tmp_dir)
            except Exception:
                pass

        emb_verify = check_embedded_arabic_sub(final_target, timeout=15)
        return {
            "success": True,
            "output_file": final_target,
            "tool": tool_name,
            "cross_drive_mux": bool(cross_drive_tmp_dir),
            "tracks_muxed": len(normalized_subs),
            "verified_embedded_arabic": emb_verify.get("has_embedded_arabic", False),
            "verified_arabic_tracks": emb_verify.get("arabic_tracks", [])
        }

    mkvmerge_bin = shutil.which("mkvmerge") or (r"C:\Program Files\MKVToolNix\mkvmerge.exe" if os.path.exists(r"C:\Program Files\MKVToolNix\mkvmerge.exe") else None)
    if mkvmerge_bin:
        cmd = [mkvmerge_bin, "-o", temp_output, video_path]
        for idx, (sp, lbl) in enumerate(normalized_subs):
            default_flag = "yes" if idx == 0 else "no"
            cmd.extend(["--language", "0:ara", "--track-name", f"0:{lbl}", "--default-track-flag", f"0:{default_flag}", sp])
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
            if res.returncode in [0, 1] and os.path.exists(temp_output) and os.path.getsize(temp_output) > 0:
                return _finalize_mux("mkvmerge")
        except Exception:
            if os.path.exists(temp_output):
                try:
                    os.remove(temp_output)
                except Exception:
                    pass

    # Fallback: ffmpeg lossless remux into MKV
    ffmpeg_bin = _ff_bin("ffmpeg")
    ffprobe_bin = _ff_bin("ffprobe")
    existing_sub_count = 0
    try:
        pr = subprocess.run(
            [ffprobe_bin, "-v", "error", "-select_streams", "s", "-show_entries", "stream=index", "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace"
        )
        existing_sub_count = len([ln for ln in pr.stdout.splitlines() if ln.strip()])
    except Exception:
        existing_sub_count = 0

    ff_cmd = [ffmpeg_bin, "-y", "-i", video_path]
    for sp, _ in normalized_subs:
        ff_cmd.extend(["-i", sp])
    ff_cmd.extend(["-map", "0"])
    for idx in range(len(normalized_subs)):
        ff_cmd.extend(["-map", f"{idx + 1}:0"])
    ff_cmd.extend(["-c", "copy"])
    for idx, (_, lbl) in enumerate(normalized_subs):
        s_idx = existing_sub_count + idx
        ff_cmd.extend([
            f"-metadata:s:s:{s_idx}", "language=ara",
            f"-metadata:s:s:{s_idx}", f"title={lbl}",
            f"-disposition:s:{s_idx}", "default" if idx == 0 else "0"
        ])
    ff_cmd.append(temp_output)
    try:
        res = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=900, encoding="utf-8", errors="replace")
        if res.returncode == 0 and os.path.exists(temp_output) and os.path.getsize(temp_output) > 0.9 * os.path.getsize(video_path):
            return _finalize_mux("ffmpeg")
        if os.path.exists(temp_output):
            try:
                os.remove(temp_output)
            except Exception:
                pass
        return {"error": True, "message": f"ffmpeg muxing failed (code {res.returncode}): {(res.stderr or '')[-400:]}"}
    except Exception as e:
        if os.path.exists(temp_output):
            try:
                os.remove(temp_output)
            except Exception:
                pass
        return {"error": True, "message": f"MKVMerge & ffmpeg muxing failed: {e}"}


# ==========================================
# Sync All Downloaded Subtitles & Mux When Video Finishes
# ==========================================
def sync_all_and_mux(video_path, subtitle_items, mux_into_mkv=True):
    """
    Given a completed local video file and a list of downloaded subtitle paths/dicts:
    1. Extracts the ground-truth embedded reference subtitle (.ref_eng.srt from Text or Blu-ray PGS) once.
    2. Checks timing of every downloaded Arabic subtitle; if timing is off, aligns it using alass!
    3. Updates the external .srt files and optionally muxes all synced tracks into the MKV container.
    """
    if not os.path.exists(video_path):
        return {"error": True, "message": f"Video not found: {video_path}"}

    ref_sub = extract_embedded_reference_sub(video_path)
    synced_results = []

    if isinstance(subtitle_items, str):
        subtitle_items = [subtitle_items]

    for idx, item in enumerate(subtitle_items):
        if isinstance(item, dict):
            sub_path = item.get("file_path") or item.get("path")
            label = item.get("track_label") or item.get("label") or f"Arabic #{idx+1}"
        else:
            sub_path = str(item)
            label = f"Arabic #{idx+1}"

        if not sub_path or not os.path.exists(sub_path):
            continue

        sync_res = sync_subtitle_with_alass(video_path, sub_path, ref_sub_path=ref_sub)
        if sync_res.get("success") and sync_res.get("output_file") and os.path.exists(sync_res["output_file"]):
            synced_file = sync_res["output_file"]
            shutil.copy2(synced_file, sub_path)
            try:
                os.remove(synced_file)
            except Exception:
                pass
            shift_s = sync_res.get("shift_seconds", 0.0)
            tool_u = sync_res.get("tool", "alass")
            sync_mode = sync_res.get("sync_mode", "")
            if sync_mode == "affine" or "affine" in str(tool_u):
                label_synced = f"{label} (Synced FPS)"
            elif tool_u != "already_matched" and abs(shift_s) > 0.35:
                label_synced = f"{label} (Synced {shift_s:+.1f}s)"
            else:
                label_synced = label
            if not sync_res.get("verified_matched", tool_u == "already_matched"):
                label_synced = f"{label_synced} (unverified)"
            synced_results.append({
                "file_path": sub_path,
                "track_label": label_synced,
                "sync_tool": tool_u,
                "shift_seconds": shift_s,
                "verified_matched": sync_res.get("verified_matched", tool_u == "already_matched"),
                "post_offset_seconds": sync_res.get("post_offset_seconds", sync_res.get("shift_seconds", 0.0)),
                "post_drift_seconds": sync_res.get("post_drift_seconds", sync_res.get("drift_seconds", 0.0))
            })
        else:
            synced_results.append({
                "file_path": sub_path,
                "track_label": label,
                "sync_tool": "unchanged",
                "shift_seconds": 0.0,
                "verified_matched": False,
                "post_offset_seconds": None,
                "post_drift_seconds": None
            })

    if ref_sub and os.path.exists(ref_sub):
        try:
            os.remove(ref_sub)
        except Exception:
            pass

    # Verified-first track ordering so default MKV track (#1) is always verified in-sync
    if synced_results:
        synced_results.sort(key=lambda r: 0 if r.get("verified_matched") else 1)

    # Update main <video_stem>.srt and <video_stem>.ar.srt inside the subtitles folder
    if synced_results:
        first_synced = synced_results[0]["file_path"]
        sub_dir = os.path.dirname(first_synced) or DEFAULT_SUBS_DIR
        v_stem = os.path.splitext(os.path.basename(video_path))[0]
        for target_copy in [os.path.join(sub_dir, f"{v_stem}.srt"), os.path.join(sub_dir, f"{v_stem}.ar.srt")]:
            if os.path.abspath(first_synced) != os.path.abspath(target_copy):
                try:
                    shutil.copy2(first_synced, target_copy)
                except Exception:
                    pass

    mux_res = None
    cleaned_external_subs = False
    fallback_companion_sub = None
    if mux_into_mkv and synced_results:
        mux_res = mux_subtitle_into_video(video_path, synced_results, replace_original=True)
        if mux_res and mux_res.get("fallback_mode") == "companion_srt":
            # Emergency fallback: save synced .ar.srt right next to the video (<200 KB)
            v_dir = os.path.dirname(os.path.abspath(video_path))
            v_stem = os.path.splitext(os.path.basename(video_path))[0]
            best_synced = synced_results[0]["file_path"]
            companion_target = os.path.join(v_dir, f"{v_stem}.ar.srt")
            try:
                shutil.copy2(best_synced, companion_target)
                fallback_companion_sub = companion_target
            except Exception:
                pass
        if (mux_res and mux_res.get("success")) or fallback_companion_sub:
            v_stem = os.path.splitext(os.path.basename(video_path))[0]
            sub_dirs_to_check = set()
            for r in synced_results:
                sp = r.get("file_path")
                if sp:
                    sub_dirs_to_check.add(os.path.dirname(sp))
                    try:
                        if os.path.exists(sp):
                            os.remove(sp)
                    except Exception:
                        pass
            for sd in sub_dirs_to_check:
                if not sd:
                    continue
                for extra_name in [f"{v_stem}.srt", f"{v_stem}.ar.srt", f".{os.path.basename(video_path)}.manifest.json"]:
                    ep = os.path.join(sd, extra_name)
                    if fallback_companion_sub and os.path.abspath(ep) == os.path.abspath(fallback_companion_sub):
                        continue
                    try:
                        if os.path.exists(ep):
                            os.remove(ep)
                    except Exception:
                        pass
                if os.path.basename(sd).lower() == "subtitles" and os.path.isdir(sd):
                    try:
                        if not os.listdir(sd):
                            os.rmdir(sd)
                    except Exception:
                        pass
            cleaned_external_subs = True

    all_verified = bool(synced_results) and all(r.get("verified_matched", False) for r in synced_results)
    return {
        "success": True,
        "video_path": (mux_res or {}).get("output_file") or video_path,
        "all_verified_synced": all_verified,
        "cleaned_external_subs": cleaned_external_subs,
        "fallback_companion_sub": fallback_companion_sub,
        "synced_subtitles": synced_results,
        "mux_result": mux_res
    }


def watch_and_sync_video(target_video_path, manifest_or_sub_paths, timeout_minutes=1440):
    """
    Runs detached after a download starts. Waits until Aria2 finishes target_video_path (no .aria2 file + stable
    size), then syncs + verifies every downloaded subtitle and muxes them. If no subtitles were available when the
    download started, it falls back to auto_process (embedded check, fresh SubSource/SubDL search, audio sync).
    Gives up after timeout_minutes, or after 30 minutes with neither the video nor its .aria2 file (cancelled).
    """
    aria2_ctl = f"{target_video_path}.aria2"
    log_path = os.path.join(os.path.dirname(target_video_path) or ".", f".{os.path.basename(target_video_path)}.sync.log")
    t_start = time.time()

    def _log(msg):
        try:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
        except Exception:
            pass

    def _load_items():
        if isinstance(manifest_or_sub_paths, str) and manifest_or_sub_paths.endswith(".json"):
            items = []
            if os.path.exists(manifest_or_sub_paths):
                try:
                    with open(manifest_or_sub_paths, "r", encoding="utf-8") as mf:
                        items = json.load(mf) or []
                except Exception:
                    items = []
                try:
                    os.remove(manifest_or_sub_paths)
                except Exception:
                    pass
            return items
        if isinstance(manifest_or_sub_paths, str):
            return [p.strip() for p in manifest_or_sub_paths.split("|") if p.strip()]
        return list(manifest_or_sub_paths or [])

    _log(f"Watcher started for: {target_video_path}")
    marker = _pending_marker(target_video_path)
    try:
        with open(marker, "w", encoding="utf-8") as mk:
            mk.write(str(os.getpid()))
        if sys.platform == "win32":
            subprocess.run(["attrib", "+h", marker], capture_output=True)
    except Exception:
        pass
    try:
        return _watch_and_sync_loop(target_video_path, aria2_ctl, log_path, t_start, timeout_minutes, _log, _load_items)
    finally:
        try:
            os.remove(marker)
        except Exception:
            pass


def _watch_and_sync_loop(target_video_path, aria2_ctl, log_path, t_start, timeout_minutes, _log, _load_items):
    last_seen_activity = time.time()
    prev_size = -1
    while time.time() - t_start < timeout_minutes * 60:
        time.sleep(6)
        video_exists = os.path.exists(target_video_path)
        if video_exists or os.path.exists(aria2_ctl):
            last_seen_activity = time.time()
        elif time.time() - last_seen_activity > 30 * 60:
            _log("Download seems cancelled (no video and no .aria2 for 30 min). Exiting.")
            return {"error": True, "message": "Download cancelled or moved"}
        if not video_exists or os.path.exists(aria2_ctl):
            continue
        try:
            cur_size = os.path.getsize(target_video_path)
        except OSError:
            continue
        if cur_size < 30 * 1024 * 1024 or cur_size != prev_size:
            prev_size = cur_size
            continue

        _log(f"Download complete ({cur_size} bytes). Syncing subtitles...")
        sub_items = [it for it in _load_items() if (isinstance(it, dict) and os.path.exists(it.get("file_path") or it.get("path") or "")) or (isinstance(it, str) and os.path.exists(it))]
        try:
            if sub_items:
                res = sync_all_and_mux(target_video_path, sub_items, mux_into_mkv=True)
                ok = (res.get("mux_result") or {}).get("success") or res.get("fallback_companion_sub")
            else:
                _log("No pre-fetched subtitles: running auto_process (embedded check + fetch + audio sync)")
                res = auto_process(target_video_path, None, fetch_if_missing=True, mux=True, quiet=True)
                ok = res.get("success")
        except Exception as e:
            res, ok = {"error": True, "message": str(e)}, False
        try:
            st = _load_state(os.path.dirname(target_video_path))
            st["videos"].setdefault(os.path.basename(target_video_path), {})["auto_done"] = True
            _save_state(os.path.dirname(target_video_path), st)
        except Exception:
            pass
        if ok:
            try:
                if os.path.exists(log_path):
                    os.remove(log_path)
            except Exception:
                pass
        else:
            _log(f"Finished with problems: {json.dumps(res, ensure_ascii=False, default=str)[:4000]}")
        return res
    _log("Timeout waiting for video download completion")
    return {"error": True, "message": "Timeout waiting for video download completion"}


# ==========================================
# Zero-Effort Mode: auto (one movie) + watch-folder (every movie you download)
# ==========================================
VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".wmv", ".webm", ".mpg", ".mpeg")
SUB_INPUT_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".txt", ".zip")
INCOMPLETE_EXTS = (".aria2", ".part", ".crdownload", ".!qb", ".!ut", ".partial", ".download", ".tmp", ".bc!")
_OUR_MARKERS = (".synced.", ".orig_cand", ".builtin.", ".work.", ".ref_eng", "._cand_", ".alass", ".lapse.",
                ".ffsubsync.", ".autosubsync.", ".math.", ".fps_pre", ".shifted.", ".mux_temp")
STATE_FILE_NAME = ".subsync_state.json"
BACKUP_DIR_NAME = "_subs_backup"


def parse_release_name(name):
    """'The.Movie.2023.1080p.WEB-DL.x264-GRP.mkv' -> {'title': 'The Movie', 'year': 2023, 'season': None, 'episode': None}."""
    stem = os.path.splitext(os.path.basename(name or ""))[0]
    s = re.sub(r"[._]+", " ", stem)
    s = re.sub(r"^\s*\[[^\]]*\]\s*", "", s)  # leading [Group]
    season = episode = year = None
    cut = len(s)
    m = re.search(r"\b[Ss](\d{1,2})\s?[Ee](\d{1,3})\b", s) or re.search(r"\b(\d{1,2})x(\d{2,3})\b", s)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
        cut = min(cut, m.start())
    else:
        ms = re.search(r"\b(?:[Ss]eason\s?|[Ss])(\d{1,2})\b", s)
        if ms:
            season = int(ms.group(1))
            cut = min(cut, ms.start())
    my = None
    for my_c in re.finditer(r"(?:\(|\b)((?:19|20)\d{2})(?:\)|\b)", s):
        if my_c.start() > 0:
            my = my_c
    if my:
        year = int(my.group(1))
        cut = min(cut, my.start())
    mq = re.search(r"\b(2160p|1080p|720p|480p|4k|uhd|bluray|blu ray|bdrip|brrip|web dl|webrip|web|hdtv|dvdrip|remux|x264|x265|h 264|h 265|hevc|proper|repack)\b", s, re.I)
    if mq:
        cut = min(cut, mq.start())
    title = re.sub(r"[\s\-\(\[]+$", "", s[:cut]).strip() or s.strip()
    return {"title": title, "year": year, "season": season, "episode": episode}


def _episode_key(name):
    s = os.path.basename(name or "")
    m = re.search(r"(?:^|[^a-z0-9])s(\d{1,2})[ ._\-]*e(\d{1,3})(?:[^0-9]|$)", s, re.I) or re.search(r"(?:^|[^0-9])(\d{1,2})x(\d{2,3})(?:[^0-9]|$)", s, re.I)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _norm_name(s):
    s = os.path.splitext(os.path.basename(s))[0].lower()
    s = re.sub(r"\.(ar|ara|arabic|en|eng|english)$", "", s)
    return re.sub(r"[^a-z0-9؀-ۿ]+", " ", s).strip()


def _name_match_score(video_path, sub_name):
    import difflib
    ve, se = _episode_key(video_path), _episode_key(sub_name)
    if ve and se and ve != se:
        return -1.0
    score = difflib.SequenceMatcher(None, _norm_name(video_path), _norm_name(sub_name)).ratio()
    if ve and se and ve == se:
        score += 1.0
    return score


def _file_md5(path):
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()
    except Exception:
        return ""


def _file_sig(path):
    try:
        st = os.stat(path)
        return f"{os.path.basename(path)}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return ""


def _load_state(folder):
    p = os.path.join(folder, STATE_FILE_NAME)
    try:
        with open(p, "r", encoding="utf-8") as f:
            st = json.load(f)
            st.setdefault("outputs_md5", [])
            st.setdefault("videos", {})
            return st
    except Exception:
        return {"outputs_md5": [], "videos": {}}


def _save_state(folder, state):
    p = os.path.join(folder, STATE_FILE_NAME)
    try:
        state["outputs_md5"] = state.get("outputs_md5", [])[-500:]
        with open(p, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        if sys.platform == "win32":
            subprocess.run(["attrib", "+h", p], capture_output=True)
    except Exception:
        pass


def is_download_complete(path):
    low = path.lower()
    if low.endswith(INCOMPLETE_EXTS):
        return False
    for ext in INCOMPLETE_EXTS:
        if os.path.exists(path + ext) or os.path.exists(path + ext.upper()):
            return False
    try:
        with open(path, "rb"):
            pass
    except Exception:
        return False
    return True


def _expand_zip_subs(zip_path, video_path, tmp_dir):
    out = []
    try:
        z = zipfile.ZipFile(zip_path)
    except Exception:
        return out
    entries = []
    for info in z.infolist():
        name = info.filename
        if info.flag_bits & 0x800 == 0:  # legacy cp437 names -> try real encoding
            try:
                raw = name.encode("cp437")
                for enc in ("utf-8", "cp1256"):
                    try:
                        name = raw.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
            except Exception:
                pass
        if name.lower().endswith((".srt", ".ass", ".ssa", ".vtt", ".sub")) and not name.startswith("__MACOSX") and not os.path.basename(name).startswith("."):
            entries.append((info, name))
    scored = [(_name_match_score(video_path, n), info, n) for info, n in entries]
    scored = [x for x in scored if x[0] >= 0]
    scored.sort(key=lambda x: -x[0])
    for i, (_, info, name) in enumerate(scored[:4]):
        dst = os.path.join(tmp_dir, f"zip{len(os.listdir(tmp_dir))}_{i}{os.path.splitext(name)[1].lower()}")
        try:
            with open(dst, "wb") as f:
                f.write(z.read(info))
            out.append(dst)
        except Exception:
            pass
    return out


def find_local_subtitles(video_path, state=None, tmp_dir=None):
    """Finds subtitle files that belong to the video: same folder or a Subs/Subtitles subfolder, any name/format."""
    v_dir = os.path.dirname(os.path.abspath(video_path))
    state = state or _load_state(v_dir)
    ours = set(state.get("outputs_md5", []))
    try:
        videos_here = [f for f in os.listdir(v_dir) if f.lower().endswith(VIDEO_EXTS)]
    except Exception:
        videos_here = []
    search_dirs = [v_dir]
    try:
        for d in os.listdir(v_dir):
            if d.lower() in ("subs", "sub", "subtitles", "subtitle", "ترجمة", "الترجمة") and os.path.isdir(os.path.join(v_dir, d)):
                search_dirs.append(os.path.join(v_dir, d))
    except Exception:
        pass
    found = []
    for d in search_dirs:
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for f in names:
            p = os.path.join(d, f)
            low = f.lower()
            if not os.path.isfile(p) or not low.endswith(SUB_INPUT_EXTS):
                continue
            if any(mk in low for mk in _OUR_MARKERS) or f == STATE_FILE_NAME:
                continue
            try:
                if os.path.getsize(p) > 25 * 1024 * 1024 or os.path.getsize(p) < 200:
                    continue
            except OSError:
                continue
            score = _name_match_score(video_path, f)
            if score < 0:
                continue
            if len(videos_here) > 1 and score < 0.45 and d == v_dir:
                continue  # belongs to another video in the same folder
            if low.endswith(".zip"):
                if tmp_dir:
                    for zp in _expand_zip_subs(p, video_path, tmp_dir):
                        found.append((score, p, zp))
                else:
                    found.append((score, p, p))
                continue
            if _file_md5(p) in ours:
                continue  # one of our own outputs
            if low.endswith((".txt", ".sub")) and len(parse_subtitle_cues(read_subtitle_text(p))) < 10:
                continue  # VobSub .sub / random text
            found.append((score, p, p))
    found.sort(key=lambda x: -x[0])
    return [{"source": src, "path": real} for _, src, real in found]


def auto_process(video_path, sub_paths=None, fetch_if_missing=True, mux=False, max_subs=3, quiet=False):
    """
    One call = ready to watch:
      - uses the subtitles you give, or finds them next to the movie (any name / format / zip),
      - otherwise downloads the best Arabic subtitles from SubSource / SubDL (needs API keys in the config),
      - syncs every one of them with verification and writes <movie>.ar.srt next to the movie
        (extra versions as <movie>.ar.2.srt ...), which every player loads automatically,
      - optional: embeds them into the MKV (--mux).
    """
    import tempfile
    say = (lambda m: None) if quiet else _say
    video_path = os.path.abspath(video_path)
    if not os.path.exists(video_path):
        return {"success": False, "message": f"الفلم غير موجود: {video_path}"}
    v_dir = os.path.dirname(video_path)
    v_stem = os.path.splitext(os.path.basename(video_path))[0]
    state = _load_state(v_dir)
    vstate = state["videos"].setdefault(os.path.basename(video_path), {})
    tmp_dir = tempfile.mkdtemp(prefix="subsync_")
    say(f"🎬 {os.path.basename(video_path)}")

    try:
        candidates = []  # (path_to_sync, label, origin_path)
        if sub_paths:
            for sp in sub_paths:
                sp = os.path.abspath(sp)
                if not os.path.exists(sp):
                    continue
                if sp.lower().endswith(".zip"):
                    for zp in _expand_zip_subs(sp, video_path, tmp_dir):
                        candidates.append((zp, None, sp))
                else:
                    candidates.append((sp, None, sp))
        else:
            for item in find_local_subtitles(video_path, state, tmp_dir):
                candidates.append((item["path"], None, item["source"]))

        if not candidates:
            emb = check_embedded_arabic_sub(video_path)
            if emb.get("has_embedded_arabic"):
                vstate["auto_done"] = True
                _save_state(v_dir, state)
                say("✅ الفلم فيه ترجمة عربية مدمجة أصلاً، ما يحتاج شي.")
                return {"success": True, "status": "EMBEDDED_ARABIC_PRESENT", "tracks": emb.get("arabic_tracks")}
            if fetch_if_missing:
                info = parse_release_name(video_path)
                say(f"🔎 ما لقيت ترجمة بجانب الفلم، أبحث في SubSource و SubDL عن: {info['title']}"
                    + (f" S{info['season']:02d}E{info['episode']:02d}" if info.get("episode") else ""))
                fetch_dir = os.path.join(tmp_dir, "fetched")
                fr = smart_fetch_subtitles(info["title"], output_dir=fetch_dir, video_filename=os.path.basename(video_path),
                                           release_type=v_stem, season=info.get("season"), episode=info.get("episode"),
                                           max_translators=2)
                for d in fr.get("downloaded", []):
                    candidates.append((d["file_path"], d.get("track_label"), None))
                if not candidates:
                    say(f"⚠️ {fr.get('message') or 'ما حصلت ترجمة مناسبة'}")
            vstate["auto_done"] = True
            _save_state(v_dir, state)

        if not candidates:
            return {"success": False, "message": "ما لقيت أي ترجمة لهذا الفلم. حط ملف الترجمة بجانبه (أي اسم) وشغّل الأمر مرة ثانية."}

        # Arabic first, then the best name match (already ordered)
        def _lang_of(p):
            return detect_subtitle_language(read_subtitle_text(p))
        langs = {c[0]: _lang_of(c[0]) for c in candidates}
        candidates.sort(key=lambda c: 0 if langs[c[0]] == "ar" else 1)
        candidates = candidates[:max_subs]

        say("⏱️ أجهز مرجع التوقيت من الفلم...")
        ref = extract_embedded_reference_sub(video_path, out_path=os.path.join(tmp_dir, "ref.ref_eng.srt"))
        if ref:
            say("   ✔ لقيت ترجمة مدمجة في الفلم، بستخدمها كمرجع دقيق")
        else:
            say("   🎧 ما فيه ترجمة مدمجة؛ بحلل صوت الفلم وأزامن عليه (أول مرة تاخذ دقيقة تقريباً)")

        results = []
        for i, (sp, label, origin) in enumerate(candidates, 1):
            say(f"🔄 أزامن ({i}/{len(candidates)}): {os.path.basename(origin or sp)}")
            in_copy = os.path.join(tmp_dir, f"in_{i}{os.path.splitext(sp)[1] or '.srt'}")
            shutil.copy2(sp, in_copy)
            out_tmp = os.path.join(tmp_dir, f"out_{i}.srt")
            r = sync_subtitle_with_alass(video_path, in_copy, out_tmp, ref_sub_path=ref)
            if not r.get("success"):
                say(f"   ✖ {r.get('message')}")
                continue
            r["lang"] = langs.get(sp, "ar")
            r["label"] = label
            r["origin"] = origin
            q = (abs(r.get("post_offset_seconds") or 0) + (r.get("post_drift_seconds") or 0))
            r["_rank"] = (0 if r.get("verified_matched") else 1, 0 if r["lang"] == "ar" else 1, q, -(r.get("speech_precision") or 0))
            results.append(r)
            if r.get("verified_matched"):
                say(f"   ✔ {r.get('message')} | الإزاحة {r.get('shift_seconds', 0):+.2f}s")
            else:
                say(f"   ⚠ {r.get('message')}")

        if not results:
            return {"success": False, "message": "تعذرت مزامنة الترجمات الموجودة"}
        results.sort(key=lambda r: r["_rank"])

        # Write outputs next to the movie (back up any foreign file we would overwrite)
        outputs = []
        count_by_lang = Counter()
        for r in results:
            lang = r["lang"]
            count_by_lang[lang] += 1
            n = count_by_lang[lang]
            target = os.path.join(v_dir, f"{v_stem}.{lang}.srt" if n == 1 else f"{v_stem}.{lang}.{n}.srt")
            if os.path.exists(target) and _file_md5(target) not in set(state["outputs_md5"]):
                bdir = os.path.join(v_dir, BACKUP_DIR_NAME)
                os.makedirs(bdir, exist_ok=True)
                shutil.copy2(target, os.path.join(bdir, f"{time.strftime('%Y%m%d-%H%M%S')}_{os.path.basename(target)}"))
            shutil.move(r["output_file"], target)
            state["outputs_md5"].append(_file_md5(target))
            r["final_file"] = target
            lbl = r.get("label") or ("Arabic" if lang == "ar" else "English")
            if r.get("verified_matched") is False:
                lbl += " (unverified)"
            outputs.append({"file_path": target, "track_label": lbl, "verified": r.get("verified_matched")})

        seen = set(vstate.get("seen", []))
        for _, _, origin in candidates:
            if origin:
                seen.add(_file_sig(origin))
        for o in outputs:
            seen.add(_file_sig(o["file_path"]))
        vstate["seen"] = sorted(seen)[-200:]
        vstate["auto_done"] = True
        vstate["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_state(v_dir, state)

        mux_res = None
        if mux:
            say("📦 أدمج الترجمة داخل ملف MKV...")
            mux_res = mux_subtitle_into_video(video_path, outputs, replace_original=True)
            if mux_res.get("success"):
                for o in outputs:
                    try:
                        os.remove(o["file_path"])
                    except Exception:
                        pass
                say("   ✔ تم الدمج")
            else:
                say(f"   ⚠ ما تم الدمج: {mux_res.get('message')} (الترجمة موجودة بجانب الفلم)")

        best_r = results[0]
        warn = "" if best_r.get("verified_matched") else "  (⚠ التحقق غير مكتمل)"
        say("")
        if mux_res and mux_res.get("success"):
            say(f"✅ جاهز للمشاهدة: الترجمة مدمجة داخل {os.path.basename(mux_res.get('output_file') or video_path)}{warn}")
        else:
            say(f"✅ جاهز للمشاهدة: {os.path.basename(best_r['final_file'])}{warn}")
        return {
            "success": True,
            "video": video_path,
            "primary_subtitle": best_r["final_file"],
            "outputs": outputs,
            "results": [{k: v for k, v in r.items() if not k.startswith("_")} for r in results],
            "mux_result": mux_res,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _scan_videos(folder, max_depth=3):
    folder = os.path.abspath(folder)
    base_depth = folder.rstrip("\\/").count(os.sep)
    for root, dirs, files in os.walk(folder):
        if root.count(os.sep) - base_depth >= max_depth:
            dirs[:] = []
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != BACKUP_DIR_NAME]
        for f in files:
            low = f.lower()
            if low.endswith(VIDEO_EXTS) and "sample" not in low and ".mux_temp" not in low:
                p = os.path.join(root, f)
                try:
                    if os.path.getsize(p) >= 50 * 1024 * 1024:
                        yield p
                except OSError:
                    pass


WATCH_STATE_PATH = os.path.expanduser(os.path.join("~", ".gemini", "config", "subsync_watch_state.json"))
WATCH_LOG_PATH = os.path.expanduser(os.path.join("~", ".gemini", "config", "subsync_watch.log"))
WATCH_CTRL_PORT = 47391
AUTOSTART_NAME = "TorrentX-SubSync.vbs"
_LOG_TO_FILE = {"on": False}


def _say(msg):
    try:
        if sys.stderr is not None:
            print(msg, file=sys.stderr, flush=True)
    except Exception:
        pass
    if _LOG_TO_FILE["on"]:
        try:
            if os.path.exists(WATCH_LOG_PATH) and os.path.getsize(WATCH_LOG_PATH) > 2 * 1024 * 1024:
                os.replace(WATCH_LOG_PATH, WATCH_LOG_PATH + ".old")
            with open(WATCH_LOG_PATH, "a", encoding="utf-8") as lf:
                lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
        except Exception:
            pass


def default_watch_folders():
    """Every Movies / Series / Anime folder TorrentX downloads into (all fixed drives) + Downloads\\Movies."""
    found = []
    roots = []
    if sys.platform == "win32":
        try:
            import ctypes
            import string
            k32 = ctypes.windll.kernel32
            roots = [f"{L}:\\" for L in string.ascii_uppercase if os.path.exists(f"{L}:\\") and k32.GetDriveTypeW(f"{L}:\\") == 3]
        except Exception:
            roots = []
    home_dl = os.path.join(os.path.expanduser("~"), "Downloads")
    for r in roots:
        for sub in ("Movies", "Series", "Anime"):
            found.append(os.path.join(r, sub))
    for sub in ("Movies", "Series", "Anime"):
        found.append(os.path.join(home_dl, sub))
    found.append(DEFAULT_SUBS_DIR and os.path.dirname(DEFAULT_SUBS_DIR))
    out, seen = [], set()
    for f in found:
        if f and os.path.isdir(f) and os.path.normcase(os.path.abspath(f)) not in seen:
            seen.add(os.path.normcase(os.path.abspath(f)))
            out.append(os.path.abspath(f))
    return out


def _load_watch_state():
    try:
        with open(WATCH_STATE_PATH, "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("initialized_folders", [])
    st.setdefault("baseline_videos", [])
    return st


def _save_watch_state(st):
    try:
        os.makedirs(os.path.dirname(WATCH_STATE_PATH), exist_ok=True)
        st["baseline_videos"] = st.get("baseline_videos", [])[-20000:]
        with open(WATCH_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass


def _pending_marker(video_path):
    return os.path.join(os.path.dirname(video_path), f".{os.path.basename(video_path)}.subsync_pending")


def _has_fresh_pending_marker(video_path, max_age_h=26):
    m = _pending_marker(video_path)
    try:
        return os.path.exists(m) and (time.time() - os.path.getmtime(m)) < max_age_h * 3600
    except OSError:
        return False


def _start_control_server(stop_event, status):
    """Single-instance lock + tiny local control channel ('stop' / 'status') on 127.0.0.1."""
    import socket
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", WATCH_CTRL_PORT))
    except OSError:
        srv.close()
        return None
    srv.listen(4)
    srv.settimeout(1.0)

    def _loop():
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except Exception:
                continue
            try:
                conn.settimeout(2.0)
                cmd = conn.recv(64).decode("utf-8", "ignore").strip().lower()
                if cmd == "stop":
                    conn.sendall(b'{"stopping": true}')
                    stop_event.set()
                else:
                    conn.sendall(json.dumps(status, ensure_ascii=False, default=str).encode("utf-8"))
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        try:
            srv.close()
        except Exception:
            pass
    import threading
    threading.Thread(target=_loop, daemon=True).start()
    return srv


def _send_watch_command(cmd):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", WATCH_CTRL_PORT), timeout=3) as c:
            c.sendall(cmd.encode("utf-8"))
            data = c.recv(65536).decode("utf-8", "ignore")
            try:
                return json.loads(data)
            except Exception:
                return {"reply": data}
    except Exception:
        return None


def watch_folder(folder=None, interval=15, fetch_if_missing=True, mux=False, background=False):
    """
    Runs until stopped: whenever a NEW video finishes downloading in the watched folders (or a subtitle file is
    dropped next to ANY video there), subtitles are found / downloaded, synced, verified and placed next to it.
    folder: a path, a list of paths, or None = every TorrentX library folder on every drive.
    Videos that already existed the first time a folder was watched are left alone unless you drop a subtitle.
    """
    import threading
    if background:
        _LOG_TO_FILE["on"] = True
        if sys.platform == "win32" and not getattr(subprocess.Popen, "_torrentx_no_window", False):
            # Hidden watcher: stop ffmpeg / ffprobe / mkvmerge from flashing console windows
            _orig_init = subprocess.Popen.__init__

            def _no_window_init(self, *a, **k):
                k["creationflags"] = k.get("creationflags", 0) | 0x08000000
                return _orig_init(self, *a, **k)
            subprocess.Popen.__init__ = _no_window_init
            subprocess.Popen._torrentx_no_window = True
    folders = [folder] if isinstance(folder, str) else (list(folder) if folder else None)
    auto_folders = folders is None
    stop_event = threading.Event()
    status = {"pid": os.getpid(), "started": time.strftime("%Y-%m-%d %H:%M:%S"), "folders": [], "last_action": None}
    if _start_control_server(stop_event, status) is None:
        _say("ℹ️ المراقب شغال مسبقاً (نسخة ثانية تعمل). استخدم watch-status أو watch-stop.")
        return {"already_running": True}

    def _refresh_folders():
        fl = default_watch_folders() if auto_folders else [os.path.abspath(f) for f in folders if os.path.isdir(f)]
        status["folders"] = fl
        return fl

    wst = _load_watch_state()
    baseline = set(wst["baseline_videos"])

    def _init_new_folders(fl):
        changed = False
        for fd in fl:
            key = os.path.normcase(fd)
            if key in wst["initialized_folders"]:
                continue
            n_vid = 0
            for v in _scan_videos(fd):
                baseline.add(os.path.normcase(v))
                n_vid += 1
                # existing subtitles next to old videos are not "new"
                try:
                    st = _load_state(os.path.dirname(v))
                    vs = st["videos"].setdefault(os.path.basename(v), {})
                    seen = set(vs.get("seen", []))
                    for it in find_local_subtitles(v, st):
                        seen.add(_file_sig(it["source"]))
                    vs["seen"] = sorted(seen)[-200:]
                    vs["auto_done"] = True
                    _save_state(os.path.dirname(v), st)
                except Exception:
                    pass
            wst["initialized_folders"].append(key)
            changed = True
            _say(f"   📚 {fd}: {n_vid} فلم/حلقة موجودة مسبقاً (لن تُلمس إلا إذا أضفت لها ترجمة)")
        if changed:
            wst["baseline_videos"] = sorted(baseline)
            _save_watch_state(wst)

    fl = _refresh_folders()
    _say("👀 مراقب الترجمة التلقائي يعمل على:")
    for fd in fl:
        _say(f"   • {fd}")
    if not fl:
        _say("   (لا توجد مجلدات بعد؛ سأتحقق كل دقيقة)")
    _init_new_folders(fl)
    _say("   أي فلم/حلقة جديدة يكتمل تحميلها، أو أي ترجمة تحطها بجانب فلم → تتزامن تلقائياً.")

    sizes = {}
    loops = 0
    while not stop_event.is_set():
        try:
            loops += 1
            if loops % max(1, int(60 / max(1, interval))) == 0:
                new_fl = _refresh_folders()
                if new_fl != fl:
                    fl = new_fl
                    _init_new_folders(fl)
            for fd in fl:
                for video in _scan_videos(fd):
                    if stop_event.is_set():
                        break
                    if not is_download_complete(video) or _has_fresh_pending_marker(video):
                        continue  # still downloading, or the per-download watcher owns it
                    try:
                        size = os.path.getsize(video)
                    except OSError:
                        continue
                    prev = sizes.get(video)
                    sizes[video] = size
                    if prev != size:
                        continue
                    v_dir = os.path.dirname(video)
                    state = _load_state(v_dir)
                    vstate = state["videos"].get(os.path.basename(video), {})
                    seen = set(vstate.get("seen", []))
                    local = find_local_subtitles(video, state)
                    new_subs = [it["path"] for it in local if _file_sig(it["source"]) not in seen and not it["source"].lower().endswith(".zip")]
                    new_zips = [it["source"] for it in local if it["source"].lower().endswith(".zip") and _file_sig(it["source"]) not in seen]
                    todo = new_subs + sorted(set(new_zips))
                    is_old = os.path.normcase(video) in baseline
                    if todo:
                        status["last_action"] = f"{time.strftime('%H:%M:%S')} sync {os.path.basename(video)}"
                        auto_process(video, todo, fetch_if_missing=False, mux=mux)
                    elif not vstate.get("auto_done") and not is_old:
                        status["last_action"] = f"{time.strftime('%H:%M:%S')} auto {os.path.basename(video)}"
                        auto_process(video, None, fetch_if_missing=fetch_if_missing, mux=mux)
                        st2 = _load_state(v_dir)
                        st2["videos"].setdefault(os.path.basename(video), {})["auto_done"] = True
                        _save_state(v_dir, st2)
        except KeyboardInterrupt:
            break
        except Exception as e:
            _say(f"⚠️ خطأ أثناء المراقبة: {e}")
        try:
            stop_event.wait(interval)
        except KeyboardInterrupt:
            break
    stop_event.set()
    _say("⏹️ تم إيقاف المراقب")
    return {"stopped": True}


def _startup_dir():
    return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def _pythonw_path():
    exe = sys.executable or "python"
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def install_autostart(folders=None, mux=False):
    """Starts the subtitle watcher hidden at every Windows sign-in (Startup folder .vbs), and starts it now."""
    if sys.platform != "win32":
        return {"error": True, "message": "التشغيل التلقائي مدعوم على ويندوز فقط"}
    script = os.path.abspath(__file__)
    args = ["watch-folder"] + (list(folders) if folders else []) + ["--background"] + (["--mux"] if mux else [])
    cmdline = subprocess.list2cmdline([_pythonw_path(), script] + args)
    vbs = os.path.join(_startup_dir(), AUTOSTART_NAME)
    os.makedirs(os.path.dirname(vbs), exist_ok=True)
    with open(vbs, "w", encoding="utf-16") as f:  # UTF-16 keeps Arabic/odd paths intact for WScript
        f.write('Set sh = CreateObject("WScript.Shell")\r\n')
        f.write('sh.Run "' + cmdline.replace('"', '""') + '", 0, False\r\n')
    running = _send_watch_command("status") is not None
    if not running:
        try:
            subprocess.Popen(["wscript.exe", vbs], creationflags=0x08000000, close_fds=True)
        except Exception:
            subprocess.Popen([_pythonw_path(), script] + args, creationflags=0x08000000 | 0x00000008, close_fds=True)
    time.sleep(3)
    st = _send_watch_command("status")
    return {
        "success": True,
        "startup_file": vbs,
        "running_now": bool(st),
        "folders": (st or {}).get("folders") or (folders or default_watch_folders()),
        "log_file": WATCH_LOG_PATH,
        "message": "✅ مراقب الترجمة يشتغل الحين في الخلفية ومع كل تشغيل للويندوز (بدون نافذة).",
    }


def uninstall_autostart():
    vbs = os.path.join(_startup_dir(), AUTOSTART_NAME)
    removed = False
    if os.path.exists(vbs):
        try:
            os.remove(vbs)
            removed = True
        except Exception:
            pass
    stopped = _send_watch_command("stop") is not None
    return {"success": True, "startup_file_removed": removed, "running_watcher_stopped": stopped,
            "message": "تم إلغاء التشغيل التلقائي وإيقاف المراقب." if (removed or stopped) else "لم يكن التشغيل التلقائي مفعلاً."}


def _run_drag_and_drop(paths, mux=False, fetch=True):
    """Handles files/folders dropped on the script (or a .bat shortcut): videos + subtitles in any order."""
    videos, subs, folders = [], [], []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isdir(p):
            folders.append(p)
        elif p.lower().endswith(VIDEO_EXTS):
            videos.append(p)
        elif p.lower().endswith(SUB_INPUT_EXTS):
            subs.append(p)
    for d in folders:
        videos.extend(_scan_videos(d, max_depth=2))
    if not videos and subs:
        # Only a subtitle was dropped: find its movie in the same folder
        d = os.path.dirname(subs[0])
        cands = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(VIDEO_EXTS)]
        cands.sort(key=lambda v: -_name_match_score(v, os.path.basename(subs[0])))
        if cands:
            videos = [cands[0]]
    if not videos:
        _say("ما لقيت ملف فلم. اسحب الفلم (ومعه الترجمة لو عندك) على السكربت.")
        return []
    out = []
    for v in videos:
        if len(videos) == 1:
            use = subs or None
        else:
            use = [s for s in subs if _name_match_score(v, os.path.basename(s)) >= 0.45] or None
        out.append(auto_process(v, use, fetch_if_missing=fetch, mux=mux))
    return out


if __name__ == "__main__":
    KNOWN_ACTIONS = {"auto", "watch-folder", "install-autostart", "uninstall-autostart", "watch-status", "watch-stop", "search", "smart-fetch", "check-embedded", "compare", "shift",
                     "sync", "sync-all", "watch-and-sync", "mux"}
    argv = sys.argv[1:]
    flags = {a.lower() for a in argv if a.startswith("--")}
    args = [a for a in argv if not a.startswith("--")]
    want_mux = "--mux" in flags
    want_fetch = "--no-fetch" not in flags
    want_json = "--json" in flags


    if not args:
        print("الاستخدام الأسهل:")
        print("  اسحب الفلم (ومعه ملف الترجمة لو عندك) على السكربت أو على SubSync-Drop.bat")
        print("")
        print("  python subtitle_manager.py auto <video> [sub1 sub2 ...] [--mux] [--no-fetch] [--json]")
        print("  python subtitle_manager.py watch-folder [folder ...] [--mux] [--no-fetch] [--interval=15]   (no folder = all TorrentX folders)")
        print("  python subtitle_manager.py install-autostart [folder ...] [--mux]   |   uninstall-autostart   |   watch-status   |   watch-stop")
        print("")
        print("أوامر متقدمة:")
        print("  search <query> [imdb_id] [lang] [release_type]")
        print("  smart-fetch <query> [imdb_id] [out_dir] [video_filename] [release_type]")
        print("  check-embedded <video_path_or_url>")
        print("  compare <video_path> <subtitle_path> [--fix]")
        print("  sync <video_path> <subtitle_path> [out_path]")
        print("  shift <subtitle_path> <seconds> [out_path]")
        print("  sync-all <video_path> <sub1|sub2|...>")
        print("  watch-and-sync <video_path> <manifest_json_or_subs>")
        print("  mux <video_path> <subtitle_path> [out_path]")
        sys.exit(1)

    action = args[0].lower()

    # Drag & drop: the first argument is a real file/folder instead of a command
    if action not in KNOWN_ACTIONS and os.path.exists(args[0]):
        _run_drag_and_drop(args, mux=want_mux, fetch=want_fetch)
        if sys.platform == "win32":
            try:
                input("\nاضغط Enter للإغلاق...")
            except Exception:
                pass
        sys.exit(0)

    if action == "auto" and len(args) >= 2:
        res = auto_process(args[1], args[2:] or None, fetch_if_missing=want_fetch, mux=want_mux)
        if want_json:
            print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
        elif not res.get("success"):
            print(res.get("message"))
        sys.exit(0 if res.get("success") else 2)

    elif action == "watch-folder":
        interval = 15
        for f in flags:
            if f.startswith("--interval="):
                try:
                    interval = max(5, int(f.split("=", 1)[1]))
                except ValueError:
                    pass
        watch_folder(args[1:] or None, interval=interval, fetch_if_missing=want_fetch, mux=want_mux,
                     background="--background" in flags)

    elif action == "install-autostart":
        print(json.dumps(install_autostart(args[1:] or None, mux=want_mux), indent=2, ensure_ascii=False, default=str))

    elif action == "uninstall-autostart":
        print(json.dumps(uninstall_autostart(), indent=2, ensure_ascii=False, default=str))

    elif action == "watch-status":
        st = _send_watch_command("status")
        print(json.dumps(st or {"running": False, "message": "المراقب غير شغال"}, indent=2, ensure_ascii=False, default=str))

    elif action == "watch-stop":
        print(json.dumps(_send_watch_command("stop") or {"running": False}, indent=2, ensure_ascii=False))

    elif action == "search" and len(args) >= 2:
        q = args[1]
        imdb = args[2] if len(args) > 2 and args[2] != "none" else None
        lng = args[3] if len(args) > 3 else "ar"
        rel = args[4] if len(args) > 4 else None
        print(json.dumps(search_all_subtitles(q, imdb_id=imdb, lang=lng, release_type=rel), indent=2, ensure_ascii=False, default=str))

    elif action == "smart-fetch" and len(args) >= 2:
        q = args[1]
        imdb = args[2] if len(args) > 2 and args[2] != "none" else None
        out_d = args[3] if len(args) > 3 and args[3] != "none" else None
        v_fn = args[4] if len(args) > 4 and args[4] != "none" else None
        rel = args[5] if len(args) > 5 and args[5] != "none" else None
        print(json.dumps(smart_fetch_subtitles(q, imdb_id=imdb, output_dir=out_d, video_filename=v_fn, release_type=rel), indent=2, ensure_ascii=False, default=str))

    elif action == "check-embedded" and len(args) >= 2:
        print(json.dumps(check_embedded_arabic_sub(args[1]), indent=2, ensure_ascii=False, default=str))

    elif action == "compare" and len(args) >= 3:
        fix = "--fix" in flags or (len(args) > 3 and args[3] in ["-f", "true", "fix"])
        print(json.dumps(compare_embedded_vs_external_sub(args[1], args[2], auto_fix=fix), indent=2, ensure_ascii=False, default=str))

    elif action == "shift" and len(args) >= 3:
        outp = args[3] if len(args) > 3 else None
        print(json.dumps(shift_subtitle_timestamps(args[1], float(args[2]), outp), indent=2, ensure_ascii=False, default=str))

    elif action == "sync" and len(args) >= 3:
        outp = args[3] if len(args) > 3 else None
        print(json.dumps(sync_subtitle_with_alass(args[1], args[2], outp), indent=2, ensure_ascii=False, default=str))

    elif action == "sync-all" and len(args) >= 3:
        subs = [s.strip() for s in args[2].split("|") if s.strip()]
        print(json.dumps(sync_all_and_mux(args[1], subs, mux_into_mkv=True), indent=2, ensure_ascii=False, default=str))

    elif action == "watch-and-sync" and len(args) >= 3:
        print(json.dumps(watch_and_sync_video(args[1], args[2]), indent=2, ensure_ascii=False, default=str))

    elif action == "mux" and len(args) >= 3:
        outp = args[3] if len(args) > 3 else None
        print(json.dumps(mux_subtitle_into_video(args[1], args[2], outp), indent=2, ensure_ascii=False, default=str))

    else:
        print(f"أمر غير معروف أو ناقص: {' '.join(argv)}")
        sys.exit(1)
