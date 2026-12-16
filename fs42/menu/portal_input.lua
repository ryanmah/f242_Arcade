-- FieldStation42: forward input on mpv's window to the in-window web portal.
--
-- In Steam Deck Game Mode the web portal is drawn into mpv (overlay-add), so
-- mpv's window is the one that receives clicks, touches (gamescope delivers
-- them as a mouse), the wheel and typing from the on-screen keyboard.  While
-- the portal is up the player sends "script-message fs42-portal on"; this
-- script then takes those inputs with forced bindings (so mpv's own double
-- click / wheel / right click actions stay out of the way) and broadcasts
-- each one as
--
--     script-message fs42-portal-input <json>
--
-- which the player pushes onto the state bus for the menu process.

local utils = require 'mp.utils'

local active = false
local bound = {}
local pending_move = nil
local move_timer = nil
local saved_autohide = nil

local function send(event)
    mp.commandv("script-message", "fs42-portal-input", utils.format_json(event))
end

local function position()
    local pos = mp.get_property_native("mouse-pos")
    if pos and pos.x then
        return pos.x, pos.y
    end
    local x, y = mp.get_mouse_pos()
    return x or 0, y or 0
end

local function bind(key, name, fn, complex)
    mp.add_forced_key_binding(key, name, fn, {complex = complex, repeatable = not complex})
    bound[#bound + 1] = name
end

local function button(which)
    return function(e)
        local x, y = position()
        if e.event == "down" or e.event == "up" then
            send({t = e.event, b = which, x = x, y = y})
        elseif e.event == "press" then
            send({t = "down", b = which, x = x, y = y})
            send({t = "up", b = which, x = x, y = y})
        end
    end
end

local function wheel(dx, dy)
    return function()
        local x, y = position()
        send({t = "wheel", dx = dx, dy = dy, x = x, y = y})
    end
end

local function key(name, mods)
    return function(e)
        if e.event == "up" then return end
        send({t = "key", k = name, mods = mods or ""})
    end
end

local NAMED = {"BS", "DEL", "ENTER", "KP_ENTER", "TAB", "LEFT", "RIGHT", "UP", "DOWN",
               "HOME", "END", "PGUP", "PGDWN", "ESC", "SPACE"}
local CTRL = {"a", "c", "v", "x", "z", "y"}

local function on_move(_, pos)
    if not active or not pos then return end
    pending_move = {t = "move", x = pos.x, y = pos.y}
end

local function activate()
    if active then return end
    active = true
    bind("MBTN_LEFT", "fs42-portal-left", button("left"), true)
    bind("MBTN_RIGHT", "fs42-portal-right", button("right"), true)
    bind("MBTN_MID", "fs42-portal-middle", button("middle"), true)
    -- Swallow the double click (mpv toggles fullscreen); the two clicks
    -- that make it up have already been sent.
    bind("MBTN_LEFT_DBL", "fs42-portal-dbl", function() end, false)
    bind("MBTN_BACK", "fs42-portal-back", function() send({t = "key", k = "ESC"}) end, false)
    bind("WHEEL_UP", "fs42-portal-wheel-up", wheel(0, -1), false)
    bind("WHEEL_DOWN", "fs42-portal-wheel-down", wheel(0, 1), false)
    bind("WHEEL_LEFT", "fs42-portal-wheel-left", wheel(-1, 0), false)
    bind("WHEEL_RIGHT", "fs42-portal-wheel-right", wheel(1, 0), false)
    for _, name in ipairs(NAMED) do
        bind(name, "fs42-portal-key-" .. name, key(name), true)
    end
    bind("Shift+TAB", "fs42-portal-key-backtab", key("TAB", "shift"), true)
    for _, letter in ipairs(CTRL) do
        bind("Ctrl+" .. letter, "fs42-portal-ctrl-" .. letter, key(letter, "ctrl"), true)
    end
    bind("ANY_UNICODE", "fs42-portal-text", function(e)
        if e.event == "up" then return end
        if e.key_text and e.key_text ~= "" then
            send({t = "key", k = "TEXT", text = e.key_text})
        end
    end, true)
    mp.observe_property("mouse-pos", "native", on_move)
    move_timer = mp.add_periodic_timer(0.03, function()
        if pending_move then
            send(pending_move)
            pending_move = nil
        end
    end)
    saved_autohide = mp.get_property("cursor-autohide")
    mp.set_property("cursor-autohide", "no")
end

local function deactivate()
    if not active then return end
    active = false
    for _, name in ipairs(bound) do
        mp.remove_key_binding(name)
    end
    bound = {}
    mp.unobserve_property(on_move)
    if move_timer then
        move_timer:kill()
        move_timer = nil
    end
    pending_move = nil
    if saved_autohide then
        mp.set_property("cursor-autohide", saved_autohide)
    end
end

mp.register_script_message("fs42-portal", function(state)
    if state == "on" then activate() else deactivate() end
end)
