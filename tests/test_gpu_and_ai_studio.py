"""Tests for Radiology GPU Runtime (DirectML/Vulkan), 16-bit WebGL2 raw slices, and Illustrative AI Studio."""

from __future__ import annotations

import base64
import io
import json
import urllib.request
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from backend.ai_studio import (
    DEFAULT_GEMINI_IMAGE_MODEL,
    RADIOLOGY_AI_PRESETS,
    encode_image_data_url,
    enhance_radiology_image,
    load_ai_config,
    save_ai_config,
)
from backend.dicom_engine import DicomSeriesInfo, render_single_mpr_slice_raw16_png_bytes
from backend.gpu_runtime import detect_gpu_inventory, find_ffdnet_model_path, load_gpu_config, save_gpu_config


def test_radiology_gpu_config_and_inventory(tmp_path: Path) -> None:
    cfg_path = tmp_path / "gpu_config.json"
    saved = save_gpu_config(cfg_path, {"ai_device": "directml", "directml_device_id": 0})
    assert load_gpu_config(cfg_path)["ai_device"] == "directml"
    inv = detect_gpu_inventory(saved, refresh=True)
    assert "active_ai" in inv
    assert "ffdnet" in inv


def test_raw16_rg8_u16_be_slice_encoding() -> None:
    vol = np.linspace(-1000.0, 3000.0, 8 * 32 * 32, dtype=np.float32).reshape((8, 32, 32))
    series = DicomSeriesInfo(
        series_uid="SYNTH-RAW16",
        study_uid="SYNTH-STUDY",
        modality="CT",
        series_description="Synthetic CBCT",
        patient_label="ANON-TEST",
        anonymized=True,
        slice_paths=[],
        spacing_mm=(0.4, 0.4, 0.4),
        shape_zyx=(8, 32, 32),
    )
    png_bytes = render_single_mpr_slice_raw16_png_bytes(series, vol, plane="axial", index=4, wl=800.0, ww=2500.0)
    im = Image.open(io.BytesIO(png_bytes))
    assert im.mode == "RGBA"
    assert im.size == (32, 32)
    arr = np.asarray(im)
    decoded_u16 = (arr[:, :, 0].astype(np.uint16) << 8) | arr[:, :, 1].astype(np.uint16)
    assert int(decoded_u16.max()) > int(decoded_u16.min())


def test_radiology_local_directml_ffdnet_enhance(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    noisy = np.clip(rng.normal(128, 18, (96, 96)), 0, 255).astype(np.uint8)
    img = Image.fromarray(noisy, mode="L")
    res = enhance_radiology_image(
        encode_image_data_url(img, "PNG"),
        mode="local_directml",
        sigma=16.0,
        gpu_config_path=tmp_path / "gpu_config.json",
    )
    assert res["illustrative_only"] is True
    assert res["zero_phi"] is True
    assert res["image_data"].startswith("data:image/png;base64,")
    assert res["before_data"].startswith("data:image/png;base64,")
    if find_ffdnet_model_path() is not None:
        assert "ffdnet" in res["engine"]


def test_radiology_gemini_zero_phi_and_header_auth(tmp_path: Path) -> None:
    cfg_path = tmp_path / "ai_config.json"
    masked = save_ai_config(cfg_path, {"api_key": "RAD_SECRET_9999", "image_model": DEFAULT_GEMINI_IMAGE_MODEL})
    assert masked["has_key"] is True
    assert "RAD_SECRET_9999" not in masked["api_key_masked"]
    assert load_ai_config(cfg_path, mask_secret=True)["api_key_masked"].endswith("9999")

    src = Image.fromarray(np.full((64, 64), 130, dtype=np.uint8), mode="L")
    out_buf = io.BytesIO()
    Image.fromarray(np.full((64, 64, 3), 200, dtype=np.uint8), mode="RGB").save(out_buf, format="PNG")
    fake_resp = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "image/png",
                                    "data": base64.b64encode(out_buf.getvalue()).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            ]
        }
    ).encode("utf-8")

    captured: dict[str, object] = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return fake_resp

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 90.0):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        res = enhance_radiology_image(
            encode_image_data_url(src, "PNG"),
            mode="gemini",
            preset="cinematic_anatomy",
            ai_config_path=cfg_path,
            gpu_config_path=tmp_path / "gpu_config.json",
        )

    assert "RAD_SECRET_9999" not in str(captured["url"])
    headers_lower = {k.lower(): v for k, v in captured["headers"].items()}  # type: ignore[union-attr]
    assert headers_lower.get("x-goog-api-key") == "RAD_SECRET_9999"
    assert res["illustrative_only"] is True
    assert res["zero_phi"] is True
    assert "cinematic_anatomy" in RADIOLOGY_AI_PRESETS


def test_radiology_gpu_ai_http_endpoints_and_security(tmp_path: Path) -> None:
    import http.client
    import threading

    from backend.server import create_server

    srv = create_server(
        "127.0.0.1",
        0,
        data_dir=tmp_path / "data",
        frontend_dir=Path(__file__).resolve().parent.parent / "frontend",
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # GET /api/system/gpu
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/system/gpu")
        r = conn.getresponse()
        body = json.loads(r.read().decode("utf-8"))
        assert r.status == 200
        assert "active_ai" in body
        assert "ai_presets" in body

        # GET /api/dicom/ai-config
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/dicom/ai-config")
        r = conn.getresponse()
        cfg = json.loads(r.read().decode("utf-8"))
        assert r.status == 200
        assert cfg["image_model"] == DEFAULT_GEMINI_IMAGE_MODEL

        # POST /api/dicom/ai-config with untrusted Origin -> 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST",
            "/api/dicom/ai-config",
            body=json.dumps({"image_model": "gemini-2.5-flash-image"}),
            headers={
                "Content-Type": "application/json",
                "X-PolyVault-Token": srv.api_token,
                "Origin": "http://evil.example",
            },
        )
        r = conn.getresponse()
        r.read()
        assert r.status == 403

        # POST /api/system/gpu with valid token -> 200
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST",
            "/api/system/gpu",
            body=json.dumps({"ai_device": "auto"}),
            headers={"Content-Type": "application/json", "X-PolyVault-Token": srv.api_token},
        )
        r = conn.getresponse()
        data = json.loads(r.read().decode("utf-8"))
        assert r.status == 200
        assert data["config"]["ai_device"] == "auto"
    finally:
        srv.shutdown()
        srv.server_close()


def test_radiology_agy_cli_local_agent_and_2x_superres(tmp_path: Path) -> None:
    import pytest

    from backend.ai_studio import decode_data_url_image

    sample = Image.fromarray(np.full((64, 64), 120, dtype=np.uint8), mode="L")
    data_url = encode_image_data_url(sample, "PNG")

    # 1. Local GPU 2x Super-Resolution
    res2x = enhance_radiology_image(data_url, mode="local_gpu_2x", gpu_config_path=tmp_path / "gpu.json")
    assert decode_data_url_image(res2x["image_data"]).size == (128, 128)
    assert res2x["zero_phi"] is True

    # 2. Local agent SSRF guard rejects non-loopback host
    with pytest.raises(ValueError, match="loopback"):
        enhance_radiology_image(data_url, mode="local_agent", local_agent_url="http://evil.example:7860")

    # 3. Mocked Antigravity CLI (agy -p) subprocess
    def _fake_subproc(cmd, cwd=None, **kwargs):
        out_p = Path(cwd) / "output.png"
        Image.fromarray(np.full((128, 128, 3), 205, dtype=np.uint8), mode="RGB").save(out_p, format="PNG")

        class _P:
            returncode = 0
            stdout = json.dumps({"status": "SUCCESS", "response": str(out_p)})
            stderr = ""

        return _P()

    with patch("backend.ai_studio.find_agy_cli", return_value="agy.exe"), patch(
        "subprocess.run", side_effect=_fake_subproc
    ):
        res_agy = enhance_radiology_image(data_url, mode="agy_cli", preset="cinematic_anatomy")
    assert res_agy["engine"] == "agy_cli_nano_banana"
    assert res_agy["illustrative_only"] is True
    assert res_agy["zero_phi"] is True
    assert decode_data_url_image(res_agy["image_data"]).size == (128, 128)
