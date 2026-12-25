# ui

The user interfaces here are built with [raylib](https://www.raylib.com/).

Quick start:
* set `BIG=1` to run the comma 3X UI (comma four UI runs by default)
* set `SHOW_FPS=1` to show the FPS
* set `SCALE=1.5` to scale the entire UI by 1.5x
* set `BURN_IN=1` to get a burn-in heatmap version of the UI
* set `GRID=50` to show a 50-pixel alignment grid overlay
* set `MAGIC_DEBUG=1` to show every dropped frames (only on device)
* set `RECORD=1` to record the screen, output defaults to `output.mp4` but can be set with `RECORD_OUTPUT`
* set `PRIME_TYPE` to preview pairing/Prime status: `-1` unpaired, `0` paired without Prime, `2` Prime Lite, `1` Prime Full
* set `PAIRING_PROVIDER` to preview the different states based on connect auth providers `google`, `github` or `apple`
* https://www.raylib.com/cheatsheet/cheatsheet.html
* https://electronstudio.github.io/raylib-python-cffi/README.html#quickstart

The startup spinner uses a white 2023 fifth-generation Odyssey with gloss-black Sport-style
wheels, planted rotating wheels behind a softly suspended body, stationary brake rotors and
calipers, subtle headlight/taillight glow, and an edge-faded scrolling road. Preview it with
`BIG=1 python -m openpilot.system.ui.spinner`. The existing stdin protocol still accepts numeric
progress or startup messages. The layered illustrations are
`openpilot/selfdrive/assets/images/odyssey_sport.png` and
`openpilot/selfdrive/assets/images/odyssey_wheel.png`; coordinates live in
`openpilot/system/ui/widgets/odyssey.py`. The firmware splash and AGNOS background use
their stock graphics; no separate device-side theme installation is needed.

The same animation fills the display after 30 seconds without touch input in the offroad
home screen or settings, using a dimmed OLED-friendly tint and slow drift to reduce burn-in. It stays awake until a touch returns to the previous menu or the
car goes onroad. The waking touch is consumed. Onboarding and dialogs stay visible; a new
offroad alert also reveals the menu and restarts the idle timer.

Style guide:
* All graphical elements should subclass [`Widget`](/openpilot/system/ui/widgets/__init__.py).
  * Prefer a stateful widget over a function for easy migration from QT
* All internal class variables and functions should be prefixed with `_`
