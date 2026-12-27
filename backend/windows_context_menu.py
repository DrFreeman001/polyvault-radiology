"""Per-user (HKCU) Windows Explorer right-click context menu manager for PolyVault Radiology."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

OPEN_EXTENSIONS: tuple[str, ...] = (
    ".dcm",
    ".dicom",
    ".pano",
    ".rvg",
    ".nii",
    ".nrrd",
)

DEFAULT_REGISTRY_ROOT = r"Software\Classes"
_OPEN_KEY = "polyvault3d_rad.open"


def _launcher_command(flag: str, project_root: Path | None = None) -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" {flag} "%1"'
    root = project_root or Path(__file__).resolve().parent.parent
    entry = root / "polyvault.py"
    py_exe = Path(sys.executable)
    pythonw = py_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.is_file() else py_exe
    return f'"{exe}" "{entry}" {flag} "%1"'


def _delete_tree_hkcu(winreg: Any, subkey: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_ALL_ACCESS) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                except OSError:
                    break
                _delete_tree_hkcu(winreg, f"{subkey}\\{child}")
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
    except OSError:
        pass


def get_context_menu_status(registry_root: str = DEFAULT_REGISTRY_ROOT) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "installed": False, "registered_count": 0}
    import winreg

    checked = [
        f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_OPEN_KEY}\\command"
        for ext in OPEN_EXTENSIONS
    ] + [f"{registry_root}\\Directory\\shell\\{_OPEN_KEY}\\command"]

    found = 0
    for sub in checked:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ):
                found += 1
        except OSError:
            pass
    return {
        "supported": True,
        "installed": found > 0,
        "registered_count": found,
        "total_expected": len(checked),
    }


def install_context_menu(
    lang: str = "fr",
    *,
    registry_root: str = DEFAULT_REGISTRY_ROOT,
    project_root: Path | None = None,
) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "installed": False, "registered_count": 0}
    import winreg

    is_en = str(lang or "fr").lower().startswith("en")
    open_label = "Open in PolyVault Radiology" if is_en else "Ouvrir dans PolyVault Radiology"
    open_cmd = _launcher_command("--open", project_root)
    icon_val = str(Path(sys.executable).resolve()) if getattr(sys, "frozen", False) else ""

    targets = [
        f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_OPEN_KEY}"
        for ext in OPEN_EXTENSIONS
    ] + [f"{registry_root}\\Directory\\shell\\{_OPEN_KEY}"]

    for sub in targets:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, sub) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, open_label)
            if icon_val:
                winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon_val)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{sub}\\command") as cmd_key:
            winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, open_cmd)

    return get_context_menu_status(registry_root=registry_root)


def uninstall_context_menu(registry_root: str = DEFAULT_REGISTRY_ROOT) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "installed": False, "registered_count": 0}
    import winreg

    for ext in OPEN_EXTENSIONS:
        _delete_tree_hkcu(
            winreg, f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_OPEN_KEY}"
        )
    _delete_tree_hkcu(winreg, f"{registry_root}\\Directory\\shell\\{_OPEN_KEY}")
    return get_context_menu_status(registry_root=registry_root)
