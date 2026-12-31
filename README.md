[🇫🇷 Français](README.fr.md) | 🇬🇧 **English**

# PolyVault Radiology

**Lightweight, 100% local medical & dental 3D imaging library, MPR/Volume viewer, Zero-PHI anonymizer & printable anatomical exporter (EN/FR).**

> **Non-Clinical Disclaimer:** PolyVault Radiology is a local research, archival, educational, and 3D-printing prototyping workstation. It is **NOT CE MDR Class IIa certified** and **NOT FDA 510(k) cleared** for clinical diagnosis or patient care.

---

## Key Features

- **100% Medical Imaging Only (Zero Maker/CAD Bloat):** Indexes exclusively `.dcm`, `.dicom` (CBCT, CT, MRI), `.pano`, `.rvg` (2D Dental Radiography), `.nii`, `.nii.gz` (NIfTI-1), and `.nrrd` (NRRD). No OpenCASCADE, no Draco, no mechanical CAD or Maker clutter (`~50%` smaller than general-purpose 3D editions).
- **3-Plane MPR & 60 FPS WebGL2 GPU 3D Volume Viewer:** Interactive Axial / Coronal / Sagittal slices with calibrated Hounsfield presets (`WL/WW`), live **16-bit WebGL2 GPU 2D sharpness** (`< 2 ms` at 60 FPS on Intel Arc / AMD Radeon / NVIDIA), real-time **WebGL2 `Data3DTexture` 3D Volume Raymarcher** (5 Blinn-Phong / Dental Arch / Translucent / MIP / X-Ray modes with hardware trilinear filtering & jitter), interactive 3D ROI crop, and Metal Artifact Reduction (`MAR`).
- **GPU Local Denoising & Opt-In Illustrative AI Studio (Non-Diagnostic, Zero-PHI):** 100% offline **ONNX Runtime DirectML** (`MIT FFDNet-Gray` on Intel Arc & AMD Radeon iGPU; NVIDIA CUDA auto-activates when present) plus opt-in **Google Gemini Image** (`gemini-2.5-flash-image`) illustrative rendering (pixels only, zero patient metadata, explicit non-diagnostic badge) with an interactive Before/After split comparator.
- **Printable Anatomical 3D Extraction (`.stl` & Monobloc `PLA + TPU` `.3mf`):** Extract watertight skulls/bones (`.stl`) or articulated spine/joint assemblies with procedural discs, tendons, mechanical anchors, planar osteotomy connectors (pins/magnets), and beveled `ANON-XXXX` 1:1 plinths (`.3mf`) — previewed directly in the 3D viewport without polluting the medical catalog.
- **Zero-PHI Privacy & `DentalVault 3D` Handoff:** Automatic `ANON-XXXXXXXX` patient hashing, non-destructive DICOM PS3.15 anonymizer (UI + CLI `--anonymize-dicom`), and anonymized `DentalVault 3D` handoff export (`handoff_manifest.json`).
- **Multi-Drive & SMB NAS Turbo Catalog:** Shallow `SeriesInstanceUID` series grouping, SQLite FTS5 search, clinical modality themes, collections, favorites, `BLAKE2b` deduplication + quarantine, and gzipped SQLite backups.
- **Isolated Loopback Architecture:** Runs locally on `http://127.0.0.1:8775` (does not conflict with `PolyVault 3D` on `8765` or `DentalVault 3D` on `8766`).

---

## Quick Start

### Windows Installer (Recommended)
Download `PolyVaultRadiology-1.1.0-setup.exe` from [GitHub Releases](https://github.com/DrFreeman001/polyvault-radiology/releases) (per-user install, no admin rights required).

### Run from Source (Python 3.12+)
```powershell
pip install -r requirements.txt
python polyvault.py
```
Or double-click `Launch_PolyVault_Radiology.bat` (EN) / `Lancer_PolyVault_Radiology.bat` (FR).

### Headless Batch DICOM Anonymizer CLI
```powershell
python polyvault.py --anonymize-dicom "D:\Raw_Exams" --anon-out "D:\Anonymized_Exams"
```

---

## License

MIT License — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
