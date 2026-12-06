#!/usr/bin/env python3
"""Route frontend work to Astryx only when the project or user opts in.

Reads package.json in the given directory and prints a JSON routing decision. Existing
Astryx projects keep their own setup. New adoption uses npm's semver parser to
confirm that React and React DOM can select stable React 19 or later releases.
"""
import argparse
from functools import lru_cache
import json
import shutil
import subprocess
from pathlib import Path

CORE = "@astryxdesign/core"

SEMVER_CHECK = r"""
const candidates = ['semver'];
if (process.argv[1]) candidates.push(process.argv[1] + '/npm/node_modules/semver');
let semver;
for (const candidate of candidates) {
  try { semver = require(candidate); break; } catch (_) {}
}
if (!semver) {
  console.log('false');
  process.exit(0);
}

try {
  const range = new semver.Range(process.argv[2]);
  const candidates = new Set(['19.0.0', '20.0.0', '1000.0.0']);
  const add = (major, minor, patch) => {
    if (major >= 0 && minor >= 0 && patch >= 0) candidates.add(`${major}.${minor}.${patch}`);
  };
  for (const set of range.set) {
    for (const comparator of set) {
      if (!comparator.semver || !comparator.semver.version) continue;
      const {major, minor, patch} = comparator.semver;
      add(major, minor, patch);
      add(major + 1, 0, 0);
      add(major - 1, 0, 0);
      add(major, minor + 1, 0);
      add(major, minor - 1, 0);
      add(major, minor, patch + 1);
      add(major, minor, patch - 1);
    }
  }
  const supported = [...candidates].some(version => (
    semver.major(version) >= 19 && semver.satisfies(version, range)
  ));
  console.log(supported ? 'true' : 'false');
} catch (_) {
  console.log('false');
}
"""


def dependencies(manifest):
    """Return direct dependencies; dependencies override devDependencies, which override peerDependencies."""
    found = {}
    for section in ("peerDependencies", "devDependencies", "dependencies"):
        values = manifest.get(section, {})
        if isinstance(values, dict):
            found.update({k: v for k, v in values.items() if isinstance(k, str) and isinstance(v, str)})
    return found


@lru_cache(maxsize=1)
def npm_global_root():
    npm = shutil.which("npm")
    if not npm:
        return ""
    try:
        result = subprocess.run(
            [npm, "root", "-g"], capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


@lru_cache(maxsize=256)
def react_supports_19(spec):
    """Use npm semver to recognize ranges admitting stable React 19+."""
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
    node = shutil.which("node")
    if not node:
        return False
    if value in ("*", "x", "latest", "next", "canary"):
        return not indirect
    try:
        result = subprocess.run(
            [node, "-e", SEMVER_CHECK, npm_global_root(), value],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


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
    parser.add_argument("project", nargs="?", default=".", help="directory containing package.json (parent directories are not searched)")
    parser.add_argument("--requested", action="store_true", help="the user explicitly requested Astryx")
    args = parser.parse_args()
    print(json.dumps(route_project(args.project, args.requested), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
