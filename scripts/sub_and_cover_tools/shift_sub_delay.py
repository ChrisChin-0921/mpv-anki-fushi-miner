#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
shift_sub_delay.py
用于直接对字幕文件（ASS/SSA/SRT/VTT）的时间轴进行平移偏移（支持正负秒数微调）。
具备：
1. 原文件自动安全备份（.bak，仅保留一份原始备份）
2. 多编码自动检测与无损保存（UTF-8, UTF-8-SIG, GB18030, Shift-JIS）
3. 原子写入机制（写临时文件再替换），防止文件损坏
4. 毫秒级时间轴加减，自动拦截负时间戳并规整为 00:00:00.00
"""

import sys
import os
import re
import shutil
import json

def parse_time_srt(ts_str):
    # 00:01:23,456 or 00:01:23.456
    m = re.match(r"^(\d+):(\d{2}):(\d{2})[,.](\d{3})$", ts_str.strip())
    if not m:
        return None
    h, m_, s, ms = map(int, m.groups())
    return h * 3600 + m_ * 60 + s + ms / 1000.0

def format_time_srt(total_sec, sep=','):
    if total_sec < 0:
        total_sec = 0.0
    h = int(total_sec // 3600)
    rem = total_sec % 3600
    m = int(rem // 60)
    s = int(rem % 60)
    ms = int(round((rem - int(rem)) * 1000))
    if ms >= 1000:
        ms -= 1000
        s += 1
    if s >= 60:
        s -= 60
        m += 1
    if m >= 60:
        m -= 60
        h += 1
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"

def parse_time_vtt(ts_str):
    # 00:01:23.456 or 01:23.456
    ts_str = ts_str.strip()
    m = re.match(r"^(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})$", ts_str)
    if not m:
        return None
    h_str, m_str, s_str, ms_str = m.groups()
    h = int(h_str) if h_str else 0
    return h * 3600 + int(m_str) * 60 + int(s_str) + int(ms_str) / 1000.0

def format_time_vtt(total_sec, has_hour=True):
    if total_sec < 0:
        total_sec = 0.0
    h = int(total_sec // 3600)
    rem = total_sec % 3600
    m = int(rem // 60)
    s = int(rem % 60)
    ms = int(round((rem - int(rem)) * 1000))
    if ms >= 1000:
        ms -= 1000
        s += 1
    if s >= 60:
        s -= 60
        m += 1
    if m >= 60:
        m -= 60
        h += 1
    if has_hour or h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
    return f"{m:02d}:{s:02d}.{ms:03d}"

def parse_time_ass(ts_str):
    # 0:01:23.45 or 00:01:23.45
    m = re.match(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$", ts_str.strip())
    if not m:
        return None
    h, m_, s, cs = map(int, m.groups())
    return h * 3600 + m_ * 60 + s + cs / 100.0

def format_time_ass(total_sec):
    if total_sec < 0:
        total_sec = 0.0
    h = int(total_sec // 3600)
    rem = total_sec % 3600
    m = int(rem // 60)
    s = int(rem % 60)
    cs = int(round((rem - int(rem)) * 100))
    if cs >= 100:
        cs -= 100
        s += 1
    if s >= 60:
        s -= 60
        m += 1
    if m >= 60:
        m -= 60
        h += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

def detect_encoding(file_path):
    with open(file_path, "rb") as f:
        raw = f.read(4096)
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith(b"\xff\xfe"):
        return "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return "utf-16-be"
    for enc in ["utf-8", "gb18030", "shift_jis", "cp1252"]:
        try:
            with open(file_path, "r", encoding=enc) as f:
                f.read()
            return enc
        except (UnicodeDecodeError, LookupError):
            continue
    return "utf-8"

def shift_sub_file(file_path, delta_sec, create_backup=True):
    if not os.path.exists(file_path):
        return {"status": "error", "message": f"文件不存在: {file_path}"}

    ext = os.path.splitext(file_path)[1].lower()
    if ext not in [".ass", ".ssa", ".srt", ".vtt"]:
        return {"status": "error", "message": f"不支持的字幕格式: {ext}"}

    if abs(delta_sec) < 1e-4:
        return {"status": "ok", "message": "延迟为0，无需修改", "shifted_seconds": 0, "lines_affected": 0}

    # 1. 备份原文件 (若 .bak 不存在则创建，保留最初原始版本)
    bak_path = file_path + ".bak"
    if create_backup and not os.path.exists(bak_path):
        try:
            shutil.copy2(file_path, bak_path)
        except Exception as e:
            sys.stderr.write(f"备份失败: {e}\n")

    encoding = detect_encoding(file_path)
    with open(file_path, "r", encoding=encoding, errors="replace") as f:
        content = f.read()

    lines = content.splitlines(keepends=True)
    out_lines = []
    lines_affected = 0

    if ext in [".ass", ".ssa"]:
        # Dialogue: 0,0:01:23.45,0:01:25.78,Default,,0,0,0,,Text
        # 或 Comment: ...
        line_regex = re.compile(r"^((?:Dialogue|Comment):\s*[^,]*,)(\d+:\d{2}:\d{2}\.\d{2}),(\d+:\d{2}:\d{2}\.\d{2})(,.*)$")
        for line in lines:
            m = line_regex.match(line)
            if m:
                prefix, start_str, end_str, suffix = m.groups()
                t_start = parse_time_ass(start_str)
                t_end = parse_time_ass(end_str)
                if t_start is not None and t_end is not None:
                    new_start = format_time_ass(t_start + delta_sec)
                    new_end = format_time_ass(t_end + delta_sec)
                    out_lines.append(f"{prefix}{new_start},{new_end}{suffix}")
                    lines_affected += 1
                    continue
            out_lines.append(line)

    elif ext == ".srt":
        # 00:01:23,456 --> 00:01:25,789
        srt_time_re = re.compile(r"^(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})(.*)$")
        for line in lines:
            m = srt_time_re.match(line.strip())
            if m:
                start_str, end_str, extra = m.groups()
                sep = ',' if ',' in start_str else '.'
                t_start = parse_time_srt(start_str)
                t_end = parse_time_srt(end_str)
                if t_start is not None and t_end is not None:
                    new_start = format_time_srt(t_start + delta_sec, sep=sep)
                    new_end = format_time_srt(t_end + delta_sec, sep=sep)
                    ending = "\n" if line.endswith("\n") else ""
                    if line.endswith("\r\n"): ending = "\r\n"
                    out_lines.append(f"{new_start} --> {new_end}{extra}{ending}")
                    lines_affected += 1
                    continue
            out_lines.append(line)

    elif ext == ".vtt":
        # 00:01:23.456 --> 00:01:25.789
        vtt_time_re = re.compile(r"^((?:\d+:)?\d{2}:\d{2}\.\d{3})\s*-->\s*((?:\d+:)?\d{2}:\d{2}\.\d{3})(.*)$")
        for line in lines:
            m = vtt_time_re.match(line.strip())
            if m:
                start_str, end_str, extra = m.groups()
                has_h = bool(re.match(r"^\d+:", start_str))
                t_start = parse_time_vtt(start_str)
                t_end = parse_time_vtt(end_str)
                if t_start is not None and t_end is not None:
                    new_start = format_time_vtt(t_start + delta_sec, has_hour=has_h)
                    new_end = format_time_vtt(t_end + delta_sec, has_hour=has_h)
                    ending = "\n" if line.endswith("\n") else ""
                    if line.endswith("\r\n"): ending = "\r\n"
                    out_lines.append(f"{new_start} --> {new_end}{extra}{ending}")
                    lines_affected += 1
                    continue
            out_lines.append(line)

    # 原子写入
    tmp_path = file_path + ".tmp_shift"
    try:
        with open(tmp_path, "w", encoding=encoding, errors="replace") as f:
            f.writelines(out_lines)
        if os.path.exists(file_path):
            os.replace(tmp_path, file_path)
        else:
            shutil.move(tmp_path, file_path)
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        return {"status": "error", "message": f"写入失败: {e}"}

    return {
        "status": "ok",
        "file": file_path,
        "delta_seconds": delta_sec,
        "lines_affected": lines_affected,
        "encoding": encoding,
        "backup_created": not os.path.exists(bak_path)
    }

def main():
    if len(sys.argv) < 3:
        print("Usage: shift_sub_delay.py <sub_file_path> <delta_seconds>")
        sys.exit(1)

    file_path = sys.argv[1]
    try:
        delta_sec = float(sys.argv[2])
    except ValueError:
        print(json.dumps({"status": "error", "message": f"无效的秒数: {sys.argv[2]}"}, ensure_ascii=False))
        sys.exit(1)

    res = shift_sub_file(file_path, delta_sec)
    print(json.dumps(res, ensure_ascii=False))

if __name__ == "__main__":
    main()

