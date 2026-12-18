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
