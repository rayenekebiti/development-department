#!/usr/bin/env python3
"""Route frontend work to Astryx only when the project or user opts in.

Reads the nearest package.json and prints a JSON routing decision. This is a
conservative package-spec check, not a semver resolver: an existing Astryx
project always keeps its own setup, while a new adoption must explicitly show
that its React and React DOM dependencies support React 19 or later.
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
        hyphen = re.match(
            r"^\s*v?(\d+)(?:\.\d+){0,2}\s+-\s+v?(\d+)(?:\.\d+){0,2}\s*$",
            alternative,
        )
        if hyphen:
            if int(hyphen.group(2)) >= 19:
                return True
            continue

        upper = re.search(r"(<=?)\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", alternative)
        if upper:
            upper_version = tuple(int(part or 0) for part in upper.groups()[1:])
            excludes_19 = upper_version <= (19, 0, 0) if upper.group(1) == "<" else upper_version < (19, 0, 0)
            if excludes_19:
                continue

        # Anchor the major at the start so numeric prerelease/build parts do not count.
        named = re.match(r"^\s*(?:\^|~|>=?|>|=)?\s*v?(19|[2-9]\d)(?=[.\sxX*]|$)", alternative)
        if named:
            return True
        lower = re.search(r">=?\s*v?(\d+)(?:\.\d+){0,2}", alternative)
        if lower and int(lower.group(1)) <= 19:
            return True
        if not lower and upper:
            return True
    return False


def decision(route, use_astryx, reason, react=None, react_dom=None):
    return {
        "route": route,
        "use_astryx": use_astryx,
        "react": react,
        "react_19_supported": react_supports_19(react),
        "react_dom": react_dom,
        "react_dom_19_supported": react_supports_19(react_dom),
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
    react_dom = deps.get("react-dom")
    if CORE in deps:
        return decision(
            "existing", True,
            "The project already depends on @astryxdesign/core; follow its Astryx setup.",
            react, react_dom,
        )
    if requested:
        if react_supports_19(react) and react_supports_19(react_dom):
            return decision(
                "requested", True,
                "Astryx was requested and both React and React DOM support React 19 or later.",
                react, react_dom,
            )
        return decision(
            "blocked", False,
            "Astryx was requested, but React 19+ compatibility for both react and react-dom could not be confirmed.",
            react, react_dom,
        )
    return decision(
        "preserve", False,
        "Astryx is neither installed nor requested; preserve the existing UI stack.",
        react, react_dom,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", nargs="?", default=".", help="directory containing the nearest package.json")
    parser.add_argument("--requested", action="store_true", help="the user explicitly requested Astryx")
    args = parser.parse_args()
    print(json.dumps(route_project(args.project, args.requested), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
