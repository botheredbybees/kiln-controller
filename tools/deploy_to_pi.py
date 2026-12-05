#!/usr/bin/env python3
"""Deploy one commit of this repo to the kiln's Raspberry Pi.

The Pi has no git, so what it runs is whatever was last copied there. This
tool copies an exact commit (git archive, never the working tree), and
records which one in DEPLOYED_COMMIT on the Pi.

    venv/bin/python tools/deploy_to_pi.py <commit>            # dry run: show the plan
    venv/bin/python tools/deploy_to_pi.py <commit> --apply    # deploy and restart
    venv/bin/python tools/deploy_to_pi.py --restart-only --apply   # restart only, copy nothing

Rules it keeps, because the controller switches a mains heater:
  * It changes nothing without --apply.
  * It refuses to apply unless the controller reports IDLE with the heat
    off, and checks again just before the restart. A controller that is not
    running at all is fine; it is then left stopped.
  * It never touches config.py, db/, storage/, state.json, venv/ or .env.
  * It never deletes files on the Pi (it lists the ones the commit lacks).
  * Whatever it replaces is saved on the Pi first, and the Python files are
    compiled there before any restart; a failed compile restores the backup.
  * It never installs packages. It compares the commit's pinned runtime
    packages (pyproject.toml) with what is installed in the Pi's venv, refuses
    to apply on a mismatch and prints the pip command to run by hand. It also
    lists settings the commit's config.py has and the Pi's lacks.
"""

import argparse
import ast
import datetime
import difflib
import io
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

DEFAULT_HOST = "kiln-rpi.local"
DEFAULT_USER = "pi"
DEFAULT_REMOTE_DIR = "/home/pi/kiln-controller"
DEFAULT_PORT = 8081
START_SCRIPT = "/home/pi/kiln-start.sh"
STOP_SCRIPT = "/home/pi/kiln-stop.sh"
BACKUP_ROOT = "/home/pi/deploy-backups"

# what a deploy copies. config.py, db/, storage/, state.json, venv/ and .env
# are deliberately absent: they belong to this particular kiln.
INCLUDE = [
    "kiln-controller.py",
    "kiln-logger.py",
    "kiln-tuner.py",
    "lib",
    "public",
    "pyproject.toml",
]
EXCLUDES = ["__pycache__", "*.pyc", "*.bak*"]


# ---------------------------------------------------------------------------
# decisions (pure, unit tested)
# ---------------------------------------------------------------------------


def config_setting_names(text):
    """names assigned at the top level of a config.py."""
    names = set()
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def diff_settings(commit_text, pi_text):
    """(settings the commit's config.py has and the Pi's lacks, the reverse)."""
    commit, pi = config_setting_names(commit_text), config_setting_names(pi_text)
    return sorted(commit - pi), sorted(pi - commit)


_ITEM = re.compile(r"^(?P<code>[<>ch.][fdLDS][.+?a-zA-Z]{9}) (?P<path>.+)$")
_DELETING = re.compile(r"^\*deleting\s+(?P<path>.+)$")


def parse_rsync_plan(output):
    """sort `rsync -n --itemize-changes --delete` output into files that
    would change, files that would be new, and files only the Pi has."""
    changed, new, extra = [], [], []
    for line in output.splitlines():
        gone = _DELETING.match(line)
        if gone:
            extra.append(gone.group("path"))
            continue
        item = _ITEM.match(line)
        if not item:
            continue
        code, path = item.group("code"), item.group("path")
        if code[1] != "f":
            continue  # directories and links are not reported
        attrs = code[2:]
        if set(attrs) == {"+"}:
            new.append(path)
        elif code[0] in "<>c" or attrs.strip(".") != "":
            changed.append(path)
    return {"changed": sorted(changed), "new": sorted(new), "extra": sorted(extra)}


def classify_oven(msg):
    """("idle" | "busy", why) from one /status state message. Only a
    clear IDLE with the heat off counts as idle; anything else is busy."""
    if not isinstance(msg, dict):
        return "busy", "no oven state was reported"
    state = msg.get("state")
    if state != "IDLE":
        return "busy", "the oven state is %s" % state
    heat = msg.get("heat")
    if isinstance(heat, bool) or not isinstance(heat, (int, float)):
        return "busy", "no heat figure was reported"
    if heat != 0:
        return "busy", "the heat is %s while the oven reports IDLE" % heat
    return "idle", "the oven is IDLE with the heat off"


def deployed_commit_text(commit, subject, when):
    return "%s\n%s\ndeployed %s\n" % (commit, subject, when)


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_freeze(text):
    """{normalised name: version} from `pip list --format=freeze` output."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-")) or "==" not in line:
            continue
        name, _, version = line.partition("==")
        out[_norm(name)] = version.strip()
    return out


_PIN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([A-Za-z0-9.+!_-]+)\s*$")


def runtime_pins(pyproject_text):
    """{normalised name: version} for the exact (==) pins under
    [project].dependencies. Dev tools and version ranges are not what the
    Pi installs, so they are left out."""
    deps = tomllib.loads(pyproject_text).get("project", {}).get("dependencies", [])
    pins = {}
    for requirement in deps:
        m = _PIN.match(requirement)
        if m:
            pins[_norm(m.group(1))] = m.group(2)
    return pins


def pin_mismatches(pins, installed):
    """[(name, wanted, installed or None)] for pins the Pi's venv does not meet."""
    return [(n, v, installed.get(n)) for n, v in sorted(pins.items()) if installed.get(n) != v]


def pip_install_command(mismatches, remote_dir):
    """the command to run on the Pi by hand. It is never run by this tool: on
    a single-core ARMv6 Pi a package with no prebuilt wheel would compile for
    hours."""
    wanted = " ".join("%s==%s" % (n, v) for n, v, _ in mismatches)
    return "cd %s && venv/bin/pip install --no-input %s" % (shlex.quote(remote_dir), wanted)


# ---------------------------------------------------------------------------
# talking to git, the Pi and the controller
# ---------------------------------------------------------------------------


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def git(*args):
    r = run(["git", "-C", str(REPO), *args])
    if r.returncode != 0:
        raise SystemExit("git %s failed: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout


def ssh(target, command, input=None):
    return run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, command], input=input
    )


def connect_status(host, port):
    import websocket  # websocket-client, a dependency of this project

    return websocket.create_connection("ws://%s:%d/status" % (host, port), timeout=10)


def oven_status(host, port):
    """("idle" | "busy" | "down" | "unknown", why), read from the controller's
    /status feed. "down" means the connection was refused and nothing else:
    a missing module here, a timeout from a Pi too busy to answer, or no
    route are all "unknown", because the oven may well be firing."""
    try:
        ws = connect_status(host, port)
    except ConnectionRefusedError as e:
        return "down", "the controller is not reachable on port %d (%s)" % (port, e)
    except Exception as e:
        return "unknown", "could not read the oven state, so I cannot tell if it is firing (%s)" % e
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            msg = __import__("json").loads(ws.recv())
            if msg.get("type") != "backlog" and "state" in msg:
                return classify_oven(msg)
        return "busy", "no oven state arrived within 20 s"
    except Exception as e:
        return "busy", "could not read the oven state (%s)" % e
    finally:
        ws.close()


def export_commit(commit, dest):
    """extract INCLUDE paths of a commit into dest; returns the ones present."""
    present = [p for p in git("ls-tree", "--name-only", commit).split() if p in INCLUDE]
    data = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", commit, *present],
        capture_output=True,
        check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        try:
            tar.extractall(dest, filter="data")
        except TypeError:  # python without extraction filters
            tar.extractall(dest)
    return present


def rsync(paths, srcdir, target, remote_dir, extra):
    cmd = [
        "rsync",
        "-e",
        "ssh -o BatchMode=yes -o ConnectTimeout=10",
        "-rlpcR",
        "--itemize-changes",
    ]
    cmd += ["--exclude=%s" % e for e in EXCLUDES] + extra
    cmd += list(paths) + ["%s:%s/" % (target, remote_dir)]
    return run(cmd, cwd=srcdir)


def remote_file_lines(target, remote_dir, names):
    """{name: lines} for files on the Pi (one ssh call, via tar)."""
    if not names:
        return {}
    r = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            target,
            "cd %s && tar cf - %s" % (shlex.quote(remote_dir), " ".join(map(shlex.quote, names))),
        ],
        capture_output=True,
    )
    out = {}
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        for member in tar.getmembers():
            f = tar.extractfile(member)
            if f is not None:
                out[member.name] = f.read().decode("utf-8", "replace").splitlines()
    return out


def installed_packages(target, remote_dir):
    """{name: version} installed in the Pi's venv, or None if it cannot be read."""
    r = ssh(target, "cd %s && venv/bin/pip list --format=freeze" % shlex.quote(remote_dir))
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return parse_freeze(r.stdout)


# ---------------------------------------------------------------------------
# the deploy
# ---------------------------------------------------------------------------


SERVICE = "kiln-controller"
PID_FILE = "/home/pi/kiln.pid"


def controller_mode(target):
    """ "systemd" if the Pi runs the controller as the kiln-controller service,
    else "scripts" (started by hand with kiln-start.sh)."""
    r = ssh(target, "timeout 30 systemctl is-active --quiet %s" % SERVICE)
    return "systemd" if r.returncode == 0 else "scripts"


def controller_pid(target, mode):
    """the controller's process id as the Pi reports it, or None."""
    if mode == "systemd":
        command = "systemctl show -p MainPID --value %s" % SERVICE
    else:
        command = "cat %s" % PID_FILE
    r = ssh(target, command)
    out = r.stdout.strip() if r.returncode == 0 else ""
    return out if out.isdigit() and out != "0" else None


def restart_controller(target, host, port, rollback=None):
    """check the oven is idle once more, then restart the controller (through
    systemd if it runs as a service, else with the Pi's scripts), wait for it
    to answer, and check it is really a new process. Returns an exit code.

    An oven that reads IDLE proves nothing about a restart: if the stop did
    nothing (a stale pid file) and the start refused (port in use), the old
    process still answers."""

    def finish(code):
        if rollback:
            print("rollback: " + rollback)
        return code

    status, why = oven_status(host, port)
    if status != "idle":
        print("NOT RESTARTED: %s. The running controller still has the code it started with." % why)
        return finish(1)
    mode = controller_mode(target)
    before = controller_pid(target, mode)
    if mode == "systemd":
        print("restarting through systemd (the %s service is active)" % SERVICE)
        restarted = ssh(target, "sudo -n systemctl restart %s" % SERVICE)
        if restarted.returncode != 0:
            print(
                "the systemd restart failed: %s"
                % (restarted.stderr.strip() or restarted.stdout.strip() or "no message")
            )
            return finish(1)
    else:
        stopped = ssh(target, STOP_SCRIPT)
        print(stopped.stdout.strip() or stopped.stderr.strip())
        if stopped.returncode != 0:
            print("the stop script failed; not starting a second controller")
            return finish(1)
        started = ssh(target, START_SCRIPT)
        print(started.stdout.strip() or started.stderr.strip())
        if started.returncode != 0:
            print("the start script refused or failed, so the controller was NOT restarted")
            return finish(1)
    for _ in range(30):
        time.sleep(3)
        status, why = oven_status(host, port)
        if status != "down":
            break
    print("after restart: %s: %s" % (status.upper(), why))
    after = controller_pid(target, mode)
    if after is None:
        print(
            "could not find the controller's process id afterwards, so I cannot confirm a restart"
        )
        return finish(1)
    if after == before:
        print(
            "NOT RESTARTED: it is the same process (pid %s) as before, still running the old code"
            % after
        )
        return finish(1)
    print("new controller process: pid %s (was %s)" % (after, before or "unknown"))
    return finish(0 if status == "idle" else 1)


def restart_only(args, target):
    """--restart-only: no git, no copy, no marker; just restart a controller
    that was started before the files on the Pi were last changed."""
    status, why = oven_status(args.host, args.port)
    print("oven    %s: %s" % (status.upper(), why))
    if status == "down":
        print(
            "the controller is not running, so there is nothing to restart. Start it with %s"
            % START_SCRIPT
        )
        return 1
    if status != "idle":
        print("\nREFUSED: %s. Nothing was changed." % why)
        return 1
    if not args.apply:
        print(
            "\nDry run: nothing was changed. Add --apply to restart (would restart the controller)."
        )
        return 0
    return restart_controller(target, args.host, args.port)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Deploy one commit to the kiln's Pi (dry run unless --apply)."
    )
    ap.add_argument(
        "commit",
        nargs="?",
        help="the commit, branch or tag to deploy (required, never implied; not used with --restart-only)",
    )
    ap.add_argument(
        "--restart-only",
        action="store_true",
        help="copy nothing; only restart the controller (use after a deploy that could not restart it)",
    )
    ap.add_argument(
        "--apply", action="store_true", help="actually deploy; without it nothing changes"
    )
    ap.add_argument(
        "--no-restart",
        action="store_true",
        help="install the files but leave the running controller alone",
    )
    ap.add_argument(
        "--allow-dependency-mismatch",
        action="store_true",
        help="apply even though the Pi's venv does not match the commit's pinned packages",
    )
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--user", default=DEFAULT_USER)
    ap.add_argument("--remote-dir", default=DEFAULT_REMOTE_DIR)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args(argv)

    if args.restart_only:
        if args.commit or args.no_restart or args.allow_dependency_mismatch:
            ap.error("--restart-only copies nothing, so it takes no commit and no install options")
        target = "%s@%s" % (args.user, args.host)
        if ssh(target, "true").returncode != 0:
            print("cannot ssh to %s (key login required); nothing done" % target)
            return 2
        return restart_only(args, target)
    if not args.commit:
        ap.error("a commit is required (or use --restart-only)")

    commit = git("rev-parse", "--verify", args.commit + "^{commit}").strip()
    subject = git("log", "-1", "--format=%s", commit).strip()
    target = "%s@%s" % (args.user, args.host)
    print("commit  %s  %s" % (commit[:12], subject))

    if ssh(target, "true").returncode != 0:
        print("cannot ssh to %s (key login required); nothing done" % target)
        return 2
    old = ssh(target, "head -1 %s/DEPLOYED_COMMIT" % shlex.quote(args.remote_dir))
    print(
        "the Pi runs  %s"
        % (
            old.stdout.strip()[:12]
            if old.returncode == 0 and old.stdout.strip()
            else "unknown (no DEPLOYED_COMMIT yet)"
        )
    )

    status, why = oven_status(args.host, args.port)
    print("oven    %s: %s" % (status.upper(), why))

    with tempfile.TemporaryDirectory(prefix="kiln-deploy-") as tmp:
        present = export_commit(commit, tmp)
        plan_run = rsync(present, tmp, target, args.remote_dir, ["-n", "--delete"])
        if plan_run.returncode != 0:
            print("rsync dry run failed:\n%s" % plan_run.stderr.strip())
            return 2
        plan = parse_rsync_plan(plan_run.stdout)

        print("\nfiles that would change (%d):" % len(plan["changed"]))
        pi_lines = remote_file_lines(target, args.remote_dir, plan["changed"])
        for name in plan["changed"]:
            new_lines = (Path(tmp) / name).read_text(errors="replace").splitlines()
            d = list(difflib.unified_diff(pi_lines.get(name, []), new_lines, lineterm="", n=0))
            add = sum(1 for x in d if x.startswith("+") and not x.startswith("+++"))
            rem = sum(1 for x in d if x.startswith("-") and not x.startswith("---"))
            print("  %-34s +%d -%d  (relative to the Pi's file)" % (name, add, rem))
        print("new files (%d):" % len(plan["new"]), ", ".join(plan["new"]) or "none")
        print(
            "on the Pi only, left alone (%d):" % len(plan["extra"]),
            ", ".join(plan["extra"]) or "none",
        )

        pi_config = ssh(target, "cat %s/config.py" % shlex.quote(args.remote_dir)).stdout
        commit_config = git("show", "%s:config.py" % commit)
        missing, only = diff_settings(commit_config, pi_config) if pi_config else ([], [])
        if missing:
            print(
                "\nsettings in this commit's config.py that the Pi's config.py lacks (code should fall back to defaults; add them if you want to set them):"
            )
            print("  " + ", ".join(missing))
        if only:
            print("settings only in the Pi's config.py: " + ", ".join(only))

        pins = runtime_pins(git("show", "%s:pyproject.toml" % commit))
        have = installed_packages(target, args.remote_dir)
        mismatches = None
        if have is None:
            print("\nWARNING: could not read the packages installed in the Pi's venv.")
        else:
            mismatches = pin_mismatches(pins, have)
            if mismatches:
                print("\nWARNING: the Pi's venv does not meet this commit's pinned packages:")
                for name, wanted, got in mismatches:
                    print("  %-34s wants %-10s the Pi has %s" % (name, wanted, got or "nothing"))
                print("This tool never installs packages. To fix it by hand on the Pi:")
                print("  ssh %s '%s'" % (target, pip_install_command(mismatches, args.remote_dir)))
            else:
                print(
                    "\ndependencies: all %d pinned runtime packages match the Pi's venv."
                    % len(pins)
                )

        if not args.apply:
            print("\nDry run: nothing was changed. Add --apply to deploy.")
            return 0
        if status not in ("idle", "down"):
            print("\nREFUSED: %s. Nothing was changed." % why)
            return 1
        if (mismatches or have is None) and not args.allow_dependency_mismatch:
            print(
                "\nREFUSED: the Pi's packages do not match (or could not be read), and new code "
                "against old packages can stop the controller starting. Fix the venv first, or "
                "pass --allow-dependency-mismatch. Nothing was changed."
            )
            return 1

        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = "%s/%s-%s" % (BACKUP_ROOT, stamp, commit[:8])
        q_backup, q_dir = shlex.quote(backup), shlex.quote(args.remote_dir)
        ssh(
            target,
            "mkdir -p %s && cp -p %s/DEPLOYED_COMMIT %s/ 2>/dev/null; true"
            % (q_backup, q_dir, q_backup),
        )
        applied = rsync(
            present, tmp, target, args.remote_dir, ["--backup", "--backup-dir=%s" % backup]
        )
        if applied.returncode != 0:
            print("rsync failed:\n%s\nrestoring %s" % (applied.stderr.strip(), backup))
            ssh(target, "rsync -a %s/ %s/" % (q_backup, q_dir))
            return 1
        print("\ninstalled; replaced files saved in %s on the Pi" % backup)

        check = (
            "import glob\n"
            "for f in ['kiln-controller.py', 'kiln-logger.py', 'kiln-tuner.py'] + glob.glob('lib/*.py'):\n"
            "    compile(open(f).read(), f, 'exec')\n"
            "print('compiled ok')\n"
        )
        compiled = ssh(target, "cd %s && python3 -" % q_dir, input=check)
        if compiled.returncode != 0:
            print(
                "COMPILE FAILED on the Pi, restoring the backup:\n%s"
                % compiled.stderr.strip()[-600:]
            )
            ssh(target, "rsync -a %s/ %s/" % (q_backup, q_dir))
            return 1
        print("compile check on the Pi: ok")

        when = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ssh(
            target,
            "cat > %s/DEPLOYED_COMMIT" % q_dir,
            input=deployed_commit_text(commit, subject, when),
        )

    rollback = "ssh %s 'rsync -a %s/ %s/'  (then restart with %s)" % (
        target,
        backup,
        args.remote_dir,
        START_SCRIPT,
    )
    if not (plan["changed"] or plan["new"]):
        print("nothing changed, so no restart is needed (DEPLOYED_COMMIT now records this commit).")
        print("rollback: " + rollback)
        return 0
    if args.no_restart:
        print("not restarting (--no-restart). The running controller still has its old code.")
        print("rollback: " + rollback)
        return 0
    if status == "down":
        print(
            "the controller was not running, so it was not started; start it with %s" % START_SCRIPT
        )
        print("rollback: " + rollback)
        return 0

    return restart_controller(target, args.host, args.port, rollback)


if __name__ == "__main__":
    sys.exit(main())
