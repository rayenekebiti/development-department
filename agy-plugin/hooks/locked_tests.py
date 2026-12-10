#!/usr/bin/env python3
"""Locked acceptance tests: register, guard, and run tests the agents cannot see.

Two modes, usable together:

standard  Tests live in ~/.config/development-department/locked-tests/<key>/ (0700),
          readable by your OS user. Agents are kept out by layered guards: an
          Antigravity permission deny rule, the agy_locked_test_guard PreToolUse hook,
          and (when the terminal sandbox is on) the sandbox hiding ~/.config. A
          content hash recorded at registration makes later edits fail closed.
          This stops an agent's normal tool use; it is not an OS boundary.

hardened  Tests live in /var/lib/dd-locked/<key>/, owned by a dedicated runner user
          (0700). Your OS user can only invoke `dd-locked-runner run` through a
          sudoers rule; the runner reports pass/fail. Agents cannot read or modify
          the tests at all. Set up with `locked_tests.py setup-hardened`.

Runs always use a clean `git archive HEAD` snapshot and, when bubblewrap works,
no network, a private /tmp, and a read-only filesystem outside the scratch dir.
"""
import argparse
import grp
import hashlib
import io
import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_hook_io  # noqa: E402

sys.path.insert(0, agy_hook_io.repo_hooks_dir())
import verification  # noqa: E402

RUNNER_CONFIG_DEFAULT = "/etc/development-department/locked-runner.json"
RUNNER_INSTALL_PATH = "/usr/local/libexec/dd-locked-runner"
RUNNER_STORE = "/var/lib/dd-locked"


class LockedTestError(Exception):
    pass


# ---------------------------------------------------------------- locations

def locked_root():
    return os.path.abspath(os.path.expanduser(os.environ.get(
        "AGY_LOCKED_TESTS_DIR", "~/.config/development-department/locked-tests")))


def runner_config_path():
    return os.environ.get("DD_LOCKED_RUNNER_CONFIG", RUNNER_CONFIG_DEFAULT)


def repo_identity(path):
    """(worktree root, shared git dir). All worktrees of one repository share the git dir."""
    try:
        top = verification.git(path, "rev-parse", "--show-toplevel").stdout.strip()
        common = verification.git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise LockedTestError(f"not a git repository: {path}") from exc
    return os.path.realpath(top), os.path.realpath(common)


def project_key(path):
    _, common = repo_identity(path)
    return hashlib.sha256(common.encode("utf-8")).hexdigest()[:16]


def standard_dir(key):
    return os.path.join(locked_root(), key)


def all_registered_paths():
    """Every path the PreToolUse guard must protect."""
    paths = [locked_root(), RUNNER_STORE]
    root = locked_root()
    try:
        for entry in os.listdir(root):
            mpath = os.path.join(root, entry, "manifest.json")
            if os.path.isfile(mpath):
                try:
                    with open(mpath, encoding="utf-8") as f:
                        tests_dir = json.load(f).get("tests_dir")
                    if tests_dir:
                        paths.append(os.path.abspath(tests_dir))
                except (OSError, ValueError):
                    pass
    except OSError:
        pass
    return paths


# ---------------------------------------------------------------- helpers

def tree_hash(path):
    digest = hashlib.sha256()
    for walk_root, dirs, files in os.walk(path):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(walk_root, name)
            digest.update(os.path.relpath(full, path).encode("utf-8", "surrogateescape") + b"\0")
            with open(full, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    digest.update(chunk)
    return digest.hexdigest()


def lock_down(path):
    for walk_root, dirs, files in os.walk(path):
        os.chmod(walk_root, 0o700)
        for d in dirs:
            os.chmod(os.path.join(walk_root, d), 0o700)
        for f in files:
            os.chmod(os.path.join(walk_root, f), 0o600)


def tar_dir(path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.add(path, arcname=".")
    return buf.getvalue()


def head_archive(repo_root):
    proc = subprocess.run(["git", "-C", repo_root, "archive", "--format=tar", "HEAD"], capture_output=True)
    if proc.returncode != 0:
        raise LockedTestError("git archive HEAD failed: " + proc.stderr.decode("utf-8", "replace").strip())
    return proc.stdout


def sanitize_output(text, paths_to_redact):
    out = text or ""
    for p in paths_to_redact:
        if p:
            out = out.replace(p, "<LOCKED_TESTS>")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    return "\n".join(lines[-15:])[-1200:]


def bwrap_works():
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    try:
        ok = subprocess.run([bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-net", "true"],
                            capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    return bwrap if ok else None


def sandbox_prefix(work, hide):
    bwrap = bwrap_works()
    if not bwrap:
        return None
    argv = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for path in hide:
        if os.path.isdir(path):
            argv += ["--tmpfs", path]
    return argv + ["--bind", work, work, "--unshare-net", "--unshare-pid", "--die-with-parent",
                   "--new-session", "--chdir", work]


# ---------------------------------------------------------------- hardened client

def runner_config():
    path = runner_config_path()
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as exc:
        raise LockedTestError(f"cannot read hardened runner config {path}: {exc}") from exc
    if not cfg.get("runner"):
        raise LockedTestError(f"hardened runner config {path} has no runner path")
    return cfg


def runner_argv(cfg, *args, admin=False):
    user = cfg.get("user")
    if not user:  # direct invocation; used by tests and single-user setups
        return [cfg["runner"], *args]
    if admin:
        return ["sudo", cfg["runner"], *args]
    return ["sudo", "-n", "-u", user, cfg["runner"], *args]


def hardened_run(cfg, key, archive, timeout):
    proc = subprocess.run(runner_argv(cfg, "run", key), input=archive, capture_output=True,
                          timeout=timeout + 60)
    try:
        out = json.loads(proc.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise LockedTestError("hardened runner gave no result (is the sudoers rule installed?): "
                              + proc.stderr.decode("utf-8", "replace").strip()[-300:])
    if "error" in out:
        raise LockedTestError(f"hardened runner: {out['error']}")
    return out


# ---------------------------------------------------------------- registration

def init_standard(project, tests_src, cmd, timeout, dest_subdir, feedback):
    key = project_key(project)
    src = os.path.abspath(os.path.expanduser(tests_src))
    if not os.path.isdir(src):
        raise LockedTestError(f"tests source directory does not exist: {src}")
    store = standard_dir(key)
    os.makedirs(locked_root(), mode=0o700, exist_ok=True)
    os.chmod(locked_root(), 0o700)
    if os.path.exists(store):
        shutil.rmtree(store)
    os.makedirs(store, mode=0o700)
    tests = os.path.join(store, "tests")
    shutil.copytree(src, tests)
    lock_down(store)
    top, common = repo_identity(project)
    manifest = {"version": 2, "mode": "standard", "repo_root": top, "git_common_dir": common,
                "tests_dir": tests, "tests_sha256": tree_hash(tests), "cmd": cmd,
                "timeout": int(timeout), "dest_subdir": dest_subdir, "feedback": feedback}
    mpath = os.path.join(store, "manifest.json")
    with open(mpath, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
        f.write("\n")
    os.chmod(mpath, 0o600)
    return {"initialized": True, "mode": "standard", "key": key}


def init_hardened(project, tests_src, cmd, timeout, dest_subdir, feedback):
    cfg = runner_config()
    if cfg is None:
        raise LockedTestError("hardened runner is not set up; run `locked_tests.py setup-hardened` first")
    key = project_key(project)
    src = os.path.abspath(os.path.expanduser(tests_src))
    if not os.path.isdir(src):
        raise LockedTestError(f"tests source directory does not exist: {src}")
    args = ["register", key, "--cmd", cmd, "--timeout", str(timeout), "--feedback", feedback,
            "--dest-subdir", dest_subdir]
    if cfg.get("user"):
        args += ["--owner", cfg["user"]]
    # Registration crosses the privilege boundary as an admin, so sudo may prompt for your password.
    proc = subprocess.run(runner_argv(cfg, *args, admin=True), input=tar_dir(src), capture_output=True)
    if proc.returncode != 0:
        raise LockedTestError("registration failed: " + (proc.stdout + proc.stderr).decode("utf-8", "replace")[-400:])
    return {"initialized": True, "mode": "hardened", "key": key,
            "note": "You can now delete the source copy of the tests from this account."}


def load_standard_manifest(key):
    mpath = os.path.join(standard_dir(key), "manifest.json")
    if not os.path.isfile(mpath):
        return None
    try:
        with open(mpath, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise LockedTestError(f"cannot read locked-test manifest: {exc}") from exc
    if not isinstance(data, dict) or not data.get("cmd") or not data.get("tests_dir"):
        raise LockedTestError("locked-test manifest is missing required fields (cmd, tests_dir)")
    return data


# ---------------------------------------------------------------- running

def run_standard(manifest, repo_root, archive):
    tests_dir = manifest["tests_dir"]
    if not os.path.isdir(tests_dir):
        raise LockedTestError("configured locked tests directory is missing")
    expected = manifest.get("tests_sha256")
    if expected and tree_hash(tests_dir) != expected:
        raise LockedTestError("locked tests changed since registration; re-register them with `locked_tests.py init`")
    argv = shlex.split(manifest["cmd"])
    timeout = int(manifest.get("timeout", 120))
    with tempfile.TemporaryDirectory(prefix="agy-locked-run-") as work:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            tar.extractall(work, filter="data")
        target = os.path.join(work, manifest.get("dest_subdir", ".locked-tests"))
        if os.path.exists(target):
            shutil.rmtree(target)
        shutil.copytree(tests_dir, target)
        prefix = sandbox_prefix(work, hide=[locked_root(), os.path.expanduser("~/.ssh")])
        try:
            proc = subprocess.run((prefix or []) + argv, cwd=work, capture_output=True, text=True,
                                  timeout=timeout, env={**os.environ, "LOCKED_TESTS_PATH": target})
            code, out = proc.returncode, (proc.stdout or "") + "\n" + (proc.stderr or "")
        except subprocess.TimeoutExpired:
            code, out = 124, "locked tests timed out"
        result = {"passed": code == 0, "exit_code": code, "sandboxed": prefix is not None}
        if manifest.get("feedback", "summary") == "summary":
            result["summary"] = sanitize_output(out, [tests_dir, target, work, locked_root()])
        return result


def run_locked_tests(cwd, require_clean=True):
    """Run every locked suite registered for this repository against clean HEAD."""
    repo_root, _ = repo_identity(cwd)
    key = project_key(cwd)
    cfg = runner_config()
    manifest = load_standard_manifest(key)
    if cfg is None and manifest is None:
        return {"configured": False, "passed": True, "repo_root": repo_root}

    current = verification.snapshot(repo_root)
    if require_clean and not current["clean"]:
        raise LockedTestError("locked tests require a clean worktree; commit or remove uncommitted changes first")
    archive = head_archive(repo_root)

    suites = {}
    if manifest is not None:
        suites["standard"] = run_standard(manifest, repo_root, archive)
    if cfg is not None:
        res = hardened_run(cfg, key, archive, timeout=int(cfg.get("timeout", 600)))
        if res.get("registered"):
            suites["hardened"] = res
    if not suites:
        return {"configured": False, "passed": True, "repo_root": repo_root}

    passed = all(s.get("passed") for s in suites.values())
    attestation = {
        "version": 1, "record_type": "locked_tests", "id": os.urandom(16).hex(),
        "root": current["root"], "head": current["head"], "tree_hash": current["tree_hash"],
        "passed": passed, "suites": {k: {"passed": v.get("passed"), "exit_code": v.get("exit_code")}
                                     for k, v in suites.items()},
    }
    verification.write_record(attestation)
    summary = "\n".join(f"[{name}] exit {s.get('exit_code')}" + (f"\n{s['summary']}" if s.get("summary") else "")
                        for name, s in suites.items() if not s.get("passed"))
    return {"configured": True, "passed": passed, "head": current["head"],
            "attestation_id": attestation["id"], "suites": list(suites), "summary": summary}


# ---------------------------------------------------------------- setup help

def setup_hardened_text(runner_user, agent_user):
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dd_locked_runner.py")
    lines = [
        "# Run these as root (review each line first). They create the runner user and the",
        "# root-owned runner, and let your account invoke only `dd-locked-runner run`.",
        f"sudo useradd --system --home-dir {RUNNER_STORE} --shell /usr/sbin/nologin {runner_user}",
        f"sudo install -d -o {runner_user} -g {runner_user} -m 0700 {RUNNER_STORE}",
        f"sudo install -o root -g root -m 0755 {shlex.quote(src)} {RUNNER_INSTALL_PATH}",
        "sudo install -d -o root -g root -m 0755 /etc/development-department",
        f"echo '{{\"runner\": \"{RUNNER_INSTALL_PATH}\", \"user\": \"{runner_user}\"}}' | "
        f"sudo tee {RUNNER_CONFIG_DEFAULT} >/dev/null",
        f"sudo chmod 0644 {RUNNER_CONFIG_DEFAULT}",
        f"echo '{agent_user} ALL=({runner_user}) NOPASSWD: {RUNNER_INSTALL_PATH} run *' | "
        "sudo tee /etc/sudoers.d/dd-locked-runner >/dev/null",
        "sudo chmod 0440 /etc/sudoers.d/dd-locked-runner && sudo visudo -cf /etc/sudoers.d/dd-locked-runner",
    ]
    warnings = []
    groups = {g.gr_name for g in grp.getgrall() if agent_user in g.gr_mem}
    try:
        groups.add(grp.getgrgid(pwd.getpwnam(agent_user).pw_gid).gr_name)
    except KeyError:
        pass
    if "docker" in groups:
        warnings.append(
            f"WARNING: {agent_user} is in the 'docker' group. Anything running as {agent_user} can start a "
            "container that mounts the whole disk and read the runner's files, so hardened mode is NOT a "
            f"real boundary until you run: sudo gpasswd -d {agent_user} docker (then log out and back in), "
            "or run agy as a separate user that is not in the docker group.")
    if {"sudo", "wheel", "admin"} & groups:
        warnings.append(
            f"NOTE: {agent_user} can use sudo with a password. Keep sudo password-protected (no NOPASSWD: ALL) "
            "and add `command(sudo)` to the Antigravity deny list so agents never prompt you for it.")
    return "\n".join(lines + ([""] + warnings if warnings else []))


# ---------------------------------------------------------------- CLI

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="action", required=True)

    init_p = sub.add_parser("init", help="register locked tests for a repository")
    init_p.add_argument("--project", required=True)
    init_p.add_argument("--tests-dir", required=True)
    init_p.add_argument("--cmd", required=True)
    init_p.add_argument("--mode", choices=("standard", "hardened"), default="standard")
    init_p.add_argument("--timeout", type=int, default=120)
    init_p.add_argument("--dest-subdir", default=".locked-tests")
    init_p.add_argument("--feedback", choices=("summary", "exit"), default=None,
                        help="summary = last lines of sanitized output; exit = pass/fail only "
                             "(default: summary for standard, exit for hardened)")

    sub.add_parser("setup-hardened", help="print the root commands that set up hardened mode") \
        .add_argument("--runner-user", default="ddlocked")

    status_p = sub.add_parser("status", help="show which locked suites are configured")
    status_p.add_argument("--project", default=".")

    for name in ("run", "accept"):
        rp = sub.add_parser(name, help="run locked tests against clean HEAD"
                            if name == "run" else "final acceptance check for a human or CI")
        rp.add_argument("--cwd", "--project", dest="cwd", default=".")
        rp.add_argument("--allow-dirty", action="store_true")

    args = p.parse_args(argv)
    try:
        if args.action == "init":
            feedback = args.feedback or ("exit" if args.mode == "hardened" else "summary")
            fn = init_hardened if args.mode == "hardened" else init_standard
            print(json.dumps(fn(args.project, args.tests_dir, args.cmd, args.timeout, args.dest_subdir, feedback)))
            return 0
        if args.action == "setup-hardened":
            print(setup_hardened_text(args.runner_user, pwd.getpwuid(os.getuid()).pw_name))
            return 0
        if args.action == "status":
            key = project_key(args.project)
            cfg = runner_config()
            hardened = None
            if cfg is not None:
                proc = subprocess.run(runner_argv(cfg, "status", key), capture_output=True, text=True)
                try:
                    hardened = json.loads(proc.stdout.strip().splitlines()[-1]).get("registered")
                except (ValueError, IndexError):
                    hardened = "unknown (sudoers rule allows only `run`)"
            print(json.dumps({"key": key, "standard": load_standard_manifest(key) is not None,
                              "hardened_runner": cfg is not None, "hardened_registered": hardened,
                              "bwrap": bwrap_works() is not None}))
            return 0
        res = run_locked_tests(args.cwd, require_clean=not args.allow_dirty)
        print(json.dumps(res))
        return 0 if res["passed"] else 1
    except (LockedTestError, verification.VerificationError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"configured": True, "passed": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
