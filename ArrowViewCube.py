import adsk.core
import ctypes
import math
import os
import json
import platform
import threading
import time
import traceback


IS_MAC = platform.system() == 'Darwin'
IS_WINDOWS = platform.system() == 'Windows'


EVENT_ID = 'hookmaster.arrow_view_cube.rotate'
STEP_DEGREES = 5.0
MAX_ELEVATION_DEGREES = 89.0
# Zoom scales the camera viewExtents (the proven Fusion zoom method). A value
# < 1 shrinks the extents (zoom in); zoom-out uses the reciprocal.
ZOOM_STEP = 0.85
# Each pan step moves the camera by this fraction of the current viewExtents,
# so panning covers more ground when zoomed out (matches the intuitive feel).
PAN_FRACTION = 0.10
POLL_INTERVAL_SECONDS = 0.015
# Holding a key moves the view continuously: every poll frame applies
# (elapsed time * UNITS_PER_SECOND) "units", where one unit is one old
# discrete step (STEP_DEGREES of orbit/roll, one ZOOM_STEP, one pan step).
# A quick tap still moves exactly one unit.
UNITS_PER_SECOND = 20.0
# Cap on the time credited to a single frame so a stall does not cause a jump.
MAX_FRAME_SECONDS = 0.05
# Per-frame diagnostics go to debug.log only when this is True; writing a file
# on every frame makes the motion stutter.
DEBUG_LOG = False

SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'settings.json')
DEBUG_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'debug.log')


def _debug_log(message):
    # _app.log output is not always visible in Fusion's log files, so mirror
    # startup/runtime diagnostics to a file next to settings.json for debugging.
    if not DEBUG_LOG:
        return
    try:
        with open(DEBUG_LOG_PATH, 'a', encoding='utf-8') as log_file:
            log_file.write('{}  {}\n'.format(time.strftime('%Y-%m-%d %H:%M:%S'), message))
    except Exception:
        pass
DEFAULT_BINDINGS = {
    'left': 'LEFT',
    'right': 'RIGHT',
    'up': 'UP',
    'down': 'DOWN',
    # Platform-appropriate default modifier: Command on macOS, Ctrl on Windows.
    'roll_modifier': 'COMMAND' if IS_MAC else 'CTRL',
    # Pan modifier: Shift+arrows pan the view without changing direction.
    'pan_modifier': 'SHIFT',
    # Dedicated zoom keys, read by the same poll loop as the arrows. They zoom
    # regardless of whether the roll modifier is held.
    'zoom_in': 'PAGEUP',
    'zoom_out': 'PAGEDOWN',
}
WINDOWS_KEYS = {
    'BACKSPACE': 0x08,
    'TAB': 0x09,
    'ENTER': 0x0D,
    'SHIFT': 0x10,
    'CTRL': 0x11,
    'ALT': 0x12,
    'ESC': 0x1B,
    'SPACE': 0x20,
    'PAGEUP': 0x21,
    'PAGEDOWN': 0x22,
    'END': 0x23,
    'HOME': 0x24,
    'LEFT': 0x25,
    'UP': 0x26,
    'RIGHT': 0x27,
    'DOWN': 0x28,
    'INSERT': 0x2D,
    'DELETE': 0x2E,
}
# macOS virtual key codes (kVK_ constants from Carbon/HIToolbox).
MAC_KEYS = {
    'BACKSPACE': 0x33,
    'TAB': 0x30,
    'ENTER': 0x24,
    'SHIFT': 0x38,
    'CTRL': 0x3B,
    'ALT': 0x3A,
    'COMMAND': 0x37,
    'ESC': 0x35,
    'SPACE': 0x31,
    'PAGEUP': 0x74,
    'PAGEDOWN': 0x79,
    'END': 0x77,
    'HOME': 0x73,
    'LEFT': 0x7B,
    'UP': 0x7E,
    'RIGHT': 0x7C,
    'DOWN': 0x7D,
    'INSERT': 0x72,
    'DELETE': 0x75,
    'F1': 0x7A,
    'F2': 0x78,
    'F3': 0x63,
    'F4': 0x76,
    'F5': 0x60,
    'F6': 0x61,
    'F7': 0x62,
    'F8': 0x64,
    'F9': 0x65,
    'F10': 0x6D,
    'F11': 0x67,
    'F12': 0x6F,
}
# macOS ANSI letter keycodes (kVK_ANSI_*). Unlike Windows, macOS letter codes
# are not ASCII values, so they must be mapped explicitly.
MAC_LETTERS = {
    'A': 0x00, 'B': 0x0B, 'C': 0x08, 'D': 0x02, 'E': 0x0E, 'F': 0x03,
    'G': 0x05, 'H': 0x04, 'I': 0x22, 'J': 0x26, 'K': 0x28, 'L': 0x25,
    'M': 0x2E, 'N': 0x2D, 'O': 0x1F, 'P': 0x23, 'Q': 0x0C, 'R': 0x0F,
    'S': 0x01, 'T': 0x11, 'U': 0x20, 'V': 0x09, 'W': 0x0D, 'X': 0x07,
    'Y': 0x10, 'Z': 0x06,
}
# macOS ANSI digit keycodes (kVK_ANSI_*).
MAC_DIGITS = {
    '0': 0x1D, '1': 0x12, '2': 0x13, '3': 0x14, '4': 0x15,
    '5': 0x17, '6': 0x16, '7': 0x1A, '8': 0x1C, '9': 0x19,
}

_app = None
_custom_event = None
_event_handler = None
_poll_thread = None
_stop_event = threading.Event()
_state_lock = threading.Lock()
_pending_dx = 0
_pending_dy = 0
_pending_roll = 0
_pending_zoom = 0
_pending_pan_x = 0
_pending_pan_y = 0
_event_queued = False


def _key_name_to_vk(name):
    normalized = str(name).strip().upper()
    if IS_MAC:
        if normalized in MAC_KEYS:
            return MAC_KEYS[normalized]
        if normalized in MAC_LETTERS:
            return MAC_LETTERS[normalized]
        if normalized in MAC_DIGITS:
            return MAC_DIGITS[normalized]
    else:
        if normalized in WINDOWS_KEYS:
            return WINDOWS_KEYS[normalized]
        if len(normalized) == 1 and (
            'A' <= normalized <= 'Z' or '0' <= normalized <= '9'
        ):
            return ord(normalized)
        if normalized.startswith('F') and normalized[1:].isdigit():
            number = int(normalized[1:])
            if 1 <= number <= 12:
                return 0x6F + number
    raise ValueError(
        'Unsupported key "{}". Use arrows, A-Z, 0-9, F1-F12, SPACE, '
        'ENTER, TAB, ESC, HOME, END, PAGEUP, PAGEDOWN, INSERT, or DELETE.'.format(name)
    )


def _load_bindings():
    bindings = dict(DEFAULT_BINDINGS)
    try:
        # utf-8-sig strips an optional BOM so files saved by editors that add
        # one (e.g. Windows Notepad) still parse correctly on both platforms.
        with open(SETTINGS_PATH, 'r', encoding='utf-8-sig') as settings_file:
            settings = json.load(settings_file)
        configured = settings.get('bindings', {})
        for action in DEFAULT_BINDINGS:
            if action in configured:
                bindings[action] = configured[action]
        resolved = {action: _key_name_to_vk(name) for action, name in bindings.items()}
        action_keys = [resolved[action] for action in ('left', 'right', 'up', 'down')]
        if len(set(action_keys)) != len(action_keys):
            raise ValueError('Each rotation action must use a different key.')
        return resolved
    except FileNotFoundError:
        return {action: _key_name_to_vk(name) for action, name in DEFAULT_BINDINGS.items()}
    except Exception as error:
        if _app:
            _app.log(
                'ArrowViewCube settings error; using default arrow keys: {}'.format(error)
            )
        return {action: _key_name_to_vk(name) for action, name in DEFAULT_BINDINGS.items()}


def _dot(a, b):
    return a.x * b.x + a.y * b.y + a.z * b.z


def _cross(a, b):
    return adsk.core.Vector3D.create(
        a.y * b.z - a.z * b.y,
        a.z * b.x - a.x * b.z,
        a.x * b.y - a.y * b.x,
    )


def _scaled(v, scale):
    return adsk.core.Vector3D.create(v.x * scale, v.y * scale, v.z * scale)


def _add(a, b):
    return adsk.core.Vector3D.create(a.x + b.x, a.y + b.y, a.z + b.z)


def _normalized(v):
    result = adsk.core.Vector3D.create(v.x, v.y, v.z)
    if not result.normalize():
        raise RuntimeError('Cannot normalize a zero-length camera vector.')
    return result


def _rotate_vector(vector, axis, angle_radians):
    """Rodrigues rotation around a normalized axis."""
    axis = _normalized(axis)
    cos_a = math.cos(angle_radians)
    sin_a = math.sin(angle_radians)
    term_1 = _scaled(vector, cos_a)
    term_2 = _scaled(_cross(axis, vector), sin_a)
    term_3 = _scaled(axis, _dot(axis, vector) * (1.0 - cos_a))
    return _add(_add(term_1, term_2), term_3)


_orbit_mode_cache = (None, 'turntable')


def _orbit_mode():
    """'turntable' (default): horizontal arrows spin around the world up axis,
    the horizon stays level and pitch is clamped before the poles.
    'trackball': original behaviour, orbit around the camera's own axes."""
    global _orbit_mode_cache
    try:
        mtime = os.path.getmtime(SETTINGS_PATH)
    except OSError:
        return 'turntable'
    if _orbit_mode_cache[0] == mtime:
        return _orbit_mode_cache[1]
    mode = 'turntable'
    try:
        with open(SETTINGS_PATH, 'r', encoding='utf-8-sig') as settings_file:
            value = str(json.load(settings_file).get('orbit_mode', 'turntable'))
        if value.strip().lower() == 'trackball':
            mode = 'trackball'
    except Exception:
        pass
    _orbit_mode_cache = (mtime, mode)
    return mode


def _world_up():
    try:
        orientation = _app.preferences.generalPreferences.defaultModelingOrientation
        if orientation == adsk.core.DefaultModelingOrientations.YUpModelingOrientation:
            return adsk.core.Vector3D.create(0, 1, 0)
    except Exception:
        pass
    return adsk.core.Vector3D.create(0, 0, 1)


def _elevation(vector, world_up):
    unit = _normalized(vector)
    return math.asin(max(-1.0, min(1.0, _dot(unit, world_up))))


def _rotate_camera(dx, dy, roll, zoom=0, pan_x=0, pan_y=0):
    viewport = _app.activeViewport
    if not viewport:
        return

    camera = viewport.camera
    target = camera.target
    eye_offset = target.vectorTo(camera.eye)
    up = _normalized(camera.upVector)

    if (dx or dy) and _orbit_mode() == 'turntable':
        world_up = _world_up()
        # Horizontal arrows: spin around the WORLD up axis (no horizon drift).
        if dx:
            yaw = math.radians(-STEP_DEGREES * dx)
            eye_offset = _rotate_vector(eye_offset, world_up, yaw)
            up = _rotate_vector(up, world_up, yaw)
        # Vertical arrows: pitch around the screen-right axis, clamped so the
        # camera never goes over the pole (that is what flipped the view).
        if dy:
            view_direction = _normalized(_scaled(eye_offset, -1.0))
            right = _normalized(_cross(view_direction, up))
            pitch = math.radians(STEP_DEGREES * dy)
            before = _elevation(eye_offset, world_up)
            # Rotating about the (horizontal) right axis changes elevation by
            # exactly +/- the angle. Find the sign with a tiny probe rotation
            # (asin wraps past the pole, so the result can't be measured directly).
            probe = _elevation(_rotate_vector(eye_offset, right, 1e-3), world_up)
            direction = 1.0 if probe >= before else -1.0
            limit = math.radians(MAX_ELEVATION_DEGREES)
            target_elevation = max(-limit, min(limit, before + direction * pitch))
            pitch = (target_elevation - before) * direction
            eye_offset = _rotate_vector(eye_offset, right, pitch)
        # Re-level: derive "up" from world up so the horizon is straight.
        view_direction = _normalized(_scaled(eye_offset, -1.0))
        leveled = _add(world_up, _scaled(view_direction, -_dot(world_up, view_direction)))
        # Looking straight along the world axis (top/bottom view): no horizon
        # to level against, keep the current up vector.
        if math.sqrt(_dot(leveled, leveled)) > 1e-6:
            up = _normalized(leveled)
        dx = dy = 0

    # Horizontal arrows orbit around the current camera-up direction.
    if dx:
        yaw = math.radians(-STEP_DEGREES * dx)
        eye_offset = _rotate_vector(eye_offset, up, yaw)

    # Vertical arrows orbit around the current screen-right direction.
    if dy:
        view_direction = _normalized(_scaled(eye_offset, -1.0))
        right = _normalized(_cross(view_direction, up))
        pitch = math.radians(STEP_DEGREES * dy)
        eye_offset = _rotate_vector(eye_offset, right, pitch)
        up = _rotate_vector(up, right, pitch)

    # Ctrl+horizontal arrows roll around the current viewing axis.
    if roll:
        view_direction = _normalized(_scaled(eye_offset, -1.0))
        # Camera orientation moves opposite to the rendered scene. Negating the
        # angle makes Ctrl+Right roll the visible model clockwise/right.
        roll_angle = math.radians(-STEP_DEGREES * roll)
        up = _rotate_vector(up, view_direction, roll_angle)

    # Shift+arrows pan: translate eye and target together along the screen
    # right/up axes so the viewing direction stays fixed. Step size scales
    # with viewExtents so panning covers more ground when zoomed out.
    # The camera moves OPPOSITE to the intended content motion, matching
    # Fusion's Ctrl+middle-button pan (content follows the input direction).
    if pan_x or pan_y:
        view_direction = _normalized(_scaled(eye_offset, -1.0))
        right = _normalized(_cross(view_direction, up))
        step = camera.viewExtents * PAN_FRACTION
        offset = _add(_scaled(right, -step * pan_x), _scaled(up, -step * pan_y))
        old_target = target
        old_up = camera.upVector
        target = adsk.core.Point3D.create(
            target.x + offset.x,
            target.y + offset.y,
            target.z + offset.z,
        )
        _debug_log(
            'PAN pan_x={} pan_y={} target=({:.3f},{:.3f},{:.3f})->({:.3f},{:.3f},{:.3f}) '
            'up=({:.3f},{:.3f},{:.3f})'.format(
                pan_x, pan_y,
                old_target.x, old_target.y, old_target.z,
                target.x, target.y, target.z,
                old_up.x, old_up.y, old_up.z,
            )
        )

    # Zoom: scale the camera viewExtents — the Fusion-native zoom method
    # (matches Autodesk's own approach). Zooming out uses the reciprocal.
    if zoom:
        extents = camera.viewExtents
        camera.viewExtents = extents * (ZOOM_STEP ** zoom)

    # Write BOTH target and eye back. Panning reassigns the local `target`
    # variable; without `camera.target = target` only the eye would move and
    # Fusion would treat that as a direction change (the view rotates instead
    # of panning — the ViewCube spins). Orbit/zoom leave target unchanged,
    # so this line is a no-op for them.
    camera.target = target
    camera.eye = adsk.core.Point3D.create(
        target.x + eye_offset.x,
        target.y + eye_offset.y,
        target.z + eye_offset.z,
    )
    # Keep "up" exactly perpendicular to the view direction so numerical drift
    # never makes Fusion re-derive (and visibly twist) the camera axes.
    view_direction = _normalized(_scaled(eye_offset, -1.0))
    up = _normalized(_add(up, _scaled(view_direction, -_dot(up, view_direction))))
    camera.upVector = up
    camera.isSmoothTransition = False
    camera.isFitView = False
    viewport.camera = camera
    viewport.refresh()

    # Verify the assignment stuck (target used to silently snap back to the
    # orbit pivot). Logged for pans only, to keep the log small.
    if pan_x or pan_y:
        try:
            applied = viewport.camera
            _debug_log(
                'APPLIED target=({:.3f},{:.3f},{:.3f}) eye=({:.3f},{:.3f},{:.3f}) fit={}'.format(
                    applied.target.x, applied.target.y, applied.target.z,
                    applied.eye.x, applied.eye.y, applied.eye.z,
                    applied.isFitView,
                )
            )
        except Exception:
            _debug_log('APPLIED read-back failed:\n' + traceback.format_exc())


class _RotateEventHandler(adsk.core.CustomEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, _args):
        global _pending_dx, _pending_dy, _pending_roll, _pending_zoom
        global _pending_pan_x, _pending_pan_y, _event_queued
        try:
            with _state_lock:
                dx = _pending_dx
                dy = _pending_dy
                roll = _pending_roll
                zoom = _pending_zoom
                pan_x = _pending_pan_x
                pan_y = _pending_pan_y
                _pending_dx = 0
                _pending_dy = 0
                _pending_roll = 0
                _pending_zoom = 0
                _pending_pan_x = 0
                _pending_pan_y = 0
                _event_queued = False
            if dx or dy or roll or zoom or pan_x or pan_y:
                _rotate_camera(dx, dy, roll, zoom, pan_x, pan_y)
        except Exception:
            _app.log('ArrowViewCube error:\n' + traceback.format_exc())


_mac_carbon = None


def _mac_load_carbon():
    global _mac_carbon
    if _mac_carbon is None:
        carbon = ctypes.cdll.LoadLibrary(
            '/System/Library/Frameworks/Carbon.framework/Carbon'
        )
        carbon.GetKeys.argtypes = [ctypes.c_void_p]
        carbon.GetKeys.restype = None
        _mac_carbon = carbon
    return _mac_carbon


def _key_down_windows(code):
    return bool(ctypes.windll.user32.GetAsyncKeyState(code) & 0x8000)


def _key_down_mac(code):
    # Carbon GetKeys fills a 128-bit bitmap of currently pressed keys.
    key_map = (ctypes.c_uint8 * 16)()
    _mac_load_carbon().GetKeys(ctypes.byref(key_map))
    return bool(key_map[code >> 3] & (1 << (code & 7)))


def _key_down(code):
    if IS_MAC:
        return _key_down_mac(code)
    return _key_down_windows(code)


def _fusion_is_foreground_windows():
    user32 = ctypes.windll.user32
    foreground = user32.GetForegroundWindow()
    if not foreground:
        return False
    process_id = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(foreground, ctypes.byref(process_id))
    return process_id.value == os.getpid()


def _fusion_is_foreground_mac():
    # Compare the frontmost app's PID with ours via the AppKit ObjC runtime.
    try:
        libobjc = ctypes.cdll.LoadLibrary('libobjc.dylib')
        ctypes.cdll.LoadLibrary(
            '/System/Library/Frameworks/AppKit.framework/AppKit'
        )
        objc_getClass = libobjc.objc_getClass
        objc_getClass.restype = ctypes.c_void_p
        objc_getClass.argtypes = [ctypes.c_char_p]
        sel_registerName = libobjc.sel_registerName
        sel_registerName.restype = ctypes.c_void_p
        sel_registerName.argtypes = [ctypes.c_char_p]
        objc_msgSend = libobjc.objc_msgSend

        workspace_cls = objc_getClass(b'NSWorkspace')
        shared_sel = sel_registerName(b'sharedWorkspace')
        frontmost_sel = sel_registerName(b'frontmostApplication')
        pid_sel = sel_registerName(b'processIdentifier')

        objc_msgSend.restype = ctypes.c_void_p
        objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        workspace = objc_msgSend(workspace_cls, shared_sel)
        frontmost = objc_msgSend(workspace, frontmost_sel)

        objc_msgSend.restype = ctypes.c_int32
        objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        front_pid = objc_msgSend(frontmost, pid_sel)
        return front_pid == os.getpid()
    except Exception:
        # Fail open: keep rotating if foreground state cannot be determined.
        return True


def _fusion_is_foreground():
    if IS_MAC:
        return _fusion_is_foreground_mac()
    return _fusion_is_foreground_windows()


def _queue_rotation(dx, dy, roll=0, zoom=0, pan_x=0, pan_y=0):
    global _pending_dx, _pending_dy, _pending_roll, _pending_zoom
    global _pending_pan_x, _pending_pan_y, _event_queued
    should_fire = False
    with _state_lock:
        _pending_dx += dx
        _pending_dy += dy
        _pending_roll += roll
        _pending_zoom += zoom
        _pending_pan_x += pan_x
        _pending_pan_y += pan_y
        if not _event_queued:
            _event_queued = True
            should_fire = True
    if should_fire and _app:
        _app.fireCustomEvent(EVENT_ID)


def _poll_keyboard():
    bindings = _load_bindings()
    settings_mtime = None
    # Units already applied to each key since it went down (see below).
    applied = {}
    # Each arrow key latches its action mode (orbit/pan/roll-zoom) at the
    # instant it goes down and keeps it until released. Without this, a
    # modifier released a split second before the arrow key would flip the
    # still-pressed arrow into a different action (e.g. pan -> orbit),
    # which visibly rotates the ViewCube during a pan gesture.
    key_mode = {}
    last_frame = time.monotonic()

    while not _stop_event.wait(POLL_INTERVAL_SECONDS):
        try:
            current_mtime = os.path.getmtime(SETTINGS_PATH)
        except OSError:
            current_mtime = None
        if current_mtime != settings_mtime:
            settings_mtime = current_mtime
            bindings = _load_bindings()
            applied.clear()
            key_mode.clear()

        now = time.monotonic()
        frame_seconds = min(now - last_frame, MAX_FRAME_SECONDS)
        last_frame = now

        if not _fusion_is_foreground():
            applied.clear()
            key_mode.clear()
            continue

        modifiers = (bindings['roll_modifier'], bindings['pan_modifier'])
        # (key, units, mode) triples to apply this frame.
        fired = []
        for key in set(bindings.values()):
            if key in modifiers:
                continue
            if _key_down(key):
                if key not in applied:
                    applied[key] = 0.0
                    # Latch the mode from the modifier state at press time.
                    if _key_down(bindings['roll_modifier']):
                        key_mode[key] = 'rollzoom'
                    elif _key_down(bindings['pan_modifier']):
                        key_mode[key] = 'pan'
                    else:
                        key_mode[key] = 'orbit'
                # Continuous motion: movement is proportional to elapsed time,
                # so holding a key glides instead of jumping in discrete steps.
                units = frame_seconds * UNITS_PER_SECOND
                applied[key] += units
                fired.append((key, units, key_mode[key]))
            elif key in applied:
                # Released. A tap shorter than one unit still moves a full
                # step; top up whatever is missing.
                missing = 1.0 - applied.pop(key)
                mode = key_mode.pop(key, 'orbit')
                if missing > 0:
                    fired.append((key, missing, mode))

        # Unified for both platforms; the mode latched at press time decides
        # what each arrow does:
        #   orbit   -> horizontal: yaw,   vertical: pitch   (no modifier)
        #   pan     -> horizontal: pan_x, vertical: pan_y   (Shift)
        #   rollzoom-> horizontal: roll,  vertical: zoom    (Ctrl / Command)
        # Dedicated zoom keys (PageUp/PageDown) always zoom regardless.
        dx = dy = roll = zoom = pan_x = pan_y = 0.0
        for key, units, mode in fired:
            if key == bindings['zoom_in']:
                zoom += units
                continue
            if key == bindings['zoom_out']:
                zoom -= units
                continue
            sign = units if key in (bindings['right'], bindings['up']) else -units
            is_horizontal = key in (bindings['left'], bindings['right'])
            if mode == 'rollzoom':
                if is_horizontal:
                    roll += sign
                else:
                    zoom += sign
            elif mode == 'pan':
                if is_horizontal:
                    pan_x += sign
                else:
                    pan_y += sign
            else:
                if is_horizontal:
                    dx += sign
                else:
                    dy += sign

        if dx or dy or roll or zoom or pan_x or pan_y:
            _queue_rotation(dx, dy, roll, zoom, pan_x, pan_y)


def run(_context):
    global _app, _custom_event, _event_handler, _poll_thread
    try:
        _app = adsk.core.Application.get()
        try:
            _app.unregisterCustomEvent(EVENT_ID)
        except Exception:
            pass

        _custom_event = _app.registerCustomEvent(EVENT_ID)
        _event_handler = _RotateEventHandler()
        _custom_event.add(_event_handler)
        _debug_log('custom event registered')

        _stop_event.clear()
        _poll_thread = threading.Thread(
            target=_poll_keyboard,
            name='ArrowViewCubeKeyboardPoller',
            daemon=True,
        )
        _poll_thread.start()
        _debug_log('poll thread started; add-in ready')
        _app.log('ArrowViewCube started. Keyboard bindings loaded from settings.json.')
    except Exception:
        _debug_log('STARTUP FAILED:\n' + traceback.format_exc())
        if _app:
            _app.log('ArrowViewCube startup error:\n' + traceback.format_exc())
        raise


def stop(_context):
    global _custom_event, _event_handler, _poll_thread, _app
    _stop_event.set()
    if _poll_thread and _poll_thread.is_alive():
        _poll_thread.join(timeout=0.5)
    _poll_thread = None

    if _custom_event and _event_handler:
        try:
            _custom_event.remove(_event_handler)
        except Exception:
            pass
    if _app:
        try:
            _app.unregisterCustomEvent(EVENT_ID)
        except Exception:
            pass
        _app.log('ArrowViewCube stopped.')

    _custom_event = None
    _event_handler = None
    _app = None
