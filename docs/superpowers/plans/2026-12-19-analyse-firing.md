# analyse_firing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A read-only command-line tool that reads one past firing from the controller's database and reports how the PID did, with a keep/change verdict per temperature band.

**Architecture:** One stdlib-only file, `tools/analyse_firing.py`, of small pure functions over a list of sample dicts (the same dicts `/api/firings/<id>` returns), plus two loaders and `main()`. Tests build synthetic samples in memory and a small SQLite database using the real `FiringDb` schema.

**Tech Stack:** Python 3.11+, `sqlite3`, `urllib.request`, `argparse`, pytest (`uv run pytest Test/test_analyse_firing.py -q`).

**Spec:** `docs/superpowers/specs/2026-12-19-analyse-firing-design.md`

## Global Constraints

- Standard library only; no new dependency, no numpy.
- Read-only: open the database with `file:...?mode=ro`, never write to `config.py`, the database or the Pi.
- The database stores the controller's display scale (`temp_scale`), not Celsius: temperatures, and the error, error rate, p and d as differences. The tool converts a Fahrenheit record to Celsius and prints `C` (found by the whole-branch review).
- Every printed number says what it came from (measured, inferred from the record, or the tool's threshold).
- Sample keys: `runtime, temp, target, state, heat, dt, err, ed, p, i, d, pid, out, catching_up, temp_errors`. `heat` is seconds of element on-time within `dt`, so duty = `heat / dt`.
- Conventional Commits; commit email as configured; end commits with the two attribution lines.

## Review Focus

- A firing with no samples, or an unknown `--id`: a one-line error and exit code 1, no traceback.
- Samples with `state != "RUNNING"` (post-run idle samples have target 0): excluded from every statistic.
- Samples with `catching_up` set or `temp_errors` rising: excluded from tracking error, counted and reported.
- A run that starts warm (the controller seeks into mid-profile): bands the run never visited are omitted, not shown as zeros.
- Near-zero error or error rate when inferring gains: skipped, never a division by zero; "not enough data" when fewer than 50 usable samples.

## Tasks

### Task 1: Load a firing

**Files:** Create `tools/analyse_firing.py`, `Test/test_analyse_firing.py`.

**Interfaces:**
- Produces: `load_from_db(path: str, firing_id: int) -> dict` and `load_from_api(base_url: str, firing_id: int) -> dict`, both returning `{"firing": {...row...}, "samples": [sample dict, ...]}` (the API's shape). Raise `LookupError("no firing N ...")` for an unknown id.

- [ ] Test `test_load_from_db_returns_samples_in_order`: build a database with `FiringDb(str(tmp_path / "t.db"), prune_on_start=False)` and `record_state` (as `Test/test_firing_db.py` does), load it, assert sample count, order by `runtime` and that `firing["profile"]` matches.
- [ ] Test `test_load_from_db_unknown_id_raises_lookup_error` and `test_load_from_db_is_read_only` (the file's modification time is unchanged and an insert through the loader's connection is impossible).
- [ ] Run; expect FAIL (module missing). Implement both loaders (`sqlite3.connect("file:%s?mode=ro" % path, uri=True)`; `urllib.request` for the API). Run; expect PASS. Commit `feat(tools): load a firing from the database or the API`.

### Task 2: Select usable samples and infer the gains in force

**Interfaces:**
- Consumes: sample dicts from Task 1.
- Produces: `usable(samples: list[dict]) -> tuple[list[dict], dict]` returning the RUNNING, not-catching-up, error-free samples with a `dt` greater than 0, and counts `{"total", "not_running", "catching_up", "sensor_errors"}`; `infer_gains(samples: list[dict]) -> dict` returning `{"kp": float|None, "kd": float|None, "n_kp": int, "n_kd": int}`.

- [ ] Test `test_usable_drops_idle_and_catching_up_samples` (counts add up to the input length).
- [ ] Test `test_infer_gains_recovers_kp_and_kd`: samples built with `p = 47.7 * err` and `d = 1664.5 * ed`, plus a few with `err` near 0; expect kp within 0.5 % and kd within 0.5 %. Test `test_infer_gains_not_enough_data_returns_none` (fewer than 50 samples with `|err| > 0.05`).
- [ ] Implement with the median of `p / err` over samples with `|err| > 0.05` (and `d / ed` over `|ed| > 0.005`). Run; expect PASS. Commit.

### Task 3: Band metrics

**Interfaces:**
- Produces: `band_report(samples: list[dict], width: float = 100.0) -> list[dict]`, ordered by band, each `{"lo", "hi", "n", "rms", "worst_over", "worst_under", "mean_duty", "pct_full_on", "pct_off", "corner_overshoot"}`. Band is by `target`, not `temp`; error is `temp - target`; duty is `heat / dt` clipped to 0..1; `pct_full_on` counts duty above 0.98 and `pct_off` duty below 0.02 (the tool's thresholds); `corner_overshoot` is the largest positive error in the 10 minutes after the target's slope falls by more than half.

- [ ] Test `test_band_report_rms_and_extremes` on a synthetic ramp with a known error pattern; `test_band_report_skips_unvisited_bands` (a run from 400 to 550 yields only the 400 and 500 bands); `test_band_report_mean_duty_and_saturation`; `test_corner_overshoot_found_after_slope_change`.
- [ ] Implement; run; expect PASS. Commit.

### Task 4: Hunting check

**Interfaces:**
- Produces: `detect_hunting(samples: list[dict], min_cycles: int = 4, min_amplitude: float = 1.0) -> dict | None` returning `{"period_s", "amplitude", "cycles", "t_start", "t_end"}` when the error crosses zero at a regular period (spread under 25 %) for at least `min_cycles` cycles with half peak-to-peak at or above `min_amplitude` C, else `None`.

- [ ] Test `test_detect_hunting_finds_sine_error` (period 300 s, amplitude 3 C, recovered within 5 %); `test_detect_hunting_ignores_single_overshoot`; `test_detect_hunting_ignores_noise` (random error within 0.3 C).
- [ ] Implement from zero crossings of a 30 s moving average of the error. Run; expect PASS. Commit.

### Task 5: Verdict and command line

**Interfaces:**
- Consumes: Tasks 1 to 4.
- Produces: `verdict(bands: list[dict], hunting: dict | None, gains: dict) -> list[str]` (one line per finding; a band is flagged only for rms above 2 C, worst under below -5 C with `pct_full_on` above 50, or hunting) and `main(argv: list[str] | None = None) -> int` with `--db PATH | --url URL`, `--id N`, `--width`. Exit 0 on a report, 1 on an error.

- [ ] Test `test_verdict_keeps_good_tracking` (says keep, no new numbers); `test_verdict_flags_lag_with_elements_saturated` (names the band and the target for a re-tune, gives no gain numbers); `test_verdict_gives_hunting_estimate` (reports the period and amplitude as measured and says reduce kp, without a new kp value invented beyond the one scaling rule stated in the output).
- [ ] Test `test_main_prints_report_for_db` using the Task 1 database (output contains the profile name, the inferred kp, a band table header and a verdict line) and `test_main_unknown_id_exits_1`.
- [ ] Implement and run the whole file, then `uv run ruff format . && uv run ruff check .` and the full suite. Commit.

### Task 6: Development and final checks on real data

- [ ] Run `venv/bin/python tools/analyse_firing.py --url http://192.168.1.22:9099 --id 4` and compare with what is known: tracking within 0.23 C under and 0.80 C over after the first 15 minutes, inferred kp near 47.7 and kd near 1664.5. Fix the tool, not the expectations, if they disagree; add a test for any bug found.
- [ ] After firing 5 has ended and before the controller prunes it: run with `--id 5`, save the output in the tracker comment for KILN-025, and open the PR (not merged by this plan).
