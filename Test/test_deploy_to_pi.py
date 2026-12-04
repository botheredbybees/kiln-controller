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


def test_dependencies_changed_compares_manifest_checksums():
    assert (
        deploy.dependencies_changed(
            {"pyproject.toml": "1", "uv.lock": "2"}, {"pyproject.toml": "1", "uv.lock": "2"}
        )
        == []
    )
    assert deploy.dependencies_changed(
        {"pyproject.toml": "1", "uv.lock": "2"}, {"pyproject.toml": "1", "uv.lock": "9"}
    ) == ["uv.lock"]
    # a manifest missing on the Pi counts as changed
    assert deploy.dependencies_changed(
        {"pyproject.toml": "1", "uv.lock": "2"}, {"pyproject.toml": "1"}
    ) == ["uv.lock"]


def test_preserved_paths_are_never_in_the_deploy_set():
    for kept in ("config.py", "db", "storage", "state.json", "venv", ".env"):
        assert kept not in deploy.INCLUDE


class _Done:
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, "", returncode


def _stub_pi(monkeypatch, oven):
    """replace ssh, rsync, the oven check and the remote file read; return
    the list of rsync argument lists, so a test can see what was attempted."""
    calls = {"rsync": [], "ssh": []}

    def fake_ssh(target, command, input=None):
        calls["ssh"].append(command)
        return _Done("")

    def fake_rsync(paths, srcdir, target, remote_dir, extra):
        calls["rsync"].append(list(extra))
        return _Done("")

    monkeypatch.setattr(deploy, "ssh", fake_ssh)
    monkeypatch.setattr(deploy, "rsync", fake_rsync)
    monkeypatch.setattr(deploy, "oven_status", lambda host, port: oven)
    monkeypatch.setattr(deploy, "remote_file_lines", lambda *a, **k: {})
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
