"""Non-destructive DICOM PS3.15 Basic Profile PHI Anonymizer (.dcm, .dicom, .pano, .rvg)."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path
from typing import Any

import pydicom

from backend.dicom_engine import RADIOLOGY_DICOM_EXTS, group_dicom_dir_shallow

# DICOM PS3.15 Basic Application Level Confidentiality Profile identity, date/time & location tags to scrub
_PHI_EMPTY_TAGS: tuple[str, ...] = (
    "PatientName",
    "PatientID",
    "PatientBirthDate",
    "PatientBirthTime",
    "PatientSex",
    "PatientAge",
    "PatientSize",
    "PatientWeight",
    "PatientAddress",
    "PatientTelephoneNumbers",
    "PatientMotherBirthName",
    "OtherPatientIDs",
    "OtherPatientNames",
    "OtherPatientIDsSequence",
    "IssuerOfPatientID",
    "EthnicGroup",
    "PatientComments",
    "PatientInsurancePlanCodeSequence",
    "PatientPrimaryLanguageCodeSequence",
    "PatientReligiousPreference",
    "Occupation",
    "AdditionalPatientHistory",
    "AdmittingDiagnosesDescription",
    "AdmissionID",
    "IssuerOfAdmissionID",
    "CurrentPatientLocation",
    "PatientInstitutionResidence",
    "MedicalRecordLocator",
    "MilitaryRank",
    "BranchOfService",
    "InstitutionName",
    "InstitutionAddress",
    "InstitutionalDepartmentName",
    "ReferringPhysicianName",
    "ReferringPhysicianAddress",
    "ReferringPhysicianTelephoneNumbers",
    "PerformingPhysicianName",
    "NameOfPhysiciansReadingStudy",
    "OperatorsName",
    "RequestingPhysician",
    "ReviewerName",
    "AccessionNumber",
    "StudyID",
    "StationName",
    "DeviceSerialNumber",
    "PersonName",
    # PS3.15 clinical dates & times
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
    "AcquisitionDateTime",
    "PerformedProcedureStepStartDate",
    "PerformedProcedureStepStartTime",
    "PerformedProcedureStepEndDate",
    "PerformedProcedureStepEndTime",
    "OverlayDate",
    "OverlayTime",
    "CurveDate",
    "CurveTime",
    "VerificationDateTime",
    "ObservationDateTime",
)
_PHI_EMPTY_TAG_SET: frozenset[str] = frozenset(_PHI_EMPTY_TAGS)

# UID tags that must be deterministically remapped at top-level AND recursively inside all SQ sequences
_UID_REMAP_TAGS: frozenset[str] = frozenset(
    (
        "StudyInstanceUID",
        "SeriesInstanceUID",
        "SOPInstanceUID",
        "FrameOfReferenceUID",
        "SynchronizationFrameOfReferenceUID",
        "ReferencedSOPInstanceUID",
        "ReferencedSeriesInstanceUID",
        "ReferencedStudyInstanceUID",
        "ReferencedFrameOfReferenceUID",
        "RelatedFrameOfReferenceUID",
        "UID",
        "IrradiationEventUID",
        "ConcatenationUID",
        "DimensionOrganizationUID",
        "MediaStorageSOPInstanceUID",
        "TransactionUID",
        "AffectedSOPInstanceUID",
        "RequestedSOPInstanceUID",
        "StorageMediaFileSetUID",
    )
)

# Free-text descriptive tags to scrub for leaked patient name / ID tokens (recursively)
_FREE_TEXT_SCRUB_TAGS: frozenset[str] = frozenset(
    (
        "SeriesDescription",
        "StudyDescription",
        "ProtocolName",
        "ImageComments",
        "DerivationDescription",
        "PerformedProcedureStepDescription",
        "ScheduledProcedureStepDescription",
        "RequestedProcedureDescription",
        "ReasonForStudy",
        "ClinicalTrialSeriesDescription",
        "TextValue",
    )
)


def get_install_anon_salt(data_dir: Path | str | None = None) -> str:
    """Return (or generate & persist) a per-installation 256-bit random hex salt in data_dir/.anon_salt."""
    if data_dir is not None:
        base = Path(data_dir)
    else:
        env_dir = os.environ.get("POLYVAULT_DATA_DIR", "").strip()
        base = Path(env_dir) if env_dir else (Path.home() / ".polyvault_radiology")
    salt_file = base / ".anon_salt"
    try:
        if salt_file.is_file():
            existing = salt_file.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
    except OSError:
        pass
    new_salt = secrets.token_hex(32)
    try:
        base.mkdir(parents=True, exist_ok=True)
        salt_file.write_text(new_salt, encoding="utf-8")
    except OSError:
        pass
    return new_salt


def _resolve_salt(salt: str | None, data_dir: Path | str | None = None) -> str:
    if salt is None:
        return get_install_anon_salt(data_dir)
    return str(salt)


def compute_anon_patient_id(
    ds: pydicom.Dataset,
    salt: str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> str:
    """Compute a deterministic one-way ANON-XXXXXXXX identifier without storing raw PHI."""
    eff_salt = _resolve_salt(salt, data_dir)
    raw_pid = str(getattr(ds, "PatientID", "") or "").strip()
    raw_pname = str(getattr(ds, "PatientName", "") or "").strip()
    raw_study = str(getattr(ds, "StudyInstanceUID", "") or "").strip()
    key = f"{eff_salt}|{raw_pid}|{raw_pname}|{raw_study}".encode("utf-8", errors="ignore")
    digest = hashlib.blake2b(key, digest_size=4).hexdigest().upper()
    return f"ANON-{digest}"


def _remap_uid(raw_uid: str, salt: str) -> str:
    """Deterministically remap a DICOM UID into a valid 2.25.<128-bit-int> anonymized UID."""
    h = hashlib.blake2b(f"{salt}|uid|{raw_uid}".encode("utf-8", errors="ignore"), digest_size=16).digest()
    return f"2.25.{int.from_bytes(h, 'big')}"


def scrub_text_of_phi(text: str, raw_name: str, raw_id: str) -> str:
    """Remove case-insensitive tokens (>=2 chars; word-boundary safe for 2-char tokens) of PatientName/ID."""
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


def _scrub_dataset_recursive(
    root_ds: pydicom.Dataset,
    *,
    raw_name: str,
    raw_id: str,
    salt: str,
) -> None:
    """Recursively scrub PHI tags, dates/times, overlays (0x6000..0x60FF), PN VRs, free text & UIDs across all SQs."""
    tags_to_delete: list[tuple[pydicom.Dataset, pydicom.tag.BaseTag]] = []

    def _visitor(sub_ds: pydicom.Dataset, elem: pydicom.DataElement) -> None:
        tag = elem.tag
        # Strip all overlay groups (0x6000..0x60FF) which can contain burned-in patient text/annotations
        if 0x6000 <= tag.group <= 0x60FF:
            tags_to_delete.append((sub_ds, tag))
            return
        if tag.is_private:
            tags_to_delete.append((sub_ds, tag))
            return

        kw = elem.keyword or ""
        if kw in _PHI_EMPTY_TAG_SET:
            if elem.VR == "SQ":
                tags_to_delete.append((sub_ds, tag))
            else:
                try:
                    elem.value = ""
                except Exception:
                    tags_to_delete.append((sub_ds, tag))
            return

        if kw in _UID_REMAP_TAGS:
            raw_val = str(elem.value or "").strip()
            if raw_val:
                try:
                    elem.value = _remap_uid(raw_val, salt)
                except Exception:
                    pass
            return

        if kw in _FREE_TEXT_SCRUB_TAGS:
            try:
                elem.value = scrub_text_of_phi(str(elem.value or ""), raw_name, raw_id)
            except Exception:
                pass
            return

        # Scrub any remaining PersonName (PN) element inside nested sequences (preserve top-level PatientName)
        if elem.VR == "PN" and not (sub_ds is root_ds and kw == "PatientName"):
            try:
                elem.value = ""
            except Exception:
                tags_to_delete.append((sub_ds, tag))

    root_ds.walk(_visitor)

    for sub_ds, tag in tags_to_delete:
        try:
            if tag in sub_ds:
                del sub_ds[tag]
        except Exception:
            pass


def anonymize_dicom_file(
    src_path: Path,
    dst_path: Path,
    *,
    salt: str | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read src_path (read-only), recursively strip PS3.15 PHI, overlays & private tags, and write to dst_path."""
    eff_salt = _resolve_salt(salt, data_dir)
    src = Path(src_path)
    dst = Path(dst_path)
    ds = pydicom.dcmread(str(src), force=True)

    raw_name = str(getattr(ds, "PatientName", "") or "")
    raw_id = str(getattr(ds, "PatientID", "") or "")
    anon_id = compute_anon_patient_id(ds, salt=eff_salt)
    old_sop = str(getattr(ds, "SOPInstanceUID", "") or src.name)

    burned_in_raw = str(getattr(ds, "BurnedInAnnotation", "") or "").strip().upper()
    burned_in_warning = burned_in_raw == "YES"

    # Strip all vendor private tags first (pydicom recurses into sequences)
    try:
        ds.remove_private_tags()
    except Exception:
        pass

    # Recursively walk top-level dataset + all nested SQ sequences
    _scrub_dataset_recursive(ds, raw_name=raw_name, raw_id=raw_id, salt=eff_salt)

    # Replace patient identity & PS3.15 de-identification markers
    ds.PatientName = anon_id
    ds.PatientID = anon_id
    if burned_in_warning:
        ds.PatientIdentityRemoved = "NO"
        ds.DeidentificationMethod = "PS3.15 Basic Profile (WARN: BurnedInAnnotation=YES unredacted)"
    else:
        ds.PatientIdentityRemoved = "YES"
        ds.DeidentificationMethod = "PolyVault3D PS3.15 Basic Profile"

    # Ensure SOPInstanceUID & file_meta.MediaStorageSOPInstanceUID are always deterministically remapped
    new_sop = _remap_uid(old_sop, eff_salt)
    ds.SOPInstanceUID = new_sop
    if hasattr(ds, "file_meta") and ds.file_meta is not None:
        try:
            ds.file_meta.MediaStorageSOPInstanceUID = new_sop
        except Exception:
            pass

    dst.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(str(dst), enforce_file_format=True)

    return {
        "anon_id": anon_id,
        "modality": str(getattr(ds, "Modality", "OT") or "OT"),
        "output_path": str(dst.resolve()),
        "burned_in_warning": burned_in_warning,
    }


def anonymize_series_or_folder(
    src_target: Path,
    out_root: Path,
    *,
    salt: str | None = None,
    data_dir: Path | str | None = None,
    max_files: int = 50_000,
) -> dict[str, Any]:
    """Export a 100% de-identified DICOM copy of a single series/radiograph or an entire directory (never modifying src)."""
    eff_salt = _resolve_salt(salt, data_dir)
    src = Path(src_target).resolve()
    out = Path(out_root).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source introuvable : {src}")
    if out == src or out.is_relative_to(src):
        raise ValueError("Le dossier de sortie anonymisé doit être distinct du dossier source")

    files_to_process: list[Path] = []
    if src.is_file():
        if src.suffix.lower() not in RADIOLOGY_DICOM_EXTS:
            raise ValueError(f"Format non DICOM : {src.suffix}")
        # If it is a slice inside a multi-slice CBCT directory, export all slices of the same SeriesInstanceUID
        ds_hdr = pydicom.dcmread(str(src), stop_before_pixels=True, force=True)
        target_suid = str(getattr(ds_hdr, "SeriesInstanceUID", "") or "")
        series_list = group_dicom_dir_shallow(src.parent, anonymize=True)
        matched = next((s for s in series_list if s.series_uid == target_suid), None)
        if matched and len(matched.slice_paths) > 1:
            files_to_process = list(matched.slice_paths)
        else:
            files_to_process = [src]
    else:
        for root, _, filenames in os.walk(src):
            for fn in filenames:
                if len(files_to_process) >= max_files:
                    break
                p = Path(root) / fn
                if p.suffix.lower() in RADIOLOGY_DICOM_EXTS:
                    files_to_process.append(p)
            if len(files_to_process) >= max_files:
                break

    exported_count = 0
    errors_count = 0
    burned_in_files = 0
    patients: set[str] = set()
    series_dirs: set[str] = set()
    counters: dict[str, int] = {}

    for fp in files_to_process:
        try:
            hdr = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
            anon_id = compute_anon_patient_id(hdr, salt=eff_salt)
            mod = re.sub(r"[^A-Za-z0-9]+", "", str(getattr(hdr, "Modality", "DICOM") or "DICOM")).upper() or "DICOM"
            raw_suid = str(getattr(hdr, "SeriesInstanceUID", "") or fp.stem)
            series_short = hashlib.blake2b(f"{eff_salt}|{raw_suid}".encode("utf-8"), digest_size=4).hexdigest().upper()
            rel_dir = Path(anon_id) / f"{mod}_{series_short}"
            key = str(rel_dir)
            idx = counters.get(key, 0) + 1
            counters[key] = idx
            out_ext = fp.suffix.lower() if fp.suffix.lower() in (".dcm", ".pano", ".rvg") else ".dcm"
            dst_file = out / rel_dir / f"{mod.lower()}_{idx:04d}{out_ext}"
            res_one = anonymize_dicom_file(fp, dst_file, salt=eff_salt)
            exported_count += 1
            if res_one.get("burned_in_warning"):
                burned_in_files += 1
            patients.add(anon_id)
            series_dirs.add(str((out / rel_dir).resolve()))
        except Exception:
            errors_count += 1

    return {
        "ok": exported_count > 0 and errors_count == 0,
        "exported_files": exported_count,
        "errors": errors_count,
        "burned_in_warning": burned_in_files > 0,
        "burned_in_files": burned_in_files,
        "patient_identity_removed": "NO" if burned_in_files > 0 else "YES",
        "patients_count": len(patients),
        "series_count": len(series_dirs),
        "output_dir": str(out),
        "series_dirs": sorted(series_dirs)[:20],
    }
