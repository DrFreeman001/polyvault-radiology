"""Registry of medical & dental imaging file formats (EN/FR) for PolyVault Radiology."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class FormatSpec:
    ext: str
    label: str
    family: str
    family_label_fr: str
    family_label_en: str
    can_parse_3d: bool
    badge_color: str
    description_fr: str
    description_en: str

    def to_dict(self) -> dict:
        return asdict(self)


FAMILY_LABELS_FR: dict[str, str] = {
    "radiology_dicom": "Radiologie Médicale & CBCT Dentaire",
}

FAMILY_LABELS_EN: dict[str, str] = {
    "radiology_dicom": "Medical Radiology & Dental CBCT",
}


def _spec(
    ext: str,
    label: str,
    family: str,
    can_parse: bool,
    color: str,
    desc_fr: str,
    desc_en: str,
) -> FormatSpec:
    return FormatSpec(
        ext=ext,
        label=label,
        family=family,
        family_label_fr=FAMILY_LABELS_FR[family],
        family_label_en=FAMILY_LABELS_EN[family],
        can_parse_3d=can_parse,
        badge_color=color,
        description_fr=desc_fr,
        description_en=desc_en,
    )


_SPECS: list[FormatSpec] = [
    _spec(
        ".dcm",
        "DICOM",
        "radiology_dicom",
        True,
        "#06b6d4",
        "Volume DICOM 3D / Coupes MPR CBCT, CT & IRM",
        "DICOM 3D Volume / CBCT, CT & MRI MPR Slices",
    ),
    _spec(
        ".dicom",
        "DICOM",
        "radiology_dicom",
        True,
        "#06b6d4",
        "Volume DICOM 3D / Coupes MPR CBCT, CT & IRM",
        "DICOM 3D Volume / CBCT, CT & MRI MPR Slices",
    ),
    _spec(
        ".pano",
        "PANO",
        "radiology_dicom",
        True,
        "#0ea5e9",
        "Radiographie Panoramique Dentaire DICOM",
        "Dental Panoramic DICOM Radiograph",
    ),
    _spec(
        ".rvg",
        "RVG",
        "radiology_dicom",
        True,
        "#38bdf8",
        "Radiographie Intra-Orale DICOM RVG",
        "Intra-Oral RVG DICOM Radiograph",
    ),
    _spec(
        ".nii",
        "NIFTI",
        "radiology_dicom",
        True,
        "#14b8a6",
        "Volume 3D NIfTI-1 (Neuro-imagerie, IRM, CT, Segmentations)",
        "NIfTI-1 3D Volume (Neuroimaging, MRI, CT, Segmentations)",
    ),
    _spec(
        ".nii.gz",
        "NIFTI.GZ",
        "radiology_dicom",
        True,
        "#0d9488",
        "Volume 3D NIfTI-1 compressé GZip (IRM, CT, Segmentations)",
        "GZip-Compressed NIfTI-1 3D Volume (MRI, CT, Segmentations)",
    ),
    _spec(
        ".nrrd",
        "NRRD",
        "radiology_dicom",
        True,
        "#0284c7",
        "Volume 3D NRRD (3D Slicer, CT/CBCT, Segmentations)",
        "NRRD 3D Volume (3D Slicer, CT/CBCT, Segmentations)",
    ),
]

FORMAT_REGISTRY: dict[str, FormatSpec] = {spec.ext: spec for spec in _SPECS}
SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(FORMAT_REGISTRY.keys())


def resolve_3d_extension(filename: str) -> str:
    """Resolve canonical medical imaging extension (including compound *.nii.gz)."""
    low = str(filename or "").strip().lower()
    if not low:
        return ""
    if low.endswith(".nii.gz"):
        return ".nii.gz"
    ext = Path(low).suffix.lower()
    return ext if ext in SUPPORTED_EXTENSIONS else ""


def get_format_spec(ext: str) -> FormatSpec | None:
    low = ext.lower()
    if not low.startswith("."):
        low = "." + low
    return FORMAT_REGISTRY.get(low)


def list_format_families() -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for spec in _SPECS:
        groups.setdefault(spec.family, []).append(spec.to_dict())
    return [
        {
            "family": family,
            "label_fr": FAMILY_LABELS_FR[family],
            "label_en": FAMILY_LABELS_EN[family],
            "formats": items,
        }
        for family, items in groups.items()
    ]


list_formats_grouped = list_format_families


def is_valid_3d_file(path: Path) -> bool:
    """Validate that a candidate file is a non-empty supported medical imaging file."""
    name = path.name
    if not name or name.startswith("._"):
        return False
    ext = resolve_3d_extension(name)
    if not ext or ext not in FORMAT_REGISTRY:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    return st.st_size > 0
