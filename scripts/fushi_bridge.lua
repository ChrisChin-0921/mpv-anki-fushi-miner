-- -*- coding: utf-8 -*-
--[[
fushi_bridge.lua
MPV 与 Fushi (https://fushi.moe/) 日语沉浸式学习协同网桥

设计准则:
1. [资源库作用域隔离]:
   支持通过 script-opts/fushi_bridge.conf 配置 allowed_roots 目录白名单（留空则对所有本地视频生效）。
   技术边界：Fushi 端无法直接注入视频动图或音频切片，仅借助 Fushi 词典/分词/本地发音库辅助；音画片段均注入 Anki 端。
2. [客户端生命周期与默认行为]:
   默认情况下绝不擅自拉起 Fushi 桌面端（通过 --no-launch 规避打扰）；
   若 Fushi 未在后台运行，提供温和 OSD 提醒，并支持快捷键/菜单手动调起。
3. [后台静默制卡 (F8) & MPV 内交互挑词制卡 (Shift+F8)]:
   - F8: 自动提取当前对应的完整日语台词并识别核心生词，后台静默截取原声音频 (MP3) 与高清剧照 (JPG)，
     直接写入 Anki Lapis 牌组，全程视频不中断、无弹窗遮挡；
   - Shift+F8: 在 MPV 画面内呼出 uosc 交互挑词菜单，展示当前句拆解出的候选词（含读音与简明释义），
     用户可直接用方向键/回车挑选目标词静默制卡。
]]

local mp = require 'mp'
local utils = require 'mp.utils'
local msg = require 'mp.msg'
local options = require 'mp.options'

local opts = {
    allowed_roots = "",
    python_bin = "",
    ffmpeg_bin = "",
    fushi_cli = "",
    fushi_exe = "",
    fushi_support_dir = "",
    anki_exe = "",
    ankiconnect_url = "",
    target_deck = "",
    note_model = "",
    eggrolls_model = "",
    fallback_deck = "",
}
options.read_options(opts, "fushi_bridge", function() end)

local FUSHI_CLI = opts.fushi_cli
local FUSHI_EXE = opts.fushi_exe

local function file_exists(path)
    if not path or path == "" then return false end
    local info = utils.file_info(path)
    return info ~= nil and not info.is_dir
end

local function show_osd(text, sec)
    mp.osd_message(text, sec or 2)
    pcall(function()
        mp.commandv("script-message-to", "uosc", "flash-message", text)
    end)
end

-- 可选目录白名单校验：当 script-opts/fushi_bridge.conf 中 allowed_roots 留空时，默认对所有本地视频生效
local function is_in_anime_folder(path)
    if not path or path == "" then return false end
    local roots = (opts.allowed_roots or ""):match("^%s*(.-)%s*$")
    if not roots or roots == "" then
        return true
    end
    local norm = path:lower():gsub("\\", "/")
    for root in roots:gmatch("[^,;]+") do
        local r = root:match("^%s*(.-)%s*$"):lower():gsub("\\", "/"):gsub("/+$", "")
        if r ~= "" and (norm == r or norm:find(r .. "/", 1, true) == 1) then
            return true
        end
    end
    return false
end

local function clean_sub_text(text)
    if not text then return "" end
    text = text:gsub("{\\.-}", "")       -- 过滤 ASS 特效标签
    text = text:gsub("\\[Nnh]", " ")    -- 换行符转为空格
    text = text:gsub("[%c]", " ")       -- 控制字符转为空格
    text = text:match("^%s*(.-)%s*$")   -- 首尾去空
    return text
end

-- 智能提取当前画面的日语字幕原句（若为中日双语同行字幕则剥离中文行）
local function get_best_japanese_sentence()
    local raw_sub1 = mp.get_property("sub-text") or ""
    local raw_sub2 = mp.get_property("secondary-sub-text") or ""

    local function count_kana(str)
        if not str or str == "" then return 0 end
        local count = 0
        for _ in str:gmatch("[\227][\129-\131][\128-\191]") do
            count = count + 1
        end
        return count
    end

    local function pick_japanese_lines(raw)
        if not raw or raw == "" then return "" end
        local lines = {}
        for line in raw:gmatch("[^\r\n]+") do
            local cl = clean_sub_text(line)
            if cl ~= "" then
                table.insert(lines, cl)
            end
        end
        if #lines <= 1 then
            return clean_sub_text(raw)
        end
        local jp_lines = {}
        for _, l in ipairs(lines) do
            if count_kana(l) > 0 then
                table.insert(jp_lines, l)
            end
        end
        if #jp_lines > 0 then
            return table.concat(jp_lines, " ")
        end
        return lines[1]
    end

    local sub1 = pick_japanese_lines(raw_sub1)
    local sub2 = pick_japanese_lines(raw_sub2)

    local k1 = count_kana(sub1)
    local k2 = count_kana(sub2)

    if k1 > 0 and k1 >= k2 then
        return sub1
    elseif k2 > 0 then
        return sub2
    elseif sub1 ~= "" then
        return sub1
    else
        return sub2
    end
end

local function get_python_bin()
    if opts.python_bin and opts.python_bin ~= "" and file_exists(opts.python_bin) then
        return opts.python_bin
    end
    local pythonw = mp.command_native({"expand-path", "~~/../pythonw.exe"}) or "pythonw"
    if file_exists(pythonw) then return pythonw end
    local candidate = mp.command_native({"expand-path", "~~/../python.exe"}) or "python"
    if file_exists(candidate) then return candidate end
    return "pythonw"
end

local function get_miner_engine()
    local s_dir = mp.get_script_directory()
    if s_dir and s_dir ~= "" then
        local p = utils.join_path(s_dir, "sub_and_cover_tools/fushi_miner.py")
        if file_exists(p) then return p end
    end
    local scripts_dir = mp.command_native({"expand-path", "~~/scripts"})
    if scripts_dir and scripts_dir ~= "" then
        local p2 = utils.join_path(scripts_dir, "sub_and_cover_tools/fushi_miner.py")
        if file_exists(p2) then return p2 end
    end
    local scripts_dir = mp.command_native({"expand-path", "~~/scripts"}) or ""
    return utils.join_path(scripts_dir, "sub_and_cover_tools/fushi_miner.py")
end

local function get_current_timing_context()
    local path = mp.get_property("path") or ""
    local media_title = mp.get_property("media-title") or mp.get_property("filename/no-ext") or ""
    local sub_start = tonumber(mp.get_property("sub-start")) or -1.0
    local sub_end = tonumber(mp.get_property("sub-end")) or -1.0
    local sub_delay = tonumber(mp.get_property("sub-delay")) or 0.0
    local time_pos = tonumber(mp.get_property("time-pos")) or 0.0
    if sub_start >= 0 then sub_start = math.max(0.0, sub_start + sub_delay) end
    if sub_end >= 0 then sub_end = math.max(0.0, sub_end + sub_delay) end
    return {
        path = path,
        title = media_title,
        sub_start = string.format("%.3f", sub_start),
        sub_end = string.format("%.3f", sub_end),
        time_pos = string.format("%.3f", time_pos)
    }
end

local is_mining = false
local session_fushi_ready = false
local session_anki_ready = false
local last_mined_note_ids = {}

local function handle_mine_result(sentence, success, result)
    is_mining = false
    if not success or not result or result.status ~= 0 then
        show_osd("【Fushi】制卡子进程执行异常", 2)
        return
    end

    local data = utils.parse_json(result.stdout or "{}")
    if not data then
        show_osd("【Fushi】返回数据解析失败", 2)
        return
    end

    if data.status == "fushi_not_running" then
        session_fushi_ready = false
        session_anki_ready = false
        show_osd("【Fushi】客户端未能自动拉起，请检查 script-opts/fushi_bridge.conf 中的 fushi_exe 路径", 3)
    elseif data.status == "anki_not_running" then
        session_anki_ready = false
        show_osd("【Anki】Anki / AnkiConnect (8765) 未就绪，已取消本次制卡以防丢失动图", 3.5)
    elseif data.status == "ok" then
        session_fushi_ready = true
        session_anki_ready = true
        if data.note_ids and #data.note_ids > 0 then
            last_mined_note_ids = data.note_ids
        end
        local words_str = (data.mined_words and #data.mined_words > 0)
            and table.concat(data.mined_words, ", ")
            or "词条"
        local media_tag = data.has_media and " [含原声+动态片段]" or ""
        show_osd(string.format("【Fushi 制卡成功】%s (%d个)%s", words_str, data.count or 1, media_tag), 2.5)
        msg.info(string.format("[fushi_bridge] 制卡成功: %s -> %s%s", sentence, words_str, media_tag))
    elseif data.status == "no_words" then
        session_fushi_ready = true
        show_osd("【Fushi 静默制卡】台词已分析 (未检测到新词条)", 2)
    else
        session_fushi_ready = true
        show_osd("【Fushi】制卡已提交或词条已存在", 2)
    end
end

local function build_line_timing_context(custom_start, custom_end)
    local path = mp.get_property("path") or ""
    local media_title = mp.get_property("media-title") or mp.get_property("filename/no-ext") or ""
    local s_val = tonumber(custom_start)
    local e_val = tonumber(custom_end)
    if s_val and e_val then
        s_val = math.max(0.0, s_val)
        e_val = math.max(s_val, e_val)
        local mid = (s_val + e_val) / 2.0
        return {
            path = path,
            title = media_title,
            sub_start = string.format("%.3f", s_val),
            sub_end = string.format("%.3f", e_val),
            time_pos = string.format("%.3f", mid)
        }
    end
    return get_current_timing_context()
end

-- ==============================================================================
-- 1. [F8] 全程后台静默制卡 (用户观看全程不受影响，亦支持字幕浏览器指定任意台词)
-- ==============================================================================
local function silent_mine_current_sub(custom_sentence, custom_start, custom_end)
    local path = mp.get_property("path")
    if not path or path:match("^%a[%w+.-]*://") then return end

    local is_explicit_line = (type(custom_sentence) == "string" and custom_sentence ~= "")
    if not is_explicit_line and not is_in_anime_folder(path) then
        msg.info("[fushi_bridge] 当前视频不在 allowed_roots 配置范围内，跳过 Fushi 协同")
        return
    end

    if is_mining then
        show_osd("【Fushi】后台制卡处理中，请稍候...", 1.5)
        return
    end

    local sentence = is_explicit_line and clean_sub_text(custom_sentence) or get_best_japanese_sentence()
    if not sentence or sentence == "" then
        show_osd("【Fushi】未检测到有效台词字幕", 2)
        return
    end

    local python_bin = get_python_bin()
    local miner_engine = get_miner_engine()
    if not file_exists(miner_engine) then
        show_osd("【Fushi】未找到制卡引擎: fushi_miner.py", 3)
        return
    end

    local ctx = is_explicit_line and build_line_timing_context(custom_start, custom_end) or get_current_timing_context()
    is_mining = true
    show_osd("【Fushi】正在静默分析台词并生成音画卡片...", 1.5)

    local args = {
        python_bin, miner_engine, "mine",
        sentence, ctx.title, ctx.path, ctx.sub_start, ctx.sub_end, ctx.time_pos
    }
    if session_fushi_ready then
        table.insert(args, "--fast")
    end

    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args
    }, function(success, result)
        handle_mine_result(sentence, success, result)
    end)
end

-- ==============================================================================
-- 2. [Shift+F8] MPV 内置交互挑词制卡面板 (uosc 菜单联动)
-- ==============================================================================
local last_pick_ctx = nil

local function mine_specific_words(words_csv)
    if not words_csv or words_csv == "" or not last_pick_ctx then return end
    if is_mining then
        show_osd("【Fushi】后台制卡处理中，请稍候...", 1.5)
        return
    end

    local python_bin = get_python_bin()
    local miner_engine = get_miner_engine()
    local ctx = last_pick_ctx
    is_mining = true
    show_osd("【Fushi】正在为所选词条生成音画卡片: " .. words_csv, 1.8)

    local args = {
        python_bin, miner_engine, "mine_word",
        words_csv, ctx.sentence, ctx.title, ctx.path, ctx.sub_start, ctx.sub_end, ctx.time_pos
    }
    if session_fushi_ready then
        table.insert(args, "--fast")
    end

    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args
    }, function(success, result)
        handle_mine_result(ctx.sentence, success, result)
    end)
end

local function interactive_pick_mine(custom_sentence, custom_start, custom_end, from_sub_browser)
    local path = mp.get_property("path")
    if not path or path:match("^%a[%w+.-]*://") then return end

    local is_explicit_line = (type(custom_sentence) == "string" and custom_sentence ~= "")
    if not is_explicit_line and not is_in_anime_folder(path) then return end

    local sentence = is_explicit_line and clean_sub_text(custom_sentence) or get_best_japanese_sentence()
    if not sentence or sentence == "" then
        show_osd("【Fushi】未检测到有效台词字幕", 2)
        return
    end

    local python_bin = get_python_bin()
    local miner_engine = get_miner_engine()
    local ctx = is_explicit_line and build_line_timing_context(custom_start, custom_end) or get_current_timing_context()
    ctx.sentence = sentence
    last_pick_ctx = ctx

    show_osd("【Fushi】正在拆解台词词汇: " .. sentence, 1.5)

    local args = { python_bin, miner_engine, "tokenize", sentence }
    if session_fushi_ready then
        table.insert(args, "--fast")
    end

    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args
    }, function(success, result)
        if not success or not result or result.status ~= 0 then
            show_osd("【Fushi】分词调用失败", 2)
            return
        end
        local data = utils.parse_json(result.stdout or "{}")
        if not data then return end
        if data.status == "fushi_not_running" then
            show_osd("【Fushi】客户端未在后台运行 (可按 Ctrl+Alt+F 手动调起)", 3)
            return
        end
        local candidates = data.candidates or {}
        if #candidates == 0 then
            show_osd("【Fushi】该句台词未识别到可制卡生词", 2)
            return
        end

        local items = {}
        local all_words = {}
        for idx, c in ipairs(candidates) do
            local w = c.word or ""
            table.insert(all_words, w)
            local reading_str = (c.reading and c.reading ~= "" and c.reading ~= w) and (" 【" .. c.reading .. "】") or ""
            local title_str = string.format("%d. %s%s", idx, w, reading_str)
            local hint_str = (c.brief and c.brief ~= "") and c.brief or (c.surface or "")
            table.insert(items, {
                title = title_str,
                hint = hint_str,
                value = { "script-message-to", mp.get_script_name(), "fushi-mine-specific", w }
            })
        end

        if #all_words > 1 then
            local top_words = {}
            for i = 1, math.min(3, #all_words) do
                table.insert(top_words, all_words[i])
            end
            table.insert(items, {
                title = string.format("★ 一键全部静默制卡 (前 %d 词)", #top_words),
                hint = table.concat(top_words, ", "),
                value = { "script-message-to", mp.get_script_name(), "fushi-mine-specific", table.concat(top_words, ",") }
            })
        end

        if from_sub_browser then
            local sub_cmd = (from_sub_browser == "secondary")
                and "subtitle_lines/list_secondary_subtitles"
                or "subtitle_lines/list_subtitles"
            table.insert(items, {
                title = "↩ 返回字幕浏览器",
                hint = "继续浏览其他台词",
                icon = "arrow_back",
                separator = true,
                value = { "script-binding", sub_cmd }
            })
        end

        local menu_payload = {
            type = "fushi_word_picker",
            title = "Fushi 台词拆解挑词: " .. sentence,
            items = items
        }
        local json_str = utils.format_json(menu_payload)
        mp.commandv("script-message-to", "uosc", "open-menu", json_str)
    end)
end

-- ==============================================================================
-- 3. 手动/快捷唤醒 Fushi 客户端 (按需调起)
-- ==============================================================================
local function launch_fushi()
    if (FUSHI_EXE ~= "" and not file_exists(FUSHI_EXE)) and (FUSHI_CLI ~= "" and not file_exists(FUSHI_CLI)) then
        show_osd("【Fushi】未找到 Fushi 客户端程序", 3)
        return
    end

    show_osd("【Fushi】正在启动/前置 Fushi 客户端...", 2)

    local python_bin = get_python_bin()
    local miner_engine = get_miner_engine()
    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = { python_bin, miner_engine, "launch_fushi" }
    }, function(success, result)
        if success then
            session_fushi_ready = true
            show_osd("【Fushi】客户端已就绪", 2)
        end
    end)
end

-- ==============================================================================
-- 4. 后台静默查词与入库 (保留 Ctrl+Alt+d 快捷查词，100% 零弹窗入库)
-- ==============================================================================
local function lookup_current_sub()
    local path = mp.get_property("path")
    if not path or not is_in_anime_folder(path) then
        return
    end

    local sentence = get_best_japanese_sentence()
    if not sentence or sentence == "" then
        show_osd("【Fushi】当前画面无文本字幕", 2)
        return
    end

    local python_bin = get_python_bin()
    local miner_engine = get_miner_engine()
    if not file_exists(miner_engine) then return end

    show_osd("【Fushi 静默搜词】" .. sentence, 1.5)

    local args = { python_bin, miner_engine, "lookup", sentence }
    if session_fushi_ready then
        table.insert(args, "--fast")
    end

    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args
    }, function(success, result)
        if success and result and result.status == 0 then
            show_osd("【Fushi】已在 Fushi 留存搜词历史: " .. sentence, 2.0)
        else
            show_osd("【Fushi】查词调用异常", 2.0)
        end
    end)
end

-- ==============================================================================
-- 5. 主动呼出 Anki 浏览器查看最近卡片 (按需调用，绝不打扰正常观影)
-- ==============================================================================
local function browse_anki_recent()
    local python_bin = get_python_bin()
    local miner_engine = get_miner_engine()
    if not file_exists(miner_engine) then return end

    local nids_str = (last_mined_note_ids and #last_mined_note_ids > 0)
        and table.concat(last_mined_note_ids, ",")
        or ""
    show_osd("【Anki】正在打开卡片浏览器...", 1.5)

    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = { python_bin, miner_engine, "browse", nids_str }
    }, function(success, result)
        if not success then
            show_osd("【Anki】打开浏览器失败", 2)
        end
    end)
end

-- ==============================================================================
-- 注册命令与按键绑定
-- ==============================================================================
mp.register_script_message("fushi-silent-mine", function() silent_mine_current_sub() end)
mp.register_script_message("fushi-pick-mine", function() interactive_pick_mine() end)
mp.register_script_message("fushi-pick-line", function(sentence, start_sec, end_sec, track_mode)
    interactive_pick_mine(sentence, start_sec, end_sec, track_mode or "primary")
end)
mp.register_script_message("fushi-mine-line", function(sentence, start_sec, end_sec)
    silent_mine_current_sub(sentence, start_sec, end_sec)
end)
mp.register_script_message("fushi-mine-specific", mine_specific_words)
mp.register_script_message("fushi-start", launch_fushi)
mp.register_script_message("fushi-lookup", lookup_current_sub)
mp.register_script_message("fushi-browse-recent", browse_anki_recent)

-- F8 专职强制绑定 Fushi 静默台词制卡 (全后台零弹窗、零焦点抢夺)
mp.add_forced_key_binding("F8", "fushi_silent_mine_key", silent_mine_current_sub)
-- F9 呼出 MPV 内部 uosc 交互挑词制卡面板 (同时保留 Shift+F8 作为兼容别名)
mp.add_forced_key_binding("F9", "fushi_pick_mine_key", interactive_pick_mine)
mp.add_key_binding("Shift+F8", "fushi_pick_mine_compat_key", interactive_pick_mine)
-- Ctrl+Alt+f 专职唤醒 Fushi 客户端
mp.add_key_binding("Ctrl+Alt+f", "fushi_start_key", launch_fushi)
-- Ctrl+Alt+d 主动呼出弹窗查词
mp.add_key_binding("Ctrl+Alt+d", "fushi_lookup_key", lookup_current_sub)
-- Ctrl+Alt+b 主动呼出 Anki 浏览最近生成的卡片
mp.add_key_binding("Ctrl+Alt+b", "fushi_browse_recent_key", browse_anki_recent)

msg.info("[fushi_bridge] MPV × Anki / Fushi 协同网桥已就绪 (F8 静默制卡 / F9 交互挑词制卡)")
