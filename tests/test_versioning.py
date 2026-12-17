"""Programmatische Erzwingung der SemVer-Versionierungskonvention."""

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class TestVersioningConvention(unittest.TestCase):
    def test_version_file_is_strict_semver(self) -> None:
        version_file = ROOT / "VERSION"
        self.assertTrue(version_file.is_file(), "VERSION-Datei im Repo-Root fehlt")
        raw = version_file.read_text(encoding="utf-8").strip()
        self.assertRegex(raw, SEMVER_RE, f"Ungültiges SemVer-Format in VERSION: {raw!r}")

    def test_all_manifests_match_version_file(self) -> None:
        from shared.branding import brand_context
        from shared.version import _FALLBACK_VERSION, VERSION, __version__

        expected = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(__version__, expected)
        self.assertEqual(VERSION, expected)
        self.assertEqual(_FALLBACK_VERSION, expected)
        self.assertEqual(brand_context()["app_version"], expected)

        tiklive_pkg = json.loads((ROOT / "services" / "tiklive" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(
            tiklive_pkg.get("version"),
            expected,
            "services/tiklive/package.json version weicht von VERSION ab",
        )

    def test_git_release_tag_on_head_matches_version(self) -> None:
        expected = (ROOT / "VERSION").read_text(encoding="utf-8").strip()

        ci_ref = os.getenv("GITHUB_REF", "").strip()
        if ci_ref.startswith("refs/tags/v"):
            self.assertEqual(ci_ref.removeprefix("refs/tags/"), f"v{expected}")

        try:
            proc = subprocess.run(
                ["git", "tag", "--points-at", "HEAD"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except OSError:
            return
        if proc.returncode != 0:
            return

        release_tags = [t.strip() for t in proc.stdout.splitlines() if t.strip().startswith("v")]
        for tag in release_tags:
            self.assertRegex(tag, r"^v\d+\.\d+\.\d+$", f"Release-Tag {tag!r} ist kein vMAJOR.MINOR.PATCH")
            self.assertEqual(tag, f"v{expected}", f"Tag {tag} passt nicht zu VERSION={expected}")

    def test_bump_semver_helper(self) -> None:
        from scripts.bump_version import bump_semver

        self.assertEqual(bump_semver("3.1.0", "patch"), "3.1.1")
        self.assertEqual(bump_semver("3.1.0", "minor"), "3.2.0")
        self.assertEqual(bump_semver("3.1.0", "major"), "4.0.0")
        self.assertEqual(bump_semver("3.1.0", "v3.5.2"), "3.5.2")
        with self.assertRaises(ValueError):
            bump_semver("3.1.0", "3.1")


if __name__ == "__main__":
    unittest.main()
