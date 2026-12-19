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


def make_state(
    run_started, runtime, temp=100.0, target=100.0, profile="p", state="RUNNING", catching_up=False
):
    return {
        "runtime": runtime,
        "temperature": temp,
        "target": target,
        "state": state,
        "heat": 1.0,
        "totaltime": 1000,
        "cost": 0.1,
        "heat_rate": 50.0,
        "catching_up": catching_up,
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
        "after_end": 0,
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


def ramp_with_hold(error_at):
    """target climbs 200 -> 250 C at 0.05 C/s for 1000 s then holds; the probe
    error is error_at(runtime), a corner at runtime 1000"""
    out = []
    for k in range(0, 1001):
        t = 2.0 * k
        target = min(250.0, 200.0 + 0.05 * t)
        out.append(sample(t, temp=target + error_at(t), target=target))
    return out


def test_band_report_rms_and_extremes():
    errors = [1.0, -1.0, 1.0, -1.0, 2.0, -3.0]
    samples = [sample(2.0 * k, temp=250.0 + e, target=250.0) for k, e in enumerate(errors)]
    (band,) = af.band_report(samples)
    assert (band["lo"], band["hi"], band["n"]) == (200.0, 300.0, 6)
    assert band["rms"] == pytest.approx((sum(e * e for e in errors) / 6) ** 0.5)
    assert band["worst_over"] == 2.0
    assert band["worst_under"] == -3.0


def test_band_report_worst_values_never_flip_sign():
    samples = [sample(2.0 * k, temp=250.5, target=250.0) for k in range(5)]
    (band,) = af.band_report(samples)
    assert band["worst_under"] == 0.0 and band["worst_over"] == 0.5


def test_band_report_skips_unvisited_bands():
    samples = [sample(2.0 * k, temp=400.0 + 0.5 * k, target=400.0 + 0.5 * k) for k in range(150)]
    bands = af.band_report(samples)  # 400 to 474.5 C
    assert [b["lo"] for b in bands] == [400.0]
    samples += [sample(400.0 + 2.0 * k, temp=550.0, target=550.0) for k in range(10)]
    assert [b["lo"] for b in af.band_report(samples)] == [400.0, 500.0]


def test_band_report_empty_gives_no_bands():
    assert af.band_report([]) == []


def test_band_report_mean_duty_and_saturation():
    samples = [sample(2.0 * k, heat=2.0) for k in range(10)]  # on for the whole 2 s
    samples += [sample(20.0 + 2.0 * k, heat=0.0) for k in range(10)]
    samples += [sample(40.0 + 2.0 * k, heat=1.0) for k in range(20)]  # half on
    (band,) = af.band_report(samples)
    assert band["mean_duty"] == pytest.approx((10 * 1.0 + 10 * 0.0 + 20 * 0.5) / 40)
    assert band["pct_full_on"] == pytest.approx(25.0)
    assert band["pct_off"] == pytest.approx(25.0)


def test_band_report_duty_is_clipped_to_one():
    samples = [sample(2.0 * k, heat=2.3) for k in range(4)]  # heat can exceed dt slightly
    (band,) = af.band_report(samples)
    assert band["mean_duty"] == 1.0


def test_corner_overshoot_found_after_slope_change():
    def error_at(t):
        if 90 <= t < 110:
            return 5.0  # on the ramp, before the corner: not an overshoot of the corner
        if 1100 <= t < 1120:
            return 3.0  # 100 s after the corner at 1000 s
        return 0.0

    (band,) = af.band_report(ramp_with_hold(error_at))
    assert band["worst_over"] == 5.0
    assert band["corner_overshoot"] == 3.0


def test_corner_overshoot_ignores_errors_long_after_the_corner():
    def error_at(t):
        return 4.0 if 1800 <= t < 1820 else 0.0  # 800 s after the corner

    (band,) = af.band_report(ramp_with_hold(error_at))
    assert band["corner_overshoot"] == 0.0


def test_corner_overshoot_is_none_without_a_corner():
    samples = [sample(2.0 * k, temp=200.0 + 0.1 * k, target=200.0 + 0.1 * k) for k in range(400)]
    (band,) = af.band_report(samples)
    assert band["corner_overshoot"] is None


def swinging(amplitude, period, seconds=3000.0, step=2.0):
    import math

    out = []
    for k in range(int(seconds / step)):
        t = k * step
        out.append(
            sample(t, temp=500.0 + amplitude * math.sin(2 * math.pi * t / period), target=500.0)
        )
    return out


def test_detect_hunting_finds_sine_error():
    h = af.detect_hunting(swinging(3.0, 300.0))
    assert h is not None
    assert h["period_s"] == pytest.approx(300.0, rel=0.05)
    assert h["amplitude"] == pytest.approx(3.0, rel=0.1)
    assert h["cycles"] >= 4
    assert h["t_start"] < h["t_end"]


def test_detect_hunting_ignores_single_decaying_overshoot():
    import math

    samples = [
        sample(2.0 * k, temp=500.0 + 5.0 * math.exp(-2.0 * k / 100.0), target=500.0)
        for k in range(1500)
    ]
    assert af.detect_hunting(samples) is None


def test_detect_hunting_ignores_noise():
    import random

    rng = random.Random(1)
    samples = [
        sample(2.0 * k, temp=500.0 + rng.uniform(-0.3, 0.3), target=500.0) for k in range(1500)
    ]
    assert af.detect_hunting(samples) is None


def test_detect_hunting_ignores_a_swing_below_the_amplitude_floor():
    assert af.detect_hunting(swinging(0.5, 300.0)) is None


def test_detect_hunting_ignores_an_irregular_swing():
    samples = []
    t = 0.0
    sign = 1.0
    for half in range(30):
        length = 100.0 if half % 2 else 400.0  # alternating half-periods
        n = int(length / 2.0)
        for k in range(n):
            import math

            samples.append(
                sample(t, temp=500.0 + sign * 3.0 * math.sin(math.pi * k / n), target=500.0)
            )
            t += 2.0
        sign = -sign
    assert af.detect_hunting(samples) is None


def test_detect_hunting_handles_too_few_samples():
    assert af.detect_hunting([]) is None
    assert af.detect_hunting(swinging(3.0, 300.0, seconds=20.0)) is None


def band(
    lo, rms=0.3, over=0.5, under=-0.5, duty=0.4, on=0.0, off=20.0, corner=None, mean_error=0.0
):
    return {
        "lo": float(lo),
        "hi": float(lo + 100),
        "n": 500,
        "rms": rms,
        "worst_over": over,
        "worst_under": under,
        "mean_error": mean_error,
        "mean_duty": duty,
        "pct_full_on": on,
        "pct_off": off,
        "corner_overshoot": corner,
    }


GAINS = {"kp": 47.7, "kd": 1664.5, "n_kp": 900, "n_kd": 900}


def test_verdict_keeps_good_tracking():
    lines = af.verdict([band(400), band(500)], None, GAINS)
    assert lines[0].startswith("keep:")
    assert not [ln for ln in lines if ln.startswith(("check:", "limit:", "hunting:"))]


def test_verdict_flags_lag_with_elements_saturated_as_a_power_limit():
    lines = af.verdict(
        [band(400), band(700, rms=3.0, under=-9.0, duty=0.97, on=80.0, mean_error=-3.0)],
        None,
        GAINS,
    )
    (line,) = [ln for ln in lines if ln.startswith("limit:")]
    assert "700" in line and "800" in line and "full" in line
    assert "kp" not in line.lower()
    assert not lines[0].startswith("keep:")


def test_verdict_flags_loose_tracking_without_saturation_as_a_tune_target():
    lines = af.verdict([band(400), band(700, rms=3.0, duty=0.5, on=5.0)], None, GAINS)
    (line,) = [ln for ln in lines if ln.startswith("check:")]
    assert "700" in line and "tune" in line and "800" in line


def test_verdict_hunting_reports_measurements_and_one_labelled_rule():
    hunting = {
        "period_s": 300.0,
        "amplitude": 3.0,
        "cycles": 6.0,
        "t_start": 1000.0,
        "t_end": 2800.0,
    }
    lines = af.verdict([band(500)], hunting, GAINS)
    (line,) = [ln for ln in lines if ln.startswith("hunting:")]
    assert "300" in line and "3.0" in line and "47.7" in line
    assert "32" in line and "rule of thumb" in line


def test_verdict_hunting_without_inferred_kp_gives_no_number():
    hunting = {
        "period_s": 300.0,
        "amplitude": 3.0,
        "cycles": 6.0,
        "t_start": 1000.0,
        "t_end": 2800.0,
    }
    nogains = {"kp": None, "kd": None, "n_kp": 3, "n_kd": 3}
    (line,) = [ln for ln in af.verdict([band(500)], hunting, nogains) if ln.startswith("hunting:")]
    assert "300" in line and "rule of thumb" not in line


def test_verdict_notes_missing_gains_and_large_corner_overshoot():
    nogains = {"kp": None, "kd": None, "n_kp": 3, "n_kd": 3}
    lines = af.verdict([band(500, corner=6.5)], None, nogains)
    assert any("could not be inferred" in ln for ln in lines)
    assert any("corner" in ln and "6.5" in ln for ln in lines)
    assert lines[0].startswith("keep:")


def test_verdict_with_no_bands_says_there_is_nothing_to_judge():
    (line,) = af.verdict([], None, GAINS)
    assert line.startswith("no verdict:")


def test_main_prints_report_for_db(db_path, capsys):
    assert af.main(["--db", db_path, "--id", "1"]) == 0
    out = capsys.readouterr().out
    assert "cone-6" in out
    assert "band" in out
    assert "5 of 5 samples" in out
    # five samples are too few to judge a band
    assert any(ln.startswith("no verdict:") for ln in out.splitlines())


def test_main_unknown_id_exits_1_with_a_one_line_error(db_path, capsys):
    assert af.main(["--db", db_path, "--id", "99"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "error: no firing 99 in %s" % db_path


def test_main_firing_with_no_usable_samples_exits_1(tmp_path, capsys):
    path = str(tmp_path / "t.db")
    db = FiringDb(path, prune_on_start=False)
    db.record_state(make_state(5000.0, 0.0, state="PAUSED"))
    db.close()
    assert af.main(["--db", path, "--id", "1"]) == 1
    assert "no usable samples" in capsys.readouterr().err


def test_main_unreachable_controller_exits_1(capsys, monkeypatch):
    def refuse(url, timeout=None):
        raise af.urllib.error.URLError("connection refused")

    monkeypatch.setattr(af.urllib.request, "urlopen", refuse)
    assert af.main(["--url", "http://pi:9099", "--id", "1"]) == 1
    assert capsys.readouterr().err.startswith("error:")


def test_usable_drops_samples_after_the_schedule_end():
    """the controller can log one more RUNNING sample with target 0 after the
    schedule ends; a real firing 4 had one, which made a bogus 0 to 100 band"""
    samples = [sample(0), sample(2), sample(6001, temp=550.0, target=0.0)]
    kept, counts = af.usable(samples, totaltime=6000.0)
    assert [s["runtime"] for s in kept] == [0, 2]
    assert counts["after_end"] == 1


def test_usable_without_a_totaltime_keeps_everything_running():
    kept, counts = af.usable([sample(0), sample(6001)])
    assert len(kept) == 2 and counts["after_end"] == 0


def test_verdict_does_not_judge_a_band_with_too_few_samples():
    thin = band(0, rms=550.0)
    thin["n"] = 1
    lines = af.verdict([thin, band(400)], None, GAINS)
    assert lines[0].startswith("keep:")
    assert any("fewer than" in ln and "0 to 100" in ln for ln in lines)


def test_main_ignores_the_stray_sample_after_the_end(tmp_path, capsys):
    path = str(tmp_path / "t.db")
    db = FiringDb(path, prune_on_start=False)
    for k in range(40):
        db.record_state(make_state(5000.0, 2.0 * k, temp=300.0, target=300.0))
    stray = make_state(5000.0, 2000.0, temp=300.0, target=0.0)
    stray["totaltime"] = 1000
    db.record_state(stray)
    db.close()
    assert af.main(["--db", path, "--id", "1"]) == 0
    out = capsys.readouterr().out
    assert "0-100" not in out
    assert any(ln.startswith("keep:") for ln in out.splitlines())


# ---- review fixes: the verdict must reach "limit" from real band_report output ----


def ramp_near(target0, rate, err, heat, n=1200, **over):
    return [
        sample(
            2.0 * k,
            temp=target0 + rate * 2.0 * k + err,
            target=target0 + rate * 2.0 * k,
            heat=heat,
            **over,
        )
        for k in range(n)
    ]


def test_band_report_has_the_mean_error():
    (b,) = af.band_report(ramp_near(1150.0, 0.0, -4.0, 2.0, n=50))
    assert b["mean_error"] == pytest.approx(-4.0)


def test_verdict_calls_a_full_power_lag_inside_the_pid_window_a_limit():
    # the reviewer's failing input: 4 C under target, elements full on
    samples = ramp_near(1150.0, 0.02, -4.0, 2.0)
    lines = af.verdict(af.band_report(samples), None, GAINS)
    assert any(ln.startswith("limit:") and "1100 to 1200" in ln for ln in lines)
    assert not any(ln.startswith("check:") for ln in lines)
    assert not lines[0].startswith("keep:")


def test_verdict_calls_passive_cooling_a_note_not_a_reason_to_tune():
    # the reviewer's failing input: 5.4 C over target, elements off
    samples = ramp_near(1100.0, 0.0, 5.4, 0.0, n=600)
    lines = af.verdict(af.band_report(samples), None, GAINS)
    assert not any(ln.startswith("check:") for ln in lines)
    assert any(ln.startswith("note:") and "cool" in ln and "1100 to 1200" in ln for ln in lines)


def test_verdict_still_flags_loose_tracking_that_is_neither_lag_nor_cooling():
    errs = [3.0, -3.0] * 200
    samples = [sample(2.0 * k, temp=700.0 + e, target=700.0, heat=1.0) for k, e in enumerate(errs)]
    lines = af.verdict(af.band_report(samples), None, GAINS)
    assert any(ln.startswith("check:") and "700 to 800" in ln for ln in lines)


def test_catching_up_by_band_adds_up_the_time_and_the_direction():
    samples = ramp_near(1100.0, 0.0, -8.0, 2.0, n=300, catching_up=1) + ramp_near(
        1100.0, 0.0, 0.0, 1.0, n=100
    )
    got = af.catching_up_by_band(samples)
    assert got == {1100.0: {"seconds": pytest.approx(600.0), "mean_error": pytest.approx(-8.0)}}


def test_catching_up_by_band_ignores_idle_samples():
    samples = [sample(0.0, state="IDLE", catching_up=1), sample(2.0)]
    assert af.catching_up_by_band(samples) == {}


def test_verdict_reports_time_spent_catching_up_and_does_not_say_keep():
    kept = ramp_near(1100.0, 0.0, 0.0, 1.0, n=3200)
    behind = ramp_near(1100.0, 0.0, -8.0, 2.0, n=3000, catching_up=1)
    catching = af.catching_up_by_band(kept + behind)
    lines = af.verdict(af.band_report(kept), None, GAINS, catching)
    (line,) = [ln for ln in lines if ln.startswith("limit:")]
    assert "1100 to 1200" in line and "100 min" in line and "8.0" in line
    assert not any(ln.startswith("keep:") for ln in lines)


def test_verdict_reports_catching_up_when_too_hot_as_a_note():
    kept = ramp_near(1100.0, 0.0, 0.0, 1.0, n=500)
    hot = ramp_near(1100.0, 0.0, 9.0, 0.0, n=300, catching_up=1)
    lines = af.verdict(af.band_report(kept), None, GAINS, af.catching_up_by_band(kept + hot))
    assert any(ln.startswith("note:") and "too hot" in ln and "10 min" in ln for ln in lines)


def test_verdict_ignores_a_few_seconds_of_catching_up():
    kept = ramp_near(1100.0, 0.0, 0.0, 1.0, n=500)
    brief = ramp_near(1100.0, 0.0, -8.0, 2.0, n=10, catching_up=1)
    lines = af.verdict(af.band_report(kept), None, GAINS, af.catching_up_by_band(kept + brief))
    assert lines[0].startswith("keep:")


def test_main_reports_catching_up_from_the_database(tmp_path, capsys):
    path = str(tmp_path / "t.db")
    db = FiringDb(path, prune_on_start=False)
    for k in range(60):
        db.record_state(make_state(5000.0, 2.0 * k, temp=1100.0, target=1100.0))
    for k in range(60, 180):
        db.record_state(make_state(5000.0, 2.0 * k, temp=1092.0, target=1100.0, catching_up=True))
    db.close()
    assert af.main(["--db", path, "--id", "1"]) == 0
    out = capsys.readouterr().out
    assert any(ln.startswith("limit:") for ln in out.splitlines())
    assert not any(ln.startswith("keep:") for ln in out.splitlines())


# ---- review fix: the database stores the controller's display scale ----


def fahrenheit(c):
    return c * 1.8 + 32.0


def f_samples(n=120):
    out = []
    for k in range(n):
        err_c = 2.0 * ((-1) ** k)
        out.append(
            sample(
                2.0 * k,
                temp=fahrenheit(250.0 - err_c),
                target=fahrenheit(250.0),
                err=err_c * 1.8,
                ed=0.5 * 1.8 * ((-1) ** k),
                p=47.7 * err_c * 1.8,
                d=1664.5 * 0.5 * 1.8 * ((-1) ** k),
            )
        )
    return out


def test_to_celsius_converts_temperatures_and_differences():
    (s,) = af.to_celsius([sample(0, temp=212.0, target=212.0, err=1.8, ed=0.9, p=18.0, d=9.0)], "f")
    assert (s["temp"], s["target"]) == (pytest.approx(100.0), pytest.approx(100.0))
    assert (s["err"], s["ed"], s["p"], s["d"]) == pytest.approx((1.0, 0.5, 10.0, 5.0))


def test_to_celsius_leaves_celsius_alone_and_does_not_mutate():
    original = [sample(0, temp=212.0)]
    assert af.to_celsius(original, "c") == original
    af.to_celsius(original, "f")
    assert original[0]["temp"] == 212.0


def test_fahrenheit_record_gives_celsius_bands_and_the_same_gains():
    samples = af.to_celsius(f_samples(), "f")
    (b,) = af.band_report(samples)
    assert (b["lo"], b["hi"]) == (200.0, 300.0)
    assert b["rms"] == pytest.approx(2.0)
    g = af.infer_gains(samples)
    assert g["kp"] == pytest.approx(47.7, rel=0.005)
    assert g["kd"] == pytest.approx(1664.5, rel=0.005)


def test_parse_temp_scale_reads_the_setting():
    assert af.parse_temp_scale('temp_scale = "f"  # c = Celsius | f = Fahrenheit\n') == "f"
    assert af.parse_temp_scale("x = 1\ntemp_scale = 'C'\n") == "c"
    assert af.parse_temp_scale("x = 1\n") is None
    assert af.parse_temp_scale("temp_scale = 'k'\n") is None


def make_f_db(path):
    db = FiringDb(path, prune_on_start=False)
    for k in range(60):
        db.record_state(
            make_state(5000.0, 2.0 * k, temp=fahrenheit(250.0), target=fahrenheit(250.0))
        )
    db.close()


def test_main_scale_f_labels_celsius_and_says_it_converted(tmp_path, capsys):
    path = str(tmp_path / "t.db")
    make_f_db(path)
    assert af.main(["--db", path, "--id", "1", "--scale", "f"]) == 0
    out = capsys.readouterr().out
    assert "converted from Fahrenheit" in out
    assert "200-300" in out


def test_main_reads_the_scale_from_the_config_next_to_the_database(tmp_path, capsys):
    (tmp_path / "db").mkdir()
    (tmp_path / "config.py").write_text('temp_scale = "f"\n')
    path = str(tmp_path / "db" / "firings.db")
    make_f_db(path)
    assert af.main(["--db", path, "--id", "1"]) == 0
    out = capsys.readouterr().out
    assert "converted from Fahrenheit" in out and "200-300" in out


def test_main_assumes_celsius_when_it_cannot_tell_and_says_so(tmp_path, capsys):
    path = str(tmp_path / "t.db")
    make_f_db(path)
    assert af.main(["--db", path, "--id", "1"]) == 0
    out = capsys.readouterr().out
    assert "assumed" in out and "--scale" in out


# ---- integral windup: found on firing 5 (the integral term reached 1318) ----


def swing_with_integral(i_value, n=400):
    """error alternating +-3 C with the elements half on: loose tracking that
    is neither a power limit nor passive cooling"""
    return [
        sample(2.0 * k, temp=1150.0 + 3.0 * ((-1) ** k), target=1150.0, heat=1.0, i=i_value)
        for k in range(n)
    ]


def test_band_report_has_the_largest_integral_term():
    samples = [sample(2.0 * k, i=-250.0 if k == 3 else 40.0) for k in range(10)]
    (b,) = af.band_report(samples)
    assert b["max_i"] == 250.0


def test_verdict_names_integral_windup_instead_of_a_tune():
    lines = af.verdict(af.band_report(swing_with_integral(1318.0)), None, GAINS)
    (line,) = [ln for ln in lines if ln.startswith("windup:")]
    assert "1100 to 1200" in line and "1318" in line and "100" in line
    assert "re-tune" in line
    assert not any(ln.startswith("check:") for ln in lines)


def test_verdict_with_a_normal_integral_term_still_says_check():
    lines = af.verdict(af.band_report(swing_with_integral(60.0)), None, GAINS)
    assert any(ln.startswith("check:") for ln in lines)
    assert not any(ln.startswith("windup:") for ln in lines)
