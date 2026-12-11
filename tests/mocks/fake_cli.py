from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any


def _validate_shim_name(name: str) -> None:
    if (
        not name
        or name in {".", "..", ".call-logs", ".shim-bodies"}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ValueError(f"Invalid shim name: {name!r}")


class FakeBinDir:
    """Temporary PATH directory of executable CLI shims with automatic call logging."""

    def __init__(self, shims: dict[str, str]) -> None:
        for name in shims:
            _validate_shim_name(name)

        self._root = Path(tempfile.mkdtemp(prefix="dd-fake-bin-"))
        self._logs_dir = self._root / ".call-logs"
        self._bodies_dir = self._root / ".shim-bodies"
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        self._bodies_dir.mkdir(parents=True, exist_ok=True)

        shebang = (
            f"#!{sys.executable}\n"
            if sys.executable and " " not in sys.executable
            else "#!/usr/bin/env python3\n"
        )

        for name, body in shims.items():
            body_path = self._bodies_dir / name
            body_content = body if body.startswith("#!") else f"#!/bin/sh\n{body}\n"
            body_path.write_text(body_content, encoding="utf-8")
            body_path.chmod(0o755)

            log_path = self._logs_dir / f"{name}.jsonl"
            wrapper_path = self._root / name
            wrapper_script = (
                f"{shebang}"
                "import json, os, sys\n"
                f"log_path = {str(log_path)!r}\n"
                f"body_path = {str(body_path)!r}\n"
                'with open(log_path, "a", encoding="utf-8") as fh:\n'
                '    fh.write(json.dumps(sys.argv[1:]) + "\\n")\n'
                "os.execv(body_path, [body_path, *sys.argv[1:]])\n"
            )
            wrapper_path.write_text(wrapper_script, encoding="utf-8")
            wrapper_path.chmod(0o755)

    @property
    def path(self) -> Path:
        return self._root

    def env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        merged = dict(os.environ if base_env is None else base_env)
        existing_path = merged.get("PATH", "")
        merged["PATH"] = (
            f"{self._root}{os.pathsep}{existing_path}"
            if existing_path
            else str(self._root)
        )
        return merged

    def calls(self, name: str) -> list[list[str]]:
        _validate_shim_name(name)
        log_path = self._logs_dir / f"{name}.jsonl"
        if not log_path.exists():
            return []
        records: list[list[str]] = []
        with log_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    records.append(json.loads(stripped))
        return records

    def cleanup(self) -> None:
        if self._root.exists():
            shutil.rmtree(self._root, ignore_errors=True)

    def __enter__(self) -> FakeBinDir:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()
