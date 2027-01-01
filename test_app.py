"""Run: python test_app.py            (or only some: python test_app.py pads hide)

Runs the real engine and the real settings window against a pretend controller, virtual pad driver,
keyboard and HidHide, so it never touches real hardware, real key presses or HidHide's settings."""
import json
import os
import queue
import sys
import tempfile
import time
import tkinter as tk
import traceback
import types
from pathlib import Path

import socd

TMP = Path(tempfile.mkdtemp())
socd.CFG_PATH = TMP / "socd_config.json"
socd.JOURNAL_PATH = TMP / "socd_hidden.json"


# --- pretend hardware ---

class Dev:
    def __init__(self, name, guid, bad=False):
        World.next_id += 1
        self.id, self.name, self.guid, self.bad = World.next_id, name, guid, bad
        self.down, self.axes = set(), [0] * 6
        self.born = time.monotonic()
        self.serial = 0  # ViGEm serial number, for virtual pads
        self.blind = False  # Windows knows the device but doesn't pass it on to programs


def virtual_dev(name):
    """A virtual Xbox 360 pad; like ViGEm, it takes the lowest free serial number."""
    dev = Dev(name, X360)
    used = {d.serial for d in World.devs}
    dev.serial = next(n for n in range(1, 99) if n not in used)
    dev.blind = f"{ROOT_360}{dev.serial:02d}" in World.hidden  # real Windows: hidden on arrival = never listed
    World.devs.append(dev)
    return dev


class World:
    next_id = 0
    lag = 0.03
    gone = []     # (device, until when the controller library still lists it)
    devs = []
    sent = []     # every (scancode, down) sent to the keyboard
    hidden = []   # HidHide's saved device list
    apps = []
    active = False
    inverse = False
    fail = None   # error number HidHide answers with


class FakeController:
    def __init__(self, i):
        self.dev = visible()[i]
        if self.dev.bad:
            raise RuntimeError("Could not open controller")

    def as_joystick(self):
        return types.SimpleNamespace(get_instance_id=lambda: self.dev.id)

    def attached(self):
        return self.dev in World.devs

    def get_button(self, b):
        return b in self.dev.down

    def get_axis(self, a):
        return self.dev.axes[a]

    def rumble(self, *a):
        pass


class FakePad:
    def __init__(self):
        self.dev = virtual_dev("Xbox 360 Controller")
        self.report = types.SimpleNamespace(wButtons=0)

    def register_notification(self, callback_function):
        self.callback = callback_function

    def update(self):
        pass

    def get_index(self):
        return self.dev.serial

    def __del__(self):  # vgamepad unplugs the pad when the object is destroyed
        unplug(self.dev)


def unplug(dev):
    World.devs.remove(dev)
    World.gone.append((dev, time.monotonic() + World.lag))


def visible():
    now = time.monotonic()  # like the real library, notices changes a little later than Windows does
    World.gone = [(d, t) for d, t in World.gone if t > now]
    return [d for d, t in World.gone] + [d for d in World.devs if not d.blind and d.born < now - World.lag]


def fake_modules():
    joystick = types.SimpleNamespace(
        get_count=lambda: len(visible()),
        Joystick=lambda i: types.SimpleNamespace(get_instance_id=lambda d=visible()[i]: d.id,
                                                 get_guid=lambda d=visible()[i]: d.guid))
    controller = types.ModuleType("controller")
    controller.init = lambda: None
    controller.is_controller = lambda i: True
    controller.name_forindex = lambda i: visible()[i].name
    controller.Controller = FakeController
    pygame, sdl2, vg = types.ModuleType("pygame"), types.ModuleType("pygame._sdl2"), types.ModuleType("vgamepad")
    def init():  # real Windows: a pad that is hidden when the library starts stays silent, even once shown
        for d in World.devs:
            d.blind = d.blind or f"{ROOT_360}{d.serial:02d}" in World.hidden
    pygame.init = init
    pygame.event = types.SimpleNamespace(pump=lambda: None)
    pygame.joystick, pygame._sdl2, sdl2.controller, vg.VX360Gamepad = joystick, sdl2, controller, FakePad
    sys.modules.update({"pygame": pygame, "pygame._sdl2": sdl2, "pygame._sdl2.controller": controller, "vgamepad": vg})


def fake_io(self, function, data=None, out=0):
    H = socd.Hider
    if World.fail:
        raise OSError(None, "refused", None, World.fail)
    if function in (H.ADD_SESSION, H.CLR_SESSION):
        raise OSError(None, "not supported", None, 1)  # no released driver has these
    if function == H.GET_APPS:
        return socd.multi_sz(World.apps)
    if function == H.SET_APPS:
        World.apps = socd.from_multi_sz(data)
    if function == H.GET_DEVS:
        return socd.multi_sz(World.hidden)
    if function == H.SET_DEVS:
        World.hidden = socd.from_multi_sz(data)
    if function == H.GET_ON:
        return b"\1" if World.active else b"\0"
    if function == H.SET_ON:
        World.active = data == b"\1"
    if function == H.GET_INVERSE:
        return b"\1" if World.inverse else b"\0"
    return b""


X360 = "030000005e0400008e02000000000000"
PS4 = "030000004c050000c405000000000000"
fake_modules()
socd.Hider._io = fake_io
ROOT_360 = "USB\\VID_045E&PID_028E\\"


def fake_instances(vid, pid, ours=()):
    found = [f"{ROOT_360}{d.serial:02d}" for d in World.devs if d.serial and (vid, pid) == (0x045E, 0x028E)]
    real = any(not d.serial and socd.guid_vid_pid(d.guid) == (vid, pid) for d in World.devs)
    return [i for i in found if i not in ours] + [f"HID\\VID_{vid:04X}&PID_{pid:04X}\\REAL"] * real


socd.device_instances = fake_instances
socd.listed_360 = lambda: [f"{ROOT_360}{d.serial:02d}" if d.serial else f"REAL{d.id}"
                           for d in World.devs if not d.blind and d.guid == X360]
socd.device_present = lambda i: i in fake_instances(0x045E, 0x028E)
socd.virtual_root = lambda i: i if i.startswith(ROOT_360) else ""
socd.missing_drivers = lambda: []  # GitHub's machines have no drivers; the result must not depend on that
socd.send_key = lambda key, down: World.sent.append((key, down))


def config(**kw):
    return {**json.loads(json.dumps(socd.DEFAULTS)), **kw}


def until(test, what, limit=6):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if test():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out: {what}")


def virtual_pads():
    return sum(d.name == "Xbox 360 Controller" for d in World.devs)


class Running:
    """An engine on pretend hardware, stopped and cleaned up afterwards."""
    def __init__(self, devs, **cfg):
        World.devs, World.sent, World.fail, World.inverse = list(devs), [], None, False
        World.gone = []
        self.e = socd.Engine(config(**cfg))

    def __enter__(self):
        self.e.start()
        return self.e

    def __exit__(self, *a):
        self.e.running = False
        self.e.join(4)
        assert not self.e.is_alive()


# --- engine ---

def test_old_pads_are_unplugged():
    a = Dev("Pad A", PS4)
    with Running([a], controller=socd.ALL) as e:
        until(lambda: e.status.startswith("Running"), "start")
        time.sleep(1.3)
        for _ in range(2):
            e.reload = True
            time.sleep(1.8)
            assert virtual_pads() == 1, virtual_pads()
            assert e.status.startswith("Running on Pad A - "), e.status
        World.devs.remove(a)
        until(lambda: virtual_pads() == 0, "virtual pad unplugged with the controller")
        World.devs.append(Dev("Pad A", PS4))
        until(lambda: e.status.startswith("Running on Pad A - "), "replug")
        assert virtual_pads() == 1


def test_two_real_360_pads_at_start():
    with Running([Dev("Real 1", X360), Dev("Real 2", X360)], controller=socd.ALL) as e:
        until(lambda: e.status.startswith("Running"), "start")
        time.sleep(2.5)
        assert e.status.startswith("Running on Real 1 + Real 2"), e.status
        assert virtual_pads() == 2


def test_crash_then_restart_gives_controller_back():
    World.hidden, World.active = ["USER\\OWN"], False
    h = socd.Hider()
    h.hide(["DEV\\1"])
    assert World.hidden == ["USER\\OWN", "DEV\\1"] and World.active
    h = socd.Hider()  # the first one "crashed": nothing was cleaned up
    h.hide(["DEV\\1"])
    h.unhide()
    assert World.hidden == ["USER\\OWN"], World.hidden
    assert not World.active, "HidHide was off before, so it must be off again"
    assert not socd.JOURNAL_PATH.exists()
    h.hide(["DEV\\1"])
    World.fail = 5
    h.unhide()           # refused: must be remembered and retried
    World.fail = None
    socd.Hider().unhide()
    assert World.hidden == ["USER\\OWN"]
    World.hidden = []


def test_engine_frees_controller_left_hidden():
    h = socd.Hider()
    h.hide(["DEV\\1"])
    with Running([], hide=False):
        until(lambda: World.hidden == [], "left-over entry removed at start")


def test_restart_after_crash_still_hears_the_pad():
    with Running([]) as e:
        World.hidden = []
        source = virtual_dev("HIDToXInput pad")
        until(lambda: World.hidden, "hidden")
        left = socd.JOURNAL_PATH.read_bytes(), list(World.hidden)
    socd.JOURNAL_PATH.write_bytes(left[0])  # as if it had been killed: still hidden, and on record
    World.hidden = left[1]
    with Running([source]) as e:
        source.down = {13}
        until(lambda: e.device_views and next(iter(e.device_views.values()))[3][13], "presses are heard")
    World.hidden = []


def test_hide_messages():
    for fail, words in ((2, "not installed"), (5, "another program")):
        with Running([Dev("Pad", PS4)]) as e:
            World.fail = fail
            until(lambda: words in e.status, f"{words}: {e.status}")
            assert e.problem
        World.fail = None
    with Running([Dev("Pad", PS4)]) as e:
        World.inverse = True
        until(lambda: "inverse" in e.status, "inverse note")
    World.inverse = False


def test_identical_pads_not_hidden_unless_all_cleaned():
    two = [Dev("Twin", PS4), Dev("Twin", PS4)]
    with Running(two) as e:
        until(lambda: e.status.startswith("Running"), "start")
        assert World.hidden == [] and "NOT hidden" in e.status, e.status
    with Running(two, controller=socd.ALL) as e:
        until(lambda: World.hidden, "hidden when both are cleaned")
        until(lambda: len(e.device_views) == 2, "one live view each")


def test_another_programs_virtual_pad():
    """HIDToXInput -> SOCD Cleaner -> game: its pad is read and hidden, ours never is."""
    with Running([]) as e:
        for _ in range(2):
            source = virtual_dev("HIDToXInput pad")
            until(lambda: "other program's virtual controller is hidden" in e.status, "chained: " + e.status)
            assert World.hidden == [ROOT_360 + "01"] and virtual_pads() == 1, World.hidden
            time.sleep(1.3)
            assert e.status.startswith("Running on HIDToXInput pad - ") and len(e.device_views) == 1, e.status
            source.down = {13}
            until(lambda: next(iter(e.device_views.values()))[3][13], "its buttons are read")
            e.reload = True
            time.sleep(1.8)
            assert World.hidden == [ROOT_360 + "01"] and virtual_pads() == 1
            unplug(source)
            until(lambda: virtual_pads() == 0 and World.hidden == []
                  and e.status.startswith("Controller disconnected"), "nothing left behind when it stops")
    real, FakePad.get_index = FakePad.get_index, lambda self: 77  # the driver names it differently than we expect
    try:
        with Running([]) as e:
            virtual_dev("HIDToXInput pad")
            until(lambda: "NOT hidden" in e.status, "unsure which is ours: " + e.status)
            assert World.hidden == [], "could have hidden our own pad"
    finally:
        FakePad.get_index = real
    hori = Dev("HORI", "030000000d0f0000fb01000000000000")
    with Running([hori], controller=socd.ALL) as e:  # our pad takes 01 first, the other program gets 02
        until(lambda: virtual_pads() == 1, "first")
        time.sleep(1.3)
        virtual_dev("HIDToXInput pad")
        until(lambda: len(e.device_views) == 2, "both cleaned")
        assert ROOT_360 + "02" in World.hidden and len(World.hidden) == 2, World.hidden
    assert World.hidden == []


def test_other_program_restarts_quickly():
    with Running([]) as e:
        source = virtual_dev("HIDToXInput pad")
        until(lambda: World.hidden, "hidden")
        for pause in (0.15, 0.15, 0.6, 1.2, 0.15):
            unplug(source)
            time.sleep(pause)
            source = virtual_dev("HIDToXInput pad")
            assert not source.blind, "its old entry was still hidden when the new pad arrived"
            until(lambda: World.hidden == [ROOT_360 + "01"] and virtual_pads() == 1, "picked up again")
            source.down = {13}
            until(lambda: e.device_views and next(iter(e.device_views.values()))[3][13], "and read")
        unplug(source)
        time.sleep(1)
        for _ in range(20):  # must not start reading its own closing pad, over and over
            assert virtual_pads() == 0 and World.hidden == [] and not e.device_views, e.status
            time.sleep(0.05)
    World.hidden = [ROOT_360 + "01"]  # left behind, and the other program started before us
    with Running([]) as e:
        assert virtual_dev("HIDToXInput pad").blind
        until(lambda: "restart that program" in e.status, "says what to do: " + e.status)
    World.hidden = []


def test_bad_controller_does_not_stop_the_good_one():
    with Running([Dev("Broken", X360, bad=True), Dev("Good", PS4)], controller=socd.ALL) as e:
        until(lambda: e.status.startswith("Running on Good"), "good one runs")
        time.sleep(1.5)
        assert e.status.startswith("Running on Good"), e.status


def test_bluetooth_le_ids():
    assert socd.is_device(r"BTHLEDEVICE\{00001812-0000-1000-8000-00805F9B34FB}_DEV_VID&02045E_PID&0B13_REV&0509\1", 0x045E, 0x0B13)
    assert not socd.is_device(r"BTHLEDEVICE\{00001812-0000-1000-8000-00805F9B34FB}_DEV_VID&02045E_PID&0B13\1", 0x045E, 0x0B12)


PAIR = {"a": 0, "b": 1, "mode": "last", "key_a": "j", "key_b": "k"}


def test_keyboard_output():
    code = socd.scancode
    a, b = Dev("A", PS4), Dev("B", PS4)
    with Running([a, b], controller=socd.ALL, output="keyboard", pairs=[PAIR]) as e:
        until(lambda: len(e.device_views) == 2, "start")
        a.down, b.down = {0}, {1}
        until(lambda: (code("j"), True) in World.sent and (code("k"), True) in World.sent, "both pair keys")
        a.down, b.down = set(), set()
        time.sleep(0.1)
        for _ in range(5):
            World.sent.clear()
            a.down = {13}
            time.sleep(0.05)
            a.down = {13, 14}
            time.sleep(0.05)
            assert World.sent == [(code("a"), True), (code("a"), False), (code("d"), True)], World.sent
            a.down = set()
            time.sleep(0.05)
        a.down = {13}
        time.sleep(0.05)
        e.muted = True
        until(lambda: World.sent[-1] == (code("a"), False), "released when our own window takes the keyboard")
        e.muted = False
        until(lambda: World.sent[-1] == (code("a"), True), "pressed again")
    assert World.sent[-1] == (code("a"), False), "key left stuck on quit"


def test_pairs_survive_other_settings():
    ctl = types.SimpleNamespace(down=set(), get_axis=lambda a: 0)
    ctl.get_button = lambda b: b in ctl.down
    s, e = socd.Slot(ctl, "x"), types.SimpleNamespace(pressed=None)
    cfg = config(pairs=[PAIR])
    s.read(cfg, e)
    ctl.down = {1}
    s.read(cfg, e)
    ctl.down = {0, 1}
    assert s.read(cfg, e)[2] == [-1]
    assert s.read({**cfg, "theme": "Reina", "pairs": [dict(PAIR)]}, e)[2] == [-1]
    assert s.read({**cfg, "pairs": [{**PAIR, "b": 2}]}, e)[2] == [-1]


def test_corner_filter():
    N, D, R, DR, L = (0, 0), (0, 1), (1, 0), (1, 1), (-1, 0)

    def play(steps, window=30):
        """steps: (direction, ms held). Returns what the game sees as [(direction, ms)], polled every ms."""
        f, seen, t = socd.CornerFilter(), [], 0
        for d, ms in steps:
            for _ in range(ms):
                out = f.update(*d, window / 1000, t / 1000)
                if seen and seen[-1][0] == out:
                    seen[-1][1] += 1
                else:
                    seen.append([out, 1])
                t += 1
        return seen

    def order(steps, **kw):
        return [d for d, _ in play(steps, **kw)]
    assert order([(N, 5), (D, 12), (DR, 80), (R, 15), (N, 50)]) == [N, DR, N], "strays before and after"
    assert order([(N, 5), (DR, 80), (R, 15), (DR, 40), (N, 50)]) == [N, DR, N], "a flicker in the middle"
    assert order([(N, 5), (D, 60), (DR, 40), (R, 60), (N, 50)]) == [N, D, DR, R, N], "a real quarter circle stays"
    assert order([(N, 5), (D, 12), (DR, 80), (R, 15), (N, 50)], window=0) == [N, D, DR, R, N], "off changes nothing"
    assert play([(N, 5), (R, 100), (N, 50)])[1] in ([R, 69], [R, 70], [R, 71]), "a straight one waits for the window"
    tap = play([(N, 5), (R, 10), (N, 60)])
    assert [d for d, _ in tap] == [N, R, N] and tap[1][1] >= 17, "a quick tap must still reach the game"
    assert order([(N, 5), (R, 20), (N, 40), (R, 20), (N, 60)]) == [N, R, N, R, N], "double tap"
    assert play([(R, 60), (L, 60)])[-1] == [L, 60], "switching sides is never delayed"
    ctl = types.SimpleNamespace(down=set(), get_axis=lambda a: 0)
    ctl.get_button = lambda b: b in ctl.down
    s, e = socd.Slot(ctl, "x"), types.SimpleNamespace(pressed=None)
    s.read(config(corner=50), e)
    ctl.down = {14}
    assert s.read(config(corner=50), e)[:2] == (0, 0) and s.read(config(), e)[:2] == (1, 0)
    for wrong in (7, "30", None, True):
        try:
            socd.check_cfg(config(corner=wrong))
        except ValueError:
            continue
        raise AssertionError(f"accepted {wrong!r}")


def test_live_state():
    def state(down, x=0, y=0, duo=(), **kw):
        raw, sent, dirs_raw, dirs_sent = socd.live_state(config(**kw), [b in down for b in range(23)], x, y, duo)
        return {b for b, v in enumerate(sent) if v}, dirs_raw, dirs_sent
    no, up, left, lr = (False,) * 4, (True, False, False, False), (False, False, True, False), (False, False, True, True)
    assert state({0}) == ({0}, no, no)
    assert state({13, 14}, x=-1) == ({13}, lr, left)
    assert state({0}, y=-1, bind={"up": 0, "down": 12, "left": 13, "right": 14}) == ({0}, up, up)
    assert state({11}, enabled=False) == ({11}, up, up)
    assert state({11}, enabled=False, output="keyboard") == (set(), up, no)
    assert state({5, 0}, output="keyboard") == (set(), no, no)
    assert state({0, 1}, duo=[1], pairs=[PAIR], output="keyboard") == ({1}, no, no)
    assert state({0, 1}, duo=[1], pairs=[{**PAIR, "key_b": ""}], output="keyboard") == (set(), no, no)
    assert state({16}) == (set(), no, no), "paddles do not exist on an Xbox 360 pad"


def test_non_latin_layout_and_damaged_settings():
    real = socd.ctypes
    user32 = types.SimpleNamespace(VkKeyScanW=lambda c: -1, MapVirtualKeyW=lambda *a: 0)
    socd.ctypes = types.SimpleNamespace(windll=types.SimpleNamespace(user32=user32))
    try:
        assert socd.scancode("w") == (0x11, 0) and socd.scancode("1") == (0x02, 0)
        socd.check_cfg(socd.DEFAULTS)
    finally:
        socd.ctypes = real
    socd.CFG_PATH.write_text("{broken")
    assert socd.load_cfg() == socd.DEFAULTS
    assert socd.load_note and socd.CFG_PATH.with_name("socd_config.bad.json").read_text() == "{broken"
    socd.CFG_PATH.unlink()
    socd.load_cfg()
    assert not socd.load_note, "a first run is not an error"


def test_families():
    assert socd.controller_kind("HORI Fighting Commander") == "xbox"
    assert socd.controller_kind("Hitbox") == "hitbox"
    assert socd.controller_kind("PS1 Controller") == "playstation"
    assert socd.controller_kind("Wireless Controller", 0x054C) == "playstation"  # what a DualShock 4 calls itself
    assert socd.controller_kind("Gamepad", 0x057E) == "switch"


def test_icons_follow_the_real_controller():
    def shown(e):
        return [v[1] for v in e.device_views.values()]
    real = Dev("PS1 Controller", PS4)
    vid, pid = socd.guid_vid_pid(PS4)
    World.hidden = [f"HID\\VID_{vid:04X}&PID_{pid:04X}\\1"]  # hidden by the program that translates it
    try:
        with Running([real], controller="Xbox 360 Controller") as e:
            source = virtual_dev("Xbox 360 Controller")
            until(lambda: shown(e) == ["playstation"] and e.kind == "playstation", "icons of the pad behind it")
            unplug(real)
            until(lambda: shown(e) == ["xbox"], "real one unplugged")
            World.devs.append(Dev("Nintendo Switch Pro Controller", PS4))
            until(lambda: shown(e) == ["switch"], "another type plugged in")
            e.cfg = {**e.cfg, "icons": "hitbox"}
            until(lambda: shown(e) == ["hitbox"] and e.kind == "hitbox", "chosen by hand")
            assert virtual_pads() == 2 and source in World.devs, "the source and one cleaned pad"
        World.hidden = []
        with Running([Dev("PS1 Controller", PS4)], controller="Xbox 360 Controller") as e:
            virtual_dev("Xbox 360 Controller")
            until(lambda: shown(e), "running")
            time.sleep(0.3)
            assert shown(e) == ["xbox"], ("a controller that isn't hidden is somebody else's", shown(e), e.status, World.hidden)
    finally:
        World.hidden = []


# --- settings window ---

class Icon:
    def __init__(self):
        self.notes = []

    def update_menu(self):
        pass

    def notify(self, text, *a):
        self.notes.append(text)


try:
    import PIL  # noqa: F401
except ImportError:  # the window only needs *a* picture for these tests
    BLANK = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    socd._png = lambda img: BLANK
    socd.button_icon = socd.check_icon = socd.tray_image = socd.dot_icon = socd.arrow_icon = lambda *a, **k: None


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


def window(script, installing=False, **cfg):
    """Open the real window off-screen and run script(w) in place of the user."""
    e = types.SimpleNamespace(cfg=config(**cfg), names=[], pressed=None, kind="xbox", status="Running on Pad", reload=False,
                              device_views={}, muted=False, problem=False, installing=installing, stopped=[])
    e.stop = lambda: e.stopped.append(1)
    w = types.SimpleNamespace(e=e, q=queue.SimpleQueue(), icon=Icon())

    def spin(seconds=0.2):
        end = time.monotonic() + seconds
        while time.monotonic() < end and w.alive:
            try:
                w.root.update()
                w.root.winfo_exists()  # raises once the window is destroyed
            except tk.TclError:
                w.alive = False
            time.sleep(0.005)
    w.spin = spin

    def find(cls, text=None):
        return [c for c in walk(w.root) if c.winfo_class() == cls and (text is None or text in str(c.cget("text")))]
    w.find = find

    def pick(old, new, event=True):
        box = next(c for c in find("TCombobox") if c.get() == old)
        box.set(new)
        if event:
            box.event_generate("<<ComboboxSelected>>")
        return box
    w.pick = pick

    def loop(root, n=0):
        w.root, w.alive = root, True
        spin()
        try:
            script(w)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
    real, tk.Tk.mainloop = tk.Tk.mainloop, loop
    try:
        w.result = socd.settings_window(e, w.icon, w.q, True, "+6000+6000")
    finally:
        tk.Tk.mainloop = real
    return w


def view(name="Pad", kind="xbox", down=(), x=0, y=0, cfg=None):
    return (name, kind) + socd.live_state(cfg or config(), [b in down for b in range(23)], x, y, [])


def lit(w):
    """Colours of the lit shapes in the live display."""
    live = next(c for c in w.find("TLabelframe") if "LIVE" in str(c.cget("text")))
    colour = {"sent": socd.ACCENT, "cut": socd.AMBER}
    return [colour[tag] for c in walk(live) if c.winfo_class() == "Canvas"
            for i in c.find_all() for tag in c.gettags(i) if tag in colour]


def test_live_display():
    def script(w):
        for kind in ("xbox", "playstation", "switch", "hitbox"):
            w.e.device_views = {1: view(kind=kind)}
            w.spin()
            assert lit(w) == [], kind
            for b in range(23):
                if 11 <= b <= 14:
                    continue
                w.e.device_views = {1: view(kind=kind, down={b})}
                w.spin(0.08)
                want = socd.AMBER if 15 <= b <= 20 else socd.ACCENT
                assert lit(w) == [want], (kind, b, lit(w))
            w.e.device_views = {1: view(kind=kind, down={13, 14}, x=1)}
            w.spin()
            assert sorted(lit(w)) == sorted([socd.ACCENT, socd.AMBER]), (kind, lit(w))
        w.e.device_views = {2: view("Other pad")}
        w.spin()
        assert w.find("TLabelframe", "Other pad")
        w.e.device_views = {2: view("Twin"), 3: view("Twin")}
        w.spin()
        assert any(len(c.tabs()) == 2 for c in w.find_nb() if c.winfo_ismapped() and "Twin" in c.tab(0, "text"))
        # nothing may cover anything else
        for views in ({1: view()}, {1: view(kind="hitbox")}, {1: view("A"), 2: view("B")}):
            w.e.device_views = views
            for tab in (0, 1, 2):
                w.find_nb()[0].select(tab)
                w.spin()
                boxes = [(c.winfo_rootx(), c.winfo_rooty(), c.winfo_rootx() + c.winfo_width(), c.winfo_rooty() + c.winfo_height(), c.cget("text"))
                         for c in w.find("TLabelframe") if c.winfo_ismapped()]
                assert len(boxes) == 2, boxes
                assert boxes[0][3] <= boxes[1][1] and boxes[1][3] > boxes[1][1], boxes
                assert w.root.winfo_height() <= 680 and w.root.winfo_width() <= 800, (w.root.winfo_width(), w.root.winfo_height())

    def prepared(w):
        w.find_nb = lambda: [c for c in walk(w.root) if c.winfo_class() == "TNotebook"]
        script(w)
    window(prepared)


def test_window_survives_an_error():
    def script(w):
        w.e.device_views = {1: "nonsense"}
        w.spin()
        w.e.device_views = {}
        w.q.put(("quit", None))
        w.spin(0.5)
        assert not w.alive, "Quit no longer works after an error"
    window(script)


def test_changes_apply_at_once():
    def script(w):
        w.pick("Neutral", "First input priority")
        assert w.e.cfg["mode"] == "first" and not w.e.reload
        assert json.loads(socd.CFG_PATH.read_text())["mode"] == "first"
        w.pick("Off", "Normal (30 ms)")
        assert w.e.cfg["corner"] == 30 and not w.e.reload
        w.pick("Automatic", "Nintendo Switch")
        w.spin()
        assert w.e.cfg["icons"] == "switch" and not w.e.reload
        box = next(c for c in w.find("TCombobox") if c.get() == "First input priority")
        box.event_generate("<MouseWheel>", delta=-120)
        w.spin()
        assert w.e.cfg["mode"] == "first", "scrolling over a box must not change it"
        w.find("TButton", "+ Add pair")[0].invoke()
        assert w.e.cfg["pairs"] == [{"a": 0, "b": 1, "mode": "last", "key_a": "", "key_b": ""}]
        w.find("TButton", "Remove")[0].invoke()
        assert w.e.cfg["pairs"] == []
        w.find("TButton", "D-pad up")[0].invoke()
        w.e.pressed = 12  # already Down: the two swap
        w.spin()
        assert w.e.cfg["bind"] == {"up": 12, "down": 11, "left": 13, "right": 14}
        w.pick("Midnight", "Reina")
        w.spin()
        assert not w.alive
    w = window(script, mode="neutral")
    assert w.e.cfg["theme"] == "Reina" and not w.e.reload, "a theme change must not touch the virtual pad"
    assert w.result, "must be rebuilt"
    socd.apply_theme("Midnight")


def test_tray_actions():
    def script(w):
        w.q.put(("toggle", None))
        w.q.put(("mode", "neutral"))
        w.spin()
        assert w.e.cfg["enabled"] is False and w.e.cfg["mode"] == "neutral"
        assert any(c.get() == "Neutral" for c in w.find("TCombobox"))
        w.root.withdraw()
        real, socd.save_cfg = socd.save_cfg, lambda c: (_ for _ in ()).throw(OSError("disk full"))
        try:
            w.q.put(("toggle", None))
            w.spin()
        finally:
            socd.save_cfg = real
        assert any("disk full" in n for n in w.icon.notes), w.icon.notes
    window(script)


def test_capture_and_focus():
    def script(w):
        up = w.find("TButton", "D-pad up")[0]
        up.invoke()
        w.root.tk.call(*w.root.tk.splitlist(w.root.protocol("WM_DELETE_WINDOW")))
        w.e.pressed = 0
        w.spin()
        assert w.e.cfg["bind"]["up"] == 11, "captured after the window was closed"
        w.root.deiconify()
        w.root.focus_force()
        w.spin()
        assert w.e.muted, "keyboard output must pause while our own window has the keyboard"
        w.root.withdraw()
        w.spin()
        assert not w.e.muted
    window(script, output="keyboard")


def test_windows_shutdown():
    def script(w):
        w.root.withdraw()
        w.root.tk.call(*w.root.tk.splitlist(w.root.protocol("WM_SAVE_YOURSELF")))
        assert w.e.stopped, "the controller must be given back before Windows ends the program"
        w.spin()
        assert not w.alive
    window(script)


def test_key_fields():
    def script(w):
        entry = w.find("TEntry")[0]

        def write(text):
            entry.delete(0, "end")
            entry.insert(0, text)
            w.spin(0.9)
        write("i")
        assert w.e.cfg["keys"]["up"] == "i"
        for wrong in ("", "zzz", "s"):
            write(wrong)
            assert w.e.cfg["keys"]["up"] == "i" and w.find("TLabel", "Key not changed"), wrong
        down = w.find("TEntry")[1]  # swapping two keys works once both are typed
        entry.delete(0, "end")
        entry.insert(0, "s")
        down.delete(0, "end")
        down.insert(0, "i")
        w.spin(0.9)
        assert w.e.cfg["keys"]["up"] == "s" and w.e.cfg["keys"]["down"] == "i"
        write("a")
        w.pick("Keyboard keys", "Virtual Xbox pad")
        assert w.e.cfg["output"] == "pad", "a bad key must not block other changes"
        assert not [e for e in w.find("TEntry") if e.winfo_manager()], "key fields only matter for keyboard output"
    window(script, output="keyboard")


def test_try_again():
    def script(w):
        again = w.find("TButton", "Try again")[0]
        assert not again.winfo_manager()
        w.e.problem = True
        w.spin()
        assert again.winfo_manager()
        again.invoke()
        assert w.e.reload
    window(script)


def test_install_button_while_installing():
    real = socd.missing_drivers, socd.driver_installer
    socd.missing_drivers, socd.driver_installer = lambda: ["HidHide"], lambda d: "x"
    try:
        def script(w):
            assert w.find("TButton", "Install missing")[0].instate(["!disabled"])
        window(script)

        def during(w):
            assert w.find("TButton", "Installing")[0].instate(["disabled"])
        window(during, installing=True)
    finally:
        socd.missing_drivers, socd.driver_installer = real


if __name__ == "__main__":
    failed = 0
    for name, test in [(k, v) for k, v in globals().items() if k.startswith("test_")]:
        if len(sys.argv) > 1 and not any(part in name for part in sys.argv[1:]):
            continue
        try:
            test()
            print("ok  ", name)
        except Exception as e:
            failed += 1
            print("FAIL", name)
            if "GITHUB_ACTIONS" in os.environ:  # shown on the run's page
                where = traceback.extract_tb(e.__traceback__)
                lines = " < ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(where))
                print(f"::error title={name}::{type(e).__name__}: {e} at {lines}".replace("\n", " "))
            traceback.print_exc()
    sys.exit(f"{failed} failed" if failed else 0)
