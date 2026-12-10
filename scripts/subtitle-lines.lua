-- subtitle-lines 1.3.0 - Enhanced with interactive delay control & live sync
-- https://github.com/christoph-heinrich/mpv-subtitle-lines

local mp = require 'mp'
local utils = require 'mp.utils'
local script_name = mp.get_script_name()

local opts = {
    seek_offset = 0
}
(require 'mp.options').read_options(opts, script_name, function() end)

local SUB_SEEK_OFFSET = 0.01

local function split(str, pat, plain)
    local init = 1
    local r, i, find, sub = {}, 1, string.find, string.sub
    repeat
        local f0, f1 = find(str, pat, init, plain)
        r[i], i = sub(str, init, f0 and f0 - 1), i + 1
        init = f0 and f1 + 1 or 0
    until f0 == nil
    return r
end

local sub_strings_available = {
    primary = {
        lines = 'sub-lines',
        text = 'sub-text',
        start = 'sub-start',
        ['end'] = 'sub-end',
        visibility = 'sub-visibility',
        delay = 'sub-delay',
        step = 'primary',
        title = '主字幕台词浏览器',
    },
    secondary = {
        lines = 'secondary-sub-lines',
        text = 'secondary-sub-text',
        start = 'secondary-sub-start',
        ['end'] = 'secondary-sub-end',
        visibility = 'secondary-sub-visibility',
        delay = 'secondary-sub-delay',
        step = 'secondary',
        title = '副字幕台词浏览器',
    }
}

local sub_strings = sub_strings_available.primary

-- 前置声明所有本地函数，防止在跨函数调用或事件注册时遭遇 nil 报错
local show_subtitle_list
local sub_text_update
local sub_delay_update
local sync_playing_subtitle
local adjust_delay
local reset_delay
local persist_delay_to_file
local switch_sub_track
local close_menu
local acquire_subtitles
local get_active_sub_info

local function step_sub(val)
    if sub_strings.step == 'secondary' then
        mp.commandv('sub-step', val, 'secondary')
    else
        mp.commandv('sub-step', val)
    end
end

local function round_delay(val)
    return tonumber(string.format('%.2f', val)) or val
end

local function get_current_subtitle_lines()
    local start = mp.get_property_number(sub_strings.start)
    local stop = mp.get_property_number(sub_strings['end'])
    local text = mp.get_property(sub_strings.text)
    local lines = text and text:match('^[%s\n]*(.-)[%s\n]*$') or ''
    return start, stop, text, split(lines, '%s*\n%s*', false)
end

local function same_time(t1, t2)
    return math.abs(t1 - t2) < SUB_SEEK_OFFSET * 2
end

local function merge_subtitle_lines(prev_subs_visible, start, stop, lines)
    for _, subtitle in ipairs(prev_subs_visible) do
        if subtitle.stop >= start or same_time(subtitle.stop, start) then
            for i = #lines, 1, -1 do
                if lines[i] == subtitle.line then
                    table.remove(lines, i)
                    if start < subtitle.start then subtitle.start = start end
                    if stop > subtitle.stop then subtitle.stop = stop end
                end
            end
        end
    end
    return lines
end

local function fix_line_timing(prev_subs_visible, lines, start, prev_start)
    local start_approx = mp.get_property_number('time-pos', 0) - mp.get_property_number(sub_strings.delay, 0) - SUB_SEEK_OFFSET
    if start_approx - start > 0.1 then
        start = start_approx
    end
    for _, subtitle in ipairs(prev_subs_visible) do
        if subtitle.stop > start then
            local still_visible = false
            for _, line in ipairs(lines) do
                if subtitle.line == line then
                    still_visible = true
                    break
                end
            end
            if not still_visible then
                subtitle.stop = start
            end
        end
    end
    return start
end

local function parse_srt_time(h, m, s, ms)
    return tonumber(h) * 3600 + tonumber(m) * 60 + tonumber(s) + tonumber(ms) / 1000
end

local function parse_ass_time(h, m, s, cs)
    return tonumber(h) * 3600 + tonumber(m) * 60 + tonumber(s) + tonumber(cs) / 100
end

local function clean_subtitle_line_text(text)
    if not text then return '' end
    text = text:gsub('{[^}]*}', '')
    text = text:gsub('<[^>]+>', '')
    text = text:gsub('\\[Nnh]', '\n')
    text = text:gsub('\r', '')
    return text
end

-- 直接解析外挂文本字幕全片台词，避免受 mpv demuxer 缓存窗口或 sub-step 跨度限制
local function parse_external_subtitle_file(path)
    if not path or path == '' then return nil end
    local ext = path:match('%.([%w]+)$')
    if not ext then return nil end
    ext = ext:lower()
    if ext ~= 'srt' and ext ~= 'vtt' and ext ~= 'ass' and ext ~= 'ssa' then
        return nil
    end

    local f = io.open(path, 'rb')
    if not f then return nil end
    local content = f:read('*a')
    f:close()
    if not content or content == '' then return nil end
    -- 去除 UTF-8 BOM
    if content:sub(1, 3) == '\239\187\191' then
        content = content:sub(4)
    end
    -- 仅对 UTF-8 / ASCII 文本直接解析（若检测到 UTF-16 NULL 字节则回退 mpv 原生读取）
    if content:find('\0', 1, true) then
        return nil
    end

    local subs = {}
    if ext == 'ass' or ext == 'ssa' then
        local in_events = false
        local start_idx, end_idx, text_idx = 2, 3, 10
        for raw_line in content:gmatch('[^\r\n]+') do
            local trimmed = raw_line:match('^%s*(.-)%s*$')
            if trimmed:match('^%[Events%]') then
                in_events = true
            elseif trimmed:match('^%[') then
                in_events = false
            elseif in_events and trimmed:match('^Format%s*:') then
                local fields = split(trimmed:sub((trimmed:find(':') or 0) + 1), ',', true)
                for idx, field in ipairs(fields) do
                    local fn = field:match('^%s*(.-)%s*$'):lower()
                    if fn == 'start' then start_idx = idx
                    elseif fn == 'end' then end_idx = idx
                    elseif fn == 'text' then text_idx = idx end
                end
            elseif in_events and trimmed:match('^Dialogue%s*:') then
                local body = trimmed:sub((trimmed:find(':') or 0) + 1)
                local parts = {}
                local pos = 1
                for col = 1, text_idx - 1 do
                    local comma = body:find(',', pos, true)
                    if not comma then break end
                    parts[col] = body:sub(pos, comma - 1):match('^%s*(.-)%s*$')
                    pos = comma + 1
                end
                parts[text_idx] = body:sub(pos)
                local s_str, e_str, txt = parts[start_idx], parts[end_idx], parts[text_idx]
                if s_str and e_str and txt then
                    local sh, sm, ss, scs = s_str:match('(%d+):(%d+):(%d+)[%.,](%d+)')
                    local eh, em, es, ecs = e_str:match('(%d+):(%d+):(%d+)[%.,](%d+)')
                    if sh and eh then
                        local st = parse_ass_time(sh, sm, ss, scs:sub(1, 2))
                        local et = parse_ass_time(eh, em, es, ecs:sub(1, 2))
                        local cleaned = clean_subtitle_line_text(txt)
                        for _, l in ipairs(split(cleaned, '\n', true)) do
                            local cl = l:match('^%s*(.-)%s*$')
                            if cl ~= '' then
                                subs[#subs + 1] = { start = st, stop = et, line = cl }
                            end
                        end
                    end
                end
            end
        end
    else
        -- SRT / VTT
        local blocks = split(content:gsub('\r\n', '\n'):gsub('\r', '\n'), '\n\n', true)
        for _, block in ipairs(blocks) do
            local lines = split(block, '\n', true)
            local time_line_idx = nil
            local st, et = nil, nil
            for idx, l in ipairs(lines) do
                local sh, sm, ss, sms, eh, em, es, ems = l:match('(%d+):(%d+):(%d+)[%.,](%d+)%s*%-%->%s*(%d+):(%d+):(%d+)[%.,](%d+)')
                if sh and eh then
                    st = parse_srt_time(sh, sm, ss, sms)
                    et = parse_srt_time(eh, em, es, ems)
                    time_line_idx = idx
                    break
                else
                    local sm2, ss2, sms2, em2, es2, ems2 = l:match('(%d+):(%d+)[%.,](%d+)%s*%-%->%s*(%d+):(%d+)[%.,](%d+)')
                    if sm2 and em2 then
                        st = parse_srt_time(0, sm2, ss2, sms2)
                        et = parse_srt_time(0, em2, es2, ems2)
                        time_line_idx = idx
                        break
                    end
                end
            end
            if time_line_idx and st and et then
                for idx = time_line_idx + 1, #lines do
                    local cleaned = clean_subtitle_line_text(lines[idx])
                    for _, l in ipairs(split(cleaned, '\n', true)) do
                        local cl = l:match('^%s*(.-)%s*$')
                        if cl ~= '' then
                            subs[#subs + 1] = { start = st, stop = et, line = cl }
                        end
                    end
                end
            end
        end
    end

    if #subs > 0 then
        table.sort(subs, function(a, b) return a.start < b.start end)
        return subs
    end
    return nil
end

local function get_python_bin()
    local python_bin = mp.command_native({'expand-path', '~~/../python.exe'}) or 'python'
    if not utils.file_info(python_bin) then python_bin = 'python' end
    return python_bin
end

local function get_extractor_script()
    local script_path = mp.find_config_file('scripts/sub_and_cover_tools/extract_sub_lines.py')
    if script_path and utils.file_info(script_path) then
        return script_path
    end
    return mp.command_native({'expand-path', '~~/scripts/sub_and_cover_tools/extract_sub_lines.py'})
end

-- 通过 Python + FFmpeg 全量提取外挂/内封字幕全片台词（彻底规避 Windows ANSI 路径失败与 demuxer 缓存窗口截断）
local function extract_full_subtitles_via_helper(active_track)
    if not active_track then return nil end
    local python_bin = get_python_bin()
    local helper_script = get_extractor_script()
    if not utils.file_info(helper_script) then return nil end

    local args = { python_bin, helper_script }
    if active_track.external and active_track['external-filename'] and active_track['external-filename'] ~= '' then
        table.insert(args, '--ext')
        table.insert(args, active_track['external-filename'])
    else
        local video_path = mp.get_property('path')
        if not video_path or video_path == '' or video_path:match('^%a[%w+.-]*://') then
            return nil
        end
        table.insert(args, '--video')
        table.insert(args, video_path)
        if active_track['ff-index'] ~= nil then
            table.insert(args, '--ff-index')
            table.insert(args, tostring(active_track['ff-index']))
        end
        if active_track.id ~= nil then
            table.insert(args, '--sub-index')
            table.insert(args, tostring(active_track.id))
        end
        if active_track.codec and active_track.codec ~= '' then
            table.insert(args, '--codec')
            table.insert(args, tostring(active_track.codec))
        end
    end

    local res = mp.command_native({
        name = 'subprocess',
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args,
    })
    if not res or res.status ~= 0 or not res.stdout then
        return nil
    end

    local cache_path = res.stdout:match('^%s*(.-)%s*$')
    if not cache_path or cache_path == '' then
        return nil
    end

    local f = io.open(cache_path, 'rb')
    if not f then return nil end
    local raw = f:read('*a')
    f:close()
    if not raw or raw == '' then return nil end

    local parsed = utils.parse_json(raw)
    if type(parsed) == 'table' and #parsed > 0 then
        return parsed
    end
    return nil
end

acquire_subtitles = function()
    -- 1. 外挂文本字幕与内封文本字幕统一优先全量解析，确保全片任意时间跨度均完整可调
    local active_track = get_active_sub_info and get_active_sub_info()
    if active_track then
        local extracted = extract_full_subtitles_via_helper(active_track)
        if extracted and #extracted > 0 then
            return extracted
        end
        if active_track.external and active_track['external-filename'] then
            local parsed = parse_external_subtitle_file(active_track['external-filename'])
            if parsed and #parsed > 0 then
                return parsed
            end
        end
    end

    local subtitles = {}
    local lines = mp.get_property_native(sub_strings.lines)
    if lines then
        local i = 1
        for _, sub_line in ipairs(lines) do
            local start = sub_line.start
            local stop = sub_line['end']
            for _, line in ipairs(split(sub_line.text, '%s*\n%s*', false)) do
                subtitles[i] = {
                    start = start,
                    stop = stop,
                    line = line,
                }
                i = i + 1
            end
        end
    else
        local sub_delay = mp.get_property_number(sub_strings.delay, 0)
        local sub_visibility = mp.get_property_bool(sub_strings.visibility)
        mp.set_property_bool(sub_strings.visibility, false)

        mp.commandv('set', sub_strings.delay, mp.get_property_number('duration', 0) + 365 * 24 * 60 * 60)
        step_sub(1)

        local retry_delay = sub_delay
        while true do
            step_sub(-1)
            local delay = mp.get_property_number(sub_strings.delay)
            if retry_delay == delay then break end
            retry_delay = delay
        end

        local i = 0
        local prev_start = -1
        local prev_stop = -1
        local prev_text = nil
        local prev_subs_visible = {}

        retry_delay = nil
        while true do
            local start, stop, text, lines = get_current_subtitle_lines()
            if start and stop and text and (text ~= prev_text or start ~= prev_start or stop ~= prev_stop) then
                for j = #lines, 1, -1 do
                    if not lines[j]:find('[^%s]') then
                        table.remove(lines, j)
                    end
                end
                for j = 1, #lines do
                    for k = #lines, j + 1, -1 do
                        if lines[j] == lines[k] then
                            table.remove(lines, k)
                        end
                    end
                end

                local start_fixed = fix_line_timing(prev_subs_visible, lines, start, prev_start)
                merge_subtitle_lines(prev_subs_visible, start_fixed, stop, lines)

                for j = #prev_subs_visible, 1, -1 do
                    if prev_subs_visible[j].stop <= start_fixed then
                        table.remove(prev_subs_visible, j)
                    end
                end

                local j = #prev_subs_visible
                for _, line in ipairs(lines) do
                    i = i + 1
                    j = j + 1
                    local subtitle = {
                        start = start_fixed,
                        stop = stop,
                        line = line,
                    }
                    subtitles[i] = subtitle
                    prev_subs_visible[j] = subtitle
                end
            else
                local delay = mp.get_property_number(sub_strings.delay)
                if retry_delay == delay then break end
                retry_delay = delay
            end
            prev_start = start
            prev_stop = stop
            prev_text = text
            step_sub(1)
        end

        mp.set_property_number(sub_strings.delay, sub_delay)
        mp.set_property_bool(sub_strings.visibility, sub_visibility)
    end

    return subtitles
end

local function show_loading_indicator()
    local menu = {
        title = sub_strings.title,
        items = { {
            title = '加载中...',
            icon = 'spinner',
            italic = true,
            muted = true,
            selectable = false,
            value = 'ignore',
        } },
        type = 'subtitle-lines-loading',
    }
    local json = utils.format_json(menu)
    mp.commandv('script-message-to', 'uosc', 'open-menu', json)
end

local menu_open = false
local subtitles = nil

show_subtitle_list = function(subs, preserve_selection)
    if not subs then return end
    local delay = mp.get_property_number(sub_strings.delay, 0)
    local delay_str = string.format("%+.2fs", delay)
    local time = mp.get_property_number('time-pos', 0) + SUB_SEEK_OFFSET
    local seek_offset = opts.seek_offset

    local range_hint = ''
    if #subs > 0 then
        local first_t = mp.format_time(math.max(0, subs[1].start + delay))
        local last_t = mp.format_time(math.max(0, subs[#subs].stop + delay))
        range_hint = string.format(' | 共%d句 %s-%s', #subs, first_t, last_t)
    end

    local menu = {
        title = sub_strings.title .. ' [延迟: ' .. delay_str .. range_hint .. ']',
        items = {},
        type = 'subtitle-lines-list',
        keep_open = true,
        on_close = {
            'script-message-to',
            script_name,
            'uosc-menu-closed',
        },
        callback = { mp.get_script_name(), 'menu-event' },
        bind_keys = {
            ',', '.', '<', '>', '[', ']', '9', '0', '(', ')',
            'shift+,', 'shift+.', 'shift+<', 'shift+>',
            'ctrl+,', 'ctrl+.', 'alt+,', 'alt+.',
            'shift+[', 'shift+]', 'ctrl+[', 'ctrl+]',
            'r', 'ctrl+r', 'bs', 'space', 's', 'ctrl+s',
            'w', 'ctrl+w',
            'f8', 'f9', 'alt+f', 'alt+m',
            'alt+left', 'alt+right', 'tab'
        }
    }

    -- 顶部主次字幕快速切换与状态
    local is_primary = (sub_strings.step == 'primary')
    table.insert(menu.items, {
        title = is_primary and '🔀 切换至【次字幕台词】 [Tab]' or '🔀 切换至【主字幕台词】 [Tab]',
        hint = is_primary and '当前调节对象: 主字幕 · 每句右侧按钮可 Fushi 台词拆解 (F9) / 静默制卡 (F8)' or '当前调节对象: 次字幕 · 每句右侧按钮可 Fushi 台词拆解 (F9) / 静默制卡 (F8)',
        bold = true,
        keep_open = true,
        value = 'act:switch_sub_track',
        icon = 'swap_horiz',
    })

    -- 顶部状态与全跨度快速微调控件 (支持 ±0.1s / ±0.5s / ±1s / ±5s / ±10s)
    table.insert(menu.items, {
        title = string.format('⏱️ 延迟: %s  [ ,/. ±0.1s | Ctrl+,/. ±1s | Shift+[/] ±5s | Alt+,/. ±10s | s 对齐 | w 固化 | F9 拆词 | F8 制卡 ]', delay_str),
        hint = '点击台词跳转；右侧按钮支持 Fushi 台词拆解挑词、静默制卡与对齐当前画面',
        bold = true,
        keep_open = true,
        value = 'act:sync_playing',
        actions = {
            { name = 'minus_huge', icon = 'skip_previous', label = '-5s' },
            { name = 'minus_large', icon = 'replay_10', label = '-1s' },
            { name = 'minus_big', icon = 'fast_rewind', label = '-0.5s' },
            { name = 'minus_small', icon = 'chevron_left', label = '-0.1s' },
            { name = 'sync', icon = 'my_location', label = '对齐当前播放点' },
            { name = 'plus_small', icon = 'chevron_right', label = '+0.1s' },
            { name = 'plus_big', icon = 'fast_forward', label = '+0.5s' },
            { name = 'plus_large', icon = 'forward_10', label = '+1s' },
            { name = 'plus_huge', icon = 'skip_next', label = '+5s' },
            { name = 'save_to_file', icon = 'save', label = '💾 固化到字幕文件 [W]' },
            { name = 'reset', icon = 'refresh', label = '重置(0s)' },
        }
    })

    -- 分隔线
    table.insert(menu.items, {
        separator = true,
        selectable = false,
        value = 'noop',
    })

    local last_started_index = 0
    local last_active_index = nil

    for i, subtitle in ipairs(subs) do
        local effective_start = subtitle.start + delay
        local effective_stop = subtitle.stop + delay
        local has_started = effective_start <= time
        local has_ended = effective_stop < time
        local is_active = has_started and not has_ended
        local timespan = mp.format_time(math.max(0, effective_start)) .. '-' .. mp.format_time(math.max(0, effective_stop))

        local item_idx = #menu.items + 1
        menu.items[item_idx] = {
            title = subtitle.line,
            hint = timespan,
            active = is_active,
            keep_open = true,
            value = tostring(math.max(0, effective_start + seek_offset)),
            actions = {
                { name = 'fushi_pick_' .. i, icon = 'translate', label = 'Fushi 台词拆解挑词 (F9)' },
                { name = 'fushi_mine_' .. i, icon = 'library_add', label = 'Fushi/Anki 静默制卡 (F8)' },
                { name = 'sync_line_' .. i, icon = 'my_location', label = '将此句对齐到当前画面 (s)' }
            }
        }
        if has_started then
            last_started_index = item_idx
        end
        if is_active then
            last_active_index = item_idx
        end
    end

    if not preserve_selection then
        menu.selected_index = last_active_index or
            (last_started_index > 0 and (menu.items[last_started_index + 1] and last_started_index + 1 or last_started_index)) or 1
    end

    local json = utils.format_json(menu)
    if menu_open then
        mp.commandv('script-message-to', 'uosc', 'update-menu', json)
    else
        mp.commandv('script-message-to', 'uosc', 'open-menu', json)
    end
    menu_open = true
end

switch_sub_track = function()
    if sub_strings.step == 'primary' then
        sub_strings = sub_strings_available.secondary
    else
        sub_strings = sub_strings_available.primary
    end
    mp.unobserve_property(sub_text_update)
    mp.unobserve_property(sub_delay_update)
    mp.observe_property(sub_strings.text, 'string', sub_text_update)
    mp.observe_property(sub_strings.delay, 'number', sub_delay_update)
    subtitles = acquire_subtitles()
    if show_subtitle_list then
        show_subtitle_list(subtitles, false)
    end
end

close_menu = function()
    mp.commandv('script-message-to', 'uosc', 'close-menu', 'subtitle-lines-list')
end

adjust_delay = function(delta)
    local cur = mp.get_property_number(sub_strings.delay, 0)
    local new_delay = round_delay(cur + delta)
    mp.set_property_number(sub_strings.delay, new_delay)
    mp.osd_message(string.format('字幕延迟: %+.2fs', new_delay), 1.5)
end

reset_delay = function()
    mp.set_property_number(sub_strings.delay, 0)
    mp.osd_message('字幕延迟已重置: 0.00s', 1.5)
end

get_active_sub_info = function()
    local track_list = mp.get_property_native('track-list') or {}
    local current_sid = mp.get_property_number(sub_strings.step == 'secondary' and 'secondary-sid' or 'sid', 0)
    for _, track in ipairs(track_list) do
        if track.type == 'sub' and track.id == current_sid then
            return track
        end
    end
    return nil
end

persist_delay_to_file = function()
    local track = get_active_sub_info()
    if not track then
        mp.osd_message('未检测到有效的活动字幕轨', 2)
        return
    end

    local current_delay = round_delay(mp.get_property_number(sub_strings.delay, 0))
    if math.abs(current_delay) < 0.001 then
        mp.osd_message('当前字幕延迟为 0.00s，无需写入文件', 1.5)
        return
    end

    if not track.external or not track['external-filename'] then
        mp.osd_message('⚠️ 当前为视频内置字幕，无法直接修改文本文件\n已保留播放器延迟设置', 3)
        return
    end

    local sub_file = track['external-filename']
    local python_bin = mp.command_native({'expand-path', '~~/../python.exe'}) or 'python'
    if not utils.file_info(python_bin) then python_bin = 'python' end
    local script_path = mp.find_config_file('scripts/sub_and_cover_tools/shift_sub_delay.py')
    if not script_path or not utils.file_info(script_path) then
        script_path = mp.command_native({'expand-path', '~~/scripts/sub_and_cover_tools/shift_sub_delay.py'})
    end

    mp.osd_message(string.format('正在将延迟 %+.2fs 直接写入字幕文件...', current_delay), 2)

    local res = mp.command_native({
        name = 'subprocess',
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = { python_bin, script_path, sub_file, tostring(current_delay) }
    })

    if res and res.status == 0 then
        mp.set_property_number(sub_strings.delay, 0)
        mp.commandv('sub-reload')
        mp.osd_message(string.format('✅ 已成功将延迟直接写入字幕文件!\n%s\n播放延迟已归零 (0.00s)', sub_file), 3.5)
        subtitles = acquire_subtitles()
        show_subtitle_list(subtitles)
    else
        local err = (res and res.stderr and res.stderr ~= '') and res.stderr or (res and res.stdout) or '未知错误'
        mp.osd_message('❌ 写入字幕文件失败: ' .. tostring(err), 3)
    end
end

local function sync_subtitle_to_current_time(raw_sub_start)
    if not raw_sub_start then return end
    local play_time = mp.get_property_number('time-pos', 0)
    local new_delay = round_delay(play_time - raw_sub_start)
    mp.set_property_number(sub_strings.delay, new_delay)
    local track = get_active_sub_info()
    if track and track.external then
        mp.osd_message(string.format('🎯 已对齐台词! 延迟设为: %+.2fs\n[提示: 按 W 键可直接将延迟写入字幕文件]', new_delay), 2.5)
    else
        mp.osd_message(string.format('🎯 已对齐台词! 延迟设为: %+.2fs', new_delay), 2)
    end
    show_subtitle_list(subtitles)
end

sync_playing_subtitle = function()
    local play_time = mp.get_property_number('time-pos', 0)
    local delay = mp.get_property_number(sub_strings.delay, 0)
    if not subtitles or #subtitles == 0 then return end
    local nearest = nil
    local min_dist = 1e9
    for _, s in ipairs(subtitles) do
        local dist = math.abs((s.start + delay) - play_time)
        if dist < min_dist then
            min_dist = dist
            nearest = s
        end
    end
    if nearest then
        sync_subtitle_to_current_time(nearest.start)
    end
end

sub_text_update = function()
    if menu_open and subtitles then
        show_subtitle_list(subtitles, true)
    end
end

sub_delay_update = function()
    if menu_open and subtitles then
        show_subtitle_list(subtitles, true)
    end
end

mp.add_key_binding(nil, 'list_subtitles', function()
    if menu_open then
        close_menu()
        return
    end
    sub_strings = sub_strings_available.primary
    show_loading_indicator()
    subtitles = acquire_subtitles()
    show_subtitle_list(subtitles)
    mp.observe_property(sub_strings.text, 'string', sub_text_update)
    mp.observe_property(sub_strings.delay, 'number', sub_delay_update)
end)

mp.add_key_binding(nil, 'list_secondary_subtitles', function()
    if menu_open then
        close_menu()
        return
    end
    sub_strings = sub_strings_available.secondary
    show_loading_indicator()
    subtitles = acquire_subtitles()
    show_subtitle_list(subtitles)
    mp.observe_property(sub_strings.text, 'string', sub_text_update)
    mp.observe_property(sub_strings.delay, 'number', sub_delay_update)
end)

mp.register_script_message('uosc-menu-closed', function()
    subtitles = nil
    menu_open = false
    mp.unobserve_property(sub_text_update)
    mp.unobserve_property(sub_delay_update)
end)

local function trigger_fushi_for_line(sub_idx, mode)
    if not sub_idx or not subtitles or not subtitles[sub_idx] then return end
    local sub = subtitles[sub_idx]
    local delay = mp.get_property_number(sub_strings.delay, 0)
    local eff_start = math.max(0, (sub.start or 0) + delay)
    local eff_stop = math.max(eff_start, (sub.stop or eff_start) + delay)
    if mode == 'pick' then
        mp.commandv(
            'script-message-to', 'fushi_bridge', 'fushi-pick-line',
            tostring(sub.line or ''),
            string.format('%.3f', eff_start),
            string.format('%.3f', eff_stop),
            tostring(sub_strings.step or 'primary')
        )
    else
        mp.commandv(
            'script-message-to', 'fushi_bridge', 'fushi-mine-line',
            tostring(sub.line or ''),
            string.format('%.3f', eff_start),
            string.format('%.3f', eff_stop)
        )
    end
end

mp.register_script_message('menu-event', function(json)
    local event = utils.parse_json(json)
    if not event then return end

    if event.type == 'activate' then
        local action = event.action
        if action then
            if action == 'minus_huge' then
                adjust_delay(-5.0)
            elseif action == 'minus_large' then
                adjust_delay(-1.0)
            elseif action == 'minus_big' then
                adjust_delay(-0.5)
            elseif action == 'minus_small' then
                adjust_delay(-0.1)
            elseif action == 'plus_small' then
                adjust_delay(0.1)
            elseif action == 'plus_big' then
                adjust_delay(0.5)
            elseif action == 'plus_large' then
                adjust_delay(1.0)
            elseif action == 'plus_huge' then
                adjust_delay(5.0)
            elseif action == 'reset' then
                reset_delay()
            elseif action == 'sync' then
                sync_playing_subtitle()
            elseif action == 'save_to_file' then
                persist_delay_to_file()
            elseif action:find('^fushi_pick_') then
                local sub_idx = tonumber(action:sub(12))
                trigger_fushi_for_line(sub_idx, 'pick')
            elseif action:find('^fushi_mine_') then
                local sub_idx = tonumber(action:sub(12))
                trigger_fushi_for_line(sub_idx, 'mine')
            elseif action:find('^sync_line_') then
                local sub_idx = tonumber(action:sub(11))
                if sub_idx and subtitles and subtitles[sub_idx] then
                    sync_subtitle_to_current_time(subtitles[sub_idx].start)
                end
            end
        else
            local val = tostring(event.value or '')
            if val == 'act:switch_sub_track' or action == 'switch_track' then
                switch_sub_track()
            elseif val == 'act:sync_playing' then
                sync_playing_subtitle()
            elseif val ~= 'noop' and val ~= 'ignore' and val ~= '' then
                local seek_time = tonumber(val)
                if seek_time then
                    mp.commandv('seek', seek_time, 'absolute+exact')
                    show_subtitle_list(subtitles, true)
                end
            end
        end
        -- Menu explicitly remains open!

    elseif event.type == 'key' then
        local key_id = event.id or event.key
        if key_id == 'tab' then
            switch_sub_track()
            return
        end
        if key_id == 'f9' or key_id == 'alt+f' then
            if event.selected_item and event.selected_item.index then
                local sub_idx = event.selected_item.index - 3
                if sub_idx >= 1 and subtitles and subtitles[sub_idx] then
                    trigger_fushi_for_line(sub_idx, 'pick')
                end
            end
            return
        elseif key_id == 'f8' or key_id == 'alt+m' then
            if event.selected_item and event.selected_item.index then
                local sub_idx = event.selected_item.index - 3
                if sub_idx >= 1 and subtitles and subtitles[sub_idx] then
                    trigger_fushi_for_line(sub_idx, 'mine')
                end
            end
            return
        end
        if key_id == ',' or key_id == '<' or key_id == '[' then
            adjust_delay(-0.1)
        elseif key_id == '.' or key_id == '>' or key_id == ']' then
            adjust_delay(0.1)
        elseif key_id == 'shift+,' or key_id == 'shift+<' then
            adjust_delay(-0.05)
        elseif key_id == 'shift+.' or key_id == 'shift+>' then
            adjust_delay(0.05)
        elseif key_id == 'ctrl+,' or key_id == 'ctrl+[' then
            adjust_delay(-1.0)
        elseif key_id == 'ctrl+.' or key_id == 'ctrl+]' then
            adjust_delay(1.0)
        elseif key_id == 'shift+[' then
            adjust_delay(-5.0)
        elseif key_id == 'shift+]' then
            adjust_delay(5.0)
        elseif key_id == 'alt+,' then
            adjust_delay(-10.0)
        elseif key_id == 'alt+.' then
            adjust_delay(10.0)
        elseif key_id == '9' or key_id == '(' then
            adjust_delay(-0.1)
        elseif key_id == '0' or key_id == ')' then
            adjust_delay(0.1)
        elseif key_id == 'r' or key_id == 'ctrl+r' or key_id == 'bs' then
            reset_delay()
        elseif key_id == 'w' or key_id == 'ctrl+w' then
            persist_delay_to_file()
        elseif key_id == 's' or key_id == 'ctrl+s' then
            if event.selected_item and event.selected_item.index then
                local idx = event.selected_item.index
                -- 顶部共有 3 项控制栏（切换轨道、延迟条、分隔线），字幕台词从第 4 项开始
                local sub_idx = idx - 3
                if sub_idx >= 1 and subtitles and subtitles[sub_idx] then
                    sync_subtitle_to_current_time(subtitles[sub_idx].start)
                else
                    sync_playing_subtitle()
                end
            else
                sync_playing_subtitle()
            end
        elseif key_id == 'space' then
            mp.commandv('cycle', 'pause')
        elseif key_id == 'alt+left' then
            mp.commandv('sub-seek', -1)
        elseif key_id == 'alt+right' then
            mp.commandv('sub-seek', 1)
        end
    end
end)

mp.register_event('start-file', function()
    close_menu()
end)

mp.register_event('end-file', function()
    close_menu()
end)
