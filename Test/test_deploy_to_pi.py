"""tools/deploy_to_pi.py: the parts that decide things (the ssh and rsync
calls are exercised by running the tool in its dry-run mode)."""

import importlib.util
import os

import pytest

PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tools", "deploy_to_pi.py"))
spec = importlib.util.spec_from_file_location("deploy_to_pi", PATH)
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def test_config_setting_names_lists_module_level_assignments():
    text = (
        "import logging\n"
        "temp_scale = 'c'\n"
        "log_level = logging.INFO\n"
        "x: int = 3\n"
        "def f():\n"
        "    inner = 1\n"
        "if True:\n"
        "    guarded = 2\n"
    )
    assert deploy.config_setting_names(text) == {"temp_scale", "log_level", "x"}


def test_diff_settings_reports_both_directions_sorted():
    commit = "a = 1\nb = 2\nnew_two = 3\nnew_one = 4\n"
    pi = "a = 1\nb = 2\nlocal_only = 5\n"
    missing, only = deploy.diff_settings(commit, pi)
    assert missing == ["new_one", "new_two"]
    assert only == ["local_only"]


def test_parse_rsync_plan_separates_changed_new_and_extra():
    out = (
        "sending incremental file list\n"
        ">fc.t...... lib/oven.py\n"
        ">f+++++++++ lib/supervisor.py\n"
        ".d..t...... lib/\n"
        "*deleting   lib/old.py\n"
        ">fcst...... kiln-controller.py\n"
        "\n"
        "sent 1,234 bytes  received 56 bytes  2,580.00 bytes/sec\n"
    )
    plan = deploy.parse_rsync_plan(out)
    assert plan["changed"] == ["kiln-controller.py", "lib/oven.py"]
    assert plan["new"] == ["lib/supervisor.py"]
    assert plan["extra"] == ["lib/old.py"]


def test_parse_rsync_plan_of_an_identical_tree_is_empty():
    plan = deploy.parse_rsync_plan("sending incremental file list\n\nsent 10 bytes\n")
    assert plan == {"changed": [], "new": [], "extra": []}


@pytest.mark.parametrize(
    "msg, expected",
    [
        ({"state": "IDLE", "heat": 0}, "idle"),
        ({"state": "IDLE", "heat": 0.0}, "idle"),
        ({"state": "RUNNING", "heat": 0}, "busy"),
        ({"state": "PAUSED", "heat": 0}, "busy"),
        ({"state": "IDLE", "heat": 1.2}, "busy"),  # heater on with the oven "idle"
        ({"state": "IDLE"}, "busy"),  # no heat figure: do not guess
        ({"heat": 0}, "busy"),
        ({}, "busy"),
        (None, "busy"),
    ],
)
def test_classify_oven_only_trusts_a_clear_idle_with_heat_off(msg, expected):
    status, _detail = deploy.classify_oven(msg)
    assert status == expected


def test_deployed_commit_text_names_commit_subject_and_time():
    text = deploy.deployed_commit_text("a" * 40, "fix: something", "2026-12-05T07:30:00Z")
    assert text.splitlines()[0] == "a" * 40
    assert "fix: something" in text
    assert "2026-12-05T07:30:00Z" in text


def test_parse_freeze_reads_pip_list_output():
    text = "bottle==0.13.4\nAdafruit_Blinka==10.2.0\n# a comment\n-e git+https://x#egg=y\n\nrpi_lgpio==0.6\n"
    assert deploy.parse_freeze(text) == {
        "bottle": "0.13.4",
        "adafruit-blinka": "10.2.0",
        "rpi-lgpio": "0.6",
    }


def test_runtime_pins_reads_exact_pins_only():
    toml = (
        "[project]\n"
        "dependencies = [\n"
        '  "bottle ==0.13.4",\n'
        '  "setuptools==84.2.1",\n'
        '  "Adafruit_Blinka==10.2.0",\n'
        '  "requests>=2",\n'
        "]\n"
        "[dependency-groups]\n"
        'dev = ["ruff==0.17.6"]\n'
    )
    # dev tools are not installed on the Pi, and a range is not a pin
    assert deploy.runtime_pins(toml) == {
        "bottle": "0.13.4",
        "setuptools": "84.2.1",
        "adafruit-blinka": "10.2.0",
    }


def test_pin_mismatches_reports_wrong_and_missing_packages():
    pins = {"bottle": "0.13.4", "gevent": "26.9.0", "paho-mqtt": "2.2.0"}
    installed = {"bottle": "0.13.4", "gevent": "25.1.0", "requests": "2.34.2"}
    assert deploy.pin_mismatches(pins, installed) == [
        ("gevent", "26.9.0", "25.1.0"),
        ("paho-mqtt", "2.2.0", None),
    ]
    assert (
        deploy.pin_mismatches(pins, {**installed, "gevent": "26.9.0", "paho-mqtt": "2.2.0"}) == []
    )


def test_pip_install_command_names_each_wanted_version():
    cmd = deploy.pip_install_command(
        [("gevent", "26.9.0", "25.1.0"), ("paho-mqtt", "2.2.0", None)], "/home/pi/kiln-controller"
    )
    assert (
        cmd
        == "cd /home/pi/kiln-controller && venv/bin/pip install --no-input gevent==26.9.0 paho-mqtt==2.2.0"
    )


def test_uv_lock_is_not_deployed_because_the_pi_installs_from_pyproject_pins():
    assert "uv.lock" not in deploy.INCLUDE
    assert "pyproject.toml" in deploy.INCLUDE


def test_preserved_paths_are_never_in_the_deploy_set():
    for kept in ("config.py", "db", "storage", "state.json", "venv", ".env"):
        assert kept not in deploy.INCLUDE


class _Done:
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, "", returncode


def matching_pins():
    """the runtime pins of HEAD, as an installed-versions dict"""
    return deploy.runtime_pins(deploy.git("show", "HEAD:pyproject.toml"))


def _stub_pi(monkeypatch, oven, installed=None, systemd=False, pids=("100", "200"), start_rc=0):
    """replace ssh, rsync, the oven check and the remote file read; return
    the list of rsync argument lists, so a test can see what was attempted.
    systemd: the kiln-controller service is active on the Pi. pids: what the
    Pi reports as the controller's process id, in turn (before, after).
    start_rc: the exit code of kiln-start.sh."""
    import itertools

    calls = {"rsync": [], "ssh": []}
    pid_feed = itertools.cycle(pids)

    def fake_ssh(target, command, input=None):
        calls["ssh"].append(command)
        if "is-active" in command:
            return _Done("", 0 if systemd else 3)
        if "MainPID" in command or "kiln.pid" in command:
            return _Done(next(pid_feed) + "\n")
        if "kiln-start" in command and start_rc:
            return _Done("port 8081 is already in use: not starting a second controller", start_rc)
        return _Done("")

    def fake_rsync(paths, srcdir, target, remote_dir, extra):
        calls["rsync"].append(list(extra))
        return _Done("")

    monkeypatch.setattr(deploy, "ssh", fake_ssh)
    monkeypatch.setattr(deploy, "rsync", fake_rsync)
    monkeypatch.setattr(deploy, "oven_status", lambda host, port: oven)
    monkeypatch.setattr(deploy, "remote_file_lines", lambda *a, **k: {})
    monkeypatch.setattr(
        deploy,
        "installed_packages",
        lambda *a, **k: installed if installed is not None else matching_pins(),
    )
    return calls


def test_dry_run_never_writes_even_when_the_oven_is_idle(monkeypatch):
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    assert deploy.main(["HEAD"]) == 0
    assert calls["rsync"], "the plan itself is an rsync dry run"
    assert all("-n" in extra for extra in calls["rsync"])
    assert not any("--backup" in extra for extra in calls["rsync"])
    assert not any("DEPLOYED_COMMIT" in c and "cat >" in c for c in calls["ssh"])


def test_apply_is_refused_while_the_oven_is_busy(monkeypatch):
    calls = _stub_pi(monkeypatch, ("busy", "the oven state is RUNNING"))
    assert deploy.main(["HEAD", "--apply"]) == 1
    assert all("-n" in extra for extra in calls["rsync"])  # only the dry run ran
    assert not any("kiln-stop" in c or "kiln-start" in c for c in calls["ssh"])


def test_apply_writes_a_backup_and_the_marker_when_idle(monkeypatch):
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    deploy.main(["HEAD", "--apply", "--no-restart"])
    assert any("--backup" in extra for extra in calls["rsync"])
    assert any("cat >" in c and "DEPLOYED_COMMIT" in c for c in calls["ssh"])
    assert not any("kiln-stop" in c for c in calls["ssh"])  # --no-restart is honoured


def test_a_deploy_that_changes_nothing_does_not_claim_the_controller_is_stale(monkeypatch, capsys):
    _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    assert deploy.main(["HEAD", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "no restart is needed" in out
    assert "old code" not in out


def test_no_restart_flag_says_the_controller_still_has_its_old_code(monkeypatch, capsys):
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    # pretend rsync found a changed file, so there is something to restart for
    real = deploy.rsync

    def changed(paths, srcdir, target, remote_dir, extra):
        calls["rsync"].append(list(extra))
        return _Done(">fc.t...... lib/oven.py\n")

    monkeypatch.setattr(deploy, "rsync", changed)
    assert deploy.main(["HEAD", "--apply", "--no-restart"]) == 0
    assert "old code" in capsys.readouterr().out
    assert real is not changed


def test_apply_is_refused_when_the_pis_packages_do_not_match_the_pins(monkeypatch, capsys):
    pins = matching_pins()
    wrong = dict(pins)
    name = sorted(pins)[0]
    wrong[name] = "0.0.1"
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"), installed=wrong)
    assert deploy.main(["HEAD", "--apply"]) == 1
    out = capsys.readouterr().out
    assert name in out and "pip install" in out
    assert all("-n" in extra for extra in calls["rsync"])  # nothing was installed on the Pi


def test_a_dependency_mismatch_only_warns_on_a_dry_run(monkeypatch, capsys):
    pins = matching_pins()
    wrong = dict(pins)
    wrong[sorted(pins)[0]] = "0.0.1"
    _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"), installed=wrong)
    assert deploy.main(["HEAD"]) == 0
    assert "pip install" in capsys.readouterr().out


def test_matching_packages_are_reported_as_matching(monkeypatch, capsys):
    _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    assert deploy.main(["HEAD"]) == 0
    assert "match the Pi's venv" in capsys.readouterr().out


def test_the_mismatch_check_can_be_overridden_on_purpose(monkeypatch):
    pins = matching_pins()
    wrong = dict(pins)
    wrong[sorted(pins)[0]] = "0.0.1"
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"), installed=wrong)
    assert deploy.main(["HEAD", "--apply", "--no-restart", "--allow-dependency-mismatch"]) == 0
    assert any("--backup" in extra for extra in calls["rsync"])


# --- an oven that cannot be read is not an oven that is down ------------------


def _status_with(monkeypatch, exc):
    def boom(host, port):
        raise exc

    monkeypatch.setattr(deploy, "connect_status", boom)
    return deploy.oven_status("kiln-rpi.local", 8081)


def test_a_missing_websocket_module_is_unknown_not_down(monkeypatch):
    status, why = _status_with(monkeypatch, ImportError("No module named 'websocket'"))
    assert status == "unknown"
    assert "websocket" in why


def test_a_refused_connection_is_down(monkeypatch):
    status, _why = _status_with(monkeypatch, ConnectionRefusedError("refused"))
    assert status == "down"


@pytest.mark.parametrize("exc", [TimeoutError("timed out"), OSError("no route"), ValueError("x")])
def test_any_other_failure_to_connect_is_unknown_because_a_slow_pi_may_still_be_firing(
    monkeypatch, exc
):
    status, _why = _status_with(monkeypatch, exc)
    assert status == "unknown"


def test_apply_is_refused_when_the_oven_cannot_be_read(monkeypatch, capsys):
    calls = _stub_pi(monkeypatch, ("unknown", "cannot read the oven state"))
    assert deploy.main(["HEAD", "--apply"]) == 1
    assert "REFUSED" in capsys.readouterr().out
    assert all("-n" in extra for extra in calls["rsync"])  # nothing was written
    assert not any("DEPLOYED_COMMIT" in c and "cat >" in c for c in calls["ssh"])


# --- --restart-only: restart a controller that predates what is on the Pi ----


def _restart_calls(calls):
    return [c for c in calls["ssh"] if "kiln-stop" in c or "kiln-start" in c]


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)


def test_restart_only_dry_run_changes_nothing(monkeypatch, no_sleep, capsys):
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    assert deploy.main(["--restart-only"]) == 0
    assert _restart_calls(calls) == []
    assert "would restart" in capsys.readouterr().out


def test_restart_only_apply_stops_then_starts_and_copies_nothing(monkeypatch, no_sleep):
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    assert deploy.main(["--restart-only", "--apply"]) == 0
    restarts = _restart_calls(calls)
    assert [("kiln-stop" in c) for c in restarts] == [True, False]
    assert "kiln-start" in restarts[1]
    assert calls["rsync"] == []
    assert not any("DEPLOYED_COMMIT" in c and "cat >" in c for c in calls["ssh"])


@pytest.mark.parametrize(
    "state", [("busy", "the oven state is RUNNING"), ("unknown", "could not read the oven")]
)
def test_restart_only_apply_is_refused_unless_the_oven_is_idle(monkeypatch, no_sleep, state):
    calls = _stub_pi(monkeypatch, state)
    assert deploy.main(["--restart-only", "--apply"]) == 1
    assert _restart_calls(calls) == []


def test_restart_only_does_nothing_when_the_controller_is_not_running(
    monkeypatch, no_sleep, capsys
):
    calls = _stub_pi(monkeypatch, ("down", "the controller is not reachable"))
    assert deploy.main(["--restart-only", "--apply"]) == 1
    assert _restart_calls(calls) == []
    assert "not running" in capsys.readouterr().out


def test_restart_only_checks_the_oven_again_just_before_stopping(monkeypatch, no_sleep):
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))
    answers = iter([("idle", "ok"), ("busy", "a firing was started meanwhile")])
    monkeypatch.setattr(deploy, "oven_status", lambda host, port: next(answers))
    assert deploy.main(["--restart-only", "--apply"]) == 1
    assert _restart_calls(calls) == []


def test_restart_only_does_not_take_a_commit_or_install_options(monkeypatch):
    _stub_pi(monkeypatch, ("idle", "ok"))
    for argv in (
        ["HEAD", "--restart-only"],
        ["--restart-only", "--no-restart"],
        ["--restart-only", "--allow-dependency-mismatch"],
    ):
        with pytest.raises(SystemExit) as e:
            deploy.main(argv)
        assert e.value.code == 2


def test_a_commit_is_still_required_for_a_normal_deploy(monkeypatch):
    _stub_pi(monkeypatch, ("idle", "ok"))
    with pytest.raises(SystemExit) as e:
        deploy.main(["--apply"])
    assert e.value.code == 2


def test_a_deploy_does_not_restart_if_a_firing_starts_after_the_files_went_on(
    monkeypatch, no_sleep
):
    calls = _stub_pi(monkeypatch, ("idle", "the oven is IDLE with the heat off"))

    def changed(paths, srcdir, target, remote_dir, extra):
        calls["rsync"].append(list(extra))
        return _Done(">fc.t...... lib/oven.py\n")

    monkeypatch.setattr(deploy, "rsync", changed)
    answers = iter([("idle", "ok"), ("busy", "a firing was started meanwhile")])
    monkeypatch.setattr(deploy, "oven_status", lambda host, port: next(answers))
    assert deploy.main(["HEAD", "--apply"]) == 1
    assert _restart_calls(calls) == []


# --- the controller may be run by systemd, and a restart must really happen ---


def _systemd_restarts(calls):
    return [c for c in calls["ssh"] if "systemctl restart" in c]


def test_restart_goes_through_systemd_when_the_service_is_active(monkeypatch, no_sleep):
    calls = _stub_pi(monkeypatch, ("idle", "ok"), systemd=True)
    assert deploy.main(["--restart-only", "--apply"]) == 0
    assert len(_systemd_restarts(calls)) == 1
    assert _restart_calls(calls) == []  # the pid-file scripts are not used


def test_restart_does_not_use_systemd_when_the_service_is_not_active(monkeypatch, no_sleep):
    calls = _stub_pi(monkeypatch, ("idle", "ok"), systemd=False)
    assert deploy.main(["--restart-only", "--apply"]) == 0
    assert _systemd_restarts(calls) == []
    assert len(_restart_calls(calls)) == 2


def test_a_restart_that_left_the_same_process_running_is_a_failure(monkeypatch, no_sleep, capsys):
    _stub_pi(monkeypatch, ("idle", "ok"), systemd=True, pids=("100",))
    assert deploy.main(["--restart-only", "--apply"]) == 1
    assert "same process" in capsys.readouterr().out


def test_a_restart_with_no_process_afterwards_is_a_failure(monkeypatch, no_sleep, capsys):
    _stub_pi(monkeypatch, ("idle", "ok"), systemd=True, pids=("100", ""))
    assert deploy.main(["--restart-only", "--apply"]) == 1
    assert "could not find" in capsys.readouterr().out


def test_a_start_script_that_refuses_is_a_failure_even_if_the_oven_reads_idle(
    monkeypatch, no_sleep, capsys
):
    # a stale pid file made the stop script do nothing, so the port is still in use
    _stub_pi(monkeypatch, ("idle", "ok"), systemd=False, start_rc=1, pids=("100",))
    assert deploy.main(["--restart-only", "--apply"]) == 1
    assert "refused" in capsys.readouterr().out


def test_a_failed_systemd_restart_is_reported(monkeypatch, no_sleep, capsys):
    calls = _stub_pi(monkeypatch, ("idle", "ok"), systemd=True)
    real = deploy.ssh

    def failing(target, command, input=None):
        if "systemctl restart" in command:
            calls["ssh"].append(command)
            return _Done("", 1)
        return real(target, command, input)

    monkeypatch.setattr(deploy, "ssh", failing)
    assert deploy.main(["--restart-only", "--apply"]) == 1
    assert "systemd" in capsys.readouterr().out
