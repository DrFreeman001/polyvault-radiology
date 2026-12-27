# PolyVault Radiology — Design Specification (v1.0.0)

**Date:** 2026-12-27  
**Repository:** `DrFreeman001/polyvault-radiology` (Public, MIT License)  
**Local Directory:** `C:\Users\Admin\Projects\PolyVault-Radiology`  
**Status:** Approved

---

## 1. Intent & Why

Create a dedicated, lightweight, 100% local medical & dental imaging desktop application (**PolyVault Radiology**) extracted from `PolyVault 3D`'s `radiology-dicom` branch. Removing all non-medical 3D Maker / mechanical CAD formats, libraries (`OCP` / OpenCASCADE `-171 MB`, `DracoPy`, `mapbox_earcut`, `shapely`, unused Three.js WASM/WebGPU loaders `-21 MB`), and ~15 Maker UI panels reduces installed disk weight by ~50% (`~399 MB -> ~185–205 MB`) and makes the codebase and user experience dramatically simpler to maintain and operate.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
- **Medical-Only Indexing (7 extensions):** `.dcm`, `.dicom` (CBCT / CT / MRI), `.pano`, `.rvg` (2D Dental Radiography), `.nii`, `.nii.gz` (NIfTI-1), `.nrrd` (NRRD).
- **MPR, 3D Raycast & WebGL2 Volume Viewer:** 3-plane orthogonal slices (`WL/WW` HU presets + dynamic MRI/2D auto-windowing), orthographic 3D MIP/Composite raycaster with interactive ROI crop & Metal Artifact Reduction (MAR), and `PV3V` GPU volume brick export.
- **Anatomical 3D Printable Export (Option A):** Bone-only `.stl` (skull/bone) and monobloc dual-material `PLA + TPU` `.3mf` (spine/joints with discs, tendons, anchors, osteotomy connectors, and 1:1 `ANON-XXXX` plinth) exported to disk with direct 3D preview inside the medical viewer — without polluting the medical imaging library with `.stl`/`.3mf` rows.
- **Zero-PHI Privacy & Interop:** Automatic `ANON-XXXXXXXX` patient hashing, PS3.15 non-destructive anonymizer (GUI + CLI), and `DentalVault 3D` anonymized handoff bridge.
- **Multi-Drive & NAS Turbo Library:** Fast `SeriesInstanceUID` grouping, FTS5 search, clinical modality themes, collections, favorites, `BLAKE2b` deduplication + quarantine, and DB backup.
- **Bilingual EN + FR:** 100% UI key parity, bilingual launchers, and English-first `README.md` + `README.fr.md`.

### Non-Goals
- No mechanical CAD (`STEP`, `IGES`, `FreeCAD`, `OpenSCAD`, `OpenCASCADE`).
- No 3D Maker catalog (`STL`, `3MF`, `Draco`, `OBJ`, `G-Code`, `VOX`, `FBX`, printer beds, Moonraker/Klipper/Bambu bridges, AI object classification, Etsy 360° packs, BOM, Mesh Doctor).
- Not CE MDR Class IIa certified or FDA 510(k) cleared (local research, educational & prototyping workstation only).

### Anti-Goals
- Never leak patient names, IDs, or birth dates (Zero-PHI).
- Never index arbitrary `.stl`/`.3mf`/`.step`/`.drc` files during disk scans.
- Never kill or interfere with `PolyVault 3D` Maker on port `8765`.

---

## 3. Approaches Considered

| Approach | Description | Trade-offs | Decision |
| :--- | :--- | :--- | :--- |
| **1. Hard-trimmed `radiology-dicom` branch** | Delete Maker modules on `radiology-dicom` inside `polyvault-3d`. | Shared repo keeps coupling with `polyvault-3d` releases. | Rejected |
| **2. Single feature-flagged codebase** | Hide Maker features behind `if is_radiology:` flags. | High maintenance complexity; risk of PyInstaller bloat leaks. | Rejected |
| **3. Dedicated standalone repository (`DrFreeman001/polyvault-radiology`)** | Hard-trimmed medical-only codebase in its own public MIT repo with independent CI, versioning, and slim Inno Setup upgrader. | Complete isolation, simplest maintenance, ~50% smaller bundle. | **Selected** |

---

## 4. Key Architectural Decisions
- **Port & Data Isolation:** Loopback-only `http://127.0.0.1:8775`, frozen data dir `%LOCALAPPDATA%\PolyVault3D-Radiology\data`, automatic `purge_non_radiology_models()` on startup.
- **Seamless Windows Upgrade:** Retains Inno Setup `AppId={{B7E42F19-3C8A-4E6D-9F21-8A5D7C3E1B94}}` and `DefaultDirName={autopf}\PolyVault3D-Radiology`, with `[InstallDelete]` wiping legacy `_internal` and `PolyVault3D*.exe` so upgrading removes all stale OpenCASCADE DLLs.
- **Minimal Three.js Vendor:** Transitive ES module extraction from `three.module.js`, `OrbitControls.js`, `RoomEnvironment.js`, and `GLTFLoader.js` (`< 2.5 MB`, down from `22.5 MB`).
- **Dependencies:** `numpy`, `pillow`, `psutil`, `scipy`, `scikit-image`, `pydicom`, `python-gdcm`, `trimesh`, `manifold3d`, `lxml`, `networkx` (`lxml` & `networkx` retained for `trimesh` dual-material `.3mf` export).
