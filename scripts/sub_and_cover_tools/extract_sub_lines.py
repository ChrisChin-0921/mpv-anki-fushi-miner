# -*- coding: utf-8 -*-
"""
extract_sub_lines.py
Fast full-episode subtitle line extractor for mpv subtitle-lines.lua.

Supports:
1. External subtitle files (.ass/.ssa/.srt/.vtt) with full Windows UTF-8 CJK path
   support and automatic encoding detection (UTF-8 / UTF-16 / GB18030 / Shift-JIS / Big5).
2. Embedded text subtitle tracks in MKV/MP4/etc. via FFmpeg stream extraction,
   eliminating mpv's demuxer cache window limitation so the entire episode is browsable.

Writes a compact JSON list [{"start": float, "stop": float, "line": str}, ...] to an
ASCII-only cache file in %TEMP% and prints its path to stdout so Lua can read it safely.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
CACHE_VERSION = "v1"

BITMAP_CODECS = {
    "hdmv_pgs_subtitle",
    "pgssub",
    "dvd_subtitle",
    "dvdsub",
    "dvb_subtitle",
    "dvbsub",
    "xsub",
}


def find_ffmpeg() -> str:
    env_bin = os.environ.get("MPV_FFMPEG_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    local_bin = str(Path(__file__).resolve().parents[3] / "ffmpeg.exe")
    if os.path.isfile(local_bin):
        return local_bin
    return shutil.which("ffmpeg") or "ffmpeg"


def run_cmd_silent(cmd: list[str]) -> subprocess.CompletedProcess:
    kwargs = {
        "capture_output": True,
        "check": False,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kwargs["startupinfo"] = si
    return subprocess.run(cmd, **kwargs)


def decode_subtitle_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            return raw.decode("utf-16")
        except Exception:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except Exception:
            pass
    for enc in ("utf-8", "utf-16-le", "utf-16-be", "gb18030", "cp932", "big5", "latin-1"):
        try:
            text = raw.decode(enc)
            if "\x00" not in text:
                return text
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


_ASS_TAG_RE = re.compile(r"\{[^}]*\}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_NL_RE = re.compile(r"\\[Nnh]")
_ASS_TIME_RE = re.compile(r"(\d+):(\d+):(\d+)[.,](\d+)")
_SRT_RANGE_RE = re.compile(
    r"(?:(\d+):)?(\d+):(\d+)[.,](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[.,](\d+)"
)


def clean_line_text(text: str) -> str:
    if not text:
        return ""
    # Skip ASS vector drawing commands like {\p1}m 0 0 l 100 0...
    if re.search(r"\{\\[^}]*\\?p[1-9]", text):
        return ""
    text = _ASS_TAG_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _ASS_NL_RE.sub("\n", text)
    text = text.replace("\r", "")
    return text


def _parse_time_parts(h: str | None, m: str, s: str, frac: str) -> float:
    hh = int(h) if h else 0
    mm = int(m)
    ss = int(s)
    frac = frac.strip()
    if len(frac) == 1:
        fval = int(frac) / 10.0
    elif len(frac) == 2:
        fval = int(frac) / 100.0
    else:
        fval = int(frac[:3]) / 1000.0
    return round(hh * 3600 + mm * 60 + ss + fval, 3)


def parse_ass(content: str) -> list[dict]:
    subs: list[dict] = []
    in_events = False
    start_idx, end_idx, text_idx = 1, 2, 9

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("[events]"):
            in_events = True
            continue
        if line.startswith("[") and line.endswith("]"):
            in_events = False
            continue
        if not in_events:
            continue

        if low.startswith("format:"):
            fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
            for idx, fn in enumerate(fields):
                if fn == "start":
                    start_idx = idx
                elif fn == "end":
                    end_idx = idx
                elif fn == "text":
                    text_idx = idx
            continue

        if low.startswith("dialogue:"):
            body = line.split(":", 1)[1]
            parts = body.split(",", text_idx)
            if len(parts) <= text_idx:
                continue
            m_start = _ASS_TIME_RE.search(parts[start_idx])
            m_end = _ASS_TIME_RE.search(parts[end_idx])
            if not m_start or not m_end:
                continue
            st = _parse_time_parts(m_start.group(1), m_start.group(2), m_start.group(3), m_start.group(4))
            et = _parse_time_parts(m_end.group(1), m_end.group(2), m_end.group(3), m_end.group(4))
            cleaned = clean_line_text(parts[text_idx])
            for sub_l in cleaned.split("\n"):
                cl = sub_l.strip()
                if cl:
                    subs.append({"start": st, "stop": et, "line": cl})
    return subs


def parse_srt_or_vtt(content: str) -> list[dict]:
    subs: list[dict] = []
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", normalized)
    for block in blocks:
        lines = block.split("\n")
        time_idx = -1
        st = et = 0.0
        for idx, l in enumerate(lines):
            m = _SRT_RANGE_RE.search(l)
            if m:
                st = _parse_time_parts(m.group(1), m.group(2), m.group(3), m.group(4))
                et = _parse_time_parts(m.group(5), m.group(6), m.group(7), m.group(8))
                time_idx = idx
                break
        if time_idx < 0:
            continue
        for l in lines[time_idx + 1:]:
            cleaned = clean_line_text(l)
            for sub_l in cleaned.split("\n"):
                cl = sub_l.strip()
                if cl:
                    subs.append({"start": st, "stop": et, "line": cl})
    return subs


def parse_subtitle_content(content: str, fmt_hint: str = "") -> list[dict]:
    hint = (fmt_hint or "").lower().lstrip(".")
    if hint in ("ass", "ssa") or ("[events]" in content.lower() and "dialogue:" in content.lower()):
        subs = parse_ass(content)
    else:
        subs = parse_srt_or_vtt(content)

    # Sort chronologically and collapse consecutive identical (start, stop, line) duplicates
    subs.sort(key=lambda x: (x["start"], x["stop"]))
    deduped: list[dict] = []
    last_key = None
    for item in subs:
        key = (item["start"], item["stop"], item["line"])
        if key != last_key:
            deduped.append(item)
            last_key = key
    return deduped


def extract_embedded_subtitle(video_path: str, ff_index: int | None, sub_index: int | None, codec: str) -> list[dict]:
    codec_low = (codec or "").lower()
    if codec_low in BITMAP_CODECS:
        return []

    ffmpeg = find_ffmpeg()
    map_spec = f"0:{ff_index}" if ff_index is not None else f"0:s:{max(0, (sub_index or 1) - 1)}"
    if codec_low in ("ass", "ssa"):
        out_fmt = "ass"
        codec_args = ["-c:s", "copy"]
    else:
        out_fmt = "srt"
        codec_args = ["-c:s", "srt"]

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-i", video_path,
        "-vn", "-an", "-dn",
        "-map", map_spec,
        *codec_args,
        "-f", out_fmt,
        "-",
    ]
    res = run_cmd_silent(cmd)
    if res.returncode != 0 or not res.stdout:
        # Fallback: ask ffmpeg to transcode subtitle to srt
        cmd_fb = [
            ffmpeg,
            "-hide_banner",
            "-loglevel", "error",
            "-i", video_path,
            "-vn", "-an", "-dn",
            "-map", map_spec,
            "-f", "srt",
            "-",
        ]
        res = run_cmd_silent(cmd_fb)
        out_fmt = "srt"
        if res.returncode != 0 or not res.stdout:
            return []

    content = decode_subtitle_bytes(res.stdout)
    return parse_subtitle_content(content, out_fmt)


def get_cache_file_path(cache_key: str) -> Path:
    digest = hashlib.sha1(cache_key.encode("utf-8", errors="ignore")).hexdigest()[:24]
    return Path(tempfile.gettempdir()) / f"mpv_sublines_{digest}.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract full subtitle lines into an ASCII temp JSON cache.")
    parser.add_argument("--ext", help="External subtitle file path")
    parser.add_argument("--video", help="Video file path (for embedded subtitle extraction)")
    parser.add_argument("--ff-index", type=int, default=None, help="FFmpeg stream index (0:<ff-index>)")
    parser.add_argument("--sub-index", type=int, default=None, help="1-based mpv subtitle track id fallback")
    parser.add_argument("--codec", default="", help="Subtitle codec name from mpv track-list")
    args = parser.parse_args()

    target_file = args.ext or args.video
    if not target_file or not os.path.isfile(target_file):
        return 1

    st = os.stat(target_file)
    mode = "ext" if args.ext else f"emb:{args.ff_index}:{args.sub_index}:{args.codec}"
    cache_key = f"{CACHE_VERSION}|{mode}|{os.path.abspath(target_file)}|{st.st_size}|{st.st_mtime_ns}"
    cache_path = get_cache_file_path(cache_key)

    if cache_path.is_file() and cache_path.stat().st_size > 2:
        print(str(cache_path))
        return 0

    if args.ext:
        raw = Path(args.ext).read_bytes()
        content = decode_subtitle_bytes(raw)
        subs = parse_subtitle_content(content, Path(args.ext).suffix)
    else:
        subs = extract_embedded_subtitle(args.video, args.ff_index, args.sub_index, args.codec)

    if not subs:
        return 2

    tmp_path = cache_path.with_suffix(f".{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(subs, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp_path, cache_path)
    print(str(cache_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
