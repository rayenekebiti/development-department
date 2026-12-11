from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

_GIT_ENV_STRIP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def _sanitized_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _GIT_ENV_STRIP:
        env.pop(key, None)
    return env


class TempGitRepo:
    """Isolated temporary Git repository with worktree support and clean teardown."""

    def __init__(
        self, files: dict[str, str] | None = None, branch: str = "main"
    ) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="dd-git-sandbox-"))
        self._repo_path = self._root / "repo"
        self._worktrees_dir = self._root / "worktrees"
        self._worktrees: list[Path] = []
        self._repo_path.mkdir(parents=True, exist_ok=True)

        self.git("init", "-b", branch)
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")

        if files:
            for relpath, content in files.items():
                self.write(relpath, content)
            self.commit_all("Initial commit")
        else:
            self.git("commit", "--allow-empty", "-m", "Initial commit")

    @property
    def path(self) -> Path:
        return self._repo_path

    def git(
        self,
        *args: str,
        check: bool = True,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd if cwd is not None else self._repo_path),
            env=_sanitized_git_env(),
            capture_output=True,
            text=True,
            check=check,
        )

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").stdout.strip()

    def write(self, relpath: str, content: str) -> Path:
        base = self._repo_path.resolve()
        target = (base / relpath).resolve()
        try:
            target.relative_to(base)
        except ValueError as exc:
            raise ValueError(
                f"Path escapes temporary git repository: {relpath!r}"
            ) from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return self._repo_path / target.relative_to(base)

    def commit_all(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-m", message)
        return self.head()

    def add_worktree(self, name: str, branch: str | None = None) -> Path:
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            raise ValueError(f"Invalid worktree name: {name!r}")
        self._worktrees_dir.mkdir(parents=True, exist_ok=True)
        wt_path = self._worktrees_dir / name

        if branch is not None:
            ref_check = self.git(
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
                check=False,
            )
            if ref_check.returncode == 0:
                self.git("worktree", "add", str(wt_path), branch)
            else:
                self.git("worktree", "add", "-b", branch, str(wt_path))
        else:
            self.git("worktree", "add", "--detach", str(wt_path))

        self._worktrees.append(wt_path)
        return wt_path

    def cleanup(self) -> None:
        if not self._root.exists():
            return
        if self._repo_path.exists():
            for wt_path in reversed(self._worktrees):
                if wt_path.exists():
                    self.git(
                        "worktree",
                        "remove",
                        "--force",
                        str(wt_path),
                        check=False,
                    )
            self.git("worktree", "prune", check=False)
        self._worktrees.clear()
        shutil.rmtree(self._root, ignore_errors=True)

    def __enter__(self) -> TempGitRepo:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()
