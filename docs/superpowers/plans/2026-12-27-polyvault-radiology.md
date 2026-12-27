# PolyVault Radiology v1.0.0 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans or superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build, verify, package, install, and publish **PolyVault Radiology v1.0.0** as a standalone public MIT medical imaging application (`DrFreeman001/polyvault-radiology`) stripped of all non-medical 3D Maker/CAD code and dependencies.

**Architecture:** Standalone Python 3.14 + SQLite FTS5 + `pydicom`/`python-gdcm`/`scikit-image`/`scipy`/`trimesh`/`manifold3d` backend serving a zero-build bilingual (EN/FR) HTML/JS/CSS frontend with a slim `< 2.5 MB` Three.js WebGL2 viewport on `127.0.0.1:8775`. Packaged via PyInstaller + Inno Setup 6 (`PolyVaultRadiology-1.0.0-setup.exe`) with clean in-place upgrade over legacy `PolyVault3D-Radiology`.

**Tech Stack:** Python 3.14, SQLite3 (FTS5), pydicom, python-gdcm, NumPy, SciPy, scikit-image, Pillow, trimesh, manifold3d, Three.js 0.180.0 (slim ESM), PyInstaller, Inno Setup 6.

**Spec:** `docs/superpowers/specs/2026-12-27-polyvault-radiology-design.md`

## Global Constraints
- Medical-only indexing: `SUPPORTED_EXTENSIONS == {".dcm", ".dicom", ".pano", ".rvg", ".nii", ".nii.gz", ".nrrd"}`.
- Zero-PHI: never log, display, or persist raw patient names/IDs; mask project names as `Patient ANON-...`.
- Bilingual EN + FR parity: 100% key parity in `frontend/js/i18n.js`, English-first `README.md` + `README.fr.md`, bilingual `.bat` launchers.
- Loopback-only default port `8775`; never interfere with `PolyVault 3D` Maker on port `8765`.
- Keep `lxml` and `networkx` for `trimesh` dual-material `.3mf` export; exclude `OCP`, `DracoPy`, `mapbox_earcut`, `shapely`.

## Review Focus
1. **Legacy DB Upgrade Pollution:** Upgrading an existing `PolyVault3D-Radiology` database that previously indexed `.stl`/`.step`/`.drc` rows must purge non-medical rows on startup without touching medical rows or collections (`purge_non_radiology_models()`).
2. **NIfTI / NRRD Inspector Parity:** Opening `.nii`, `.nii.gz`, or `.nrrd` in the viewer must activate the full MPR + Raycast + Printable Anatomy inspector (not just `.dcm`/`.pano`/`.rvg`).
3. **Printable Anatomy Preview Without Library Pollution:** Generating `.stl` or `.3mf` from a medical scan must write the file to disk and preview its `.glb` inside the viewer via `/api/dicom/{id}/anatomy-preview.glb` without inserting `.stl`/`.3mf` rows into SQLite.
4. **Path Traversal on Anatomy Preview / Reveal:** `/api/dicom/{id}/anatomy-preview.glb` and `/api/dicom/{id}/reveal-export` must strictly confine filenames inside `cache_dir` / `printable_anatomy` and reject `..` or path separators.
5. **In-Place Windows Upgrade Bloat Cleanup:** Inno Setup `[InstallDelete]` must delete legacy `_internal` and `PolyVault3D*.exe` before installing so stale `171 MB` OpenCASCADE DLLs are wiped on upgrade.

---

### Task 1: Hard-Trim Backend to Medical Imaging Only
**Files:** `backend/__init__.py`, `requirements.txt`, `pyproject.toml`, `backend/formats.py`, `backend/parsers.py`, `backend/classifier.py`, `backend/database.py`, `backend/scanner.py`, `backend/thumbnails.py`, `backend/dicom_anatomy_printer.py`, `backend/windows_context_menu.py`, `backend/server.py`, `polyvault.py`.
- [ ] Strip all Maker/CAD extensions, parsers, routes, and dependencies; add `db.purge_non_radiology_models()`, `/api/dicom/{id}/anatomy-preview.glb`, and `/api/dicom/{id}/reveal-export`.
- [ ] Verify with `ruff check backend polyvault.py`.

### Task 2: Slim Three.js Vendor & Pure Medical Bilingual UI
**Files:** `tools/extract_vendor.py`, `frontend/js/viewer3d.js`, `frontend/index.html`, `frontend/js/api.js`, `frontend/js/components.js`, `frontend/js/app.js`, `frontend/js/i18n.js`.
- [ ] Extract only reachable Three.js ESM files (`< 2.5 MB`).
- [ ] Remove all Maker buttons, filters, inspector sections, and modals; enable DICOM/NIfTI/NRRD inspector for all 7 extensions; wire direct `.glb` preview & Explorer reveal for generated printable anatomy.
- [ ] Verify `node --check frontend/js/*.js` and 100% EN/FR i18n key parity.

### Task 3: Packaging, Bilingual Documentation & Full Test Suite
**Files:** `Launch_PolyVault_Radiology.bat`, `Lancer_PolyVault_Radiology.bat`, `PolyVaultRadiology.pyw`, `tools/polyvault.spec`, `tools/build_exe.ps1`, `tools/build_installer.ps1`, `tools/installer/polyvault.iss`, `README.md`, `README.fr.md`, `THIRD_PARTY_NOTICES.md`, `.github/workflows/ci.yml`, `tests/test_radiology_only_truncation.py`, updated `tests/*.py`.
- [ ] Update tests and add `test_radiology_only_truncation.py` covering all 5 Review Focus items.
- [ ] Verify `ruff check .` and `pytest -v` (100% pass).

### Task 4: Build Installer, Silent Local Upgrade & Public GitHub Release
- [ ] Build `dist/PolyVaultRadiology-1.0.0-setup.exe`, verify bundle size `< 215 MB`.
- [ ] Upgrade `%LOCALAPPDATA%\Programs\PolyVault3D-Radiology` safely (without touching port `8765` Maker app) and run live HTTP `/api/formats` smoke test.
- [ ] Commit, create public GitHub repo `DrFreeman001/polyvault-radiology`, push `main` + `v1.0.0`, and publish Release `v1.0.0`.
