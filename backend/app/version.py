"""Single-source application version and GitHub release update checking."""
from __future__ import annotations

from importlib import metadata as importlib_metadata
import os
from pathlib import Path
import re
from typing import Any

DEFAULT_APP_VERSION = "0.1.4"
DEFAULT_GITHUB_REPO = "yudaleng/openreview-tracker"

_PYPROJECT_VERSION_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
_SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+](.+))?\s*$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _read_pyproject_version() -> str | None:
    try:
        pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
        if not pyproject.is_file():
            return None
        text = pyproject.read_text(encoding="utf-8")
        # Limit match to the [project] table so tool tables cannot shadow it.
        project_idx = text.find("[project]")
        segment = text[project_idx:] if project_idx >= 0 else text
        next_table = segment.find("\n[", 1)
        if next_table > 0:
            segment = segment[:next_table]
        match = _PYPROJECT_VERSION_RE.search(segment)
        if match and match.group(1).strip():
            return match.group(1).strip()
    except OSError:
        return None
    return None


def resolve_app_version() -> str:
    env_override = (
        os.getenv("OPENREVIEW_TRACKER_VERSION", "").strip()
        or os.getenv("OPENREVIEW_MONITOR_VERSION", "").strip()
    )
    if env_override:
        return env_override.lstrip("v")
    from_pyproject = _read_pyproject_version()
    if from_pyproject:
        return from_pyproject
    for pkg_name in ("openreview-tracker", "openreview-monitor"):
        try:
            dist_ver = importlib_metadata.version(pkg_name)
            if dist_ver:
                return dist_ver
        except importlib_metadata.PackageNotFoundError:
            pass
    return DEFAULT_APP_VERSION


APP_VERSION = resolve_app_version()


def get_github_repo() -> str:
    for key in ("OPENREVIEW_TRACKER_GITHUB_REPO", "OPENREVIEW_MONITOR_GITHUB_REPO", "GITHUB_REPO"):
        val = os.getenv(key, "").strip()
        if val and _REPO_SLUG_RE.match(val):
            return val
    return DEFAULT_GITHUB_REPO


def parse_semver(version: str) -> tuple[int, int, int, str]:
    match = _SEMVER_RE.match(str(version or ""))
    if not match:
        return (0, 0, 0, "")
    major = int(match.group(1) or 0)
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    suffix = (match.group(4) or "").strip()
    return (major, minor, patch, suffix)


def is_newer_version(candidate: str, current: str) -> bool:
    c_maj, c_min, c_pat, c_pre = parse_semver(candidate)
    cur_maj, cur_min, cur_pat, cur_pre = parse_semver(current)
    if (c_maj, c_min, c_pat) != (cur_maj, cur_min, cur_pat):
        return (c_maj, c_min, c_pat) > (cur_maj, cur_min, cur_pat)
    # Same major.minor.patch: stable release (no prerelease suffix) beats prerelease.
    if cur_pre and not c_pre:
        return True
    if not cur_pre and c_pre:
        return False
    return c_pre > cur_pre


def check_latest_release(
    *,
    current_version: str | None = None,
    repo_slug: str | None = None,
    timeout: float = 6.0,
) -> dict[str, Any]:
    current = (current_version or APP_VERSION).lstrip("v")
    slug = (repo_slug or get_github_repo()).strip()
    releases_page = f"https://github.com/{slug}/releases"
    if not _REPO_SLUG_RE.match(slug):
        return {
            "current_version": current,
            "latest_version": None,
            "update_available": False,
            "status": "error",
            "repo_slug": slug,
            "release_url": releases_page,
            "release_notes": "",
            "published_at": None,
            "error": "Invalid GitHub repository slug configuration.",
        }

    import requests

    api_url = f"https://api.github.com/repos/{slug}/releases/latest"
    try:
        resp = requests.get(
            api_url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"OpenReview-Tracker/{current}",
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return {
            "current_version": current,
            "latest_version": None,
            "update_available": False,
            "status": "error",
            "repo_slug": slug,
            "release_url": releases_page,
            "release_notes": "",
            "published_at": None,
            "error": f"Unable to reach GitHub Releases: {exc.__class__.__name__}",
        }

    if resp.status_code == 404:
        return {
            "current_version": current,
            "latest_version": current,
            "update_available": False,
            "status": "up_to_date",
            "repo_slug": slug,
            "release_url": releases_page,
            "release_notes": "",
            "published_at": None,
            "error": None,
        }

    if resp.status_code >= 400:
        return {
            "current_version": current,
            "latest_version": None,
            "update_available": False,
            "status": "error",
            "repo_slug": slug,
            "release_url": releases_page,
            "release_notes": "",
            "published_at": None,
            "error": f"GitHub Releases returned HTTP {resp.status_code}",
        }

    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
    latest = tag.lstrip("v") if tag else current
    html_url = str(payload.get("html_url") or releases_page).strip() or releases_page
    body = str(payload.get("body") or "").strip()
    published_at = payload.get("published_at")
    newer = bool(tag) and is_newer_version(latest, current)

    return {
        "current_version": current,
        "latest_version": latest,
        "update_available": newer,
        "status": "update_available" if newer else "up_to_date",
        "repo_slug": slug,
        "release_url": html_url,
        "release_notes": body[:4000],
        "published_at": published_at if isinstance(published_at, str) else None,
        "error": None,
    }
