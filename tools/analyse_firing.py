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

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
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


def usable(samples, totaltime=None):
    """the samples that say how the controller tracked: state RUNNING, not
    catching up, a positive dt, and no rise in the thermocouple error count
    (temp_errors is a rolling count, so a rise marks a new fault). With a
    totaltime, samples past the end of the schedule are dropped too: the
    controller can log one more RUNNING sample with target 0 after it.
    Returns (kept, counts) where counts says why the others were dropped."""
    counts = {
        "total": len(samples),
        "not_running": 0,
        "catching_up": 0,
        "sensor_errors": 0,
        "bad_dt": 0,
        "after_end": 0,
    }
    kept = []
    prev_errors = None
    for s in samples:
        errors = s.get("temp_errors") or 0
        rose = prev_errors is not None and errors > prev_errors
        prev_errors = errors
        if s.get("state") != "RUNNING":
            counts["not_running"] += 1
        elif totaltime and s["runtime"] > totaltime:
            counts["after_end"] += 1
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
    rms and mean of temp - target, the worst over and under (never the wrong sign),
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
                "mean_error": sum(errs) / n,
                "max_i": max(abs(r.get("i") or 0.0) for r in rows),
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


FLAG_RMS = 2.0  # C; a band tracking looser than this is flagged
LAG_UNDER = -5.0  # C; this far under target ...
LAG_FULL_ON = 50.0  # ... with the elements full on this much of the time is a power limit
CORNER_NOTE = 5.0  # C; a corner overshoot bigger than this is mentioned
MIN_BAND_SAMPLES = 30  # a band with fewer samples (about a minute) is not judged
WINDUP_I = 150.0  # the whole PID output range is +-100; an integral term past this is windup
KP_CUT = 2.0 / 3.0  # the one rule of thumb: cut kp by a third when it is hunting


def _label(b):
    return "%d to %d C" % (b["lo"], b["hi"])


CATCH_MIN = 120.0  # s of catching up in a band before it is reported
COOLING_OFF = 50.0  # % of samples with the elements off that makes an overshoot "cooling"


def catching_up_by_band(samples, width=100.0):
    """the time the schedule was held while the kiln caught up, by band of
    target: {band_lo: {"seconds", "mean_error"}} (mean_error is temp - target,
    negative when the kiln was behind). usable() leaves these samples out of
    the tracking statistics, so they are counted here from the whole record."""
    acc = {}
    for s in samples:
        if s.get("state") != "RUNNING" or not s.get("catching_up") or not (s.get("dt") or 0) > 0:
            continue
        lo = (s["target"] // width) * width
        a = acc.setdefault(lo, [0.0, 0.0, 0])
        a[0] += s["dt"]
        a[1] += s["temp"] - s["target"]
        a[2] += 1
    return {lo: {"seconds": a[0], "mean_error": a[1] / a[2]} for lo, a in acc.items()}


def verdict(bands, hunting, gains, catching=None):
    """what to make of the report, one line each, prefixed by kind:
    limit (the kiln could not keep up, which no gain fixes), windup (loose
    tracking with a huge integral term), check (loose tracking that is
    neither lag, cooling nor windup: a tune would measure it),
    hunting, keep (nothing points at the gains), and note. These thresholds
    are this tool's own calls, not measurements. Numbers about the kiln are
    read off the record; the only gain it ever suggests is cutting kp by a
    third when the output is hunting, and it says that is a rule of thumb.
    `catching` is catching_up_by_band(): time the schedule was held."""
    catching = catching or {}
    if not bands and not catching:
        return ["no verdict: no usable samples to judge"]
    width = (bands[0]["hi"] - bands[0]["lo"]) if bands else 100.0
    findings = []
    notes = []
    for b in bands:
        if b["n"] < MIN_BAND_SAMPLES:
            notes.append(
                "note: %s: fewer than %d samples, not judged." % (_label(b), MIN_BAND_SAMPLES)
            )
            continue
        if b["rms"] > FLAG_RMS:
            if b["mean_error"] < 0 and b["pct_full_on"] > LAG_FULL_ON:
                findings.append(
                    "limit: %s: the elements were full on %.0f%% of the time and the probe averaged "
                    "%.1f C under target, so the kiln cannot climb that fast here. Gains cannot "
                    "fix that: slow the ramp in this band or check the elements."
                    % (_label(b), b["pct_full_on"], -b["mean_error"])
                )
            elif b["mean_error"] > 0 and b["pct_off"] > COOLING_OFF:
                notes.append(
                    "note: %s: the probe averaged %.1f C over target with the elements off %.0f%% "
                    "of the time: the kiln was cooling more slowly than the profile asks. That is "
                    "its heat loss, not the gains." % (_label(b), b["mean_error"], b["pct_off"])
                )
            elif b.get("max_i", 0.0) > WINDUP_I:
                findings.append(
                    "windup: %s: the integral term reached %.0f (the whole output range is +-100) "
                    "and the error swung %.1f C over and %.1f C under target. That points to "
                    "integral windup, which the gains do not cause and a re-tune would not fix: "
                    "it needs a cap on the integral term in the controller."
                    % (_label(b), b["max_i"], b["worst_over"], -b["worst_under"])
                )
            else:
                findings.append(
                    "check: %s: rms error %.1f C (over %.1f, under %.1f), looser than %.1f C. The "
                    "gains may not suit this band; a tune with its target near %d C would measure "
                    "it (the tuner's kp scales with the span of the test)."
                    % (_label(b), b["rms"], b["worst_over"], -b["worst_under"], FLAG_RMS, b["hi"])
                )
        if b["corner_overshoot"] is not None and b["corner_overshoot"] > CORNER_NOTE:
            notes.append(
                "note: %s: %.1f C over target after a corner in the profile."
                % (_label(b), b["corner_overshoot"])
            )
    for lo in sorted(catching):
        c = catching[lo]
        if c["seconds"] < CATCH_MIN:
            continue
        label = "%d to %d C" % (lo, lo + width)
        if c["mean_error"] < 0:
            findings.append(
                "limit: %s: the schedule was held for %.0f min while the kiln caught up (it averaged "
                "%.1f C under target with the elements full on), so the kiln could not follow the "
                "profile there. Gains cannot fix that."
                % (label, c["seconds"] / 60.0, -c["mean_error"])
            )
        else:
            notes.append(
                "note: %s: the schedule was held for %.0f min because the kiln was too hot (%.1f C "
                "over target on average), usually the kiln cooling more slowly than a drop in the "
                "profile asks." % (label, c["seconds"] / 60.0, c["mean_error"])
            )
    if hunting:
        line = (
            "hunting: the error swung about zero for %.0f cycles of %.0f s with a peak of %.1f C "
            "(derived from the record, between %.0f s and %.0f s)."
            % (
                hunting["cycles"],
                hunting["period_s"],
                hunting["amplitude"],
                hunting["t_start"],
                hunting["t_end"],
            )
        )
        if gains.get("kp"):
            line += (
                " kp was %.1f; as a rule of thumb, cut it by a third to about %.0f and fire again."
                % (
                    gains["kp"],
                    gains["kp"] * KP_CUT,
                )
            )
        findings.append(line)
    if gains.get("kp") is None:
        notes.append(
            "note: the gains could not be inferred (fewer than %d samples inside the PID window)."
            % MIN_GAIN_SAMPLES
        )
    if not findings:
        judged = [b for b in bands if b["n"] >= MIN_BAND_SAMPLES]
        if not judged:
            return ["no verdict: no band has enough samples to judge"] + notes
        worst = max(b["rms"] for b in judged)
        findings.append(
            "keep: nothing here points at the gains (worst band rms %.1f C; anything over %.1f C "
            "is explained in the notes below)." % (worst, FLAG_RMS)
        )
    return findings + notes


F_TO_C = 1.8


def to_celsius(samples, scale):
    """the controller records everything in its display scale (config
    temp_scale): temperatures, and the error, error rate, p and d as
    differences. Convert a Fahrenheit record to Celsius so the labels and
    thresholds in this tool are right; a Celsius record is returned as it is.
    Returns new dicts and leaves the input alone."""
    if scale != "f":
        return samples
    out = []
    for s in samples:
        c = dict(s)
        for key in ("temp", "target"):
            if c.get(key) is not None:
                c[key] = (c[key] - 32.0) / F_TO_C
        for key in ("err", "ed", "p", "d"):
            if c.get(key) is not None:
                c[key] = c[key] / F_TO_C
        out.append(c)
    return out


def parse_temp_scale(text):
    """ "c" or "f" from a config.py's temp_scale setting, else None"""
    m = re.search(r"^\s*temp_scale\s*=\s*['\"]([A-Za-z])['\"]", text, re.MULTILINE)
    if m and m.group(1).lower() in ("c", "f"):
        return m.group(1).lower()
    return None


def find_scale(args):
    """(scale, where it came from): --scale if given, else the config.py
    next to the database or the controller's config editor, else Celsius
    assumed (the database does not record the scale)"""
    if args.scale:
        return args.scale, "given with --scale"
    text = None
    try:
        if args.db:
            path = os.path.join(os.path.dirname(os.path.abspath(args.db)), "..", "config.py")
            with open(path) as f:
                text = f.read()
        else:
            url = "%s/api/config/editor" % args.url.rstrip("/")
            with urllib.request.urlopen(url, timeout=10) as resp:
                text = resp.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        pass
    found = parse_temp_scale(text) if text else None
    if found:
        return found, "from the controller's config"
    return (
        "c",
        "assumed: the database does not record it; pass --scale f if the controller shows Fahrenheit",
    )


def format_report(data, kept, counts, gains, bands, hunting, catching, scale_line):
    firing = data["firing"]
    lines = []
    started = firing.get("started_wall")
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(started)) if started else "unknown start"
    lines.append(
        "firing %s: %s, started %s, %.1f h of samples"
        % (
            firing.get("id", "?"),
            firing.get("profile") or "unnamed",
            when,
            kept[-1]["runtime"] / 3600.0,
        )
    )
    dropped = ", ".join(
        "%d %s" % (v, k.replace("_", " ")) for k, v in counts.items() if k != "total" and v
    )
    lines.append(
        "%d of %d samples used%s"
        % (len(kept), counts["total"], " (left out: %s)" % dropped if dropped else "")
    )
    if gains["kp"] is not None or gains["kd"] is not None:
        lines.append(
            "gains in force, read back from p/err and d/ed: kp %s (%d samples), kd %s (%d samples)"
            % (
                "%.1f" % gains["kp"] if gains["kp"] is not None else "?",
                gains["n_kp"],
                "%.1f" % gains["kd"] if gains["kd"] is not None else "?",
                gains["n_kd"],
            )
        )
    else:
        lines.append("gains in force: not enough samples inside the PID window to read them back")
    lines.append(scale_line)
    lines.append("")
    lines.append("band (C)      n    rms   over  under   duty  full-on    off  corner")
    for b in bands:
        corner = "-" if b["corner_overshoot"] is None else "%.1f" % b["corner_overshoot"]
        lines.append(
            "%4d-%-4d %6d %6.2f %6.2f %6.2f %6.0f%% %7.0f%% %5.0f%% %7s"
            % (
                b["lo"],
                b["hi"],
                b["n"],
                b["rms"],
                b["worst_over"],
                b["worst_under"],
                100 * b["mean_duty"],
                b["pct_full_on"],
                b["pct_off"],
                corner,
            )
        )
    lines.append(
        "(bands are by target; over and under are the worst temp - target in C; duty is the share of time the elements were on)"
    )
    lines.append("")
    lines.extend(verdict(bands, hunting, gains, catching))
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Report how the PID did in one past firing (read-only)."
    )
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--db", help="path to the controller's firings.db")
    src.add_argument("--url", help="the controller's address, e.g. http://192.168.1.22:9099")
    ap.add_argument("--id", type=int, required=True, help="firing id")
    ap.add_argument("--width", type=float, default=100.0, help="band width in C (default 100)")
    ap.add_argument(
        "--scale",
        choices=("c", "f"),
        help="the controller's temp_scale (default: read from its config, else Celsius)",
    )
    args = ap.parse_args(argv)
    try:
        data = load_from_db(args.db, args.id) if args.db else load_from_api(args.url, args.id)
    except (LookupError, OSError, sqlite3.DatabaseError, ValueError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    scale, source = find_scale(args)
    samples = to_celsius(data["samples"], scale)
    if scale == "f":
        scale_line = (
            "temperature scale: Fahrenheit (%s), converted from Fahrenheit to Celsius here" % source
        )
    else:
        scale_line = "temperature scale: Celsius (%s)" % source
    kept, counts = usable(samples, data["firing"].get("totaltime"))
    if not kept:
        print("error: firing %s has no usable samples" % args.id, file=sys.stderr)
        return 1
    gains = infer_gains(kept)
    bands = band_report(kept, args.width)
    hunting = detect_hunting(kept)
    catching = catching_up_by_band(samples, args.width)
    print("\n".join(format_report(data, kept, counts, gains, bands, hunting, catching, scale_line)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
