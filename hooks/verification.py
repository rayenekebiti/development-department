#!/usr/bin/env python3
"""Execute checks and issue machine-generated, worktree-bound evidence.

Agents run checks through ``verification.py run`` instead of merely reporting them. A finalization
record binds those checks to the exact file contents and, with ``--require-ci``, to successful
GitHub checks on the exact HEAD commit. Evidence is local execution evidence, not a security
boundary: the state directory must not be writable by an untrusted agent.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import uuid

# Settings run hooks with `python3 -I`, which leaves this directory off sys.path.
_HOOKS_DIR = os.path.dirname(os.path.abspath(__file__))
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)
import test_integrity  # noqa: E402

CHECK_KINDS = ("test", "typecheck", "lint", "build", "check")
ID = re.compile(r"^[0-9a-f]{32}$")
EVIDENCE = re.compile(r"\bEVIDENCE:\s*([0-9a-f]{32})\b")
FINALIZED = re.compile(r"\bFINALIZED:\s*([0-9a-f]{32})\b")


class VerificationError(Exception):
    pass


def evidence_dir():
    return os.path.abspath(os.path.expanduser(os.environ.get(
        "CLAUDE_TEAM_EVIDENCE_DIR", "~/.claude/hooks-state/verification")))


def record_path(record_id):
    if not ID.fullmatch(record_id or ""):
        raise VerificationError("invalid evidence id")
    return os.path.join(evidence_dir(), record_id + ".json")


def write_record(record):
    directory = evidence_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.chmod(temporary, 0o600)
            json.dump(record, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(temporary, record_path(record["id"]))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_record(record_id):
    try:
        with open(record_path(record_id), encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError) as exc:
        raise VerificationError(f"cannot read evidence {record_id}: {exc}") from exc
    if record.get("id") != record_id or record.get("version") != 1:
        raise VerificationError(f"evidence {record_id} has an invalid envelope")
    return record


def git(cwd, *args, check=True):
    return subprocess.run(
        ["git", "-C", cwd, *args], check=check, capture_output=True, text=True)


def snapshot(cwd):
    """Hash worktree files and porcelain state without following symlinks."""
    if not isinstance(cwd, str) or not cwd or "\x00" in cwd:
        raise VerificationError("verification requires a readable git worktree: invalid path")
    try:
        root = os.path.realpath(git(cwd, "rev-parse", "--show-toplevel").stdout.strip())
        head = git(root, "rev-parse", "HEAD").stdout.strip()
        listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout
        status = git(root, "status", "--porcelain=v1", "--untracked-files=all").stdout
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise VerificationError(f"verification requires a readable git worktree: {detail.strip()}") from exc

    digest = hashlib.sha256()
    for relative in sorted(p for p in listed.split("\0") if p):
        path = os.path.join(root, relative)
        digest.update(relative.encode("utf-8", "surrogateescape") + b"\0")
        try:
            if os.path.islink(path):
                digest.update(b"symlink\0" + os.readlink(path).encode("utf-8", "surrogateescape"))
            elif os.path.isfile(path):
                mode = stat.S_IMODE(os.stat(path, follow_symlinks=False).st_mode)
                digest.update(f"file\0{mode:04o}\0".encode("ascii"))
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        digest.update(chunk)
            elif os.path.isdir(path):  # A gitlink (submodule) is listed as one path.
                submodule = git(path, "rev-parse", "HEAD", check=False).stdout.strip()
                dirty = git(path, "status", "--porcelain=v1", "--untracked-files=all", check=False)
                if dirty.returncode != 0 or dirty.stdout.strip():
                    raise VerificationError(
                        f"cannot fingerprint dirty or unreadable submodule {relative}; clean it first")
                digest.update(b"gitlink\0" + submodule.encode("ascii", "replace"))
            else:
                digest.update(b"unreadable\0")
        except OSError as exc:
            raise VerificationError(f"cannot fingerprint {relative}: {exc}") from exc
        digest.update(b"\0")
    return {"root": root, "head": head, "tree_hash": digest.hexdigest(), "clean": not status.strip()}


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def format_integrity_error(diff_report):
    blocking = diff_report.get("blocking_findings") or []
    lines = []
    for item in blocking:
        file_path = item.get("file") or ""
        line_no = item.get("line", 0)
        rule = item.get("rule") or "test_integrity"
        message = item.get("message") or ""
        if file_path:
            lines.append(f"{file_path}:{line_no}: [{rule}] {message}")
        else:
            lines.append(f"[{rule}] {message}")
    if not lines:
        lines.append(str(diff_report.get("error") or "unknown test integrity failure"))
    return "test integrity check failed:\n" + "\n".join(lines)


def run_check(kind, command, cwd):
    if not command:
        raise VerificationError("run requires a command after --")
    before = snapshot(cwd)
    if kind == "test":
        cmd_check = test_integrity.validate_test_command(command, before["root"])
        if not cmd_check.get("ok"):
            raise VerificationError(cmd_check.get("reason") or "test command rejected")
    started = time.monotonic()
    started_at = utc_now()
    try:
        result = subprocess.run(
            command, cwd=before["root"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", check=False)
        exit_code = result.returncode
        raw_output = result.stdout or ""
    except OSError as exc:
        exit_code = 127
        raw_output = f"{type(exc).__name__}: {exc}\n"
    output = raw_output
    # Preserve the real output for the operator, while retaining only a bounded tail on disk.
    sys.stdout.write(output)
    sys.stdout.flush()
    after = snapshot(before["root"])
    command_exit_code = exit_code
    changed = before["head"] != after["head"] or before["tree_hash"] != after["tree_hash"]
    if changed:
        notice = ("\nverification: HEAD or worktree files changed during the command; "
                  "this result does not describe one immutable tree and is rejected.\n")
        output += notice
        sys.stdout.write(notice)
        if exit_code == 0:
            exit_code = 2
    record = {
        "version": 1,
        "record_type": "check",
        "id": uuid.uuid4().hex,
        "kind": kind,
        "command": shlex.join(command),
        "cwd": before["root"],
        "started_at": started_at,
        "finished_at": utc_now(),
        "duration_ms": round((time.monotonic() - started) * 1000),
        "command_exit_code": command_exit_code,
        "exit_code": exit_code,
        "worktree_changed": changed,
        "output_tail": output[-4000:],
        **after,
    }
    if kind == "test":
        record["test_summary"] = test_integrity.parse_test_output(command, raw_output, before["root"])
    write_record(record)
    print(f"EVIDENCE: {record['id']} (exit {exit_code}; tree {after['tree_hash'][:12]})")
    return record


def github_ci(root, head):
    """Read every page of GitHub check runs and statuses for one immutable commit."""
    def api(endpoint):
        result = subprocess.run(
            ["gh", "api", endpoint], cwd=root, check=True, capture_output=True, text=True)
        return json.loads(result.stdout)

    try:
        # An explicit repository avoids `gh repo view` re-running git discovery. That discovery can
        # fail for confined gh builds even though this process already has a readable worktree.
        remote = git(root, "remote", "get-url", "origin").stdout.strip()
        match = re.search(r"github\.com[:/]([^/]+)/([^/]+)/?$", remote)
        if not match:
            raise ValueError(f"origin is not a GitHub repository: {remote}")
        name = match.group(2)
        if name.endswith(".git"):
            name = name[:-4]
        repo = f"{match.group(1)}/{name}"
        runs = []
        page = 1
        while True:
            payload = api(f"repos/{repo}/commits/{head}/check-runs?per_page=100&page={page}")
            batch = payload.get("check_runs", [])
            runs.extend(batch)
            total = int(payload.get("total_count", len(runs)))
            if not batch or len(runs) >= total:
                break
            page += 1
            if page > 1000:
                raise ValueError("check-run pagination did not terminate")
        statuses = []
        combined = {}
        page = 1
        while True:
            payload = api(f"repos/{repo}/commits/{head}/status?per_page=100&page={page}")
            if page == 1:
                combined = payload
            batch = payload.get("statuses", [])
            statuses.extend(batch)
            if len(batch) < 100:
                break
            page += 1
            if page > 1000:
                raise ValueError("commit-status pagination did not terminate")
        combined["statuses"] = statuses
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise VerificationError(f"cannot read GitHub checks for {head}: {detail.strip()}") from exc

    pending = [r.get("name", "unnamed") for r in runs if r.get("status") != "completed"]
    rejected = [r.get("name", "unnamed") for r in runs
                if r.get("status") == "completed" and r.get("conclusion") not in
                {"success", "neutral", "skipped"}]
    statuses = combined.get("statuses", [])
    if pending:
        raise VerificationError("GitHub checks are still pending: " + ", ".join(pending))
    if rejected:
        raise VerificationError("GitHub checks did not pass: " + ", ".join(rejected))
    if statuses and combined.get("state") != "success":
        raise VerificationError(f"combined commit status is {combined.get('state')}, not success")
    successful_runs = [r for r in runs if r.get("conclusion") == "success"]
    successful_statuses = [s for s in statuses if s.get("state") == "success"]
    if not successful_runs and not successful_statuses:
        raise VerificationError(f"no successful GitHub checks or commit statuses exist for {head}")
    return {
        "repository": repo,
        "sha": head,
        "verified_at": utc_now(),
        "check_runs": [{"name": r.get("name"), "conclusion": r.get("conclusion"),
                        "url": r.get("html_url")} for r in runs],
        "combined_status": combined.get("state") if statuses else None,
    }


def validate_checks(ids, current, required_head=None, require_full_suite=False):
    if not ids:
        raise VerificationError("no EVIDENCE ids were supplied")
    has_tests = test_integrity.has_test_files(current["root"])
    records = []
    has_passing_test = False
    for record_id in ids:
        record = load_record(record_id)
        if record.get("record_type") != "check":
            raise VerificationError(f"{record_id} is not a check record")
        if record.get("worktree_changed"):
            raise VerificationError(f"{record_id} changed the worktree while the check ran")
        if record.get("exit_code") != 0:
            raise VerificationError(f"{record_id} recorded exit code {record.get('exit_code')}")
        if record.get("root") != current["root"]:
            raise VerificationError(f"{record_id} belongs to a different worktree")
        if record.get("tree_hash") != current["tree_hash"]:
            raise VerificationError(f"{record_id} is stale: files changed after that check")
        if required_head and record.get("head") != required_head:
            raise VerificationError(f"{record_id} ran on {record.get('head')}, not final HEAD {required_head}")
        if record.get("kind") == "test":
            if has_tests:
                summary = record.get("test_summary")
                if not isinstance(summary, dict):
                    raise VerificationError(
                        f"{record_id} is missing test_summary for a repository with test files"
                    )
                if summary.get("empty_run"):
                    reason = summary.get("reason") or "no tests ran"
                    raise VerificationError(f"{record_id} failed test integrity check: {reason}")
                skipped = int(summary.get("skipped") or 0)
                xfailed = int(summary.get("xfailed") or 0)
                filtered = int(summary.get("filtered") or 0)
                if skipped > 0 or xfailed > 0:
                    raise VerificationError(
                        f"{record_id} had {skipped} skipped and {xfailed} xfailed test(s)"
                    )
                if filtered > 0:
                    raise VerificationError(
                        f"{record_id} deselected or filtered {filtered} test(s)"
                    )
                if require_full_suite and summary.get("scoped"):
                    raise VerificationError(
                        f"{record_id} is a scoped/subset test run; full-suite test run is required"
                    )
                if summary.get("ok") is False:
                    reason = summary.get("reason") or "test integrity check failed"
                    raise VerificationError(f"{record_id} failed test integrity check: {reason}")
            has_passing_test = True
        records.append(record)
    if require_full_suite and has_tests and not has_passing_test:
        raise VerificationError(
            "Finalization requires at least one passing '--kind test' check for a repository with test files"
        )
    return records


def finalize(ids, cwd, require_ci, base_sha=None):
    current = snapshot(cwd)
    if require_ci:
        if not current["clean"]:
            raise VerificationError("CI acceptance requires a clean worktree; commit or remove all changes")
        checks = validate_checks(ids, current, required_head=current["head"], require_full_suite=True)
        ci = github_ci(current["root"], current["head"])
    else:
        checks = validate_checks(ids, current, require_full_suite=True)
        ci = None
    if base_sha is not None:
        try:
            baseline_default = test_integrity.resolve_base_sha(current["root"], explicit_base=None)
            resolved_explicit = test_integrity.resolve_base_sha(current["root"], explicit_base=base_sha)
        except test_integrity.TestIntegrityError as exc:
            raise VerificationError(str(exc)) from exc
        if resolved_explicit != baseline_default:
            is_ancestor = git(
                current["root"],
                "merge-base",
                "--is-ancestor",
                resolved_explicit,
                baseline_default,
                check=False,
            )
            if is_ancestor.returncode != 0:
                raise VerificationError(
                    f"--base {resolved_explicit[:12]} skips commits since baseline "
                    f"{baseline_default[:12]} or is not an ancestor"
                )
    diff_report = test_integrity.check_diff(current["root"], base_sha=base_sha)
    if not diff_report.get("ok"):
        raise VerificationError(format_integrity_error(diff_report))
    active_ovs = diff_report.get("active_overrides") or []
    overridden = diff_report.get("overridden_findings") or []
    ti_payload = {
        "base_sha": diff_report.get("base_sha"),
        "ok": bool(diff_report.get("ok")),
        "active_overrides": [ov.get("id") for ov in active_ovs if ov.get("id")],
        "overridden_count": len(overridden),
    }
    record = {
        "version": 1,
        "record_type": "final",
        "id": uuid.uuid4().hex,
        "created_at": utc_now(),
        "evidence": [r["id"] for r in checks],
        "ci_required": require_ci,
        "ci": ci,
        **({"test_integrity": ti_payload} if ti_payload is not None else {}),
        **current,
    }
    write_record(record)
    print(f"FINALIZED: {record['id']}")
    print(f"Commit: {current['head']}")
    print(f"Tree: {current['tree_hash']}")
    print("CI: " + (f"{len(ci['check_runs'])} check run(s) on {ci['sha']}" if ci else "not required"))
    if active_ovs or overridden:
        print(
            f"Test integrity: ok ({len(active_ovs)} active override(s), "
            f"{len(overridden)} overridden finding(s))"
        )
    return record


def validate_final_message(message, cwd, require_ci=False):
    ids = FINALIZED.findall(message or "")
    if len(ids) != 1:
        raise VerificationError("VERIFIED requires exactly one FINALIZED id produced by verification.py finalize")
    record = load_record(ids[0])
    if record.get("record_type") != "final":
        raise VerificationError(f"{ids[0]} is not a finalization record")
    current = snapshot(cwd)
    if record.get("root") != current["root"] or record.get("tree_hash") != current["tree_hash"]:
        raise VerificationError("finalization is stale or belongs to another worktree")
    validate_checks(record.get("evidence", []), current,
                    required_head=current["head"] if require_ci else None,
                    require_full_suite=True)
    if require_ci:
        ci = record.get("ci") or {}
        if not record.get("ci_required") or not ci:
            raise VerificationError("TEAM_REQUIRE_CI=1 requires finalization with --require-ci")
        if not current["clean"] or record.get("head") != current["head"] or ci.get("sha") != current["head"]:
            raise VerificationError("CI evidence is not bound to clean, current HEAD")
    ti_summary = record.get("test_integrity")
    base_sha = ti_summary.get("base_sha") if isinstance(ti_summary, dict) else None
    diff_report = test_integrity.check_diff(current["root"], base_sha=base_sha)
    if not diff_report.get("ok"):
        raise VerificationError(format_integrity_error(diff_report))
    return record


def parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = p.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="execute one command and record its real exit code", allow_abbrev=False)
    run.add_argument("--kind", choices=CHECK_KINDS, default="check")
    run.add_argument("--cwd", default=os.getcwd())
    run.add_argument("command", nargs=argparse.REMAINDER)
    final = sub.add_parser("finalize", help="validate evidence and optionally require GitHub CI", allow_abbrev=False)
    final.add_argument("--evidence", action="append", required=True, metavar="ID")
    final.add_argument("--cwd", default=os.getcwd())
    final.add_argument("--require-ci", action="store_true")
    final.add_argument("--base", default=None, help="base commit SHA/ref for test-integrity diff")
    show = sub.add_parser("show", help="print one record without changing it", allow_abbrev=False)
    show.add_argument("id")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.action == "run":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            record = run_check(args.kind, command, args.cwd)
            return record["exit_code"]
        if args.action == "finalize":
            finalize(args.evidence, args.cwd, args.require_ci, base_sha=args.base)
            return 0
        print(json.dumps(load_record(args.id), indent=2, sort_keys=True))
        return 0
    except VerificationError as exc:
        print(f"verification: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
