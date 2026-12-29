"""Medical & dental 3D imaging parser (DICOM, CBCT, CT, MRI, PANO, RVG, NIfTI-1, NRRD)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

from backend.formats import get_format_spec, resolve_3d_extension

MAX_PREVIEW_GLB_FACES = 500_000


@dataclass
class ParsedModel:
    path: Path
    ext: str
    family: str
    vertex_count: int = 0
    face_count: int = 0
    body_count: int = 1
    is_watertight: bool = False
    is_point_cloud: bool = False
    dim_x: float = 0.0
    dim_y: float = 0.0
    dim_z: float = 0.0
    volume_cm3: float = 0.0
    area_cm2: float = 0.0
    can_render_3d: bool = False
    scene: trimesh.Scene | None = None
    point_cloud: dict[str, Any] | None = None
    point_cloud_xyz: np.ndarray | None = None
    point_cloud_rgb: np.ndarray | None = None
    preview_tris: np.ndarray | None = None
    preview_face_rgb: np.ndarray | None = None
    embedded_thumb_png: bytes | None = None
    extra_meta: dict[str, Any] = field(default_factory=dict)


def _finalize_scene_metrics(
    parsed: ParsedModel,
    scene: trimesh.Scene,
    *,
    fast_metrics: bool = False,
    drop_scene: bool = False,
) -> ParsedModel:
    geoms = [
        g
        for g in scene.geometry.values()
        if isinstance(g, trimesh.Trimesh) and len(g.vertices) > 0
    ]
    if not geoms:
        return parsed

    total_verts = sum(int(len(g.vertices)) for g in geoms)
    total_faces = sum(int(len(g.faces)) for g in geoms)
    parsed.vertex_count = total_verts
    parsed.face_count = total_faces
    parsed.body_count = max(1, len(geoms))
    parsed.can_render_3d = total_faces > 0 or total_verts > 0

    try:
        bounds = scene.bounds
        if bounds is not None and len(bounds) == 2:
            extents = np.abs(bounds[1] - bounds[0])
            parsed.dim_x = round(float(extents[0]), 2)
            parsed.dim_y = round(float(extents[1]), 2)
            parsed.dim_z = round(float(extents[2]), 2)
    except Exception:
        pass

    if not fast_metrics:
        vol_mm3 = 0.0
        area_mm2 = 0.0
        watertight_all = True
        for g in geoms:
            try:
                area_mm2 += float(g.area)
            except Exception:
                pass
            try:
                wt = bool(g.is_watertight)
                watertight_all = watertight_all and wt
                if wt:
                    vol_mm3 += abs(float(g.volume))
            except Exception:
                watertight_all = False
        parsed.is_watertight = watertight_all and total_faces > 0
        parsed.area_cm2 = round(area_mm2 / 100.0, 2)
        parsed.volume_cm3 = round(vol_mm3 / 1000.0, 2)

    parsed.scene = None if drop_scene else scene
    return parsed


def _parse_dicom(path: Path, parsed: ParsedModel, *, bulk_scan: bool = False) -> ParsedModel:
    from skimage.measure import marching_cubes

    from backend.dicom_engine import (
        compute_dynamic_window_presets,
        get_cached_series_from_file,
        load_series_for_bulk_scan,
        render_mpr_orthoslices_png_bytes,
    )

    if bulk_scan:
        series, vol = load_series_for_bulk_scan(path, anonymize=True, max_slices=64)
    else:
        series, vol = get_cached_series_from_file(path, anonymize=True)

    hu_min = float(vol.min())
    hu_max = float(vol.max())
    presets, rec_key = compute_dynamic_window_presets(series, vol)
    rec_wl = float(presets[rec_key]["wl"])
    rec_ww = float(presets[rec_key]["ww"])
    threshold = (
        350.0
        if (hu_min < 350.0 < hu_max and rec_key != "mri_auto")
        else float((hu_min + hu_max) * 0.5)
    )

    parsed.embedded_thumb_png = render_mpr_orthoslices_png_bytes(
        series,
        vol,
        window_center=rec_wl,
        window_width=rec_ww,
        size=320 if bulk_scan else 512,
        fast_save=bulk_scan,
    )

    nz_v, ny_v, nx_v = (int(vol.shape[0]), int(vol.shape[1]), int(vol.shape[2]))
    nz = int(series.shape_zyx[0]) if series.shape_zyx[0] > 0 else nz_v
    ny = int(series.shape_zyx[1]) if series.shape_zyx[1] > 0 else ny_v
    nx = int(series.shape_zyx[2]) if series.shape_zyx[2] > 0 else nx_v
    dz, dy, dx = series.spacing_mm
    parsed.extra_meta["dicom"] = {
        "series_uid": series.series_uid,
        "modality": series.modality,
        "series_description": series.series_description,
        "patient_label": series.patient_label,
        "anonymized": series.anonymized,
        "shape_zyx": [nz, ny, nx],
        "spacing_mm": [float(dz), float(dy), float(dx)],
        "slice_count": nz,
        "hu_min": round(hu_min, 1),
        "hu_max": round(hu_max, 1),
        "threshold_hu": round(threshold, 1),
        "recommended_preset": rec_key,
    }
    parsed.extra_meta["dicom_title"] = (
        f"{series.modality} - {series.series_description} ({nz} coupes)"
        if nz > 1
        else f"{series.modality} - {series.series_description} (2D)"
    )

    # During Phase 2 bulk indexing, embedded_thumb_png is already rendered and no .glb is exported:
    # skip throwaway Marching Cubes / 2.5D Trimesh construction (10x-20x faster, flat RAM).
    if bulk_scan:
        parsed.dim_x = round(float(nx * dx), 2)
        parsed.dim_y = round(float(ny * dy), 2)
        parsed.dim_z = round(float(nz * dz), 2)
        parsed.can_render_3d = True
        return parsed

    if nz == 1:
        sl = vol[0, :, :]
        step_y = max(1, ny_v // 90)
        step_x = max(1, nx_v // 160)
        sub = sl[::step_y, ::step_x]
        gh, gw = sub.shape
        if gh >= 2 and gw >= 2:
            low = rec_wl - rec_ww * 0.5
            high = rec_wl + rec_ww * 0.5
            norm = np.clip((sub - low) / max(high - low, 1e-4), 0.0, 1.0)
            phys_w = max(nx * dx, 20.0)
            phys_h = max(ny * dy, 20.0)
            xs = np.linspace(-phys_w * 0.5, phys_w * 0.5, gw, dtype=np.float32)
            ys = np.linspace(phys_h * 0.5, -phys_h * 0.5, gh, dtype=np.float32)
            xx, yy = np.meshgrid(xs, ys)
            zz = (norm * 2.5).astype(np.float32)
            verts = np.stack([xx.ravel(), yy.ravel(), zz.ravel()], axis=-1)
            idx_grid = np.arange(gh * gw, dtype=np.int32).reshape(gh, gw)
            f1 = np.stack(
                [idx_grid[:-1, :-1].ravel(), idx_grid[1:, :-1].ravel(), idx_grid[1:, 1:].ravel()],
                axis=-1,
            )
            f2 = np.stack(
                [idx_grid[:-1, :-1].ravel(), idx_grid[1:, 1:].ravel(), idx_grid[:-1, 1:].ravel()],
                axis=-1,
            )
            faces = np.vstack([f1, f2])
            gray = (norm.ravel() * 255.0).astype(np.uint8)
            vcols = np.stack([gray, gray, gray, np.full_like(gray, 255)], axis=-1)
            plate = trimesh.Trimesh(vertices=verts, faces=faces, vertex_colors=vcols, process=False)
            return _finalize_scene_metrics(parsed, trimesh.Scene(plate))

    if nz_v >= 2 and ny_v >= 2 and nx_v >= 2 and hu_min < threshold < hu_max:
        padded = np.pad(vol, pad_width=1, mode="constant", constant_values=-1000.0)
        mc_step = max(1, math.ceil(max(vol.shape) / 180))
        verts, faces, _, _ = marching_cubes(
            padded,
            level=float(threshold),
            spacing=series.spacing_mm,
            step_size=mc_step,
        )
        verts_xyz = verts[:, [2, 1, 0]]
        mesh = trimesh.Trimesh(vertices=verts_xyz, faces=faces, process=False)
        mesh.visual.face_colors = np.tile(np.array([235, 224, 200, 255], dtype=np.uint8), (len(faces), 1))
        return _finalize_scene_metrics(parsed, trimesh.Scene(mesh))

    parsed.dim_x = round(float(nx * dx), 2)
    parsed.dim_y = round(float(ny * dy), 2)
    parsed.dim_z = round(float(nz * dz), 2)
    return parsed


def export_preview_cache(parsed: ParsedModel, cache_glb_path: Path) -> Path | None:
    cache_glb_path.parent.mkdir(parents=True, exist_ok=True)
    if parsed.scene is not None and len(parsed.scene.geometry) > 0:
        if parsed.face_count > MAX_PREVIEW_GLB_FACES:
            return None
        try:
            glb_bytes = parsed.scene.export(file_type="glb")
            if isinstance(glb_bytes, (bytes, bytearray)) and len(glb_bytes) > 0:
                cache_glb_path.write_bytes(bytes(glb_bytes))
                return cache_glb_path
        except Exception:
            return None
    return None


def parse_3d_file(
    path: Path,
    cache_glb_path: Path | None = None,
    *,
    bulk_scan: bool = False,
) -> ParsedModel:
    """Parse a supported medical imaging file (DICOM, PANO, RVG, NIfTI, NRRD)."""
    ext = resolve_3d_extension(path.name) or path.suffix.lower()
    spec = get_format_spec(ext)
    family = spec.family if spec else "radiology_dicom"
    parsed = ParsedModel(path=path, ext=ext, family=family)
    if spec is None:
        parsed.extra_meta["parse_error"] = f"Unsupported non-medical format: {ext}"
        return parsed

    try:
        parsed = _parse_dicom(path, parsed, bulk_scan=bulk_scan)
    except Exception as exc:
        parsed.extra_meta["parse_error"] = str(exc)[:200]

    if cache_glb_path is not None and not bulk_scan and parsed.scene is not None:
        export_preview_cache(parsed, cache_glb_path)

    return parsed


def parse_3d_bytes(
    data: bytes,
    filename: str,
    *,
    cache_glb_path: Path | None = None,
    bulk_scan: bool = False,
) -> ParsedModel:
    """Parse in-memory medical imaging bytes via a temporary file (for virtual archive entries)."""
    import tempfile

    ext = resolve_3d_extension(filename) or Path(filename).suffix.lower()
    spec = get_format_spec(ext)
    family = spec.family if spec else "radiology_dicom"
    if spec is None:
        parsed = ParsedModel(path=Path(filename), ext=ext, family=family)
        parsed.extra_meta["parse_error"] = f"Unsupported non-medical format: {ext}"
        return parsed

    with tempfile.TemporaryDirectory(prefix="pv_rad_mem_") as tmpd:
        tmp_file = Path(tmpd) / Path(filename).name
        tmp_file.write_bytes(data)
        parsed = parse_3d_file(tmp_file, cache_glb_path=cache_glb_path, bulk_scan=bulk_scan)
        parsed.path = Path(filename)
        return parsed
