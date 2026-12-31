# PyInstaller spec for PolyVault Radiology (Lightweight 100% Medical Imaging Edition)
# Build via tools/build_exe.ps1. Zero OpenCASCADE (OCP), zero DracoPy, slim Three.js (< 2.5 MB).
import importlib.util
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

root = Path(SPECPATH).parent
datas = [
    (str(root / "frontend"), "frontend"),
]
ico_path = root / "docs" / "assets" / "polyvault.ico"
if ico_path.is_file():
    datas.append((str(ico_path), "docs/assets"))

binaries = []
for pkg in ("manifold3d", "gdcm", "_gdcm", "wgpu", "onnxruntime"):
    if importlib.util.find_spec(pkg) is not None:
        binaries += collect_dynamic_libs(pkg)
        if pkg in ("wgpu", "onnxruntime"):
            datas += collect_data_files(pkg)

for pkg in ("pydicom",):
    if importlib.util.find_spec(pkg) is not None:
        datas += collect_data_files(pkg)

if importlib.util.find_spec("_gdcm") is not None:
    datas += collect_data_files("_gdcm", includes=["**/*.xml"])

hiddenimports = [
    "backend",
    "backend.server",
    "backend.database",
    "backend.scanner",
    "backend.parsers",
    "backend.formats",
    "backend.classifier",
    "backend.ai_studio",
    "backend.archive_vfs",
    "backend.auto_updater",
    "backend.backup_sync",
    "backend.dentavault_bridge",
    "backend.dicom_anatomy_printer",
    "backend.dicom_anonymizer",
    "backend.dicom_engine",
    "backend.gpu_runtime",
    "backend.nifti_nrrd_loader",
    "backend.thumbnails",
    "backend.tray",
    "backend.watcher",
    "backend.windows_context_menu",
    "manifold3d",
    "lxml",
    "lxml.etree",
    "networkx",
    "pydicom",
    "pydicom.encoders.gdcm",
    "pydicom.pixel_data_handlers.gdcm_handler",
    "pydicom.pixel_data_handlers.numpy_handler",
    "gdcm",
    "_gdcm",
    "skimage.measure",
    "skimage.filters",
    "scipy.ndimage",
    "wgpu",
    "onnxruntime",
]

for pkg in ("pydicom", "gdcm", "_gdcm", "wgpu"):
    if importlib.util.find_spec(pkg) is not None:
        hiddenimports += collect_submodules(pkg)

excludes = [
    "OCP",
    "cadquery",
    "DracoPy",
    "mapbox_earcut",
    "shapely",
    "tkinter",
    "pytest",
    "ruff",
    "playwright",
    "PySide6",
    "PyQt5",
    "PyQt6",
    "matplotlib",
    "IPython",
]

a = Analysis(
    [str(root / "polyvault.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

gui_exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PolyVaultRadiology",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ico_path) if ico_path.is_file() else None,
)

cli_exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PolyVaultRadiology-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=str(ico_path) if ico_path.is_file() else None,
)

coll = COLLECT(
    gui_exe,
    cli_exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="PolyVaultRadiology",
)
