-- lulzycast_subtitles.lua: send the subtitles of the file a Media Source plays to
-- Lulzycast, which puts them on the channel's teletext subtitle page (888), also
-- seen as a subtitle track in VLC, Kodi, tvheadend and the like.
--
-- OBS: Tools -> Scripts -> + -> this file, then fill in the settings.
-- For every file the Media Source plays it looks for a subtitle file next to it
-- (film.srt, film.en.srt, film.eng.srt), or in the subtitles folder if one is set.
-- With "Extract" ticked and no .srt found, ffmpeg takes the first text subtitle
-- track out of the video. When a file starts, and every 30 s while it plays, the
-- whole .srt and the position are sent; the server does the timing.
-- Translations: if the channel has more subtitle languages (e.g. de, pl, pt on its card),
-- film.de.srt, film.pl.srt, ... next to film.srt (or in the subtitles folder) are sent
-- with it and go out as more languages of the subtitle track.
-- Uses curl (part of Windows 10 and 11), started without a window.

obs = obslua

local S = {
    source = "", url = "", channel = "", key = "", folder = "",
    extract = true, ffmpeg = "ffmpeg", every = 30,
}
local st = { file = nil, last_send = 0, last_pos = 0, playing = false,
             tried = {}, last_resp = "", srt_for = {}, said = {}, sent_at = nil,
             langs = {} }   -- the channel's translations, from the server's answer

local WIN = package.config:sub(1, 1) == "\\"
local TMP = (WIN and (os.getenv("TEMP") or "C:\\Windows\\Temp") or "/tmp")
local SEP = WIN and "\\" or "/"
local RESP = TMP .. SEP .. "lulzycast_subtitles_resp.txt"
local BODY = TMP .. SEP .. "lulzycast_subtitles_body.srt"
local NULL = WIN and "NUL" or "/dev/null"

local function log(msg) obs.script_log(obs.LOG_INFO, msg) end
local function once(msg)   -- the same problem is logged once per file, not every second
    if not st.said[msg] then st.said[msg] = true; log(msg) end
end

local function where()     -- the panel address without a password in it
    return (S.url:gsub("//[^/@]*@", "//"))
end

-- ---------------------------------------------------------------- run a program (no window)
local spawn
if WIN then
    local ffi = require("ffi")
    pcall(ffi.cdef, [[
typedef struct { uint32_t cb; void* r1; void* desk; void* title; uint32_t x, y, w, h, cx, cy, fill, flags;
                 uint16_t show, r2; void* r3; void* in; void* out; void* err; } LZSUB_SI;
typedef struct { void* proc; void* thread; uint32_t pid; uint32_t tid; } LZSUB_PI;
int CreateProcessW(const uint16_t*, uint16_t*, void*, void*, int, uint32_t, void*, const uint16_t*, LZSUB_SI*, LZSUB_PI*);
int CloseHandle(void*);
int MultiByteToWideChar(unsigned int, uint32_t, const char*, int, uint16_t*, int);
]])
    local function wide(s)
        local n = ffi.C.MultiByteToWideChar(65001, 0, s, -1, nil, 0)
        local buf = ffi.new("uint16_t[?]", n)
        ffi.C.MultiByteToWideChar(65001, 0, s, -1, buf, n)
        return buf
    end
    spawn = function(args)
        local parts = {}
        for i, a in ipairs(args) do parts[i] = '"' .. a:gsub('"', '\\"') .. '"' end
        local si, pi = ffi.new("LZSUB_SI"), ffi.new("LZSUB_PI")
        si.cb = ffi.sizeof(si)
        -- CREATE_NO_WINDOW
        if ffi.C.CreateProcessW(nil, wide(table.concat(parts, " ")), nil, nil, 0, 0x08000000, nil, nil, si, pi) == 0 then
            log("could not start " .. args[1] .. " (is it installed / in PATH?)")
            return
        end
        ffi.C.CloseHandle(pi.thread)
        ffi.C.CloseHandle(pi.proc)
    end
else
    spawn = function(args)
        local parts = {}
        for i, a in ipairs(args) do parts[i] = "'" .. a:gsub("'", "'\\''") .. "'" end
        os.execute(table.concat(parts, " ") .. " >/dev/null 2>&1 &")
    end
end

-- ---------------------------------------------------------------- helpers
local function urlenc(s)
    return (s:gsub("[^%w%-%._~]", function(c) return string.format("%%%02X", c:byte()) end))
end

local function basename(p) return p:match("([^/\\]+)$") or p end
local function stem(p) return (p:gsub("%.[^./\\]*$", "")) end

local function find_srt(path)
    if st.srt_for[path] and obs.os_file_exists(st.srt_for[path]) then return st.srt_for[path] end
    local names = {}
    for _, suf in ipairs({ ".srt", ".en.srt", ".eng.srt" }) do
        if S.folder ~= "" then table.insert(names, S.folder .. SEP .. stem(basename(path)) .. suf) end
        table.insert(names, stem(path) .. suf)
    end
    table.insert(names, TMP .. SEP .. "lulzycast_sub_" .. urlenc(stem(basename(path))) .. ".srt")
    for _, n in ipairs(names) do
        if obs.os_file_exists(n) then st.srt_for[path] = n; return n end
    end
    once("no subtitles for " .. basename(path) .. ": looked for " .. table.concat(names, ", ", 1, #names - 1))
    if S.extract and not st.tried[path] then
        st.tried[path] = true
        local out = names[#names]
        log("no .srt for " .. basename(path) .. ": extracting the subtitle track with ffmpeg")
        spawn({ S.ffmpeg, "-nostdin", "-v", "error", "-y", "-i", path, "-map", "0:s:0", "-c:s", "srt", out })
    end
    return nil
end

local function find_translation(path, lang)
    local names = {}
    if S.folder ~= "" then table.insert(names, S.folder .. SEP .. stem(basename(path)) .. "." .. lang .. ".srt") end
    table.insert(names, stem(path) .. "." .. lang .. ".srt")
    for _, n in ipairs(names) do
        if obs.os_file_exists(n) then return n end
    end
    return nil
end

local function endpoint()
    local u = S.url
    if u:sub(-1) ~= "/" then u = u .. "/" end
    return u .. "api/subtitles?channel=" .. urlenc(S.channel)
end

local function send(path, pos)
    if S.url == "" or S.channel == "" or S.key == "" then
        once("fill in the panel address, channel id and subtitle key in the script settings")
        return
    end
    local args = { "curl", "-s", "-m", "20", "-o", RESP, "-H", "X-Subtitle-Key: " .. S.key }
    local url = endpoint()
    if path then
        local srt = find_srt(path)
        if not srt then return end   -- extraction running, or nothing to send
        local data = obs.os_quick_read_utf8_file(srt)
        if not data or #data == 0 then return end
        obs.os_quick_write_utf8_file(BODY, data, #data, false)
        if st.announce then
            st.announce = false
            local _, n = data:gsub("%-%->", "")
            log("sending " .. n .. " line(s) from " .. basename(srt) .. " to " .. where() ..
                " (channel " .. S.channel .. ")")
        end
        url = url .. "&pos=" .. math.floor(pos) .. "&file=" .. urlenc(basename(path))
        table.insert(args, "-H"); table.insert(args, "Content-Type: application/x-subrip")
        table.insert(args, "--data-binary"); table.insert(args, "@" .. BODY)
        -- the translations, in the same curl run right after the original (--next)
        local found, missing = {}, {}
        for _, lang in ipairs(st.langs) do
            local t = find_translation(path, lang)
            local td = t and obs.os_quick_read_utf8_file(t)
            if td and #td > 0 then
                local tb = TMP .. SEP .. "lulzycast_subtitles_body." .. lang .. ".srt"
                obs.os_quick_write_utf8_file(tb, td, #td, false)
                table.insert(args, url); url = nil
                for _, a in ipairs({ "--next", "-s", "-m", "20", "-o", NULL, "-H", "X-Subtitle-Key: " .. S.key,
                                     "-H", "Content-Type: application/x-subrip", "--data-binary", "@" .. tb }) do
                    table.insert(args, a)
                end
                url = endpoint() .. "&pos=" .. math.floor(pos) .. "&file=" .. urlenc(basename(path)) .. "&lang=" .. lang
                table.insert(found, lang)
            else
                table.insert(missing, stem(basename(path)) .. "." .. lang .. ".srt")
            end
        end
        if #st.langs > 0 then
            once("translations for " .. basename(path) .. ": " .. (#found > 0 and table.concat(found, ", ") or "none") ..
                 (#missing > 0 and (" (no " .. table.concat(missing, ", ") .. ")") or ""))
        end
    else
        url = url .. "&stop=1"
        table.insert(args, "-d"); table.insert(args, "")
    end
    table.insert(args, url)
    os.remove(RESP)
    spawn(args)
    st.last_send, st.sent_at = os.time(), os.time()
end

local function check_resp()
    local r = obs.os_quick_read_utf8_file(RESP)
    if r and r ~= "" then
        st.sent_at = nil
        if r ~= st.last_resp then st.last_resp = r; log("server: " .. r) end
        local l = r:match('"languages"%s*:%s*%[([^%]]*)%]')
        if l then
            local langs = {}
            for code in l:gmatch('"([%a][%a])"') do table.insert(langs, code) end
            st.langs = langs
        end
    elseif st.sent_at and os.time() - st.sent_at > 25 then
        st.sent_at = nil
        log("no answer from " .. where() .. " (address, password or network?)")
    end
end

-- ---------------------------------------------------------------- the loop (every second)
local function tick()
    check_resp()
    local src = obs.obs_get_source_by_name(S.source)
    if src == nil then
        once("no source called '" .. S.source .. "': pick the Media Source in the script settings")
        return
    end
    local playing = obs.obs_source_media_get_state(src) == obs.OBS_MEDIA_STATE_PLAYING
    local pos = obs.obs_source_media_get_time(src)
    local settings = obs.obs_source_get_settings(src)
    local file = obs.obs_data_get_string(settings, "local_file")
    obs.obs_data_release(settings)
    obs.obs_source_release(src)
    if playing and file == "" then
        once("'" .. S.source .. "' isn't playing a local file (only a Media Source with a local file works)")
    end
    if playing and file ~= "" then
        local restarted = pos + 2000 < st.last_pos       -- looped back to the start
        if file ~= st.file or restarted or not st.playing or os.time() - st.last_send >= S.every then
            if file ~= st.file then
                log("playing " .. basename(file))
                st.said, st.last_resp, st.announce = {}, "", true
                os.remove(RESP)   -- the last file's answer is not this one's
            end
            st.file = file
            send(file, pos)
        end
        st.last_pos, st.playing = pos, true
    elseif st.playing then
        st.playing, st.file, st.last_pos = false, nil, 0
        send(nil)    -- stopped: clear the page
    end
end

-- ---------------------------------------------------------------- OBS script API
function script_description()
    return "Sends the subtitles of what a Media Source plays to Lulzycast (teletext page 888 and a subtitle track). " ..
           "Settings: the panel address, the channel id and the subtitle key from the channel's card."
end

function script_properties()
    local p = obs.obs_properties_create()
    local list = obs.obs_properties_add_list(p, "source", "Media Source", obs.OBS_COMBO_TYPE_EDITABLE, obs.OBS_COMBO_FORMAT_STRING)
    local sources = obs.obs_enum_sources()
    if sources then
        for _, s in ipairs(sources) do
            if obs.obs_source_get_unversioned_id(s) == "ffmpeg_source" then
                local n = obs.obs_source_get_name(s)
                obs.obs_property_list_add_string(list, n, n)
            end
        end
        obs.source_list_release(sources)
    end
    obs.obs_properties_add_text(p, "url", "Panel address (e.g. https://user:pass@server/panel/)", obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(p, "channel", "Channel id", obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(p, "key", "Subtitle key", obs.OBS_TEXT_PASSWORD)
    obs.obs_properties_add_path(p, "folder", "Subtitles folder (empty = next to the video)", obs.OBS_PATH_DIRECTORY, nil, nil)
    obs.obs_properties_add_bool(p, "extract", "Extract the subtitle track from the video if there's no .srt (needs ffmpeg)")
    obs.obs_properties_add_text(p, "ffmpeg", "ffmpeg program", obs.OBS_TEXT_DEFAULT)
    return p
end

function script_defaults(s)
    obs.obs_data_set_default_bool(s, "extract", true)
    obs.obs_data_set_default_string(s, "ffmpeg", "ffmpeg")
end

function script_update(s)
    S.source = obs.obs_data_get_string(s, "source")
    S.url = obs.obs_data_get_string(s, "url")
    S.channel = obs.obs_data_get_string(s, "channel")
    S.key = obs.obs_data_get_string(s, "key")
    S.folder = obs.obs_data_get_string(s, "folder")
    S.extract = obs.obs_data_get_bool(s, "extract")
    S.ffmpeg = obs.obs_data_get_string(s, "ffmpeg")
    st.last_send, st.said = 0, {}   -- send again with the new settings
    log("settings: source '" .. S.source .. "', channel '" .. S.channel .. "'")
end

function script_load(s)
    obs.timer_add(tick, 1000)
end

function script_unload()
    obs.timer_remove(tick)
end
