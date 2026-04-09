local function script_path()
  local info = debug.getinfo(1, "S")
  local source = info.source or ""
  if source:sub(1, 1) == "@" then
    source = source:sub(2)
  end
  return source
end

local function dirname(path)
  return path:match("^(.*)[/\\][^/\\]+$") or path
end

local function join_path(a, b)
  local sep = package.config:sub(1, 1)
  if a:sub(-1) == sep then
    return a .. b
  end
  return a .. sep .. b
end

local SCRIPT_DIR = dirname(script_path())
local PROJECT_ROOT = dirname(SCRIPT_DIR)
local BRIDGE_DIR = join_path(join_path(PROJECT_ROOT, "runtime"), "reaper_bridge")
local REQUEST_PATH = join_path(BRIDGE_DIR, "request.json")
local RESPONSE_PATH = join_path(BRIDGE_DIR, "response.json")
local STATE_PATH = join_path(BRIDGE_DIR, "state.json")
local ERROR_LOG_PATH = join_path(BRIDGE_DIR, "error.log")
local BRIDGE_VERSION = "1"

local last_request_id = ""
local last_status = {
  request_id = "",
  status = "idle",
  message = "Reaper bridge started.",
  changed = false,
}

local function ensure_bridge_dir()
  reaper.RecursiveCreateDirectory(BRIDGE_DIR, 0)
end

local function read_file(path)
  local handle = io.open(path, "rb")
  if not handle then
    return nil
  end
  local content = handle:read("*a")
  handle:close()
  return content
end

local function write_file(path, content)
  local handle = io.open(path, "wb")
  if not handle then
    return false
  end
  handle:write(content)
  handle:close()
  return true
end

local function append_file(path, content)
  local handle = io.open(path, "ab")
  if not handle then
    return false
  end
  handle:write(content)
  handle:close()
  return true
end

local function json_escape(value)
  local text = tostring(value or "")
  text = text:gsub("\\", "\\\\")
  text = text:gsub('"', '\\"')
  text = text:gsub("\r", "\\r")
  text = text:gsub("\n", "\\n")
  return text
end

local function json_extract_string(payload, field)
  local pattern = '"' .. field .. '"%s*:%s*"(.-)"'
  local value = payload:match(pattern)
  if not value then
    return nil
  end
  value = value:gsub('\\"', '"')
  value = value:gsub("\\\\", "\\")
  value = value:gsub("\\r", "\r")
  value = value:gsub("\\n", "\n")
  return value
end

local function utc_now_iso()
  return os.date("!%Y-%m-%dT%H:%M:%SZ")
end

local function normalize_note(note)
  if not note then
    return nil
  end
  local upper = note:upper():gsub("%s+", "")
  local aliases = {
    ["DB"] = "C#",
    ["EB"] = "D#",
    ["FB"] = "E",
    ["E#"] = "F",
    ["GB"] = "F#",
    ["AB"] = "G#",
    ["BB"] = "A#",
    ["CB"] = "B",
    ["B#"] = "C",
  }
  return aliases[upper] or upper
end

local function normalize_scale(scale)
  if not scale then
    return nil
  end
  local lower = scale:lower():gsub("%s+", "")
  local aliases = {
    ["maj"] = "major",
    ["min"] = "minor",
  }
  return aliases[lower] or lower
end

local function format_note(note)
  local normalized = normalize_note(note)
  return normalized
end

local function format_scale(scale)
  local normalized = normalize_scale(scale)
  if not normalized or normalized == "" then
    return normalized
  end
  return normalized:sub(1, 1):upper() .. normalized:sub(2)
end

local function scale_to_normalized(scale)
  local normalized = normalize_scale(scale)
  local values = {
    chromatic = 0.0,
    major = 1.0 / 14.0,
    minor = 2.0 / 14.0,
  }
  return values[normalized]
end

local function key_to_normalized(key)
  local normalized = normalize_note(key)
  local order = {
    C = 0,
    ["C#"] = 1,
    D = 2,
    ["D#"] = 3,
    E = 4,
    F = 5,
    ["F#"] = 6,
    G = 7,
    ["G#"] = 8,
    A = 9,
    ["A#"] = 10,
    B = 11,
  }
  local index = order[normalized]
  if index == nil then
    return nil
  end
  return index / 11.0
end

local function get_track_name(track)
  local _, name = reaper.GetTrackName(track, "")
  if name == "" then
    return "Unnamed track"
  end
  return name
end

local function get_formatted_param_value(track, fx_index, param_index)
  local _, value = reaper.TrackFX_GetFormattedParamValue(track, fx_index, param_index, "")
  return value
end

local function set_param_if_present(track, fx_index, param_index, normalized_value)
  if param_index ~= nil then
    reaper.TrackFX_SetParamNormalized(track, fx_index, param_index, normalized_value)
  end
end

local function get_param_normalized(track, fx_index, param_index)
  local value, _ = reaper.TrackFX_GetParamNormalized(track, fx_index, param_index)
  return value
end

local function discover_scale_normalized_value(track, fx_index, param_index, desired_scale)
  if param_index == nil then
    return nil
  end

  local original_value = get_param_normalized(track, fx_index, param_index)
  local discovered_value = nil
  for step = 0, 255 do
    local candidate = step / 255.0
    reaper.TrackFX_SetParamNormalized(track, fx_index, param_index, candidate)
    local formatted = get_formatted_param_value(track, fx_index, param_index)
    if normalize_scale(formatted) == desired_scale then
      discovered_value = candidate
      break
    end
  end
  reaper.TrackFX_SetParamNormalized(track, fx_index, param_index, original_value)
  return discovered_value
end

local function find_param_index(track, fx_index, desired_name)
  local param_count = reaper.TrackFX_GetNumParams(track, fx_index)
  for param_index = 0, param_count - 1 do
    local _, param_name = reaper.TrackFX_GetParamName(track, fx_index, param_index, "")
    if param_name == desired_name then
      return param_index
    end
  end
  return nil
end

local function find_autotune_fx()
  local selected_track = reaper.GetSelectedTrack(0, 0)
  local tracks_to_check = {}
  if selected_track then
    tracks_to_check[#tracks_to_check + 1] = selected_track
  end

  local total_tracks = reaper.CountTracks(0)
  for track_index = 0, total_tracks - 1 do
    local track = reaper.GetTrack(0, track_index)
    if track ~= selected_track then
      tracks_to_check[#tracks_to_check + 1] = track
    end
  end

  for _, track in ipairs(tracks_to_check) do
    local fx_count = reaper.TrackFX_GetCount(track)
    for fx_index = 0, fx_count - 1 do
      local _, fx_name = reaper.TrackFX_GetFXName(track, fx_index, "")
      if fx_name:find("Auto%-Tune Pro", 1, false) then
        return track, fx_index, fx_name
      end
    end
  end

  return nil, nil, nil
end

local function build_payload(parts)
  local ordered = {
    "{",
    '"bridge_running":true,',
    '"bridge_version":"' .. BRIDGE_VERSION .. '",',
    '"updated_at":"' .. json_escape(utc_now_iso()) .. '",',
    '"request_id":"' .. json_escape(parts.request_id or "") .. '",',
    '"status":"' .. json_escape(parts.status or "error") .. '",',
    '"message":"' .. json_escape(parts.message or "") .. '"',
  }

  if parts.changed ~= nil then
    ordered[#ordered + 1] = ',"changed":' .. tostring(parts.changed)
  end
  if parts.track_name then
    ordered[#ordered + 1] = ',"track_name":"' .. json_escape(parts.track_name) .. '"'
  end
  if parts.fx_name then
    ordered[#ordered + 1] = ',"fx_name":"' .. json_escape(parts.fx_name) .. '"'
  end
  if parts.target_key then
    ordered[#ordered + 1] = ',"target_key":"' .. json_escape(parts.target_key) .. '"'
  end
  if parts.target_key_display then
    ordered[#ordered + 1] = ',"target_key_display":"' .. json_escape(parts.target_key_display) .. '"'
  end
  if parts.target_scale then
    ordered[#ordered + 1] = ',"target_scale":"' .. json_escape(parts.target_scale) .. '"'
  end
  if parts.target_scale_display then
    ordered[#ordered + 1] = ',"target_scale_display":"' .. json_escape(parts.target_scale_display) .. '"'
  end
  if parts.previous_key then
    ordered[#ordered + 1] = ',"previous_key":"' .. json_escape(parts.previous_key) .. '"'
  end
  if parts.previous_key_display then
    ordered[#ordered + 1] = ',"previous_key_display":"' .. json_escape(parts.previous_key_display) .. '"'
  end
  if parts.previous_scale then
    ordered[#ordered + 1] = ',"previous_scale":"' .. json_escape(parts.previous_scale) .. '"'
  end
  if parts.previous_scale_display then
    ordered[#ordered + 1] = ',"previous_scale_display":"' .. json_escape(parts.previous_scale_display) .. '"'
  end
  if parts.current_key then
    ordered[#ordered + 1] = ',"current_key":"' .. json_escape(parts.current_key) .. '"'
  end
  if parts.current_key_display then
    ordered[#ordered + 1] = ',"current_key_display":"' .. json_escape(parts.current_key_display) .. '"'
  end
  if parts.current_scale then
    ordered[#ordered + 1] = ',"current_scale":"' .. json_escape(parts.current_scale) .. '"'
  end
  if parts.current_scale_display then
    ordered[#ordered + 1] = ',"current_scale_display":"' .. json_escape(parts.current_scale_display) .. '"'
  end

  ordered[#ordered + 1] = "}"
  return table.concat(ordered)
end

local function write_state(parts)
  local payload = build_payload(parts)
  write_file(STATE_PATH, payload)
  return payload
end

local function log_error(message)
  append_file(ERROR_LOG_PATH, "[" .. utc_now_iso() .. "] " .. tostring(message) .. "\n")
end

local function log_debug(message)
  append_file(ERROR_LOG_PATH, "[" .. utc_now_iso() .. "] DEBUG " .. tostring(message) .. "\n")
end

local function handle_request(request_id, target_key, target_scale)
  local track, fx_index, fx_name = find_autotune_fx()
  if not track then
    return {
      request_id = request_id,
      status = "error",
      message = "Could not find a running Auto-Tune Pro instance in Reaper.",
      changed = false,
    }
  end

  local track_name = get_track_name(track)
  local key_param = find_param_index(track, fx_index, "Key")
  local modern_scale_param = find_param_index(track, fx_index, "Modern Scale")
  local classic_scale_param = find_param_index(track, fx_index, "Scale")
  local scale_param = modern_scale_param or classic_scale_param

  if key_param == nil or scale_param == nil then
    return {
      request_id = request_id,
      status = "error",
      message = "Auto-Tune Pro key/scale parameters were not found.",
      changed = false,
      track_name = track_name,
      fx_name = fx_name,
    }
  end

  local previous_key = get_formatted_param_value(track, fx_index, key_param)
  local previous_scale = get_formatted_param_value(track, fx_index, scale_param)
  local previous_modern_scale = modern_scale_param and get_formatted_param_value(track, fx_index, modern_scale_param) or nil
  local previous_classic_scale = classic_scale_param and get_formatted_param_value(track, fx_index, classic_scale_param) or nil
  local desired_key = normalize_note(target_key)
  local desired_scale = normalize_scale(target_scale)
  local current_key = normalize_note(previous_key)
  local current_scale = normalize_scale(previous_scale)

  log_debug(
    "Before apply | key=" .. tostring(previous_key)
      .. " | scale=" .. tostring(previous_scale)
      .. " | modern=" .. tostring(previous_modern_scale)
      .. " | classic=" .. tostring(previous_classic_scale)
      .. " | target=" .. tostring(desired_key) .. " " .. tostring(desired_scale)
  )

  if current_key == desired_key and current_scale == desired_scale then
    return {
      request_id = request_id,
      status = "unchanged",
      message = "Auto-Tune Pro already matches the detected key.",
      changed = false,
      track_name = track_name,
      fx_name = fx_name,
      target_key = desired_key,
      target_key_display = target_key,
      target_scale = format_scale(desired_scale),
      target_scale_display = target_scale,
      previous_key = format_note(previous_key),
      previous_key_display = previous_key,
      previous_scale = format_scale(previous_scale),
      previous_scale_display = previous_scale,
      current_key = format_note(previous_key),
      current_key_display = previous_key,
      current_scale = format_scale(previous_scale),
      current_scale_display = previous_scale,
    }
  end

  local normalized_key = key_to_normalized(desired_key)
  local normalized_scale = scale_to_normalized(desired_scale)
  local normalized_modern_scale = discover_scale_normalized_value(track, fx_index, modern_scale_param, desired_scale)
  local normalized_classic_scale = discover_scale_normalized_value(track, fx_index, classic_scale_param, desired_scale)
  log_debug(
    "Scale mapping | generic=" .. tostring(normalized_scale)
      .. " | modern=" .. tostring(normalized_modern_scale)
      .. " | classic=" .. tostring(normalized_classic_scale)
  )
  if normalized_key == nil or (normalized_scale == nil and normalized_modern_scale == nil and normalized_classic_scale == nil) then
    return {
      request_id = request_id,
      status = "error",
      message = "Unsupported target key or scale for Auto-Tune Pro.",
      changed = false,
      track_name = track_name,
      fx_name = fx_name,
      target_key = desired_key,
      target_key_display = target_key,
      target_scale = format_scale(desired_scale),
      target_scale_display = target_scale,
      previous_key = format_note(previous_key),
      previous_key_display = previous_key,
      previous_scale = format_scale(previous_scale),
      previous_scale_display = previous_scale,
      current_key = format_note(previous_key),
      current_key_display = previous_key,
      current_scale = format_scale(previous_scale),
      current_scale_display = previous_scale,
    }
  end

  reaper.TrackFX_SetParamNormalized(track, fx_index, key_param, normalized_key)
  if normalized_modern_scale ~= nil then
    set_param_if_present(track, fx_index, modern_scale_param, normalized_modern_scale)
  end
  if normalized_classic_scale ~= nil then
    set_param_if_present(track, fx_index, classic_scale_param, normalized_classic_scale)
  end

  local applied_key = get_formatted_param_value(track, fx_index, key_param)
  local applied_scale = get_formatted_param_value(track, fx_index, scale_param)
  local applied_modern_scale = modern_scale_param and get_formatted_param_value(track, fx_index, modern_scale_param) or nil
  local applied_classic_scale = classic_scale_param and get_formatted_param_value(track, fx_index, classic_scale_param) or nil
  local applied_key_normalized = normalize_note(applied_key)
  local applied_scale_normalized = normalize_scale(applied_scale)
  local changed = not (normalize_note(previous_key) == applied_key_normalized and normalize_scale(previous_scale) == applied_scale_normalized)

  log_debug(
    "After apply | key=" .. tostring(applied_key)
      .. " | scale=" .. tostring(applied_scale)
      .. " | modern=" .. tostring(applied_modern_scale)
      .. " | classic=" .. tostring(applied_classic_scale)
      .. " | target=" .. tostring(desired_key) .. " " .. tostring(desired_scale)
  )

  if applied_key_normalized == desired_key and applied_scale_normalized == desired_scale then
    return {
      request_id = request_id,
      status = "applied",
      message = "Applied detected key to Auto-Tune Pro.",
      changed = changed,
      track_name = track_name,
      fx_name = fx_name,
      target_key = desired_key,
      target_key_display = target_key,
      target_scale = format_scale(desired_scale),
      target_scale_display = target_scale,
      previous_key = format_note(previous_key),
      previous_key_display = previous_key,
      previous_scale = format_scale(previous_scale),
      previous_scale_display = previous_scale,
      current_key = format_note(applied_key),
      current_key_display = applied_key,
      current_scale = format_scale(applied_scale),
      current_scale_display = applied_scale,
    }
  end

  return {
    request_id = request_id,
    status = "error",
    message = "Auto-Tune Pro did not report the requested key after applying parameters.",
    changed = changed,
    track_name = track_name,
    fx_name = fx_name,
    target_key = desired_key,
    target_key_display = target_key,
    target_scale = format_scale(desired_scale),
    target_scale_display = target_scale,
    previous_key = format_note(previous_key),
    previous_key_display = previous_key,
    previous_scale = format_scale(previous_scale),
    previous_scale_display = previous_scale,
    current_key = format_note(applied_key),
    current_key_display = applied_key,
    current_scale = format_scale(applied_scale),
    current_scale_display = applied_scale,
  }
end

local function process_once_inner()
  ensure_bridge_dir()

  local request_body = read_file(REQUEST_PATH)
  if request_body then
    local request_id = json_extract_string(request_body, "request_id")
    local target_key = json_extract_string(request_body, "target_key")
    local target_scale = json_extract_string(request_body, "target_scale")
    if request_id and request_id ~= "" and request_id ~= last_request_id then
      last_request_id = request_id
      local response = handle_request(request_id, target_key, target_scale)
      last_status = response
      local payload = build_payload(last_status)
      write_file(RESPONSE_PATH, payload)
      write_file(STATE_PATH, payload)
    end
  elseif last_status.request_id ~= "" then
    last_status = {
      request_id = "",
      status = "idle",
      message = "Reaper bridge is running and waiting for requests.",
      changed = false,
      track_name = last_status.track_name,
      fx_name = last_status.fx_name,
      current_key = last_status.current_key,
      current_scale = last_status.current_scale,
    }
  end

  write_state(last_status)
end

local function process_once()
  local ok, err = xpcall(
    process_once_inner,
    function(error_message)
      return debug.traceback(tostring(error_message), 2)
    end
  )
  if not ok then
    log_error(err)
    last_status = {
      request_id = last_request_id,
      status = "error",
      message = "Bridge runtime error. Check runtime/reaper_bridge/error.log.",
      changed = false,
    }
    write_state(last_status)
  end
  reaper.defer(process_once)
end

ensure_bridge_dir()
write_state(last_status)
process_once()
