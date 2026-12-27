"""GitHub Releases 1-click update checker for PolyVault Radiology."""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Any

_SEMVER_RE = re.compile(r"^[vV]?\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def parse_semver(ver: str) -> tuple[int, int, int]:
    """Parse a semantic version string (e.g. 'v1.0.0', '1.2.1-rc1') into (major, minor, patch)."""
    m = _SEMVER_RE.match(str(ver or "").strip())
    if not m:
        return (0, 0, 0)
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def _select_release_asset(assets: list[dict[str, Any]], edition: str) -> dict[str, Any] | None:
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        low = name.lower()
        if not low.endswith("-setup.exe"):
            continue
        if low.startswith("polyvaultradiology-") or low.startswith("polyvault3d-radiology-"):
            return asset
    return None


def _extract_sha256(asset: dict[str, Any] | None, body: str) -> str:
    if not asset:
        return ""
    raw_digest = str(asset.get("digest") or "").strip()
    if raw_digest.lower().startswith("sha256:"):
        cand = raw_digest.split(":", 1)[1].strip()
        if _SHA256_RE.match(cand):
            return cand.lower()
    elif _SHA256_RE.match(raw_digest):
        return raw_digest.lower()

    asset_name = str(asset.get("name") or "").strip()
    if asset_name and body:
        escaped = re.escape(asset_name)
        m = re.search(rf"([0-9a-fA-F]{{64}})\s+\*?{escaped}", body)
        if m:
            return m.group(1).lower()
        m = re.search(rf"{escaped}[^\n]*?([0-9a-fA-F]{{64}})", body)
        if m:
            return m.group(1).lower()
    return ""


def check_github_update(
    current_version: str,
    *,
    edition: str = "radiology",
    repo: str = "DrFreeman001/polyvault-radiology",
    api_url: str | None = None,
    timeout_sec: float = 3.5,
) -> dict[str, Any]:
    """Query GitHub Releases for a newer PolyVault Radiology installer."""
    ed = str(edition or "radiology").strip().lower() or "radiology"
    cur_clean = str(current_version or "").strip().lstrip("vV")
    url = api_url or f"https://api.github.com/repos/{repo}/releases/latest"

    try:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"PolyVaultRadiology/{cur_clean or '0.0.0'}",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=float(timeout_sec)) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Unexpected release payload format")
    except Exception as exc:
        return {
            "ok": False,
            "update_available": False,
            "current_version": cur_clean,
            "latest_version": "",
            "edition": ed,
            "asset_name": "",
            "download_url": "",
            "sha256": "",
            "release_url": "",
            "error": str(exc)[:240],
        }

    tag_name = str(payload.get("tag_name") or payload.get("name") or "").strip()
    latest_clean = tag_name.lstrip("vV")
    update_available = parse_semver(latest_clean) > parse_semver(cur_clean)
    release_url = str(payload.get("html_url") or "")

    raw_assets = payload.get("assets")
    assets = raw_assets if isinstance(raw_assets, list) else []
    selected = _select_release_asset(assets, ed)

    asset_name = str(selected.get("name") or "") if selected else ""
    download_url = str(selected.get("browser_download_url") or "") if selected else ""
    sha256 = _extract_sha256(selected, str(payload.get("body") or ""))

    return {
        "ok": True,
        "update_available": update_available,
        "current_version": cur_clean,
        "latest_version": latest_clean,
        "edition": ed,
        "asset_name": asset_name,
        "download_url": download_url,
        "sha256": sha256,
        "release_url": release_url,
        "error": "",
    }
