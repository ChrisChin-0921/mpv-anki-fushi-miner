# -*- coding: utf-8 -*-
r"""
fushi_miner.py
MPV 与 Fushi (https://fushi.moe/) 日语沉浸式学习后台静默制卡与挑词引擎 (动态片段 + 同句共享 + 查词联动 + 预览跳转版)

核心特性:
1. 接收 MPV 传入的日语字幕原句、视频路径、起止时间轴 (sub_start / sub_end / time_pos) 及标题；
   若未传入完整时间轴，自动在配置的媒体目录中定位视频文件并从内封字幕轨反查精确起止时间轴。
   注：Fushi 端无法直接注入音视频片段，本引擎仅借助 Fushi 词典/分词/本地发音库辅助，完整音画片段均注入 Anki 端。
2. 制卡同步触发 Fushi 查词:
   每次制卡时自动调用 `fushi_cli --no-launch lookup <word>` 在 Fushi 中同步完成一次查词记录与面板更新。
3. 单词读音自动补齐 (ExpressionAudio):
   可选联动 Fushi 本地音频库 (<fushi_support_dir>/local_audio_*.db, NHK16/新明解8/Forvo)，
   提取真人发音 MP3 并通过 AnkiConnect 写入 ExpressionAudio 字段。
4. 原句动态视频片段与配音自动补齐 + 同句多卡单一片段共享 (SentenceAudio & Picture):
   调用 FFmpeg 截取当句台词时间轴的动态 WebP 视频片段 (libwebp_anim 循环播放) 与原声音频切片 (MP3 64k + loudnorm)；
   基于「视频文件名 + 规范化台词文本」生成唯一确定性哈希，同一句话制出的多张卡片 100% 共享同一个动态片段与音频文件，绝不重复编码或冗余存储。
5. 智能缓存与孤儿媒体清理:
   自动清理 %TEMP% 下的临时切片与过期弹幕缓存；在替换卡片旧媒体时自动检测并删除 Anki 媒体库中无引用的旧图片/旧片段。
6. 制卡完成自动跳转 Anki 预览界面:
   后台制卡与媒体回填完成后，自动通过 AnkiConnect `guiBrowse` 定位并选中新卡片，并将 Anki 浏览/预览窗口切换至前台，方便第一时间查看卡片效果。
"""

import sys
import os
import re
import glob
import time
import json
import base64
import ctypes
from ctypes import wintypes
import sqlite3
import hashlib
import shutil
import tempfile
import socket
import subprocess
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

def _load_bridge_conf() -> dict:
    cfg = {}
    conf_p = Path(__file__).resolve().parents[2] / "script-opts" / "fushi_bridge.conf"
    if conf_p.is_file():
        for raw in conf_p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip()
    return cfg


_BRIDGE_CFG = _load_bridge_conf()


def _pick_first_existing(candidates: list[str], fallback: str = "") -> str:
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return fallback


_FUSHI_SUPPORT_DIR = (
    _BRIDGE_CFG.get("fushi_support_dir")
    or os.environ.get("FUSHI_SUPPORT_DIR")
    or next(
        (d for d in [
            os.path.expandvars(r"%LOCALAPPDATA%\Fushi\support"),
            os.path.expandvars(r"%APPDATA%\Fushi\support"),
        ] if os.path.isdir(d)),
        "",
    )
)

FUSHI_CLI = _pick_first_existing([
    _BRIDGE_CFG.get("fushi_cli", ""),
    os.environ.get("FUSHI_CLI", ""),
    os.path.expandvars(r"%LOCALAPPDATA%\Fushi\fushi_cli.exe"),
    shutil.which("fushi_cli") or "",
], fallback="fushi_cli")

FUSHI_EXE = _pick_first_existing([
    _BRIDGE_CFG.get("fushi_exe", ""),
    os.environ.get("FUSHI_EXE", ""),
    os.path.expandvars(r"%LOCALAPPDATA%\Fushi\fushi.exe"),
    shutil.which("fushi") or "",
], fallback="fushi")

FUSHI_DB_PATH = os.path.join(_FUSHI_SUPPORT_DIR, "fushi.db") if _FUSHI_SUPPORT_DIR else ""
ANKI_EXE_CANDIDATES = [
    p for p in [
        _BRIDGE_CFG.get("anki_exe", ""),
        os.environ.get("ANKI_EXE", ""),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Anki\anki.exe"),
        r"C:\Program Files\Anki\anki.exe",
        shutil.which("anki") or "",
    ] if p
]
ANKICONNECT_URL = _BRIDGE_CFG.get("ankiconnect_url") or os.environ.get("ANKICONNECT_URL") or "http://127.0.0.1:8765"
_FIRST_ROOT = (_BRIDGE_CFG.get("allowed_roots", "").split(",")[0].strip() if _BRIDGE_CFG.get("allowed_roots") else "")
ANIME_ROOT = Path(_FIRST_ROOT) if _FIRST_ROOT else Path.home()
LOCAL_AUDIO_DB_PATTERN = os.path.join(_FUSHI_SUPPORT_DIR, "local_audio_*.db") if _FUSHI_SUPPORT_DIR else ""
CONFIG_TARGET_DECK = _BRIDGE_CFG.get("target_deck") or "Lapis"
CONFIG_EGGROLLS_MODEL = _BRIDGE_CFG.get("eggrolls_model") or "eggrolls-JLPT10k-v3.5"
CONFIG_FALLBACK_DECK = _BRIDGE_CFG.get("fallback_deck") or f"{CONFIG_EGGROLLS_MODEL}::0-沉浸扩充"

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
SW_HIDE = 0
SW_SHOWMINNOACTIVE = 7


def spawn_detached_background_app(cmd: list[str], cwd: str | None = None) -> bool:
    """
    以「完全脱离 MPV 进程生命周期 + 后台最小化不激活」方式启动常驻外部应用 (Anki / Fushi):
    1. 使用 CREATE_BREAKAWAY_FROM_JOB 脱离 MPV 的 Windows Job Object，确保结束观看关闭 MPV 时绝不自动关闭 Anki / Fushi；
    2. 使用 SW_SHOWMINNOACTIVE (7) 强制后台最小化无焦点启动，绝不抢占 MPV 全屏。
    """
    if os.name != "nt":
        subprocess.Popen(cmd, cwd=cwd, close_fds=True)
        return True

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = SW_SHOWMINNOACTIVE

    for flags in (
        DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
        DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
    ):
        try:
            subprocess.Popen(
                cmd,
                cwd=cwd,
                startupinfo=si,
                creationflags=flags,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True
            )
            return True
        except OSError:
            continue
    return False


def find_app_window_hwnds(keywords: tuple[str, ...]) -> list[int]:
    """枚举当前可见的指定外部应用 (Anki / Fushi) 顶层窗口句柄"""
    if os.name != "nt":
        return []
    found = []
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p)

        def cb(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.lower()
            if "mpv" not in title and any(k in title for k in keywords):
                found.append(hwnd)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        pass
    return found


def keep_app_minimized_and_guard_mpv(mpv_hwnd: int | None, keywords: tuple[str, ...]):
    """在后台拉起 Anki / Fushi 期间持续压制其新建窗口为最小化无焦点态，并立刻将前台焦点锁死在 MPV 全屏窗口上"""
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        app_hwnds = find_app_window_hwnds(keywords)
        for ah in app_hwnds:
            if ah and ah != mpv_hwnd and not user32.IsIconic(ah):
                user32.ShowWindow(ah, SW_SHOWMINNOACTIVE)
        if mpv_hwnd:
            restore_mpv_foreground(mpv_hwnd, bg_hwnds=app_hwnds)
    except Exception:
        pass


def get_silent_kwargs() -> dict:
    """确保在 Windows 上调起任何子进程时绝不产生任何控制台黑框 (CREATE_NO_WINDOW + SW_HIDE)"""
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = SW_HIDE
        return {
            "startupinfo": si,
            "creationflags": CREATE_NO_WINDOW
        }
    return {}


def get_fushi_db_path() -> str | None:
    """定位 Fushi 的核心 SQLite 数据库"""
    if os.path.isfile(FUSHI_DB_PATH):
        return FUSHI_DB_PATH
    for c in [
        os.path.expandvars(r"%LOCALAPPDATA%\Fushi\support\fushi.db"),
        os.path.expandvars(r"%APPDATA%\Fushi\support\fushi.db"),
    ]:
        if os.path.isfile(c):
            return c
    return None


def record_fushi_search_history(term: str, result_dict: dict | None = None) -> bool:
    """
    将查词记录安全写入 Fushi 本地数据库，在 Fushi 界面中保留搜词历史，且 100% 零弹窗、零焦点抢夺。
    """
    if not term:
        return False
    db_path = get_fushi_db_path()
    if not db_path:
        return False
    try:
        conn = sqlite3.connect(db_path, timeout=3.0)
        cur = conn.cursor()

        history_key = "dictionary_media_type"
        unique_key = f"{history_key}/{term}"
        cur.execute("DELETE FROM search_history_items WHERE unique_key = ?", (unique_key,))
        cur.execute(
            "INSERT INTO search_history_items (history_key, search_term, unique_key) VALUES (?, ?, ?)",
            (history_key, term, unique_key)
        )

        if result_dict:
            res_str = json.dumps(result_dict, ensure_ascii=False)
            cur.execute("SELECT count(*), max(position) FROM dictionary_history;")
            cnt, max_pos = cur.fetchone()
            new_pos = (max_pos + 1) if (max_pos is not None) else 0
            cur.execute(
                "INSERT INTO dictionary_history (position, result_json) VALUES (?, ?)",
                (new_pos, res_str)
            )
            if cnt and cnt >= 20:
                cur.execute(
                    "DELETE FROM dictionary_history WHERE id IN (SELECT id FROM dictionary_history ORDER BY id ASC LIMIT ?)",
                    (cnt - 19,)
                )

        conn.commit()
        conn.close()
        return True
    except Exception:
        return False

# 已安装的专门语法/句型辞典集合（用于在挑词面板中识别并标注 [文法]）
GRAMMAR_DICTS = {
    "日本語文型辞典",
    "[画像付き] 絵でわかる日本語",
    "どんなときどう使う 日本語表現文型辞典",
    "日本語文法辞典(全集)",
    "毎日のんびり日本語教師",
    "JLPT文法解説まとめ",
    "Bee's Ultimate Grammar Dictionary",
    "Bee's Ultimate Grammar Dictionary (English)",
    "絵でわかる慣用句 [2024-06-30]",
    "ことわざ・慣用句の百科事典",
}


def find_binary(name: str, fallback_paths: list[str]) -> str:
    for p in fallback_paths:
        if os.path.isfile(p):
            return p
    w = shutil.which(name)
    return w if w else name


FFMPEG_BIN = find_binary("ffmpeg", [
    p for p in [
        _BRIDGE_CFG.get("ffmpeg_bin", ""),
        os.environ.get("MPV_FFMPEG_BIN", ""),
        str(Path(__file__).resolve().parents[3] / "ffmpeg.exe"),
    ] if p
])

# 常见日语单字助词、助动词与高频代词过滤表（避免将纯单字功能词制成独立卡片）
EXCLUDE_WORDS = {
    "は", "が", "を", "に", "へ", "で", "と", "から", "まで", "より",
    "ね", "よ", "か", "の", "だ", "な", "ぞ", "ぜ", "さ", "わ", "て",
    "た", "も", "し", "や", "ば", "ろ", "れ", "ん", "てる", "ちゃう",
    "これ", "それ", "あれ", "どれ", "ここ", "そこ", "あそこ", "どこ",
    "私", "僕", "俺", "君", "あなた", "彼", "彼女", "何", "そう", "どう",
    "いる", "ある", "する", "なる", "くる", "いく", "みる", "いう", "れる", "られる",
    "ない", "ます", "です", "たい", "らしい", "よう", "こと", "もの", "ため", "とき"
}

_FUSHI_RUNNING_CACHED = None
_ANKI_RUNNING_CACHED = None


def get_mpv_hwnd() -> int | None:
    """获取当前正在播放的 MPV (mpvnet.exe / mpv.exe) 顶层窗口句柄，用于守护播放器焦点不被后台弹窗打断"""
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p)
        user32.EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_void_p]
        user32.EnumWindows.restype = wintypes.BOOL

        fg = user32.GetForegroundWindow()
        mpv_hwnds = []

        def cb(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.lower()
            if "mpv" in title:
                mpv_hwnds.append(hwnd)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        if fg and fg in mpv_hwnds:
            return fg
        if mpv_hwnds:
            return mpv_hwnds[0]
        return fg if fg else None
    except Exception:
        return None


def restore_mpv_foreground(mpv_hwnd: int | None, bg_hwnds: list[int] | None = None):
    """
    将后台弹出的窗口 (如 Anki 预览/浏览窗、Fushi 查词窗) 静默置于 MPV 窗口下一层 (Z-order)，
    并确保 MPV 始终保持前台焦点与置顶播放状态，绝不打断视频观看。
    """
    if os.name != "nt" or not mpv_hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        SW_SHOWNOACTIVATE = 4
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_NOACTIVATE = 0x0010
        HWND_TOP = ctypes.c_void_p(0)

        if bg_hwnds:
            for bh in bg_hwnds:
                if bh and bh != mpv_hwnd:
                    if user32.IsIconic(bh):
                        user32.ShowWindow(bh, SW_SHOWNOACTIVATE)
                    # 将后台窗口排在 MPV 窗口正后方，且不激活后台窗口
                    user32.SetWindowPos(
                        bh,
                        ctypes.c_void_p(mpv_hwnd),
                        0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                    )

        cur_fg = user32.GetForegroundWindow()
        if cur_fg != mpv_hwnd:
            fg_tid = user32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
            cur_tid = kernel32.GetCurrentThreadId()
            mpv_tid = user32.GetWindowThreadProcessId(mpv_hwnd, None)

            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, fg_tid, True)
            if mpv_tid and mpv_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, mpv_tid, True)

            user32.SetWindowPos(mpv_hwnd, HWND_TOP, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            user32.BringWindowToTop(mpv_hwnd)
            user32.SetForegroundWindow(mpv_hwnd)

            if mpv_tid and mpv_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, mpv_tid, False)
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def check_fushi_status(force_refresh: bool = False) -> bool:
    """检查 Fushi 客户端是否正在后台运行 (微秒级端口探针 + 内存缓存，避免短时高频进程拉起)"""
    global _FUSHI_RUNNING_CACHED
    if _FUSHI_RUNNING_CACHED is not None and not force_refresh:
        return _FUSHI_RUNNING_CACHED

    # 1. 微秒级本地端口探测 (利用 ctl\endpoint.json，耗时 < 1ms)
    endpoint_path = os.path.expandvars(r"%LOCALAPPDATA%\Fushi\ctl\endpoint.json")
    if os.path.isfile(endpoint_path):
        try:
            with open(endpoint_path, "r", encoding="utf-8") as f:
                ep_data = json.load(f)
            port = ep_data.get("port")
            if port:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.08)
                res = s.connect_ex(("127.0.0.1", int(port)))
                s.close()
                if res == 0:
                    _FUSHI_RUNNING_CACHED = True
                    return True
        except Exception:
            pass

    if not os.path.isfile(FUSHI_CLI):
        _FUSHI_RUNNING_CACHED = False
        return False
    try:
        res = subprocess.run(
            [FUSHI_CLI, "--no-launch", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=1.0,
            **get_silent_kwargs()
        )
        _FUSHI_RUNNING_CACHED = (res.returncode == 0)
    except Exception:
        _FUSHI_RUNNING_CACHED = False
    return _FUSHI_RUNNING_CACHED


def ensure_fushi_running(wait_seconds: float = 25.0, is_fast: bool = False) -> bool:
    """
    若用户尚未开启 Fushi，自动在后台静默开启 Fushi（最小化无焦点 + 脱离 MPV Job Object，关闭播放器不自动关闭 Fushi）。
    当 is_fast=True 且已就绪时，直接跳过冷启动与多余探查。
    """
    global _FUSHI_RUNNING_CACHED
    if is_fast and _FUSHI_RUNNING_CACHED:
        return True
    if check_fushi_status(force_refresh=False):
        return True

    mpv_hwnd = get_mpv_hwnd()
    try:
        if os.path.isfile(FUSHI_EXE):
            if not spawn_detached_background_app([FUSHI_EXE], cwd=os.path.dirname(FUSHI_EXE)):
                return False
        elif os.path.isfile(FUSHI_CLI):
            if not spawn_detached_background_app([FUSHI_CLI, "start"], cwd=os.path.dirname(FUSHI_CLI)):
                return False
        else:
            return False
    except Exception:
        return False

    deadline = time.time() + wait_seconds
    ready = False
    while time.time() < deadline:
        time.sleep(0.15)
        keep_app_minimized_and_guard_mpv(mpv_hwnd, ("fushi",))
        if check_fushi_status(force_refresh=True):
            ready = True
            break

    keep_app_minimized_and_guard_mpv(mpv_hwnd, ("fushi",))
    return ready or check_fushi_status(force_refresh=True)


def query_fushi_dict_http(term: str) -> dict | None:
    """尝试通过本地 Fushi HTTP IPC 查询词典 (微秒级响应，0 进程拉起，0 弹窗)"""
    if not term:
        return None
    endpoint_path = os.path.expandvars(r"%LOCALAPPDATA%\Fushi\ctl\endpoint.json")
    if not os.path.isfile(endpoint_path):
        return None
    try:
        with open(endpoint_path, "r", encoding="utf-8") as f:
            ep_data = json.load(f)
        port = ep_data.get("port")
        token = ep_data.get("token")
        if not port or not token:
            return None
        import urllib.parse
        encoded_term = urllib.parse.quote(term)
        url = f"http://127.0.0.1:{port}/api/admin/dictionaries/search?term={encoded_term}&limit=1"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("headwordCount", 0) > 0 and data.get("entries"):
                    return data
    except Exception:
        pass
    return None


def query_fushi_dict(term: str) -> dict | None:
    """查询 Fushi 本地词典获取规范化词头、读音与有效释义"""
    if not term or not check_fushi_status():
        return None
    # 1. 优先微秒级 HTTP IPC 查询
    data = query_fushi_dict_http(term)
    if data:
        return data

    # 2. 回退通过 CLI 查询 (无黑框无弹窗)
    try:
        res = subprocess.run(
            [FUSHI_CLI, "--no-launch", "--json", "dict", "search", term, "-n", "1"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=1.5,
            **get_silent_kwargs()
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            if data.get("headwordCount", 0) > 0 and data.get("entries"):
                return data
    except Exception:
        pass
    return None


def trigger_fushi_lookup(query_text: str, is_fast: bool = False) -> bool:
    """
    在 Fushi 本地词典中后台静默执行一次查词并留存检索历史：
    1. 通过 HTTP IPC 或无窗口 CLI 获取结构化词典数据；
    2. 将检索记录安全写入 Fushi 的 search_history_items 与 dictionary_history，确保 Fushi 界面留存搜词记录；
    3. 全程 100% 零 GUI 弹窗、零控制台黑框、零焦点抢夺，绝不打断视频播放。
    """
    if not query_text or not ensure_fushi_running(is_fast=is_fast):
        return False
    try:
        dict_data = query_fushi_dict(query_text)
        record_fushi_search_history(query_text, dict_data)
        return True
    except Exception:
        return False
    except Exception:
        pass
    return None


def extract_brief_gloss(entries: list[dict]) -> tuple[str, bool]:
    """
    从 Fushi 词典 entries 中提取简明单行释义用于 MPV OSD 挑词面板显示，
    并判断该词条是否命中了语法/文型辞典。
    """
    if not entries:
        return "", False

    is_grammar = any(e.get("dictionary") in GRAMMAR_DICTS for e in entries)
    target_entry = entries[0]
    if is_grammar:
        for e in entries:
            if e.get("dictionary") in GRAMMAR_DICTS:
                target_entry = e
                break

    for key in ("meaning", "glossary", "definitions", "meanings", "sense", "summary", "text"):
        val = target_entry.get(key)
        if isinstance(val, str) and val.strip():
            clean = re.sub(r"<[^>]+>", " ", val)
            clean = re.sub(r"\s+", " ", clean).strip()
            prefix = "[文法] " if is_grammar else ""
            return (prefix + clean)[:50], is_grammar
        elif isinstance(val, list) and val:
            first = val[0]
            if isinstance(first, str):
                clean = re.sub(r"<[^>]+>", " ", first)
                clean = re.sub(r"\s+", " ", clean).strip()
                prefix = "[文法] " if is_grammar else ""
                return (prefix + clean)[:50], is_grammar
            elif isinstance(first, dict):
                for subk in ("text", "glossary", "meaning", "definition"):
                    if isinstance(first.get(subk), str):
                        clean = re.sub(r"<[^>]+>", " ", first[subk])
                        clean = re.sub(r"\s+", " ", clean).strip()
                        prefix = "[文法] " if is_grammar else ""
                        return (prefix + clean)[:50], is_grammar
    return ("[文法]" if is_grammar else ""), is_grammar


def clean_trailing_particles(cand: str) -> str:
    """去除词尾常见的格助词/终助词（如 彼女を -> 彼女）"""
    particles = ('を', 'は', 'が', 'に', 'へ', 'で', 'と', 'の', 'も', 'よ', 'ね', 'か', 'な', 'ぞ', 'ぜ', 'わ')
    for p in particles:
        if cand.endswith(p) and len(cand) > len(p):
            cand = cand[:-len(p)]
    return cand


def tokenize_sentence_candidates(sentence: str, max_candidates: int = 8) -> list[dict]:
    """从日语台词中提取详细的候选词条与文型列表（含词典还原词头、读音、原表层词与简明释义）"""
    if not sentence:
        return []

    clean_s = re.sub(r"\{[^\}]*\}", "", sentence)
    clean_s = re.sub(r"\\[Nnh]", " ", clean_s)
    clean_s = re.sub(r"[「」『』（）()【】\[\]\"'、。！？!?…—～\s]+", " ", clean_s).strip()

    raw_chunks = []

    # 1. 常见高频复合语法/文型模式优先捕获（如 ざるを得ない、に違いない、どころか、わけにはいかない 等）
    grammar_patterns = [
        r"ざるを得ない", r"に違いない", r"わけにはいかない", r"わけがない", r"わけではない",
        r"にもかかわらず", r"どころか", r"どころではない", r"に関して", r"について", r"にとって",
        r"につれて", r"にしたがって", r"に伴って", r"に対して", r"に比べ(?:て)?", r"に加えて",
        r"っぱなし", r"かねない", r"っこない", r"ならではの", r"てたまらない", r"てならない",
        r"ないことには", r"ないことはない", r"しかない", r"ほかない", r"せいで", r"おかげで",
        r"ばかりに", r"ものだから", r"くらいなら", r"としたら", r"とすれば", r"としても"
    ]
    for pat in grammar_patterns:
        for m in re.finditer(pat, clean_s):
            raw_chunks.append(m.group(0))

    # 2. 汉字 + 假名活用词或复合词
    for m in re.finditer(r"[\u4e00-\u9fff]+[\u3040-\u309f]{1,5}", clean_s):
        raw_chunks.append(m.group(0))

    # 3. 汉字词组 (2 个及以上汉字)
    for m in re.finditer(r"[\u4e00-\u9fff]{2,}", clean_s):
        raw_chunks.append(m.group(0))

    # 4. 片假名外来语 (2 个及以上片假名)
    for m in re.finditer(r"[\u30a0-\u30ffー]{2,}", clean_s):
        raw_chunks.append(clean_trailing_particles(m.group(0)))

    # 5. 单汉字训读名/副词
    for m in re.finditer(r"(?<![\u4e00-\u9fff])[\u4e00-\u9fff](?![\u4e00-\u9fff\u3040-\u309f])", clean_s):
        raw_chunks.append(m.group(0))

    # 6. 滑动窗口扫描补充纯平假名词汇/副词/文型
    if len(raw_chunks) < 5 and check_fushi_status():
        pos = 0
        s_len = len(clean_s)
        while pos < s_len:
            ch = clean_s[pos]
            if ch == " " or ch in EXCLUDE_WORDS:
                pos += 1
                continue
            sub = clean_s[pos:pos + 12].strip()
            dict_res = query_fushi_dict(sub)
            if dict_res and dict_res.get("bestLength", 0) >= 2:
                best_len = dict_res["bestLength"]
                raw_chunks.append(sub[:best_len])
                pos += max(1, best_len)
            else:
                pos += 1

    verified_items = []
    seen_words = set()

    for cand in raw_chunks:
        if not cand or cand in EXCLUDE_WORDS:
            continue
        dict_data = query_fushi_dict(cand)
        if not dict_data:
            trimmed = clean_trailing_particles(cand)
            if trimmed != cand and trimmed not in EXCLUDE_WORDS:
                dict_data = query_fushi_dict(trimmed)
                if dict_data:
                    cand = trimmed

        if dict_data and dict_data.get("entries"):
            entries = dict_data["entries"]
            entry = entries[0]
            canonical = entry.get("word") or entry.get("expression") or cand
            reading = entry.get("reading") or ""
            brief, is_grammar = extract_brief_gloss(entries)
            # 过滤单假名（如 つ、ん、さ 等非独立内容词）
            if len(canonical) == 1 and not re.match(r"^[\u4e00-\u9fff]$", canonical):
                continue
            if canonical not in EXCLUDE_WORDS and canonical not in seen_words:
                seen_words.add(canonical)
                verified_items.append({
                    "word": canonical,
                    "reading": reading,
                    "surface": cand,
                    "brief": brief,
                    "is_grammar": is_grammar
                })
        else:
            trimmed = clean_trailing_particles(cand)
            if len(trimmed) >= 2 and (re.search(r"[\u4e00-\u9fff]", trimmed) or re.search(r"[\u30a0-\u30ff]", trimmed)):
                if trimmed not in EXCLUDE_WORDS and trimmed not in seen_words:
                    seen_words.add(trimmed)
                    verified_items.append({
                        "word": trimmed,
                        "reading": "",
                        "surface": trimmed,
                        "brief": "",
                        "is_grammar": False
                    })

    deduped = []
    for item in verified_items:
        w = item["word"]
        redundant = False
        for other in verified_items:
            ow = other["word"]
            if w != ow and w.startswith(ow) and len(ow) >= 2 and abs(len(w) - len(ow)) <= 2:
                if w.endswith(("だ", "な", "の", "に", "と", "て", "た")):
                    redundant = True
                    break
        if not redundant:
            deduped.append(item)

    return deduped[:max_candidates]


def extract_identifiable_words(sentence: str) -> list[str]:
    """提取默认 F8 自动静默制卡的核心生词列表（上限 3 个）"""
    items = tokenize_sentence_candidates(sentence, max_candidates=6)
    return [it["word"] for it in items[:3]]


def ankiconnect_invoke(action: str, timeout: float = 4.0, **params):
    """调用本地 AnkiConnect 接口"""
    payload = json.dumps({"action": action, "version": 6, "params": params}).encode("utf-8")
    req = urllib.request.Request(
        ANKICONNECT_URL,
        data=payload,
        headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if data.get("error"):
            raise RuntimeError(data["error"])
        return data.get("result")


def ensure_anki_running(wait_seconds: float = 20.0, is_fast: bool = False) -> bool:
    r"""
    确保 Anki 客户端已启动且 AnkiConnect (127.0.0.1:8765) 可达；
    当 is_fast=True 且已就绪时，直接跳过冷启动与多余探查。
    """
    global _ANKI_RUNNING_CACHED
    if is_fast and _ANKI_RUNNING_CACHED:
        return True

    # 1. 验证 AnkiConnect HTTP RPC 接口真正可用（防止仅端口监听但插件异常）
    try:
        ver = ankiconnect_invoke("version", timeout=0.6)
        if ver:
            _ANKI_RUNNING_CACHED = True
            return True
    except Exception:
        pass

    anki_bin = find_binary("anki", ANKI_EXE_CANDIDATES)
    if not os.path.isfile(anki_bin):
        return False

    mpv_hwnd = get_mpv_hwnd()
    try:
        if not spawn_detached_background_app([anki_bin], cwd=os.path.dirname(anki_bin)):
            return False
    except Exception:
        return False

    deadline = time.time() + wait_seconds
    ready = False
    while time.time() < deadline:
        time.sleep(0.15)
        keep_app_minimized_and_guard_mpv(mpv_hwnd, ("anki",))
        try:
            if ankiconnect_invoke("version", timeout=0.5):
                ready = True
                _ANKI_RUNNING_CACHED = True
                break
        except Exception:
            continue

    keep_app_minimized_and_guard_mpv(mpv_hwnd, ("anki",))

    if ready:
        # 若此前因 Anki 未开导致 Fushi 存在 pending 队列，自动触发补发
        try:
            subprocess.run(
                [FUSHI_CLI, "--no-launch", "anki", "send"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=8.0,
                **get_silent_kwargs()
            )
        except Exception:
            pass
        keep_app_minimized_and_guard_mpv(mpv_hwnd, ("anki",))

    return ready


def format_timestamp(seconds: float) -> str:
    if seconds is None or seconds < 0:
        seconds = 0.0
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def parse_srt_time(ts: str) -> float:
    """解析 SRT/ASS 时间戳为秒数"""
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    return 0.0


def normalize_sentence_for_hash(sentence: str) -> str:
    """将台词文本规范化（去除 HTML/ASS 标签、振假名与一切标点空白），确保同一句话始终生成完全相同的哈希"""
    if not sentence:
        return ""
    clean = re.sub(r"<[^>]+>|\{[^\}]*\}|\[[^\]]*\]|\([ぁ-んァ-ヶー]+\)|（[ぁ-んァ-ヶー]+）", "", sentence)
    clean = re.sub(r"\\[Nnh]", "", clean)
    clean = re.sub(r"[^\w\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]", "", clean)
    return clean.strip()


def resolve_video_and_sub_timing(
    video_path: str,
    video_title: str,
    sentence: str,
    sub_start: float,
    sub_end: float,
    time_pos: float
) -> tuple[str, float, float, float]:
    r"""
    若未传入完整的 video_path 或 sub_start/sub_end，自动在配置的媒体目录中检索匹配的 MKV/MP4 文件，
    并通过 FFmpeg 提取内封日语字幕轨，根据台词文本反查精确的起止时间戳！
    """
    resolved_path = video_path
    if not resolved_path or not os.path.isfile(resolved_path):
        if video_title and ANIME_ROOT.exists():
            cand_name = os.path.basename(video_title)
            stem = os.path.splitext(cand_name)[0]
            all_videos = [
                f for f in ANIME_ROOT.rglob("*")
                if f.is_file() and f.suffix.lower() in (".mkv", ".mp4")
            ]
            # 1. 精确文件名或 stem 匹配
            for f in all_videos:
                if f.name == cand_name or f.stem == stem:
                    resolved_path = str(f)
                    break
            # 2. 若容器内 media-title 为原字幕组标题（如 [SubGroup] Example Title 02.mkv），按番名 + 集数模糊匹配规范化文件
            if not resolved_path:
                clean_stem = re.sub(r"\[[^\]]*\]|\([^\)]*\)", " ", stem).strip()
                ep_match = re.search(r"(?:S\d+E|EP?|第|\b)(\d{1,3})(?:话|集|\b)", clean_stem, re.IGNORECASE)
                ep_num = int(ep_match.group(1)) if ep_match else None
                title_core = re.sub(r"(?:S\d+E|EP?|第|\b)\d{1,3}(?:话|集|\b).*", "", clean_stem, flags=re.IGNORECASE).strip(" _-")
                for f in all_videos:
                    if title_core and (title_core in f.stem or title_core in f.parent.name):
                        if ep_num is not None:
                            f_ep = re.search(r"(?:S\d+E|EP?|_|\s)(\d{1,3})\b", f.stem, re.IGNORECASE)
                            if f_ep and int(f_ep.group(1)) == ep_num:
                                resolved_path = str(f)
                                break
                        else:
                            resolved_path = str(f)
                            break

    if not resolved_path or not os.path.isfile(resolved_path):
        return "", sub_start, sub_end, time_pos

    if sub_start >= 0 and sub_end > sub_start:
        if time_pos <= 0:
            time_pos = (sub_start + sub_end) * 0.5
        return resolved_path, sub_start, sub_end, time_pos

    # 从视频内封字幕流中反查当前句子的精确起止时间轴（带 %TEMP% 字幕缓存，同集二次查询 <5ms）
    if sentence:
        clean_target = normalize_sentence_for_hash(sentence)
        if len(clean_target) >= 2:
            vid_hash = hashlib.md5(resolved_path.encode("utf-8")).hexdigest()[:10]
            for s_idx in (0, 1):
                try:
                    cache_srt = os.path.join(tempfile.gettempdir(), f"mpv_fushi_subcache_{vid_hash}_{s_idx}.srt")
                    srt_content = ""
                    if os.path.isfile(cache_srt) and os.path.getsize(cache_srt) > 0:
                        with open(cache_srt, "r", encoding="utf-8", errors="replace") as cf:
                            srt_content = cf.read()
                    else:
                        res = subprocess.run(
                            [
                                FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                                "-i", resolved_path, "-map", f"0:s:{s_idx}", "-f", "srt", "-"
                            ],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=25.0,
                            **get_silent_kwargs()
                        )
                        if res.returncode == 0 and res.stdout:
                            srt_content = res.stdout
                            try:
                                with open(cache_srt, "w", encoding="utf-8") as cf:
                                    cf.write(srt_content)
                            except OSError:
                                pass

                    if srt_content:
                        blocks = re.split(r"\r?\n\r?\n", srt_content.strip())
                        for blk in blocks:
                            lines = [l.strip() for l in blk.splitlines() if l.strip()]
                            if len(lines) < 2:
                                continue
                            time_line = None
                            text_lines = []
                            for l in lines:
                                if "-->" in l:
                                    time_line = l
                                elif not l.isdigit():
                                    text_lines.append(l)
                            if not time_line or not text_lines:
                                continue
                            norm_txt = normalize_sentence_for_hash("".join(text_lines))
                            if clean_target in norm_txt or (len(norm_txt) >= 4 and norm_txt in clean_target):
                                t_parts = time_line.split("-->")
                                s_t = parse_srt_time(t_parts[0])
                                e_t = parse_srt_time(t_parts[1])
                                mid_t = (s_t + e_t) * 0.5
                                return resolved_path, s_t, e_t, mid_t
                except Exception:
                    continue

    return resolved_path, sub_start, sub_end, time_pos


def fetch_and_store_word_audio(word: str, reading: str = "") -> str:
    """
    从 Fushi 本地发音数据库 (local_audio_*.db, 含 nhk16 / shinmeikai8 / forvo / jpod)
    提取目标单词的真人发音 MP3 并通过 AnkiConnect storeMediaFile 存入 Anki，返回 [sound:xxx.mp3]
    """
    db_files = sorted(glob.glob(LOCAL_AUDIO_DB_PATTERN))
    if not db_files:
        return ""

    for db_p in db_files:
        if "english" in os.path.basename(db_p).lower():
            continue
        try:
            conn = sqlite3.connect(db_p)
            cur = conn.cursor()
            if reading:
                row = cur.execute(
                    """
                    SELECT a.file, a.data
                    FROM entries e
                    JOIN android a ON e.file = a.file AND e.source = a.source
                    WHERE e.expression = ? AND (e.reading = ? OR e.reading IS NULL OR e.reading = '')
                    ORDER BY CASE e.source
                        WHEN 'nhk16' THEN 0
                        WHEN 'shinmeikai8' THEN 1
                        WHEN 'forvo' THEN 2
                        ELSE 3
                    END
                    LIMIT 1
                    """,
                    (word, reading)
                ).fetchone()
            else:
                row = None

            if not row:
                row = cur.execute(
                    """
                    SELECT a.file, a.data
                    FROM entries e
                    JOIN android a ON e.file = a.file AND e.source = a.source
                    WHERE e.expression = ?
                    ORDER BY CASE e.source
                        WHEN 'nhk16' THEN 0
                        WHEN 'shinmeikai8' THEN 1
                        WHEN 'forvo' THEN 2
                        ELSE 3
                    END
                    LIMIT 1
                    """,
                    (word,)
                ).fetchone()
            conn.close()

            if row and row[1]:
                orig_fname, blob_bytes = row[0], row[1]
                ext = os.path.splitext(orig_fname)[1] or ".mp3"
                word_hash = hashlib.md5(f"{word}_{orig_fname}".encode("utf-8")).hexdigest()[:10]
                anki_fname = f"fushi_vocab_{word_hash}{ext}"
                try:
                    existing = ankiconnect_invoke("getMediaFilesNames", pattern=anki_fname, timeout=2.0) or []
                    if anki_fname not in existing:
                        b64_data = base64.b64encode(blob_bytes).decode("ascii")
                        ankiconnect_invoke("storeMediaFile", filename=anki_fname, data=b64_data, timeout=3.0)
                except Exception:
                    pass
                store_media_to_fushi_srs(anki_fname, blob_bytes)
                return f"[sound:{anki_fname}]"
        except Exception:
            continue

    return ""


def cleanup_temp_cache(max_age_seconds: int = 7200) -> int:
    """
    清理 %TEMP% 目录下的制卡临时音视频切片 (mpv_fushi_*) 以及过期的内封弹幕临时文件 (mpv_emb_danmaku_*)
    """
    removed = 0
    tmp_dir = tempfile.gettempdir()
    now = time.time()
    for pat in ("mpv_fushi_clip_*", "mpv_fushi_*.webp", "mpv_fushi_*.jpg", "mpv_fushi_*.mp3", "mpv_fushi_subcache_*.srt", "mpv_emb_danmaku_*.xml", "*.utf8_tmp_*"):
        for fpath in glob.glob(os.path.join(tmp_dir, pat)):
            try:
                is_transient_media = fpath.endswith((".webp", ".jpg", ".mp3")) and os.path.basename(fpath).startswith("mpv_fushi_")
                if is_transient_media or (now - os.path.getmtime(fpath) > max_age_seconds):
                    os.remove(fpath)
                    removed += 1
            except OSError:
                pass
    return removed


def cleanup_orphan_anki_media(candidate_files: list[str] | None = None) -> list[str]:
    """
    检查指定的媒体文件（或 Anki 中所有 mpv_fushi_* 媒体文件）是否仍被任何卡片引用；
    若没有任何卡片引用，则通过 AnkiConnect deleteMediaFile 将其彻底清理，释放媒体库空间。
    """
    deleted = []
    try:
        if candidate_files is None:
            candidate_files = ankiconnect_invoke("getMediaFilesNames", pattern="mpv_fushi_*") or []
        for fname in set(candidate_files):
            if not fname:
                continue
            ref_notes = ankiconnect_invoke("findNotes", query=f'"{fname}"') or []
            if not ref_notes:
                ankiconnect_invoke("deleteMediaFile", filename=fname)
                deleted.append(fname)
    except Exception:
        pass
    return deleted


def get_fushi_srs_media_dirs() -> list[str]:
    """定位 Fushi 内置 SRS 的媒体目录（srs_media/<profile_uid>/）"""
    dirs = []
    candidates = [
        os.path.join(_FUSHI_SUPPORT_DIR, "srs_media") if _FUSHI_SUPPORT_DIR else "",
        os.path.expandvars(r"%LOCALAPPDATA%\Fushi\support\srs_media"),
        os.path.expandvars(r"%APPDATA%\Fushi\support\srs_media"),
    ]
    for base in candidates:
        if os.path.isdir(base):
            try:
                subdirs = [
                    os.path.join(base, d)
                    for d in os.listdir(base)
                    if os.path.isdir(os.path.join(base, d))
                ]
                if subdirs:
                    dirs.extend(subdirs)
                else:
                    dirs.append(base)
            except OSError:
                pass
            break
    return dirs


def get_anki_media_dirs() -> list[str]:
    """定位本地 Anki 的 collection.media 目录，确保即使 AnkiConnect 暂不可用也能直接落盘媒体文件"""
    dirs = []
    anki2_root = os.path.expandvars(r"%APPDATA%\Anki2")
    if os.path.isdir(anki2_root):
        try:
            for d in os.listdir(anki2_root):
                m_dir = os.path.join(anki2_root, d, "collection.media")
                if os.path.isdir(m_dir):
                    dirs.append(m_dir)
        except OSError:
            pass
    return dirs


def store_media_to_fushi_srs(filename: str, raw_bytes: bytes) -> bool:
    """将制卡生成的媒体文件（动态 WebP / MP3）同步写入 Fushi srs_media 与本地 Anki collection.media 目录"""
    if not filename or not raw_bytes:
        return False
    saved = False
    for mdir in (get_fushi_srs_media_dirs() + get_anki_media_dirs()):
        dst = os.path.join(mdir, filename)
        try:
            if not os.path.isfile(dst) or os.path.getsize(dst) != len(raw_bytes):
                with open(dst, "wb") as f:
                    f.write(raw_bytes)
            saved = True
        except OSError:
            continue
    return saved


def normalize_video_source_info(
    video_path: str = "",
    video_title: str = "",
    ts_str: str = "",
    raw_misc: str = ""
) -> tuple[str, str, list[str]]:
    """
    统一构造规范化来源信息:
    1. 若视频文件名为纯集数 (如 01.mkv / 第02集.mkv / EP01.mkv)，自动向上提取所属番剧文件夹名并拼接为 '<剧名>_<集数>'；
    2. 返回 (clean_episode_title, misc_with_ts, tags_to_add)，其中 tags_to_add 必含 'source::mined' 与 'source::anime::<纯净剧名>'。
    """
    base_title = ""
    if raw_misc:
        base_title = re.sub(r"<[^>]+>|\[[^\]]+\]", "", raw_misc).strip()
        m_ts = re.search(r"\((\d{1,2}:\d{2}(?::\d{2})?)\)\s*$", base_title)
        if m_ts:
            if not ts_str:
                ts_str = m_ts.group(1)
            base_title = base_title[:m_ts.start()].strip()

    if not base_title:
        if video_path:
            stem = os.path.splitext(os.path.basename(video_path))[0].strip()
            # 判断是否为缺少剧名的纯集数文件名 (如 01, 03, EP01, 第02集, S01E02)
            if re.match(r"^(?:[Ss]\d{1,2}[Ee]\d{1,3}|[Ee][Pp]?\s*\d{1,3}|第\s*\d{1,3}\s*[话話集回期]|\d{1,3})(?:\s*\(\d+\))?$", stem):
                p_dir = Path(video_path).resolve().parent
                skip_dirs = {"anime", "完结", "连载", "movies", "video", "videos", "downloads", "bdmv", "sp", "ova"}
                series_folder = ""
                for anc in (p_dir, p_dir.parent):
                    name_cand = anc.name.strip()
                    if not name_cand or name_cand.lower() in skip_dirs:
                        continue
                    if re.match(r"^(?:season\s*\d+|s\d+|第.+季)$", name_cand, re.IGNORECASE):
                        continue
                    series_folder = name_cand
                    break
                base_title = f"{series_folder}_{stem}" if series_folder else stem
            else:
                base_title = stem
        elif video_title:
            base_title = os.path.splitext(os.path.basename(video_title))[0].strip()

    base_title = re.sub(r"\.(?:mkv|mp4|avi|webm|flv|ts|m4v)$", "", base_title, flags=re.IGNORECASE).strip()
    if not base_title:
        return "", "", ["source::mined", "source::fushi_dict"]

    misc_with_ts = f"{base_title} ({ts_str})" if ts_str else base_title

    series = base_title
    series = re.sub(r"[_\s-]+(?:MMR[_\s-]+)?[Ss]\d{1,2}[Ee]\d{1,3}.*$", "", series)
    series = re.sub(r"[_\s-]+第\s*\d+\s*[话話集回期幕].*$", "", series)
    series = re.sub(r"[_\s-]+(?:EP|Ep|ep|OVA|OAD|SP)\s*\d{1,3}.*$", "", series)
    series = re.sub(r"[_\s-]+(?:MMR[_\s-]+)?\d{1,3}(?:[_\s-]*[话話集回vV]\d*)?$", "", series)
    series = series.strip(" _-·.")

    wtitle = re.sub(r"[\s::_]+", "_", series).strip("_")
    tags = ["source::mined"]
    if wtitle and not wtitle.isdigit():
        tags.append(f"source::anime::{wtitle}")
    return base_title, misc_with_ts, tags


def generate_and_store_media(
    video_path: str,
    sub_start: float,
    sub_end: float,
    time_pos: float,
    video_title: str,
    sentence: str = "",
    anki_ready: bool = True
) -> dict:
    """
    使用 FFmpeg 截取当句台词时间轴的动态 WebP 视频片段 (libwebp_anim) 与原声音频切片 (MP3 loudnorm)，
    同时支持写入 Anki 媒体库 (AnkiConnect) 与 Fushi srs_media 目录。
    同一句话生成的多张卡片通过确定性哈希 (video_basename + 规范化台词) 100% 共享同一个片段与音频文件！
    """
    fields = {}
    video_path, sub_start, sub_end, time_pos = resolve_video_and_sub_timing(
        video_path, video_title, sentence, sub_start, sub_end, time_pos
    )
    if not video_path or not os.path.isfile(video_path):
        return fields

    if sub_start < 0 and time_pos <= 0:
        return fields

    pad = 0.15
    start_t = max(0.0, (sub_start if sub_start >= 0 else time_pos) - pad)
    end_t = (sub_end + pad) if (sub_end > sub_start and sub_end > 0) else (start_t + 3.5)
    duration = max(0.8, min(15.0, end_t - start_t))
    mid_t = (start_t + end_t) * 0.5

    # 基于「视频文件名 + 规范化台词文本（或起止时间轴）」计算唯一确定性哈希，确保同句多词 100% 共用同一媒体文件
    norm_sent = normalize_sentence_for_hash(sentence)
    if norm_sent:
        hash_seed = f"{os.path.basename(video_path)}_{norm_sent}".encode("utf-8")
    else:
        hash_seed = f"{os.path.basename(video_path)}_{start_t:.1f}_{end_t:.1f}".encode("utf-8")

    short_hash = hashlib.md5(hash_seed).hexdigest()[:10]
    clip_filename = f"mpv_fushi_{short_hash}.webp"
    aud_filename = f"mpv_fushi_{short_hash}.mp3"

    # 先查询 Anki 媒体库是否已存在该句的动态片段与音频（同句第二张卡直接复用，无需重复运行 FFmpeg）
    existing_media = set()
    if anki_ready:
        try:
            existing_media = set(ankiconnect_invoke("getMediaFilesNames", pattern=f"mpv_fushi_{short_hash}.*") or [])
        except Exception:
            pass

    fushi_media_dirs = get_fushi_srs_media_dirs()
    clip_in_fushi = bool(fushi_media_dirs and all(os.path.isfile(os.path.join(d, clip_filename)) for d in fushi_media_dirs))
    aud_in_fushi = bool(fushi_media_dirs and all(os.path.isfile(os.path.join(d, aud_filename)) for d in fushi_media_dirs))

    tmp_dir = tempfile.gettempdir()
    tmp_clip = os.path.join(tmp_dir, clip_filename)
    tmp_aud = os.path.join(tmp_dir, aud_filename)

    # 1. 生成或复用当句台词的动态 WebP 视频片段 (480p, 12fps, 循环播放, 完美兼容 Lapis/EggRolls/Fushi)
    if (clip_filename in existing_media) and (clip_in_fushi or not fushi_media_dirs):
        fields["Picture"] = f'<img alt="snapshot" src="{clip_filename}">'
    else:
        try:
            subprocess.run(
                [
                    FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{start_t:.3f}", "-t", f"{duration:.3f}", "-i", video_path,
                    "-vf", "fps=12,scale=480:-2:flags=lanczos",
                    "-c:v", "libwebp_anim", "-loop", "0", "-q:v", "65", "-an",
                    tmp_clip
                ],
                timeout=18.0,
                **get_silent_kwargs()
            )
            if os.path.isfile(tmp_clip) and os.path.getsize(tmp_clip) > 0:
                with open(tmp_clip, "rb") as f:
                    raw_clip = f.read()
                stored_any = False
                if anki_ready and clip_filename not in existing_media:
                    try:
                        b64_clip = base64.b64encode(raw_clip).decode("ascii")
                        ankiconnect_invoke("storeMediaFile", filename=clip_filename, data=b64_clip)
                        stored_any = True
                    except Exception:
                        pass
                elif clip_filename in existing_media:
                    stored_any = True
                if store_media_to_fushi_srs(clip_filename, raw_clip):
                    stored_any = True
                if stored_any:
                    fields["Picture"] = f'<img alt="snapshot" src="{clip_filename}">'
        except Exception:
            pass
        finally:
            if os.path.isfile(tmp_clip):
                try:
                    os.remove(tmp_clip)
                except OSError:
                    pass

    # 2. 生成或复用当句台词的 MP3 音频切片 (64k + loudnorm)
    if (aud_filename in existing_media) and (aud_in_fushi or not fushi_media_dirs):
        fields["SentenceAudio"] = f"[sound:{aud_filename}]"
    else:
        try:
            subprocess.run(
                [
                    FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{start_t:.3f}", "-t", f"{duration:.3f}", "-i", video_path,
                    "-vn", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:dual_mono=true",
                    "-c:a", "libmp3lame", "-b:a", "64k",
                    tmp_aud
                ],
                timeout=10.0,
                **get_silent_kwargs()
            )
            if os.path.isfile(tmp_aud) and os.path.getsize(tmp_aud) > 0:
                with open(tmp_aud, "rb") as f:
                    raw_aud = f.read()
                stored_any = False
                if anki_ready and aud_filename not in existing_media:
                    try:
                        b64_aud = base64.b64encode(raw_aud).decode("ascii")
                        ankiconnect_invoke("storeMediaFile", filename=aud_filename, data=b64_aud)
                        stored_any = True
                    except Exception:
                        pass
                elif aud_filename in existing_media:
                    stored_any = True
                if store_media_to_fushi_srs(aud_filename, raw_aud):
                    stored_any = True
                if stored_any:
                    fields["SentenceAudio"] = f"[sound:{aud_filename}]"
        except Exception:
            pass
        finally:
            if os.path.isfile(tmp_aud):
                try:
                    os.remove(tmp_aud)
                except OSError:
                    pass

    # 3. 构造规范化 MiscInfo 来源信息与剧集标题
    ts_str = format_timestamp(mid_t)
    clean_ep_title, misc_with_ts, _tags = normalize_video_source_info(
        video_path=video_path,
        video_title=video_title,
        ts_str=ts_str
    )
    if misc_with_ts:
        fields["MiscInfo"] = misc_with_ts
    if clean_ep_title:
        fields["SourceTitle"] = clean_ep_title

    return fields


def find_existing_eggrolls_note(clean_word: str) -> int | None:
    """在 Anki 主卡组 eggrolls-JLPT10k-v3.5 中高速定位已有词条 (多级定位 + 活用还原)"""
    try:
        egg_model = CONFIG_EGGROLLS_MODEL
        clean_word = re.sub(r"<[^>]+>|\[[^\]]+\]", "", clean_word).strip()
        if not clean_word:
            return None
        queries = [
            f'"note:{egg_model}" "VocabKanji:{clean_word}"',
            f'"note:{egg_model}" "VocabFurigana:{clean_word}"',
            f'"note:{egg_model}" "VocabKanji:*{clean_word}*"',
            f'"note:{egg_model}" "VocabFurigana:*{clean_word}*"'
        ]
        for q in queries:
            ids = ankiconnect_invoke("findNotes", query=q, timeout=3.0)
            if ids:
                return ids[0] if len(ids) == 1 else max(ids)

        try:
            from janome.tokenizer import Tokenizer
            for tok in Tokenizer().tokenize(clean_word):
                if tok.part_of_speech.startswith(("動詞", "形容詞")):
                    base = tok.base_form
                    if base and base != "*" and base != clean_word:
                        ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:{base}"', timeout=3.0)
                        if not ids:
                            ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:*{base}*"', timeout=3.0)
                        if ids:
                            return ids[0] if len(ids) == 1 else max(ids)
        except Exception:
            pass

        # 若第三方分词器不可用，利用 Fushi 词典自身辞书形 (deinflection) 进行原形还原与匹配
        try:
            dict_res = query_fushi_dict(clean_word)
            if dict_res and dict_res.get("entries"):
                for entry in dict_res["entries"]:
                    base = entry.get("word") or entry.get("headword")
                    if base and base != clean_word:
                        ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:{base}"', timeout=3.0)
                        if not ids:
                            ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:*{base}*"', timeout=3.0)
                        if ids:
                            return ids[0] if len(ids) == 1 else max(ids)
        except Exception:
            pass

        ids = ankiconnect_invoke("findNotes", query=f'"VocabKanji:{clean_word}"', timeout=3.0)
        if ids:
            return ids[0] if len(ids) == 1 else max(ids)
    except Exception:
        pass
    return None


def is_anki_empty_shell_note(note_id: int) -> bool:
    """
    判断 Anki 中命中的笔记是否为空壳卡（缺少有效辞典释义且无单词音频，例如仅含词头占位文本的导入卡）。
    遇到空壳卡时交由 Fushi 接管制卡，以获得更准确的辞书范围控制。
    """
    try:
        info_list = ankiconnect_invoke("notesInfo", notes=[note_id], timeout=3.0)
        if not info_list:
            return True
        fields = info_list[0].get("fields", {})

        def gf(k: str) -> str:
            return fields.get(k, {}).get("value", "").strip()

        if "VocabKanji" in fields:
            kanji_clean = re.sub(r"<[^>]+>|\[[^\]]+\]", "", gf("VocabKanji")).strip()
            def_sc = re.sub(r"<[^>]+>", "", gf("VocabDefSC")).strip()
            def_tc = re.sub(r"<[^>]+>", "", gf("VocabDefTC")).strip()
            audio = gf("VocabAudio")
            has_real_def = (bool(def_sc) and def_sc != kanji_clean) or (bool(def_tc) and def_tc != kanji_clean)
            return (not has_real_def) and (not audio)
        elif "Expression" in fields:
            glossary = re.sub(r"<[^>]+>", "", gf("Glossary") or gf("MainDefinition")).strip()
            audio = gf("ExpressionAudio")
            return (not glossary) and (not audio)
    except Exception:
        return False
    return False


def delegate_word_to_fushi(
    word: str,
    sentence: str,
    media_fields: dict,
    video_title: str = "",
    is_fast: bool = False
) -> tuple[bool, str]:
    """
    仅在 Anki 中检索不到该词或命中空壳卡时，在后台交由 Fushi 执行制卡（fushi_cli anki mine），
    并随命令附带 FFmpeg 动态 WebP (Picture)、原声 MP3 (SentenceAudio) 与单词发音 (ExpressionAudio)，
    彻底避免 Fushi 生成无动图/无音频的「问题卡」。
    """
    if not ensure_fushi_running(wait_seconds=25.0, is_fast=is_fast):
        return False, "Fushi 客户端未就绪"

    clean_w = re.sub(r"<[^>]+>|\[[^\]]+\]", "", word or "").strip()
    cmd = [
        FUSHI_CLI, "--no-launch", "anki", "mine",
        "-w", clean_w or word,
        "-s", sentence
    ]
    if video_title:
        cmd.extend(["--source", video_title])

    # 同步补齐单词真人发音至 Fushi srs_media 并通过 --field 注入
    expr_audio = fetch_and_store_word_audio(clean_w or word, "")
    if expr_audio:
        cmd.extend(["--field", f"ExpressionAudio={expr_audio}"])
    if media_fields.get("Picture"):
        cmd.extend(["--field", f"Picture={media_fields['Picture']}"])
    if media_fields.get("SentenceAudio"):
        cmd.extend(["--field", f"SentenceAudio={media_fields['SentenceAudio']}"])
    if media_fields.get("MiscInfo"):
        cmd.extend(["--field", f"MiscInfo={media_fields['MiscInfo']}"])

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10.0,
            **get_silent_kwargs()
        )
        if res.returncode == 0:
            return True, ""
        err_msg = (res.stderr or res.stdout or "Fushi 制卡返回非零状态").strip()
        return False, err_msg
    except Exception as e:
        return False, str(e)


def sync_fushi_word_back_to_anki(word: str, sentence: str, media_fields: dict) -> int | None:
    """
    当遇到超纲新词或空壳卡交由 Fushi 制卡后，从 Fushi 本地词典或 srs.db 提取完整释义与读音，
    同步反馈创建/充实至 Anki 的 eggrolls-JLPT10k-v3.5::0-沉浸扩充，并写入动态 WebP、音频、来源标注与番剧标签。
    """
    try:
        import uuid
        clean_w = re.sub(r"<[^>]+>|\[[^\]]+\]", "", word or "").strip()
        if not clean_w:
            return None

        reading = ""
        gloss_text = ""
        dict_res = query_fushi_dict(clean_w)
        if dict_res and dict_res.get("entries"):
            e0 = dict_res["entries"][0]
            reading = (e0.get("reading") or "").strip()
            brief, _is_g = extract_brief_gloss(dict_res["entries"])
            gloss_text = brief or clean_w

        vaud = fetch_and_store_word_audio(clean_w, reading)
        misc = media_fields.get("MiscInfo", "").strip()
        pic = media_fields.get("Picture", "").strip()
        saud = media_fields.get("SentenceAudio", "").strip()
        _ep_title, disp_misc, tags_to_add = normalize_video_source_info(raw_misc=misc)
        badge_icon = "🎬" if any(t.startswith("source::anime::") for t in tags_to_add) else "📖"

        parts = []
        if disp_misc:
            parts.append(f'<span class="MinedSource">{badge_icon} {disp_misc}</span>')
        if pic:
            parts.append(f'<div class="MinedClip">{pic}</div>')
        def_html = " ".join(parts) if parts else "（自制沉浸片段）"

        clean_s = sentence if sentence else clean_w
        if "<b>" not in clean_s and clean_w in clean_s:
            clean_s = clean_s.replace(clean_w, f"<b>{clean_w}</b>", 1)

        egg_model = CONFIG_EGGROLLS_MODEL
        fallback_deck = CONFIG_FALLBACK_DECK
        note_spec = {
            "deckName": fallback_deck,
            "modelName": egg_model,
            "fields": {
                "NoteID": str(uuid.uuid4()),
                "VocabKanji": f"{clean_w}[{reading}]" if (reading and reading != clean_w) else clean_w,
                "VocabPoS": "浸",
                "VocabFurigana": reading or clean_w,
                "VocabDefSC": gloss_text or clean_w,
                "VocabDefTC": gloss_text or clean_w,
                "VocabAudio": vaud,
                "SentType1": "浸",
                "SentKanji1": clean_s,
                "SentFurigana1": clean_s,
                "SentDefSC1": def_html,
                "SentDefTC1": def_html,
                "SentAudio1": saud,
                "Expression": clean_w,
                "ExpressionReading": reading,
                "Glossary": gloss_text or clean_w,
                "Sentence": clean_s,
                "Picture": pic,
                "SentenceAudio": saud,
                "ExpressionAudio": vaud,
                "MiscInfo": disp_misc,
            },
            "tags": tags_to_add + [fallback_deck],
        }
        nid = ankiconnect_invoke("addNote", note=note_spec)
        if nid:
            ankiconnect_invoke("addTags", notes=[int(nid)], tags=" ".join(tags_to_add))
            return int(nid)
    except Exception:
        pass
    return None


def backfill_anki_note_media(
    word: str,
    media_fields: dict,
    target_deck: str = CONFIG_TARGET_DECK,
    force_replace_picture: bool = True,
    sentence: str = "",
    existing_nid: int | None = None
) -> int | None:
    """
    若识别到的单词已有主卡片，只融入视频片段（台词原句、原声音频 SentAudio2..4、动态 WebP SentDefSC2..4 与来源徽章）；
    标签与主卡原有标签并存不冲突，且不覆盖用户的既有掌握度标记。
    """
    try:
        egg_model = CONFIG_EGGROLLS_MODEL
        clean_word = re.sub(r"<[^>]+>|\[[^\]]+\]", "", word).strip()

        if existing_nid:
            latest_id = existing_nid
        else:
            # 多级定位策略：精确词头 -> 读音 -> 振假名通配符 -> 活用原形 -> 模糊查找 (无时间范围限制)
            note_ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:{clean_word}"')
            if not note_ids:
                note_ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabFurigana:{clean_word}"')
            if not note_ids:
                note_ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:*{clean_word}*"')
            if not note_ids:
                note_ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabFurigana:*{clean_word}*"')
            if not note_ids:
                # 动词/形容词活用还原 (例如: 食べた -> 食べる, 行って -> 行く)
                try:
                    from janome.tokenizer import Tokenizer
                    for tok in Tokenizer().tokenize(clean_word):
                        if tok.part_of_speech.startswith(("動詞", "形容詞")):
                            base = tok.base_form
                            if base and base != "*" and base != clean_word:
                                note_ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:{base}"')
                                if not note_ids:
                                    note_ids = ankiconnect_invoke("findNotes", query=f'"note:{egg_model}" "VocabKanji:*{base}*"')
                                if note_ids:
                                    break
                except Exception:
                    pass
            if not note_ids:
                note_ids = ankiconnect_invoke("findNotes", query=f'"VocabKanji:{clean_word}"')
            if not note_ids:
                note_ids = ankiconnect_invoke("findNotes", query=f'"Expression:{clean_word}"')
            if not note_ids:
                note_ids = ankiconnect_invoke("findNotes", query=f'"VocabKanji:*{clean_word}*"')
            if not note_ids:
                note_ids = ankiconnect_invoke("findNotes", query=f'added:1 "VocabKanji:*{clean_word}*"')
            if not note_ids:
                return None
            latest_id = note_ids[0] if len(note_ids) == 1 else max(note_ids)

        info_list = ankiconnect_invoke("notesInfo", notes=[latest_id])
        if not info_list:
            return latest_id
        note_info = info_list[0]
        model_name = note_info.get("modelName", "")
        existing_fields = note_info.get("fields", {})

        # 优先分支：eggrolls-JLPT10k-v3.5 主卡组槽位合并回填
        if model_name == egg_model or "VocabKanji" in existing_fields:
            def gf(k: str) -> str:
                return existing_fields.get(k, {}).get("value", "").strip()

            update_payload = {}
            norm_in = normalize_sentence_for_hash(sentence or "")
            audio_tag = media_fields.get("SentenceAudio", "").strip()
            pic_tag = media_fields.get("Picture", "").strip()
            misc = media_fields.get("MiscInfo", "").strip()
            _ep_title, disp_misc, tags_to_add = normalize_video_source_info(raw_misc=misc)
            audio_fn = ""
            if audio_tag:
                m_aud = re.search(r"mpv_fushi_[^\"\]>]+", audio_tag)
                if m_aud:
                    audio_fn = m_aud.group(0)
            pic_fn = ""
            if pic_tag:
                m_pic = re.search(r"mpv_fushi_[^\"\]>]+", pic_tag)
                if m_pic:
                    pic_fn = m_pic.group(0)

            slot_idx = None

            # 1. 优先检查现有槽位 Sent1..4 中是否已经存在同一句台词或相同的音画切片（同句/同片段复用，避免重复占用新槽位）
            for idx in (1, 2, 3, 4):
                cur_s = gf(f"SentKanji{idx}")
                cur_aud = gf(f"SentAudio{idx}")
                cur_def = gf(f"SentDefSC{idx}")
                same_text = False
                if norm_in and cur_s:
                    cur_norm = normalize_sentence_for_hash(cur_s)
                    same_text = bool(
                        cur_norm and (
                            cur_norm == norm_in
                            or (len(cur_norm) >= 5 and len(norm_in) >= 5 and (cur_norm in norm_in or norm_in in cur_norm))
                        )
                    )
                same_audio = bool(audio_fn and audio_fn in cur_aud)
                same_pic = bool(pic_fn and pic_fn in cur_def)
                if same_text or same_audio or same_pic:
                    slot_idx = idx
                    break

            # 2. 若不是同一句/同一片段，从空闲槽位按 Sent2 -> Sent3 -> Sent4 顺序依次分配
            if slot_idx is None:
                for idx in (2, 3, 4):
                    if not gf(f"SentKanji{idx}"):
                        slot_idx = idx
                        break

            # 3. 若 2, 3, 4 槽位全部已占满，则循环覆写至 Sent4
            if slot_idx is None:
                slot_idx = 4

            # 4. 只融入视频片段相关字段：原句、原声音频、动态视频片段与徽章 (绝不改动主卡本身的词义与单词音频)
            if sentence:
                clean_s = sentence
                if "<b>" not in clean_s and clean_word in clean_s:
                    clean_s = clean_s.replace(clean_word, f"<b>{clean_word}</b>", 1)
                elif "<b>" not in clean_s and word in clean_s:
                    clean_s = clean_s.replace(word, f"<b>{word}</b>", 1)
                update_payload[f"SentType{slot_idx}"] = "浸"
                update_payload[f"SentKanji{slot_idx}"] = clean_s
                update_payload[f"SentFurigana{slot_idx}"] = clean_s

            if media_fields.get("SentenceAudio"):
                update_payload[f"SentAudio{slot_idx}"] = media_fields["SentenceAudio"]

            pic = media_fields.get("Picture", "").strip()
            if disp_misc or pic:
                parts = []
                if disp_misc:
                    parts.append(f'<span class="MinedSource">🎬 {disp_misc}</span>')
                if pic:
                    parts.append(f'<div class="MinedClip">{pic}</div>')
                def_html = " ".join(parts) if parts else "（自制沉浸片段）"
                update_payload[f"SentDefSC{slot_idx}"] = def_html
                update_payload[f"SentDefTC{slot_idx}"] = def_html
                update_payload[f"SentType{slot_idx}"] = "浸"

            # 5. 检查后序槽位 j > slot_idx 是否存在与当前 slot_idx 重复的旧片段，若有则一并清空
            for j in range(slot_idx + 1, 5):
                cur_sj = normalize_sentence_for_hash(gf(f"SentKanji{j}"))
                cur_dj = gf(f"SentDefSC{j}")
                cur_aj = gf(f"SentAudio{j}")
                dup_j = (
                    (norm_in and cur_sj and (cur_sj == norm_in or (len(cur_sj) >= 5 and len(norm_in) >= 5 and (cur_sj in norm_in or norm_in in cur_sj))))
                    or (pic_fn and pic_fn in cur_dj)
                    or (audio_fn and audio_fn in cur_aj)
                )
                if dup_j:
                    for pfx in ("SentType", "SentKanji", "SentFurigana", "SentDefSC", "SentDefTC", "SentAudio"):
                        update_payload[f"{pfx}{j}"] = ""

            if update_payload:
                ankiconnect_invoke("updateNoteFields", note={"id": latest_id, "fields": update_payload})
            # 增量追加标签：原生保证原主卡标签 (JLPT、掌握度、Excel) 与当前番剧标签完全并存，绝不冲突；
            # 不自动改动用户的掌握度 Flag 色标，保持掌握度标签筛选绝对纯净
            ankiconnect_invoke("addTags", notes=[latest_id], tags=" ".join(tags_to_add))
            return latest_id

        # 兼容分支：旧 Lapis 模板
        reading = existing_fields.get("ExpressionReading", {}).get("value", "").strip()
        update_payload = {}
        old_media_candidates = []

        if "ExpressionAudio" in existing_fields and not existing_fields["ExpressionAudio"].get("value", "").strip():
            expr_audio = fetch_and_store_word_audio(word, reading)
            if expr_audio:
                update_payload["ExpressionAudio"] = expr_audio

        for k, v in media_fields.items():
            if k in existing_fields and v:
                cur_val = existing_fields[k].get("value", "").strip()
                if not cur_val or cur_val != v:
                    if cur_val and cur_val != v:
                        for m in re.finditer(r'(?:src="|\[sound:)(mpv_fushi_[^"\]>]+)', cur_val):
                            old_media_candidates.append(m.group(1))
                    update_payload[k] = v

        cur_sent = existing_fields.get("Sentence", {}).get("value", "")
        if "<b><b>" in cur_sent:
            update_payload["Sentence"] = cur_sent.replace("<b><b>", "<b>").replace("</b></b>", "</b>")

        if update_payload:
            ankiconnect_invoke("updateNoteFields", note={"id": latest_id, "fields": update_payload})

        cards = note_info.get("cards", [])
        if cards and target_deck:
            ankiconnect_invoke("changeDeck", cards=cards, deck=target_deck)

        if old_media_candidates:
            cleanup_orphan_anki_media(old_media_candidates)

        return latest_id
    except Exception:
        return None


def focus_anki_preview(note_ids: list[int], mpv_hwnd: int | None = None) -> bool:
    """
    制卡完成后，调用 AnkiConnect `guiBrowse` 在后台静默打开/刷新 Anki 浏览与预览界面并定位到新卡片，
    同时将 Anki 窗口置于 MPV 窗口正后方 (SW_SHOWNOACTIVATE) 并立即归还 MPV 焦点，绝不打断视频播放。
    """
    if not note_ids:
        return False

    valid_ids = [nid for nid in note_ids if nid]
    if not valid_ids:
        return False

    if mpv_hwnd is None:
        mpv_hwnd = get_mpv_hwnd()

    query_str = f"nid:{','.join(map(str, valid_ids))}"
    try:
        ankiconnect_invoke("guiBrowse", query=query_str)
    except Exception:
        restore_mpv_foreground(mpv_hwnd)
        return False

    if os.name != "nt":
        return True

    try:
        time.sleep(0.08)
        user32 = ctypes.windll.user32

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p)
        user32.EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_void_p]
        user32.EnumWindows.restype = wintypes.BOOL

        bg_anki_hwnds = []

        def enum_cb(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if ("预览" in title or "Preview" in title or "浏览" in title or "Browse" in title or "Anki" in title) and "mpv" not in title.lower():
                bg_anki_hwnds.append(hwnd)
            return True

        user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
        restore_mpv_foreground(mpv_hwnd, bg_hwnds=bg_anki_hwnds)
    except Exception:
        restore_mpv_foreground(mpv_hwnd)

    return True


def mine_words(
    words: list[str],
    sentence: str,
    video_title: str = "",
    video_path: str = "",
    sub_start: float = -1.0,
    sub_end: float = -1.0,
    time_pos: float = -1.0,
    is_fast: bool = False
) -> dict:
    """对指定的词语列表执行静默制卡与动态片段回填：Anki 已有完整主卡直接原地合并；仅遇空壳卡或 Anki 检索不到时才在后台拉起 Fushi 处理"""

    # 过滤可能混入的单假名字符
    words = [w for w in words if not (len(w) == 1 and not re.match(r"^[\u4e00-\u9fff]$", w))]
    if not words:
        return {
            "status": "no_words",
            "message": "未检测到可制卡词条",
            "sentence": sentence
        }

    # 1. 确保 Anki 已在后台启动且 AnkiConnect (127.0.0.1:8765) 可达（用于优先检索已有主卡与回填片段）
    mpv_hwnd = get_mpv_hwnd()
    anki_ready = ensure_anki_running(wait_seconds=20.0, is_fast=is_fast)

    # 若 Fushi 已在后台运行则顺带留存一次搜词记录，绝不为了普通已有卡主动拉起 Fushi
    if check_fushi_status(force_refresh=False):
        trigger_fushi_lookup(words[0], is_fast=True)

    # 2. 截取（或复用）当句台词的动态 WebP 视频片段与原声音频切片（同步写入 Anki 与 Fushi srs_media）
    media_fields = generate_and_store_media(
        video_path=video_path,
        sub_start=sub_start,
        sub_end=sub_end,
        time_pos=time_pos,
        video_title=video_title,
        sentence=sentence,
        anki_ready=anki_ready
    )

    mined_success = []
    mined_errors = []
    touched_note_ids = []

    clean_sentence = re.sub(r"</?b>", "", sentence)

    for word in words:
        clean_w = re.sub(r"<[^>]+>|\[[^\]]+\]", "", word).strip()
        # 1. 优先在 Anki 主卡组中检索已有词条；若命中且非空壳卡，则直接交由 Anki 融入片段，不触发 Fushi 后台制卡
        existing_nid = find_existing_eggrolls_note(clean_w) if anki_ready else None
        is_empty_shell = bool(existing_nid and is_anki_empty_shell_note(existing_nid))
        if existing_nid and not is_empty_shell:
            nid = backfill_anki_note_media(
                clean_w,
                media_fields,
                sentence=clean_sentence,
                existing_nid=existing_nid
            )
            if nid:
                mined_success.append(word)
                touched_note_ids.append(nid)
            else:
                mined_errors.append(f"{word}: 视频片段融入未成功")
            continue

        # 2. 仅当 Anki 中检索不到该词，或命中的是无释义/无音频的空壳卡时，才在后台交由 Fushi 制卡，
        #    并随命令传入动态 WebP (Picture)、原声 MP3 (SentenceAudio) 与单词发音 (ExpressionAudio)，避免生成无动图问题卡
        src_for_fushi = media_fields.get("SourceTitle") or video_title
        ok, err_msg = delegate_word_to_fushi(
            word=word,
            sentence=clean_sentence,
            media_fields=media_fields,
            video_title=src_for_fushi,
            is_fast=is_fast
        )
        if ok:
            # 若 Fushi 写入了内置 srs.db 或 Anki，立即将完整词条、音画媒体、来源标注与番剧标签同步回填至 Anki
            if anki_ready:
                nid = backfill_anki_note_media(word, media_fields, sentence=clean_sentence, existing_nid=existing_nid)
                if not nid:
                    nid = sync_fushi_word_back_to_anki(word, clean_sentence, media_fields)
                if nid:
                    touched_note_ids.append(nid)
            mined_success.append(word)
        else:
            mined_errors.append(f"{word}: {err_msg}")

    # 3. 自动清理 %TEMP% 下的临时缓存文件，并强制确保 MPV 始终保有一线前台全屏焦点
    cleanup_temp_cache()
    if mpv_hwnd:
        restore_mpv_foreground(mpv_hwnd)

    # 4. 彻底废除制卡后自动打开/跳转/刷新 Anki 预览的逻辑；保持 100% 后台纯静默写入，绝不弹出窗口抢夺焦点

    return {
        "status": "ok" if (mined_success or touched_note_ids) else "failed",
        "mined_words": mined_success if mined_success else words,
        "count": len(mined_success) if mined_success else len(touched_note_ids),
        "note_ids": touched_note_ids,
        "has_media": bool(media_fields.get("SentenceAudio") or media_fields.get("Picture")),
        "errors": mined_errors,
        "sentence": sentence
    }


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"status": "error", "message": "参数不足"}, ensure_ascii=False))
        return

    is_fast = ("--fast" in sys.argv) or ("--fushi-ready" in sys.argv)
    raw_args = [a for a in sys.argv[1:] if not a.startswith("--")]

    cmd = raw_args[0] if raw_args else ""
    if cmd == "check":
        running = check_fushi_status()
        print(json.dumps({"status": "ok", "running": running}, ensure_ascii=False))

    elif cmd == "launch_fushi":
        ok = ensure_fushi_running(wait_seconds=25.0, is_fast=False)
        print(json.dumps({"status": "ok" if ok else "failed"}, ensure_ascii=False))

    elif cmd == "lookup":
        term = raw_args[1] if len(raw_args) > 1 else ""
        ok = trigger_fushi_lookup(term, is_fast=is_fast)
        print(json.dumps({"status": "ok" if ok else "failed", "term": term}, ensure_ascii=False))

    elif cmd == "tokenize":
        sentence = raw_args[1] if len(raw_args) > 1 else ""
        if not ensure_fushi_running(wait_seconds=25.0, is_fast=is_fast):
            print(json.dumps({"status": "fushi_not_running", "candidates": []}, ensure_ascii=False))
            return
        candidates = tokenize_sentence_candidates(sentence, max_candidates=8)
        print(json.dumps({
            "status": "ok" if candidates else "no_words",
            "sentence": sentence,
            "candidates": candidates
        }, ensure_ascii=False))

    elif cmd == "mine":
        sentence = raw_args[1] if len(raw_args) > 1 else ""
        title = raw_args[2] if len(raw_args) > 2 else ""
        video_path = raw_args[3] if len(raw_args) > 3 else ""
        sub_start = float(raw_args[4]) if len(raw_args) > 4 else -1.0
        sub_end = float(raw_args[5]) if len(raw_args) > 5 else -1.0
        time_pos = float(raw_args[6]) if len(raw_args) > 6 else -1.0
        words = extract_identifiable_words(sentence)
        res = mine_words(
            words, sentence, title, video_path, sub_start, sub_end, time_pos,
            is_fast=is_fast
        )
        print(json.dumps(res, ensure_ascii=False))

    elif cmd == "mine_word":
        word_arg = raw_args[1] if len(raw_args) > 1 else ""
        sentence = raw_args[2] if len(raw_args) > 2 else ""
        title = raw_args[3] if len(raw_args) > 3 else ""
        video_path = raw_args[4] if len(raw_args) > 4 else ""
        sub_start = float(raw_args[5]) if len(raw_args) > 5 else -1.0
        sub_end = float(raw_args[6]) if len(raw_args) > 6 else -1.0
        time_pos = float(raw_args[7]) if len(raw_args) > 7 else -1.0
        words = [w.strip() for w in word_arg.split(",") if w.strip()]
        res = mine_words(
            words, sentence, title, video_path, sub_start, sub_end, time_pos,
            is_fast=is_fast
        )
        print(json.dumps(res, ensure_ascii=False))

    elif cmd == "browse":
        note_id_args = raw_args[1] if len(raw_args) > 1 else ""
        if note_id_args:
            nids = [x.strip() for x in note_id_args.split(",") if x.strip().isdigit()]
        else:
            nids = []
        if nids:
            query = f"nid:{','.join(nids)}"
        else:
            query = "added:1"
        try:
            ankiconnect_invoke("guiBrowse", query=query)
            print(json.dumps({"status": "ok", "query": query}, ensure_ascii=False))
        except Exception as e:
            print(json.dumps({"status": "error", "message": str(e)}, ensure_ascii=False))

    elif cmd == "cleanup":
        temp_removed = cleanup_temp_cache(max_age_seconds=0)
        anki_deleted = cleanup_orphan_anki_media()
        print(json.dumps({
            "status": "ok",
            "temp_removed": temp_removed,
            "anki_orphan_deleted": anki_deleted
        }, ensure_ascii=False))

    else:
        print(json.dumps({"status": "error", "message": f"未知命令: {cmd}"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
