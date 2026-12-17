"""Tests for CHANGELOG release-notes extraction and multi-platform Tauri latest.json merging."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_updater_manifest  # noqa: E402
import extract_release_notes  # noqa: E402


class ExtractReleaseNotesTests(unittest.TestCase):
    SAMPLE_CHANGELOG = """# Changelog

## [v0.1.2] - Unreleased

### Highlights / 核心更新
- **Fixed Select inside Modal**: Listbox now portals inside `<dialog>`.
- **Auto-updater**: Unified multi-platform `latest.json`.

---

## [v0.1.1] - 2026-12-16

### Fixed
- Fixed macOS launch crash.
"""

    def test_extracts_exact_version_with_or_without_v_prefix(self):
        sec_v = extract_release_notes.extract_changelog_section(self.SAMPLE_CHANGELOG, "v0.1.2")
        sec_no_v = extract_release_notes.extract_changelog_section(self.SAMPLE_CHANGELOG, "0.1.2")
        self.assertIsNotNone(sec_v)
        self.assertEqual(sec_v, sec_no_v)
        self.assertIn("Fixed Select inside Modal", sec_v)
        self.assertNotIn("Fixed macOS launch crash", sec_v)

        sec_011 = extract_release_notes.extract_changelog_section(self.SAMPLE_CHANGELOG, "v0.1.1")
        self.assertIsNotNone(sec_011)
        self.assertIn("Fixed macOS launch crash", sec_011)

    def test_missing_tag_falls_back_gracefully_without_failing(self):
        self.assertIsNone(extract_release_notes.extract_changelog_section(self.SAMPLE_CHANGELOG, "v9.9.9"))
        gh_body = extract_release_notes.render_github_release_notes("v9.9.9", "yudaleng/openreview-tracker", None)
        self.assertIn("Desktop Installers", gh_body)
        self.assertIn("docker pull ghcr.io/yudaleng/openreview-tracker:latest", gh_body)

        upd_notes = extract_release_notes.render_updater_notes("v9.9.9", None)
        self.assertIn("v9.9.9", upd_notes)

    def test_repo_changelog_has_entries_for_v010_v011_v012(self):
        changelog_path = REPO_ROOT / "CHANGELOG.md"
        self.assertTrue(changelog_path.is_file(), "CHANGELOG.md must exist at repo root")
        text = changelog_path.read_text(encoding="utf-8")
        for tag in ("v0.1.0", "v0.1.1", "v0.1.2", "v0.1.3", "v0.1.4", "v0.1.5", "v0.1.6"):
            sec = extract_release_notes.extract_changelog_section(text, tag)
            self.assertIsNotNone(sec, f"CHANGELOG.md should document {tag}")
            self.assertGreater(len(sec), 20)

    def test_cli_writes_github_and_updater_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            gh_out = Path(tmp) / "release-body.md"
            upd_out = Path(tmp) / "updater-notes.txt"
            rc1 = extract_release_notes.main(
                [
                    "--tag",
                    "v0.1.2",
                    "--changelog",
                    str(REPO_ROOT / "CHANGELOG.md"),
                    "--repo",
                    "yudaleng/openreview-tracker",
                    "--mode",
                    "github",
                    "--output",
                    str(gh_out),
                ]
            )
            self.assertEqual(rc1, 0)
            gh_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("Release Highlights (v0.1.2)", gh_text)
            self.assertIn("Desktop Installers", gh_text)
            self.assertIn("ghcr.io/yudaleng/openreview-tracker:latest", gh_text)

            rc2 = extract_release_notes.main(
                [
                    "--tag",
                    "v0.1.2",
                    "--changelog",
                    str(REPO_ROOT / "CHANGELOG.md"),
                    "--mode",
                    "updater",
                    "--output",
                    str(upd_out),
                ]
            )
            self.assertEqual(rc2, 0)
            upd_text = upd_out.read_text(encoding="utf-8")
            self.assertNotIn("docker pull", upd_text)
            self.assertNotIn("Highlights / 核心更新", upd_text)
            self.assertIn("Select", upd_text)

    def test_updater_notes_strips_redundant_sections_and_preserves_meaningful_subheadings(self):
        noisy_body = """## Release Highlights (v0.1.4)

### Highlights / 核心更新
- **Rich Release Notes / 更新日志美化**：Cleanly renders highlights.

### Fixed / 问题修复
- **Download Progress Bar / 修复进度条**：Streams real-time download progress.

---

## Desktop Installers (Menu Bar / System Tray)
Download `*.dmg` below.
```bash
sudo xattr -cr "/Applications/OpenReview Tracker.app"
```

## Docker Multi-Arch Image
```bash
docker pull ghcr.io/yudaleng/openreview-tracker:latest
```

**Full Changelog**: https://github.com/yudaleng/openreview-tracker/compare/v0.1.3...v0.1.4
"""
        rendered = extract_release_notes.render_updater_notes("v0.1.4", noisy_body)
        self.assertNotIn("Release Highlights", rendered)
        self.assertNotIn("Highlights / 核心更新", rendered)
        self.assertNotIn("Desktop Installers", rendered)
        self.assertNotIn("Docker", rendered)
        self.assertNotIn("xattr", rendered)
        self.assertNotIn("Full Changelog", rendered)
        self.assertIn("### Fixed / 问题修复", rendered)
        self.assertIn("Rich Release Notes / 更新日志美化", rendered)
        self.assertIn("Download Progress Bar / 修复进度条", rendered)

    def test_release_notes_and_docs_use_apple_silicon_and_sudo_xattr(self):
        import re

        footer = extract_release_notes.render_install_footer("yudaleng/openreview-tracker")
        self.assertIn("macOS (Apple Silicon)", footer)
        self.assertIn('sudo xattr -cr "/Applications/OpenReview Tracker.app"', footer)
        self.assertNotRegex(footer, r"M1\s*[-–/]\s*M[234]")

        checked_files = [
            REPO_ROOT / "README.md",
            REPO_ROOT / "README_zh.md",
            REPO_ROOT / "scripts" / "extract_release_notes.py",
            REPO_ROOT / "docs" / "deployment.md",
            REPO_ROOT / "docs" / "deployment_zh.md",
            REPO_ROOT / ".github" / "workflows" / "release.yml",
        ]
        for path in checked_files:
            if not path.is_file():
                continue
            content = path.read_text(encoding="utf-8")
            self.assertNotRegex(
                content,
                r"M1\s*[-–/]\s*M[234]|M1/M2/M3/M4",
                f"{path.name} should use 'Apple Silicon' instead of M1-M4 chip ranges",
            )
            for match in re.finditer(r"[^\n]*xattr\s+-cr[^\n]*", content):
                self.assertIn(
                    'sudo xattr -cr "/Applications/OpenReview Tracker.app"',
                    match.group(0),
                    f"{path.name} must prefix xattr -cr with sudo",
                )

    def test_dockerfile_ui_builder_uses_buildplatform_for_multiarch(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM --platform=$BUILDPLATFORM node:22-alpine AS ui-builder", dockerfile)
        self.assertIn("COPY --from=ui-builder /backend/app/static/monitor ./app/static/monitor", dockerfile)


class BuildUpdaterManifestTests(unittest.TestCase):
    def _seed_macos_bundle(self, root: Path, sig_text: str) -> Path:
        macos_dir = root / "macos"
        macos_dir.mkdir(parents=True, exist_ok=True)
        (macos_dir / "OpenReview Tracker.app.tar.gz").write_bytes(b"fake-tar-gz")
        (macos_dir / "OpenReview Tracker.app.tar.gz.sig").write_text(sig_text, encoding="utf-8")
        return root

    def _seed_windows_bundle(self, root: Path, sig_text: str, use_msi: bool = False) -> Path:
        if use_msi:
            msi_dir = root / "msi"
            msi_dir.mkdir(parents=True, exist_ok=True)
            (msi_dir / "OpenReview Tracker_0.1.2_x64_en-US.msi").write_bytes(b"fake-msi")
            (msi_dir / "OpenReview Tracker_0.1.2_x64_en-US.msi.sig").write_text(sig_text, encoding="utf-8")
        else:
            nsis_dir = root / "nsis"
            nsis_dir.mkdir(parents=True, exist_ok=True)
            (nsis_dir / "OpenReview Tracker_0.1.2_x64-setup.exe").write_bytes(b"fake-nsis")
            (nsis_dir / "OpenReview Tracker_0.1.2_x64-setup.exe.sig").write_text(sig_text, encoding="utf-8")
        return root

    def test_collect_and_merge_all_three_platforms_without_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            artifacts_root = tmp_path / "collected"

            # Collect macOS arm64, macOS Intel x64, and Windows x64 into separate artifact dirs
            arm_bundle = self._seed_macos_bundle(tmp_path / "b-arm", "SIG_ARM64_BASE64")
            x64_bundle = self._seed_macos_bundle(tmp_path / "b-x64", "SIG_X64_BASE64")
            win_bundle = self._seed_windows_bundle(tmp_path / "b-win", "SIG_WIN64_BASE64")

            m_arm = build_updater_manifest.collect_platform_artifact(
                bundle_dir=arm_bundle,
                platform="darwin-aarch64",
                version="v0.1.2",
                out_dir=artifacts_root / "updater-darwin-aarch64",
            )
            m_x64 = build_updater_manifest.collect_platform_artifact(
                bundle_dir=x64_bundle,
                platform="darwin-x86_64",
                version="v0.1.2",
                out_dir=artifacts_root / "updater-darwin-x86_64",
            )
            m_win = build_updater_manifest.collect_platform_artifact(
                bundle_dir=win_bundle,
                platform="windows-x86_64",
                version="v0.1.2",
                out_dir=artifacts_root / "updater-windows-x86_64",
            )

            # macOS arm64 & x64 must produce distinct asset names (zero collision!)
            self.assertEqual(m_arm["asset_name"], "OpenReview.Tracker_0.1.2_aarch64.app.tar.gz")
            self.assertEqual(m_x64["asset_name"], "OpenReview.Tracker_0.1.2_x64.app.tar.gz")
            self.assertEqual(m_win["asset_name"], "OpenReview.Tracker_0.1.2_x64-setup.exe")

            notes_file = tmp_path / "notes.txt"
            notes_file.write_text("- Fixed Select dropdown inside modal\n- Silky animations", encoding="utf-8")
            out_json = tmp_path / "latest.json"

            rc = build_updater_manifest.main(
                [
                    "merge",
                    "--input-dir",
                    str(artifacts_root),
                    "--version",
                    "v0.1.2",
                    "--tag",
                    "v0.1.2",
                    "--repo",
                    "yudaleng/openreview-tracker",
                    "--notes-file",
                    str(notes_file),
                    "--pub-date",
                    "2026-12-16T12:30:00Z",
                    "--require-platforms",
                    "darwin-aarch64,darwin-x86_64,windows-x86_64",
                    "--output",
                    str(out_json),
                ]
            )
            self.assertEqual(rc, 0)

            manifest = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "0.1.2")
            self.assertEqual(manifest["pub_date"], "2026-12-16T12:30:00Z")
            self.assertIn("Fixed Select dropdown inside modal", manifest["notes"])
            self.assertEqual(
                set(manifest["platforms"].keys()),
                {"darwin-aarch64", "darwin-x86_64", "windows-x86_64"},
            )
            self.assertEqual(
                manifest["platforms"]["darwin-aarch64"]["url"],
                "https://github.com/yudaleng/openreview-tracker/releases/download/v0.1.2/OpenReview.Tracker_0.1.2_aarch64.app.tar.gz",
            )
            self.assertEqual(manifest["platforms"]["darwin-aarch64"]["signature"], "SIG_ARM64_BASE64")
            self.assertEqual(
                manifest["platforms"]["darwin-x86_64"]["url"],
                "https://github.com/yudaleng/openreview-tracker/releases/download/v0.1.2/OpenReview.Tracker_0.1.2_x64.app.tar.gz",
            )
            self.assertEqual(manifest["platforms"]["darwin-x86_64"]["signature"], "SIG_X64_BASE64")
            self.assertEqual(
                manifest["platforms"]["windows-x86_64"]["url"],
                "https://github.com/yudaleng/openreview-tracker/releases/download/v0.1.2/OpenReview.Tracker_0.1.2_x64-setup.exe",
            )
            self.assertEqual(manifest["platforms"]["windows-x86_64"]["signature"], "SIG_WIN64_BASE64")

    def test_merge_fails_when_required_platform_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            arm_bundle = self._seed_macos_bundle(tmp_path / "b-arm", "SIG_ARM")
            build_updater_manifest.collect_platform_artifact(
                bundle_dir=arm_bundle,
                platform="darwin-aarch64",
                version="0.1.2",
                out_dir=tmp_path / "collected" / "arm",
            )
            with self.assertRaises(ValueError) as ctx:
                build_updater_manifest.merge_updater_manifest(
                    input_dir=tmp_path / "collected",
                    version="0.1.2",
                    tag="v0.1.2",
                    repo="yudaleng/openreview-tracker",
                    require_platforms=["darwin-aarch64", "darwin-x86_64", "windows-x86_64"],
                )
            self.assertIn("darwin-x86_64", str(ctx.exception))
            self.assertIn("windows-x86_64", str(ctx.exception))

    def test_windows_falls_back_to_msi_when_nsis_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            win_bundle = self._seed_windows_bundle(tmp_path / "b-msi", "SIG_MSI", use_msi=True)
            meta = build_updater_manifest.collect_platform_artifact(
                bundle_dir=win_bundle,
                platform="windows-x86_64",
                version="0.1.2",
                out_dir=tmp_path / "out",
            )
            self.assertEqual(meta["asset_name"], "OpenReview.Tracker_0.1.2_x64.msi")
            self.assertEqual(meta["signature"], "SIG_MSI")


if __name__ == "__main__":
    unittest.main()
