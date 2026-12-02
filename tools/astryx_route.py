#!/usr/bin/env python3
"""Route frontend work to Astryx only when the project or user opts in.

Reads the nearest package.json and prints a JSON routing decision. This is a
conservative package-spec check, not a semver resolver: an existing Astryx
project always keeps its own setup, while a new adoption must explicitly show
that its React dependency supports React 19 or later.
"""
import argparse
import json
import re
from pathlib import Path

CORE = "@astryxdesign/core"


def dependencies(manifest):
    """Return direct dependencies, letting nearer sections fill missing names."""
    found = {}
    for section in ("peerDependencies", "devDependencies", "dependencies"):
        values = manifest.get(section, {})
        if isinstance(values, dict):
            found.update({k: v for k, v in values.items() if isinstance(k, str) and isinstance(v, str)})
    return found


def react_supports_19(spec):
    """Recognize common React ranges that can select React 19 or newer."""
    if not spec:
        return False
    value = spec.strip().lower()
    if value.startswith("npm:") and "@" in value[4:]:
        value = value.rsplit("@", 1)[1]
    indirect = False
    for prefix in ("workspace:", "catalog:"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            indirect = True
    if value in ("*", "latest", "next", "canary"):
        return not indirect

    for alternative in re.split(r"\s*\|\|\s*", value):
        upper = re.search(r"<\s*(\d+)(?:\.\d+){0,2}", alternative)
        if upper and int(upper.group(1)) <= 19:
            continue
        # A named 19+ major accepts it when no upper bound excludes it.
        named = re.search(r"(?<![\d.])(19|[2-9]\d)(?=[.\sxX*]|$)", alternative)
        if named:
            return True
        lower = re.search(r">=?\s*(\d+)(?:\.\d+){0,2}", alternative)
        if lower and int(lower.group(1)) <= 19 and (not upper or int(upper.group(1)) > 19):
            return True
        if not lower and upper and int(upper.group(1)) > 19:
            return True
    return False


def decision(route, use_astryx, reason, react=None):
    return {
        "route": route,
        "use_astryx": use_astryx,
        "react": react,
        "react_19_supported": react_supports_19(react),
        "reason": reason,
    }


def route_project(project, requested=False):
    manifest_path = Path(project).resolve() / "package.json"
    if not manifest_path.is_file():
        if requested:
            return decision("blocked", False, "Astryx requires a project with React 19 or later; no package.json found.")
        return decision("preserve", False, "No package.json found; preserve the project's existing UI stack.")

    try:
        manifest = json.loads(manifest_path.read_text())
        if not isinstance(manifest, dict):
            raise ValueError("package.json must contain an object")
    except (OSError, ValueError) as exc:
        route = "blocked" if requested else "preserve"
        return decision(route, False, f"Cannot read {manifest_path}: {exc}; do not add Astryx.")

    deps = dependencies(manifest)
    react = deps.get("react")
    if CORE in deps:
        return decision("existing", True, "The project already depends on @astryxdesign/core; follow its Astryx setup.", react)
    if requested:
        if react_supports_19(react):
            return decision("requested", True, "Astryx was requested and the React dependency supports React 19 or later.", react)
        return decision("blocked", False, "Astryx was requested, but React 19 or later could not be confirmed.", react)
    return decision("preserve", False, "Astryx is neither installed nor requested; preserve the existing UI stack.", react)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", nargs="?", default=".", help="directory containing the nearest package.json")
    parser.add_argument("--requested", action="store_true", help="the user explicitly requested Astryx")
    args = parser.parse_args()
    print(json.dumps(route_project(args.project, args.requested), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
