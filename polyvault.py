"""PolyVault Radiology — Main CLI and Windows desktop application launcher."""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from backend.server import create_server
from backend.tray import SystemTrayManager
from tools.extract_vendor import extract_three_vendor

CHROME_PATHS = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
]


def get_bundle_root() -> Path:
    """Return the root directory containing frontend/ and bundled assets (supports PyInstaller frozen mode)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def is_radiology_edition() -> bool:
    """PolyVault Radiology is always the standalone medical imaging edition."""
    return True


def get_default_data_dir(bundle_root: Path) -> Path:
    """Return a writable data directory (LOCALAPPDATA when frozen, isolated from PolyVault 3D Maker)."""
    if getattr(sys, "frozen", False):
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(local_app) / "PolyVault3D-Radiology" / "data"
    return bundle_root / "data"


def _open_desktop_window(url: str) -> None:
    time.sleep(0.4)
    for exe in CHROME_PATHS:
        if exe.is_file():
            try:
                subprocess.Popen([str(exe), f"--app={url}", "--window-size=1440,920"])
                return
            except OSError:
                pass
    webbrowser.open(url)


def try_forward_to_running_server(data_dir: Path, target_path: Path, mode: str = "open") -> str | None:
    """Forward --open / --open-path to an already-running local PolyVault Radiology instance."""
    session_file = Path(data_dir) / ".server_session.json"
    if not session_file.is_file():
        return None
    try:
        sess = json.loads(session_file.read_text(encoding="utf-8"))
        base_url = str(sess.get("url") or "").rstrip("/")
        token = str(sess.get("token") or "")
        if not base_url or not token:
            return None
        payload = json.dumps({"path": str(target_path.resolve()), "mode": mode}).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/api/cli/open-path",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            target_hash = str(data.get("target_hash") or "#view=models")
            return f"{base_url}/{target_hash}"
    except Exception:
        return None


def try_get_running_server_url(data_dir: Path) -> str | None:
    """Return the URL of an already-running local PolyVault Radiology instance sharing this data_dir."""
    session_file = Path(data_dir) / ".server_session.json"
    if not session_file.is_file():
        return None
    try:
        sess = json.loads(session_file.read_text(encoding="utf-8"))
        base_url = str(sess.get("url") or "").rstrip("/")
        if not base_url:
            return None
        req = urllib.request.Request(f"{base_url}/api/lifecycle/status", method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if isinstance(payload, dict) and ("active_clients" in payload or "auto_exit_on_close" in payload):
                    return base_url
    except Exception:
        try:
            session_file.unlink()
        except OSError:
            pass
        return None
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="PolyVault Radiology — Imagerie Médicale & CBCT 3D locale")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8775)
    parser.add_argument("--data-dir", default="")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-tray", action="store_true", help="Désactive l'icône en barre système Windows")
    parser.add_argument("--auto-exit-on-close", action="store_true", help="Quitte le serveur à la fermeture de la fenêtre")
    parser.add_argument("--open", "--open-path", dest="open_path", default="", help="Indexe et ouvre un examen ou dossier médical")
    parser.add_argument("--scan", default="", help="Lance un scan synchrone d'un dossier médical puis ouvre l'application")
    parser.add_argument("--anonymize-dicom", default="", help="Exporte une copie DICOM/CBCT/Pano/RVG 100% anonymisée (sans nom patient)")
    parser.add_argument("--anon-out", default="", help="Dossier de destination pour --anonymize-dicom")
    args = parser.parse_args()

    bundle_root = get_bundle_root()
    if str(args.data_dir or "").strip():
        data_dir = Path(args.data_dir)
        if not data_dir.is_absolute():
            data_dir = bundle_root / data_dir
    else:
        data_dir = get_default_data_dir(bundle_root)

    # Non-destructive batch DICOM/Pano/CBCT/RVG PHI anonymizer CLI
    if str(args.anonymize_dicom or "").strip():
        from backend.dicom_anonymizer import anonymize_series_or_folder

        src_anon = Path(args.anonymize_dicom)
        dst_anon = Path(args.anon_out) if str(args.anon_out or "").strip() else (data_dir / "anonymized_dicom")
        res = anonymize_series_or_folder(src_anon, dst_anon)
        print(
            f"Anonymisation terminée : {res['exported_files']} fichier(s), "
            f"{res['patients_count']} patient(s) anonymisé(s) -> {res['output_dir']}"
        )
        sys.exit(0 if res["exported_files"] > 0 else 1)

    if not getattr(sys, "frozen", False):
        extract_three_vendor(bundle_root)

    frontend_dir = bundle_root / "frontend"

    cli_path_raw = str(args.open_path or "").strip()
    if cli_path_raw:
        cli_target = Path(cli_path_raw).resolve()
        forwarded_url = try_forward_to_running_server(data_dir, cli_target, mode="open")
        if forwarded_url:
            if not args.no_browser:
                _open_desktop_window(forwarded_url)
            return
    else:
        running_url = try_get_running_server_url(data_dir)
        if running_url:
            if not args.no_browser:
                _open_desktop_window(running_url)
            return

    try:
        server = create_server(args.host, args.port, data_dir=data_dir, frontend_dir=frontend_dir)
    except OSError:
        server = create_server(args.host, 0, data_dir=data_dir, frontend_dir=frontend_dir)
    if args.auto_exit_on_close:
        server.auto_exit_on_close = True

    initial_hash = ""
    if cli_path_raw:
        cli_target = Path(cli_path_raw).resolve()
        if cli_target.exists():
            scan_root = cli_target.parent if cli_target.is_file() else cli_target
            server.scanner.scan_sync([str(scan_root)])
            if cli_target.is_file():
                found = server.db.query_models({"folder_prefix": str(cli_target), "limit": 5})
                mid = int(found["items"][0]["id"]) if found["items"] else None
                if mid is not None:
                    initial_hash = f"/#model={mid}"
    elif str(args.scan or "").strip():
        scan_dir = Path(args.scan).resolve()
        if scan_dir.exists():
            server.scanner.scan_sync([str(scan_dir)])

    base_url = f"http://{args.host}:{server.server_address[1]}"
    url = f"{base_url}{initial_hash}"
    print(f"PolyVault Radiology démarré sur {url} (Ctrl+C pour quitter)")

    icon_candidate = bundle_root / "docs" / "assets" / "polyvault.ico"
    if not icon_candidate.is_file():
        icon_candidate = Path(sys.executable).resolve().parent / "polyvault.ico"

    tray = SystemTrayManager(
        icon_path=icon_candidate if icon_candidate.is_file() else None,
        on_open=lambda: _open_desktop_window(base_url),
        on_scan=lambda: _open_desktop_window(f"{base_url}/#scan=1"),
        on_open_data=lambda: os.startfile(str(data_dir)) if os.name == "nt" and data_dir.exists() else None,
        on_quit=lambda: threading.Thread(target=server.shutdown, daemon=True).start(),
        enabled=not args.no_tray,
    )
    tray.start()

    if not args.no_browser:
        threading.Thread(target=_open_desktop_window, args=(url,), daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tray.stop()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
