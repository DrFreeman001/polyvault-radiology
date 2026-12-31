"""Multi-threaded HTTP + REST JSON API server for PolyVault Radiology."""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import importlib
import inspect
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from backend import __version__
from backend import thumbnails as _thumbnails_mod
from backend.ai_studio import (
    RADIOLOGY_AI_PRESETS,
    enhance_radiology_image,
    get_ai_studio_capabilities,
    load_ai_config,
    save_ai_config,
)
from backend.archive_vfs import is_virtual_archive_path, materialize_model_path, split_archive_path
from backend.database import LibraryDatabase
from backend.dentavault_bridge import export_anonymized_to_dentavault
from backend.dicom_anatomy_printer import build_anatomical_print_model
from backend.dicom_anonymizer import anonymize_series_or_folder, get_install_anon_salt
from backend.dicom_engine import (
    RADIOLOGY_DICOM_EXTS,
    RADIOLOGY_VOLUME_EXTS,
    compute_dynamic_window_presets,
    export_webgl_volume_brick,
    extract_dicom_isosurface_glb,
    get_cached_series_from_file,
    render_single_mpr_slice_png_bytes,
    render_single_mpr_slice_raw16_png_bytes,
    render_volume_raycast_png,
)
from backend.formats import list_formats_grouped
from backend.gpu_runtime import detect_gpu_inventory, load_gpu_config, save_gpu_config
from backend.parsers import parse_3d_file
from backend.scanner import (
    ScanManager,
    browse_directory,
    build_classifier_adapter,
    list_system_drives,
)
from backend.thumbnails import generate_model_thumbnail, render_multiview_sheet_png
from backend.watcher import FolderWatchManager
from backend.windows_context_menu import (
    get_context_menu_status,
    install_context_menu,
    uninstall_context_menu,
)

MIME_MAP: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


_VALID_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")


def _safe_float(val: Any, default: float) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def _parse_bool_flag(raw: Any, default: bool = True) -> bool:
    s = str(raw if raw is not None else "").strip().lower()
    if not s:
        return default
    if s in ("0", "false", "no", "off"):
        return False
    if s in ("1", "true", "yes", "on"):
        return True
    return default


def _optional_attr(module_name: str, attr_name: str) -> Any:
    try:
        mod = importlib.import_module(module_name)
    except Exception:
        return None
    return getattr(mod, attr_name, None)


_CGNAT_NET_V4 = ipaddress.IPv4Network("100.64.0.0/10")


def _is_valid_lan_or_tailscale_host(host_only: str) -> bool:
    """Allow only private/loopback/link-local/CGNAT IPs, local LAN/Tailscale suffixes, single-label hosts, or explicit allowlist."""
    cleaned = host_only.strip().lower()
    if not cleaned:
        return False
    bare = cleaned[1:-1] if cleaned.startswith("[") and cleaned.endswith("]") else cleaned
    try:
        ip = ipaddress.ip_address(bare)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET_V4:
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            v4 = ip.ipv4_mapped
            return bool(v4.is_loopback or v4.is_private or v4.is_link_local or v4 in _CGNAT_NET_V4)
        return False
    except ValueError:
        pass
    if not _VALID_HOSTNAME_RE.match(bare):
        return False
    extra_allowed = {
        h.strip().lower()
        for h in os.environ.get("POLYVAULT_ALLOWED_HOSTS", "").split(",")
        if h.strip()
    }
    if bare in extra_allowed:
        return True
    if bare.endswith((".ts.net", ".local", ".lan", ".home.arpa")):
        return True
    # Single-label LAN hostnames (e.g., "workstation", "nas-med") contain no dot
    if "." not in bare:
        return True
    return False


def _fallback_estimate_filament_and_cost(
    volume_cm3: float,
    area_cm2: float,
    *,
    material: str = "PLA",
    infill_pct: float = 15.0,
    wall_thickness_mm: float = 1.2,
    cost_per_kg: float | None = None,
) -> dict[str, Any]:
    profiles = {
        "PLA": (1.24, 22.0),
        "PETG": (1.27, 24.0),
        "ASA": (1.07, 29.0),
        "TPU": (1.21, 34.0),
        "ABS": (1.04, 23.0),
    }
    mat = (material or "PLA").strip().upper()
    density, default_eur = profiles.get(mat, profiles["PLA"])
    eur_kg = float(cost_per_kg) if cost_per_kg is not None else default_eur
    vol = max(0.0, float(volume_cm3 or 0.0))
    area = max(0.0, float(area_cm2 or 0.0))
    infill = max(0.0, min(100.0, float(infill_pct or 15.0)))
    shell_cm3 = min(vol, area * (max(0.4, float(wall_thickness_mm or 1.2)) / 10.0))
    interior_cm3 = max(0.0, vol - shell_cm3)
    effective_cm3 = round(shell_cm3 + interior_cm3 * (infill / 100.0), 3)
    grams = round(effective_cm3 * density, 2)
    meters_175mm = round(effective_cm3 / 2.40528, 2)
    estimated_cost_eur = round((grams / 1000.0) * eur_kg, 2)
    estimated_print_minutes = max(1, int(round(effective_cm3 * 2.4))) if effective_cm3 > 0 else 0
    return {
        "material": mat,
        "infill_pct": infill,
        "effective_cm3": effective_cm3,
        "grams": grams,
        "meters_175mm": meters_175mm,
        "estimated_cost_eur": estimated_cost_eur,
        "estimated_print_minutes": estimated_print_minutes,
    }


def _fallback_create_catalog_backup(db_path: Path, dest_dir: Path, *, max_keep: int = 5) -> dict[str, Any]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_gz = dest_dir / f"polyvault_backup_{ts}.db.gz"
    models_count = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "snapshot.db"
        src = sqlite3.connect(str(db_path))
        dst = sqlite3.connect(str(tmp_db))
        try:
            src.backup(dst)
            row = dst.execute("SELECT COUNT(*) FROM models WHERE is_missing = 0").fetchone()
            models_count = int(row[0]) if row else 0
        finally:
            dst.close()
            src.close()
        with tmp_db.open("rb") as f_in, gzip.open(out_gz, "wb", compresslevel=6) as f_out:
            while chunk := f_in.read(65536):
                f_out.write(chunk)
    digest = hashlib.sha256(out_gz.read_bytes()).hexdigest()
    created_iso = datetime.now(timezone.utc).isoformat()
    all_snaps = sorted(dest_dir.glob("polyvault_backup_*.db.gz"), key=lambda p: p.name, reverse=True)
    for old in all_snaps[max_keep:]:
        try:
            old.unlink()
        except OSError:
            pass
    return {
        "ok": True,
        "backup_path": str(out_gz),
        "filename": out_gz.name,
        "size_bytes": out_gz.stat().st_size,
        "sha256": digest,
        "models_count": models_count,
        "created_at_iso": created_iso,
    }


class PolyVaultHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        db: LibraryDatabase,
        scanner: ScanManager,
        data_dir: Path,
        frontend_dir: Path,
    ) -> None:
        self.db = db
        self.scanner = scanner
        self.data_dir = Path(data_dir)
        self.frontend_dir = Path(frontend_dir)
        self.api_token: str = secrets.token_urlsafe(32)
        self.active_clients: dict[str, float] = {}
        self.auto_exit_on_close: bool = False
        self._lifecycle_lock = threading.Lock()
        self._session_file = self.data_dir / ".server_session.json"
        self.watcher = FolderWatchManager(
            get_folders_fn=lambda: [f["path"] for f in self.db.list_watched_folders() if f.get("enabled")],
            on_folder_changed_fn=lambda folder: self.scanner.scan_folder_quick(folder),
            is_busy_fn=lambda: self.scanner.get_status().get("status") in ("scanning", "paused", "cancelling"),
            target_subtrees=True,
        )
        super().__init__(server_address, handler_cls)
        self._write_session_file()
        self.watcher.start()

    def _write_session_file(self) -> None:
        try:
            host = self.server_address[0] or "127.0.0.1"
            port = int(self.server_address[1])
            payload = {"url": f"http://{host}:{port}", "pid": os.getpid(), "token": self.api_token}
            self._session_file.parent.mkdir(parents=True, exist_ok=True)
            self._session_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def server_close(self) -> None:
        try:
            if getattr(self, "_session_file", None) is not None and self._session_file.is_file():
                self._session_file.unlink()
        except OSError:
            pass
        try:
            if getattr(self, "watcher", None) is not None:
                self.watcher.stop()
        finally:
            try:
                self.db.close()
            finally:
                super().server_close()


class PolyVaultHandler(BaseHTTPRequestHandler):
    server: PolyVaultHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _is_loopback_client(self) -> bool:
        raw_ip = str(self.client_address[0] if self.client_address else "").strip()
        if not raw_ip:
            return False
        try:
            ip = ipaddress.ip_address(raw_ip)
            if ip.is_loopback:
                return True
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                return bool(ip.ipv4_mapped.is_loopback)
            return False
        except ValueError:
            return False

    def _send_security_headers(self, *, csp_nonce: str | None = None) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        script_src = f"'self' 'nonce-{csp_nonce}'" if csp_nonce else "'self'"
        csp = (
            f"default-src 'self'; script-src {script_src}; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; connect-src 'self' blob:; font-src 'self' data:; "
            "object-src 'none'; frame-ancestors 'self'; base-uri 'self'"
        )
        self.send_header("Content-Security-Policy", csp)

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        cache_control: str = "no-cache",
        *,
        csp_nonce: str | None = None,
    ) -> None:
        try:
            self.send_response(HTTPStatus.OK)
            self._send_security_headers(csp_nonce=csp_nonce)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_attachment(self, data: bytes, content_type: str, filename: str) -> None:
        safe_name = filename.replace('"', "_")
        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 25 * 1024 * 1024))
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _enforce_request_security(self, *, mutating: bool, is_api: bool) -> bool:
        """Guard against DNS rebinding, cross-site requests, and CSRF on the HTTP server."""
        port = int(self.server.server_address[1])
        bind_host = str(self.server.server_address[0] or "127.0.0.1").strip()
        allow_lan = os.environ.get("POLYVAULT_ALLOW_LAN") == "1" or bind_host == "0.0.0.0"
        allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]"}

        host_hdr = (self.headers.get("Host") or "").strip()
        if not host_hdr:
            self._send_json({"error": "Host requis"}, HTTPStatus.FORBIDDEN)
            return False
        if host_hdr.startswith("["):
            bracket_end = host_hdr.find("]")
            host_only = host_hdr[: bracket_end + 1].lower() if bracket_end != -1 else host_hdr.lower()
            port_part = host_hdr[bracket_end + 2 :] if bracket_end != -1 and host_hdr[bracket_end + 1 : bracket_end + 2] == ":" else ""
        elif ":" in host_hdr:
            host_only, port_part = host_hdr.rsplit(":", 1)
            host_only = host_only.lower()
        else:
            host_only, port_part = host_hdr.lower(), ""

        if allow_lan:
            if host_only not in allowed_hosts and not _is_valid_lan_or_tailscale_host(host_only):
                self._send_json({"error": "Host non autorisé"}, HTTPStatus.FORBIDDEN)
                return False
            if port_part:
                if not port_part.isdigit():
                    self._send_json({"error": "Port Host non autorisé"}, HTTPStatus.FORBIDDEN)
                    return False
                is_ts = host_only.endswith(".ts.net")
                if int(port_part) != port and not (is_ts and int(port_part) in (80, 443)):
                    self._send_json({"error": "Port Host non autorisé"}, HTTPStatus.FORBIDDEN)
                    return False
        else:
            if host_only not in allowed_hosts:
                self._send_json({"error": "Host non autorisé"}, HTTPStatus.FORBIDDEN)
                return False
            if port_part and (not port_part.isdigit() or int(port_part) != port):
                self._send_json({"error": "Port Host non autorisé"}, HTTPStatus.FORBIDDEN)
                return False

        if is_api or mutating:
            sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                self._send_json({"error": "Requête cross-site refusée"}, HTTPStatus.FORBIDDEN)
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                if origin.lower() == "null":
                    self._send_json({"error": "Origin nul refusé"}, HTTPStatus.FORBIDDEN)
                    return False
                parsed_o = urlparse(origin)
                o_host = (parsed_o.hostname or "").lower()
                o_port = parsed_o.port or (443 if parsed_o.scheme == "https" else 80)
                if allow_lan:
                    bare_host = host_only[1:-1] if host_only.startswith("[") and host_only.endswith("]") else host_only
                    expected_ports = {port}
                    if port_part and port_part.isdigit():
                        expected_ports.add(int(port_part))
                    if bare_host.endswith(".ts.net") or parsed_o.scheme == "https":
                        expected_ports.update({80, 443})
                    if parsed_o.scheme not in ("http", "https") or o_host != bare_host or o_port not in expected_ports:
                        self._send_json({"error": "Origin non autorisé"}, HTTPStatus.FORBIDDEN)
                        return False
                else:
                    if parsed_o.scheme not in ("http", "https") or o_host not in ("127.0.0.1", "localhost", "::1") or o_port != port:
                        self._send_json({"error": "Origin non autorisé"}, HTTPStatus.FORBIDDEN)
                        return False

        if mutating:
            if self.command in ("POST", "PATCH"):
                ctype = (self.headers.get("Content-Type") or "").strip().lower()
                if not ctype.startswith("application/json"):
                    self._send_json({"error": "Content-Type application/json requis"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                    return False
            supplied = (self.headers.get("X-PolyVault-Token") or "").strip()
            if not supplied or not hmac.compare_digest(supplied, self.server.api_token):
                self._send_json({"error": "Jeton CSRF invalide ou manquant"}, HTTPStatus.FORBIDDEN)
                return False

        return True

    def _serve_static(self, rel_path: str) -> None:
        clean = unquote(rel_path).lstrip("/")
        if not clean or clean == "/":
            clean = "index.html"
        root = self.server.frontend_dir.resolve()
        target = (root / clean).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            self._send_json({"error": "Chemin interdit"}, HTTPStatus.FORBIDDEN)
            return
        if not target.is_file():
            self._send_json({"error": "Fichier introuvable"}, HTTPStatus.NOT_FOUND)
            return
        ct = MIME_MAP.get(target.suffix.lower(), "application/octet-stream")
        if clean == "index.html":
            html = target.read_text(encoding="utf-8")
            meta_tag = f'<meta name="polyvault-token" content="{self.server.api_token}" />'
            if "</head>" in html:
                html = html.replace("</head>", f"  {meta_tag}\n</head>", 1)
            csp_nonce = secrets.token_urlsafe(16)
            if '<script type="importmap">' in html:
                html = html.replace('<script type="importmap">', f'<script type="importmap" nonce="{csp_nonce}">', 1)
            self._send_bytes(html.encode("utf-8"), ct, cache_control="no-store", csp_nonce=csp_nonce)
            return
        cache = "public, max-age=3600" if "/vendor/" in f"/{clean}" else "no-cache"
        self._send_bytes(target.read_bytes(), ct, cache_control=cache)

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        qs = parse_qs(parsed_url.query)

        if not self._enforce_request_security(mutating=False, is_api=path.startswith("/api/")):
            return

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/health":
                self._send_json({"status": "ok", "app": "PolyVault Radiology", "version": __version__})
            elif path == "/api/dashboard":
                self._send_json(self.server.db.get_dashboard_summary())
            elif path == "/api/drives":
                overrides = self.server.db.list_storage_overrides()
                self._send_json({"drives": list_system_drives(overrides=overrides), "overrides": overrides})
            elif path == "/api/storage/tiers":
                self._send_json({"overrides": self.server.db.list_storage_overrides()})
            elif path == "/api/formats":
                self._send_json({"groups": list_formats_grouped()})
            elif path == "/api/fs/browse":
                target = qs.get("path", [""])[0]
                self._send_json(browse_directory(target))
            elif path == "/api/scan/status":
                self._send_json(self.server.scanner.get_status())
            elif path == "/api/projects":
                self._send_json({"projects": self.server.db.get_projects_summary()})
            elif path == "/api/duplicates":
                strategy = qs.get("strategy", ["nas_first"])[0]
                self._send_json(self.server.db.get_duplicates_summary(strategy=strategy))
            elif path == "/api/duplicates/quarantine":
                list_q_fn = getattr(self.server.db, "list_quarantined_models", None)
                items = list_q_fn() if callable(list_q_fn) else []
                self._send_json({"items": items, "total": len(items)})
            elif path == "/api/backups":
                backup_dir = self.server.data_dir / "backups"
                list_fn = _optional_attr("backend.backup_sync", "list_catalog_backups")
                if callable(list_fn):
                    backups = list_fn(backup_dir)
                elif backup_dir.is_dir():
                    backups = [
                        {
                            "filename": p.name,
                            "backup_path": str(p),
                            "size_bytes": p.stat().st_size,
                        }
                        for p in sorted(backup_dir.glob("polyvault_backup_*.db.gz"), key=lambda x: x.name, reverse=True)
                    ]
                else:
                    backups = []
                self._send_json({"backups": backups, "backup_dir": str(backup_dir)})
            elif path == "/api/system/gpu":
                gpu_cfg_path = self.server.data_dir / "gpu_config.json"
                refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                inv = detect_gpu_inventory(load_gpu_config(gpu_cfg_path), refresh=refresh)
                inv["ai_presets"] = RADIOLOGY_AI_PRESETS
                inv["ai_studio"] = get_ai_studio_capabilities(self.server.data_dir / "ai_config.json", gpu_cfg_path)
                self._send_json(inv)
            elif path == "/api/dicom/ai-config":
                self._send_json(load_ai_config(self.server.data_dir / "ai_config.json", mask_secret=True))
            elif path == "/api/system/cache-stats":
                def _scan_dir_stats(target_dir: Path) -> tuple[int, int]:
                    count = 0
                    total_bytes = 0
                    if target_dir.is_dir():
                        try:
                            with os.scandir(target_dir) as it:
                                for entry in it:
                                    try:
                                        if entry.is_file(follow_symlinks=False):
                                            count += 1
                                            total_bytes += int(entry.stat(follow_symlinks=False).st_size)
                                    except OSError:
                                        pass
                        except OSError:
                            pass
                    return count, total_bytes

                n1, b1 = _scan_dir_stats(Path(self.server.scanner.cache_dir))
                n2, b2 = _scan_dir_stats(Path(self.server.scanner.thumbs_dir))
                db_path = Path(self.server.db.db_path)
                try:
                    b3 = int(db_path.stat().st_size) if db_path.is_file() else 0
                except OSError:
                    b3 = 0
                self._send_json({
                    "ok": True,
                    "preview_cache_files": n1,
                    "preview_cache_bytes": b1,
                    "thumbnails_files": n2,
                    "thumbnails_bytes": b2,
                    "db_size_bytes": b3,
                })
            elif path == "/api/system/update-check":
                edition = qs.get("edition", ["radiology"])[0] or "radiology"
                check_fn = _optional_attr("backend.auto_updater", "check_github_update")
                if callable(check_fn):
                    self._send_json(check_fn(__version__, edition=edition))
                else:
                    self._send_json({
                        "ok": False,
                        "update_available": False,
                        "current_version": __version__,
                        "latest_version": __version__,
                        "edition": edition,
                        "asset_name": "",
                        "download_url": "",
                        "sha256": "",
                        "release_url": "",
                        "error": "updater_unavailable",
                    })
            elif path == "/api/collections":
                self._send_json({"collections": self.server.db.list_collections()})
            elif path == "/api/rules":
                self._send_json({"rules": self.server.db.list_rules()})
            elif path == "/api/folders":
                drive = qs.get("drive", [""])[0]
                prefix = qs.get("prefix", [""])[0]
                self._send_json(self.server.db.get_folder_tree(drive=drive, prefix=prefix))
            elif path == "/api/smart-views":
                self._send_json({"smart_views": self.server.db.list_smart_views()})
            elif path == "/api/watcher":
                active = bool(self.server.watcher and self.server.watcher._thread and self.server.watcher._thread.is_alive())
                self._send_json({"folders": self.server.db.list_watched_folders(), "active": active})
            elif path == "/api/integrations/context-menu":
                self._send_json(get_context_menu_status())
            elif path == "/api/lifecycle/status":
                now = time.monotonic()
                with self.server._lifecycle_lock:
                    active = sum(1 for ts in self.server.active_clients.values() if now - ts < 30.0)
                    auto_exit = bool(self.server.auto_exit_on_close)
                self._send_json({"active_clients": active, "auto_exit_on_close": auto_exit, "pid": os.getpid()})
            elif path == "/api/models":
                filters: dict[str, Any] = {}
                for key in ("q", "theme", "project", "drive", "folder_prefix", "ext", "family", "tag", "sort"):
                    if key in qs and qs[key][0]:
                        filters[key] = qs[key][0]
                if qs.get("collection_id", [""])[0]:
                    filters["collection_id"] = int(qs["collection_id"][0])
                if qs.get("favorites_only", [""])[0] in ("1", "true", "yes"):
                    filters["favorites_only"] = True
                if qs.get("duplicates_only", [""])[0] in ("1", "true", "yes"):
                    filters["duplicates_only"] = True
                if qs.get("watertight_only", [""])[0] in ("1", "true", "yes"):
                    filters["watertight_only"] = True
                if qs.get("offline_only", [""])[0] in ("1", "true", "yes"):
                    filters["offline_only"] = True
                if qs.get("min_max_dim_mm", [""])[0]:
                    filters["min_max_dim_mm"] = float(qs["min_max_dim_mm"][0])
                if qs.get("recent_days", [""])[0]:
                    filters["recent_days"] = float(qs["recent_days"][0])
                if qs.get("plate_mm", [""])[0]:
                    parts = [float(x) for x in qs["plate_mm"][0].split("x") if x.strip()]
                    if len(parts) == 3:
                        filters["max_dim_mm"] = tuple(parts)
                if qs.get("limit", [""])[0]:
                    filters["limit"] = int(qs["limit"][0])
                if qs.get("offset", [""])[0]:
                    filters["offset"] = int(qs["offset"][0])
                self._send_json(self.server.db.query_models(filters))
            elif path.startswith("/api/models/"):
                self._handle_model_get(path, qs)
            elif path.startswith("/api/dicom/"):
                self._handle_dicom_get(path, qs)
            else:
                self._send_json({"error": "Endpoint inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_model_get(self, path: str, qs: dict[str, list[str]]) -> None:
        parts = [p for p in path.split("/") if p]
        # ['api', 'models', '<id>', optional_sub]
        if len(parts) < 3 or not parts[2].isdigit():
            self._send_json({"error": "ID modèle invalide"}, HTTPStatus.BAD_REQUEST)
            return
        model_id = int(parts[2])
        model = self.server.db.get_model(model_id)
        if not model:
            self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
            return

        if len(parts) == 3:
            self._send_json(model)
            return

        sub = parts[3]
        if sub == "thumbnail":
            tpath = Path(model["thumb_path"]) if model["thumb_path"] else None
            if tpath and not tpath.is_file():
                alt_webp = tpath.with_suffix(".webp")
                alt_png = tpath.with_suffix(".png")
                if alt_webp.is_file():
                    tpath = alt_webp
                elif alt_png.is_file():
                    tpath = alt_png
            if not tpath or not tpath.is_file():
                tpath = self.server.scanner.thumbs_dir / f"model_{model_id}.png"
                try:
                    with materialize_model_path(model["path"]) as src:
                        parsed = parse_3d_file(src) if src.is_file() else None
                    if parsed is not None:
                        generate_model_thumbnail(parsed, tpath, size=512)
                except (OSError, ValueError):
                    pass
            if tpath and tpath.is_file():
                ct = MIME_MAP.get(tpath.suffix.lower(), "image/png")
                self._send_bytes(tpath.read_bytes(), ct, cache_control="no-cache")
            else:
                self._send_json({"error": "Miniature indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "hover-sprite.webp":
            cache_key = Path(model["thumb_path"]).stem if model.get("thumb_path") else f"model_{model_id}"
            sprite_path = self.server.scanner.thumbs_dir / f"{cache_key}_hover4.webp"
            if not sprite_path.is_file():
                gen_sprite = getattr(_thumbnails_mod, "generate_hover_sprite_webp", None)
                if callable(gen_sprite):
                    try:
                        with materialize_model_path(model["path"]) as src:
                            parsed = parse_3d_file(src) if src.is_file() else None
                        if parsed is not None:
                            sprite_path.parent.mkdir(parents=True, exist_ok=True)
                            gen_sprite(parsed, sprite_path)
                    except (OSError, ValueError):
                        pass
            if sprite_path.is_file():
                self._send_bytes(sprite_path.read_bytes(), "image/webp", cache_control="private, max-age=3600")
            else:
                self._send_json({"error": "Sprite 4 angles indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "multiview.png":
            base_thumb = Path(model["thumb_path"]) if model["thumb_path"] else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
            mv_path = base_thumb.parent / f"{base_thumb.stem}_mv.png"
            if not mv_path.is_file():
                try:
                    with materialize_model_path(model["path"]) as src:
                        parsed = parse_3d_file(src) if src.is_file() else None
                    if parsed is not None:
                        mv_path.parent.mkdir(parents=True, exist_ok=True)
                        mv_path.write_bytes(render_multiview_sheet_png(parsed, size=512))
                except (OSError, ValueError):
                    pass
            if mv_path.is_file():
                self._send_bytes(mv_path.read_bytes(), "image/png", cache_control="no-cache")
            else:
                self._send_json({"error": "Planche multi-vues indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "preview.glb":
            gpath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            if not gpath or not gpath.is_file() or gpath.suffix.lower() != ".glb":
                gpath = self.server.scanner.cache_dir / f"model_{model_id}.glb"
                try:
                    with materialize_model_path(model["path"]) as src:
                        if src.is_file():
                            parse_3d_file(src, cache_glb_path=gpath)
                except (OSError, ValueError):
                    pass
            if gpath and gpath.is_file():
                self._send_bytes(gpath.read_bytes(), "model/gltf-binary", cache_control="private, max-age=300")
            else:
                self._send_json({"error": "Aperçu 3D indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "pointcloud.json":
            ppath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            if ppath and not str(ppath).endswith(".pc.json"):
                ppath = ppath.with_suffix(".pc.json")
            if not ppath or not ppath.is_file():
                base_glb = self.server.scanner.cache_dir / f"model_{model_id}.glb"
                try:
                    with materialize_model_path(model["path"]) as src:
                        if src.is_file():
                            parse_3d_file(src, cache_glb_path=base_glb)
                            ppath = base_glb.with_suffix(".pc.json")
                except (OSError, ValueError):
                    pass
            if ppath and ppath.is_file():
                self._send_bytes(ppath.read_bytes(), "application/json; charset=utf-8")
            else:
                self._send_json({"error": "Nuage de points indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "raw":
            if not self._is_loopback_client():
                low_path = str(model.get("path") or "").lower()
                is_radiology = model.get("family") == "radiology_dicom" or any(
                    low_path.endswith(ext) for ext in (RADIOLOGY_DICOM_EXTS + RADIOLOGY_VOLUME_EXTS)
                )
                if is_radiology:
                    self._send_json(
                        {"error": "Raw unanonymized DICOM download is blocked on non-loopback LAN requests"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
            try:
                with materialize_model_path(model["path"]) as src:
                    if src.is_file():
                        ct = MIME_MAP.get(src.suffix.lower(), "application/octet-stream")
                        self._send_bytes(src.read_bytes(), ct)
                        return
            except (OSError, ValueError):
                pass
            self._send_json({"error": "Fichier source absent"}, HTTPStatus.NOT_FOUND)
        else:
            self._send_json({"error": "Sous-ressource inconnue"}, HTTPStatus.NOT_FOUND)

    def _handle_dicom_get(self, path: str, qs: dict[str, list[str]]) -> None:
        parts = [p for p in path.split("/") if p]
        if len(parts) < 4 or not parts[2].isdigit():
            self._send_json({"error": "Endpoint DICOM invalide"}, HTTPStatus.BAD_REQUEST)
            return
        model_id = int(parts[2])
        sub = parts[3]
        model = self.server.db.get_model(model_id)
        if not model:
            self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
            return

        if sub == "anatomy-preview.glb":
            raw_name = str(qs.get("name", [""])[0] or "").strip()
            if (
                not raw_name
                or "/" in raw_name
                or "\\" in raw_name
                or ".." in raw_name
                or Path(raw_name).name != raw_name
                or not raw_name.lower().endswith(".glb")
                or not raw_name.startswith("anat_")
            ):
                self._send_json({"error": "Nom d'aperçu anatomique invalide"}, HTTPStatus.BAD_REQUEST)
                return
            cache_root = Path(self.server.scanner.cache_dir).resolve()
            candidate = (cache_root / raw_name).resolve()
            if candidate.parent != cache_root or not candidate.is_file():
                self._send_json({"error": "Aperçu anatomique introuvable"}, HTTPStatus.NOT_FOUND)
                return
            self._send_bytes(candidate.read_bytes(), "model/gltf-binary", cache_control="no-store")
            return

        try:
            series, vol = get_cached_series_from_file(Path(model["path"]), anonymize=True)
        except FileNotFoundError:
            self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
            return
        except ValueError:
            self._send_json({"error": "Série DICOM illisible ou invalide"}, HTTPStatus.NOT_FOUND)
            return

        if sub == "info":
            presets, rec_key = compute_dynamic_window_presets(series, vol)
            import numpy as _np

            finite_vals = vol[_np.isfinite(vol)]
            hu_min_val = round(_safe_float(finite_vals.min(), 0.0), 1) if finite_vals.size else 0.0
            hu_max_val = round(_safe_float(finite_vals.max(), 0.0), 1) if finite_vals.size else 0.0
            self._send_json({
                "model_id": model_id,
                "series_uid": series.series_uid,
                "modality": series.modality,
                "series_description": series.series_description,
                "patient_label": series.patient_label,
                "anonymized": series.anonymized,
                "shape_zyx": list(vol.shape),
                "spacing_mm": list(series.spacing_mm),
                "spacing_calibrated": bool(getattr(series, "spacing_calibrated", True)),
                "orientation_verified": bool(getattr(series, "orientation_verified", False)),
                "orientation_warning": str(getattr(series, "orientation_warning", "") or ""),
                "hu_min": hu_min_val,
                "hu_max": hu_max_val,
                "presets": presets,
                "recommended_preset": rec_key,
                "default_wl": presets[rec_key]["wl"],
                "default_ww": presets[rec_key]["ww"],
                "sharpness_supported": True,
                "default_sharpness": 65,
            })
            return

        if sub == "slice":
            plane = qs.get("plane", ["axial"])[0]
            raw_idx = qs.get("index", [""])[0]
            idx = int(raw_idx) if raw_idx.lstrip("-").isdigit() else None
            wl = _safe_float(qs.get("wl", ["800"])[0], 800.0)
            ww = _safe_float(qs.get("ww", ["2500"])[0], 2500.0)
            sharpness = max(0.0, min(100.0, _safe_float(qs.get("sharpness", ["0"])[0], 0.0)))
            metal_guard = _parse_bool_flag(qs.get("metal_guard", ["1"])[0], default=True)
            roi_dict: dict[str, float] | None = None
            raw_roi = qs.get("roi", [""])[0].strip()
            if raw_roi:
                rparts = [p.strip() for p in raw_roi.split(",") if p.strip()]
                if len(rparts) == 6:
                    vals = [_safe_float(v, float("nan")) for v in rparts]
                    if all(math.isfinite(v) for v in vals):
                        roi_dict = {
                            "x0": vals[0],
                            "x1": vals[1],
                            "y0": vals[2],
                            "y1": vals[3],
                            "z0": vals[4],
                            "z1": vals[5],
                        }
            png_bytes = render_single_mpr_slice_png_bytes(
                series,
                vol,
                plane=plane,
                index=idx,
                wl=wl,
                ww=ww,
                size=360,
                roi=roi_dict,
                sharpness=sharpness,
                metal_guard=metal_guard,
            )
            self._send_bytes(png_bytes, "image/png", cache_control="no-store")
            return

        if sub == "slice-raw16":
            plane = qs.get("plane", ["axial"])[0]
            raw_idx = qs.get("index", [""])[0]
            idx = int(raw_idx) if raw_idx.lstrip("-").isdigit() else None
            wl = _safe_float(qs.get("wl", ["800"])[0], 800.0)
            ww = _safe_float(qs.get("ww", ["2500"])[0], 2500.0)
            png_bytes = render_single_mpr_slice_raw16_png_bytes(
                series,
                vol,
                plane=plane,
                index=idx,
                wl=wl,
                ww=ww,
            )
            self._send_bytes(png_bytes, "image/png", cache_control="no-store")
            return

        if sub == "raycast":
            mode = qs.get("mode", ["composite"])[0]
            azimuth = _safe_float(qs.get("azimuth", ["35"])[0], 35.0)
            elevation = _safe_float(qs.get("elevation", ["20"])[0], 20.0)
            wl = _safe_float(qs.get("wl", ["300"])[0], 300.0)
            ww = _safe_float(qs.get("ww", ["1500"])[0], 1500.0)
            sharpness = max(0.0, min(100.0, _safe_float(qs.get("sharpness", ["0"])[0], 0.0)))
            metal_guard = _parse_bool_flag(qs.get("metal_guard", ["1"])[0], default=True)
            try:
                max_dim = max(64, min(512, int(qs.get("max_dim", ["192"])[0])))
            except ValueError:
                max_dim = 192
            suppress_metal = qs.get("suppress_metal", ["0"])[0].strip().lower() in ("1", "true", "yes", "on")

            roi_dict: dict[str, float] | None = None
            raw_roi = qs.get("roi", [""])[0].strip()
            if raw_roi:
                rparts = [p.strip() for p in raw_roi.split(",") if p.strip()]
                if len(rparts) == 6:
                    vals = [_safe_float(v, float("nan")) for v in rparts]
                    if all(math.isfinite(v) for v in vals):
                        roi_dict = {
                            "x0": vals[0],
                            "x1": vals[1],
                            "y0": vals[2],
                            "y1": vals[3],
                            "z0": vals[4],
                            "z1": vals[5],
                        }
            elif any(k in qs for k in ("x0", "x1", "y0", "y1", "z0", "z1")):
                roi_dict = {
                    "x0": _safe_float(qs.get("x0", ["0"])[0], 0.0),
                    "x1": _safe_float(qs.get("x1", ["1"])[0], 1.0),
                    "y0": _safe_float(qs.get("y0", ["0"])[0], 0.0),
                    "y1": _safe_float(qs.get("y1", ["1"])[0], 1.0),
                    "z0": _safe_float(qs.get("z0", ["0"])[0], 0.0),
                    "z1": _safe_float(qs.get("z1", ["1"])[0], 1.0),
                }

            png_bytes = render_volume_raycast_png(
                Path(model["path"]),
                mode=mode,
                azimuth_deg=azimuth,
                elevation_deg=elevation,
                wl=wl,
                ww=ww,
                roi=roi_dict,
                suppress_metal=suppress_metal,
                max_dim=max_dim,
                sharpness=sharpness,
                metal_guard=metal_guard,
            )
            self._send_bytes(png_bytes, "image/png", cache_control="no-store")
            return

        if sub == "volume-3d":
            try:
                max_dim = max(32, min(128, int(qs.get("max_dim", ["128"])[0])))
            except ValueError:
                max_dim = 128
            wl_val: float | None = None
            ww_val: float | None = None
            if "wl" in qs and qs["wl"][0].strip():
                cand = _safe_float(qs["wl"][0], float("nan"))
                wl_val = cand if math.isfinite(cand) else None
            if "ww" in qs and qs["ww"][0].strip():
                cand = _safe_float(qs["ww"][0], float("nan"))
                ww_val = cand if math.isfinite(cand) else None
            suppress_metal = qs.get("suppress_metal", ["0"])[0].strip().lower() in ("1", "true", "yes", "on")
            roi_dict = None
            raw_roi = qs.get("roi", [""])[0].strip()
            if raw_roi:
                rparts = [p.strip() for p in raw_roi.split(",") if p.strip()]
                if len(rparts) == 6:
                    vals = [_safe_float(v, float("nan")) for v in rparts]
                    if all(math.isfinite(v) for v in vals):
                        roi_dict = {
                            "x0": vals[0],
                            "x1": vals[1],
                            "y0": vals[2],
                            "y1": vals[3],
                            "z0": vals[4],
                            "z1": vals[5],
                        }
            brick_bytes, _meta = export_webgl_volume_brick(
                Path(model["path"]),
                max_dim=max_dim,
                wl=wl_val,
                ww=ww_val,
                roi=roi_dict,
                suppress_metal=suppress_metal,
            )
            self._send_bytes(brick_bytes, "application/octet-stream", cache_control="no-store")
            return

        self._send_json({"error": "Sous-ressource DICOM inconnue"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        body = self._read_json_body()
        try:
            if path == "/api/scan/start":
                dedup_only = bool(body.get("dedup_only", False))
                if body.get("scan_all_drives"):
                    drives = [d["root"] for d in list_system_drives() if d.get("accessible")]
                    paths = drives
                else:
                    paths = [str(p) for p in body.get("paths", []) if str(p).strip()]
                if dedup_only and not paths:
                    paths = ["[Phase 3 Dedup]"]
                if not paths:
                    self._send_json({"error": "Aucun disque ou dossier sélectionné"}, HTTPStatus.BAD_REQUEST)
                    return
                scan_sig_params = inspect.signature(self.server.scanner.start_scan).parameters
                scan_kwargs: dict[str, Any] = {
                    "paths": paths,
                    "force_reindex": bool(body.get("force_reindex", False)),
                    "extra_exclusions": body.get("extra_exclusions", []),
                    "hydrate_cloud": bool(body.get("hydrate_cloud", False)),
                    "dicom_filter_mode": str(body.get("dicom_filter_mode") or "all"),
                }
                if "fast_catalog" in scan_sig_params:
                    scan_kwargs["fast_catalog"] = bool(body.get("fast_catalog", False))
                if "dedup_only" in scan_sig_params:
                    scan_kwargs["dedup_only"] = dedup_only
                state = self.server.scanner.start_scan(**scan_kwargs)
                self._send_json(state)
            elif path == "/api/system/purge-preview-cache":
                cache_dir = Path(self.server.scanner.cache_dir)
                deleted_n = 0
                freed_b = 0
                if cache_dir.is_dir():
                    try:
                        with os.scandir(cache_dir) as it:
                            for entry in it:
                                try:
                                    if not entry.is_file(follow_symlinks=False):
                                        continue
                                    low_name = entry.name.lower()
                                    if not (low_name.endswith(".glb") or low_name.endswith(".pc.json")):
                                        continue
                                    fsize = int(entry.stat(follow_symlinks=False).st_size)
                                    os.unlink(entry.path)
                                    deleted_n += 1
                                    freed_b += fsize
                                except OSError:
                                    pass
                    except OSError:
                        pass
                clear_fn = getattr(self.server.db, "clear_preview_glb_paths", None)
                if callable(clear_fn):
                    clear_fn()
                self._send_json({"ok": True, "deleted_files": deleted_n, "freed_bytes": freed_b})
            elif path == "/api/scan/pause":
                pause_fn = getattr(self.server.scanner, "pause", None)
                state = pause_fn() if callable(pause_fn) else self.server.scanner.get_status()
                self._send_json(state)
            elif path == "/api/scan/resume":
                resume_fn = getattr(self.server.scanner, "resume", None)
                state = resume_fn() if callable(resume_fn) else self.server.scanner.get_status()
                self._send_json(state)
            elif path == "/api/thumbnails/prioritize":
                raw_ids = body.get("model_ids", [])
                ids: list[int] = []
                if isinstance(raw_ids, list):
                    for item in raw_ids:
                        if isinstance(item, bool):
                            continue
                        if isinstance(item, int):
                            ids.append(item)
                        elif isinstance(item, str) and item.strip().isdigit():
                            ids.append(int(item.strip()))
                prio_fn = getattr(self.server.scanner, "prioritize_thumbnails", None)
                res = prio_fn(ids) if callable(prio_fn) else {"ok": True, "pending": 0}
                self._send_json(res)
            elif path == "/api/storage/tiers":
                prefix = str(body.get("prefix", "")).strip()
                tier = str(body.get("tier", "local")).strip()
                label = str(body.get("label", "")).strip()
                if not prefix:
                    self._send_json({"error": "Chemin ou disque requis"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(self.server.db.set_storage_override(prefix, tier, label))
            elif path == "/api/duplicates/quarantine":
                ids = body.get("model_ids", [])
                res = self.server.db.quarantine_models(ids, self.server.data_dir / "quarantine")
                self._send_json(res)
            elif path == "/api/duplicates/auto-quarantine":
                strategy = str(body.get("strategy") or "nas_first").strip()
                summary = self.server.db.get_duplicates_summary(strategy=strategy)
                ids = [int(i) for i in (summary.get("auto_quarantine_ids") or []) if str(i).isdigit()]
                if not ids:
                    self._send_json({"ok": True, "strategy": strategy, "quarantined": 0, "model_ids": []})
                    return
                res = self.server.db.quarantine_models(ids, self.server.data_dir / "quarantine")
                self._send_json({"ok": True, "strategy": strategy, "model_ids": ids, **res})
            elif path == "/api/duplicates/restore":
                ids = [int(i) for i in body.get("model_ids", []) if str(i).isdigit()]
                restore_fn = getattr(self.server.db, "restore_quarantined_models", None)
                if callable(restore_fn):
                    res = restore_fn(ids)
                    self._send_json({"ok": True, **res})
                else:
                    self._send_json({"ok": False, "restored": 0, "items": []})
            elif path == "/api/backups/create":
                if body.get("dest_dir") and not self._is_loopback_client():
                    self._send_json(
                        {"error": "Arbitrary host output_dir export is blocked on non-loopback LAN requests"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                dest_dir = Path(str(body.get("dest_dir"))) if body.get("dest_dir") else (self.server.data_dir / "backups")
                max_keep = max(1, min(50, int(body.get("max_keep") or 5)))
                create_fn = _optional_attr("backend.backup_sync", "create_catalog_backup")
                if callable(create_fn):
                    res = create_fn(self.server.db.db_path, dest_dir, max_keep=max_keep)
                else:
                    res = _fallback_create_catalog_backup(self.server.db.db_path, dest_dir, max_keep=max_keep)
                self._send_json(res)
            elif path == "/api/scan/cancel":
                self._send_json(self.server.scanner.cancel())
            elif path == "/api/models/batch":
                ids = body.get("model_ids", [])
                action = str(body.get("action", ""))
                payload = body.get("payload", {})
                self._send_json(self.server.db.batch_update_models(ids, action, payload))
            elif path == "/api/collections":
                name = str(body.get("name", "")).strip()
                if not name:
                    self._send_json({"error": "Nom de collection requis"}, HTTPStatus.BAD_REQUEST)
                    return
                col = self.server.db.create_collection(
                    name=name,
                    color=str(body.get("color", "#6366f1")),
                    description=str(body.get("description", "")),
                )
                self._send_json(col)
            elif path.startswith("/api/collections/") and path.endswith("/items"):
                cid = int(path.split("/")[3])
                added = self.server.db.add_items_to_collection(cid, body.get("model_ids", []))
                self._send_json({"ok": True, "added": added})
            elif path == "/api/rules":
                rule = self.server.db.create_rule(
                    pattern_type=str(body.get("pattern_type", "keyword")),
                    pattern=str(body.get("pattern", "")),
                    target_theme=str(body.get("target_theme", "")),
                    priority=int(body.get("priority", 80)),
                )
                self._send_json(rule)
            elif path == "/api/rules/reclassify":
                updated = self.server.db.reclassify_unlocked_models(build_classifier_adapter())
                self._send_json({"ok": True, "updated": updated})
            elif path.startswith("/api/models/") and path.endswith("/thumbnail"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                img_data = str(body.get("image_data", ""))
                if "," in img_data:
                    img_data = img_data.split(",", 1)[1]
                raw_png = base64.b64decode(img_data)
                tpath = Path(model["thumb_path"]) if model["thumb_path"] else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
                tpath.parent.mkdir(parents=True, exist_ok=True)
                tpath.write_bytes(raw_png)
                self._send_json({"ok": True, "size": len(raw_png)})
            elif path == "/api/smart-views":
                name = str(body.get("name", "")).strip()
                if not name:
                    self._send_json({"error": "Nom de vue intelligente requis"}, HTTPStatus.BAD_REQUEST)
                    return
                icon = str(body.get("icon", "⚡")).strip() or "⚡"
                raw_filters = body.get("filters", {})
                if isinstance(raw_filters, str):
                    try:
                        raw_filters = json.loads(raw_filters)
                    except Exception:
                        raw_filters = {}
                view = self.server.db.create_smart_view(
                    name=name,
                    icon=icon,
                    filters=raw_filters if isinstance(raw_filters, dict) else {},
                )
                self._send_json(view)
            elif path == "/api/watcher":
                folder_path = str(body.get("path", "")).strip()
                if not folder_path:
                    self._send_json({"error": "Chemin de dossier requis"}, HTTPStatus.BAD_REQUEST)
                    return
                enabled = bool(body.get("enabled", True))
                self._send_json(self.server.db.add_watched_folder(folder_path, enabled=enabled))
            elif path == "/api/library/reconcile":
                self._send_json(self.server.db.reconcile_library_paths())
            elif path == "/api/integrations/context-menu":
                action = str(body.get("action") or "status").strip().lower()
                lang = str(body.get("lang") or "fr").strip().lower()
                if action == "install":
                    self._send_json(install_context_menu(lang=lang))
                elif action == "uninstall":
                    self._send_json(uninstall_context_menu())
                else:
                    self._send_json(get_context_menu_status())
            elif path == "/api/lifecycle/heartbeat":
                tab_id = str(body.get("tab_id") or "default")[:64]
                with self.server._lifecycle_lock:
                    self.server.active_clients[tab_id] = time.monotonic()
                    if "auto_exit_on_close" in body:
                        self.server.auto_exit_on_close = bool(body.get("auto_exit_on_close"))
                    auto_exit = bool(self.server.auto_exit_on_close)
                    active = len(self.server.active_clients)
                self._send_json({"ok": True, "active_clients": active, "auto_exit_on_close": auto_exit})
            elif path == "/api/lifecycle/client-close":
                tab_id = str(body.get("tab_id") or "default")[:64]
                with self.server._lifecycle_lock:
                    self.server.active_clients.pop(tab_id, None)
                    auto_exit = bool(self.server.auto_exit_on_close)
                if auto_exit:
                    def _delayed_auto_shutdown() -> None:
                        time.sleep(5.0)
                        now = time.monotonic()
                        with self.server._lifecycle_lock:
                            still_alive = any(now - ts < 15.0 for ts in self.server.active_clients.values())
                            should_exit = bool(self.server.auto_exit_on_close and not still_alive)
                        if should_exit:
                            self.server.shutdown()

                    threading.Thread(target=_delayed_auto_shutdown, daemon=True).start()
                self._send_json({"ok": True, "auto_exit_scheduled": auto_exit})
            elif path == "/api/lifecycle/shutdown":
                self._send_json({"ok": True, "status": "shutting_down"})
                if not body.get("dry_run"):
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
            elif path.startswith("/api/dicom/") and path.endswith("/reveal-export"):
                raw_fn = str(body.get("filename") or "").strip()
                if (
                    not raw_fn
                    or "/" in raw_fn
                    or "\\" in raw_fn
                    or ".." in raw_fn
                    or Path(raw_fn).name != raw_fn
                ):
                    self._send_json({"error": "Nom de fichier exporté invalide"}, HTTPStatus.BAD_REQUEST)
                    return
                exports_root = (self.server.data_dir / "exports_anonymized").resolve()
                target_file = (exports_root / raw_fn).resolve()
                if target_file.parent != exports_root or not target_file.is_file():
                    self._send_json({"error": "Fichier exporté introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                win_path = str(target_file)
                cmd = f'explorer.exe /select,"{win_path}"'
                if not body.get("dry_run") and os.name == "nt":
                    subprocess.Popen(["explorer.exe", f"/select,{win_path}"])
                self._send_json({"ok": True, "command": cmd, "path": win_path})
            elif path.startswith("/api/dicom/") and path.endswith("/isosurface"):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                threshold_hu = float(body.get("threshold_hu", 350.0))
                roi_param = body.get("roi") if isinstance(body.get("roi"), dict) else None
                reduce_metal = bool(body.get("reduce_metal_artifacts", False))
                try:
                    series, vol = get_cached_series_from_file(Path(m["path"]), anonymize=True)
                    glb_path = (
                        Path(m["preview_glb_path"])
                        if m.get("preview_glb_path") and str(m["preview_glb_path"]).lower().endswith(".glb")
                        else (self.server.scanner.cache_dir / f"model_{model_id}.glb")
                    )
                    res = extract_dicom_isosurface_glb(
                        series,
                        glb_path,
                        threshold_hu=threshold_hu,
                        vol=vol,
                        roi=roi_param,
                        reduce_metal=reduce_metal,
                    )
                    self.server.db.patch_model_extra_meta(
                        model_id,
                        {"dicom": {**(m.get("extra_meta", {}).get("dicom") or {}), "threshold_hu": threshold_hu}},
                    )
                    self._send_json({
                        "ok": True,
                        "model_id": model_id,
                        "glb_url": f"/api/models/{model_id}/preview.glb?t={int(time.time() * 1000)}",
                        **res,
                    })
                except (FileNotFoundError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path.startswith("/api/dicom/") and (path.endswith("/print-build") or path.endswith("/print-anatomy")):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    res = build_anatomical_print_model(
                        self.server.db,
                        m,
                        body,
                        thumbs_dir=self.server.scanner.thumbs_dir,
                        cache_dir=self.server.scanner.cache_dir,
                        output_dir=self.server.data_dir / "exports_anonymized",
                    )
                    self._send_json(res)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path.startswith("/api/dicom/") and path.endswith("/dentavault-handoff"):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                raw_inbox = str(body.get("inbox_dir") or body.get("dentavault_inbox_dir") or "").strip()
                if raw_inbox and not self._is_loopback_client():
                    self._send_json(
                        {"error": "Arbitrary host output_dir export is blocked on non-loopback LAN requests"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                inbox_path = Path(raw_inbox) if raw_inbox else None
                install_salt = get_install_anon_salt(self.server.data_dir)
                try:
                    res = export_anonymized_to_dentavault(
                        Path(m["path"]),
                        dentavault_inbox_dir=inbox_path,
                        salt=install_salt,
                    )
                    self._send_json(res)
                except FileNotFoundError:
                    self._send_json({"error": "Source DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                except ValueError:
                    self._send_json({"error": "Anonymization export failed"}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/system/gpu":
                gpu_cfg_path = self.server.data_dir / "gpu_config.json"
                cfg = save_gpu_config(gpu_cfg_path, body if isinstance(body, dict) else {})
                inv = detect_gpu_inventory(cfg, refresh=True)
                inv["ai_presets"] = RADIOLOGY_AI_PRESETS
                self._send_json(inv)
            elif path == "/api/dicom/ai-config":
                self._send_json(save_ai_config(self.server.data_dir / "ai_config.json", body if isinstance(body, dict) else {}))
            elif path.startswith("/api/dicom/") and path.endswith("/ai-enhance"):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                img_data = str(body.get("image_data") or "").strip()
                if not img_data:
                    # Render clean anonymized server-side slice if frontend didn't pass a canvas snapshot
                    plane = str(body.get("source") or "axial").strip().lower()
                    if plane not in ("axial", "coronal", "sagittal"):
                        plane = "axial"
                    wl = _safe_float(body.get("wl", 800.0), 800.0)
                    ww = _safe_float(body.get("ww", 2500.0), 2500.0)
                    raw_idx = body.get("index")
                    idx = int(raw_idx) if raw_idx is not None and str(raw_idx).lstrip("-").isdigit() else None
                    series, vol = get_cached_series_from_file(Path(m["path"]), anonymize=True)
                    png_bytes = render_single_mpr_slice_png_bytes(
                        series, vol, plane=plane, index=idx, wl=wl, ww=ww, size=512
                    )
                    img_data = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
                req_mode = str(body.get("mode", "local_directml")).strip().lower()
                if req_mode in ("agy_cli", "local_agent") and not self._is_loopback_client():
                    self._send_json(
                        {"error": "Refus de sécurité : agy_cli / local_agent réservé au poste local (loopback)"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                try:
                    res = enhance_radiology_image(
                        img_data,
                        mode=req_mode,
                        preset=str(body.get("preset", "cinematic_anatomy")),
                        sigma=float(body.get("sigma", 16.0)),
                        custom_prompt=str(body.get("custom_prompt", "")),
                        ai_config_path=self.server.data_dir / "ai_config.json",
                        gpu_config_path=self.server.data_dir / "gpu_config.json",
                        model_override=body.get("model_override"),
                        local_agent_url=body.get("local_agent_url"),
                    )
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except (RuntimeError, FileNotFoundError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
            elif path.startswith("/api/dicom/") and path.endswith("/export-anonymized"):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                raw_target = str(body.get("target_dir") or body.get("output_dir") or "").strip()
                if raw_target and not self._is_loopback_client():
                    self._send_json(
                        {"error": "Arbitrary host output_dir export is blocked on non-loopback LAN requests"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                out_root = Path(raw_target) if raw_target else (self.server.data_dir / "anonymized_dicom")
                install_salt = get_install_anon_salt(self.server.data_dir)
                try:
                    res = anonymize_series_or_folder(Path(m["path"]), out_root, salt=install_salt)
                    self._send_json(res)
                except FileNotFoundError:
                    self._send_json({"error": "Source DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                except ValueError:
                    self._send_json({"error": "Anonymization export failed"}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/dicom/anonymize-folder":
                if not self._is_loopback_client():
                    self._send_json(
                        {"error": "Arbitrary host output_dir export is blocked on non-loopback LAN requests"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                src_dir = str(body.get("source_dir") or "").strip()
                dst_dir = str(body.get("target_dir") or body.get("output_dir") or "").strip()
                if not src_dir or not dst_dir:
                    self._send_json({"error": "source_dir et target_dir requis"}, HTTPStatus.BAD_REQUEST)
                    return
                install_salt = get_install_anon_salt(self.server.data_dir)
                try:
                    res = anonymize_series_or_folder(Path(src_dir), Path(dst_dir), salt=install_salt)
                    self._send_json(res)
                except FileNotFoundError:
                    self._send_json({"error": "Source DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                except ValueError:
                    self._send_json({"error": "Anonymization export failed"}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/cli/open-path":
                raw_target = str(body.get("path") or "").strip()
                mode = str(body.get("mode") or "open").strip().lower()
                if not raw_target:
                    self._send_json({"error": "Chemin requis"}, HTTPStatus.BAD_REQUEST)
                    return
                target_path = Path(raw_target).resolve()
                if not target_path.exists():
                    self._send_json({"error": "Chemin introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                if target_path.is_file():
                    self.server.scanner.scan_sync([str(target_path.parent)])
                    found = self.server.db.query_models({"folder_prefix": str(target_path), "limit": 5})
                    mid = int(found["items"][0]["id"]) if found["items"] else None
                    if mode == "draco" and mid is not None:
                        target_hash = f"#view=models&draco=1&select={mid}"
                    elif mid is not None:
                        target_hash = f"#model={mid}"
                    else:
                        target_hash = "#view=models"
                    self._send_json({"ok": True, "model_id": mid, "target_hash": target_hash})
                else:
                    self.server.scanner.scan_sync([str(target_path)])
                    target_hash = "#view=models&draco=1" if mode == "draco" else "#view=models"
                    self._send_json({"ok": True, "model_id": None, "target_hash": target_hash})
            elif path.startswith("/api/models/") and path.endswith("/reveal"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                disk_target = split_archive_path(model["path"])[0] if is_virtual_archive_path(model["path"]) else Path(model["path"])
                win_path = str(disk_target)
                cmd = f'explorer.exe /select,"{win_path}"'
                if not body.get("dry_run") and os.name == "nt":
                    subprocess.Popen(["explorer.exe", f"/select,{win_path}"])
                self._send_json({"ok": True, "command": cmd, "path": win_path})
            else:
                self._send_json({"error": "Endpoint POST inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PATCH(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        body = self._read_json_body()
        try:
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "models" and parts[2].isdigit():
                model_id = int(parts[2])
                updated = self.server.db.update_model_user_fields(
                    model_id,
                    theme=body.get("theme"),
                    project_name=body.get("project_name"),
                    favorite=body.get("favorite"),
                    rating=body.get("rating"),
                    notes=body.get("notes"),
                    add_tags=body.get("add_tags"),
                    remove_tags=body.get("remove_tags"),
                )
                if not updated:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json(updated)
            else:
                self._send_json({"error": "Endpoint PATCH inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_DELETE(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        try:
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "collections" and parts[2].isdigit():
                ok = self.server.db.delete_collection(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "rules" and parts[2].isdigit():
                ok = self.server.db.delete_rule(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "smart-views" and parts[2].isdigit():
                ok = self.server.db.delete_smart_view(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "watcher" and parts[2].isdigit():
                ok = self.server.db.delete_watched_folder(int(parts[2]))
                self._send_json({"ok": ok})
            else:
                self._send_json({"error": "Endpoint DELETE inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)


def create_server(
    host: str,
    port: int,
    *,
    data_dir: Path,
    frontend_dir: Path,
) -> PolyVaultHTTPServer:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    db = LibraryDatabase(data_dir / "polyvault.db")
    db.purge_non_radiology_models()
    scanner = ScanManager(db=db, data_dir=data_dir)
    return PolyVaultHTTPServer(
        (host, port),
        PolyVaultHandler,
        db=db,
        scanner=scanner,
        data_dir=data_dir,
        frontend_dir=frontend_dir,
    )
