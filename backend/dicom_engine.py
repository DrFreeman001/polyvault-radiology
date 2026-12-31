"""Dental CBCT & General Medical Radiology DICOM 3D Volume, MPR & Isosurface Engine."""

from __future__ import annotations

import hashlib
import io
import math
import os
import re
import struct
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Ensure frozen PyInstaller executables locate bundled GDCM XML dictionaries before importing pydicom/gdcm
if getattr(sys, "frozen", False):
    _gdcm_xml = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "_gdcm" / "XML"
    if _gdcm_xml.is_dir():
        os.environ.setdefault("GDCM_RESOURCES_PATH", str(_gdcm_xml))

import numpy as np
import pydicom
import trimesh
from PIL import Image, ImageDraw, ImageFont
from scipy import ndimage
from skimage.measure import marching_cubes

from backend.nifti_nrrd_loader import is_nifti_nrrd_path, load_nifti_or_nrrd

RADIOLOGY_DICOM_EXTS: tuple[str, ...] = (".dcm", ".dicom", ".pano", ".rvg")
RADIOLOGY_VOLUME_EXTS: tuple[str, ...] = (".nii", ".nii.gz", ".nrrd")

WINDOW_PRESETS: dict[str, dict[str, Any]] = {
    "dental_bone": {"label_en": "Dental Enamel / Cortical Bone", "label_fr": "Émail Dentaire / Os Cortical", "wl": 800.0, "ww": 2500.0},
    "cbct_trabecular": {"label_en": "CBCT Trabecular Bone", "label_fr": "Os Trabéculaire / CBCT", "wl": 300.0, "ww": 1500.0},
    "soft_tissue": {"label_en": "Soft Tissue", "label_fr": "Tissus Mous", "wl": 40.0, "ww": 400.0},
    "lung": {"label_en": "Lung", "label_fr": "Poumons", "wl": -600.0, "ww": 1500.0},
    "brain": {"label_en": "Brain", "label_fr": "Cerveau", "wl": 40.0, "ww": 80.0},
}


def compute_dynamic_window_presets(
    series: DicomSeriesInfo,
    vol: np.ndarray,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Return (presets, recommended_key), auto-computing percentile WL/WW presets for MRI or non-HU CBCT."""
    mod = str(series.modality or "").strip().upper()
    finite_mask = np.isfinite(vol)
    if not np.any(finite_mask):
        return dict(WINDOW_PRESETS), "dental_bone"
    finite_vals = vol[finite_mask]
    v_min = float(finite_vals.min())
    is_mri_or_non_hu = (mod in ("MR", "PX", "IO", "DX", "CR", "OT")) or (v_min >= -50.0)
    if is_mri_or_non_hu:
        p1, p50, p99 = [float(x) for x in np.percentile(finite_vals, [1.0, 50.0, 99.5])]
        span = max(10.0, p99 - p1)
        dyn: dict[str, dict[str, Any]] = {
            "mri_auto": {
                "label_en": "MRI / Signal Auto-Contrast",
                "label_fr": "IRM / Signal Auto-Contraste",
                "wl": round((p1 + p99) * 0.5, 1),
                "ww": round(span, 1),
            },
            "mri_t2_fluid": {
                "label_en": "MRI T2 / Cartilage & Fluid",
                "label_fr": "IRM T2 / Cartilage & Liquide",
                "wl": round(p1 + 0.68 * span, 1),
                "ww": round(max(10.0, 0.55 * span), 1),
            },
            "mri_soft_detail": {
                "label_en": "MRI Soft-Tissue Detail",
                "label_fr": "IRM Détail Tissulaire",
                "wl": round(p50, 1),
                "ww": round(max(10.0, 0.75 * span), 1),
            },
        }
        dyn.update(WINDOW_PRESETS)
        return dyn, "mri_auto"
    return dict(WINDOW_PRESETS), "dental_bone"

_VOLUME_CACHE_LOCK = threading.Lock()
_VOLUME_LRU_CACHE: OrderedDict[tuple[Any, ...], tuple[DicomSeriesInfo, np.ndarray]] = OrderedDict()
_VOLUME_CACHE_MAX_BYTES: int = max(
    64 * 1024 * 1024,
    int(os.environ.get("POLYVAULT_VOLUME_CACHE_MAX_MB", "1024") or "1024") * 1024 * 1024,
)
_VOLUME_CACHE_BYTES: int = 0
_FINGERPRINT_TTL_SEC: float = 3.0
_DIR_SERIES_TTL_CACHE: dict[tuple[str, bool], tuple[float, list[DicomSeriesInfo]]] = {}
_SERIES_LOAD_LOCKS_GUARD = threading.Lock()
_SERIES_LOAD_LOCKS: dict[str, threading.Lock] = {}


def _get_series_load_lock(lock_key: str) -> threading.Lock:
    with _SERIES_LOAD_LOCKS_GUARD:
        lk = _SERIES_LOAD_LOCKS.get(lock_key)
        if lk is None:
            lk = threading.Lock()
            _SERIES_LOAD_LOCKS[lock_key] = lk
        return lk


def clear_volume_cache() -> None:
    """Clear the in-memory volume LRU cache and folder header TTL cache."""
    global _VOLUME_CACHE_BYTES
    with _VOLUME_CACHE_LOCK:
        _VOLUME_LRU_CACHE.clear()
        _DIR_SERIES_TTL_CACHE.clear()
        _VOLUME_CACHE_BYTES = 0


def _cache_put_locked(
    cache_key: tuple[Any, ...],
    entry: tuple[DicomSeriesInfo, np.ndarray],
) -> None:
    """Insert entry into _VOLUME_LRU_CACHE and evict oldest entries to enforce _VOLUME_CACHE_MAX_BYTES."""
    global _VOLUME_CACHE_BYTES
    if cache_key in _VOLUME_LRU_CACHE:
        _, old_vol = _VOLUME_LRU_CACHE.pop(cache_key)
        _VOLUME_CACHE_BYTES = max(0, _VOLUME_CACHE_BYTES - int(old_vol.nbytes))
    _VOLUME_LRU_CACHE[cache_key] = entry
    _VOLUME_LRU_CACHE.move_to_end(cache_key)
    _VOLUME_CACHE_BYTES += int(entry[1].nbytes)
    while len(_VOLUME_LRU_CACHE) > 1 and _VOLUME_CACHE_BYTES > _VOLUME_CACHE_MAX_BYTES:
        _, (_, old_v) = _VOLUME_LRU_CACHE.popitem(last=False)
        _VOLUME_CACHE_BYTES = max(0, _VOLUME_CACHE_BYTES - int(old_v.nbytes))


@dataclass
class DicomSeriesInfo:
    series_uid: str
    study_uid: str
    modality: str
    series_description: str
    patient_label: str
    anonymized: bool
    slice_paths: list[Path] = field(default_factory=list)
    spacing_mm: tuple[float, float, float] = (1.0, 1.0, 1.0)  # (dz, dy, dx)
    shape_zyx: tuple[int, int, int] = (0, 0, 0)
    photometric: str = "MONOCHROME2"
    spacing_calibrated: bool = True
    orientation_verified: bool = False
    orientation_warning: str = ""


def _safe_float(val: Any, default: float) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def _clamp_sharpness(strength: float) -> float:
    try:
        s = float(strength)
        if not math.isfinite(s):
            return 0.0
        return float(np.clip(s, 0.0, 100.0))
    except Exception:
        return 0.0


def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - edge0) / max(1e-6, edge1 - edge0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def apply_dental_slice_sharpness_f32(
    norm_f32: np.ndarray,
    strength: float = 65.0,
    *,
    noise_floor: float | None = None,
    metal_threshold: float = 0.88,
    metal_guard: bool = True,
    spacing_yx: tuple[float, float] | None = None,
) -> np.ndarray:
    """Display-layer-only multi-scale anti-halo sharpness on pre-quantization float32 [0, 1].

    Never mutates raw HU volumes: operates exclusively on windowed display slices.
    - Non-finite sanitization before filtering (NaN/Inf safe)
    - Optional anisotropic spacing_yx awareness for Gaussian sigmas and max-filter footprints
    - Adaptive MAD noise-floor soft-thresholding + air/sinus lumen damping
    - Redescending edge-clamped 3-scale Gaussian detail boost
    - Optional near & wide metallic-gradient Mach-halo suppression around titanium implants/crowns
    - Bounded smooth tanh anti-clipping headroom roll-off strictly within [0.0, 1.0]
    """
    raw = np.asarray(norm_f32, dtype=np.float32)
    if not np.all(np.isfinite(raw)):
        raw = np.nan_to_num(raw, nan=0.0, posinf=1.0, neginf=0.0)
    src = np.clip(raw, 0.0, 1.0)
    s_raw = _clamp_sharpness(strength)
    if s_raw <= 0.0 or src.ndim != 2 or min(src.shape) < 5:
        return src.copy()

    fy, fx = 1.0, 1.0
    if spacing_yx is not None and len(spacing_yx) == 2:
        sy = _safe_float(spacing_yx[0], 0.0)
        sx = _safe_float(spacing_yx[1], 0.0)
        if sy > 1e-6 and sx > 1e-6:
            s_ref = min(sy, sx)
            fy = float(np.clip(s_ref / sy, 0.2, 2.5))
            fx = float(np.clip(s_ref / sx, 0.2, 2.5))

    def _sig(base: float) -> tuple[float, float]:
        return (
            float(np.clip(base * fy, 0.25, 16.0)),
            float(np.clip(base * fx, 0.25, 16.0)),
        )

    g1 = ndimage.gaussian_filter(src, sigma=_sig(0.75), mode="nearest")
    g2 = ndimage.gaussian_filter(src, sigma=_sig(2.2), mode="nearest")
    g3 = ndimage.gaussian_filter(src, sigma=_sig(4.8), mode="nearest")

    d1 = src - g1
    d2 = g1 - g2
    d3 = g2 - g3
    ad1 = np.abs(d1)
    ad2 = np.abs(d2)
    ad3 = np.abs(d3)

    if noise_floor is not None:
        nf = _safe_float(noise_floor, 0.011)
        tau = max(0.002, nf)
    else:
        valid = (src > 0.02) & (src < 0.98)
        if int(np.count_nonzero(valid)) >= 24:
            mad = float(np.median(ad1[valid]))
            tau = float(np.clip(2.05 * 1.4826 * mad, 0.009, 0.044))
        else:
            tau = 0.011

    w_n1 = _smoothstep(tau * 0.90, tau * 2.60, ad1)
    w_n2 = _smoothstep(tau * 0.55, tau * 1.70, ad2)
    w_n3 = _smoothstep(tau * 0.40, tau * 1.35, ad3)
    w_lumen = 0.12 + 0.88 * _smoothstep(0.03, 0.13, g2)

    c_d1 = (d1 * w_n1 * w_lumen) / (1.0 + (ad1 * ad1) / (0.105 * 0.105))
    c_d2 = (d2 * w_n2) / (1.0 + (ad2 * ad2) / (0.145 * 0.145))
    c_d3 = (d3 * w_n3) / (1.0 + (ad3 * ad3) / (0.185 * 0.185))

    if metal_guard:
        m_lo = float(np.clip(_safe_float(metal_threshold, 0.88), 0.5, 0.99))
        m_hi = min(0.995, m_lo + 0.08)
        k_y = max(3, min(15, (int(round(7.0 * fy)) // 2) * 2 + 1))
        k_x = max(3, min(15, (int(round(7.0 * fx)) // 2) * 2 + 1))
        max_near = ndimage.maximum_filter(src, size=(k_y, k_x), mode="nearest")
        max_wide = ndimage.maximum_filter(max_near, size=(k_y, k_x), mode="nearest")

        mf_near = _smoothstep(m_lo, m_hi, max_near) * _smoothstep(0.24, 0.54, max_near - src)
        mf_wide = _smoothstep(m_lo, m_hi, max_wide) * _smoothstep(0.24, 0.54, max_wide - src)
        mf_pos = _smoothstep(m_lo, m_hi, src)

        c_d1 = np.where(c_d1 < 0.0, c_d1 * (1.0 - 0.96 * mf_near), c_d1 * (1.0 - 0.55 * mf_pos))
        c_d2 = np.where(
            c_d2 < 0.0,
            c_d2 * (1.0 - np.maximum(mf_near, 0.92 * mf_wide)),
            c_d2 * (1.0 - 0.70 * mf_pos),
        )
        c_d3 = np.where(c_d3 < 0.0, c_d3 * (1.0 - np.maximum(mf_near, mf_wide)), c_d3)

    s = s_raw / 100.0
    s_eff = s * (0.76 + 0.24 * s)
    delta = (1.25 * c_d1 + 1.70 * c_d2 + 0.48 * c_d3) * s_eff

    # Bounded smooth anti-clipping headroom roll-off: strictly stays within [0.0, 1.0]
    pos_room = np.maximum(0.0, 1.0 - src)
    neg_room = np.maximum(0.0, src)
    room = np.where(delta >= 0.0, pos_room, neg_room)
    delta_safe = np.where(
        room > 1e-6,
        room * np.tanh(delta / np.maximum(room, 1e-6)),
        0.0,
    )
    out = np.clip(src + delta_safe, 0.0, 1.0)
    return out.astype(np.float32, copy=False)


def _scrub_phi_desc(text: str, raw_name: str, raw_id: str) -> str:
    out = str(text or "")
    if not out:
        return out
    tokens_long: list[str] = []
    tokens_short: list[str] = []
    seen: set[str] = set()
    for raw in (raw_name, raw_id):
        for tok in re.split(r"[\s^_,;/\\\-]+", str(raw or "").strip()):
            low = tok.lower()
            if len(tok) < 2 or low in seen:
                continue
            seen.add(low)
            if len(tok) >= 3:
                tokens_long.append(tok)
            else:
                tokens_short.append(tok)
    tokens_long.sort(key=len, reverse=True)
    for tok in tokens_long:
        out = re.sub(re.escape(tok), "", out, flags=re.IGNORECASE)
    for tok in tokens_short:
        out = re.sub(rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])", "", out, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", out).strip(" -_/")


def _get_engine_anon_salt() -> str:
    from backend.dicom_anonymizer import get_install_anon_salt

    return get_install_anon_salt()


def _validate_dicom_orientation(ref_ds: pydicom.Dataset) -> tuple[bool, str]:
    """Validate ImageOrientationPatient against canonical axial LPS ([1,0,0], [0,1,0])."""
    iop = getattr(ref_ds, "ImageOrientationPatient", None)
    if iop is None or len(iop) < 6:
        return False, "Missing ImageOrientationPatient; anatomical orientation unverified"
    vals = [_safe_float(iop[i], float("nan")) for i in range(6)]
    if not all(math.isfinite(v) for v in vals):
        return False, "Invalid ImageOrientationPatient; anatomical orientation unverified"
    row = np.array(vals[0:3], dtype=np.float64)
    col = np.array(vals[3:6], dtype=np.float64)
    r_norm = float(np.linalg.norm(row))
    c_norm = float(np.linalg.norm(col))
    if abs(r_norm - 1.0) > 0.05 or abs(c_norm - 1.0) > 0.05 or abs(float(np.dot(row, col))) > 0.05:
        return False, "Non-orthonormal ImageOrientationPatient; anatomical orientation unverified"
    row /= r_norm
    col /= c_norm
    if row[0] >= 0.95 and col[1] >= 0.95:
        return True, ""
    return False, "Non-canonical or oblique ImageOrientationPatient; orientation markers unverified"


def _fallback_series_uid(fp: Path) -> str:
    digest = hashlib.sha256(str(fp.resolve()).encode("utf-8", "replace")).hexdigest()[:16]
    return f"NOUID-{digest}"


def _slice_sort_position(ds: pydicom.Dataset) -> float:
    """Project ImagePositionPatient onto true slice normal cross(row_cos, col_cos); fallback to IPP[2]."""
    ipp = getattr(ds, "ImagePositionPatient", None)
    if ipp is None or len(ipp) < 3:
        return 0.0
    p0 = _safe_float(ipp[0], float("nan"))
    p1 = _safe_float(ipp[1], float("nan"))
    p2 = _safe_float(ipp[2], float("nan"))
    if not (math.isfinite(p0) and math.isfinite(p1) and math.isfinite(p2)):
        return _safe_float(ipp[2], 0.0)
    iop = getattr(ds, "ImageOrientationPatient", None)
    if iop is not None and len(iop) >= 6:
        vals = [_safe_float(iop[i], float("nan")) for i in range(6)]
        if all(math.isfinite(v) for v in vals):
            row = np.array(vals[0:3], dtype=np.float64)
            col = np.array(vals[3:6], dtype=np.float64)
            normal = np.cross(row, col)
            n_norm = float(np.linalg.norm(normal))
            if n_norm > 1e-6:
                normal /= n_norm
                return float(np.dot(np.array([p0, p1, p2], dtype=np.float64), normal))
    return p2


def _extract_pixel_spacing_yx(ref_ds: pydicom.Dataset, modality: str) -> tuple[float, float, bool]:
    """Return (dy, dx, calibrated). calibrated is False when PixelSpacing/ImagerPixelSpacing is missing or invalid."""
    fallback = 0.2 if modality in ("PX", "IO") else 1.0
    ps = getattr(ref_ds, "PixelSpacing", None) or getattr(ref_ds, "ImagerPixelSpacing", None)
    if ps is not None and len(ps) >= 2:
        dy = _safe_float(ps[0], float("nan"))
        dx = _safe_float(ps[1], float("nan"))
        if math.isfinite(dy) and math.isfinite(dx) and dy > 1e-5 and dx > 1e-5:
            return dy, dx, True
    return fallback, fallback, False


def _compute_median_slice_spacing(positions: list[float], ref_ds: pydicom.Dataset) -> tuple[float, bool]:
    """Compute median physical slice spacing across ALL sorted slice positions, with header fallback."""
    if len(positions) >= 2:
        diffs = [
            abs(positions[i + 1] - positions[i])
            for i in range(len(positions) - 1)
            if abs(positions[i + 1] - positions[i]) > 1e-4
        ]
        if diffs:
            return float(np.median(diffs)), True
    for attr in ("SpacingBetweenSlices", "SliceThickness"):
        raw = getattr(ref_ds, attr, None)
        if raw is not None:
            val = _safe_float(raw, float("nan"))
            if math.isfinite(val) and val > 1e-4:
                return val, True
    return 1.0, False


def _build_series_from_files(file_paths: list[Path], anonymize: bool = True) -> list[DicomSeriesInfo]:
    grouped: dict[str, list[tuple[float, int, Path, pydicom.Dataset]]] = {}
    for fp in file_paths:
        if not fp.is_file() or fp.suffix.lower() not in RADIOLOGY_DICOM_EXTS:
            continue
        try:
            ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
        except Exception:
            continue
        suid = str(getattr(ds, "SeriesInstanceUID", "") or _fallback_series_uid(fp))
        # Single-frame 2D radiographs (.pano / .rvg) stay distinct per file
        if fp.suffix.lower() in (".pano", ".rvg"):
            suid = str(getattr(ds, "SOPInstanceUID", "") or suid)
        slice_pos = _slice_sort_position(ds)
        inst_num = int(_safe_float(getattr(ds, "InstanceNumber", 0), 0.0))
        grouped.setdefault(suid, []).append((slice_pos, inst_num, fp, ds))

    series_list: list[DicomSeriesInfo] = []
    for suid, entries in grouped.items():
        entries.sort(key=lambda x: (x[0], x[1], x[2].name))
        ref_ds = entries[0][3]
        study_uid = str(getattr(ref_ds, "StudyInstanceUID", ""))
        modality = str(getattr(ref_ds, "Modality", "CT") or "CT").upper()
        raw_name = str(getattr(ref_ds, "PatientName", "") or "")
        raw_pid = str(getattr(ref_ds, "PatientID", "") or "")
        raw_desc = str(getattr(ref_ds, "SeriesDescription", "") or f"{modality} Series")
        desc = _scrub_phi_desc(raw_desc, raw_name, raw_pid) or f"{modality} Series"

        if anonymize:
            salt = _get_engine_anon_salt()
            key = f"{salt}|{raw_pid}|{raw_name}|{study_uid}".encode("utf-8", errors="ignore")
            patient_label = f"ANON-{hashlib.blake2b(key, digest_size=4).hexdigest().upper()}"
        else:
            patient_label = raw_name or "Unknown"

        dy, dx, xy_cal = _extract_pixel_spacing_yx(ref_ds, modality)
        dz, z_cal = _compute_median_slice_spacing([e[0] for e in entries], ref_ds)
        spacing_calibrated = bool(xy_cal and (z_cal if len(entries) > 1 else True))
        orientation_verified, orientation_warning = _validate_dicom_orientation(ref_ds)

        rows = int(_safe_float(getattr(ref_ds, "Rows", 0), 0))
        cols = int(_safe_float(getattr(ref_ds, "Columns", 0), 0))
        photometric = str(getattr(ref_ds, "PhotometricInterpretation", "MONOCHROME2") or "MONOCHROME2").strip().upper()
        series_list.append(
            DicomSeriesInfo(
                series_uid=suid,
                study_uid=study_uid,
                modality=modality,
                series_description=desc,
                patient_label=patient_label,
                anonymized=anonymize,
                slice_paths=[e[2] for e in entries],
                spacing_mm=(round(dz, 4), round(dy, 4), round(dx, 4)),
                shape_zyx=(len(entries), rows, cols),
                photometric=photometric,
                spacing_calibrated=spacing_calibrated,
                orientation_verified=orientation_verified,
                orientation_warning=orientation_warning,
            )
        )
    return series_list


def scan_dicom_series(root_dir: Path, anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Recursively scan a directory for DICOM (.dcm/.dicom/.pano/.rvg) files and group into Series."""
    root = Path(root_dir)
    files = [fp for fp in root.rglob("*") if fp.is_file() and fp.suffix.lower() in RADIOLOGY_DICOM_EXTS]
    return _build_series_from_files(files, anonymize=anonymize)


def group_dicom_dir_fast(dcm_files: list[Path], anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Fast homogeneous CBCT folder grouper using 4-slice header sampling, with automatic full fallback on mixed folders."""
    files_sorted = sorted(
        (fp for fp in dcm_files if fp.is_file() and fp.suffix.lower() in (".dcm", ".dicom")),
        key=lambda p: p.name.lower(),
    )
    if not files_sorted:
        return []
    if len(files_sorted) < 12:
        return _build_series_from_files(files_sorted, anonymize=anonymize)

    probe_idxs = [0, 1, len(files_sorted) // 2, len(files_sorted) - 1]
    probes: list[tuple[int, Path, pydicom.Dataset, str, str, int, int, float, int]] = []
    for idx in probe_idxs:
        fp = files_sorted[idx]
        try:
            ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
        except Exception:
            return _build_series_from_files(files_sorted, anonymize=anonymize)
        suid = str(getattr(ds, "SeriesInstanceUID", "") or "")
        mod = str(getattr(ds, "Modality", "CT") or "CT").upper()
        rows = int(_safe_float(getattr(ds, "Rows", 0), 0))
        cols = int(_safe_float(getattr(ds, "Columns", 0), 0))
        z_pos = _slice_sort_position(ds)
        inst_num = int(_safe_float(getattr(ds, "InstanceNumber", 0), 0.0))
        probes.append((idx, fp, ds, suid, mod, rows, cols, z_pos, inst_num))

    ref_suid = probes[0][3]
    ref_sig = (probes[0][4], probes[0][5], probes[0][6])
    if not ref_suid or any(p[3] != ref_suid or (p[4], p[5], p[6]) != ref_sig for p in probes[1:]):
        return _build_series_from_files(files_sorted, anonymize=anonymize)

    # Order ascending by physical Z (or InstanceNumber)
    z0, z1, z_last = probes[0][7], probes[1][7], probes[-1][7]
    inst0, inst_last = probes[0][8], probes[-1][8]
    ordered_paths = list(files_sorted)
    if (abs(z_last - z0) > 1e-4 and z_last < z0) or (abs(z_last - z0) <= 1e-4 and inst_last < inst0):
        ordered_paths.reverse()

    ref_ds = probes[0][2]
    study_uid = str(getattr(ref_ds, "StudyInstanceUID", ""))
    modality = ref_sig[0]
    raw_name = str(getattr(ref_ds, "PatientName", "") or "")
    raw_pid = str(getattr(ref_ds, "PatientID", "") or "")
    raw_desc = str(getattr(ref_ds, "SeriesDescription", "") or f"{modality} Series")
    desc = _scrub_phi_desc(raw_desc, raw_name, raw_pid) or f"{modality} Series"

    if anonymize:
        salt = _get_engine_anon_salt()
        key = f"{salt}|{raw_pid}|{raw_name}|{study_uid}".encode("utf-8", errors="ignore")
        patient_label = f"ANON-{hashlib.blake2b(key, digest_size=4).hexdigest().upper()}"
    else:
        patient_label = raw_name or "Unknown"

    dy, dx, xy_cal = _extract_pixel_spacing_yx(ref_ds, modality)
    z_mid = probes[2][7]
    mid_idx = probes[2][0]
    last_idx = probes[-1][0]
    probe_dz_samples: list[float] = []
    if abs(z1 - z0) > 1e-4:
        probe_dz_samples.append(abs(z1 - z0))
    if mid_idx > 0 and abs(z_mid - z0) > 1e-4:
        probe_dz_samples.append(abs(z_mid - z0) / float(mid_idx))
    if last_idx > mid_idx and abs(z_last - z_mid) > 1e-4:
        probe_dz_samples.append(abs(z_last - z_mid) / float(last_idx - mid_idx))
    if probe_dz_samples:
        dz = float(np.median(probe_dz_samples))
        z_cal = True
    else:
        dz, z_cal = _compute_median_slice_spacing([], ref_ds)
    orientation_verified, orientation_warning = _validate_dicom_orientation(ref_ds)

    photometric = str(getattr(ref_ds, "PhotometricInterpretation", "MONOCHROME2") or "MONOCHROME2").strip().upper()
    return [
        DicomSeriesInfo(
            series_uid=ref_suid,
            study_uid=study_uid,
            modality=modality,
            series_description=desc,
            patient_label=patient_label,
            anonymized=anonymize,
            slice_paths=ordered_paths,
            spacing_mm=(round(dz, 4), round(dy, 4), round(dx, 4)),
            shape_zyx=(len(ordered_paths), ref_sig[1], ref_sig[2]),
            photometric=photometric,
            spacing_calibrated=bool(xy_cal and z_cal),
            orientation_verified=orientation_verified,
            orientation_warning=orientation_warning,
        )
    ]


def group_dicom_dir_shallow(dir_path: Path, anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Group direct DICOM (.dcm/.dicom/.pano/.rvg) files inside a single directory (non-recursive)."""
    folder = Path(dir_path)
    if not folder.is_dir():
        return []
    files = [fp for fp in folder.iterdir() if fp.is_file() and fp.suffix.lower() in RADIOLOGY_DICOM_EXTS]
    return _build_series_from_files(files, anonymize=anonymize)


def load_hu_volume(series: DicomSeriesInfo) -> np.ndarray:
    """Stack sorted DICOM slices (or load NIfTI/NRRD 3D volume) into a calibrated float32 volume (Z, Y, X)."""
    if len(series.slice_paths) == 1 and is_nifti_nrrd_path(series.slice_paths[0]):
        vol, _, _ = load_nifti_or_nrrd(series.slice_paths[0])
        return vol
    loaded: list[tuple[float, int, str, np.ndarray]] = []
    for sp in series.slice_paths:
        ds = pydicom.dcmread(str(sp), force=True)
        arr = ds.pixel_array.astype(np.float32)
        slope = _safe_float(getattr(ds, "RescaleSlope", 1.0), 1.0)
        intercept = _safe_float(getattr(ds, "RescaleIntercept", 0.0), 0.0)
        slice_pos = _slice_sort_position(ds)
        inst_num = int(_safe_float(getattr(ds, "InstanceNumber", 0), 0.0))
        loaded.append((slice_pos, inst_num, sp.name, arr * slope + intercept))
    if not loaded:
        raise ValueError("DICOM series contains no readable pixel slices")
    loaded.sort(key=lambda item: (item[0], item[1], item[2]))
    return np.stack([item[3] for item in loaded], axis=0)


def normalize_dicom_roi(roi: dict[str, Any] | None) -> dict[str, float] | None:
    """Validate normalized [0..1] 3D ROI bounds; returns None when full-volume or unset."""
    if not roi or not isinstance(roi, dict):
        return None
    try:
        x0 = max(0.0, min(0.95, float(roi.get("x0", 0.0))))
        x1 = max(x0 + 0.05, min(1.0, float(roi.get("x1", 1.0))))
        y0 = max(0.0, min(0.95, float(roi.get("y0", 0.0))))
        y1 = max(y0 + 0.05, min(1.0, float(roi.get("y1", 1.0))))
        z0 = max(0.0, min(0.95, float(roi.get("z0", 0.0))))
        z1 = max(z0 + 0.05, min(1.0, float(roi.get("z1", 1.0))))
    except Exception:
        return None
    if x0 <= 0.001 and x1 >= 0.999 and y0 <= 0.001 and y1 >= 0.999 and z0 <= 0.001 and z1 >= 0.999:
        return None
    return {"x0": round(x0, 4), "x1": round(x1, 4), "y0": round(y0, 4), "y1": round(y1, 4), "z0": round(z0, 4), "z1": round(z1, 4)}


def crop_volume_to_roi(vol: np.ndarray, roi: dict[str, Any] | None) -> tuple[np.ndarray, tuple[int, int, int]]:
    """Crop a (Z, Y, X) volume using normalized [0..1] ROI bounds and return (sub_vol, (iz0, iy0, ix0))."""
    norm = normalize_dicom_roi(roi)
    if norm is None:
        return vol, (0, 0, 0)
    nz, ny, nx = vol.shape

    def _span(n: int, lo: float, hi: float) -> tuple[int, int]:
        if n <= 1:
            return 0, n
        min_vox = min(4, n)
        a = max(0, min(n - min_vox, int(round(lo * n))))
        b = max(a + min_vox, min(n, int(round(hi * n))))
        return a, b

    iz0, iz1 = _span(nz, norm["z0"], norm["z1"])
    iy0, iy1 = _span(ny, norm["y0"], norm["y1"])
    ix0, ix1 = _span(nx, norm["x0"], norm["x1"])
    return vol[iz0:iz1, iy0:iy1, ix0:ix1], (iz0, iy0, ix0)


def suppress_dental_metal_streaks(
    vol: np.ndarray,
    spacing_mm: tuple[float, float, float],
) -> np.ndarray:
    """Attenuate high-density dental CBCT metal starburst streaks (crowns/implants/amalgams) while preserving cortical bone."""
    if vol.size == 0 or float(vol.max()) < 1800.0:
        return vol
    p95, p992, p9985 = [float(x) for x in np.percentile(vol, [95.0, 99.2, 99.85])]
    v_max = float(vol.max())
    if v_max >= 3000.0 and p95 < 1600.0:
        metal_thresh = max(2400.0, min(p9985, p95 + 0.55 * (v_max - p95)))
    else:
        metal_thresh = max(2500.0, p9985)

    if not np.any(vol >= metal_thresh):
        return vol

    cleaned = vol.astype(np.float32, copy=True)
    min_xy = max(min(float(spacing_mm[1]), float(spacing_mm[2])), 0.1)
    halo_px = max(3, min(14, int(round(3.5 / min_xy))))
    cap_val = max(p992, 1600.0)
    open_struct = np.ones((2, 2), dtype=bool)

    for z in range(cleaned.shape[0]):
        sl = cleaned[z]
        raw_metal = sl >= metal_thresh
        if not np.any(raw_metal):
            continue
        metal_core = ndimage.binary_opening(raw_metal, structure=open_struct)
        if not np.any(metal_core):
            metal_core = raw_metal
        halo = ndimage.binary_dilation(metal_core, iterations=halo_px) & (~metal_core)
        local_med = ndimage.median_filter(np.minimum(sl, cap_val), size=5)
        streak_ceil = np.maximum(local_med + 250.0, p95 * 1.15)
        streak_mask = halo & (sl > streak_ceil)
        if np.any(streak_mask):
            sl[streak_mask] = local_med[streak_mask]
        sl[metal_core] = np.minimum(sl[metal_core], cap_val)
    return cleaned


def load_series_for_bulk_scan(
    slice_file: Path,
    *,
    anonymize: bool = True,
    max_slices: int = 64,
) -> tuple[DicomSeriesInfo, np.ndarray]:
    """Fast, low-RAM volume loader for Phase 2 bulk thumbnailing (4-probe grouping, strided Z, no LRU cache pollution)."""
    fp = Path(slice_file).resolve()
    if not fp.is_file():
        raise FileNotFoundError("Radiology file not found")

    cap = max(8, int(max_slices))
    if is_nifti_nrrd_path(fp):
        vol, spacing_mm, meta = load_nifti_or_nrrd(fp)
        nz_full, ny_full, nx_full = (int(vol.shape[0]), int(vol.shape[1]), int(vol.shape[2]))
        anon_id = str(meta["anon_id"])
        modality = str(meta.get("modality", "NIFTI"))
        matched = DicomSeriesInfo(
            series_uid=anon_id,
            study_uid=anon_id,
            modality=modality,
            series_description=f"{modality} 3D Volume ({nx_full}x{ny_full}x{nz_full})",
            patient_label=anon_id,
            anonymized=True,
            slice_paths=[fp],
            spacing_mm=spacing_mm,
            shape_zyx=(nz_full, ny_full, nx_full),
            spacing_calibrated=bool(meta.get("spacing_calibrated", False)),
            orientation_verified=bool(meta.get("orientation_verified", False)),
            orientation_warning=str(meta.get("orientation_warning", "") or ""),
        )
        if nz_full > cap:
            idxs = np.unique(np.linspace(0, nz_full - 1, cap, dtype=np.int64))
            vol = np.ascontiguousarray(vol[idxs])
        return matched, vol

    if fp.suffix.lower() in (".pano", ".rvg"):
        series_list = _build_series_from_files([fp], anonymize=anonymize)
        if not series_list:
            raise ValueError("Unreadable radiograph file")
        matched = series_list[0]
        return matched, load_hu_volume(matched)

    ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
    target_uid = str(getattr(ds, "SeriesInstanceUID", "") or _fallback_series_uid(fp))
    direct_dcms = [
        p for p in fp.parent.iterdir()
        if p.is_file() and p.suffix.lower() in (".dcm", ".dicom")
    ]
    series_list = _build_series_from_files(direct_dcms, anonymize=anonymize)
    matched = next(
        (
            s for s in series_list
            if s.series_uid == target_uid and any(p.resolve() == fp for p in s.slice_paths)
        ),
        None,
    )
    if matched is None:
        raise ValueError("DICOM series lookup failed")

    nz_full = len(matched.slice_paths)
    if nz_full > cap:
        idx_set = set(np.linspace(0, nz_full - 1, cap, dtype=np.int64).tolist())
        idx_set.add(nz_full // 2)
        sub_paths = [matched.slice_paths[i] for i in sorted(idx_set)]
        sub_series = DicomSeriesInfo(
            series_uid=matched.series_uid,
            study_uid=matched.study_uid,
            modality=matched.modality,
            series_description=matched.series_description,
            patient_label=matched.patient_label,
            anonymized=matched.anonymized,
            slice_paths=sub_paths,
            spacing_mm=matched.spacing_mm,
            shape_zyx=matched.shape_zyx,
            photometric=matched.photometric,
        )
        vol = load_hu_volume(sub_series)
        if matched.shape_zyx[1] <= 0 or matched.shape_zyx[2] <= 0:
            matched.shape_zyx = (nz_full, int(vol.shape[1]), int(vol.shape[2]))
        return matched, vol

    vol = load_hu_volume(matched)
    if matched.shape_zyx[1] <= 0 or matched.shape_zyx[2] <= 0:
        matched.shape_zyx = (nz_full, int(vol.shape[1]), int(vol.shape[2]))
    return matched, vol


def get_cached_series_from_file(
    slice_file: Path,
    *,
    anonymize: bool = True,
) -> tuple[DicomSeriesInfo, np.ndarray]:
    """Resolve the full DICOM series (or NIfTI/NRRD 3D volume) via byte-budgeted LRU cache + single-flight lock + 3s TTL."""
    fp = Path(slice_file).resolve()
    if not fp.is_file():
        raise FileNotFoundError("Radiology file not found")

    if is_nifti_nrrd_path(fp):
        st = fp.stat()
        cache_key: tuple[Any, ...] = (str(fp.parent), fp.name, int(st.st_size), int(st.st_mtime_ns), bool(anonymize))
        with _VOLUME_CACHE_LOCK:
            cached = _VOLUME_LRU_CACHE.get(cache_key)
            if cached is not None:
                _VOLUME_LRU_CACHE.move_to_end(cache_key)
                return cached
        sf_lock = _get_series_load_lock(f"nifti|{fp}|{int(anonymize)}")
        with sf_lock:
            st2 = fp.stat()
            cache_key = (str(fp.parent), fp.name, int(st2.st_size), int(st2.st_mtime_ns), bool(anonymize))
            with _VOLUME_CACHE_LOCK:
                cached = _VOLUME_LRU_CACHE.get(cache_key)
                if cached is not None:
                    _VOLUME_LRU_CACHE.move_to_end(cache_key)
                    return cached
            vol, spacing_mm, meta = load_nifti_or_nrrd(fp)
            nz, ny, nx = (int(vol.shape[0]), int(vol.shape[1]), int(vol.shape[2]))
            anon_id = str(meta["anon_id"])
            modality = str(meta.get("modality", "NIFTI"))
            matched = DicomSeriesInfo(
                series_uid=anon_id,
                study_uid=anon_id,
                modality=modality,
                series_description=f"{modality} 3D Volume ({nx}x{ny}x{nz})",
                patient_label=anon_id,
                anonymized=True,
                slice_paths=[fp],
                spacing_mm=spacing_mm,
                shape_zyx=(nz, ny, nx),
                spacing_calibrated=bool(meta.get("spacing_calibrated", False)),
                orientation_verified=bool(meta.get("orientation_verified", False)),
                orientation_warning=str(meta.get("orientation_warning", "") or ""),
            )
            with _VOLUME_CACHE_LOCK:
                _cache_put_locked(cache_key, (matched, vol))
            return matched, vol

    sf_lock = _get_series_load_lock(f"dicom|{fp.parent}|{int(anonymize)}")
    with sf_lock:
        matched: DicomSeriesInfo | None = None
        is_single_2d = fp.suffix.lower() in (".pano", ".rvg")
        dir_ttl_key = (str(fp.parent), bool(anonymize))
        if not is_single_2d:
            now = time.monotonic()
            with _VOLUME_CACHE_LOCK:
                ttl_entry = _DIR_SERIES_TTL_CACHE.get(dir_ttl_key)
                if ttl_entry is not None and (now - ttl_entry[0]) < _FINGERPRINT_TTL_SEC:
                    matched = next(
                        (s for s in ttl_entry[1] if any(p.resolve() == fp for p in s.slice_paths)),
                        None,
                    )

        if matched is None:
            ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
            if is_single_2d:
                target_uid = str(
                    getattr(ds, "SOPInstanceUID", "")
                    or getattr(ds, "SeriesInstanceUID", "")
                    or _fallback_series_uid(fp)
                )
                series_list = _build_series_from_files([fp], anonymize=anonymize)
            else:
                target_uid = str(getattr(ds, "SeriesInstanceUID", "") or _fallback_series_uid(fp))
                series_list = group_dicom_dir_shallow(fp.parent, anonymize=anonymize)
                with _VOLUME_CACHE_LOCK:
                    _DIR_SERIES_TTL_CACHE[dir_ttl_key] = (time.monotonic(), series_list)
            matched = next(
                (
                    s for s in series_list
                    if s.series_uid == target_uid and any(p.resolve() == fp for p in s.slice_paths)
                ),
                None,
            )
            if matched is None:
                raise ValueError("DICOM series lookup failed")

        member_sig: list[tuple[str, int, int]] = []
        for sp in matched.slice_paths:
            sp_res = sp.resolve()
            st_m = sp_res.stat()
            member_sig.append((str(sp_res), int(st_m.st_mtime_ns), int(st_m.st_size)))
        member_hash = hashlib.blake2b(
            repr(member_sig).encode("utf-8", errors="ignore"),
            digest_size=16,
        ).hexdigest()
        cache_key = (
            str(fp.parent),
            matched.series_uid,
            len(matched.slice_paths),
            member_hash,
            bool(anonymize),
        )
        with _VOLUME_CACHE_LOCK:
            cached = _VOLUME_LRU_CACHE.get(cache_key)
            if cached is not None:
                _VOLUME_LRU_CACHE.move_to_end(cache_key)
                return cached

        vol = load_hu_volume(matched)
        with _VOLUME_CACHE_LOCK:
            _cache_put_locked(cache_key, (matched, vol))
        return matched, vol


def _apply_hu_window(
    slice_2d: np.ndarray,
    wl: float,
    ww: float,
    *,
    sharpness: float = 0.0,
    metal_guard: bool = True,
    spacing_yx: tuple[float, float] | None = None,
    invert: bool = False,
) -> Image.Image:
    wl_s = _safe_float(wl, 800.0)
    ww_s = max(_safe_float(ww, 2500.0), 1e-4)
    low = wl_s - ww_s * 0.5
    high = wl_s + ww_s * 0.5
    arr = np.asarray(slice_2d, dtype=np.float32)
    if not np.all(np.isfinite(arr)):
        arr = np.nan_to_num(arr, nan=low, posinf=high, neginf=low)
    norm = np.clip((arr - low) / max(high - low, 1e-4), 0.0, 1.0)
    if invert:
        norm = (1.0 - norm).astype(np.float32, copy=False)
    sharp = _clamp_sharpness(sharpness)
    if sharp > 0.0:
        norm = apply_dental_slice_sharpness_f32(
            norm,
            strength=sharp,
            metal_guard=metal_guard,
            spacing_yx=spacing_yx,
        )
    u8 = np.rint(np.clip(norm, 0.0, 1.0) * 255.0).astype(np.uint8)
    return Image.fromarray(u8, mode="L").convert("RGB")


def _render_mpr_orthoslices_image(
    series: DicomSeriesInfo,
    vol: np.ndarray,
    window_center: float = 800.0,
    window_width: float = 2500.0,
    size: int = 512,
    *,
    sharpness: float = 0.0,
    metal_guard: bool = True,
) -> Image.Image:
    window_center = _safe_float(window_center, 800.0)
    window_width = max(1.0, _safe_float(window_width, 2500.0))
    nz, ny, nx = vol.shape
    dz, dy, dx = series.spacing_mm
    is_mono1 = str(getattr(series, "photometric", "MONOCHROME2")).upper() == "MONOCHROME1"
    canvas = Image.new("RGB", (size, size), (10, 13, 22))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("segoeui.ttf", 14)
    except Exception:
        font = ImageFont.load_default()

    # Dedicated widescreen clinical card for 2D Panoramic (.pano / PX) & Intra-Oral (.rvg / IO) radiographs
    if nz == 1:
        im2d = _apply_hu_window(
            vol[0, :, :],
            window_center,
            window_width,
            sharpness=sharpness,
            metal_guard=metal_guard,
            spacing_yx=(dy, dx),
            invert=is_mono1,
        )
        box_w = size - 16
        box_h = int(size * 0.74)
        aspect = max(nx, 1) / max(ny, 1)
        if (box_w / max(box_h, 1)) >= aspect:
            th = box_h
            tw = max(32, int(round(th * aspect)))
        else:
            tw = box_w
            th = max(32, int(round(tw / aspect)))
        im_fit = im2d.resize((tw, th), Image.Resampling.BILINEAR)
        ox = (size - tw) // 2
        oy = 8 + (box_h - th) // 2
        canvas.paste(im_fit, (ox, oy))
        draw.rectangle((ox, oy, ox + tw, oy + th), outline=(56, 189, 248))
        info_y = int(size * 0.78)
        draw.text((14, info_y), f"Modality: {series.modality} (2D) · Patient: {series.patient_label}", fill=(56, 189, 248), font=font)
        draw.text((14, info_y + 24), f"Resolution: {nx}x{ny} px · WL/WW: {int(window_center)} / {int(window_width)}", fill=(226, 232, 240), font=font)
        return canvas

    axial = _apply_hu_window(
        vol[nz // 2, :, :],
        window_center,
        window_width,
        sharpness=sharpness,
        metal_guard=metal_guard,
        spacing_yx=(dy, dx),
        invert=is_mono1,
    )
    coronal = _apply_hu_window(
        vol[:, ny // 2, :][::-1, :],
        window_center,
        window_width,
        sharpness=sharpness,
        metal_guard=metal_guard,
        spacing_yx=(dz, dx),
        invert=is_mono1,
    )
    sagittal = _apply_hu_window(
        vol[:, :, nx // 2][::-1, :],
        window_center,
        window_width,
        sharpness=sharpness,
        metal_guard=metal_guard,
        spacing_yx=(dz, dy),
        invert=is_mono1,
    )

    half = size // 2
    cell = max(16, half - 4)

    panels = [
        ("Axial", axial, (0, 0), max(nx * dx, 1e-3), max(ny * dy, 1e-3)),
        ("Coronal", coronal, (half, 0), max(nx * dx, 1e-3), max(nz * dz, 1e-3)),
        ("Sagittal", sagittal, (0, half), max(ny * dy, 1e-3), max(nz * dz, 1e-3)),
    ]
    for label, im, (ox, oy), phys_w, phys_h in panels:
        aspect = phys_w / phys_h
        if aspect >= 1.0:
            tw = cell
            th = max(8, int(round(cell / aspect)))
        else:
            th = cell
            tw = max(8, int(round(cell * aspect)))
        im_fit = im.resize((tw, th), Image.Resampling.BILINEAR)
        px = ox + 2 + (cell - tw) // 2
        py = oy + 2 + (cell - th) // 2
        canvas.paste(im_fit, (px, py))
        draw.rectangle((ox + 2, oy + 2, ox + half - 2, oy + half - 2), outline=(56, 189, 248))
        draw.text((ox + 8, oy + 6), label, fill=(56, 189, 248), font=font)

    disp_nz = int(series.shape_zyx[0]) if series.shape_zyx[0] > 0 else nz
    disp_ny = int(series.shape_zyx[1]) if series.shape_zyx[1] > 0 else ny
    disp_nx = int(series.shape_zyx[2]) if series.shape_zyx[2] > 0 else nx
    finite_vol = vol[np.isfinite(vol)]
    hu_min_disp = int(finite_vol.min()) if finite_vol.size else 0
    hu_max_disp = int(finite_vol.max()) if finite_vol.size else 0
    mx, my = half + 12, half + 14
    info_lines = [
        f"Modality: {series.modality}",
        f"Patient: {series.patient_label}",
        f"Volume: {disp_nx}x{disp_ny}x{disp_nz}",
        f"Voxel: {series.spacing_mm[2]:.2f}x{series.spacing_mm[1]:.2f}x{series.spacing_mm[0]:.2f} mm",
        f"WL/WW: {int(window_center)} / {int(window_width)} HU",
        f"HU range: {hu_min_disp} .. {hu_max_disp}",
    ]
    for i, line in enumerate(info_lines):
        draw.text((mx, my + i * 24), line, fill=(226, 232, 240), font=font)
    return canvas


def render_mpr_orthoslices_png_bytes(
    series: DicomSeriesInfo,
    vol: np.ndarray,
    window_center: float = 800.0,
    window_width: float = 2500.0,
    size: int = 512,
    *,
    fast_save: bool = False,
    sharpness: float = 0.0,
    metal_guard: bool = True,
) -> bytes:
    """Render a 2x2 MPR preview directly into PNG bytes."""
    im = _render_mpr_orthoslices_image(
        series,
        vol,
        window_center=window_center,
        window_width=window_width,
        size=size,
        sharpness=sharpness,
        metal_guard=metal_guard,
    )
    buf = io.BytesIO()
    if fast_save:
        im.save(buf, format="PNG", compress_level=1)
    else:
        im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_mpr_orthoslices_png(
    series: DicomSeriesInfo,
    out_png: Path,
    window_center: float = 800.0,
    window_width: float = 2500.0,
    size: int = 512,
    *,
    sharpness: float = 0.0,
    metal_guard: bool = True,
) -> Path:
    """Render a 2x2 MPR (Axial, Coronal, Sagittal + HU metadata) PNG preview."""
    vol = load_hu_volume(series)
    canvas = _render_mpr_orthoslices_image(
        series,
        vol,
        window_center=window_center,
        window_width=window_width,
        size=size,
        sharpness=sharpness,
        metal_guard=metal_guard,
    )
    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png, format="PNG", optimize=True)
    return out_png


def render_single_mpr_slice_png_bytes(
    series: DicomSeriesInfo,
    vol: np.ndarray,
    *,
    plane: str = "axial",
    index: int | None = None,
    wl: float = 800.0,
    ww: float = 2500.0,
    size: int = 360,
    roi: dict[str, Any] | None = None,
    sharpness: float = 0.0,
    metal_guard: bool = True,
) -> bytes:
    """Render a single calibrated Axial/Coronal/Sagittal MPR slice preserving physical mm aspect ratio."""
    wl = _safe_float(wl, 800.0)
    ww = max(1.0, _safe_float(ww, 2500.0))
    nz, ny, nx = vol.shape
    dz, dy, dx = series.spacing_mm
    p = str(plane or "axial").strip().lower()

    if p == "coronal":
        idx = (ny // 2) if index is None else max(0, min(ny - 1, int(index)))
        sl = vol[:, idx, :][::-1, :]
        phys_w, phys_h = max(nx * dx, 1e-3), max(nz * dz, 1e-3)
        spacing_yx = (dz, dx)
        label = f"Coronal Y {idx + 1}/{ny}"
    elif p == "sagittal":
        idx = (nx // 2) if index is None else max(0, min(nx - 1, int(index)))
        sl = vol[:, :, idx][::-1, :]
        phys_w, phys_h = max(ny * dy, 1e-3), max(nz * dz, 1e-3)
        spacing_yx = (dz, dy)
        label = f"Sagittal X {idx + 1}/{nx}"
    else:
        idx = (nz // 2) if index is None else max(0, min(nz - 1, int(index)))
        sl = vol[idx, :, :]
        phys_w, phys_h = max(nx * dx, 1e-3), max(ny * dy, 1e-3)
        spacing_yx = (dy, dx)
        label = f"Axial Z {idx + 1}/{nz}"

    is_mono1 = str(getattr(series, "photometric", "MONOCHROME2")).upper() == "MONOCHROME1"
    im = _apply_hu_window(
        sl,
        wl,
        ww,
        sharpness=sharpness,
        metal_guard=metal_guard,
        spacing_yx=spacing_yx,
        invert=is_mono1,
    )
    aspect = phys_w / phys_h
    pad = 8
    inner = max(64, int(size) - pad * 2)
    if aspect >= 1.0:
        tw, th = inner, max(16, int(round(inner / aspect)))
    else:
        th, tw = inner, max(16, int(round(inner * aspect)))

    im_fit = im.resize((tw, th), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (size, size), (10, 13, 22))
    ox = (size - tw) // 2
    oy = (size - th) // 2
    canvas.paste(im_fit, (ox, oy))

    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("segoeui.ttf", 12)
    except Exception:
        font = ImageFont.load_default()
    draw.rectangle((1, 1, size - 2, size - 2), outline=(56, 189, 248))

    # Draw live 3D ROI crop box overlay when active
    norm_roi = normalize_dicom_roi(roi)
    if norm_roi is not None:
        if p == "coronal":
            rx0, rx1 = ox + int(round(norm_roi["x0"] * tw)), ox + int(round(norm_roi["x1"] * tw))
            ry0, ry1 = oy + int(round((1.0 - norm_roi["z1"]) * th)), oy + int(round((1.0 - norm_roi["z0"]) * th))
        elif p == "sagittal":
            rx0, rx1 = ox + int(round(norm_roi["y0"] * tw)), ox + int(round(norm_roi["y1"] * tw))
            ry0, ry1 = oy + int(round((1.0 - norm_roi["z1"]) * th)), oy + int(round((1.0 - norm_roi["z0"]) * th))
        else:
            rx0, rx1 = ox + int(round(norm_roi["x0"] * tw)), ox + int(round(norm_roi["x1"] * tw))
            ry0, ry1 = oy + int(round(norm_roi["y0"] * th)), oy + int(round(norm_roi["y1"] * th))
        draw.rectangle((rx0, ry0, rx1, ry1), outline=(16, 185, 129), width=2)

    draw.text((8, 6), f"{label} · WL {int(wl)} / WW {int(ww)}", fill=(56, 189, 248), font=font)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def render_single_mpr_slice_raw16_png_bytes(
    series: DicomSeriesInfo,
    vol: np.ndarray,
    *,
    plane: str = "axial",
    index: int | None = None,
    wl: float = 800.0,
    ww: float = 2500.0,
) -> bytes:
    """Encode a lossless 16-bit (`rg8_u16_be`: R=MSB, G=LSB) MPR slice PNG for WebGL2 GPU enhancement."""
    wl = _safe_float(wl, 800.0)
    ww = max(1.0, _safe_float(ww, 2500.0))
    nz, ny, nx = vol.shape
    p = str(plane or "axial").strip().lower()

    if p == "coronal":
        idx = (ny // 2) if index is None else max(0, min(ny - 1, int(index)))
        sl = vol[:, idx, :][::-1, :]
    elif p == "sagittal":
        idx = (nx // 2) if index is None else max(0, min(nx - 1, int(index)))
        sl = vol[:, :, idx][::-1, :]
    else:
        idx = (nz // 2) if index is None else max(0, min(nz - 1, int(index)))
        sl = vol[idx, :, :]

    arr = np.asarray(sl, dtype=np.float32)
    low = wl - ww * 0.5
    high = wl + ww * 0.5
    norm = np.clip((np.nan_to_num(arr, nan=low) - low) / max(high - low, 1e-4), 0.0, 1.0)
    if str(getattr(series, "photometric", "MONOCHROME2")).upper() == "MONOCHROME1":
        norm = 1.0 - norm
    u16 = np.rint(norm * 65535.0).astype(np.uint16)
    h, w = u16.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[:, :, 0] = (u16 >> 8).astype(np.uint8)
    rgba[:, :, 1] = (u16 & 0xFF).astype(np.uint8)
    rgba[:, :, 3] = 255
    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def render_volume_raycast_png(
    file_path: Path,
    *,
    mode: str = "composite",
    azimuth_deg: float = 35.0,
    elevation_deg: float = 20.0,
    wl: float = 300.0,
    ww: float = 1500.0,
    roi: dict[str, Any] | None = None,
    suppress_metal: bool = False,
    max_dim: int = 192,
    sharpness: float = 0.0,
    metal_guard: bool = True,
) -> bytes:
    """Fast orthographic 3D volume raycaster supporting 'mip' and translucent 'composite' PNG previews (<250 ms)."""
    series, vol = get_cached_series_from_file(Path(file_path), anonymize=True)
    vol, _ = crop_volume_to_roi(vol, roi)
    if suppress_metal:
        vol = suppress_dental_metal_streaks(vol, series.spacing_mm)

    out_dim = max(64, min(512, int(max_dim)))
    mode_norm = str(mode or "composite").strip().lower()
    if mode_norm not in ("mip", "composite"):
        mode_norm = "composite"
    sharp = _clamp_sharpness(sharpness)

    nz, ny, nx = vol.shape
    wl_s = _safe_float(wl, 300.0)
    ww_s = max(_safe_float(ww, 1500.0), 1e-4)
    low = wl_s - ww_s * 0.5
    inv_span = 1.0 / ww_s
    is_mono1 = str(getattr(series, "photometric", "MONOCHROME2")).upper() == "MONOCHROME1"

    # Graceful fallback for single-slice 2D radiographs (.pano / .rvg)
    if nz <= 1:
        _, dy2, dx2 = series.spacing_mm
        im2d = _apply_hu_window(
            vol[0, :, :],
            wl_s,
            ww_s,
            sharpness=sharp,
            metal_guard=metal_guard,
            spacing_yx=(dy2, dx2),
            invert=is_mono1,
        )
        im_fit = im2d.resize((out_dim, out_dim), Image.Resampling.BILINEAR)
        draw = ImageDraw.Draw(im_fit)
        draw.rectangle((0, 0, out_dim - 1, out_dim - 1), outline=(56, 189, 248))
        buf = io.BytesIO()
        im_fit.save(buf, format="PNG")
        return buf.getvalue()

    dz, dy, dx = (max(float(s), 1e-3) for s in series.spacing_mm)
    work_hw = min(out_dim, 128)
    work_d = min(out_dim, 96)

    # Stride-subsample very large volumes so affine_transform stays well under 100 ms
    sz = max(1, nz // (work_hw * 2))
    sy = max(1, ny // (work_hw * 2))
    sx = max(1, nx // (work_hw * 2))
    vol_sub = np.array(vol[::sz, ::sy, ::sx], dtype=np.float32, copy=True)
    if not np.all(np.isfinite(vol_sub)):
        vol_sub = np.nan_to_num(vol_sub, nan=low, posinf=float(wl_s + ww_s * 0.5), neginf=low)
    vol_norm = np.clip((vol_sub - low) * inv_span, 0.0, 1.0).astype(np.float32, copy=False)
    if is_mono1:
        vol_norm = (1.0 - vol_norm).astype(np.float32, copy=False)
    dz_s, dy_s, dx_s = dz * sz, dy * sy, dx * sx
    snz, sny, snx = vol_norm.shape

    az_deg = _safe_float(azimuth_deg, 35.0)
    el_deg = _safe_float(elevation_deg, 20.0)
    az = math.radians(az_deg)
    el = math.radians(el_deg)
    cos_az, sin_az = math.cos(az), math.sin(az)
    cos_el, sin_el = math.cos(el), math.sin(el)

    # Orthonormal camera basis in physical (x, y, z) space
    ux, uy, uz = -sin_az, cos_az, 0.0
    vx, vy, vz = -sin_el * cos_az, -sin_el * sin_az, cos_el
    wx, wy, wz = -cos_el * cos_az, -cos_el * sin_az, -sin_el

    diag = math.sqrt((snx * dx_s) ** 2 + (sny * dy_s) ** 2 + (snz * dz_s) ** 2)
    extent = max(diag, 1e-3)
    step_xy = extent / max(work_hw - 1, 1)
    step_d = extent / max(work_d - 1, 1)

    mat = np.array(
        [
            [wz * step_d / dz_s, -vz * step_xy / dz_s, uz * step_xy / dz_s],
            [wy * step_d / dy_s, -vy * step_xy / dy_s, uy * step_xy / dy_s],
            [wx * step_d / dx_s, -vx * step_xy / dx_s, ux * step_xy / dx_s],
        ],
        dtype=np.float64,
    )
    center_in = np.array([(snz - 1) * 0.5, (sny - 1) * 0.5, (snx - 1) * 0.5], dtype=np.float64)
    center_out = np.array([(work_d - 1) * 0.5, (work_hw - 1) * 0.5, (work_hw - 1) * 0.5], dtype=np.float64)
    offset = center_in - mat @ center_out

    sampled = ndimage.affine_transform(
        vol_norm,
        matrix=mat,
        offset=offset,
        output_shape=(work_d, work_hw, work_hw),
        order=1,
        mode="constant",
        cval=0.0,
    )
    if not np.all(np.isfinite(sampled)):
        sampled = np.nan_to_num(sampled, nan=0.0, posinf=1.0, neginf=0.0)

    if mode_norm == "mip":
        t = np.clip(np.max(sampled, axis=0), 0.0, 1.0).astype(np.float32)
        if sharp > 0.0:
            t = apply_dental_slice_sharpness_f32(t, strength=sharp, metal_guard=metal_guard)
        t = np.nan_to_num(t, nan=0.0, posinf=1.0, neginf=0.0)
        bg = np.array([10.0, 13.0, 22.0], dtype=np.float32)
        rgb = np.empty((work_hw, work_hw, 3), dtype=np.uint8)
        rgb[..., 0] = np.rint(np.clip(bg[0] + t * (245.0 - bg[0]), 0.0, 255.0)).astype(np.uint8)
        rgb[..., 1] = np.rint(np.clip(bg[1] + t * (248.0 - bg[1]), 0.0, 255.0)).astype(np.uint8)
        rgb[..., 2] = np.rint(np.clip(bg[2] + np.minimum(1.0, t * 1.06) * (255.0 - bg[2]), 0.0, 255.0)).astype(np.uint8)
    else:
        acc_r = np.zeros((work_hw, work_hw), dtype=np.float32)
        acc_g = np.zeros((work_hw, work_hw), dtype=np.float32)
        acc_b = np.zeros((work_hw, work_hw), dtype=np.float32)
        trans = np.ones((work_hw, work_hw), dtype=np.float32)
        step_scale = 96.0 / max(float(work_d), 1.0)

        for k in range(work_d):
            if float(trans.max()) < 0.015:
                break
            t = np.clip(sampled[k], 0.0, 1.0)
            active = t > 0.06
            if not np.any(active):
                continue

            # Soft-tissue (0.06..0.44) -> translucent warm amber/coral; bone (>=0.44) -> ivory/enamel
            soft_w = np.clip((t - 0.06) / 0.38, 0.0, 1.0)
            bone_w = np.clip((t - 0.44) / 0.56, 0.0, 1.0)
            alpha = np.where(
                bone_w > 0.0,
                0.08 + 0.52 * (bone_w ** 1.35),
                0.055 * (soft_w ** 1.2),
            )
            alpha = np.clip(alpha * step_scale, 0.0, 0.92)
            alpha = np.where(active, alpha, 0.0)

            # Subtle front-to-back depth cue for 3D legibility
            depth_shade = 1.0 - 0.28 * (k / max(work_d - 1, 1))
            cr = (0.76 * (1.0 - bone_w) + 0.96 * bone_w) * depth_shade
            cg = (0.39 * (1.0 - bone_w) + 0.91 * bone_w) * depth_shade
            cb = (0.33 * (1.0 - bone_w) + 0.80 * bone_w) * depth_shade

            w = trans * alpha
            acc_r += w * cr
            acc_g += w * cg
            acc_b += w * cb
            trans *= 1.0 - alpha

        r_f = np.clip(np.nan_to_num(acc_r + trans * (10.0 / 255.0), nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0).astype(np.float32)
        g_f = np.clip(np.nan_to_num(acc_g + trans * (13.0 / 255.0), nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0).astype(np.float32)
        b_f = np.clip(np.nan_to_num(acc_b + trans * (22.0 / 255.0), nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0).astype(np.float32)
        if sharp > 0.0:
            lum = (0.299 * r_f + 0.587 * g_f + 0.114 * b_f).astype(np.float32)
            lum_sharp = apply_dental_slice_sharpness_f32(lum, strength=sharp, metal_guard=metal_guard)
            diff = lum_sharp - lum
            r_f = np.clip(r_f + diff, 0.0, 1.0)
            g_f = np.clip(g_f + diff, 0.0, 1.0)
            b_f = np.clip(b_f + diff, 0.0, 1.0)

        rgb = np.empty((work_hw, work_hw, 3), dtype=np.uint8)
        rgb[..., 0] = np.rint(np.nan_to_num(r_f, nan=0.0, posinf=1.0, neginf=0.0) * 255.0).astype(np.uint8)
        rgb[..., 1] = np.rint(np.nan_to_num(g_f, nan=0.0, posinf=1.0, neginf=0.0) * 255.0).astype(np.uint8)
        rgb[..., 2] = np.rint(np.nan_to_num(b_f, nan=0.0, posinf=1.0, neginf=0.0) * 255.0).astype(np.uint8)

    im = Image.fromarray(rgb, mode="RGB")
    if work_hw != out_dim:
        im = im.resize((out_dim, out_dim), Image.Resampling.BILINEAR)

    draw = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype("segoeui.ttf", 11)
    except Exception:
        font = ImageFont.load_default()
    draw.rectangle((0, 0, out_dim - 1, out_dim - 1), outline=(56, 189, 248))
    tag = "3D MIP" if mode_norm == "mip" else "3D Composite"
    draw.text((6, 5), f"{tag} · Az {int(round(az_deg))}° El {int(round(el_deg))}°", fill=(56, 189, 248), font=font)

    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def extract_dicom_isosurface_glb(
    series: DicomSeriesInfo,
    out_glb: Path,
    threshold_hu: float = 350.0,
    vol: np.ndarray | None = None,
    *,
    roi: dict[str, Any] | None = None,
    reduce_metal: bool = False,
) -> dict[str, Any]:
    """Reconstruct a 3D bone/dental anatomical surface mesh via Marching Cubes and export binary GLB."""
    volume = vol if vol is not None else load_hu_volume(series)
    volume, _ = crop_volume_to_roi(volume, roi)
    if reduce_metal:
        volume = suppress_dental_metal_streaks(volume, series.spacing_mm)
    if volume.shape[0] < 2 or volume.shape[1] < 2 or volume.shape[2] < 2:
        raise ValueError("At least 2x2x2 voxels are required for 3D isosurface reconstruction")

    padded = np.pad(volume, pad_width=1, mode="constant", constant_values=-1000.0)
    mc_step = max(1, math.ceil(max(volume.shape) / 180))
    verts, faces, _, _ = marching_cubes(
        padded,
        level=float(threshold_hu),
        spacing=series.spacing_mm,
        step_size=mc_step,
    )
    verts_xyz = verts[:, [2, 1, 0]]
    mesh = trimesh.Trimesh(vertices=verts_xyz, faces=faces, process=False)
    mesh.visual.face_colors = np.tile(np.array([235, 224, 200, 255], dtype=np.uint8), (len(faces), 1))

    out_glb.parent.mkdir(parents=True, exist_ok=True)
    glb_bytes = trimesh.Scene(mesh).export(file_type="glb")
    out_glb.write_bytes(glb_bytes)
    extents = mesh.extents
    return {
        "glb_path": str(out_glb),
        "threshold_hu": threshold_hu,
        "vertex_count": int(len(mesh.vertices)),
        "face_count": int(len(mesh.faces)),
        "dim_x": round(float(extents[0]), 2),
        "dim_y": round(float(extents[1]), 2),
        "dim_z": round(float(extents[2]), 2),
    }


def export_webgl_volume_brick(
    file_path: Path,
    *,
    max_dim: int = 128,
    wl: float | None = None,
    ww: float | None = None,
    roi: dict[str, float] | None = None,
    suppress_metal: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Export a compact WebGL2 3D texture brick (28-byte LE PV3V header + uint8 (nz, ny, nx) voxels <= 2.1 MB)."""
    series, vol = get_cached_series_from_file(Path(file_path), anonymize=True)
    vol, _ = crop_volume_to_roi(vol, roi)
    if suppress_metal:
        vol = suppress_dental_metal_streaks(vol, series.spacing_mm)

    if wl is None or ww is None:
        presets, rec_key = compute_dynamic_window_presets(series, vol)
        if wl is None:
            wl = float(presets[rec_key]["wl"])
        if ww is None:
            ww = float(presets[rec_key]["ww"])
    wl_s = _safe_float(wl, 300.0)
    ww_s = max(_safe_float(ww, 1500.0), 1e-4)
    low = wl_s - ww_s * 0.5
    high = wl_s + ww_s * 0.5

    cap_dim = max(4, min(128, int(max_dim)))
    nz, ny, nx = (int(vol.shape[0]), int(vol.shape[1]), int(vol.shape[2]))
    dz, dy, dx = (max(float(s), 1e-4) for s in series.spacing_mm)

    vol_f32 = np.array(vol, dtype=np.float32, copy=True)
    if not np.all(np.isfinite(vol_f32)):
        vol_f32 = np.nan_to_num(vol_f32, nan=low, posinf=high, neginf=low)

    longest = max(nz, ny, nx, 1)
    if longest > cap_dim:
        scale = cap_dim / float(longest)
        tz = max(1, min(cap_dim, int(round(nz * scale))))
        ty = max(1, min(cap_dim, int(round(ny * scale))))
        tx = max(1, min(cap_dim, int(round(nx * scale))))
        vol_res = ndimage.zoom(
            vol_f32,
            (tz / float(nz), ty / float(ny), tx / float(nx)),
            order=1,
        )
        sz_mm = dz * (nz / float(vol_res.shape[0]))
        sy_mm = dy * (ny / float(vol_res.shape[1]))
        sx_mm = dx * (nx / float(vol_res.shape[2]))
    else:
        vol_res = vol_f32
        sz_mm, sy_mm, sx_mm = dz, dy, dx

    nz_out, ny_out, nx_out = (int(vol_res.shape[0]), int(vol_res.shape[1]), int(vol_res.shape[2]))
    if not np.all(np.isfinite(vol_res)):
        vol_res = np.nan_to_num(vol_res, nan=low, posinf=high, neginf=low)
    norm = np.clip((vol_res - low) / max(high - low, 1e-4), 0.0, 1.0)
    if str(getattr(series, "photometric", "MONOCHROME2")).upper() == "MONOCHROME1":
        norm = 1.0 - norm
    u8 = np.ascontiguousarray(np.rint(norm * 255.0).astype(np.uint8))

    header = b"PV3V" + struct.pack(
        "<IIIfff",
        nx_out,
        ny_out,
        nz_out,
        float(sx_mm),
        float(sy_mm),
        float(sz_mm),
    )
    payload = header + u8.tobytes(order="C")

    meta: dict[str, Any] = {
        "magic": "PV3V",
        "dims_xyz": [nx_out, ny_out, nz_out],
        "shape_zyx": [nz_out, ny_out, nx_out],
        "spacing_mm_xyz": [round(float(sx_mm), 4), round(float(sy_mm), 4), round(float(sz_mm), 4)],
        "wl": round(float(wl_s), 1),
        "ww": round(float(ww_s), 1),
        "byte_length": len(payload),
        "modality": series.modality,
        "patient_label": series.patient_label,
    }
    return payload, meta
