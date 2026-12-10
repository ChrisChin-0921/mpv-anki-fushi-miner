#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_sanitization.py
Pre-publish sanitization, PII leak, hardcoded path, and syntax verification suite
for the GitHub release package.
"""

import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_EXTS = {
    ".db", ".db-shm", ".db-wal", ".sqlite", ".sqlite3",
    ".log", ".jsonl", ".exe", ".dll", ".mkv", ".mp4",
    ".webp", ".mp3", ".bak", ".tmp",
}

FORBIDDEN_FILENAMES = {
    "recent.json", "sub_delay_memory.json", "dual_sub_memory.json",
    "sub_theme_setting.json", "anime_rename_rules.json",
    ".folder_snapshots.json", "fushi_bridge.conf",
}

TEXT_EXTS = {".py", ".lua", ".md", ".conf", ".ps1", ".json", ".txt", ".gitignore"}

# Patterns that must NOT appear in published source files
CHECKS = {
    "PERSONAL_DRIVE_PATH": re.compile(
        r"(?<![A-Za-z])(?:[DEFS]:\\|[DEFS]:/|C:\\Users\\|C:/Users/)[^\s'\"<>|]*",
        re.IGNORECASE,
    ),
    "PERSONAL_USERNAME": re.compile(r"\bchris\b", re.IGNORECASE),
    "SECRET_OR_TOKEN": re.compile(
        r"(?i)(?:api[_-]?key|secret|password|cookie|sessdata|bearer|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,})\s*[:=]\s*['\"][^'\"]{6,}['\"]"
    ),
    "EMAIL_ADDRESS": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "PERSONAL_ANIME_LEAK": re.compile(
        r"青之箱|アオのハコ|冰之城墙|胜者即是正义|ドラゴン桜|ロメリア戦記|超电磁炮|超巡|药物少女|乱马"
    ),
}

# Allowed doc examples in README.md / install.ps1
DOC_ALLOWLIST = {"README.md", "install.ps1"}


def main() -> int:
    issues: list[str] = []
    checked_files = 0

    for fp in sorted(REPO_ROOT.rglob("*")):
        if ".git" in fp.parts or "__pycache__" in fp.parts:
            continue
        if not fp.is_file() or fp.resolve() == Path(__file__).resolve():
            continue

        rel = fp.relative_to(REPO_ROOT)
        checked_files += 1

        # 1. Forbidden binary / database / personal state files
        if fp.suffix.lower() in FORBIDDEN_EXTS:
            issues.append(f"[FORBIDDEN_EXT] {rel}")
            continue
        if fp.name.lower() in FORBIDDEN_FILENAMES:
            issues.append(f"[FORBIDDEN_FILE] {rel}")
            continue

        # 2. Python syntax verification (in-memory, no __pycache__ pollution)
        if fp.suffix.lower() == ".py":
            try:
                compile(fp.read_text(encoding="utf-8"), str(fp), "exec")
            except Exception as e:
                issues.append(f"[PY_SYNTAX] {rel}: {e}")

        # 3. Text pattern scan
        if fp.suffix.lower() in TEXT_EXTS or fp.name in {"LICENSE", ".gitignore"}:
            txt = fp.read_text(encoding="utf-8", errors="replace")
            for idx, line in enumerate(txt.splitlines(), 1):
                for check_name, rx in CHECKS.items():
                    if check_name == "PERSONAL_DRIVE_PATH" and fp.name in DOC_ALLOWLIST:
                        continue
                    for m in rx.finditer(line):
                        issues.append(f"[{check_name}] {rel}:L{idx} -> {m.group(0)}")

    print(f"Scanned {checked_files} files in {REPO_ROOT}")
    if issues:
        print(f"[FAIL] Found {len(issues)} sanitization/compliance issue(s):")
        for item in issues:
            print("  -", item)
        return 1

    print("[PASS] 0 PII leaks, 0 personal hardcoded paths, 0 forbidden files, all Python scripts compile cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
