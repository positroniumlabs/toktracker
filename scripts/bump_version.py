#!/usr/bin/env python3
"""
Release- & Versionierungs-Werkzeug für TokTracker (SemVer 2.0.0).

Beispiele:
    python scripts/bump_version.py patch
    python scripts/bump_version.py minor --tag
    python scripts/bump_version.py 3.2.0 --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "VERSION"
SHARED_VERSION_FILE = ROOT / "shared" / "version.py"
TIKLIVE_PKG_FILE = ROOT / "services" / "tiklive" / "package.json"
CHANGELOG_FILE = ROOT / "CHANGELOG.md"

SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
CONVENTIONAL_RE = re.compile(
    r"^(feat|fix|refactor|perf|docs|test|chore|build|ci|style|revert)(\([a-z0-9._-]+\))?(!)?:\s+.+$"
)


def parse_semver(raw: str) -> Tuple[int, int, int]:
    match = SEMVER_RE.match(raw.strip())
    if not match:
        raise ValueError(f"Ungültige SemVer-Version: {raw!r} (erwartet MAJOR.MINOR.PATCH)")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def bump_semver(current: str, target: str) -> str:
    major, minor, patch = parse_semver(current)
    clean = target.strip().lstrip("v")
    if clean == "major":
        return f"{major + 1}.0.0"
    if clean == "minor":
        return f"{major}.{minor + 1}.0"
    if clean == "patch":
        return f"{major}.{minor}.{patch + 1}"
    parse_semver(clean)
    return clean


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _collect_commits_since_last_tag() -> Tuple[str, List[str]]:
    tag_res = _git("describe", "--tags", "--abbrev=0", "--match", "v*")
    last_tag = tag_res.stdout.strip() if tag_res.returncode == 0 else ""
    rev_range = f"{last_tag}..HEAD" if last_tag else "HEAD"
    log_res = _git("log", rev_range, "--no-merges", "--pretty=format:%h %s")
    lines = [line.strip() for line in log_res.stdout.splitlines() if line.strip()]
    return last_tag, lines


def _render_changelog_section(new_version: str, commits: List[str]) -> str:
    feats: List[str] = []
    fixes: List[str] = []
    others: List[str] = []
    for line in commits:
        sha, _, subject = line.partition(" ")
        entry = f"- {subject} (`{sha}`)"
        if subject.startswith("feat"):
            feats.append(entry)
        elif subject.startswith("fix"):
            fixes.append(entry)
        else:
            others.append(entry)

    parts = [f"## v{new_version} ({date.today().isoformat()})", ""]
    if feats:
        parts.extend(["### Features", *feats, ""])
    if fixes:
        parts.extend(["### Fixes", *fixes, ""])
    if others:
        parts.extend(["### Weitere Änderungen", *others, ""])
    if not (feats or fixes or others):
        parts.extend(["- Release-Vorbereitung", ""])
    return "\n".join(parts)


def apply_version(new_version: str, dry_run: bool = False) -> None:
    parse_semver(new_version)
    _, commits = _collect_commits_since_last_tag()
    section = _render_changelog_section(new_version, commits)

    if dry_run:
        print(f"[dry-run] Neue Version: {new_version}")
        print(section)
        return

    VERSION_FILE.write_text(f"{new_version}\n", encoding="utf-8")

    shared_src = SHARED_VERSION_FILE.read_text(encoding="utf-8")
    updated_shared, count = re.subn(
        r'_FALLBACK_VERSION\s*=\s*"[^"]+"',
        f'_FALLBACK_VERSION = "{new_version}"',
        shared_src,
        count=1,
    )
    if count != 1:
        raise RuntimeError("_FALLBACK_VERSION in shared/version.py nicht gefunden")
    SHARED_VERSION_FILE.write_text(updated_shared, encoding="utf-8")

    pkg = json.loads(TIKLIVE_PKG_FILE.read_text(encoding="utf-8"))
    pkg["version"] = new_version
    TIKLIVE_PKG_FILE.write_text(json.dumps(pkg, indent=2) + "\n", encoding="utf-8")

    if CHANGELOG_FILE.exists():
        existing = CHANGELOG_FILE.read_text(encoding="utf-8")
        header = "# Changelog\n\n"
        body = existing[len(header):] if existing.startswith(header) else existing
        CHANGELOG_FILE.write_text(f"{header}{section}\n{body.lstrip()}", encoding="utf-8")
    else:
        CHANGELOG_FILE.write_text(f"# Changelog\n\n{section}", encoding="utf-8")


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TokTracker Version-Bump & Release-Helfer")
    parser.add_argument("target", help="patch | minor | major | X.Y.Z")
    parser.add_argument("--tag", action="store_true", help="Erstellt Release-Commit und Git-Tag vX.Y.Z")
    parser.add_argument("--dry-run", action="store_true", help="Zeigt Änderungen ohne zu schreiben")
    args = parser.parse_args(argv)

    current = VERSION_FILE.read_text(encoding="utf-8").strip()
    new_version = bump_semver(current, args.target)

    if args.tag and not args.dry_run:
        status = _git("status", "--porcelain")
        if status.stdout.strip():
            print("Fehler: Arbeitsbaum ist nicht sauber. Bitte zuerst committen.", file=sys.stderr)
            return 1

    apply_version(new_version, dry_run=args.dry_run)

    if args.tag and not args.dry_run:
        _git("add", "VERSION", "shared/version.py", "services/tiklive/package.json", "CHANGELOG.md")
        c_res = _git("commit", "-m", f"chore: release v{new_version}")
        if c_res.returncode != 0:
            print(c_res.stderr, file=sys.stderr)
            return c_res.returncode
        t_res = _git("tag", "-a", f"v{new_version}", "-m", f"Release v{new_version}")
        if t_res.returncode != 0:
            print(t_res.stderr, file=sys.stderr)
            return t_res.returncode
        print(f"Release v{new_version} erstellt (Commit + Tag).")
    elif not args.dry_run:
        print(f"Version aktualisiert: {current} -> {new_version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
