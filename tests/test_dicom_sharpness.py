"""Comprehensive unit & API tests for 2D/3D CBCT sharpness, metal halo guard, and Astra P0/P1 backend fixes."""

from __future__ import annotations

import io
import json
import os
import threading
import urllib.request
from pathlib import Path

import numpy as np
import pydicom
import pytest
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid
from scipy import ndimage

from backend.classifier import BUILTIN_THEMES, THEME_COLORS
from backend.dicom_engine import (
    _apply_hu_window,
    _safe_float,
    apply_dental_slice_sharpness_f32,
    compute_dynamic_window_presets,
    export_webgl_volume_brick,
    get_cached_series_from_file,
    load_hu_volume,
    load_series_for_bulk_scan,
    render_mpr_orthoslices_png_bytes,
    render_single_mpr_slice_png_bytes,
    render_volume_raycast_png,
)
from backend.nifti_nrrd_loader import write_stripped_nrrd
from backend.server import create_server
from backend.thumbnails import DEFAULT_DICOM_THUMB_SHARPNESS, render_dicom_mpr_thumbnail
from tests.test_dicom_engine import _write_synthetic_dental_cbct_series


def _laplacian_variance(img_f32: np.ndarray) -> float:
    lap = ndimage.laplace(img_f32.astype(np.float64))
    return float(np.var(lap))


def _make_trabecular_slice(size: int = 96) -> np.ndarray:
    """Create a realistic normalized [0, 1] CBCT-like trabecular bone phantom."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    img = np.full((size, size), 0.15, dtype=np.float32)
    # Soft trabecular sinusoidal meshwork + cortical border
    bone_mask = ((xx - size * 0.5) ** 2 + (yy - size * 0.5) ** 2) <= (size * 0.34) ** 2
    trab = 0.45 + 0.12 * np.sin(xx * 0.55) * np.cos(yy * 0.55) + 0.06 * np.sin((xx + yy) * 0.35)
    img[bone_mask] = trab[bone_mask]
    # Smooth slightly to simulate CBCT PSF blur
    return ndimage.gaussian_filter(img, sigma=1.1).astype(np.float32)


def test_sharpness_zero_is_exact_noop() -> None:
    src = _make_trabecular_slice(64)
    src_copy = src.copy()
    out = apply_dental_slice_sharpness_f32(src, strength=0.0)
    assert out.dtype == np.float32
    assert np.array_equal(out, src)
    assert np.array_equal(src, src_copy)
    assert out is not src


def test_sharpness_65_increases_trabecular_contrast_and_stays_bounded() -> None:
    src = _make_trabecular_slice(96)
    var_before = _laplacian_variance(src)

    out = apply_dental_slice_sharpness_f32(src, strength=65.0)
    var_after = _laplacian_variance(out)

    assert out.dtype == np.float32
    assert np.all(np.isfinite(out))
    assert float(out.min()) >= 0.0
    assert float(out.max()) <= 1.0
    assert var_after > var_before * 1.25


def test_sharpness_sanitizes_nan_and_inf_inputs() -> None:
    src = _make_trabecular_slice(64)
    src[10, 10] = np.nan
    src[20, 20] = np.inf
    src[30, 30] = -np.inf

    out = apply_dental_slice_sharpness_f32(src, strength=65.0)
    assert out.dtype == np.float32
    assert np.all(np.isfinite(out))
    assert float(out.min()) >= 0.0
    assert float(out.max()) <= 1.0

    # Non-finite strength safely treated as 0 (no-op after sanitization)
    out_nan_s = apply_dental_slice_sharpness_f32(src, strength=float("nan"))
    assert np.all(np.isfinite(out_nan_s))


def test_metal_guard_suppresses_mach_halo_overshoot() -> None:
    """Bright metallic implant (>=0.92) next to soft bone must show less negative Mach-halo dip when metal_guard=True."""
    size = 80
    src = np.full((size, size), 0.35, dtype=np.float32)
    # Metallic crown/implant core >= 0.96
    src[34:46, 34:46] = 0.98

    out_guarded = apply_dental_slice_sharpness_f32(src, strength=85.0, metal_guard=True)
    out_unguarded = apply_dental_slice_sharpness_f32(src, strength=85.0, metal_guard=False)

    # Ring immediately outside the metallic core (where Mach-band negative overshoot appears)
    core = np.zeros((size, size), dtype=bool)
    core[34:46, 34:46] = True
    ring = ndimage.binary_dilation(core, iterations=3) & (~core)

    dip_guarded = float(0.35 - out_guarded[ring].min())
    dip_unguarded = float(0.35 - out_unguarded[ring].min())

    assert np.all(np.isfinite(out_guarded))
    assert np.all(np.isfinite(out_unguarded))
    assert dip_unguarded > 0.01
    assert dip_guarded < dip_unguarded * 0.45


def test_anisotropic_spacing_yx_awareness() -> None:
    src = _make_trabecular_slice(80)
    out_iso = apply_dental_slice_sharpness_f32(src, strength=65.0, spacing_yx=(0.5, 0.5))
    out_aniso = apply_dental_slice_sharpness_f32(src, strength=65.0, spacing_yx=(5.0, 0.5))
    out_bad_sp = apply_dental_slice_sharpness_f32(src, strength=65.0, spacing_yx=(0.0, float("nan")))

    for arr in (out_iso, out_aniso, out_bad_sp):
        assert arr.dtype == np.float32
        assert np.all(np.isfinite(arr))
        assert float(arr.min()) >= 0.0 and float(arr.max()) <= 1.0

    # Anisotropic spacing must alter the filter response compared to isotropic spacing
    assert float(np.max(np.abs(out_iso - out_aniso))) > 1e-3


def test_raw_hu_volume_is_never_mutated(tmp_path: Path) -> None:
    cbct_dir = tmp_path / "cbct_immut"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=12)
    series, vol = get_cached_series_from_file(cbct_dir / "slice_000.dcm", anonymize=True)
    vol_snapshot = vol.copy()

    p1 = render_single_mpr_slice_png_bytes(series, vol, plane="axial", sharpness=75.0, metal_guard=True)
    p2 = render_mpr_orthoslices_png_bytes(series, vol, sharpness=50.0, metal_guard=True)
    p3 = render_volume_raycast_png(cbct_dir / "slice_000.dcm", mode="mip", sharpness=65.0)
    p4 = render_volume_raycast_png(cbct_dir / "slice_000.dcm", mode="composite", sharpness=65.0)

    for png in (p1, p2, p3, p4):
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert np.array_equal(vol, vol_snapshot)


def test_monochrome1_display_inversion_preserves_calibrated_hu(tmp_path: Path) -> None:
    """MONOCHROME1 must preserve calibrated values in load_hu_volume and invert only at display windowing."""
    ny, nx = 32, 32
    study_uid = generate_uid()
    series_uid = generate_uid()
    slice_paths: list[Path] = []

    # Two adjacent signed MONOCHROME1 slices with different maxima but identical stored 0 background
    for z_idx, peak in enumerate((100, 500)):
        raw = np.zeros((ny, nx), dtype=np.int16)
        raw[10:22, 10:22] = -200  # dense structure (lower value in MONOCHROME1 -> should render bright)
        raw[2:6, 2:6] = peak      # air/bright background in raw -> should render dark
        out_fp = tmp_path / f"mono1_{z_idx:02d}.dcm"
        fm = FileMetaDataset()
        fm.MediaStorageSOPClassUID = pydicom.uid.DigitalXRayImageStorageForPresentation
        fm.MediaStorageSOPInstanceUID = generate_uid()
        fm.TransferSyntaxUID = ExplicitVRLittleEndian

        ds = FileDataset(str(out_fp), {}, file_meta=fm, preamble=b"\0" * 128)
        ds.SOPClassUID = fm.MediaStorageSOPClassUID
        ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.Modality = "DX"
        ds.PatientName = "TEST^MONO1"
        ds.PatientID = "M1-001"
        ds.InstanceNumber = z_idx + 1
        ds.ImagePositionPatient = [0.0, 0.0, float(z_idx)]
        ds.Rows, ds.Columns = ny, nx
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME1"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 1  # signed int16
        ds.RescaleSlope = 1.0
        ds.RescaleIntercept = 0.0
        ds.PixelData = raw.tobytes()
        ds.save_as(str(out_fp), enforce_file_format=True)
        slice_paths.append(out_fp)

    series, vol = get_cached_series_from_file(slice_paths[0], anonymize=True)
    assert series.photometric == "MONOCHROME1"
    # Calibrated values must be untouched and identical across slices for stored 0
    assert float(vol[0, 28, 28]) == 0.0
    assert float(vol[1, 28, 28]) == 0.0
    assert float(vol[0, 16, 16]) == -200.0
    assert float(vol[1, 4, 4]) == 500.0

    # Display windowing with invert=True makes lower calibrated value (-200) brighter than higher value (500)
    im_mono1 = _apply_hu_window(vol[1], wl=150.0, ww=700.0, invert=True)
    arr_mono1 = np.asarray(im_mono1, dtype=np.uint8)
    assert int(arr_mono1[16, 16, 0]) > int(arr_mono1[4, 4, 0])

    # Direct load_hu_volume also stays unmutated
    vol_direct = load_hu_volume(series)
    assert np.array_equal(vol_direct, vol)


def test_p0_08_mixed_series_not_merged_and_zero_phi_errors(tmp_path: Path) -> None:
    """Mixed 12-file directory with another series at index 3 must never merge series or leak paths in errors."""
    mixed_dir = tmp_path / "PATIENT_SECRET_DIR"
    mixed_dir.mkdir(parents=True)
    study_uid = generate_uid()
    uid_a = generate_uid()
    uid_b = generate_uid()

    raw = np.full((16, 16), 1024, dtype=np.uint16)
    paths: list[Path] = []
    for i in range(12):
        fp = mixed_dir / f"secret_patient_slice_{i:03d}.dcm"
        fm = FileMetaDataset()
        fm.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
        fm.MediaStorageSOPInstanceUID = generate_uid()
        fm.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = FileDataset(str(fp), {}, file_meta=fm, preamble=b"\0" * 128)
        ds.SOPClassUID = fm.MediaStorageSOPClassUID
        ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = uid_b if i == 3 else uid_a
        ds.Modality = "CT"
        ds.PatientName = "SECRET^PATIENT"
        ds.PatientID = "SEC-123"
        ds.InstanceNumber = i + 1
        ds.ImagePositionPatient = [0.0, 0.0, float(i)]
        ds.Rows, ds.Columns = 16, 16
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0
        ds.RescaleSlope = 1.0
        ds.RescaleIntercept = -1024.0
        ds.PixelData = raw.tobytes()
        ds.save_as(str(fp), enforce_file_format=True)
        paths.append(fp)

    s_a, vol_a = load_series_for_bulk_scan(paths[0], anonymize=True)
    s_b, vol_b = load_series_for_bulk_scan(paths[3], anonymize=True)
    assert s_a.series_uid == uid_a and len(s_a.slice_paths) == 11 and vol_a.shape[0] == 11
    assert s_b.series_uid == uid_b and len(s_b.slice_paths) == 1 and vol_b.shape[0] == 1

    # Missing file error must NOT leak directory or filename (Zero-PHI)
    with pytest.raises(FileNotFoundError) as exc_info:
        get_cached_series_from_file(mixed_dir / "missing_secret_patient.dcm")
    assert "PATIENT_SECRET_DIR" not in str(exc_info.value)
    assert "missing_secret_patient" not in str(exc_info.value)


def test_p0_14_lru_cache_key_respects_interior_mtime_and_anonymize(tmp_path: Path) -> None:
    cbct_dir = tmp_path / "cbct_cache"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=6)
    first_slice = cbct_dir / "slice_000.dcm"
    interior_slice = cbct_dir / "slice_003.dcm"

    s_anon, v1 = get_cached_series_from_file(first_slice, anonymize=True)
    s_raw, _ = get_cached_series_from_file(first_slice, anonymize=False)
    assert s_anon.anonymized is True
    assert s_anon.patient_label.startswith("ANON-")
    assert s_raw.anonymized is False
    assert "DOE" in s_raw.patient_label

    # Re-requesting anonymized must NOT return the non-anonymized entry
    s_anon2, _ = get_cached_series_from_file(first_slice, anonymize=True)
    assert s_anon2.anonymized is True
    assert s_anon2.patient_label.startswith("ANON-")

    # Bumping an INTERIOR slice mtime_ns must invalidate cached volume
    st_mid = interior_slice.stat()
    os.utime(interior_slice, ns=(st_mid.st_atime_ns, st_mid.st_mtime_ns + 5_000_000_000))
    _, v2 = get_cached_series_from_file(first_slice, anonymize=True)
    assert v2 is not v1


def test_non_finite_volume_presets_raycast_and_brick(tmp_path: Path) -> None:
    """A NaN voxel in a synthetic MR volume must not produce NaN presets, black PV3V bricks, or raycast crashes."""
    vol = np.full((16, 24, 24), 50.0, dtype=np.float32)
    vol[4:12, 6:18, 6:18] = 420.0
    vol[8, 12, 12] = np.nan
    nrrd_path = tmp_path / "mr_nan.nrrd"
    write_stripped_nrrd(vol, (1.0, 0.5, 0.5), nrrd_path, compress=True)

    series, loaded = get_cached_series_from_file(nrrd_path, anonymize=True)
    presets, rec_key = compute_dynamic_window_presets(series, loaded)
    assert np.isfinite(presets[rec_key]["wl"])
    assert np.isfinite(presets[rec_key]["ww"])

    payload, meta = export_webgl_volume_brick(nrrd_path, max_dim=32)
    voxels = np.frombuffer(payload[28:], dtype=np.uint8)
    assert int(voxels.max()) > 100
    assert np.isfinite(meta["wl"]) and np.isfinite(meta["ww"])

    for mode in ("mip", "composite"):
        png = render_volume_raycast_png(
            nrrd_path,
            mode=mode,
            wl=presets[rec_key]["wl"],
            ww=presets[rec_key]["ww"],
            sharpness=50.0,
            max_dim=96,
        )
        assert png.startswith(b"\x89PNG\r\n\x1a\n")


def test_p1_02_safe_float_guards_non_finite() -> None:
    assert _safe_float("12.5", 0.0) == 12.5
    assert _safe_float("nan", 1.0) == 1.0
    assert _safe_float("inf", 2.0) == 2.0
    assert _safe_float("-inf", 3.0) == 3.0
    assert _safe_float(float("nan"), 4.0) == 4.0
    assert _safe_float(None, 5.0) == 5.0


def test_thumbnails_default_sharpness_and_classifier_palette(tmp_path: Path) -> None:
    assert DEFAULT_DICOM_THUMB_SHARPNESS == 35.0
    cbct_dir = tmp_path / "cbct_thumb"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=10)
    series, vol = get_cached_series_from_file(cbct_dir / "slice_000.dcm", anonymize=True)

    thumb_path = render_dicom_mpr_thumbnail(series, vol, tmp_path / "mpr_thumb.png", size=256)
    assert thumb_path.is_file()
    assert thumb_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    expected_colors = {"#0ea5e9", "#6366f1", "#14b8a6", "#d97706", "#8b5cf6"}
    assert {t.color for t in BUILTIN_THEMES} == expected_colors
    assert set(THEME_COLORS.values()) == expected_colors


def test_api_dicom_sharpness_endpoints_and_zero_phi(tmp_path: Path) -> None:
    cbct_dir = tmp_path / "cbct_api"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=16)

    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server(host="127.0.0.1", port=0, data_dir=tmp_path / "data", frontend_dir=frontend_dir)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        server.scanner.scan_sync([str(cbct_dir)])
        with urllib.request.urlopen(f"{base}/api/models?limit=10", timeout=10) as r:
            items = json.loads(r.read().decode("utf-8"))["items"]
        assert len(items) == 1
        mid = int(items[0]["id"])

        # 1. /info advertises sharpness support and preserves Zero-PHI
        with urllib.request.urlopen(f"{base}/api/dicom/{mid}/info", timeout=10) as r:
            info = json.loads(r.read().decode("utf-8"))
        assert info["sharpness_supported"] is True
        assert info["default_sharpness"] == 65
        assert info["anonymized"] is True
        assert "DOE" not in info["patient_label"]

        # 2. /slice backward-compatible (omitted sharpness == sharpness=0) and sharpened PNG valid
        with urllib.request.urlopen(f"{base}/api/dicom/{mid}/slice?plane=axial&index=8&wl=800&ww=2500", timeout=10) as r:
            png_default = r.read()
        with urllib.request.urlopen(
            f"{base}/api/dicom/{mid}/slice?plane=axial&index=8&wl=800&ww=2500&sharpness=0",
            timeout=10,
        ) as r:
            png_zero = r.read()
        with urllib.request.urlopen(
            f"{base}/api/dicom/{mid}/slice?plane=axial&index=8&wl=800&ww=2500&sharpness=65&metal_guard=1",
            timeout=10,
        ) as r:
            png_sharp = r.read()
        with urllib.request.urlopen(
            f"{base}/api/dicom/{mid}/slice?plane=axial&index=8&wl=800&ww=2500&sharpness=nan&metal_guard=0",
            timeout=10,
        ) as r:
            png_nan = r.read()

        for png in (png_default, png_zero, png_sharp, png_nan):
            assert png.startswith(b"\x89PNG\r\n\x1a\n")
        assert png_default == png_zero
        assert png_sharp != png_zero

        # 3. /raycast with sharpness=50 (MIP & Composite) and omitted sharpness
        for mode in ("mip", "composite"):
            with urllib.request.urlopen(
                f"{base}/api/dicom/{mid}/raycast?mode={mode}&wl=300&ww=1500",
                timeout=10,
            ) as r:
                rc_base = r.read()
            with urllib.request.urlopen(
                f"{base}/api/dicom/{mid}/raycast?mode={mode}&wl=300&ww=1500&sharpness=50&metal_guard=1",
                timeout=10,
            ) as r:
                rc_sharp = r.read()
            assert rc_base.startswith(b"\x89PNG\r\n\x1a\n")
            assert rc_sharp.startswith(b"\x89PNG\r\n\x1a\n")
            im = Image.open(io.BytesIO(rc_sharp))
            assert im.size == (192, 192)
    finally:
        server.shutdown()
        server.server_close()
