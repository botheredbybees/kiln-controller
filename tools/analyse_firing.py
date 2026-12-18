#!/usr/bin/env python3
"""Report how the PID did in one past firing.

Reads a firing from the controller's database (db/firings.db, on the Pi) or
from its web API, and prints, per band of temperature: tracking error, the
power used, how often the elements were saturated, and whether the output
was hunting. It ends with a keep or change verdict for the gains.

    venv/bin/python tools/analyse_firing.py --db db/firings.db --id 5
    venv/bin/python tools/analyse_firing.py --url http://192.168.1.22:9099 --id 5

It only reads. It never writes to the database, config.py or the Pi, and
it uses the standard library only. The controller keeps just the last 10
firings (firing_db_max_firings), so analyse one before it is pruned.

What it will not do is fit a model of the kiln and compute gains from it.
Tested on the 2026-12-18 run, a closed-loop record of a well-tracked ramp
cannot tell the kiln's response from the controller's commands: three bands
of one firing gave time constants of 155, 3700 and 76 minutes. So it
reports measurements, and gives numbers only where the record supports them.
"""

import json
import os
import sqlite3
import urllib.request


def open_read_only(path):
    """a connection that cannot write; raises LookupError if the file is missing"""
    if not os.path.isfile(path):
        raise LookupError("database %s not found" % path)
    return sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True)


def load_from_db(path, firing_id):
    """one firing from the firing database: {"firing": row, "samples": [...]},
    the samples ordered by runtime, each a dict of the table's columns"""
    con = open_read_only(path)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM firings WHERE id = ?", (firing_id,)).fetchone()
        if row is None:
            raise LookupError("no firing %s in %s" % (firing_id, path))
        samples = con.execute(
            "SELECT * FROM samples WHERE firing_id = ? ORDER BY runtime, id", (firing_id,)
        ).fetchall()
    finally:
        con.close()
    return {"firing": dict(row), "samples": [dict(s) for s in samples]}


def load_from_api(base_url, firing_id):
    """the same shape from the controller's /api/firings/<id>"""
    url = "%s/api/firings/%s" % (base_url.rstrip("/"), firing_id)
    with urllib.request.urlopen(url, timeout=30) as resp:
        body = json.loads(resp.read())
    if not body.get("success") or not isinstance(body.get("samples"), list):
        raise LookupError("no firing %s at %s" % (firing_id, base_url))
    return {"firing": body.get("firing") or {}, "samples": body["samples"]}


MIN_GAIN_SAMPLES = 50  # fewer usable samples than this and a gain is not reported
PID_WINDOW = 5.0  # C; the controller's pid_control_window is 6, stay inside it


def usable(samples):
    """the samples that say how the controller tracked: state RUNNING, not
    catching up, a positive dt, and no rise in the thermocouple error count
    (temp_errors is a rolling count, so a rise marks a new fault). Returns
    (kept, counts) where counts says why the others were dropped."""
    counts = {
        "total": len(samples),
        "not_running": 0,
        "catching_up": 0,
        "sensor_errors": 0,
        "bad_dt": 0,
    }
    kept = []
    prev_errors = None
    for s in samples:
        errors = s.get("temp_errors") or 0
        rose = prev_errors is not None and errors > prev_errors
        prev_errors = errors
        if s.get("state") != "RUNNING":
            counts["not_running"] += 1
        elif not (s.get("dt") or 0) > 0:
            counts["bad_dt"] += 1
        elif s.get("catching_up"):
            counts["catching_up"] += 1
        elif rose:
            counts["sensor_errors"] += 1
        else:
            kept.append(s)
    return kept, counts


def _median(values):
    values = sorted(values)
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0


def infer_gains(samples):
    """the kp and kd the controller was running with, read back from the
    record: p = kp * error and d = kd * error_rate, so their ratios give the
    gains. The firing row's own kp, ki and kd are empty. Only samples inside
    the PID window count (outside it the controller does no PID and p and d
    are zero) and ones with an error or rate large enough to divide by."""
    kp_ratios = []
    kd_ratios = []
    for s in samples:
        err, ed, p, d = s.get("err"), s.get("ed"), s.get("p"), s.get("d")
        if err is not None and p and 0.05 <= abs(err) < PID_WINDOW:
            kp_ratios.append(p / err)
        if err is not None and ed is not None and d and abs(err) < PID_WINDOW and abs(ed) >= 0.005:
            kd_ratios.append(d / ed)
    return {
        "kp": _median(kp_ratios) if len(kp_ratios) >= MIN_GAIN_SAMPLES else None,
        "kd": _median(kd_ratios) if len(kd_ratios) >= MIN_GAIN_SAMPLES else None,
        "n_kp": len(kp_ratios),
        "n_kd": len(kd_ratios),
    }


CORNER_SPAN = 300.0  # s of target looked at on each side of a point
CORNER_MIN_SLOPE = 0.002  # C/s (7 C/h): a slope below this is a hold, not a ramp
CORNER_WINDOW = 600.0  # s after a corner in which an overshoot counts as the corner's
SATURATED_ON = 0.98  # duty above this counts as full on
SATURATED_OFF = 0.02  # duty below this counts as off


def duty(s):
    """the share of the sample's period the elements were on, 0 to 1"""
    return min(1.0, max(0.0, (s.get("heat") or 0.0) / s["dt"]))


def find_corners(samples):
    """runtimes (seconds) where the target stops climbing: the slope over the
    CORNER_SPAN before a point is a real ramp and the slope over the span
    after it is under half of that. A corner shows up as a run of adjacent
    points, so only the first of each run (600 s apart at least) is kept."""
    corners = []
    j = 0  # first index at or after t - span
    m = 0  # last index at or before t + span
    for k, s in enumerate(samples):
        t = s["runtime"]
        while samples[j]["runtime"] < t - CORNER_SPAN:
            j += 1
        while m + 1 < len(samples) and samples[m + 1]["runtime"] <= t + CORNER_SPAN:
            m += 1
        if j >= k or m <= k:
            continue
        before = (s["target"] - samples[j]["target"]) / (t - samples[j]["runtime"])
        after = (samples[m]["target"] - s["target"]) / (samples[m]["runtime"] - t)
        if before > CORNER_MIN_SLOPE and after < 0.5 * before:
            if not corners or t - corners[-1] >= CORNER_WINDOW:
                corners.append(t)
    return corners


def band_report(samples, width=100.0):
    """per band of target temperature (each `width` C wide, lowest first),
    for the samples given (pass usable() output): the number of samples, the
    rms of temp - target, the worst over and under (never the wrong sign),
    the mean duty, the share of samples full on and off, and the largest
    positive error in the CORNER_WINDOW after each corner in the band
    (None if the band has no corner). Bands the run never visited are left out."""
    by_band = {}
    for s in samples:
        lo = (s["target"] // width) * width
        by_band.setdefault(lo, []).append(s)
    corners = find_corners(samples)
    out = []
    for lo in sorted(by_band):
        rows = by_band[lo]
        errs = [r["temp"] - r["target"] for r in rows]
        duties = [duty(r) for r in rows]
        n = len(rows)
        overshoot = None
        for tc in corners:
            at = next((r for r in samples if r["runtime"] >= tc), None)
            if at is None or (at["target"] // width) * width != lo:
                continue
            after = [
                r["temp"] - r["target"] for r in samples if tc <= r["runtime"] <= tc + CORNER_WINDOW
            ]
            overshoot = max(overshoot or 0.0, max(after + [0.0]))
        out.append(
            {
                "lo": lo,
                "hi": lo + width,
                "n": n,
                "rms": (sum(e * e for e in errs) / n) ** 0.5,
                "worst_over": max(0.0, max(errs)),
                "worst_under": min(0.0, min(errs)),
                "mean_duty": sum(duties) / n,
                "pct_full_on": 100.0 * sum(d > SATURATED_ON for d in duties) / n,
                "pct_off": 100.0 * sum(d < SATURATED_OFF for d in duties) / n,
                "corner_overshoot": overshoot,
            }
        )
    return out


HUNT_SMOOTH = 30.0  # s; the error is averaged over this before looking for swings
HUNT_GAP = 60.0  # s; a longer gap between samples splits the record
HUNT_SPREAD = 0.25  # a half-swing may differ this much from the run's median


def _smoothed_error(samples):
    """temp - target averaged over the trailing HUNT_SMOOTH seconds"""
    out = []
    lo = 0
    total = 0.0
    errs = [s["temp"] - s["target"] for s in samples]
    for k, s in enumerate(samples):
        total += errs[k]
        while samples[lo]["runtime"] < s["runtime"] - HUNT_SMOOTH:
            total -= errs[lo]
            lo += 1
        out.append(total / (k - lo + 1))
    return out


def _best_run(samples, min_cycles, min_amplitude):
    """the longest run of regular half-swings in one unbroken stretch of
    samples, as (half_swings, durations, peaks, t_start, t_end) or None"""
    if len(samples) < 3:
        return None
    err = _smoothed_error(samples)
    cross = []  # (time, index) of each sign change
    for k in range(1, len(err)):
        if (err[k - 1] < 0) != (err[k] < 0):
            cross.append((samples[k]["runtime"], k))
    halves = []  # (duration, peak, t_start, t_end)
    for (t0, k0), (t1, k1) in zip(cross, cross[1:]):
        peak = max(abs(e) for e in err[k0:k1])
        halves.append((t1 - t0, peak, t0, t1))
    best = None
    for i in range(len(halves)):
        run = []
        for h in halves[i:]:
            if h[1] < min_amplitude:
                break
            durations = sorted(x[0] for x in run + [h])
            median = durations[len(durations) // 2]
            if any(abs(x[0] - median) > HUNT_SPREAD * median for x in run + [h]):
                break
            run.append(h)
        if best is None or len(run) > len(best):
            best = run
    if not best or len(best) < 2 * min_cycles:
        return None
    return best


def detect_hunting(samples, min_cycles=4, min_amplitude=1.0):
    """a regular swing of the error about zero: at least min_cycles full
    cycles in a row, each half-swing within HUNT_SPREAD of the run's median
    length, each peaking at min_amplitude C or more once the error has been
    averaged over HUNT_SMOOTH seconds. Returns {"period_s", "amplitude",
    "cycles", "t_start", "t_end"} for the longest such run, else None.
    A single overshoot, noise, or an irregular swing does not count."""
    segments = []
    current = []
    for s in samples:
        if current and s["runtime"] - current[-1]["runtime"] > HUNT_GAP:
            segments.append(current)
            current = []
        current.append(s)
    if current:
        segments.append(current)
    best = None
    for seg in segments:
        run = _best_run(seg, min_cycles, min_amplitude)
        if run and (best is None or len(run) > len(best)):
            best = run
    if best is None:
        return None
    durations = sorted(h[0] for h in best)
    return {
        "period_s": 2.0 * durations[len(durations) // 2],
        "amplitude": sum(h[1] for h in best) / len(best),
        "cycles": len(best) / 2.0,
        "t_start": best[0][2],
        "t_end": best[-1][3],
    }
