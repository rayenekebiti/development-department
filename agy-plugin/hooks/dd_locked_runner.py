#!/usr/bin/python3 -I
"""Hardened locked-test runner for development-department.

Install root-owned (0755) as /usr/local/libexec/dd-locked-runner. The test store
(/var/lib/dd-locked) belongs to a dedicated runner user and is 0700, so the
agent's OS user can neither read nor modify locked tests. The agent's user may
call only `run` through a sudoers rule such as:

    <agent-user> ALL=(ddlocked) NOPASSWD: /usr/local/libexec/dd-locked-runner run *

Actions:
  register KEY --cmd CMD [...]  root or store owner only; tests arrive as a tar on stdin
  run KEY                       code under test (git archive of HEAD) arrives as a tar on stdin
  status KEY                    is KEY registered?
  unregister KEY                root or store owner only

`run` executes inside bubblewrap when available: no network, private /tmp, read-only
filesystem except the scratch directory, and the whole store hidden except the
scratch copy. By default it reports only pass/fail and the exit code
(feedback=exit), so the code under test cannot use the output to leak test source.
Standalone on purpose: no imports from the plugin directory, which the agent can edit.
"""
import argparse
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

STORE_DEFAULT = "/var/lib/dd-locked"
KEY = re.compile(r"^[0-9a-f]{16}$")
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
FEEDBACK = ("exit", "summary")


class RunnerError(Exception):
    pass


def store_root():
    # The override exists for tests. It is ignored under sudo (SUDO_USER set) and for root,
    # so a caller crossing a privilege boundary cannot point the runner at another store.
    override = os.environ.get("DD_LOCKED_STORE")
    if override and "SUDO_USER" not in os.environ and os.geteuid() != 0:
        return os.path.abspath(override)
    return STORE_DEFAULT


def check_key(key):
    if not KEY.fullmatch(key or ""):
        raise RunnerError("invalid project key")
    return key


def project_dir(key):
    return os.path.join(store_root(), check_key(key))


def require_admin():
    root = store_root()
    if os.geteuid() == 0:
        return
    try:
        owner = os.stat(root).st_uid
    except OSError as exc:
        raise RunnerError(f"store {root} is missing: {exc}") from exc
    if owner != os.geteuid():
        raise RunnerError("register/unregister require root or the store owner")


def read_archive(dest):
    """Read a tar from stdin (size-capped) and extract it safely into dest."""
    with tempfile.TemporaryFile() as spool:
        total = 0
        while True:
            chunk = sys.stdin.buffer.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise RunnerError("archive is too large")
            spool.write(chunk)
        spool.seek(0)
        try:
            with tarfile.open(fileobj=spool, mode="r:*") as tar:
                tar.extractall(dest, filter="data")
        except (tarfile.TarError, OSError) as exc:
            raise RunnerError(f"cannot extract archive: {exc}") from exc


def lock_down(path, uid=None, gid=None):
    for walk_root, dirs, files in os.walk(path):
        for name in [walk_root] + [os.path.join(walk_root, d) for d in dirs]:
            os.chmod(name, 0o700)
            if uid is not None:
                os.chown(name, uid, gid)
        for f in files:
            full = os.path.join(walk_root, f)
            os.chmod(full, 0o600)
            if uid is not None:
                os.chown(full, uid, gid)


def register(key, cmd, timeout, feedback, dest_subdir, owner):
    require_admin()
    if feedback not in FEEDBACK:
        raise RunnerError("feedback must be exit or summary")
    if not dest_subdir or os.path.isabs(dest_subdir) or ".." in dest_subdir.split("/"):
        raise RunnerError("dest-subdir must be a relative path inside the snapshot")
    pdir = project_dir(key)
    if os.path.exists(pdir):
        shutil.rmtree(pdir)
    os.makedirs(os.path.join(pdir, "tests"), mode=0o700)
    read_archive(os.path.join(pdir, "tests"))
    manifest = {"version": 1, "cmd": cmd, "timeout": int(timeout), "feedback": feedback,
                "dest_subdir": dest_subdir}
    with open(os.path.join(pdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
    uid = gid = None
    if os.geteuid() == 0:
        entry = pwd.getpwnam(owner) if owner else pwd.getpwuid(os.stat(store_root()).st_uid)
        uid, gid = entry.pw_uid, entry.pw_gid
    lock_down(pdir, uid, gid)
    return {"registered": True, "key": key}


def load_manifest(key):
    path = os.path.join(project_dir(key), "manifest.json")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def sandbox_prefix(work):
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    return [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--tmpfs", store_root(), "--bind", work, work,
            "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session",
            "--setenv", "HOME", work, "--chdir", work]


def summarize(text, redact):
    for p in redact:
        text = text.replace(p, "<LOCKED>")
    lines = [ln for ln in text.splitlines() if ln.strip()][-15:]
    return "\n".join(lines)[-1200:]


def run(key, require_sandbox):
    manifest = load_manifest(key)
    if manifest is None:
        # Drain stdin so the writer does not see a broken pipe.
        sys.stdin.buffer.read()
        return {"registered": False}
    scratch_parent = os.path.join(store_root(), ".work")
    os.makedirs(scratch_parent, mode=0o700, exist_ok=True)
    work = tempfile.mkdtemp(prefix="run-", dir=scratch_parent)
    try:
        read_archive(work)
        target = os.path.join(work, manifest.get("dest_subdir", ".locked-tests"))
        if os.path.exists(target):
            shutil.rmtree(target)
        shutil.copytree(os.path.join(project_dir(key), "tests"), target)
        argv = shlex.split(manifest["cmd"])
        prefix = sandbox_prefix(work)
        if prefix is None and require_sandbox:
            raise RunnerError("bubblewrap (bwrap) is required for hardened runs")
        try:
            proc = subprocess.run((prefix or []) + argv, cwd=work, capture_output=True, text=True,
                                  timeout=int(manifest.get("timeout", 120)),
                                  env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                       "HOME": work, "LOCKED_TESTS_PATH": target})
            code, out = proc.returncode, (proc.stdout or "") + "\n" + (proc.stderr or "")
        except subprocess.TimeoutExpired:
            code, out = 124, "locked tests timed out"
        result = {"registered": True, "passed": code == 0, "exit_code": code,
                  "sandboxed": prefix is not None}
        if manifest.get("feedback") == "summary":
            result["summary"] = summarize(out, [work, store_root()])
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    p = argparse.ArgumentParser(description="development-department hardened locked-test runner")
    sub = p.add_subparsers(dest="action", required=True)
    reg = sub.add_parser("register")
    reg.add_argument("key")
    reg.add_argument("--cmd", required=True)
    reg.add_argument("--timeout", type=int, default=120)
    reg.add_argument("--feedback", choices=FEEDBACK, default="exit")
    reg.add_argument("--dest-subdir", default=".locked-tests")
    reg.add_argument("--owner", default=None)
    r = sub.add_parser("run")
    r.add_argument("key")
    s = sub.add_parser("status")
    s.add_argument("key")
    u = sub.add_parser("unregister")
    u.add_argument("key")
    args = p.parse_args(argv)
    try:
        if args.action == "register":
            out = register(args.key, args.cmd, args.timeout, args.feedback, args.dest_subdir, args.owner)
        elif args.action == "run":
            check_key(args.key)
            out = run(args.key, require_sandbox=os.environ.get("DD_LOCKED_ALLOW_UNSANDBOXED") != "1"
                      or "SUDO_USER" in os.environ)
        elif args.action == "status":
            out = {"registered": load_manifest(args.key) is not None}
        else:
            require_admin()
            shutil.rmtree(project_dir(args.key), ignore_errors=True)
            out = {"registered": False}
    except (RunnerError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
