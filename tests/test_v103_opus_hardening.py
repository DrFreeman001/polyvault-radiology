"""Comprehensive tests for Opus 5.6 P0/P1 clinical safety, Zero-PHI, orientation, security & memory fixes."""

from __future__ import annotations

import gzip
import json
import struct
import threading
import urllib.error
import urllib.request
from pathlib import Path

import manifold3d
import numpy as np
import pydicom
import pytest
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.tag import Tag
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

import backend.dicom_engine as dicom_engine
from backend.database import LibraryDatabase
from backend.dentavault_bridge import export_anonymized_to_dentavault
from backend.dicom_anatomy_printer import (
    _generate_mechanical_anchors,
    _generate_procedural_discs,
    _segment_bone_components,
    add_anon_base_plinth,
    build_anatomical_print_model,
)
from backend.dicom_anonymizer import (
    anonymize_dicom_file,
    get_install_anon_salt,
    scrub_text_of_phi,
)
from backend.dicom_engine import (
    _build_series_from_files,
    _render_mpr_orthoslices_image,
    clear_volume_cache,
    get_cached_series_from_file,
)
from backend.nifti_nrrd_loader import (
    MAX_NIFTI_DECOMPRESSED_BYTES,
    load_nifti_volume,
    load_nrrd_volume,
    write_stripped_nifti_gz,
    write_stripped_nrrd,
)
from backend.server import PolyVaultHandler, _is_valid_lan_or_tailscale_host, create_server


def _make_dicom_dataset(
    fp: Path,
    *,
    patient_name: str = "LI^JO",
    patient_id: str = "ID-42",
    burned_in: str | None = None,
    include_pixel_spacing: bool = True,
    ipp: list[float] | None = None,
    iop: list[float] | None = None,
    study_uid: str | None = None,
    series_uid: str | None = None,
    instance_number: int = 1,
    pixel_array: np.ndarray | None = None,
) -> Path:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(str(fp), {}, file_meta=meta, preamble=b"\x00" * 128)
    ds.SOPClassUID = meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID = study_uid or generate_uid()
    ds.SeriesInstanceUID = series_uid or generate_uid()
    ds.FrameOfReferenceUID = generate_uid()
    ds.Modality = "CT"
    ds.PatientName = patient_name
    ds.PatientID = patient_id
    ds.StudyDate = "20250412"
    ds.SeriesDate = "20250412"
    ds.AcquisitionDate = "20250412"
    ds.ContentDate = "20250412"
    ds.InstanceCreationDate = "20250412"
    ds.StudyTime = "143022"
    ds.SeriesTime = "143100"
    ds.AcquisitionTime = "143105"
    ds.ContentTime = "143110"
    ds.InstanceCreationTime = "143115"
    ds.SeriesDescription = "LI CBCT oblique clinical"
    ds.InstanceNumber = instance_number
    if burned_in is not None:
        ds.BurnedInAnnotation = burned_in
    if ipp is not None:
        ds.ImagePositionPatient = ipp
    if iop is not None:
        ds.ImageOrientationPatient = iop
    if include_pixel_spacing:
        ds.PixelSpacing = [0.5, 0.5]
    ds.SliceThickness = 1.0

    arr = pixel_array if pixel_array is not None else np.full((16, 16), 500, dtype=np.int16)
    ds.Rows, ds.Columns = int(arr.shape[0]), int(arr.shape[1])
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 1
    ds.RescaleSlope = 1.0
    ds.RescaleIntercept = 0.0
    ds.PixelData = arr.astype(np.int16).tobytes()

    # Nested SQ sequence with PHI (including nested PatientID & PatientName), dates, and referenced UIDs
    ref_inst = Dataset()
    ref_inst.ReferencedSOPClassUID = pydicom.uid.CTImageStorage
    ref_inst.ReferencedSOPInstanceUID = generate_uid()
    ref_inst.StudyDate = "20250412"
    ref_inst.ReferringPhysicianName = "DR^SECRET"
    ref_inst.PatientID = patient_id
    ref_inst.PatientName = patient_name

    ref_series = Dataset()
    ref_series.SeriesInstanceUID = ds.SeriesInstanceUID
    ref_series.StudyInstanceUID = ds.StudyInstanceUID
    ref_series.ReferencedFrameOfReferenceUID = ds.FrameOfReferenceUID
    ref_series.ReferencedInstanceSequence = Sequence([ref_inst])
    ds.ReferencedSeriesSequence = Sequence([ref_series])

    # Overlay group 0x6000 (can contain burned-in text overlays)
    ds.add_new(Tag(0x6000, 0x0010), "US", 16)
    ds.add_new(Tag(0x6000, 0x0011), "US", 16)
    ds.add_new(Tag(0x6000, 0x0040), "CS", "G")
    ds.add_new(Tag(0x6000, 0x0100), "US", 1)
    ds.add_new(Tag(0x6000, 0x0102), "US", 0)
    ds.add_new(Tag(0x6000, 0x3000), "OW", b"\x00" * 32)

    fp.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(str(fp), enforce_file_format=True)
    return fp


def test_p0_1_recursive_ps315_anonymizer_dates_sq_overlays_and_short_tokens(tmp_path: Path) -> None:
    src = _make_dicom_dataset(tmp_path / "src.dcm", patient_name="LI^JO", patient_id="ID-42")
    orig = pydicom.dcmread(str(src), force=True)
    orig_for_uid = str(orig.FrameOfReferenceUID)
    orig_ref_sop = str(orig.ReferencedSeriesSequence[0].ReferencedInstanceSequence[0].ReferencedSOPInstanceUID)

    dst = tmp_path / "anon.dcm"
    res = anonymize_dicom_file(src, dst, salt="test-salt-123")
    assert res["burned_in_warning"] is False

    out = pydicom.dcmread(str(dst), force=True)
    assert out.PatientIdentityRemoved == "YES"
    assert str(out.PatientName).startswith("ANON-")

    # All dates/times scrubbed
    for dt_tag in (
        "StudyDate",
        "SeriesDate",
        "AcquisitionDate",
        "ContentDate",
        "InstanceCreationDate",
        "StudyTime",
        "SeriesTime",
        "AcquisitionTime",
        "ContentTime",
        "InstanceCreationTime",
    ):
        assert str(getattr(out, dt_tag, "")) == ""

    # 2-char token "LI" scrubbed word-boundary safely without mangling "oblique" or "clinical"
    desc = str(out.SeriesDescription)
    assert "LI" not in desc.split()
    assert "oblique" in desc.lower()
    assert "clinical" in desc.lower()
    assert scrub_text_of_phi("Patient LI oblique clinical", "LI^JO", "ID-42") == "Patient oblique clinical"

    # Overlay group 0x6000 stripped completely
    assert not any(0x6000 <= el.tag.group <= 0x60FF for el in out)

    # FrameOfReferenceUID + nested SQ UIDs remapped and nested PHI/dates scrubbed
    assert str(out.FrameOfReferenceUID).startswith("2.25.")
    assert str(out.FrameOfReferenceUID) != orig_for_uid
    nested_series = out.ReferencedSeriesSequence[0]
    assert str(nested_series.ReferencedFrameOfReferenceUID) == str(out.FrameOfReferenceUID)
    assert str(nested_series.StudyInstanceUID) == str(out.StudyInstanceUID)
    assert str(nested_series.SeriesInstanceUID) == str(out.SeriesInstanceUID)
    nested_inst = nested_series.ReferencedInstanceSequence[0]
    assert str(nested_inst.ReferencedSOPInstanceUID).startswith("2.25.")
    assert str(nested_inst.ReferencedSOPInstanceUID) != orig_ref_sop
    assert str(nested_inst.StudyDate) == ""
    assert str(nested_inst.ReferringPhysicianName) == ""
    assert str(nested_inst.PatientID) == ""
    assert str(nested_inst.PatientName) == ""


def test_p0_1_burned_in_annotation_warning_and_install_salt(tmp_path: Path) -> None:
    src_burned = _make_dicom_dataset(tmp_path / "burned.dcm", burned_in="YES")
    dst_burned = tmp_path / "burned_out.dcm"
    res = anonymize_dicom_file(src_burned, dst_burned, salt=None, data_dir=tmp_path / "app_data")
    assert res["burned_in_warning"] is True

    out = pydicom.dcmread(str(dst_burned), force=True)
    assert out.PatientIdentityRemoved == "NO"
    assert "BurnedInAnnotation=YES" in str(out.DeidentificationMethod)

    # Per-install 256-bit hex salt persisted in data_dir/.anon_salt
    salt1 = get_install_anon_salt(tmp_path / "app_data")
    salt2 = get_install_anon_salt(tmp_path / "app_data")
    salt_other = get_install_anon_salt(tmp_path / "other_data")
    assert len(salt1) == 64
    assert int(salt1, 16) >= 0
    assert salt1 == salt2
    assert salt1 != salt_other


def _write_raw_nifti_with_sform(
    fp: Path,
    vol_zyx: np.ndarray,
    *,
    srow_x: tuple[float, float, float, float] | None = None,
    srow_y: tuple[float, float, float, float] | None = None,
    srow_z: tuple[float, float, float, float] | None = None,
    qform_code: int = 0,
    quatern: tuple[float, float, float] = (0.0, 0.0, 0.0),
    pixdim_xyz: tuple[float, float, float] = (1.0, 1.0, 1.0),
) -> Path:
    nz, ny, nx = vol_zyx.shape
    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    struct.pack_into("<8h", hdr, 40, 3, nx, ny, nz, 1, 1, 1, 1)
    struct.pack_into("<hh", hdr, 70, 16, 32)  # DT_FLOAT32
    struct.pack_into("<8f", hdr, 76, 1.0, pixdim_xyz[0], pixdim_xyz[1], pixdim_xyz[2], 0.0, 0.0, 0.0, 0.0)
    struct.pack_into("<3f", hdr, 108, 352.0, 1.0, 0.0)
    sform_code = 1 if (srow_x and srow_y and srow_z) else 0
    struct.pack_into("<hh", hdr, 252, qform_code, sform_code)
    if qform_code > 0:
        struct.pack_into("<3f", hdr, 256, *quatern)
    if sform_code > 0 and srow_x and srow_y and srow_z:
        struct.pack_into("<4f", hdr, 280, *srow_x)
        struct.pack_into("<4f", hdr, 296, *srow_y)
        struct.pack_into("<4f", hdr, 312, *srow_z)
    hdr[344:348] = b"n+1\x00"
    raw = bytes(hdr) + np.ascontiguousarray(vol_zyx, dtype="<f4").tobytes(order="C")
    fp.write_bytes(raw)
    return fp


def test_p0_2_nifti_and_nrrd_lps_canonicalization(tmp_path: Path) -> None:
    # Build canonical LPS reference volume (Z=S, Y=P, X=L) with an asymmetric marker at (z=1, y=2, x=3)
    vol_lps = np.zeros((6, 7, 8), dtype=np.float32)
    vol_lps[1, 2, 3] = 1000.0
    vol_lps[4, 5, 6] = 500.0

    # Equivalent volume stored in RAS (flip X and Y) and LAS (flip Y only)
    vol_ras = np.flip(vol_lps, axis=(1, 2)).copy()
    vol_las = np.flip(vol_lps, axis=(1,)).copy()

    # NIfTI sform maps voxel -> RAS
    p_lps = _write_raw_nifti_with_sform(
        tmp_path / "lps.nii",
        vol_lps,
        srow_x=(-1.0, 0.0, 0.0, 0.0),
        srow_y=(0.0, -1.0, 0.0, 0.0),
        srow_z=(0.0, 0.0, 1.0, 0.0),
    )
    p_ras = _write_raw_nifti_with_sform(
        tmp_path / "ras.nii",
        vol_ras,
        srow_x=(1.0, 0.0, 0.0, 0.0),
        srow_y=(0.0, 1.0, 0.0, 0.0),
        srow_z=(0.0, 0.0, 1.0, 0.0),
    )
    p_las = _write_raw_nifti_with_sform(
        tmp_path / "las.nii",
        vol_las,
        srow_x=(-1.0, 0.0, 0.0, 0.0),
        srow_y=(0.0, 1.0, 0.0, 0.0),
        srow_z=(0.0, 0.0, 1.0, 0.0),
    )
    p_qform_ras = _write_raw_nifti_with_sform(
        tmp_path / "qform_ras.nii",
        vol_ras,
        qform_code=1,
        quatern=(0.0, 0.0, 0.0),
    )
    p_unknown = _write_raw_nifti_with_sform(tmp_path / "unknown.nii", vol_lps)

    for p in (p_lps, p_ras, p_las, p_qform_ras):
        loaded, _, meta = load_nifti_volume(p)
        assert np.array_equal(loaded, vol_lps), f"Mirror/orientation mismatch for {p.name}"
        assert meta["orientation_verified"] is True
        assert meta["orientation_warning"] == ""

    _, _, meta_unk = load_nifti_volume(p_unknown)
    assert meta_unk["orientation_verified"] is False
    assert meta_unk["orientation_warning"]

    # NRRD RAS, LAS, and LPS all canonicalize to identical LPS volume
    for name, space_str, arr in (
        ("nrrd_lps.nrrd", "left-posterior-superior", vol_lps),
        ("nrrd_ras.nrrd", "right-anterior-superior", vol_ras),
        ("nrrd_las.nrrd", "left-anterior-superior", vol_las),
    ):
        hdr = (
            "NRRD0004\n"
            "type: float\n"
            "dimension: 3\n"
            f"space: {space_str}\n"
            f"sizes: {arr.shape[2]} {arr.shape[1]} {arr.shape[0]}\n"
            "space directions: (1,0,0) (0,1,0) (0,0,1)\n"
            "endian: little\n"
            "encoding: raw\n"
            "\n"
        ).encode("ascii")
        nrrd_p = tmp_path / name
        nrrd_p.write_bytes(hdr + np.ascontiguousarray(arr, dtype="<f4").tobytes(order="C"))
        loaded_n, _, meta_n = load_nrrd_volume(nrrd_p)
        assert np.array_equal(loaded_n, vol_lps), f"NRRD orientation mismatch for {name}"
        assert meta_n["orientation_verified"] is True
        assert meta_n["orientation_warning"] == ""


def test_p0_2_nifti_gzip_bomb_cap(tmp_path: Path) -> None:
    assert MAX_NIFTI_DECOMPRESSED_BYTES == 1536 * 1024 * 1024
    bomb = tmp_path / "bomb.nii.gz"
    with gzip.open(bomb, "wb") as gz:
        gz.write(b"\x00" * (2 * 1024 * 1024))
    with pytest.raises(ValueError, match="safety limit"):
        load_nifti_volume(bomb, max_decompressed_bytes=64 * 1024)


def test_p1_3_dicom_iop_sort_median_spacing_and_unscaled_plinth(tmp_path: Path) -> None:
    # Coronal orientation: row=[1,0,0], col=[0,0,-1] -> normal=[0,1,0] (slices step along Y, Z constant)
    # Outlier first gap (0 -> 5.0), then consistent 1.5 mm spacing across remaining slices -> median == 1.5
    s_dir = tmp_path / "coronal_series"
    study_uid = generate_uid()
    series_uid = generate_uid()
    y_positions = [0.0, 5.0, 6.5, 8.0, 9.5, 11.0, 12.5]
    # Write out of order to verify true normal sorting
    order = [4, 1, 6, 0, 3, 5, 2]
    files: list[Path] = []
    for idx in order:
        files.append(
            _make_dicom_dataset(
                s_dir / f"sl_{idx:02d}.dcm",
                study_uid=study_uid,
                series_uid=series_uid,
                ipp=[0.0, y_positions[idx], 0.0],
                iop=[1.0, 0.0, 0.0, 0.0, 0.0, -1.0],
                instance_number=idx + 1,
                include_pixel_spacing=True,
            )
        )
    series_list = _build_series_from_files(files, anonymize=True)
    assert len(series_list) == 1
    s_info = series_list[0]
    assert [p.name for p in s_info.slice_paths] == [f"sl_{i:02d}.dcm" for i in range(len(y_positions))]
    assert s_info.spacing_mm[0] == 1.5
    assert s_info.spacing_calibrated is True

    # Missing PixelSpacing -> spacing_calibrated=False -> plinth embosses "UNSCALED"
    uncal_dir = tmp_path / "uncal_series"
    su2, se2 = generate_uid(), generate_uid()
    uncal_files: list[Path] = []
    for z in range(10):
        img = np.full((24, 24), -1000, dtype=np.int16)
        if 2 <= z <= 7:
            img[6:18, 6:18] = 900
        uncal_files.append(
            _make_dicom_dataset(
                uncal_dir / f"u_{z:02d}.dcm",
                study_uid=su2,
                series_uid=se2,
                ipp=[0.0, 0.0, float(z)],
                instance_number=z + 1,
                include_pixel_spacing=False,
                pixel_array=img,
            )
        )
    uncal_series = _build_series_from_files(uncal_files, anonymize=True)
    assert len(uncal_series) == 1
    assert uncal_series[0].spacing_calibrated is False

    # Verify add_anon_base_plinth produces distinct geometry for UNSCALED vs 1:1
    cube = manifold3d.Manifold.cube([20.0, 20.0, 20.0], True)
    fused_1to1, _ = add_anon_base_plinth(cube, anon_label="ANON-TEST", spacing_calibrated=True)
    fused_unscaled, _ = add_anon_base_plinth(cube, anon_label="ANON-TEST", spacing_calibrated=False)
    assert not fused_unscaled.is_empty()
    assert fused_unscaled.num_tri() != fused_1to1.num_tri()

    # End-to-end build_anatomical_print_model reports spacing_calibrated=False and plinth_scale_tag="UNSCALED"
    db = LibraryDatabase(tmp_path / "test.db")
    try:
        res = build_anatomical_print_model(
            db,
            {"id": 1, "path": str(uncal_files[0])},
            {"mode": "bone_only", "threshold_hu": 300.0, "add_anon_base": True},
            output_dir=tmp_path / "out_stl",
        )
        assert res["ok"] is True
        assert res["spacing_calibrated"] is False
        assert res["plinth_scale_tag"] == "UNSCALED"
        assert res["is_watertight"] is True
    finally:
        db.close()


def test_p1_2_server_lan_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Host / DNS-rebinding checks
    for ok_host in (
        "127.0.0.1",
        "192.168.1.50",
        "10.0.0.5",
        "172.16.4.2",
        "100.64.12.34",
        "169.254.1.10",
        "mybox.ts.net",
        "imac.local",
        "nas.lan",
        "printer.home.arpa",
        "workstation",
    ):
        assert _is_valid_lan_or_tailscale_host(ok_host) is True, ok_host

    for bad_host in ("evil.com", "attacker.example.org", "8.8.8.8", "1.1.1.1", "sub.evil.com"):
        assert _is_valid_lan_or_tailscale_host(bad_host) is False, bad_host

    monkeypatch.setenv("POLYVAULT_ALLOWED_HOSTS", "custom.clinic.internal")
    assert _is_valid_lan_or_tailscale_host("custom.clinic.internal") is True

    # Live server test for security headers + non-loopback LAN blocking of /raw & arbitrary output_dir
    dicom_dir = tmp_path / "scans"
    _make_dicom_dataset(dicom_dir / "s0.dcm", ipp=[0.0, 0.0, 0.0])
    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"

    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        token = server.api_token
        server.scanner.scan_sync([str(dicom_dir)])
        models = server.db.query_models({"ext": ".dcm"})["items"]
        assert len(models) == 1
        mid = int(models[0]["id"])

        # Security headers present on JSON API & index.html
        with urllib.request.urlopen(f"{base_url}/api/health") as resp:
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
            assert "default-src 'self'" in (resp.headers.get("Content-Security-Policy") or "")

        with urllib.request.urlopen(f"{base_url}/") as resp_html:
            assert resp_html.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp_html.headers.get("X-Frame-Options") == "SAMEORIGIN"
            csp_html = resp_html.headers.get("Content-Security-Policy") or ""
            assert "nonce-" in csp_html

        # Simulate non-loopback LAN client
        monkeypatch.setattr(PolyVaultHandler, "_is_loopback_client", lambda _self: False)

        # /raw DICOM download blocked on LAN
        with pytest.raises(urllib.error.HTTPError) as exc_raw:
            urllib.request.urlopen(f"{base_url}/api/models/{mid}/raw")
        assert exc_raw.value.code == 403

        # Arbitrary target_dir on /export-anonymized blocked on LAN
        req_exp = urllib.request.Request(
            f"{base_url}/api/dicom/{mid}/export-anonymized",
            data=json.dumps({"target_dir": str(tmp_path / "arbitrary_out")}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_exp:
            urllib.request.urlopen(req_exp)
        assert exc_exp.value.code == 403

        # /api/dicom/anonymize-folder blocked on LAN
        req_af = urllib.request.Request(
            f"{base_url}/api/dicom/anonymize-folder",
            data=json.dumps({"source_dir": str(dicom_dir), "target_dir": str(tmp_path / "out2")}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_af:
            urllib.request.urlopen(req_af)
        assert exc_af.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)


def test_p1_4_bbox_cropped_bone_edt() -> None:
    vol = np.full((36, 48, 48), -1000.0, dtype=np.float32)
    # Two small vertebrae blocks separated by a 3 mm gap
    vol[6:14, 16:30, 16:30] = 900.0
    vol[17:25, 16:30, 16:30] = 900.0

    bones, _ = _segment_bone_components(vol, (1.0, 1.0, 1.0), threshold_hu=300.0, max_bones=4)
    assert len(bones) == 2
    for b in bones:
        # Strictly cropped to padded bounding box, NOT full volume (36, 48, 48)!
        assert b.mask.shape == b.edt_inside.shape
        assert b.mask.shape != vol.shape
        assert b.mask.size < vol.size * 0.25
        assert b.vol_shape_zyx == vol.shape

    discs, anchor_sites = _generate_procedural_discs(bones, (1.0, 1.0, 1.0), max_joint_gap_mm=8.0)
    assert len(discs) >= 1
    assert len(anchor_sites) >= 2
    pins, cavities = _generate_mechanical_anchors(anchor_sites, (1.0, 1.0, 1.0))
    assert len(pins) >= 1 and len(cavities) == len(pins)


def test_p1_5_6_7_13_cache_byte_budget_ttl_and_mpr_aspect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_volume_cache()
    vol_a = np.ones((16, 16, 16), dtype=np.float32) * 100.0  # 16 KiB
    p1 = write_stripped_nifti_gz(vol_a, (1.0, 1.0, 1.0), tmp_path / "v1.nii.gz")
    p2 = write_stripped_nifti_gz(vol_a * 2.0, (1.0, 1.0, 1.0), tmp_path / "v2.nii.gz")
    p3 = write_stripped_nifti_gz(vol_a * 3.0, (1.0, 1.0, 1.0), tmp_path / "v3.nii.gz")

    # Enforce tight byte budget: fits at most 1 volume (16 KiB < 24 KiB < 32 KiB)
    monkeypatch.setattr(dicom_engine, "_VOLUME_CACHE_MAX_BYTES", 24 * 1024)
    get_cached_series_from_file(p1)
    get_cached_series_from_file(p2)
    get_cached_series_from_file(p3)
    assert len(dicom_engine._VOLUME_LRU_CACHE) == 1
    assert dicom_engine._VOLUME_CACHE_BYTES <= 24 * 1024

    # 3-second TTL avoids re-reading DICOM directory headers on consecutive slice ticks
    clear_volume_cache()
    monkeypatch.setattr(dicom_engine, "_VOLUME_CACHE_MAX_BYTES", 64 * 1024 * 1024)
    dcm_dir = tmp_path / "ttl_series"
    su, se = generate_uid(), generate_uid()
    f0 = _make_dicom_dataset(dcm_dir / "a.dcm", study_uid=su, series_uid=se, ipp=[0.0, 0.0, 0.0], instance_number=1)
    _make_dicom_dataset(dcm_dir / "b.dcm", study_uid=su, series_uid=se, ipp=[0.0, 0.0, 1.0], instance_number=2)

    orig_group = dicom_engine.group_dicom_dir_shallow
    calls = {"n": 0}

    def _spy_group(d: Path, anonymize: bool = True):
        calls["n"] += 1
        return orig_group(d, anonymize=anonymize)

    monkeypatch.setattr(dicom_engine, "group_dicom_dir_shallow", _spy_group)
    get_cached_series_from_file(f0)
    get_cached_series_from_file(f0)
    get_cached_series_from_file(f0)
    assert calls["n"] == 1

    # Physical aspect ratio preserved on coronal/sagittal MPR thumbnails (P1-13)
    # Volume 8x64x64 with spacing (0.5, 1.0, 1.0) -> physical Z=4mm vs X=64mm (16:1 wide -> letterboxed vertically!)
    aniso_vol = np.full((8, 64, 64), 900.0, dtype=np.float32)
    series_aniso = dicom_engine.DicomSeriesInfo(
        series_uid="ANISO",
        study_uid="ANISO",
        modality="CT",
        series_description="Anisotropic",
        patient_label="ANON-TEST",
        anonymized=True,
        spacing_mm=(0.5, 1.0, 1.0),
        shape_zyx=(8, 64, 64),
    )
    img = _render_mpr_orthoslices_image(series_aniso, aniso_vol, size=256)
    # Coronal panel occupies x in [130..254], y in [2..126]; with 16:1 aspect, top & bottom inside cell are dark letterbox
    coronal_top_px = img.getpixel((192, 20))
    coronal_mid_px = img.getpixel((192, 64))
    assert coronal_top_px == (10, 13, 22)
    assert coronal_mid_px[0] > 100


def test_wave2_astra_p0_p1_regressions(tmp_path: Path) -> None:
    # 1. BurnedInAnnotation=YES DentaVault handoff must NOT claim phi_stripped=True
    burned_dcm = _make_dicom_dataset(tmp_path / "burned_handoff.dcm", burned_in="YES")
    handoff = export_anonymized_to_dentavault(burned_dcm, tmp_path / "dv_inbox", data_dir=tmp_path / "app_data")
    assert handoff["phi_stripped"] is False
    assert handoff["burned_in_warning"] is True
    assert "BurnedInAnnotation=YES" in handoff["warning"]
    manifest = json.loads(Path(handoff["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["phi_stripped"] is False
    assert manifest["burned_in_warning"] is True
    assert "BurnedInAnnotation=YES" in manifest["warning"]

    # 2. DICOM orientation_verified is True ONLY for canonical axial LPS ([1,0,0,0,1,0])
    f_lps = _make_dicom_dataset(tmp_path / "ori_lps.dcm", iop=[1.0, 0.0, 0.0, 0.0, 1.0, 0.0])
    f_missing = _make_dicom_dataset(tmp_path / "ori_missing.dcm", iop=None)
    f_oblique = _make_dicom_dataset(tmp_path / "ori_oblique.dcm", iop=[0.707, 0.707, 0.0, -0.707, 0.707, 0.0])
    s_lps = _build_series_from_files([f_lps], anonymize=True)[0]
    s_missing = _build_series_from_files([f_missing], anonymize=True)[0]
    s_oblique = _build_series_from_files([f_oblique], anonymize=True)[0]
    assert s_lps.orientation_verified is True and s_lps.orientation_warning == ""
    assert s_missing.orientation_verified is False and s_missing.orientation_warning
    assert s_oblique.orientation_verified is False and s_oblique.orientation_warning

    # 3. Stripped NIfTI/NRRD writers must NOT fabricate canonical LPS when orientation_verified=False
    vol = np.ones((4, 4, 4), dtype=np.float32)
    unver_nii = write_stripped_nifti_gz(vol, (1.0, 1.0, 1.0), tmp_path / "unver.nii.gz", orientation_verified=False)
    _, _, meta_unver_nii = load_nifti_volume(unver_nii)
    assert meta_unver_nii["orientation_verified"] is False
    unver_nrrd = write_stripped_nrrd(vol, (1.0, 1.0, 1.0), tmp_path / "unver.nrrd", orientation_verified=False)
    _, _, meta_unver_nrrd = load_nrrd_volume(unver_nrrd)
    assert meta_unver_nrrd["orientation_verified"] is False

    # 4. NIfTI & NRRD spacing_calibrated=False when fallback spacing is used
    uncal_nii = _write_raw_nifti_with_sform(tmp_path / "uncal_sp.nii", vol, pixdim_xyz=(0.0, 0.0, 0.0))
    _, _, meta_uncal_nii = load_nifti_volume(uncal_nii)
    assert meta_uncal_nii["spacing_calibrated"] is False
    s_uncal_nii, _ = get_cached_series_from_file(uncal_nii)
    assert s_uncal_nii.spacing_calibrated is False

    uncal_nrrd = tmp_path / "uncal_sp.nrrd"
    hdr_uncal = (
        "NRRD0004\ntype: float\ndimension: 3\nsizes: 4 4 4\nendian: little\nencoding: raw\n\n"
    ).encode("ascii")
    uncal_nrrd.write_bytes(hdr_uncal + np.ascontiguousarray(vol, dtype="<f4").tobytes(order="C"))
    _, _, meta_uncal_nrrd = load_nrrd_volume(uncal_nrrd)
    assert meta_uncal_nrrd["spacing_calibrated"] is False
    s_uncal_nrrd, _ = get_cached_series_from_file(uncal_nrrd)
    assert s_uncal_nrrd.spacing_calibrated is False

    # 5. Short 2-char token scrubbing in dicom_engine._scrub_phi_desc matches word-boundary rules
    assert dicom_engine._scrub_phi_desc("LI CBCT oblique clinical", "LI^JO", "ID-42") == "CBCT oblique clinical"
