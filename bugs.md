# Bugs checklist

## What the project is for

SOCD Cleaner sits between a game controller and a game. When two opposite directions are held at
once it applies the rule the player picked, then sends the cleaned result as a virtual Xbox pad or
as keyboard keys. So the things that matter most are, in order:

1. the game receives exactly the cleaned input, once, from one pad;
2. the real controller always comes back when the program stops;
3. the window tells the truth about what is pressed and what is sent;
4. settings are never lost or applied by surprise.

`[x]` = fixed. `[ ]` = still open. Fixes are checked by `test_app.py` with a pretend controller and drivers,
except M5, L3, L10, L11 and the install part of L9, which were only checked by reading. The program has been
run on a real PC with HIDToXInput and HidHide, but **button presses in a real game are still to be tried.**

The window was also simplified: changes apply at once, so there are no unsaved edits left to lose (H6, M7, M10, M14).

## High

- [x] **H1** Old virtual pads are never unplugged after a settings change or a replug, so games see extra pads and the program can end up reading its own.
- [x] **H2** With "(all controllers)", a second Xbox 360-type pad present at start is mistaken for our virtual pad.
- [x] **H3** The real controller stays hidden after a crash, and the README's remedy does not bring it back.
- [x] **H4** Xbox controllers on Bluetooth LE are never hidden, so inputs arrive twice.
- [x] **H5** Any error while refreshing the window stops it for good, including the tray's Quit.
- [x] **H6** Picking a theme saves and applies every unsaved edit, and can unplug the virtual pad.
- [x] **H7** Settings reset silently, or refuse to save, when a non-Latin keyboard layout (Arabic, Bengali...) is active.
- [x] **H8** Live input: buttons never light up on Xbox, PlayStation and Switch controllers.
- [x] **H9** Live input covers the Device box.

## Medium

- [x] **M1** One controller that cannot be opened stops all the others.
- [x] **M2** With two identical controllers and only one being cleaned, both are hidden.
- [x] **M3** HidHide is held open all the time, which locks out its own configuration tool, and every failure is reported as "not installed".
- [x] **M4** "Hidden from games" is claimed even when HidHide is in inverse mode.
- [x] **M5** Running from source can put the wrong program on HidHide's allowed list.
- [x] **M6** Running the tests permanently changes HidHide's allowed list.
- [x] **M7** Installing a driver by hand and then pressing Save does nothing.
- [x] **M8** Keyboard output types into SOCD Cleaner's own window.
- [x] **M9** Keyboard output with several controllers loses pair keys.
- [x] **M10** A tray toggle discards unsaved mode / enabled edits and says "Saved and applied".
- [x] **M11** Button capture stays armed after the window is closed.
- [x] **M12** Live input uses old settings, and shows buttons as sent when they are not.
- [x] **M13** The direction arrows show the physical d-pad instead of the buttons bound to directions.
- [x] **M14** Greyed-out key fields can block saving.
- [x] **M15** A damaged settings file is discarded without a warning or a backup.
- [x] **M16** The virtual pad of another program (HIDToXInput, DS4Windows) was never hidden, so the game got both the raw and the cleaned input.
- [x] **M17** When HIDToXInput restarted, its new pad arrived while its old entry was still hidden, and Windows then never showed it to SOCD Cleaner.
- [x] **M18** With another program's virtual pad connected, SOCD Cleaner could mistake its own pad for the other one (or the reverse) after a reconnect and read itself. It now checks which pad is which before opening one.
- [x] **M19** After SOCD Cleaner was killed or crashed, the next start said RUNNING but heard no button presses, because the controller was still hidden while the controller library started.

## Low

- [x] **L1** Keyboard output can hold both opposite keys for an instant.
- [x] **L2** Any settings change resets button pairs that are being held.
- [x] **L3** "Start with Windows" stays ticked after the exe has moved.
- [x] **L4** HidHide is switched on and left on after quitting.
- [x] **L5** Errors from tray actions are invisible while the window is hidden.
- [x] **L6** Identical controllers share one live display; a swapped controller keeps the old name.
- [x] **L7** Live labels: Cross and Circle both read "C"; leverless numbers are wrong and some buttons are missing.
- [x] **L8** HORI Fighting Commander (a normal pad) is shown as leverless.
- [x] **L9** Changing theme during a driver install offers the install button again.
- [x] **L10** Cleanup can be skipped when an error happens while quitting.
- [x] **L11** README: the command that stops the driver installer only works in cmd, not PowerShell.

## Open, needs something a code fix cannot give

- [x] **O1** `release/socd.exe` was older than the source. Rebuilt with all fixes above.
- [x] **O2** `docs/screenshot.png` showed the old window.
- [ ] **O3** Windows shutting down used to leave the controller hidden. The program now puts it back when Windows announces the shutdown; still to be confirmed with a real restart.
- [ ] **O4** Xbox One / Series pads over USB may report a different id, so hiding could miss them. Needs a real pad.
- [ ] **O5** Library versions in `requirements.txt` are not fixed, so a future build may differ.
- [ ] **O6** Decision: when directions are bound to other buttons, the physical d-pad still passes straight through, so opposite directions can still reach the game that way. Documented today; should it be blocked?
