"""tools/analyse_firing.py: read a past firing and report how the PID did."""

import importlib.util
import json
import os
import sqlite3

import pytest
from firing_db import FiringDb

PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tools", "analyse_firing.py"))
spec = importlib.util.spec_from_file_location("analyse_firing", PATH)
af = importlib.util.module_from_spec(spec)
spec.loader.exec_module(af)


def make_state(run_started, runtime, temp=100.0, target=100.0, profile="p", state="RUNNING"):
    return {
        "runtime": runtime,
        "temperature": temp,
        "target": target,
        "state": state,
        "heat": 1.0,
        "totaltime": 1000,
        "cost": 0.1,
        "heat_rate": 50.0,
        "catching_up": False,
        "temp_errors": 0,
        "profile": profile,
        "run_id": 1,
        "pidstats": {
            "time": 1000.0 + runtime,
            "timeDelta": 2.0,
            "err": target - temp,
            "errDelta": 0.0,
            "p": 1.0,
            "i": 2.0,
            "d": 3.0,
            "pid": 6.0,
            "out": 0.06,
        },
        "run_started": run_started,
    }


@pytest.fixture
def db_path(tmp_path):
    """a database with one firing of 5 samples (written out of order) plus
    an idle sample that belongs to no firing"""
    path = str(tmp_path / "t.db")
    db = FiringDb(path, prune_on_start=False)
    for runtime in (4.0, 0.0, 2.0, 8.0, 6.0):
        assert db.record_state(make_state(5000.0, runtime, profile="cone-6"))
    db.record_state(make_state(None, 0.0, state="IDLE"))
    db.close()
    return path


def test_load_from_db_returns_samples_in_order(db_path):
    data = af.load_from_db(db_path, 1)
    assert data["firing"]["profile"] == "cone-6"
    assert [s["runtime"] for s in data["samples"]] == [0.0, 2.0, 4.0, 6.0, 8.0]
    assert data["samples"][0]["temp"] == 100.0
    assert data["samples"][0]["p"] == 1.0


def test_load_from_db_unknown_id_raises_lookup_error(db_path):
    with pytest.raises(LookupError, match="no firing 99"):
        af.load_from_db(db_path, 99)


def test_load_from_db_is_read_only(db_path):
    before = os.stat(db_path).st_mtime_ns
    af.load_from_db(db_path, 1)
    assert os.stat(db_path).st_mtime_ns == before
    con = af.open_read_only(db_path)
    with pytest.raises(sqlite3.OperationalError):
        con.execute("DELETE FROM samples")
    con.close()


def test_load_from_db_missing_file_raises_lookup_error(tmp_path):
    with pytest.raises(LookupError, match="database"):
        af.load_from_db(str(tmp_path / "nope.db"), 1)


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return json.dumps(self.body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_load_from_api_returns_firing_and_samples(monkeypatch):
    seen = []

    def fake_urlopen(url, timeout=None):
        seen.append(url)
        return FakeResponse(
            {"success": True, "firing": {"id": 4, "profile": "x"}, "samples": [{"runtime": 1.0}]}
        )

    monkeypatch.setattr(af.urllib.request, "urlopen", fake_urlopen)
    data = af.load_from_api("http://pi:9099/", 4)
    assert seen == ["http://pi:9099/api/firings/4"]
    assert data["firing"]["profile"] == "x"
    assert data["samples"] == [{"runtime": 1.0}]


def test_load_from_api_failure_raises_lookup_error(monkeypatch):
    monkeypatch.setattr(
        af.urllib.request,
        "urlopen",
        lambda url, timeout=None: FakeResponse({"success": False, "error": "not found"}),
    )
    with pytest.raises(LookupError, match="no firing 7"):
        af.load_from_api("http://pi:9099", 7)


def sample(runtime, temp=100.0, target=100.0, **over):
    s = {
        "runtime": runtime,
        "temp": temp,
        "target": target,
        "state": "RUNNING",
        "heat": 1.0,
        "dt": 2.0,
        "err": target - temp,
        "ed": 0.0,
        "p": 0.0,
        "i": 0.0,
        "d": 0.0,
        "pid": 0.0,
        "out": 0.5,
        "catching_up": 0,
        "temp_errors": 0,
    }
    s.update(over)
    return s


def test_usable_drops_idle_and_catching_up_samples():
    samples = [
        sample(0),
        sample(2, state="IDLE", target=0),
        sample(4, catching_up=1),
        sample(6),
        sample(8, dt=0),
    ]
    kept, counts = af.usable(samples)
    assert [s["runtime"] for s in kept] == [0, 6]
    assert counts == {
        "total": 5,
        "not_running": 1,
        "catching_up": 1,
        "sensor_errors": 0,
        "bad_dt": 1,
    }
    assert sum(counts.values()) - counts["total"] + len(kept) == counts["total"]


def test_usable_drops_samples_where_the_error_count_rises():
    samples = [
        sample(0, temp_errors=0),
        sample(2, temp_errors=0),
        sample(4, temp_errors=5),  # rose: dropped
        sample(6, temp_errors=5),  # steady at 5 (a rolling count): kept
        sample(8, temp_errors=3),  # fell: kept
    ]
    kept, counts = af.usable(samples)
    assert [s["runtime"] for s in kept] == [0, 2, 6, 8]
    assert counts["sensor_errors"] == 1


def pid_samples(kp, kd, n=120):
    """errors swinging between -4 and +4 C so p and d vary, plus a few
    samples with an error too small to divide by"""
    out = []
    for k in range(n):
        err = 4.0 * ((-1) ** k) * (0.2 + (k % 5) / 5.0)
        ed = 0.5 * ((-1) ** (k + 1)) * (1 + (k % 3))
        out.append(sample(2.0 * k, err=err, ed=ed, p=kp * err, d=kd * ed))
    out.append(sample(300.0, err=0.001, ed=0.0, p=0.0, d=0.0))
    out.append(sample(302.0, err=0.0, ed=0.0, p=0.0, d=0.0))
    return out


def test_infer_gains_recovers_kp_and_kd():
    g = af.infer_gains(pid_samples(47.7, 1664.5))
    assert g["kp"] == pytest.approx(47.7, rel=0.005)
    assert g["kd"] == pytest.approx(1664.5, rel=0.005)
    assert g["n_kp"] >= 100 and g["n_kd"] >= 100


def test_infer_gains_ignores_samples_outside_the_pid_window():
    samples = pid_samples(47.7, 1664.5)
    # outside the window the controller does no PID, so p and d are 0
    samples += [sample(400.0 + k, err=30.0, ed=0.1, p=0.0, d=0.0) for k in range(200)]
    g = af.infer_gains(samples)
    assert g["kp"] == pytest.approx(47.7, rel=0.005)
    assert g["kd"] == pytest.approx(1664.5, rel=0.005)


def test_infer_gains_not_enough_data_returns_none():
    g = af.infer_gains(pid_samples(47.7, 1664.5, n=30))
    assert g["kp"] is None and g["kd"] is None
    assert g["n_kp"] < 50


def test_infer_gains_empty_list_does_not_divide_by_zero():
    assert af.infer_gains([]) == {"kp": None, "kd": None, "n_kp": 0, "n_kd": 0}
