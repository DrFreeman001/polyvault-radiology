"""Truncation, Zero-Maker-Bloat, Legacy DB Purge, and Security Audit tests for PolyVault Radiology."""

from __future__ import annotations

import ast
import gzip
import json
import struct
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import numpy as np

from backend.database import LibraryDatabase
from backend.formats import FORMAT_REGISTRY, SUPPORTED_EXTENSIONS, resolve_3d_extension
from backend.scanner import ScanManager
from backend.server import create_server


def _write_minimal_nifti_gz(path: Path) -> None:
    hdr = bytearray(348)
    struct.pack_into("<i", hdr, 0, 348)
    struct.pack_into("<hhhhhhhh", hdr, 40, 3, 12, 12, 8, 1, 1, 1, 1)
    struct.pack_into("<h", hdr, 70, 4)  # int16
    struct.pack_into("<h", hdr, 72, 16)
    struct.pack_into("<ffffffff", hdr, 76, 0.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0)
    struct.pack_into("<ff", hdr, 112, 1.0, 0.0)
    struct.pack_into("<f", hdr, 108, 352.0)
    hdr[344:348] = b"n+1\x00"
    vol = np.full((8, 12, 12), -1000, dtype=np.int16)
    vol[2:6, 3:9, 3:9] = 600
    with gzip.open(path, "wb") as gz:
        gz.write(bytes(hdr) + b"\x00\x00\x00\x00" + vol.tobytes(order="C"))


def test_supported_extensions_are_medical_only() -> None:
    expected = {".dcm", ".dicom", ".pano", ".rvg", ".nii", ".nii.gz", ".nrrd"}
    assert SUPPORTED_EXTENSIONS == expected
    assert set(FORMAT_REGISTRY.keys()) == expected
    for banned in (".stl", ".3mf", ".step", ".stp", ".drc", ".obj", ".gcode", ".fcstd", ".scad", ".glb", ".fbx", ".vox"):
        assert resolve_3d_extension(f"part{banned}") == ""
        assert banned not in SUPPORTED_EXTENSIONS


def test_scanner_ignores_all_maker_files_and_indexes_medical_only(tmp_path: Path) -> None:
    scan_dir = tmp_path / "mixed"
    scan_dir.mkdir()
    # Write Maker/CAD dummy files that must be completely ignored
    (scan_dir / "benchy.stl").write_bytes(b"solid x\nendsolid x\n")
    (scan_dir / "bracket.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")
    (scan_dir / "model.drc").write_bytes(b"DRACO" + b"\x00" * 32)
    (scan_dir / "plate.3mf").write_bytes(b"PK\x03\x04dummy")
    (scan_dir / "cube.obj").write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
    (scan_dir / "part.gcode").write_text("G28\nG1 X10 Y10\n", encoding="utf-8")
    with zipfile.ZipFile(scan_dir / "maker_bundle.zip", "w") as zf:
        zf.writestr("nested.stl", b"solid x\nendsolid x\n")
        zf.writestr("nested.step", b"ISO-10303-21;\n")

    # Write one valid medical NIfTI volume
    _write_minimal_nifti_gz(scan_dir / "ct_phantom.nii.gz")

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    try:
        scanner = ScanManager(db=db, data_dir=data_dir)
        scanner.scan_sync([str(scan_dir)])
        rows = db.query_models({"limit": 50})["items"]
        assert len(rows) == 1
        assert rows[0]["ext"] == ".nii.gz"
        assert rows[0]["project_root"] == "DICOM_ANONYMIZED"
    finally:
        db.close()


def test_purge_non_radiology_models_cleans_legacy_db_on_startup(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    base_fields = {
        "vertex_count": 0,
        "face_count": 0,
        "body_count": 1,
        "is_watertight": False,
        "is_point_cloud": False,
        "dim_x": 10.0,
        "dim_y": 10.0,
        "dim_z": 10.0,
        "volume_cm3": 1.0,
        "area_cm2": 6.0,
        "can_render_3d": True,
        "thumb_path": "",
        "preview_glb_path": "",
        "extra_meta": {},
    }
    db.upsert_model(
        {
            **base_fields,
            "path": str(tmp_path / "legacy.stl"),
            "drive": "C:",
            "filename": "legacy.stl",
            "ext": ".stl",
            "family": "maker_mesh",
            "size_bytes": 100,
            "mtime_ns": 1,
            "theme": "Général",
            "theme_color": "#64748b",
            "project_name": "Legacy",
            "project_root": str(tmp_path),
        },
        auto_tags=["STL"],
    )
    db.upsert_model(
        {
            **base_fields,
            "path": str(tmp_path / "scan.dcm"),
            "drive": "C:",
            "filename": "scan.dcm",
            "ext": ".dcm",
            "family": "radiology_dicom",
            "size_bytes": 200,
            "mtime_ns": 2,
            "theme": "CBCT & Dentaire 3D",
            "theme_color": "#06b6d4",
            "project_name": "Patient ANON-1234",
            "project_root": "DICOM_ANONYMIZED",
        },
        auto_tags=["DICOM"],
    )
    db.close()

    repo_root = Path(__file__).resolve().parent.parent
    srv = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=repo_root / "frontend")
    try:
        items = srv.db.query_models({"limit": 50})["items"]
        assert len(items) == 1
        assert items[0]["ext"] == ".dcm"
    finally:
        srv.server_close()


def test_no_banned_maker_imports_in_backend_or_entrypoint() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    banned = {
        "OCP",
        "DracoPy",
        "backend.ai_classifier",
        "backend.draco_engine",
        "backend.integrations",
        "backend.mesh_doctor",
        "backend.organizer",
        "backend.parametric",
        "backend.printer_bridge",
        "backend.printers",
        "backend.production_kits",
        "backend.turntable_pack",
        "backend.windows_thumbnails",
    }
    py_files = list((repo_root / "backend").glob("*.py")) + [repo_root / "polyvault.py"]
    for fp in py_files:
        tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned and alias.name not in banned, (
                        f"Banned import {alias.name} in {fp}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in banned and node.module not in banned, (
                    f"Banned import-from {node.module} in {fp}"
                )


def test_frontend_has_no_maker_modals_slim_vendor_and_nifti_inspector() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    html = (repo_root / "frontend" / "index.html").read_text(encoding="utf-8")
    for banned_id in ("draco-modal", "printers-modal", "ai-modal", "organize-modal", "rules-modal", "filter-plate"):
        assert f'id="{banned_id}"' not in html, f"Maker element {banned_id} still present in index.html"

    app_js = (repo_root / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    assert '".nii.gz"' in app_js and '".nrrd"' in app_js

    vendor_three = repo_root / "frontend" / "vendor" / "three"
    if vendor_three.is_dir():
        total_bytes = sum(p.stat().st_size for p in vendor_three.rglob("*") if p.is_file())
        assert total_bytes < 2.5 * 1024 * 1024, f"Three.js vendor too heavy: {total_bytes / 1024 / 1024:.2f} MB"


def test_anatomy_preview_and_reveal_reject_path_traversal(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    data_dir = tmp_path / "data"
    nifti_path = tmp_path / "vol.nii.gz"
    _write_minimal_nifti_gz(nifti_path)

    srv = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=repo_root / "frontend")
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        srv.scanner.scan_sync([str(tmp_path)])
        mid = srv.db.query_models({"limit": 10})["items"][0]["id"]
        port = srv.server_address[1]

        # Path traversal on anatomy-preview.glb -> 400
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dicom/{mid}/anatomy-preview.glb?name=../polyvault.db")
            assert False, "Expected HTTPError 400"
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # Path traversal on reveal-export -> 400
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/dicom/{mid}/reveal-export",
            data=json.dumps({"filename": "..\\polyvault.db", "dry_run": True}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-PolyVault-Token": srv.api_token},
        )
        try:
            urllib.request.urlopen(req)
            assert False, "Expected HTTPError 400"
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # Verify health, medical-only /api/formats, and 404 on removed Maker endpoints
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health") as rh:
            health = json.loads(rh.read().decode("utf-8"))
        assert health["app"] == "PolyVault Radiology"

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/formats") as rf:
            fmts = json.loads(rf.read().decode("utf-8"))
        exts = {f["ext"] for g in fmts["groups"] for f in g["formats"]}
        assert exts == {".dcm", ".dicom", ".pano", ".rvg", ".nii", ".nii.gz", ".nrrd"}

        for removed_ep in ("/api/printers", "/api/draco/status", "/api/ai/config", "/api/kits"):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{removed_ep}")
                assert False, f"Removed endpoint {removed_ep} should return 404"
            except urllib.error.HTTPError as e:
                assert e.code == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_non_pixel_dicom_metadata_file_generates_fallback_thumbnail_zero_error(tmp_path: Path) -> None:
    import pydicom
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid

    scan_dir = tmp_path / "sr_exam"
    scan_dir.mkdir()
    sr_path = scan_dir / "report.dcm"
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.88.11"  # Basic Text SR
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(str(sr_path), {}, file_meta=fm, preamble=b"\0" * 128)
    ds.Modality = "SR"
    ds.PatientName = "TEST^NONPIXEL"
    ds.PatientID = "SR-001"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
    pydicom.dcmwrite(str(sr_path), ds, enforce_file_format=True)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    try:
        scanner = ScanManager(db=db, data_dir=data_dir)
        scanner.scan_sync([str(scan_dir)])
        st = scanner.get_status()
        assert st["errors_count"] == 0
        items = db.query_models({"limit": 10})["items"]
        assert len(items) == 1
        assert items[0]["thumb_path"] and Path(items[0]["thumb_path"]).is_file()
    finally:
        db.close()


def test_bulk_scan_cbct_skips_throwaway_mesh_and_highres_preview_glb_succeeds(tmp_path: Path) -> None:
    from backend.parsers import parse_3d_file
    from tests.test_dicom_engine import _write_synthetic_dental_cbct_series

    cbct_dir = tmp_path / "cbct_bulk"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=72)
    rep = sorted(cbct_dir.glob("*.dcm"))[36]

    # bulk_scan=True must skip throwaway Marching Cubes mesh while keeping full slice count & MPR thumb
    parsed_bulk = parse_3d_file(rep, cache_glb_path=None, bulk_scan=True)
    assert parsed_bulk.scene is None
    assert parsed_bulk.can_render_3d is True
    assert parsed_bulk.embedded_thumb_png and parsed_bulk.embedded_thumb_png[:8] == b"\x89PNG\r\n\x1a\n"
    assert parsed_bulk.extra_meta["dicom"]["slice_count"] == 72
    assert parsed_bulk.dim_z > 0

    # Interactive bulk_scan=False must build and export preview.glb cleanly
    glb_out = tmp_path / "preview.glb"
    parsed_full = parse_3d_file(rep, cache_glb_path=glb_out, bulk_scan=False)
    assert parsed_full.scene is not None
    assert parsed_full.face_count > 100
    assert glb_out.is_file() and glb_out.read_bytes()[:4] == b"glTF"
