#!/usr/bin/env python3
"""Extract per-version release notes from CHANGELOG.md for GitHub Releases and Tauri updater.

Usage:
    python3 scripts/extract_release_notes.py --tag v0.1.2 --repo yudaleng/openreview-tracker --mode github --output release-body.md
    python3 scripts/extract_release_notes.py --tag v0.1.2 --mode updater --output updater-notes.txt
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

HEADING_RE = re.compile(
    r"^##\s+\[?\s*v?(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)\s*\]?(?:\s*(?:[-—–]\s*.*))?$",
    re.IGNORECASE,
)


def normalize_version(tag: str) -> str:
    """Strip leading v/V and surrounding whitespace from a release tag."""
    return tag.strip().lstrip("vV")


def extract_changelog_section(changelog_text: str, tag: str) -> str | None:
    """Return the Markdown body for ``tag`` from ``changelog_text``, or None if absent."""
    target = normalize_version(tag).lower()
    if not target:
        return None

    lines = changelog_text.splitlines()
    collecting = False
    collected: list[str] = []

    for line in lines:
        if line.startswith("## "):
            if collecting:
                break
            match = HEADING_RE.match(line.strip())
            if match and match.group("version").lower() == target:
                collecting = True
            continue
        if collecting:
            collected.append(line)

    if not collecting:
        return None

    # Strip leading/trailing blank lines and trailing horizontal rules.
    while collected and not collected[0].strip():
        collected.pop(0)
    while collected and (not collected[-1].strip() or collected[-1].strip() == "---"):
        collected.pop()

    body = "\n".join(collected).strip()
    return body or None


def render_install_footer(repo: str) -> str:
    """Render standard Desktop Installer & Docker instructions for GitHub Releases."""
    clean_repo = repo.strip() or "yudaleng/openreview-tracker"
    return (
        "## Desktop Installers (Menu Bar / System Tray — No Docker Required)\n\n"
        "Download the installer matching your platform from **Assets** below:\n\n"
        "- **macOS (Apple Silicon)**: `*_aarch64.dmg`\n"
        "- **macOS (Intel)**: `*_x64.dmg`\n"
        "- **Windows (64-bit)**: `*-setup.exe` (NSIS) or `*.msi`\n\n"
        "> **macOS first launch (unsigned open-source build)**:\n"
        "> After dragging **OpenReview Tracker.app** into `/Applications`, if macOS Gatekeeper reports the app is damaged or from an unidentified developer, run once in Terminal:\n"
        "> ```bash\n"
        '> sudo xattr -cr "/Applications/OpenReview Tracker.app"\n'
        "> ```\n"
        "> Then open the app normally. Closing the window hides it cleanly to the top Menu Bar with native OS notifications.\n\n"
        "## Docker Multi-Arch Image (`linux/amd64`, `linux/arm64`)\n\n"
        "```bash\n"
        f"docker pull ghcr.io/{clean_repo}:latest\n"
        "```\n"
    )


def render_github_release_notes(tag: str, repo: str, changelog_section: str | None) -> str:
    """Combine extracted CHANGELOG highlights with installer & Docker instructions."""
    footer = render_install_footer(repo)
    if not changelog_section:
        return footer
    display_tag = tag.strip()
    if display_tag and not display_tag.lower().startswith("v"):
        display_tag = f"v{display_tag}"
    return f"## Release Highlights ({display_tag})\n\n{changelog_section}\n\n---\n\n{footer}"


_SKIP_UPDATER_SECTION_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:"
    r"desktop\s+installers?|"
    r"docker\b|"
    r"full\s+changelog|"
    r"assets?|"
    r"checksums?|"
    r"sha256|"
    r"installation|"
    r"how\s+to\s+install|"
    r"macos\s+first\s+launch"
    r")\b",
    re.IGNORECASE,
)

_WRAPPER_HEADING_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:"
    r"release\s+highlights(?:\s*\([^)]*\))?|"
    r"highlights(?:\s*/\s*核心更新)?|"
    r"核心更新|"
    r"what'?s\s+changed|"
    r"changelog"
    r")\s*$",
    re.IGNORECASE,
)

_FULL_CHANGELOG_LINE_RE = re.compile(r"^\*{0,2}full\s+changelog\*{0,2}\s*:", re.IGNORECASE)


def render_updater_notes(tag: str, changelog_section: str | None, max_chars: int = 2400) -> str:
    """Render concise highlight-only Markdown release notes for Tauri's latest.json `notes` field."""
    display_tag = tag.strip()
    if display_tag and not display_tag.lower().startswith("v"):
        display_tag = f"v{display_tag}"

    if not changelog_section:
        return f"OpenReview Tracker {display_tag} is now available. See GitHub Releases for full details."

    lines: list[str] = []
    skipping_section = False
    in_code_fence = False

    for raw in changelog_section.splitlines():
        stripped = raw.strip()

        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue

        if stripped in ("---", "***", "___"):
            continue
        if _FULL_CHANGELOG_LINE_RE.match(stripped):
            continue

        heading_match = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if heading_match:
            heading_title = heading_match.group(2).strip()
            if _SKIP_UPDATER_SECTION_RE.match(heading_title):
                skipping_section = True
                continue
            skipping_section = False
            if _WRAPPER_HEADING_RE.match(heading_title):
                continue
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"### {heading_title}")
            continue

        if skipping_section:
            continue

        if not stripped:
            if lines and lines[-1] != "":
                lines.append("")
            continue

        if _WRAPPER_HEADING_RE.match(stripped):
            continue

        lines.append(raw.rstrip())

    while lines and not lines[-1].strip():
        lines.pop()

    if not lines:
        return f"OpenReview Tracker {display_tag} is now available. See GitHub Releases for full details."

    # Truncate cleanly at line boundaries so Markdown emphasis/code spans are never severed.
    kept: list[str] = []
    total_len = 0
    for line in lines:
        add_len = len(line) + (1 if kept else 0)
        if total_len + add_len > max_chars:
            if not kept:
                kept.append(line[: max_chars - 1].rstrip() + "…")
            break
        kept.append(line)
        total_len += add_len

    while kept and not kept[-1].strip():
        kept.pop()

    return "\n".join(kept).strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract release notes from CHANGELOG.md")
    parser.add_argument("--tag", required=True, help="Release tag (e.g. v0.1.2 or 0.1.2)")
    parser.add_argument("--changelog", default="CHANGELOG.md", help="Path to CHANGELOG.md")
    parser.add_argument("--repo", default="yudaleng/openreview-tracker", help="GitHub repository slug")
    parser.add_argument(
        "--mode",
        choices=("github", "updater"),
        default="github",
        help="Output format: full GitHub Release body or compact Tauri updater notes",
    )
    parser.add_argument("--output", default="", help="Optional file path to write rendered notes")
    args = parser.parse_args(argv)

    changelog_path = Path(args.changelog)
    section: str | None = None
    if changelog_path.is_file():
        content = changelog_path.read_text(encoding="utf-8")
        section = extract_changelog_section(content, args.tag)

    if args.mode == "github":
        rendered = render_github_release_notes(args.tag, args.repo, section)
    else:
        rendered = render_updater_notes(args.tag, section)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
        if not rendered.endswith("\n"):
            sys.stdout.write("\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
