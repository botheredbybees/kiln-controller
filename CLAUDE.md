# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A personal fork of [jbruce12000/kiln-controller](https://github.com/jbruce12000/kiln-controller) (the maintained 2023+ rewrite of picoReflow): a web-controlled kiln controller for a Raspberry Pi. It drives a **mains heater through a solid-state relay**, so treat changes to the control loop and the safety limits as safety-critical.

- `origin` is the fork (`botheredbybees/kiln-controller`), `upstream` is `jbruce12000/kiln-controller`. Both default branches are `main`. Upstream's `master` branch is the legacy pre-rewrite code; do not base work on it.
- Keep `main` close to upstream so pulls stay clean: `git fetch upstream && git merge upstream/main` (or `gh repo sync botheredbybees/kiln-controller --branch main` for the fork on GitHub).
- Settings for this particular kiln (wiring, unit conversions, ported profiles) live in `docs/my-kiln.md`, deliberately **not** in the tracked `config.py`.
- The `add-web-interface-dev-guide` branch on `origin` holds three unmerged documentation commits by the fork's owner.

## Commands

```
make dev-setup                        # venv/ + uv sync (installs uv if missing)
UV_PROJECT_ENVIRONMENT=venv uv sync   # just the dependencies, into the gitignored venv/
uv run pytest Test -q                 # full suite (about 1000 tests, about 10 s)
uv run pytest Test/test_Profile.py -q # one file; add -k name for one test
uv run ruff check .                   # lint (Pyflakes rules only, line length 100)
uv run ruff format .                  # formatter
uv run python kiln-controller.py      # run the server
```

- Without `UV_PROJECT_ENVIRONMENT=venv`, `uv` creates `.venv/`, which is not gitignored (`venv/*` is).
- The shipped `config.py` has `simulate = True`, so the server runs on any machine with a simulated oven and no GPIO. It listens on `listening_port` (9099); `docs/api.md` still quotes 8081 in its examples.
- Python 3.11 or newer; 3.11 and 3.12 are the tested versions because `lgpio` (via `rpi-lgpio`) only ships wheels for those.
- **CI enforces Conventional Commits** (`feat:`, `fix:`, `docs:`, ...) on every push and PR. CI also runs `ruff format --check`, `ruff check .` and `pytest --doctest-modules Test`, so run `ruff format .` before committing Python changes.
- The version lives in two places that a test keeps in sync: `lib/version.py` and `pyproject.toml`. Releases are tags `vX.Y.Z`; never re-tag.

## Architecture

- **`kiln-controller.py`** (one 2.6k-line file): the bottle app on a gevent `WSGIServer` with `WebSocketHandler`. It serves `public/`, a JSON API (`POST /api` with `{"cmd": "run"|"stop"|"memo"|...}`, `/api/stats`, `/api/firings*`, `/api/alerts`, `/api/tune`, `/api/profiles/remote*`, `/api/config/editor`), and four WebSockets: `/control`, `/storage` (profiles), `/config`, `/status`.
- **`lib/oven.py`** holds the control logic. `Oven` is a thread; `RealOven` and `SimulatedOven` subclass it. `Board`/`Output`/`TempSensor` wrap the hardware via Adafruit blinka (`RealBoard` or `SimulatedBoard`; `Max31855` or `Max31856` sensors), `Profile` turns `[[seconds, temp], ...]` into targets, and `PID` is the controller. Emergency shutoff, the heat-rate check and thermocouple error handling live here, driven by the `emergency_*` and `ignore_*` settings in `config.py`.
- **`lib/ovenWatcher.py`** broadcasts oven state to the `/status` sockets. Other modules in `lib/`: `scheduler.py` (start a firing at a set time), `alerts.py` (alert registry, webhooks), `firing_db.py` (SQLite firing history under `db/`, gitignored), `tuner.py` (PID auto-tune behind `POST /api/tune`; `kiln-tuner.py` is a separate Ziegler-Nichols script that does not use it), `mqttout.py` (optional telemetry), `temp.py` (unit conversions).
- **Frontend**: `public/index.html` and `public/assets/js/`. The tests execute that JavaScript through `quickjs` (`Test/test_frontend_*.py`).
- The automatic-restart state is `state.json` next to `config.py` and `storage/schedules.json`; both are gitignored.

## Things that bite

- **Units.** The server works internally in Celsius, but every temperature in `config.py` is read in the `temp_scale` you choose, and the shipped values are Fahrenheit. Changing `temp_scale` without converting `emergency_shutoff_temp`, `emergency_heat_rate`, `pid_control_window` and the alert thresholds silently loosens the safety limits.
- **Profile units.** A profile JSON without `"temp_units": "c"` is treated as Fahrenheit (`kiln-controller.py`, `normalize_temp_units`). Profile names must match `^[A-Za-z0-9._-]+$` and the file must be `<name>.json`.
- **`config.py` is tracked and is also rewritten by the web UI** (`/api/config/editor`), so local edits on a Pi show up as a diff against upstream.
- **`.env` holds secrets.** A `.env` in the repo root has the kiln Pi's Wi-Fi and account passwords. It is gitignored. Never print, log, commit or paste it; read a value only to use it, and never include one in a command line that is echoed.
- **The shipped SPI pins** (`spi_sclk = D17`, `spi_miso = D27`, `spi_cs = D22`) are not this kiln's wiring; see `docs/my-kiln.md`.
- **Sensor selection: `max31855` wins.** `RealBoard.choose_tempsensor` in `lib/oven.py` tests `config.max31855` first. To use a MAX31856 (any thermocouple type, needs the extra MOSI wire) set `max31855 = 0` **and** `max31856 = 1`, plus `thermocouple_type` and `ac_freq_50hz`. Setting only `max31856 = 1` silently keeps the MAX31855 driver, which reads K only. The shipped file has `max31855 = 1`.
- **MAX31856 fault messages.** The Adafruit library turns open-circuit detection on at start, so an unconnected input raises `Max31856_Error: not connected` (`raw: open_tc`). Shorted inputs read the board's own cold-junction temperature, which makes a good bench check. `open_tc` and `tc_range` alternating about every half second means a loose or intermittent joint, not a bad sensor. The controller then reads 0 with `temp_errors` high, and a run aborts in under a second.
- **A hot probe at start shortens a firing.** A run starts at the point on the profile that matches the current temperature (the resume-style seek), so starting with the probe warm from a heat gun or a previous firing begins mid-profile, not at the top. A heat gun on the probe is a quick polarity and conversion test: a correct pair rises with the heat, and a reversed pair falls. Check polarity before the controller is allowed to drive the heater, because a reversed pair makes it see the kiln cooling while it heats.
- **Display-scale settings.** `throttle_below_temp` and `throttle_percent` limit heating at low temperatures and are also in the display scale, so convert `throttle_below_temp` with the others.

## Known defects (re-checked against the code on 2026-12-19)

Most of the 2026-11-22 review's findings were fixed by the fork's merged upstream PRs #299 to #316 (all in `main`, so on the Pi). What is left, and what was not re-checked:

**Still open**

- **No authentication, and the config editor executes code.** The server binds `0.0.0.0` (hardcoded in `main()`) and no endpoint checks credentials or Origin. `POST /api/config/editor` runs `compile()` on the body, writes it to `config.py` and `importlib.reload`s it, so anyone who can reach the port gets code execution as the service user and can loosen every emergency limit. Since #313 it first copies the old file to `config.py.bak` and refuses a `temp_scale` change that leaves the limits unconverted, which guards against a mistake, not an attacker.
- **The safety detectors only alert.** `relay_stuck_on`, `temp_implausible` and `catch_up_stalled` (`check_safety_detectors`, `check_catch_up_stalled`) emit alerts and take no action.
- **No hardware cut-out.** The software checks (emergency temperature, a heat-rate floor, stale or failed readings) all depend on the Pi and its sensor. `emergency_heat_rate` is a minimum: a climb slower than it for `emergency_heat_rate_window` minutes aborts the run, and the check only runs on rising segments.
- **The autotuner is partly outside the safety checks.** In state `TUNING`, `Oven._run_once` does not run the oven's emergency checks, so `lib/tuner.py` has its own: `target_temp` is validated against `emergency_shutoff_temp`, and a tune ends on sensor errors, the emergency temperature, `tuner_max_minutes` and a stale reading. Stop (`abort_run`) is noticed through the oven state leaving `TUNING`, and `POST /api/tune {"cmd":"stop"}` stops it directly. `_apply_pid` still rewrites `config.py` with no review. `kiln-tuner.py` (the separate script) has no checks at all.
- **Community profiles.** PR #306 (open upstream) is the fix for remote `name` and `category` reaching inline JavaScript unescaped (`public/assets/js/kiln-controller.js`, the Preview and Install buttons), for a path check that tests only `".."` and lets percent-encoded dot segments through, and for the unescaped share-category options. Until it merges, those holes are open. Profile data is now validated on import, save and run (#309) and one unconvertible profile no longer breaks `get_profiles`.
- **Alerts.** Repeating alerts are rate-limited per id for 300 s (lifecycle events bypass it). MQTT connects once at start, synchronously, so it stays off if the broker was down then.

**Fixed upstream (do not re-report)**

- A dead sensor thread went unnoticed (#299): the sensor thread now survives errors, and an `emergency_stale_reading_seconds` check (30 s) aborts a run on a stale reading.
- No exit handler (#300, upstream issue #189): `exit_signal_handler` and an `atexit` hook force the heater off on a normal exit, SIGTERM, SIGINT or an unhandled exception. They cannot run on `kill -9`, a power cut, a hung Pi or a kernel crash, and nothing in software holds the heater pin low after an unclean death, so do not assume the heater is off after those.
- Stop and Run races (#301, #302): state saves take `_state_lock`, and a run request when the oven is not idle raises `OvenBusyError`.
- Wrong temperature scale (#308): `temp_scale` and `temp_units` are matched case-insensitively and converted on resume.
- Unattended starts (#310): a restart-state file newer than the clock is treated as old, a scheduled run overdue by more than `schedule_max_late` (60 min) is skipped, a chained firing starts only after a completed run, and `schedule_tick` re-arms itself after an exception.

**Not re-checked on 2026-12-19:** the web-page items from the first review (the page keeps showing the last temperature after the `/status` socket drops, edit mode sets `state = "EDIT"` and freezes the live status, the Delete button's target, no Stop button on the Overview tab) and whether `GET /api/alerts` exposes the webhook URL. The page now reconnects its sockets (`schedule_reconnect`) and hides Delete while a profile is running, so some of these may be fixed. An import still may overwrite a local profile of the same name.
