"""Zero-PHI clinical imaging classifier for PolyVault Radiology."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.parsers import ParsedModel


@dataclass(frozen=True)
class ThemeDef:
    label_fr: str
    label_en: str
    color: str
    icon: str
    keywords: tuple[str, ...] = ()


BUILTIN_THEMES: list[ThemeDef] = [
    ThemeDef(
        label_fr="CBCT & Dentaire 3D",
        label_en="CBCT & Dental 3D",
        color="#06b6d4",
        icon="🦷",
        keywords=("cbct", "cone beam", "dental", "dentaire", "mandible", "maxilla", "implant", "tooth", "teeth"),
    ),
    ThemeDef(
        label_fr="Scanner CT & Osseux",
        label_en="CT Scan & Bone",
        color="#0ea5e9",
        icon="🦴",
        keywords=("ct", "scanner", "skull", "crane", "spine", "rachis", "bone", "os", "thorax", "abdomen"),
    ),
    ThemeDef(
        label_fr="IRM & Tissus Mous",
        label_en="MRI & Soft Tissue",
        color="#14b8a6",
        icon="🧠",
        keywords=("mr", "mri", "irm", "t1", "t2", "flair", "brain", "cerveau", "knee", "genou"),
    ),
    ThemeDef(
        label_fr="Radiologie Dentaire 2D",
        label_en="2D Dental Radiography",
        color="#38bdf8",
        icon="🩻",
        keywords=("pano", "panoramic", "panoramique", "rvg", "px", "io", "intraoral", "ceph"),
    ),
    ThemeDef(
        label_fr="Volumes NIfTI & NRRD",
        label_en="NIfTI & NRRD Volumes",
        color="#0284c7",
        icon="🧊",
        keywords=("nifti", "nrrd", "seg", "segmentation", "label", "atlas"),
    ),
]

THEME_MAP: dict[str, ThemeDef] = {t.label_fr: t for t in BUILTIN_THEMES}
THEME_COLORS: dict[str, str] = {t.label_fr: t.color for t in BUILTIN_THEMES}


@dataclass
class ClassificationResult:
    theme: str
    theme_color: str
    project_name: str
    project_root: str
    auto_tags: list[str] = field(default_factory=list)


def get_theme_color(theme_name: str) -> str:
    return THEME_COLORS.get(theme_name, "#06b6d4")


def classify_model(
    path: Path,
    parsed: ParsedModel,
    *,
    custom_rules: list[dict[str, Any]] | None = None,
    scan_root: Path | None = None,
) -> ClassificationResult:
    """Classify a medical imaging series strictly from modality/extension with Zero-PHI project masking."""
    ext = (parsed.ext or path.suffix).lower()
    dicom_meta = parsed.extra_meta.get("dicom") or {}
    modality = str(dicom_meta.get("modality") or "").upper().strip()
    desc_low = str(dicom_meta.get("series_description") or "").lower()
    anon_pat = str(dicom_meta.get("patient_label") or "ANON").strip() or "ANON"

    theme = "Scanner CT & Osseux"
    if ext in (".pano", ".rvg") or modality in ("PX", "IO", "CR", "DX"):
        theme = "Radiologie Dentaire 2D"
    elif ext in (".nii", ".nii.gz", ".nrrd"):
        theme = "IRM & Tissus Mous" if modality == "MR" else "Volumes NIfTI & NRRD"
    elif modality == "MR":
        theme = "IRM & Tissus Mous"
    elif any(k in desc_low for k in ("cbct", "cone", "dental", "dentaire", "maxilla", "mandib", "implant", "tooth")):
        theme = "CBCT & Dentaire 3D"
    elif modality in ("CT", "CBCT"):
        shape = dicom_meta.get("shape_zyx") or []
        spacing = dicom_meta.get("spacing_mm") or []
        if len(spacing) == 3 and all(0.05 <= float(s) <= 0.45 for s in spacing) and len(shape) == 3:
            theme = "CBCT & Dentaire 3D"
        else:
            theme = "Scanner CT & Osseux"

    if custom_rules:
        for rule in custom_rules:
            rtype = str(rule.get("rule_type") or "").lower()
            pat = str(rule.get("pattern") or "").strip().lower()
            rtheme = str(rule.get("theme") or "").strip()
            if not pat or not rtheme:
                continue
            if rtype == "ext" and (ext == pat or ext == f".{pat.lstrip('.')}"):
                theme = rtheme
                break
            if rtype == "keyword" and (pat in desc_low or pat == modality.lower()):
                theme = rtheme
                break

    tags: list[str] = ["Zero-PHI"]
    if modality:
        tags.append(modality)
    if ext == ".pano":
        tags.append("Panoramique")
    elif ext == ".rvg":
        tags.append("RVG")
    elif ext in (".nii", ".nii.gz"):
        tags.append("NIfTI")
    elif ext == ".nrrd":
        tags.append("NRRD")
    elif ext in (".dcm", ".dicom"):
        tags.append("DICOM")

    slice_count = int(dicom_meta.get("slice_count") or 0)
    if slice_count > 1:
        tags.append("3D Volume")
    elif slice_count == 1:
        tags.append("2D")

    return ClassificationResult(
        theme=theme,
        theme_color=get_theme_color(theme),
        project_name=f"Patient {anon_pat}",
        project_root="DICOM_ANONYMIZED",
        auto_tags=list(dict.fromkeys(tags)),
    )
