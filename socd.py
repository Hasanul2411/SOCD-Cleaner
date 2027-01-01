"""SOCD cleaner for any controller (XInput, DInput, HID - anything SDL recognises).

Reads a physical controller, resolves opposing directions, and outputs either a
virtual Xbox 360 pad (ViGEmBus) or keyboard keys. See README.md.
"""
import ctypes
import json
import math
import os
import queue
import re
import sys
import threading
import time
from collections import Counter
from ctypes import wintypes as w
from pathlib import Path

CFG_PATH = Path(sys.argv[0]).resolve().with_name("socd_config.json")
DB_PATH = CFG_PATH.with_name("gamecontrollerdb.txt")
JOURNAL_PATH = CFG_PATH.with_name("socd_hidden.json")  # what we changed in HidHide and must undo, even after a crash
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

DIRS = ("up", "down", "left", "right")
ARROW = {"up": "↑", "down": "↓", "left": "←", "right": "→"}
MODES = {"last": "Last input priority", "last_nr": "Last input, no re-press",
         "first": "First input priority", "neutral": "Neutral", "up": "Up priority"}
MODE_HELP = {"last": "The newest direction wins. Let go of it and the older one comes back.",
             "last_nr": "The newest direction wins. The older one must be pressed again.",
             "first": "The direction held first wins.", "neutral": "Opposite directions cancel out.",
             "up": "Up beats Down. Left and Right cancel out."}
# Rules for a free pair of buttons (hitboxer's OPPOSITE / OPPOSITE-no-repress / NEUTRAL, plus two more).
PAIR_MODES = {"last": "Last pressed wins", "last_nr": "Last pressed wins, no re-press",
              "first": "First pressed wins", "neutral": "Both cancel out", "a": "Button 1 always wins"}
# Corner filter: how long (ms) a single direction next to a corner may last and still count as a slip.
CORNERS = {0: "Off", 15: "Light (15 ms)", 30: "Normal (30 ms)", 50: "Strong (50 ms)"}
MAX_PAIRS = 8
ALL, MAX_PADS = "*", 4  # config value for "clean every controller"; XInput has four player slots
OUTPUTS = {"pad": "Virtual Xbox pad", "keyboard": "Keyboard keys"}
TARGETS = {"dpad": "D-pad", "stick": "Left stick", "both": "D-pad + left stick"}

# SDL GameController button indices, in order, then the two triggers as pseudo-buttons.
BUTTONS = ["A", "B", "X", "Y", "Back", "Guide", "Start", "L3", "R3", "LB", "RB",
           "D-pad up", "D-pad down", "D-pad left", "D-pad right",
           "Misc", "Paddle 1", "Paddle 2", "Paddle 3", "Paddle 4", "Touchpad", "LT", "RT"]
NSDL, LT, RT = 21, 21, 22
# XInput wButtons bit for each of the first 15 SDL buttons (the rest have no Xbox 360 equivalent).
XBITS = [0x1000, 0x2000, 0x4000, 0x8000, 0x0020, 0x0400, 0x0010, 0x0040, 0x0080,
         0x0100, 0x0200, 0x0001, 0x0002, 0x0004, 0x0008]

# Where each button sits on a leverless board, as (column, row): directions under the left hand with Up
# at the thumb, the eight attack buttons under the right, and the small buttons along the top and bottom.
HITBOX_POS = {4: (0, 0), 5: (1, 0), 6: (2, 0), 7: (4, 0), 8: (5, 0), 15: (6, 0), 20: (7, 0),
              13: (0, 1), 12: (1, 1), 14: (2, 1), 2: (4, 1), 3: (5, 1), 10: (6, 1), 9: (7, 1),
              0: (4, 2), 1: (5, 2), 22: (6, 2), 21: (7, 2),
              11: (3, 3), 16: (5, 3), 17: (6, 3), 18: (7, 3), 19: (8, 3)}

DEFAULTS = {"controller": "", "mode": "last", "output": "pad", "pad_target": "dpad", "enabled": True, "corner": 0, "theme": "Midnight", "icons": "auto", "hide": True,
            "bind": {"up": 11, "down": 12, "left": 13, "right": 14},
            "keys": {"up": "w", "down": "s", "left": "a", "right": "d"},
            "pairs": []}  # each: {"a": button, "b": button, "mode": PAIR_MODES key, "key_a": "", "key_b": ""}


def clean(mode, neg, pos, last, vertical=False):
    """Resolve one axis. neg/pos: is up|left / down|right held; last: -1/+1, the side
    pressed most recently. Returns -1, 0 or +1."""
    if not (neg and pos):
        return pos - neg
    if mode == "last":
        return last
    if mode == "first":
        return -last
    if mode == "a" or (mode == "up" and vertical):
        return -1
    return 0  # neutral, and the horizontal axis of "up"


class Pair:
    """Two opposing inputs. Remembers what clean() cannot: which side was pressed last,
    and for "last_nr" which side lost and must be pressed again before it counts."""

    def __init__(self):
        self.a = self.b = False
        self.last = 1
        self.blocked = 0

    def update(self, mode, a, b, vertical=False):
        if a and not self.a:
            self.last = -1
        if b and not self.b:
            self.last = 1
        self.a, self.b = a, b
        if mode != "last_nr":
            self.blocked = 0
            return clean(mode, a, b, self.last, vertical)
        if a and b:
            self.blocked = -self.last  # the loser stays off until released and pressed again
        elif not (a if self.blocked < 0 else b):
            self.blocked = 0
        v = clean("last", a, b, self.last)
        return 0 if v == self.blocked else v


class CornerFilter:
    """Sends a corner (diagonal) without the single direction that slips in just before or after it.
    The only way to know that a direction was a slip is to wait, so straight directions pressed from
    neutral, and those left over from a corner, are held back for up to the window."""
    SEEN = 0.017  # one 60 Hz frame: a held-back tap is replayed at least this long, so the game notices it

    def __init__(self):
        self.now = self.out = (0, 0)   # direction held, direction sent
        self.since = self.replay = 0   # when the held one began; when a replayed tap ends

    def update(self, x, y, window, t):
        new = (x, y)
        if new != self.now:
            old, held = self.now, t - self.since
            self.now, self.since = new, t
            if self.replay:  # pressed again during a replay: end that tap first, so two taps stay two
                self.replay, self.out = 0, (0, 0)
            if new == (0, 0) and self.out == (0, 0) and old != (0, 0):  # a tap shorter than the window
                self.out, self.replay = old, t + max(held, self.SEEN)
        if self.replay:
            if t < self.replay:
                return self.out
            self.replay, self.out = 0, (0, 0)
        straight = (x == 0) != (y == 0)
        near = self.out == (0, 0) or (all(self.out) and (x == self.out[0] or y == self.out[1]))
        if not (straight and near and t - self.since < window):
            self.out = new
        return self.out


# --- keyboard output (scancodes, because games ignore virtual-key-only input) ---

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", w.WORD), ("wScan", w.WORD), ("dwFlags", w.DWORD),
                ("time", w.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    # pad makes the struct as large as the real INPUT union (MOUSEINPUT is the biggest member)
    _fields_ = [("type", w.DWORD), ("ki", KEYBDINPUT), ("pad", ctypes.c_ubyte * 8)]


# name -> (scancode, extended flag)
NAMED_KEYS = {"up": (0x48, 1), "down": (0x50, 1), "left": (0x4B, 1), "right": (0x4D, 1),
              "space": (0x39, 0), "enter": (0x1C, 0), "tab": (0x0F, 0),
              "shift": (0x2A, 0), "ctrl": (0x1D, 0), "alt": (0x38, 0)}


# Scancode of each key on a US keyboard, used when the active layout (Arabic, Bengali...) has no such letter.
US_KEYS = {c: first + i for first, row in ((0x02, "1234567890-="), (0x10, "qwertyuiop[]"), (0x1E, "asdfghjkl;'"),
                                           (0x2C, "zxcvbnm,./")) for i, c in enumerate(row)}


def scancode(name):
    """Key name -> (scancode, extended flag). Accepts one character or a name from NAMED_KEYS."""
    name = name.strip().lower()
    if name in NAMED_KEYS:
        return NAMED_KEYS[name]
    if len(name) == 1:
        u = ctypes.windll.user32
        vk = u.VkKeyScanW(ord(name)) & 0xFF
        sc = US_KEYS.get(name) if vk == 0xFF else u.MapVirtualKeyW(vk, 0)  # 0xFF: not on the active layout
        if sc:
            return sc, 0
    raise ValueError(f"Unknown key {name!r}: use one character or {'/'.join(NAMED_KEYS)}")


def send_key(key, down):
    """key: a scancode() result, so a key is always released with the code it was pressed with."""
    sc, ext = key
    inp = INPUT(type=1, ki=KEYBDINPUT(0, sc, 0x8 | ext | (0 if down else 0x2), 0, 0))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))


# --- config ---

def check_cfg(cfg):
    """Raise ValueError if cfg would break the engine (hand-edited or corrupt file, bad UI input)."""
    def button(v):
        return type(v) is int and 0 <= v < len(BUTTONS)
    try:
        pairs = cfg["pairs"]
        ok = (cfg["mode"] in MODES and cfg["output"] in OUTPUTS and cfg["pad_target"] in TARGETS
              and isinstance(cfg["controller"], str) and isinstance(cfg["enabled"], bool)
              and isinstance(cfg["hide"], bool) and type(cfg["corner"]) is int and cfg["corner"] in CORNERS
              and cfg["theme"] in THEMES and cfg["icons"] in ICONS and all(button(cfg["bind"][d]) for d in DIRS)
              and isinstance(pairs, list) and len(pairs) <= MAX_PAIRS
              and all(button(p["a"]) and button(p["b"]) and p["mode"] in PAIR_MODES
                      and isinstance(p["key_a"], str) and isinstance(p["key_b"], str) for p in pairs))
        keys = [cfg["keys"][d] for d in DIRS] + [k for p in pairs for k in (p["key_a"], p["key_b"]) if k]
        buttons = [cfg["bind"][d] for d in DIRS] + [v for p in pairs for v in (p["a"], p["b"])]
    except (KeyError, TypeError):
        ok = False
    if not ok or not all(isinstance(k, str) for k in keys):
        raise ValueError("Settings are invalid")
    codes = [scancode(k) for k in keys]  # scancodes, not names, so "W" and "w" count as the same key
    if len(set(buttons)) < len(buttons):
        raise ValueError("A controller button is used twice")
    if len(set(codes)) < len(codes):
        raise ValueError("A keyboard key is used twice")


load_note = ""  # why the saved settings could not be used; shown in the settings window


def load_cfg():
    global load_note
    load_note = ""
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        saved = json.loads(CFG_PATH.read_text())
        for k in cfg:
            if k in saved:
                cfg[k] = {**cfg[k], **saved[k]} if isinstance(cfg[k], dict) else saved[k]
        if cfg["theme"] not in THEMES:  # theme removed in an update: keep the rest of the settings
            cfg["theme"] = DEFAULTS["theme"]
        check_cfg(cfg)
    except FileNotFoundError:
        pass  # first run
    except (OSError, ValueError, TypeError) as e:
        load_note = f"Your saved settings could not be used ({e}), so the defaults are active."
        try:
            bad = CFG_PATH.with_name("socd_config.bad.json")
            bad.write_bytes(CFG_PATH.read_bytes())
            load_note += f" The old file was kept as {bad.name}."
        except OSError:
            pass
        return json.loads(json.dumps(DEFAULTS))
    return cfg


def save_cfg(cfg):
    tmp = CFG_PATH.with_suffix(".tmp")  # write-then-rename so a crash can't leave half a file
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, CFG_PATH)


def autostart(turn_on=None):
    """Read (no argument) or set the per-user 'start with Windows' entry. No admin needed."""
    import winreg
    if getattr(sys, "frozen", False):
        cmd = f'"{sys.executable}"'
    else:  # pythonw: no console window at login
        cmd = f'"{sys.executable.replace("python.exe", "pythonw.exe")}" "{Path(sys.argv[0]).resolve()}"'
    if turn_on is None:
        try:  # read-only open, so a locked-down registry can't break the tray menu
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                return winreg.QueryValueEx(key, "SOCD Cleaner")[0] == cmd  # an entry for a moved exe starts nothing
        except OSError:
            return False
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if turn_on:
            winreg.SetValueEx(key, "SOCD Cleaner", 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, "SOCD Cleaner")
            except OSError:
                pass


# --- hiding the real controller, so games only see the cleaned virtual pad ---
# Only a kernel driver can hide a device from other programs; HidHide is that driver. We talk to
# its documented control device directly (https://github.com/nefarius/HidHide/blob/master/DEVELOPER.md)
# so the user never has to open its configuration tool or replug anything.

def guid_vid_pid(guid):
    """USB vendor / product id out of an SDL joystick GUID, or (0, 0) when it carries none."""
    if len(guid) != 32 or guid.startswith("78696e707574"):  # "xinput": old-style GUID without ids
        return 0, 0
    return int(guid[10:12] + guid[8:10], 16), int(guid[18:20] + guid[16:18], 16)


def is_device(instance_id, vid, pid):
    """Does this Windows device instance id belong to vid:pid? Covers USB / HID ("VID_0F0D&PID_0184")
    and Bluetooth, classic ("VID&0002054C_PID&09CC") or low energy ("VID&02045E_PID&0B13")."""
    return bool(re.search(rf"VID(_|&(?:[0-9A-F]{{2}}){{1,2}}){vid:04X}[&_]PID[_&]{pid:04X}", instance_id.upper()))


def device_instances(vid, pid, ours=()):
    """Instance ids of every connected device node of that controller. An Xbox-style pad has a USB
    node and a HID node, and games reach it through either, so all of them must be hidden. Virtual pads
    of other programs (HIDToXInput, DS4Windows...) count too; ours, given by their virtual_root, never do."""
    cm, n = ctypes.windll.cfgmgr32, w.ULONG()
    if cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(n), None, 0x100):  # 0x100 = present devices only
        return []
    buf = ctypes.create_unicode_buffer(n.value)
    if cm.CM_Get_Device_ID_ListW(None, buf, n.value, 0x100):
        return []
    return [i for i in buf[:n.value].split("\0") if i and is_device(i, vid, pid) and virtual_root(i) not in ours]


def device_present(instance_id):
    return not ctypes.windll.cfgmgr32.CM_Locate_DevNodeW(ctypes.byref(w.DWORD()), instance_id, 0)


def virtual_root(instance_id):
    """Upper-case id of the virtual controller this device node is, or belongs to; "" for real hardware.
    Virtual ones hang off a software bus such as ViGEm, which is itself root-enumerated."""
    cm, node, buf = ctypes.windll.cfgmgr32, w.DWORD(), ctypes.create_unicode_buffer(256)
    if cm.CM_Locate_DevNodeW(ctypes.byref(node), instance_id, 0):
        return ""
    root = instance_id.upper()
    for _ in range(3):
        if cm.CM_Get_Parent(ctypes.byref(node), node, 0) or cm.CM_Get_Device_IDW(node, buf, 256, 0):
            return ""
        if buf.value.upper().startswith("ROOT\\"):
            return root
        root = buf.value.upper()
    return ""


def is_virtual(instance_id):
    return bool(virtual_root(instance_id))


def listed_360():
    """Xbox 360-type controllers in the Windows list that the controller library reads, each as its
    virtual_root, or its own id when it is real hardware."""
    class Item(ctypes.Structure):
        _fields_ = [("handle", w.HANDLE), ("type", w.DWORD)]
    u, n, size = ctypes.windll.user32, w.UINT(256), ctypes.sizeof(Item)
    items = (Item * n.value)()
    found = []
    for item in items[:max(0, ctypes.c_int(u.GetRawInputDeviceList(items, ctypes.byref(n), size)).value)]:
        buf, length = ctypes.create_unicode_buffer(512), w.UINT(512)
        u.GetRawInputDeviceInfoW(w.HANDLE(item.handle), 0x20000007, buf, ctypes.byref(length))  # RIDI_DEVICENAME
        name = "\\".join(buf.value[4:].split("#")[:3])  # \\?\HID#ids#instance#{class} -> HID\ids\instance
        if is_device(name, 0x045E, 0x028E):
            found.append(virtual_root(name) or name.upper())
    return found


def own_root(pad):
    """virtual_root of a pad we made ourselves: ViGEm names its device after the pad's serial number."""
    try:
        return f"USB\\VID_045E&PID_028E\\{pad.get_index():02d}"
    except Exception:
        return "unknown"  # matches no device, so nothing virtual gets hidden


# Kernel drivers the virtual-pad output needs: Windows service name -> bundled official installer.
DRIVERS = {"ViGEmBus": "vgamepad/win/vigem/install/x64/ViGEmBusSetup_x64.msi",
           "HidHide": "drivers/HidHide_1.5.230_x64.exe"}


def missing_drivers():
    import winreg
    missing = []
    for service in DRIVERS:
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{service}"))
        except OSError:
            missing.append(service)
    return missing


def driver_installer(service):
    """Path of the bundled installer, or None if this copy of the program does not carry it."""
    import importlib.util
    rel = DRIVERS[service]
    if rel.startswith("vgamepad/") and not getattr(sys, "frozen", False):
        spec = importlib.util.find_spec("vgamepad")  # located without importing: importing needs the driver
        base = Path(spec.origin).parent.parent if spec and spec.origin else Path()
    else:
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    path = base / rel
    return path if path.is_file() else None


def install_drivers(services):
    """Run each installer elevated, one after another (Windows shows its administrator prompt).
    Returns the services still missing afterwards."""
    import subprocess
    for service in services:
        path = driver_installer(service)
        if not path:
            continue
        quoted = str(path).replace("'", "''")
        target = (f"-FilePath msiexec -ArgumentList '/i \"{quoted}\"'" if path.suffix == ".msi"
                  else f"-FilePath '{quoted}'")
        subprocess.run(["powershell", "-NoProfile", "-Command", f"Start-Process {target} -Verb RunAs -Wait"],
                       creationflags=0x08000000)  # CREATE_NO_WINDOW; failure or a declined prompt just leaves it missing
    return missing_drivers()


def nt_path(path):
    r"""C:\dir\app.exe -> \Device\HarddiskVolume3\dir\app.exe, the form HidHide's whitelist uses."""
    path = str(Path(path).resolve())
    buf = ctypes.create_unicode_buffer(512)
    if not ctypes.windll.kernel32.QueryDosDeviceW(path[:2], buf, 512):
        raise OSError(f"cannot resolve drive {path[:2]}")
    return buf.value + path[2:]


def own_exe():
    """The program file Windows really runs; sys.executable is only a launcher in a venv or Store Python."""
    buf = ctypes.create_unicode_buffer(1024)
    return buf.value if ctypes.windll.kernel32.GetModuleFileNameW(None, buf, 1024) else sys.executable


def multi_sz(strings):
    return ("".join(x + "\0" for x in strings) + "\0").encode("utf-16-le") if strings else b"\0\0\0\0"


def from_multi_sz(raw):
    return [x for x in raw.decode("utf-16-le").split("\0") if x]


def hidhide_code(function):
    return (32769 << 16) | (1 << 14) | (function << 2)  # CTL_CODE(32769, n, METHOD_BUFFERED, FILE_READ_DATA)


class Hider:
    """Hides device instances from every program except this one, through HidHide.
    Every method raises OSError when HidHide is not installed or refuses."""
    GET_APPS, SET_APPS, GET_DEVS, SET_DEVS, GET_ON, SET_ON, GET_INVERSE = 2048, 2049, 2050, 2051, 2052, 2053, 2054
    ADD_SESSION, CLR_SESSION = 2056, 2057

    def __init__(self):
        self.session, self.inverse = False, False
        self.added, self.turned_on = [], False  # what unhide() must undo; kept on disk so a crash can't lose it
        try:
            left = json.loads(JOURNAL_PATH.read_text())
            self.added, self.turned_on = [str(i) for i in left["added"]], bool(left["turned_on"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.CreateFileW.restype = ctypes.c_void_p
        self.k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.c_void_p]
        self.k.DeviceIoControl.argtypes = [ctypes.c_void_p, w.DWORD, ctypes.c_void_p, w.DWORD, ctypes.c_void_p, w.DWORD,
                                           ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        self.k.CloseHandle.argtypes = [ctypes.c_void_p]

    def _journal(self):
        try:
            if self.added or self.turned_on:
                JOURNAL_PATH.write_text(json.dumps({"added": self.added, "turned_on": self.turned_on}))
            else:
                JOURNAL_PATH.unlink(missing_ok=True)
        except OSError:
            pass  # read-only folder: hiding still works, only crash recovery is lost

    def _io(self, function, data=None, out=0):
        """out: 0 = nothing back, 1 = one BOOLEAN, -1 = a list of unknown size (ask for the size first)."""
        # opened per call: HidHide lets in one program at a time, and its own configuration tool needs a turn too
        h = self.k.CreateFileW(r"\\.\HidHide", 0x80000000, 7, None, 3, 0x80, None)  # GENERIC_READ, share all, OPEN_EXISTING
        if h in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        got = w.DWORD()

        def call(buf, size):
            if not self.k.DeviceIoControl(h, hidhide_code(function), data, len(data or b""), buf, size, ctypes.byref(got), None):
                raise ctypes.WinError(ctypes.get_last_error())
        try:
            if out == 0:
                call(None, 0)
                return b""
            if out < 0:
                call(None, 0)
                out = got.value
            buf = ctypes.create_string_buffer(max(out, 1))
            call(buf, out)
            return buf.raw[:got.value]
        finally:
            self.k.CloseHandle(h)

    def allow_self(self):
        """Put this program on HidHide's application list so it can still read the hidden controller."""
        me = nt_path(own_exe())
        apps = from_multi_sz(self._io(self.GET_APPS, out=-1))
        listed = [a for a in apps if a.lower() == me.lower()]
        self.inverse = self._io(self.GET_INVERSE, out=1) == b"\1"
        if self.inverse:  # the list is a block list: programs not on it still see everything
            if listed:
                self._io(self.SET_APPS, multi_sz([a for a in apps if a not in listed]))
        elif not listed:
            self._io(self.SET_APPS, multi_sz(apps + [me]))

    def hide(self, ids):
        self.allow_self()
        try:  # newer drivers: entries vanish by themselves when this process exits, even on a crash
            self._io(self.ADD_SESSION, multi_sz(ids))
            self.session = True
        except OSError:  # older drivers: use the saved list and take our entries out again in unhide()
            devs = from_multi_sz(self._io(self.GET_DEVS, out=-1))
            have = {d.lower() for d in devs}
            new = [i for i in ids if i.lower() not in have]
            if new:
                self.added += new
                self._journal()  # before the change, so there is no moment where a crash leaves it unrecorded
                self._io(self.SET_DEVS, multi_sz(devs + new))
        if self._io(self.GET_ON, out=1) != b"\1":
            self.turned_on = True
            self._journal()
            self._io(self.SET_ON, b"\1")

    def show(self, ids):
        """Un-hide just these (never raises). ViGEm reuses ids, so a virtual pad that is gone must not stay
        listed: the next pad with its id could be ours, and no game would see that."""
        if self.session:
            return self.unhide()
        gone = {i.lower() for i in ids} & {a.lower() for a in self.added}
        if gone:
            try:
                self._io(self.SET_DEVS, multi_sz([d for d in from_multi_sz(self._io(self.GET_DEVS, out=-1))
                                                  if d.lower() not in gone]))
                self.added = [a for a in self.added if a.lower() not in gone]
            except OSError:
                pass
            self._journal()

    def hidden_by_others(self):
        ours = {a.lower() for a in self.added}
        return [d for d in from_multi_sz(self._io(self.GET_DEVS, out=-1)) if d.lower() not in ours]

    def unhide(self):
        """Undo everything hide() changed, in this run or one that crashed (never raises).
        Whatever HidHide refuses stays recorded and is tried again next time."""
        try:
            if self.session:
                self._io(self.CLR_SESSION)
                self.session = False
            if self.added:
                gone = {a.lower() for a in self.added}
                self._io(self.SET_DEVS, multi_sz([d for d in from_multi_sz(self._io(self.GET_DEVS, out=-1))
                                                  if d.lower() not in gone]))
                self.added = []
            if self.turned_on:
                self._io(self.SET_ON, b"\0")
                self.turned_on = False
        except OSError:
            pass
        self._journal()


def hide_problem(e):
    """Why HidHide could not hide the controller, in words for the status line."""
    why = {2: "HidHide is not installed (or Windows needs a restart)",
           5: "another program, such as HidHide Configuration Client, is using HidHide"}.get(
               getattr(e, "winerror", None), f"HidHide refused ({e})")
    return why + ", so games still see the real controller"


# --- engine: polls the controller at ~1 kHz on its own thread ---

class Engine(threading.Thread):
    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.reload = False
        self.running = True
        self.status = "Starting"
        self.names = []      # physical controllers currently visible, for the settings window
        self.pressed = None  # last button pressed, for binding capture
        self.kind = "xbox"   # controller family of the open controller: picks button names and icons
        self.device_views = {}   # for the live display: SDL instance id -> (name, kind) + live_state(); replaced, never edited
        self.muted = False       # set by the settings window while it has the keyboard, so we don't type into it
        self.problem = False     # a driver was missing or busy: Save tries again
        self.installing = False  # driver installers are running (survives a rebuild of the window)

    def stop(self):
        """Release keys, unplug the virtual pads and give the real controller back."""
        self.running = False
        self.join(4)

    def run(self):
        hider = Hider()
        # Give back a controller that a crashed run left hidden. This must come before the controller library
        # starts: Windows never passes on input from a pad that is hidden at that moment, even once it is shown.
        hider.unhide()
        try:
            os.environ["SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS"] = "1"  # we never have focus
            if DB_PATH.exists():  # optional community mappings for obscure DInput devices
                os.environ["SDL_GAMECONTROLLERCONFIG_FILE"] = str(DB_PATH)
            import pygame
            from pygame._sdl2 import controller
            pygame.init()
            controller.init()
        except Exception as e:
            self.status = f"Controller support failed to start: {e}"
            return

        if self.cfg["hide"]:
            try:  # before the first scan: if a controller is already hidden we must be allowed to see it
                hider.allow_self()
            except OSError:
                pass  # HidHide not installed; reported when a controller connects
        slots = {}     # SDL instance id -> Slot, one per physical controller being cleaned
        virtual = set()  # instance ids of our own virtual pads: never read those back
        foreign = set()  # instance ids of Xbox 360-type pads known not to be ours
        retired = {}     # virtual_root of pads we unplugged -> until when they may still linger in lists
        unsure_since = None  # since when there is a pad that could be ours or somebody else's
        keys = {}      # key name currently held down -> its scancode
        next_scan = 0
        trouble = ""   # why a wanted controller could not be opened
        next_check = 0
        dead = set()   # instance ids of pads that are gone but may still be listed
        kinds_for = None    # the controllers that were present when the icons were last chosen
        blind_since = None  # since when Windows has another program's virtual pad that we are not shown

        def release():
            for name in list(keys):
                send_key(keys.pop(name), False)

        def lose(jid):
            """A controller went away: unplug its virtual pad and forget everything about it."""
            gone = slots.pop(jid)
            hider.show(gone.borrowed)
            unplug(gone)

        def unplug(slot):
            if slot.pad:
                retired[own_root(slot.pad)] = time.monotonic() + 2
            slot.close()

        def sort_out(new):
            """Decide which newly listed 360-type pads are ours. Returns "wait" while the lists still
            disagree, "reload" when only unplugging our own pads can tell, or "" when done."""
            nonlocal unsure_since
            unsure_since = unsure_since or time.monotonic()
            late = time.monotonic() - unsure_since > 3
            pads = [own_root(x.pad) for x in slots.values() if x.pad]
            listed = [r for r in listed_360() if r in pads or retired.get(r, 0) < time.monotonic()]
            missing = len(pads) - len(virtual)  # pads of ours that the library has not shown yet
            settled = (sum(r in pads for r in listed) == len(pads) and 0 <= missing <= len(new)
                       and len(listed) == len(new) + len(virtual) + len(foreign))
            if not settled and not late:
                return "wait"
            if 0 < missing < len(new) and not late:
                return "reload"
            ours = new[:max(0, missing)]
            virtual.update(ours)
            foreign.update(j for j in new if j not in ours)
            return ""

        def open_slot(jid, i, name, guid, cfg, alone):
            slot = Slot(controller.Controller(i), name)
            if slot.ctl.as_joystick().get_instance_id() != jid:
                raise RuntimeError("the list of controllers just changed")
            if cfg["output"] != "pad":
                return slot
            try:
                import vgamepad
                slot.pad = vgamepad.VX360Gamepad()
            except Exception as e:  # driver missing: keep reading so binding still works
                slot.error = f"No virtual pad (is ViGEmBus installed?): {e}"
                slot.retry = True
                return slot

            def on_rumble(client, target, large, small, led, user_data):
                slot.rumble = (large, small)  # called on a ViGEm thread; applied in the main loop
            try:
                slot.on_rumble = on_rumble  # keep a reference alive for the driver callback
                slot.pad.register_notification(callback_function=on_rumble)
            except Exception:
                pass  # rumble passthrough is optional
            if cfg["hide"]:  # only once the virtual pad exists, or the game would have no pad at all
                try:
                    vid, pid = guid_vid_pid(guid)
                    ours = {own_root(x.pad) for x in [slot, *slots.values()] if x.pad}
                    real = device_instances(vid, pid, ours) if vid else []
                    foreign = [d for d in real if virtual_root(d)]
                    if foreign and not ours <= {virtual_root(d) for d in device_instances(0x045E, 0x028E)}:
                        # can't tell which virtual pad is ours, and hiding that one would leave the game with none
                        real, foreign = [d for d in real if d not in foreign], []
                    if not alone:  # Windows ids can't tell twins apart, and the other player needs theirs
                        slot.note = "identical controllers are connected, so they are NOT hidden; choose (all controllers)"
                    elif not real:
                        slot.note = "could not identify the real controller, so it is NOT hidden"
                    else:
                        slot.borrowed = foreign
                        hider.hide(real)
                        slot.note = ("HidHide is in inverse mode, so games may still see the real controller" if hider.inverse
                                     else "the other program's virtual controller is hidden from games" if foreign
                                     else "real controller hidden from games")
                except OSError as e:
                    slot.note, slot.retry = hide_problem(e), True
            return slot

        def find_kinds(present):
            """Set each controller's family, for its icons. Another program's virtual pad always claims to be an
            Xbox 360 pad; the real controller is then the one that program keeps hidden from games."""
            for jid, slot in slots.items():
                vid, pid = guid_vid_pid(present[jid][2])
                slot.kind = controller_kind(slot.name, vid)
                ours = {own_root(x.pad) for x in slots.values() if x.pad}
                if (vid, pid) != (0x045E, 0x028E) or not any(map(virtual_root, device_instances(vid, pid, ours))):
                    continue
                hidden, behind = hider.hidden_by_others(), set()
                for j, (_, name, guid) in present.items():
                    v, p = guid_vid_pid(guid)
                    if v and j not in slots and j not in virtual and j not in foreign and j not in dead \
                            and any(is_device(h, v, p) for h in hidden):
                        behind.add(controller_kind(name, v))
                if len(behind) == 1:
                    slot.kind = behind.pop()

        def describe():
            self.problem = any(x.retry for x in slots.values())
            error = next((x.error for x in slots.values() if x.error), None)
            notes = sorted({x.note for x in slots.values() if x.note})
            self.status = error or ("Running on " + " + ".join(x.name for x in slots.values())
                                    + (" - " + "; ".join(notes) if notes else ""))

        try:
            while self.running:
                try:
                    pygame.event.pump()
                    cfg = self.cfg
                    if self.reload:
                        self.reload = False
                        release()
                        hider.unhide()
                        for slot in slots.values():
                            unplug(slot)
                        slots.clear()
                        unsure_since = None
                        self.device_views = {}
                        self.problem = False
                        self.status = "Starting"
                        time.sleep(0.3)  # let Windows remove the virtual pads before we look again
                        for _ in range(40):
                            pygame.event.pump()
                            if not any(map(device_present, retired)):
                                break
                            time.sleep(0.05)
                        next_scan = 0
                        continue

                    if time.monotonic() >= next_check:
                        # If another program's pad goes away, un-hide its id at once. That program may come back in
                        # a moment with the same id, and a pad that arrives hidden is never shown to us by Windows.
                        next_check = time.monotonic() + 0.02
                        for jid in [j for j, x in slots.items() if not all(map(device_present, x.borrowed))]:
                            lose(jid)
                            foreign.discard(jid)
                            dead.add(jid)  # never reopen this one, however long SDL still lists it
                            next_scan = 0
                            self.status = "Controller disconnected - waiting for it to come back"
                            self.device_views = {}

                    if time.monotonic() >= next_scan:
                        next_scan = time.monotonic() + (1 if slots else 0.3)
                        present = {}
                        for i in range(pygame.joystick.get_count()):
                            try:
                                if controller.is_controller(i):
                                    joy = pygame.joystick.Joystick(i)
                                    present[joy.get_instance_id()] = (i, controller.name_forindex(i) or f"Controller {i}", joy.get_guid())
                            except Exception:
                                pass  # one broken device must not stop the others; tried again next scan
                        changed = False
                        for jid in [j for j, x in slots.items() if j not in present or not x.ctl.attached()]:
                            lose(jid)
                            changed = True
                            if not slots:
                                self.status = f"Controller disconnected - waiting for {cfg['controller'].strip('*') or 'a controller'}"
                                self.device_views = {}
                        for group in (virtual, foreign, dead):
                            group &= set(present)
                        now = time.monotonic()
                        want = cfg["controller"]
                        new = [j for j, (_, _, g) in present.items() if guid_vid_pid(g) in ((0x045E, 0x028E), (0, 0))
                               and j not in virtual and j not in foreign and j not in dead]
                        if new:
                            verdict = sort_out(new)
                            if verdict == "reload":
                                self.reload = True
                                continue
                            if verdict == "wait":
                                next_scan = now + 0.1
                            else:
                                new = []
                        if not new:
                            unsure_since = None
                        trouble = ""
                        for jid, (i, name, guid) in present.items():
                            if jid in slots or jid in virtual or jid in dead or jid in new:
                                continue
                            if len(slots) >= (MAX_PADS if want == ALL else 1) or (want not in ("", ALL) and name != want):
                                continue
                            twins = sum(j not in virtual and j not in dead and j not in new and guid_vid_pid(g) == guid_vid_pid(guid) for j, (_, _, g) in present.items())
                            try:
                                slots[jid] = open_slot(jid, i, name, guid, cfg, twins == 1 or (want == ALL and twins <= MAX_PADS))
                                changed = True
                            except Exception as e:
                                trouble = f"Error: could not open {name}: {e}"
                        blind = (not slots and not any(guid_vid_pid(g) == (0x045E, 0x028E) for _, _, g in present.values())
                                 and any(map(virtual_root, device_instances(0x045E, 0x028E))))
                        blind_since = (blind_since or now) if blind else None
                        if blind and now - blind_since > 2 and not trouble:
                            trouble = ("Windows is not passing on the other program's virtual controller - "
                                       "restart that program (for example HIDToXInput)")
                        self.names = sorted(x[1] for j, x in present.items() if j not in virtual and j not in dead)
                        if slots and changed:
                            describe()
                        if slots and (changed or kinds_for != set(present)):
                            try:
                                find_kinds(present)
                                kinds_for = set(present)
                            except OSError:  # HidHide is missing or busy: tried again next scan
                                kinds_for = None
                    if cfg["icons"] != "auto":
                        self.kind = cfg["icons"]
                    elif slots:
                        self.kind = next(iter(slots.values())).kind

                    if not slots:
                        if trouble:
                            self.status = trouble
                        elif not self.status.startswith("Controller disconnected"):
                            self.status = f"Waiting for {cfg['controller'].strip('*') or 'a controller'}"
                        release()
                        time.sleep(0.05)
                        continue

                    want_keys, views = set(), {}
                    for jid, slot in slots.items():
                        x, y, duo = slot.read(cfg, self)
                        views[jid] = (slot.name, slot.kind if cfg["icons"] == "auto" else cfg["icons"]) + live_state(cfg, slot.btn, x, y, duo)
                        if cfg["output"] == "keyboard":
                            # every controller drives the same keys: a key is down while any of them asks for it
                            want_keys.update(cfg["keys"][d] for d, act in zip(DIRS, (y < 0, y > 0, x < 0, x > 0)) if act)
                            if cfg["enabled"]:
                                want_keys.update(c["key_a"] if v < 0 else c["key_b"] for c, v in zip(cfg["pairs"], duo) if v)
                        elif slot.pad:
                            slot.send(cfg, x, y, duo)
                    self.device_views = views
                    want_keys.discard("")
                    if self.muted:
                        want_keys.clear()
                    for name in [k for k in keys if k not in want_keys]:  # all releases first, so opposites never overlap
                        send_key(keys.pop(name), False)
                    for name in want_keys - set(keys):
                        keys[name] = scancode(name)
                        send_key(keys[name], True)
                    time.sleep(0.001)
                except Exception as e:  # e.g. controller yanked mid-read: report, then reconnect
                    self.status = f"Error: {e}"
                    self.reload = True
                    release()
                    time.sleep(1)
        finally:
            try:
                release()  # never leave a key stuck down
            finally:
                for slot in slots.values():
                    slot.close()
                hider.unhide()


def live_state(cfg, btn, x, y, duo):
    """What the live display shows: (buttons pressed, buttons that reach the game, directions pressed,
    directions that reach the game). A button bound to a direction counts as sent while that direction is."""
    on, keyboard = cfg["enabled"], cfg["output"] == "keyboard"
    act = (y < 0, y > 0, x < 0, x > 0)
    dpad = [bool(b) for b in btn[11:15]]
    bound = {cfg["bind"][d]: act[i] for i, d in enumerate(DIRS)} if on else {}
    for c, v in zip(cfg["pairs"], duo) if on else ():
        bound[c["a"]] = v < 0 and bool(not keyboard or c["key_a"])
        bound[c["b"]] = v > 0 and bool(not keyboard or c["key_b"])
    sent = []
    for b, now in enumerate(btn):
        if keyboard:
            sent.append(bound.get(b, False))  # nothing but the mapped keys is sent
        else:  # a paddle, touchpad or misc button can't be sent unless it is bound to a direction
            exists = b < len(XBITS) or b in (LT, RT) or b in cfg["bind"].values() and on
            sent.append(bool(exists and bound.get(b, now)))
    if keyboard or on:
        raw_dirs = [bool(btn[cfg["bind"][d]]) for d in DIRS]
        sent_dirs = list(act) if on else [False] * 4
    else:
        raw_dirs = sent_dirs = [False] * 4
    if not keyboard:  # a d-pad that isn't bound to anything passes straight through
        free = [now and 11 + i not in bound for i, now in enumerate(dpad)]
        raw_dirs = [a or b for a, b in zip(raw_dirs, free)]
        sent_dirs = [a or b for a, b in zip(sent_dirs, free)]
    return tuple(bool(b) for b in btn), tuple(sent), tuple(raw_dirs), tuple(sent_dirs)


class Slot:
    """One physical controller, its resolver state and (with pad output) its own virtual Xbox pad."""

    def __init__(self, ctl, name):
        self.ctl, self.name, self.pad, self.sent = ctl, name, None, None
        self.error = self.note = ""
        self.retry = False  # the trouble may be gone after installing or closing something: Save tries again
        self.kind = controller_kind(name)
        self.borrowed = []  # hidden device ids that belong to another program's virtual pad
        self.corner = CornerFilter()
        self.ax, self.ay, self.duos, self.seen = Pair(), Pair(), [], None
        self.prev = [1] * len(BUTTONS)  # buttons already held at connect are not new presses
        self.raw, self.btn, self.lt, self.rt = (), [], 0, 0
        self.rumble = self.rumbling = (0, 0)

    def read(self, cfg, engine):
        """Poll the controller; returns cleaned (x, y, [pair results])."""
        ctl = self.ctl
        btn = [ctl.get_button(b) for b in range(NSDL)]
        self.lt, self.rt = ctl.get_axis(4), ctl.get_axis(5)
        btn += [self.lt > 16000, self.rt > 16000]
        for b, now in enumerate(btn):
            if now and not self.prev[b]:
                engine.pressed = b
        self.prev = self.btn = btn
        if cfg is not self.seen:  # settings changed: fresh state for new button pairs, held ones carry on
            old = {(c["a"], c["b"]): p for c, p in zip(self.seen["pairs"], self.duos)} if self.seen else {}
            self.seen, self.duos = cfg, [old.get((c["a"], c["b"])) or Pair() for c in cfg["pairs"]]
        bind = cfg["bind"]
        x = self.ax.update(cfg["mode"], bool(btn[bind["left"]]), bool(btn[bind["right"]]))
        y = self.ay.update(cfg["mode"], bool(btn[bind["up"]]), bool(btn[bind["down"]]), vertical=True)
        duo = [p.update(c["mode"], bool(btn[c["a"]]), bool(btn[c["b"]])) for p, c in zip(self.duos, cfg["pairs"])]
        if not cfg["enabled"]:
            x = y = 0
        if cfg["enabled"] and cfg["corner"]:
            x, y = self.corner.update(x, y, cfg["corner"] / 1000, time.perf_counter())
        else:
            self.corner = CornerFilter()
        self.raw = tuple(d for d in DIRS if btn[bind[d]])
        return x, y, duo

    def send(self, cfg, x, y, duo):
        """Update the virtual pad: bound buttons are swallowed and re-sent cleaned, everything else
        passes straight through. When cleaning is off the virtual pad mirrors the real one."""
        # shortcut: paired paddles / touchpad / misc have no Xbox 360 button, so they only work with keyboard output
        ctl, btn, on = self.ctl, self.btn, cfg["enabled"]
        bound, emit = (set(cfg["bind"].values()) if on else set()), set()
        if on:
            for c, v in zip(cfg["pairs"], duo):
                bound |= {c["a"], c["b"]}
                if v:
                    emit.add(c["a"] if v < 0 else c["b"])
        mask = sum(XBITS[b] for b in range(len(XBITS)) if (btn[b] and b not in bound) or b in emit)
        lx, ly = ctl.get_axis(0), min(32767, -ctl.get_axis(1))  # SDL Y is down-positive
        if cfg["pad_target"] in ("dpad", "both"):
            mask |= (y < 0) * 1 | (y > 0) * 2 | (x < 0) * 4 | (x > 0) * 8
        if cfg["pad_target"] in ("stick", "both") and (x or y):
            lx, ly = x * 32767, -y * 32767
        rep = (mask, max(0, self.lt) >> 7 if LT not in bound or LT in emit else 0,
               max(0, self.rt) >> 7 if RT not in bound or RT in emit else 0,
               lx, ly, ctl.get_axis(2), min(32767, -ctl.get_axis(3)))
        if rep != self.sent:
            r = self.pad.report
            (r.wButtons, r.bLeftTrigger, r.bRightTrigger,
             r.sThumbLX, r.sThumbLY, r.sThumbRX, r.sThumbRY) = rep
            self.pad.update()
            self.sent = rep
        if self.rumble != self.rumbling:
            self.rumbling = self.rumble
            try:
                # shortcut: SDL caps one rumble call at ~65 s; re-send on a timer if a game holds rumble longer
                ctl.rumble(self.rumbling[0] / 255, self.rumbling[1] / 255, 0xFFFF)
            except Exception:
                pass  # controller has no rumble

    def close(self):
        """Stop rumble and unplug the virtual pad. The pad must be dropped by hand: its rumble callback
        refers back to this Slot, so letting go of the Slot alone would leave the pad plugged in."""
        if self.rumbling != (0, 0):
            try:
                self.ctl.rumble(0, 0, 0)
            except Exception:
                pass
        self.pad = None


# --- tray icon + settings window ---

# Themes: (background, text, accent, second highlight). Original palettes; the character ones
# are only named after who inspired them. Every other colour is derived, and test_socd.py
# checks contrast for each theme.
THEMES = {
    "Midnight": ("#14141c", "#e8e8f0", "#ff3b4e", "#ffc233"),
    "Daylight": ("#f4f5f8", "#1a1b22", "#c81e3a", "#a85f00"),
    "Kazuya": ("#0b0a10", "#efeaf7", "#8a5cff", "#ff3030"),      # devil violet, red eye
    "Heihachi": ("#14100a", "#f7efe0", "#f2a100", "#ff5a2a"),    # tiger gold on black
    "Bryan": ("#111410", "#eef0e6", "#c4d600", "#ff5a3c"),       # acid green, gunmetal
    "Fahkumram": ("#1a0c08", "#fbeedd", "#f03a1e", "#f0b429"),   # red and gold ink
    "Reina": ("#140a1e", "#f8eefc", "#ff4fd8", "#9fd8ff"),       # magenta lightning
}
BADGE, BADGE_FG = "#0c0c12", "#e8e8f0"  # button glyphs sit on a dark badge in every theme


def _rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def mix(a, b, t):
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(_rgb(a), _rgb(b)))


def luminance(h):
    c = [v / 255 for v in _rgb(h)]
    c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def contrast(a, b):
    lo, hi = sorted((luminance(a), luminance(b)))
    return (hi + 0.05) / (lo + 0.05)


def palette(name):
    bg, fg, accent, second = THEMES[name]
    dark = luminance(bg) < 0.4
    return dict(
        BG=bg, FG=fg, ACCENT=accent, AMBER=second, DARK=dark,
        FIELD=mix(bg, fg, 0.07), OFF=mix(bg, fg, 0.10), HOVER=mix(bg, fg, 0.14),
        BORDER=mix(bg, fg, 0.24), DIM=mix(bg, fg, 0.42), MUTED=mix(bg, fg, 0.68),
        ON_ACCENT=max(("#000000", "#ffffff"), key=lambda c: contrast(c, accent)),
        ACCENT_HOVER=mix(accent, fg, 0.2), ACCENT_DOWN=mix(accent, bg, 0.25),
        GOOD="#3ddc84" if dark else "#0b5e2c", BAD="#ff7b7b" if dark else "#a3161f")


def apply_theme(name):
    globals().update(palette(name))  # colours are module globals, read when widgets are (re)built


apply_theme("Midnight")
FONT, FONT_BOLD, FONT_TITLE, FONT_SMALL = (("Segoe UI", 10), ("Segoe UI Semibold", 10),
                                           ("Segoe UI Semibold", 15), ("Segoe UI", 9))
GAP = 8  # spacing unit; all padding is a multiple of it

# Arrow pointing right, in a unit box; rotated to draw all eight notation directions.
ARROW_SHAPE = [(-0.5, -0.16), (0.05, -0.16), (0.05, -0.45), (0.5, 0), (0.05, 0.45), (0.05, 0.16), (-0.5, 0.16)]


# Per controller family: display name, names of the 23 bindable buttons, face-button glyphs
# (letter or shape + colour), and short labels for the non-face, non-d-pad buttons.
_DPAD = ["D-pad up", "D-pad down", "D-pad left", "D-pad right"]
_PADDLES = ["Paddle 1", "Paddle 2", "Paddle 3", "Paddle 4", "Touchpad"]
LAYOUTS = {
    "xbox": ("Xbox", BUTTONS,
             [("A", "#6ddc5a"), ("B", "#ff5a5a"), ("X", "#5aa0ff"), ("Y", "#ffd23c")],
             ["BK", "G", "ST", "L3", "R3", "LB", "RB", "M", "P1", "P2", "P3", "P4", "TP", "LT", "RT"]),
    "playstation": ("PlayStation",
                    ["Cross", "Circle", "Square", "Triangle", "Share", "PS", "Options", "L3", "R3", "L1", "R1"]
                    + _DPAD + ["Mic"] + _PADDLES + ["L2", "R2"],
                    [("cross", "#7aa7ff"), ("circle", "#ff6b6b"), ("square", "#f29be0"), ("triangle", "#5fe0b0")],
                    ["SH", "PS", "OP", "L3", "R3", "L1", "R1", "M", "P1", "P2", "P3", "P4", "TP", "L2", "R2"]),
    "switch": ("Nintendo Switch",
               ["A", "B", "X", "Y", "Minus", "Home", "Plus", "L stick", "R stick", "L", "R"]
               + _DPAD + ["Capture"] + _PADDLES + ["ZL", "ZR"],
               [("A", BADGE_FG), ("B", BADGE_FG), ("X", BADGE_FG), ("Y", BADGE_FG)],
               ["-", "H", "+", "LS", "RS", "L", "R", "C", "P1", "P2", "P3", "P4", "TP", "ZL", "ZR"]),
    # Leverless boards; face buttons numbered as in Tekken (X Y / A B = 1 2 / 3 4)
    "hitbox": ("Leverless", BUTTONS,
               [("3", "#ff9800"), ("4", "#ff9800"), ("1", "#ff9800"), ("2", "#ff9800")],
               ["BK", "G", "ST", "L3", "R3", "LB", "RB", "M", "P1", "P2", "P3", "P4", "TP", "LT", "RT"]),
}


ICONS = {"auto": "Automatic", **{k: v[0] for k, v in LAYOUTS.items()}}


def controller_kind(name, vid=0):
    """Guess the controller family from the name SDL reports and the maker's USB id."""
    n = (name or "").lower()
    if any(k in n for k in ("ps1", "ps2", "ps3", "ps4", "ps5", "dualshock", "dualsense", "playstation", "sony")):
        return "playstation"
    if any(k in n for k in ("nintendo", "switch", "joy-con", "joycon", "pro controller")):
        return "switch"
    if any(k in n for k in ("hori fighting stick", "hitbox", "leverless", "mixbox")):
        return "hitbox"
    return {0x054C: "playstation", 0x057E: "switch"}.get(vid, "xbox")


# Symbols for the buttons that have one; the others show their short label.
SYMBOLS = {"xbox": {4: "windows", 5: "home", 6: "menu", 15: "share"},
           "playstation": {4: "rays", 6: "menu", 15: "mic"},
           "switch": {4: "minus", 5: "home", 6: "plus", 15: "capture"}}
SYMBOLS["hitbox"] = SYMBOLS["xbox"]


def button_icon(kind, b, size=24, state=None, arm=False):
    """Picture of button b in the given controller family, as a PIL image with a transparent background.
    state: None = at rest, "sent" = pressed and reaches the game, "cut" = pressed but cleaned away.
    arm: draw a d-pad direction as one arm of the cross instead of the whole cross."""
    from PIL import Image, ImageDraw, ImageFont
    k = 8  # draw large, then shrink, for smooth edges
    n = size * k
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    _, _, face, short = LAYOUTS[kind]
    col = face[b][1] if b < 4 else BADGE_FG
    edge = col if b < 4 else mix(BADGE, BADGE_FG, 0.55)
    fill, ink, rim = BADGE, col, max(1.4, size / 20)
    if state == "sent":
        fill, ink, edge = ACCENT, ON_ACCENT, ACCENT
    elif state == "cut":
        edge, rim = AMBER, size / 10
    rim = round(rim * k)
    thick = n * 0.075

    def stroke(*pts, width=thick, colour=ink):  # a line with round ends, in parts of the picture's size
        pts = [(x * n, y * n) for x, y in pts]
        d.line(pts, fill=colour, width=round(width), joint="curve")
        for x, y in (pts[0], pts[-1]):
            d.ellipse((x - width / 2, y - width / 2, x + width / 2, y + width / 2), fill=colour)

    def text(label, px, cy=0.5):
        try:
            font = ImageFont.truetype("segoeuib.ttf", round(px * n))
        except OSError:
            font = ImageFont.load_default(round(px * n))
        box = d.textbbox((0, 0), label, font=font)
        d.text(((n - box[0] - box[2]) / 2, cy * n - (box[1] + box[3]) / 2), label, fill=ink, font=font)

    def shape(x0, y0, x1, y1, radius, corners=None):
        d.rounded_rectangle((x0 * n, y0 * n, x1 * n - 1, y1 * n - 1), radius * n, fill=fill, outline=edge, width=rim,
                            corners=corners)

    def arrow(cx, cy, dx, dy, length, colour):  # solid triangle
        w = length * 0.62
        d.polygon([((cx + dx * length / 2) * n, (cy + dy * length / 2) * n),
                   ((cx - dx * length / 2 + dy * w) * n, (cy - dy * length / 2 + dx * w) * n),
                   ((cx - dx * length / 2 - dy * w) * n, (cy - dy * length / 2 - dx * w) * n)], fill=colour)

    def disc():
        d.ellipse((n * 0.03, n * 0.03, n * 0.97, n * 0.97), fill=fill, outline=edge, width=rim)

    def symbol(name):
        if name == "cross":
            stroke((0.33, 0.33), (0.67, 0.67))
            stroke((0.33, 0.67), (0.67, 0.33))
        elif name == "circle":
            d.ellipse((n * 0.29, n * 0.29, n * 0.71, n * 0.71), outline=ink, width=round(thick))
        elif name == "square":
            d.rounded_rectangle((n * 0.31, n * 0.31, n * 0.69, n * 0.69), n * 0.03, outline=ink, width=round(thick))
        elif name == "triangle":
            stroke((0.5, 0.27), (0.72, 0.64), (0.28, 0.64), (0.5, 0.27))
        elif name == "windows":  # two overlapping panes
            d.rectangle((n * 0.28, n * 0.3, n * 0.56, n * 0.53), outline=ink, width=round(n * 0.06))
            d.rectangle((n * 0.42, n * 0.45, n * 0.73, n * 0.71), fill=ink)
            d.rectangle((n * 0.48, n * 0.51, n * 0.67, n * 0.65), fill=fill)
        elif name == "menu":
            for y in (0.35, 0.5, 0.65):
                stroke((0.32, y), (0.68, y), width=n * 0.07)
        elif name == "home":
            d.polygon([(n * x, n * y) for x, y in ((0.5, 0.24), (0.79, 0.52), (0.21, 0.52))], fill=ink)
            d.rectangle((n * 0.31, n * 0.5, n * 0.69, n * 0.74), fill=ink)
            d.rectangle((n * 0.44, n * 0.57, n * 0.56, n * 0.75), fill=fill)
        elif name == "share":  # arrow leaving a tray
            stroke((0.3, 0.52), (0.3, 0.72), (0.7, 0.72), (0.7, 0.52), width=n * 0.065)
            stroke((0.5, 0.58), (0.5, 0.3), width=n * 0.065)
            stroke((0.38, 0.38), (0.5, 0.26), (0.62, 0.38), width=n * 0.065)
        elif name == "rays":
            stroke((0.5, 0.52), (0.5, 0.27))
            stroke((0.38, 0.6), (0.25, 0.42))
            stroke((0.62, 0.6), (0.75, 0.42))
            stroke((0.38, 0.72), (0.62, 0.72))
        elif name == "mic":
            d.rounded_rectangle((n * 0.41, n * 0.22, n * 0.59, n * 0.54), n * 0.09, fill=ink)
            d.arc((n * 0.31, n * 0.3, n * 0.69, n * 0.65), 0, 180, fill=ink, width=round(n * 0.06))
            stroke((0.5, 0.64), (0.5, 0.76), width=n * 0.06)
            stroke((0.4, 0.77), (0.6, 0.77), width=n * 0.06)
        elif name in ("plus", "minus"):
            stroke((0.31, 0.5), (0.69, 0.5), width=n * 0.1)
            if name == "plus":
                stroke((0.5, 0.31), (0.5, 0.69), width=n * 0.1)
        elif name == "capture":
            d.rounded_rectangle((n * 0.29, n * 0.29, n * 0.71, n * 0.71), n * 0.07, outline=ink, width=round(n * 0.065))
            d.ellipse((n * 0.41, n * 0.41, n * 0.59, n * 0.59), fill=ink)
        else:
            text(name, 0.56)

    if b < 4:
        disc()
        symbol(face[b][0])
    elif 11 <= b <= 14:
        dx, dy = [(0, -1), (0, 1), (-1, 0), (1, 0)][b - 11]
        if kind == "hitbox":  # a round button like the others, with an arrow on it
            disc()
            arrow(0.5 + dx * 0.02, 0.5 + dy * 0.02, dx, dy, 0.34, ink)
        elif arm:  # pointed towards the middle of the cross
            pts = [(-0.47, 0), (-0.14, -0.33), (0.37, -0.33), (0.47, -0.23), (0.47, 0.23), (0.37, 0.33), (-0.14, 0.33)]
            for colour, f in ((edge, 1), (fill, 1 - 2.3 * rim / n)):
                d.polygon([((0.5 + (x * dx - y * dy) * f) * n, (0.5 + (x * dy + y * dx) * f) * n) for x, y in pts], fill=colour)
            arrow(0.5 + dx * 0.14, 0.5 + dy * 0.14, dx, dy, 0.28, ink)
        else:  # the whole cross with this arm lit
            for colour, g in ((edge, 0), (fill, rim / n)):
                d.rounded_rectangle(((0.33 + g) * n, (0.03 + g) * n, (0.67 - g) * n, (0.97 - g) * n), n * 0.06, fill=colour)
                d.rounded_rectangle(((0.03 + g) * n, (0.33 + g) * n, (0.97 - g) * n, (0.67 - g) * n), n * 0.06, fill=colour)
            cx, cy, g = 0.5 + dx * 0.3, 0.5 + dy * 0.3, 0.17
            d.rounded_rectangle(((cx - g) * n, (cy - g) * n, (cx + g) * n, (cy + g) * n), n * 0.06, fill=AMBER)
    else:
        label = short[b - 4 if b < 11 else b - 8]
        if b in SYMBOLS[kind]:
            disc()
            symbol(SYMBOLS[kind][b])
        elif b in (7, 8):  # stick seen from above
            disc()
            d.ellipse((n * 0.17, n * 0.17, n * 0.83, n * 0.83), outline=mix(fill, ink, 0.45), width=round(n * 0.03))
            text(label, 0.36)
        elif b in (9, 10):  # bumper: wide, rounded on its outer side
            left = b == 9
            shape(0.02, 0.23, 0.98, 0.77, 0.24, (left, not left, False, False))
            text(label, 0.4)
        elif b in (LT, RT):  # trigger: tall, rounded on top
            shape(0.11, 0.04, 0.89, 0.96, 0.36, (True, True, False, False))
            text(label, 0.4, 0.55)
        elif b == 20:  # touchpad, with a fingertip
            shape(0.02, 0.17, 0.98, 0.83, 0.12)
            d.ellipse((n * 0.41, n * 0.41, n * 0.59, n * 0.59), fill=ink)
            d.ellipse((n * 0.32, n * 0.32, n * 0.68, n * 0.68), outline=ink, width=round(n * 0.045))
        elif 16 <= b <= 19:
            shape(0.06, 0.16, 0.94, 0.84, 0.3)
            text(label, 0.4)
        else:  # the PlayStation button
            disc()
            text(label, 0.42)
    return img.resize((size, size), Image.LANCZOS)


def smooth(size, draw):
    """A small transparent picture; draw(ImageDraw, n) paints it at 8 times the size."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size * 8, size * 8), (0, 0, 0, 0))
    draw(ImageDraw.Draw(img), size * 8)
    return img.resize((size, size), Image.LANCZOS)


def dot_icon(colour, hole=False, size=14):
    def draw(d, n):
        d.ellipse((n * 0.06, n * 0.06, n * 0.94, n * 0.94), fill=None if hole else colour, outline=colour,
                  width=round(n * 0.2))
    return smooth(size, draw)


def arrow_icon(dx, dy, size=22):
    return smooth(size, lambda d, n: d.polygon(arrow_points(n / 2, n / 2, dx, dy, n * 0.9), fill=FG))


def check_icon(checked, size=18):
    from PIL import Image, ImageDraw
    k = 8
    n = size * k
    img = Image.new("RGB", (n, n), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((k, k, n - k, n - k), radius=3 * k, fill=ACCENT if checked else FIELD,
                        outline=ACCENT if checked else MUTED, width=k)
    if checked:
        d.line([(n * 0.26, n * 0.52), (n * 0.44, n * 0.70), (n * 0.76, n * 0.32)], fill=ON_ACCENT,
               width=int(2.4 * k), joint="curve")
    return img.resize((size, size), Image.LANCZOS)


def arrow_points(cx, cy, dx, dy, size):
    a = math.atan2(dy, dx)
    c, s = math.cos(a), math.sin(a)
    return [v for px, py in ARROW_SHAPE
            for v in (cx + (px * c - py * s) * size, cy + (px * s + py * c) * size)]


def main():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    mutex = k32.CreateMutexW(None, False, "SOCDCleanerSingleInstance")  # held until the process exits
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: two copies would fight over the controller
        ctypes.windll.user32.MessageBoxW(None, "SOCD Cleaner is already running - look in the system tray.",
                                         "SOCD Cleaner", 0x40)
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on scaled displays
    except (OSError, AttributeError):
        pass

    import pystray

    eng = Engine(load_cfg())
    show = not CFG_PATH.exists() or "--show" in sys.argv  # first run, or asked for
    eng.start()
    apply_theme(eng.cfg["theme"])

    ui_q = queue.SimpleQueue()  # tray callbacks run on another thread; tkinter must not be touched from there

    def mode_item(k):
        return pystray.MenuItem(MODES[k], lambda: ui_q.put(("mode", k)),
                                checked=lambda item: eng.cfg["mode"] == k, radio=True)

    icon = pystray.Icon("socd", tray_image(), "SOCD Cleaner", menu=pystray.Menu(
        pystray.MenuItem("Settings", lambda: ui_q.put(("show", None)), default=True),
        pystray.MenuItem("Cleaning enabled", lambda: ui_q.put(("toggle", None)),
                         checked=lambda item: eng.cfg["enabled"]),
        pystray.MenuItem("SOCD mode", pystray.Menu(*[mode_item(k) for k in MODES])),
        pystray.MenuItem("Start with Windows", lambda: ui_q.put(("autostart", None)),
                         checked=lambda item: autostart()),
        pystray.MenuItem("Quit", lambda: ui_q.put(("quit", None)))))
    icon.run_detached()

    # The window is rebuilt from scratch on a theme change; the engine and virtual pad keep running.
    pos = None
    try:
        while True:
            pos = settings_window(eng, icon, ui_q, show, pos)
            if pos is None:
                break
            show = True
    finally:  # even if the window failed: release keys, unplug the virtual pad, un-hide the controller
        icon.stop()
        eng.stop()


def tray_image(n=64):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (n, n), BG)
    draw = ImageDraw.Draw(img)
    for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
        draw.polygon(arrow_points(n / 2 + dx * n * 0.27, n / 2 + dy * n * 0.27, dx, dy, n * 0.4), fill=ACCENT)
    return img


def settings_window(eng, icon, ui_q, show, pos):
    """Build and run the settings window. Returns None to quit, or the window position
    when it closed itself to be rebuilt in a new theme."""
    import tkinter as tk
    from tkinter import ttk

    rebuild_at = [None]
    root = tk.Tk()
    if pos:
        root.geometry(pos)
    root.title("SOCD Cleaner")
    root.resizable(False, False)
    root.configure(bg=BG)

    st = ttk.Style(root)
    st.theme_use("clam")  # the only built-in theme that honours custom colours on Windows
    st.configure(".", background=BG, foreground=FG, font=FONT, bordercolor=BORDER,
                 lightcolor=BG, darkcolor=BG, troughcolor=BG, focuscolor=AMBER)
    st.configure("Muted.TLabel", foreground=MUTED, font=FONT_SMALL)
    st.configure("Title.TLabel", font=FONT_TITLE)
    st.configure("TLabelframe", bordercolor=BORDER, padding=GAP * 1.5)
    st.configure("TLabelframe.Label", foreground=MUTED, font=FONT_BOLD)
    st.configure("TButton", background=FIELD, padding=(GAP, GAP // 2 + 1), lightcolor=FIELD, darkcolor=FIELD)
    st.map("TButton", background=[("pressed", BORDER), ("active", HOVER)],
           bordercolor=[("focus", AMBER)])
    st.configure("Accent.TButton", background=ACCENT, foreground=ON_ACCENT, font=FONT_BOLD,
                 padding=(GAP * 2, GAP - 1), lightcolor=ACCENT, darkcolor=ACCENT, bordercolor=ACCENT)
    st.map("Accent.TButton", background=[("pressed", ACCENT_DOWN), ("active", ACCENT_HOVER)])
    st.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=FG, arrowcolor=FG,
                 padding=GAP // 2)
    st.map("TCombobox", fieldbackground=[("disabled", BG), ("readonly", FIELD)],
           foreground=[("disabled", DIM), ("readonly", FG)],
           selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)],
           bordercolor=[("focus", AMBER)], arrowcolor=[("disabled", BORDER)])
    st.configure("TEntry", fieldbackground=FIELD, foreground=FG, insertcolor=FG, padding=GAP // 2)
    st.map("TEntry", fieldbackground=[("disabled", BG)], foreground=[("disabled", DIM)],
           bordercolor=[("focus", AMBER)])
    for opt, val in (("background", FIELD), ("foreground", FG), ("selectBackground", ACCENT),
                     ("selectForeground", ON_ACCENT)):
        root.option_add(f"*TCombobox*Listbox.{opt}", val)

    st.configure("TNotebook", background=BG, bordercolor=BORDER, tabmargins=(0, 0, 0, 0))
    st.configure("TNotebook.Tab", background=BG, foreground=MUTED, font=FONT_BOLD, padding=(GAP * 2, GAP - 2),
                 bordercolor=BORDER)
    st.map("TNotebook.Tab", background=[("selected", FIELD)], foreground=[("selected", FG)],
           expand=[("selected", (0, 0, 0, 0))])

    frm = ttk.Frame(root, padding=GAP * 2)
    frm.grid()
    frm.columnconfigure(0, weight=1)

    # header: name + at-a-glance state (dot and word, not colour alone)
    head = ttk.Frame(frm)
    head.grid(row=0, column=0, sticky="ew")
    head.columnconfigure(0, weight=1)
    ttk.Label(head, text="SOCD CLEANER", style="Title.TLabel").grid(row=0, column=0, sticky="w")
    pictures = {}  # (function, arguments) -> PhotoImage; kept here because tkinter doesn't keep them alive

    def picture(make, *args):
        if (make, args) not in pictures:
            pictures[make, args] = tk.PhotoImage(data=_png(make(*args)))
        return pictures[make, args]

    dot = tk.Label(head, bg=BG, bd=0, image=picture(dot_icon, MUTED))
    dot.grid(row=0, column=1, padx=(0, GAP // 2))
    state = ttk.Label(head, text="STARTING", font=FONT_BOLD)
    state.grid(row=0, column=2)

    nb = ttk.Notebook(frm)
    nb.grid(row=1, column=0, sticky="nsew", pady=(GAP, 0))
    play, buttons, options = (ttk.Frame(nb, padding=(GAP * 2, GAP, GAP * 2, GAP * 2)) for _ in range(3))
    for tab, text in ((play, "Play"), (buttons, "Buttons"), (options, "Options")):
        tab.columnconfigure(0, weight=1)
        nb.add(tab, text=text)

    cfg = eng.cfg
    bind = dict(cfg["bind"])   # direction name or (pair id, side) -> controller button
    capturing = [None]

    def key_of(names, shown):
        return next(k for k, v in names.items() if v == shown)

    def card(tab, row, title):
        box = ttk.Labelframe(tab, text=title.upper())
        box.grid(row=row, column=0, sticky="new", pady=(GAP, 0))
        box.columnconfigure(1, weight=1)
        return box

    def combo(parent, row, label, choices, current):
        name = ttk.Label(parent, text=label)
        name.grid(row=row, column=0, sticky="w", pady=GAP // 2, padx=(0, GAP * 2))
        var = tk.StringVar(value=choices[current])
        box = ttk.Combobox(parent, textvariable=var, values=list(choices.values()), state="readonly", width=30)
        box.grid(row=row, column=1, sticky="ew")
        box.bind("<<ComboboxSelected>>", lambda e: apply())
        return var, box, name

    root.unbind_class("TCombobox", "<MouseWheel>")  # changes apply at once, so scrolling past a box must not make one
    box_off, box_on = (tk.PhotoImage(data=_png(check_icon(v))) for v in (False, True))

    def check(parent, row, text, var):
        box = tk.Checkbutton(parent, text=" " + text, variable=var, image=box_off, selectimage=box_on,
                             compound="left", indicatoron=False, bd=0, relief="flat", offrelief="flat", font=FONT,
                             bg=BG, fg=FG, selectcolor=BG, activebackground=BG, activeforeground=FG,
                             disabledforeground=DIM, highlightthickness=1, highlightbackground=BG, highlightcolor=AMBER,
                             command=lambda: apply())
        box.grid(row=row, column=0, columnspan=2, sticky="w", pady=(GAP // 2, 0))
        return box

    # --- Play tab: what is pressed, what the game gets, and the rule ---

    CELL = 36

    class LiveDisplay:
        """Every button of one controller. Filled = it reaches the game; ringed = pressed but cleaned away."""

        def __init__(self, parent, kind):
            self.last, self.kind, self.items = None, kind, {}  # button index -> (canvas, picture on it)
            if kind == "hitbox":
                board = self.canvas(parent, 9, 0)
                for b, (col, row) in HITBOX_POS.items():
                    self.button(board, b, col, row)
                return
            arrows = self.canvas(parent, 3, 0)
            for b, (dx, dy) in zip(range(11, 15), VEC.values()):
                self.button(arrows, b, dx + 1, dy + 1.5)
            board = self.canvas(parent, 5, 1)
            for n, b in enumerate((0, 1, 2, 3, 15, 9, 10, LT, RT, 20, 4, 5, 6, 7, 8, 16, 17, 18, 19)):
                self.button(board, b, n % 5, n // 5)

        def canvas(self, parent, cols, column):
            c = tk.Canvas(parent, width=cols * CELL, height=4 * CELL, bg=BG, highlightthickness=0)
            c.grid(row=0, column=column, padx=(0, GAP * 2))
            return c

        def button(self, c, b, col, row):
            self.items[b] = c, c.create_image((col + 0.5) * CELL, (row + 0.5) * CELL, image=self.icon(b, None))

        def icon(self, b, state):
            return picture(button_icon, self.kind, b, CELL - 4, state, True)

        def show(self, raw, sent, raw_dirs, sent_dirs):
            now = dict(enumerate(zip(raw, sent)))
            if self.kind != "hitbox":  # the arrows show directions, whichever buttons those are on
                now.update(zip(range(11, 15), zip(raw_dirs, sent_dirs)))
            old, self.last = self.last or {}, now
            for b, (c, item) in self.items.items():
                if now[b] != old.get(b, (False, False)):  # redraw only on change
                    pressed, through = now[b]
                    state = "sent" if through else "cut" if pressed else None
                    c.itemconfigure(item, image=self.icon(b, state), tags=state or ())

    VEC = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
    live_area = ttk.Frame(play)
    live_area.grid(row=0, column=0, sticky="ew")
    live_area.columnconfigure(0, weight=1)
    live, live_shape = {}, [None]  # SDL instance id -> LiveDisplay; which controllers they were built for

    def show_live(views):
        shape = [(j, v[0], v[1]) for j, v in views.items()]
        if shape != live_shape[0]:  # a controller came or went
            live_shape[0] = None
            live.clear()
            for widget in live_area.winfo_children():
                widget.destroy()
            one = len(shape) == 1
            box = ttk.Labelframe(live_area, text="LIVE INPUT" + (f" - {shape[0][1][:40]}" if one else ""))
            box.grid(row=0, column=0, sticky="ew", pady=(GAP, 0))
            pages = ttk.Notebook(box) if len(shape) > 1 else None
            if pages:
                pages.grid(row=0, column=0)
            for n, (j, name, family) in enumerate(shape):
                page = ttk.Frame(pages or box, padding=GAP // 2)
                if pages:
                    pages.add(page, text=f"{n + 1}: {name[:12]}")
                else:
                    page.grid(row=0, column=0)
                live[j] = LiveDisplay(page, family)
            if shape:
                key = ttk.Frame(box)
                key.grid(row=1, column=0, sticky="w")
                for n, (colour, text) in enumerate(((ACCENT, "Sent to game"), (AMBER, "Pressed, but cleaned away"))):
                    spot = tk.Label(key, bg=BG, bd=0, image=picture(dot_icon, colour, bool(n)))
                    spot.grid(row=0, column=n * 2, padx=(0, GAP // 2))
                    ttk.Label(key, text=text, style="Muted.TLabel").grid(row=0, column=n * 2 + 1, padx=(0, GAP * 2))
            else:
                ttk.Label(box, text="Plug in a controller. It is picked up by itself.").grid(row=0, column=0, sticky="w")
            live_shape[0] = shape
        for j, v in views.items():
            live[j].show(*v[2:])

    rule = card(play, 1, "Direction cleaning")
    mode_var, _, _ = combo(rule, 0, "Opposites", MODES, cfg["mode"])
    rule_help = ttk.Label(rule, style="Muted.TLabel")
    rule_help.grid(row=1, column=0, columnspan=2, sticky="w")
    on_var = tk.BooleanVar(value=cfg["enabled"])
    corner_var, _, _ = combo(rule, 2, "Corner filter", CORNERS, cfg["corner"])
    ttk.Label(rule, text="Removes a stray direction just before or after a corner. Single directions\n"
              "arrive that much later. Very fast quarter circles may need it lighter or off.",
              style="Muted.TLabel").grid(row=3, column=0, columnspan=2, sticky="w")
    check(rule, 4, "Cleaning enabled", on_var)

    def install():
        from tkinter import messagebox
        need = [d for d in missing_drivers() if driver_installer(d)]
        if not need or not messagebox.askokcancel("Install drivers", "This installs " + " and ".join(need) + ", the drivers "
                                                  "the virtual pad needs.\n\nWindows will ask for administrator permission "
                                                  "for each one. HidHide needs a restart of Windows afterwards.", parent=root):
            return
        eng.installing = True
        refresh_drivers()

        def work():  # installers block until finished, so keep them off the UI thread
            try:
                install_drivers(need)
            finally:
                eng.installing = False
                ui_q.put(("drivers", None))
        threading.Thread(target=work, daemon=True).start()

    drv_btn = ttk.Button(play, style="Accent.TButton", command=install)
    retry_btn = ttk.Button(play, text="Try again", command=lambda: setattr(eng, "reload", True))

    def refresh_drivers():
        missing = missing_drivers()
        if eng.installing:
            drv_btn.configure(state="disabled", text="Installing...")
        elif missing and all(driver_installer(d) for d in missing) and eng.cfg["output"] == "pad":
            drv_btn.configure(state="normal", text="Install missing drivers: " + ", ".join(missing))
        else:
            drv_btn.grid_remove()
            return missing
        drv_btn.grid(row=2, column=0, sticky="ew", pady=(GAP, 0))
        return missing

    # --- Buttons tab: which buttons are the directions, and pairs of other buttons ---

    binds = card(buttons, 0, "Directions")
    ttk.Label(binds, text="To change one, click it and press the button on the controller. Esc cancels.",
              style="Muted.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
    bind_btns, key_vars, key_widgets = {}, {}, []  # key_widgets: only shown with keyboard output
    kind = [eng.kind]

    def label_bind(d):
        b = bind[d]
        bind_btns[d].configure(text=" " + LAYOUTS[kind[0]][1][b], image=picture(button_icon, kind[0], b), compound="left")

    def stop_capture(_event=None):
        if capturing[0]:
            label_bind(capturing[0])
            capturing[0] = None

    def start_capture(d):
        stop_capture()
        capturing[0] = d
        eng.pressed = None
        bind_btns[d].configure(text="Press a button...", image="")
        root.focus_set()  # so a key press can't click the button again

    root.bind("<Escape>", stop_capture)

    def key_field(parent, value):
        var = tk.StringVar(value=value)
        var.trace_add("write", lambda *_: apply_soon())
        return var, ttk.Entry(parent, textvariable=var, width=8, justify="center")

    key_head = ttk.Label(binds, text="Keyboard key", style="Muted.TLabel")
    key_head.grid(row=1, column=2)
    key_widgets.append(key_head)
    for i, d in enumerate(DIRS):
        name = ttk.Frame(binds)
        name.grid(row=2 + i, column=0, sticky="w", pady=GAP // 2, padx=(0, GAP * 2))
        ico = tk.Label(name, bg=BG, bd=0, image=picture(arrow_icon, *VEC[d]))
        ico.grid(row=0, column=0, padx=(0, GAP))
        ttk.Label(name, text=d.capitalize()).grid(row=0, column=1)
        bind_btns[d] = ttk.Button(binds, width=18, command=lambda d=d: start_capture(d))
        bind_btns[d].grid(row=2 + i, column=1, sticky="ew", padx=(0, GAP), pady=GAP // 4)
        label_bind(d)
        key_vars[d], entry = key_field(binds, cfg["keys"][d])
        entry.grid(row=2 + i, column=2)
        key_widgets.append(entry)

    duo_card = card(buttons, 1, "Button pairs (optional)")
    ttk.Label(duo_card, text="Apply a rule to any two other buttons, for when both are held.",
              style="Muted.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
    duo_grid = ttk.Frame(duo_card)
    duo_grid.grid(row=1, column=0, columnspan=2, sticky="w")
    pair_rows, next_id = [], [0]

    def refresh_pairs():
        full = len(pair_rows) >= MAX_PAIRS
        add_btn.configure(state="disabled" if full else "normal", text=f"Maximum of {MAX_PAIRS} pairs" if full else "+ Add pair")

    def add_pair(p=None):
        new = p is None
        if new:  # starts on the first two buttons nothing else uses
            free = [v for v in range(len(BUTTONS)) if v not in bind.values()]
            p = {"a": free[0], "b": free[1], "mode": "last", "key_a": "", "key_b": ""}
        pid = next_id[0]
        next_id[0] += 1
        rec = {"id": pid, "mode": tk.StringVar(value=PAIR_MODES[p["mode"]]), "widgets": [], "entries": []}

        def put(widget, col):
            widget.grid(row=pid, column=col, padx=(0, GAP), pady=GAP // 4)
            rec["widgets"].append(widget)
            return widget

        for col, side in ((0, "a"), (2, "b")):
            slot = (pid, side)
            bind[slot] = p[side]
            bind_btns[slot] = put(ttk.Button(duo_grid, width=14, command=lambda s=slot: start_capture(s)), col)
            label_bind(slot)
            rec["key_" + side], entry = key_field(duo_grid, p["key_" + side])
            rec["entries"].append(put(entry, col + 1))
        rules = put(ttk.Combobox(duo_grid, textvariable=rec["mode"], values=list(PAIR_MODES.values()),
                                 state="readonly", width=27), 4)
        rules.bind("<<ComboboxSelected>>", lambda e: apply())
        put(ttk.Button(duo_grid, text="Remove", command=lambda: remove_pair(rec)), 5)
        key_widgets.extend(rec["entries"])
        pair_rows.append(rec)
        refresh_pairs()
        if new:
            apply()

    def remove_pair(rec):
        stop_capture()
        for side in "ab":
            del bind[rec["id"], side], bind_btns[rec["id"], side]
        for e in rec["entries"]:
            key_widgets.remove(e)
        for wdg in rec["widgets"]:
            wdg.destroy()
        pair_rows.remove(rec)
        refresh_pairs()
        apply()

    add_btn = ttk.Button(duo_card, text="+ Add pair", command=add_pair)
    add_btn.grid(row=2, column=0, sticky="w", pady=(GAP // 2, 0))
    for p in cfg["pairs"]:
        add_pair(p)

    # --- Options tab: everything most people never need ---

    dev = card(options, 0, "Controller and output")
    ANY, EVERY = "(first one found)", "(all controllers)"
    here = cfg["controller"]
    ctl_var, ctl_box, _ = combo(dev, 0, "Controller", {"": ANY, ALL: EVERY, **({here: here} if here not in ("", ALL) else {})}, here)
    ctl_box.configure(postcommand=lambda: ctl_box.configure(values=[ANY, EVERY] + sorted(set(eng.names))))
    out_var, _, _ = combo(dev, 1, "Send to the game as", OUTPUTS, cfg["output"])
    tgt_var, tgt_box, tgt_name = combo(dev, 2, "Directions move the", TARGETS, cfg["pad_target"])
    hide_var = tk.BooleanVar(value=cfg["hide"])
    hide_box = check(dev, 3, "Hide the real controller from games", hide_var)
    look = card(options, 1, "Appearance")
    theme_var, theme_box, _ = combo(look, 0, "Theme", {t: t for t in THEMES}, cfg["theme"])
    theme_box.configure(height=12)
    icons_var, _, _ = combo(look, 1, "Button icons", ICONS, cfg["icons"])

    # --- footer: messages, then the engine's status ---

    note = ttk.Label(frm, text="", wraplength=480)
    note.grid(row=2, column=0, sticky="w", pady=(GAP, 0))
    status = ttk.Label(frm, text="", style="Muted.TLabel", wraplength=480)
    status.grid(row=3, column=0, sticky="w")

    def say(text, ok=True):
        note.configure(text=text, foreground=GOOD if ok else BAD)
        if not ok and root.state() == "withdrawn":  # nobody can see the window, so use a notification
            try:
                icon.notify(text[:200], "SOCD Cleaner")
            except Exception:
                pass  # tray icon not ready yet

    def sync():
        """Show only the options that matter for the current settings."""
        pad = eng.cfg["output"] == "pad"
        for widget in (tgt_box, tgt_name, hide_box):
            widget.grid() if pad else widget.grid_remove()
        for widget in key_widgets:
            widget.grid_remove() if pad else widget.grid()
        mode_var.set(MODES[eng.cfg["mode"]])
        on_var.set(eng.cfg["enabled"])
        rule_help.configure(text=MODE_HELP[eng.cfg["mode"]])
        refresh_drivers()

    def commit(new, done):
        """Validate, hand to the engine, write to disk."""
        old = eng.cfg
        if new == old:
            return
        try:
            check_cfg(new)
        except ValueError as e:
            say(f"Not changed: {e}.", ok=False)
            return
        eng.cfg = new
        # Only these need the controller / virtual pad reopened; everything else applies live,
        # so a change mid-game doesn't unplug the virtual pad.
        if any(old[k] != new[k] for k in ("controller", "output", "hide")):
            eng.reload = True
        try:
            save_cfg(new)
            say(done)
        except OSError as e:
            say(f"Changed, but could not write {CFG_PATH.name}: {e}.", ok=False)
        sync()
        icon.update_menu()

    def apply():
        """Use what the window shows. Every control calls this, so there is nothing to save."""
        was, problems = eng.cfg, []
        typed = {d: key_vars[d].get().strip().lower() for d in DIRS}
        used = {scancode(was["keys"][d]) for d in DIRS if typed[d] == was["keys"][d]}  # untouched keys go first

        def key(text, fallback):
            if text == fallback:
                return text
            try:
                code = scancode(text)
                if code in used:
                    raise ValueError(f"The key {text!r} is used twice")
            except ValueError as e:
                problems.append(str(e) if text else "A direction needs a key")
                return fallback  # a half-typed key changes nothing
            used.add(code)
            return text

        keyboard = key_of(OUTPUTS, out_var.get()) == "keyboard"
        new = {"theme": theme_var.get(), "icons": key_of(ICONS, icons_var.get()),
               "controller": {ANY: "", EVERY: ALL}.get(ctl_var.get(), ctl_var.get()),
               "mode": key_of(MODES, mode_var.get()), "output": key_of(OUTPUTS, out_var.get()),
               "pad_target": key_of(TARGETS, tgt_var.get()), "enabled": on_var.get(),
               "corner": key_of(CORNERS, corner_var.get()), "hide": hide_var.get(),
               "bind": {d: bind[d] for d in DIRS},
               "keys": {d: key(typed[d], was["keys"][d]) for d in DIRS} if keyboard else was["keys"],
               "pairs": [{"a": bind[r["id"], "a"], "b": bind[r["id"], "b"], "mode": key_of(PAIR_MODES, r["mode"].get()),
                          "key_a": key(r["key_a"].get().strip().lower(), ""),
                          "key_b": key(r["key_b"].get().strip().lower(), "")} for r in pair_rows]}
        commit(new, "Saved.")
        if problems and keyboard:
            say(f"Key not changed: {problems[0]}.", ok=False)
        if eng.cfg["theme"] != was["theme"]:  # close this window; main() reopens it in the new colours, same place
            apply_theme(eng.cfg["theme"])
            icon.icon = tray_image()
            rebuild_at[0] = f"+{root.winfo_x()}+{root.winfo_y()}"
            closed[0] = True
            for job in (poll_id[0], typing[0]):
                if job:
                    root.after_cancel(job)
            root.destroy()

    typing = [None]

    def apply_soon():  # a moment after the last letter, so "space" isn't tried as "s"
        if typing[0]:
            root.after_cancel(typing[0])
        typing[0] = root.after(600, apply)

    def close():
        stop_capture()
        root.withdraw()

    def session_ends():  # Windows is shutting down and will end us right after this returns
        eng.stop()
        tray_action("quit", None)

    root.protocol("WM_DELETE_WINDOW", close)
    root.protocol("WM_SAVE_YOURSELF", session_ends)
    shown_status, poll_id, closed = [None], [None], [False]
    sync()
    if load_note:
        say(load_note, ok=False)

    try:  # dark title bar to match (Windows 10 2004+ / 11)
        root.update_idletasks()
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.windll.user32.GetParent(root.winfo_id()), 20,
                                                   ctypes.byref(ctypes.c_int(int(DARK))), 4)
    except (OSError, AttributeError):
        pass
    root.iconphoto(True, tk.PhotoImage(data=_png(tray_image())))

    def tray_action(what, arg):
        if what == "quit":
            closed[0] = True
            root.destroy()
        elif what == "show":
            root.deiconify()
            root.lift()
            root.focus_force()
        elif what == "mode":
            commit({**eng.cfg, "mode": arg}, f"Rule: {MODES[arg]}.")
        elif what == "toggle":
            on = not eng.cfg["enabled"]
            commit({**eng.cfg, "enabled": on}, f"Cleaning turned {'on' if on else 'off'}.")
        elif what == "drivers":
            missing = refresh_drivers()
            say("Still missing: " + ", ".join(missing) + "." if missing else
                "Drivers installed. Restart Windows if hiding does not work yet.", ok=not missing)
            eng.reload = True
        elif what == "autostart":
            try:
                autostart(not autostart())
            except OSError as e:
                say(f"Could not change startup entry: {e}.", ok=False)
            icon.update_menu()

    def tick():
        while not closed[0] and not ui_q.empty():
            tray_action(*ui_q.get())
        if closed[0]:
            return
        d = capturing[0]
        if d and eng.pressed is not None:
            # binding a button something else already uses swaps the two
            other = next((o for o in bind if o != d and bind[o] == eng.pressed), None)
            if other:
                bind[other] = bind[d]
                label_bind(other)
            bind[d] = eng.pressed
            capturing[0] = None
            label_bind(d)
            apply()
        if eng.kind != kind[0]:  # a different controller family connected: relabel with its icons
            kind[0] = eng.kind
            for o in bind:
                if o != capturing[0]:
                    label_bind(o)
        # with the keyboard in our own window, cleaned keys would be typed into it
        eng.muted = (eng.cfg["output"] == "keyboard" and root.state() == "normal"
                     and bool(str(root.tk.call("focus"))))

        s = eng.status
        word, colour = (("CLEANING OFF", AMBER) if s.startswith("Running") and not eng.cfg["enabled"]
                        else ("RUNNING", GOOD) if s.startswith("Running")
                        else ("WAITING", AMBER) if s.startswith(("Waiting", "Starting", "Controller disconnected"))
                        else ("PROBLEM", BAD))
        state.configure(text=word)  # the dot carries the colour; the word stays full-contrast
        dot.configure(image=picture(dot_icon, colour))
        status.configure(text=s + ("\nKeys are paused while this window is in front." if eng.muted else ""))
        if eng.problem:
            retry_btn.grid(row=3, column=0, sticky="ew", pady=(GAP, 0))
        else:
            retry_btn.grid_remove()
        if s != shown_status[0]:  # tooltip + toast on connect / disconnect / errors
            first, shown_status[0] = shown_status[0] is None, s
            try:
                icon.title = f"SOCD Cleaner - {s}"[:120]  # Windows caps tooltips at 127 chars
                if not first and not s.startswith(("Waiting", "Starting")):
                    icon.notify(s[:200], "SOCD Cleaner")
            except Exception:
                pass  # tray icon not ready yet; next status change will retry
        show_live(eng.device_views)

    def poll():
        try:
            tick()
        except Exception:  # one bad refresh must not stop the next ones: the tray's Quit depends on them
            import traceback
            traceback.print_exc()
        if not closed[0]:
            poll_id[0] = root.after(50, poll)

    if not show:
        root.withdraw()
    poll()
    root.mainloop()
    return rebuild_at[0]


def _png(img):
    import base64
    import io
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue())


if __name__ == "__main__":
    main()
