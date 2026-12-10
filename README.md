# MPV × Anki / Fushi — Subtitle Browser & 1-Click Sentence Mining Kit

**English** | **[简体中文](#简体中文)**

<a id="english"></a>

A lightweight, portable plugin suite for **MPV / mpv.net** that adds a **Full-Timeline Subtitle Browser**, **Morphological Line Breakdown**, and **Silent 1-Click Anki Media Mining** to any existing MPV setup—without touching your existing `mpv.conf` or `input.conf`.

---

## Core Architecture & Fushi / Anki Boundary (Important)

This project focuses on **running a seamless, 1-click Anki card-mining pipeline directly from MPV**. The responsibilities and technical boundaries between **Fushi** and **Anki** are strictly separated as follows:

> **Technical Boundary Notice**
> - **Fushi does NOT accept directly injected video clips or audio slices**: This toolkit never injects media clips into Fushi's internal database. It only leverages Fushi's existing capabilities—**local dictionary lookup, Japanese morphological tokenization/deinflection, local pronunciation DBs (e.g., NHK / Shinmeikai / Forvo), and lookup history**—as a language analysis backend.
> - **All animated clips, original audio, and flashcards are created & persisted in Anki**: FFmpeg slices the exact subtitle line into an animated WebP (`libwebp_anim`) and loudnorm-normalized MP3, then **AnkiConnect (`127.0.0.1:8765`)** writes or merges them into Anki notes with deterministic per-line media hashing (multiple cards from the same line share one clip/audio file), duplicate-slot protection, and source-series tagging.

```text
MPV / mpv.net Player (zero-interruption fullscreen playback)
   │
   ├──► [Full-Timeline Subtitle Browser] subtitle-lines.lua + extract_sub_lines.py
   │      • Bypasses Windows ANSI path limits & MPV demuxer cache truncation (00:00 → end)
   │      • Per-line actions: "Fushi Breakdown (F9)" or "Silent Anki Mine (F8)"
   │      • Large-offset subtitle delay adjustment & lossless write-back (W)
   │
   └──► [MPV ↔ Fushi / Anki Bridge] fushi_bridge.lua + fushi_miner.py
          ├── Fushi (read-only/lookup): tokenization, dictionary glosses, lemma, local word audio
          ├── FFmpeg (local slicing): animated WebP clip + loudnorm MP3 (per-line hash reuse)
          └── AnkiConnect (8765): silent note creation/merging without stealing fullscreen focus
```

---

## Key Features

1. **Full-Timeline Subtitle Browser (`Ctrl+f` primary / `Ctrl+Shift+f` secondary)**
   - Supports **external subtitles** (`.ass/.ssa/.srt/.vtt` with auto encoding detection: UTF-8 / UTF-16 / GB18030 / Shift-JIS / Big5, fixing Windows Lua `io.open` failures on CJK paths) and **embedded MKV/MP4 text tracks** (fast FFmpeg extraction + ASCII-safe `%TEMP%` cache).
   - Built-in per-line shortcuts inside the browser:
     - **Fushi Line Breakdown (`F9` / `Alt+f`)**: Tokenize any subtitle line in the list and pick target words via the `uosc` menu without seeking first.
     - **Silent Anki Mine (`F8` / `Alt+m`)**: Mine the selected line directly with animated WebP + original audio.
     - **Align to Current Video (`s`)** & **Write Delay Back to Subtitle File (`w`)**.
2. **Zero-Interruption Background Mining**
   - **`F8`**: Extracts the current Japanese subtitle line (automatically stripping secondary Chinese lines in bilingual subs), runs lookup, slices media, and writes to Anki silently.
   - **`F9`**: Opens an in-player `uosc` word-picker menu (reading, POS tags, concise gloss) to mine a chosen word with `Enter`.
   - **Process Isolation**: On Windows, background helpers spawn with `CREATE_BREAKAWAY_FROM_JOB` + `SW_SHOWMINNOACTIVE`, so fullscreen focus is never stolen and closing MPV will not kill Anki or Fushi.

---

## Requirements

| Component | Role | Link |
| :--- | :--- | :--- |
| **MPV** or **mpv.net** | Media player host | [mpv.io](https://mpv.io/) / [mpv.net](https://github.com/mpvnet-player/mpv.net) |
| **uosc** | Interactive menu & subtitle browser UI | [tomasklaen/uosc](https://github.com/tomasklaen/uosc) |
| **Python 3.10+** | Full subtitle extraction & mining engine | [python.org](https://www.python.org/) |
| **FFmpeg** | Embedded sub export, animated WebP & audio slicing | [ffmpeg.org](https://ffmpeg.org/) (in `PATH` or player folder) |
| **Anki + AnkiConnect (`2055492159`)** | Flashcard storage, media injection & review | [apps.ankiweb.net](https://apps.ankiweb.net/) / [AnkiConnect](https://foosoft.net/projects/anki-connect/) |
| **Fushi (Optional, Recommended)** | Japanese tokenization, dictionary & local audio lookup | [fushi.moe](https://fushi.moe/) |

---

## 3-Step Quick Install

### Option 1: Windows Installer Script (Recommended — never overwrites `mpv.conf` / `input.conf`)
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target "YOUR_MPV_CONFIG_DIR"
# Example for mpv.net portable:
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target "C:\mpv.net\portable_config"
# Example for standard mpv (%APPDATA%\mpv):
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target "$env:APPDATA\mpv"
```

### Option 2: Manual Install
1. Copy `scripts/` into your MPV config directory (`portable_config/scripts/` or `%APPDATA%\mpv\scripts\`).
2. Copy `script-opts/fushi_bridge.example.conf` to `script-opts/fushi_bridge.conf` and edit your Anki deck/model names and optional Fushi paths.
3. Add keybindings to your `input.conf`:
   ```conf
   Ctrl+f        script-binding subtitle_lines/list_subtitles
   Ctrl+Shift+f  script-binding subtitle_lines/list_secondary_subtitles
   F8            script-message fushi-silent-mine
   F9            script-message fushi-pick-mine
   ```

---

## License & Upstream Attributions

Released under the **GNU General Public License v2.0 (GPL-2.0)** (see [LICENSE](LICENSE)).

- **[mpv](https://github.com/mpv-player/mpv)** (`GPL-2.0-or-later` / `LGPL-2.1-or-later`) & **[mpv.net](https://github.com/mpvnet-player/mpv.net)** (`GPL-2.0`)
- **[christoph-heinrich/mpv-subtitle-lines](https://github.com/christoph-heinrich/mpv-subtitle-lines)** (`GPL-2.0`): `scripts/subtitle-lines.lua` extends this project with full-file Python/FFmpeg parsing, delay write-back, and Fushi/Anki per-line actions.
- **[tomasklaen/uosc](https://github.com/tomasklaen/uosc)** (`LGPL-2.1-or-later`): External UI dependency (not bundled).
- **[FooSoft/anki-connect](https://github.com/FooSoft/anki-connect)** (`GPL-3.0`): External Anki localhost JSON-RPC plugin.
- **[Fushi](https://fushi.moe/)**: External desktop tool invoked via read-only CLI / local HTTP lookup.

---
---

<a id="简体中文"></a>

# MPV × Anki / Fushi 沉浸式日语学习工作流插件包

面向 **MPV / mpv.net** 的轻量级开源插件套件：为任意用户的本地 MPV 播放器一键注入 **全片台词浏览器（Subtitle Browser）**、**台词分词拆解挑词** 与 **后台静默 Anki 一键音画制卡** 能力，且不覆盖用户原有的 `mpv.conf` 与 `input.conf`。

---

## 核心定位与 Fushi / Anki 职责边界（必读）

本项目核心在于**跑通从 MPV 播放器直接一键完成 Anki 端音画制卡的自动化工作流**，其中 **Fushi** 与 **Anki** 的技术边界明确如下：

> **重要说明（技术边界）**
> - **Fushi 端无法直接注入视频动图或原声音频切片**：本项目**不向 Fushi 内部注入媒体片段**，仅借助 Fushi 端已有的**本地词典查询、日语形态素分词/原形还原、本地真人发音库（如 NHK/新明解/Forvo）与搜词记录**等原生能力作为语言解析引擎。
> - **完整音画卡片均在 Anki 端生成与持久化**：由本插件调用 FFmpeg 按台词精确时间轴生成循环动态 WebP 片段（`libwebp_anim`）与响度标准化原声 MP3（`loudnorm`），并通过 **AnkiConnect (`127.0.0.1:8765`)** 直接写入/合并至 Anki 卡片中，实现同句多卡共享单份媒体切片、防重复槽位与番剧来源标签归档。

```text
MPV / mpv.net 播放器 (全屏观影零打扰)
   │
   ├──► [全片字幕台词浏览器] subtitle-lines.lua + extract_sub_lines.py
   │      • 突破 Windows ANSI 路径限制与 MPV demuxer 缓存截断，全片 00:00→片尾完整可检
   │      • 任意单句支持直接点击「Fushi 台词拆解 (F9)」或「Anki 静默制卡 (F8)」
   │      • 支持大跨度延迟调节与无损固化写回外挂字幕文件 (W)
   │
   └──► [MPV ↔ Fushi / Anki 协同网桥] fushi_bridge.lua + fushi_miner.py
          ├── 借助 Fushi 已有能力：日语分词、词典释义、辞书形还原、真人单词发音提取
          ├── 本地 FFmpeg 切片：当句动态 WebP 动图 + Loudnorm 原声 MP3（同句哈希复用）
          └── AnkiConnect (8765)：静默写入/合并至 Anki 牌组，绝不抢占全屏焦点
```

---

## 核心功能

1. **全片字幕浏览器（`Ctrl+f` 主字幕 / `Ctrl+Shift+f` 副字幕）**
   - 同时支持**外挂字幕**（`.ass/.ssa/.srt/.vtt`，自动探测 UTF-8 / UTF-16 / GB18030 / Shift-JIS / Big5，彻底解决 Windows 下 Lua `io.open` 无法读取中日文路径的问题）与**内封 MKV/MP4 文本字幕轨**（FFmpeg 亚秒级全量导出 + `%TEMP%` 纯 ASCII 指纹缓存）。
   - 每句台词右侧集成快捷操作：
     - **Fushi 台词拆解挑词**（`F9` / `Alt+f`）：无需先跳转视频，直接对任意一句台词拆词并在 `uosc` 菜单挑选目标生词制卡；
     - **Anki 静默制卡**（`F8` / `Alt+m`）：直接针对该句台词生成带动态片段与原声音频的 Anki 卡片；
     - **对齐当前画面**（`s`）与 **写入字幕文件固化调轴**（`w`）。
2. **观影期全后台零打扰一键制卡**
   - **`F8`**：自动识别当前画面日语台词（支持中日双语字幕自动剥离中文行），静默查词、切片并写入 Anki；
   - **`F9`**：在 MPV 画面内呼出 `uosc` 交互挑词面板（展示候选词、读音、文法标签与简明释义），回车一键制卡；
   - **进程隔离**：Windows 下通过 `CREATE_BREAKAWAY_FROM_JOB` + `SW_SHOWMINNOACTIVE` 静默唤起后台依赖，不抢占播放器全屏，关闭 MPV 时不误杀 Anki / Fushi。

---

## 环境依赖

| 组件 | 用途 | 官方地址 |
| :--- | :--- | :--- |
| **MPV** 或 **mpv.net** | 播放器本体 | [mpv.io](https://mpv.io/) / [mpv.net](https://github.com/mpvnet-player/mpv.net) |
| **uosc** | 交互式台词浏览器与挑词菜单 UI | [tomasklaen/uosc](https://github.com/tomasklaen/uosc) |
| **Python 3.10+** | 全量字幕提取与后台制卡引擎 | [python.org](https://www.python.org/) |
| **FFmpeg** | 内封字幕导出、动态 WebP 与音频切片 | [ffmpeg.org](https://ffmpeg.org/)（加入 `PATH` 或置于播放器目录） |
| **Anki + AnkiConnect (`2055492159`)** | 卡片入库、媒体写入与复习端 | [apps.ankiweb.net](https://apps.ankiweb.net/) / [AnkiConnect](https://foosoft.net/projects/anki-connect/) |
| **Fushi（可选但推荐）** | 仅用于日语分词、词典释义与本地发音库查询 | [fushi.moe](https://fushi.moe/) |

---

## 3 步快速安装（适配任意现有 MPV / mpv.net）

### 方式一：Windows 一键安装脚本
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target "你的_mpv_配置目录"
# 例如 mpv.net 便携版：
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target "C:\mpv.net\portable_config"
# 例如标准 mpv（%APPDATA%\mpv）：
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target "$env:APPDATA\mpv"
```

### 方式二：手动复制安装
1. 将本仓库的 `scripts/` 目录合并复制到你的 MPV 配置目录（`portable_config/scripts/` 或 `%APPDATA%\mpv\scripts\`）。
2. 将 `script-opts/fushi_bridge.example.conf` 复制为 `script-opts/fushi_bridge.conf`，按注释填写你的 Anki 牌组/模板名与（可选）Fushi 路径。
3. 在你的 `input.conf` 中按需添加快捷键：
   ```conf
   Ctrl+f        script-binding subtitle_lines/list_subtitles
   Ctrl+Shift+f  script-binding subtitle_lines/list_secondary_subtitles
   F8            script-message fushi-silent-mine
   F9            script-message fushi-pick-mine
   ```

---

## 开源协议与上游项目致谢

本项目基于 **GNU General Public License v2.0 (GPL-2.0)** 发布（详见 [LICENSE](LICENSE)），并遵循以下上游开源项目许可与致谢：

- **[mpv](https://github.com/mpv-player/mpv)**（GPL-2.0-or-later / LGPL-2.1-or-later）与 **[mpv.net](https://github.com/mpvnet-player/mpv.net)**（GPL-2.0）
- **[christoph-heinrich/mpv-subtitle-lines](https://github.com/christoph-heinrich/mpv-subtitle-lines)**（GPL-2.0）：`scripts/subtitle-lines.lua` 在其基础上扩展了全片 Python/FFmpeg 解析、延迟固化及 Fushi/Anki 单句协同入口
- **[tomasklaen/uosc](https://github.com/tomasklaen/uosc)**（LGPL-2.1-or-later）：提供菜单与交互式列表渲染框架（由用户自行安装，本仓库不二次打包）
- **[FooSoft/anki-connect](https://github.com/FooSoft/anki-connect)**（GPL-3.0）：提供本地 HTTP JSON-RPC 卡片写入接口（独立运行于 Anki 进程内）
- **[Fushi](https://fushi.moe/)**：外部日语词典与分词工具（独立安装，仅通过本地 CLI / HTTP 只读接口调用其词典与发音能力）
