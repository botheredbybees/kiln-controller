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
