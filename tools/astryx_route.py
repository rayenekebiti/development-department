#!/usr/bin/env python3
"""Route frontend work to Astryx only when the project or user opts in.

Reads the nearest package.json and prints a JSON routing decision. This is a
conservative package-spec check, not a full semver resolver: an existing Astryx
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


VERSION_PATTERN = (
    r"v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)
COMPARATOR_PATTERN = re.compile(rf"(?<!\S)(<=|>=|<|>|\^|~|=)?\s*(?:{VERSION_PATTERN})(?=\s|$)")
HYPHEN_PATTERN = re.compile(rf"^\s*(?:{VERSION_PATTERN})\s+-\s+(?:{VERSION_PATTERN})\s*$")


def version_parts(major, minor, patch):
    """Normalize a version and retain how precisely npm's range specifies it."""
    raw = (major, minor, patch)
    if major in ("x", "X", "*"):
        return (0, 0, 0), 0
    precision = 3
    if minor is None or minor in ("x", "X", "*"):
        precision = 1
    elif patch is None or patch in ("x", "X", "*"):
        precision = 2
    return tuple(int(part) if part and part.isdigit() else 0 for part in raw), precision


def expand_comparator(operator, major, minor, patch):
    """Expand common npm comparators into primitive numeric comparisons."""
    version, precision = version_parts(major, minor, patch)
    if precision == 0:
        return []
    if operator in (">", ">=", "<", "<="):
        return [(operator, version)]

    major, minor, patch = version
    if operator == "^":
        if major > 0 or precision == 1:
            upper = (major + 1, 0, 0)
        elif minor > 0 or precision == 2:
            upper = (0, minor + 1, 0)
        else:
            upper = (0, 0, patch + 1)
        return [(">=", version), ("<", upper)]
    if operator == "~":
        upper = (major + 1, 0, 0) if precision == 1 else (major, minor + 1, 0)
        return [(">=", version), ("<", upper)]
    if precision < 3:
        upper = (major + 1, 0, 0) if precision == 1 else (major, minor + 1, 0)
        return [(">=", version), ("<", upper)]
    return [("=", version)]


def comparators_for(alternative):
    """Parse one OR alternative, returning no result for unknown syntax."""
    hyphen = HYPHEN_PATTERN.fullmatch(alternative)
    if hyphen:
        lower, lower_precision = version_parts(*hyphen.groups()[0:3])
        upper, upper_precision = version_parts(*hyphen.groups()[3:6])
        if lower_precision == 0 or upper_precision == 0:
            return []
        comparators = [(">=", lower)]
        if upper_precision == 1:
            comparators.append(("<", (upper[0] + 1, 0, 0)))
        elif upper_precision == 2:
            comparators.append(("<", (upper[0], upper[1] + 1, 0)))
        else:
            comparators.append(("<=", upper))
        return comparators

    matches = list(COMPARATOR_PATTERN.finditer(alternative))
    if not matches or COMPARATOR_PATTERN.sub("", alternative).strip():
        return []
    comparators = []
    for match in matches:
        comparators.extend(expand_comparator(match.group(1), *match.groups()[1:4]))
    return comparators


def satisfies(version, comparators):
    for operator, bound in comparators:
        if (
            (operator == "=" and version != bound)
            or (operator == ">" and version <= bound)
            or (operator == ">=" and version < bound)
            or (operator == "<" and version >= bound)
            or (operator == "<=" and version > bound)
        ):
            return False
    return True


def range_admits_19(comparators):
    """Check boundaries around each constraint; unknown empty ranges stay blocked."""
    if not comparators:
        return False
    candidates = {(19, 0, 0), (20, 0, 0), (1000, 0, 0)}
    for _, (major, minor, patch) in comparators:
        for delta in (-1, 0, 1):
            candidates.add((max(0, major + delta), 0, 0))
            candidates.add((major, max(0, minor + delta), 0))
            candidates.add((major, minor, max(0, patch + delta)))
    return any(version >= (19, 0, 0) and satisfies(version, comparators) for version in candidates)


def react_supports_19(spec):
    """Recognize common ranges that can select a stable React 19 or newer."""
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
    if value in ("*", "x", "latest", "next", "canary"):
        return not indirect
    return any(range_admits_19(comparators_for(part)) for part in re.split(r"\s*\|\|\s*", value))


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
