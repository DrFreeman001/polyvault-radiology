"""Slim Three.js 0.180.0 ES-module extractor for PolyVault Radiology (< 2 MB, zero WASM/Draco/Rhino bloat)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import re
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path

THREE_VERSION = "0.180.0"
THREE_TARBALL_URL = f"https://registry.npmjs.org/three/-/three-{THREE_VERSION}.tgz"
THREE_CACHE_KEY = f"make-fetch-happen:request-cache:{THREE_TARBALL_URL}"
KNOWN_INDEX_REL = Path("index-v5") / "e8" / "99" / "1d2c87e8d6e69a73bdcfc0433cc75381f47f"

REQUIRED_FILES = [
    "build/three.module.js",
    "build/three.core.js",
    "examples/jsm/controls/OrbitControls.js",
    "examples/jsm/environments/RoomEnvironment.js",
    "examples/jsm/loaders/GLTFLoader.js",
]

_REL_IMPORT_RE = re.compile(r"""(?:from|import)\s+['"](\.\.?/[^'"]+)['"]""")


def _find_cached_tarball() -> Path | None:
    cache_roots: list[Path] = []
    if os.environ.get("LOCALAPPDATA"):
        cache_roots.append(Path(os.environ["LOCALAPPDATA"]) / "npm-cache" / "_cacache")
    cache_roots.append(Path.home() / ".npm" / "_cacache")

    key_sha256 = hashlib.sha256(THREE_CACHE_KEY.encode("utf-8")).hexdigest()
    sha_rel = Path("index-v5") / key_sha256[:2] / key_sha256[2:4] / key_sha256[4:]

    for cache_root in cache_roots:
        if not cache_root.is_dir():
            continue
        for idx_path in (cache_root / KNOWN_INDEX_REL, cache_root / sha_rel):
            if not idx_path.is_file():
                continue
            for line in idx_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "\t" not in line:
                    continue
                _, payload = line.split("\t", 1)
                try:
                    meta = json.loads(payload)
                except ValueError:
                    continue
                integrity = str(meta.get("integrity") or "")
                if "-" not in integrity:
                    continue
                algo, b64 = integrity.split("-", 1)
                try:
                    digest_hex = base64.b64decode(b64).hex()
                except Exception:
                    continue
                tgz_path = cache_root / "content-v2" / algo / digest_hex[:2] / digest_hex[2:4] / digest_hex[4:]
                if tgz_path.is_file():
                    return tgz_path
    return None


def _extract_from_tarball(tgz_path: Path, dest_dir: Path) -> int:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    with tarfile.open(tgz_path, "r:gz") as tf:
        members = {
            m.name[len("package/") :]: m
            for m in tf.getmembers()
            if m.isfile() and m.name.startswith("package/")
        }

        needed: set[str] = set()
        queue = list(REQUIRED_FILES)
        while queue:
            rel = queue.pop(0)
            if rel in needed or rel not in members:
                continue
            needed.add(rel)
            src = tf.extractfile(members[rel])
            if src is None:
                continue
            raw = src.read()
            target = dest_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            if rel.endswith(".js"):
                text = raw.decode("utf-8", errors="ignore")
                base_dir = posixpath.dirname(rel)
                for match in _REL_IMPORT_RE.finditer(text):
                    dep = posixpath.normpath(posixpath.join(base_dir, match.group(1)))
                    if dep in members and dep not in needed:
                        queue.append(dep)
    return len(needed)


def extract_three_vendor(project_root: Path) -> Path:
    dest_dir = project_root / "frontend" / "vendor" / "three"
    if all((dest_dir / rel).is_file() for rel in REQUIRED_FILES):
        # Re-extract if stale bloated vendor files (e.g. rhino3dm / draco) are present
        bloat_check = dest_dir / "examples" / "jsm" / "libs" / "rhino3dm"
        if not bloat_check.exists():
            return dest_dir

    tgz_path = _find_cached_tarball()
    if tgz_path is not None:
        extracted = _extract_from_tarball(tgz_path, dest_dir)
    else:
        with tempfile.TemporaryDirectory() as tmpd:
            dl_path = Path(tmpd) / f"three-{THREE_VERSION}.tgz"
            urllib.request.urlretrieve(THREE_TARBALL_URL, dl_path)
            extracted = _extract_from_tarball(dl_path, dest_dir)

    missing = [rel for rel in REQUIRED_FILES if not (dest_dir / rel).is_file()]
    if missing:
        raise RuntimeError(f"Missing required Three.js files after extraction: {missing}")

    print(f"Extracted {extracted} slim Three.js ESM files into {dest_dir}")
    return dest_dir


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    extract_three_vendor(root)
