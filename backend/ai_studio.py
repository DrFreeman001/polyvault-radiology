"""AI Illustrative Enhancement (Opt-in, Non-Diagnostic, Zero-PHI), Antigravity CLI & DirectML FFDNet for PolyVault-Radiology.

Provides:
  1. Local 100% Offline GPU Neural Denoising (+ optional 2x Super-Resolution) via MIT `FFDNet-Gray`
     on ONNX Runtime DirectML (Intel Arc A380 / AMD Radeon iGPU) / CUDA / CPU. Zero cloud, zero PHI.
  2. Opt-in Antigravity CLI (`agy -p` -> Nano Banana `image-generator`) using the user's Google AI Ultra
     subscription with ZERO separate API key required (loopback-only, pixels only, Zero-PHI).
  3. Opt-in Local Diffusion Agent (`http://127.0.0.1:7860` Automatic1111 / Forge, strictly loopback-only).
  4. Opt-in Google Gemini Image REST API (`gemini-2.5-flash-image`) illustrative beautification.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image, ImageEnhance, ImageFilter

from backend.gpu_runtime import find_ffdnet_model_path, load_gpu_config, run_ffdnet_denoise_image

DEFAULT_GEMINI_IMAGE_MODEL = "gemini-2.5-flash-image"
DEFAULT_LOCAL_AGENT_URL = "http://127.0.0.1:7860"
DEFAULT_AGY_ORCHESTRATOR_MODEL = "gemini-4-hydrogen-low"

_IMG_PATH_RE = re.compile(r'([A-Za-z]:\\[^\s"\'<>|]+\.(?:png|jpg|jpeg|webp)|/[^\s"\'<>|]+\.(?:png|jpg|jpeg|webp))', re.IGNORECASE)

RADIOLOGY_AI_PRESETS: dict[str, dict[str, str]] = {
    "cinematic_anatomy": {
        "label_en": "Cinematic 3D Anatomy (Illustrative)",
        "label_fr": "Anatomie 3D Cinématique (Illustratif)",
        "prompt": (
            "Create a clean, high-resolution, educational cinematic 3D anatomical visualization based strictly "
            "on this anonymized volume/scan image. Keep the exact anatomical silhouette, bone/tooth structures, "
            "and perspective. Apply realistic warm ivory cortical bone shading, pearl enamel highlights, "
            "subtle studio depth lighting, and noise-free clarity on a clean dark slate background. "
            "No text, no labels, no patient information, no watermarks."
        ),
    },
    "clean_radiograph": {
        "label_en": "Ultra-Clean Illustrative Radiograph",
        "label_fr": "Radio Ultra-Nette Illustrative",
        "prompt": (
            "Enhance this anonymized grayscale radiograph/slice into a crystal-clear, low-noise, high-contrast "
            "educational presentation radiograph. Preserve the exact anatomical outlines and proportions strictly. "
            "Reduce sensor grain and streak noise while sharpening bone trabeculae and tooth boundaries cleanly "
            "without harsh halos. Monochrome medical presentation look, no text, no labels, no watermarks."
        ),
    },
    "atlas_illustration": {
        "label_en": "Anatomical Atlas Illustration",
        "label_fr": "Illustration Atlas Anatomique",
        "prompt": (
            "Render this anonymized anatomical scan as a refined scientific textbook / medical atlas illustration "
            "with crisp edges, clean tonal separation between dense bone/enamel and surrounding structures, "
            "and balanced neutral studio lighting. Preserve the exact geometry and orientation strictly. "
            "No text, no callouts, no watermarks."
        ),
    },
    "print_preview": {
        "label_en": "3D Printed Ivory PLA Model Preview",
        "label_fr": "Aperçu Modèle Imprimé 3D PLA Ivoire",
        "prompt": (
            "Visualize this anonymized 3D anatomical structure as a finished matte ivory PLA 3D-printed "
            "physical model photographed on a clean dark studio desk with soft overhead key light and gentle "
            "contact shadow. Preserve the exact anatomical shape strictly. No text, no watermarks."
        ),
    },
}


def find_agy_cli() -> str | None:
    """Locate Antigravity CLI (`agy` / `agy.exe`), including Windows WinGet install paths."""
    for name in ("agy", "agy.exe"):
        found = shutil.which(name)
        if found:
            return found

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if winget_root.is_dir():
            for cand in sorted(winget_root.glob("Google.AntigravityCLI*/agy.exe")):
                if cand.is_file():
                    return str(cand)
        links = Path(local_app) / "Microsoft" / "WinGet" / "Links" / "agy.exe"
        if links.is_file():
            return str(links)
    return None


def _validate_loopback_url(raw_url: str) -> str:
    url = str(raw_url or DEFAULT_LOCAL_AGENT_URL).strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Local agent URL must use http:// or https://")
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            f"Security guard: local agent URL must target loopback (127.0.0.1 / localhost), got '{host}'."
        )
    return url


def _mask_key(key: str) -> str:
    k = str(key or "").strip()
    if not k:
        return ""
    if len(k) <= 6:
        return "•" * len(k)
    return "••••••••" + k[-4:]


def load_ai_config(config_path: Path | None, *, mask_secret: bool = True) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "image_model": DEFAULT_GEMINI_IMAGE_MODEL,
        "local_agent_url": DEFAULT_LOCAL_AGENT_URL,
        "api_key": "",
    }
    if config_path and config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw.update(loaded)
        except Exception:
            pass

    env_key = os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip()
    effective_key = str(raw.get("api_key") or env_key or "").strip()
    out: dict[str, Any] = {
        "provider": "gemini",
        "image_model": str(raw.get("image_model") or DEFAULT_GEMINI_IMAGE_MODEL).strip(),
        "local_agent_url": str(raw.get("local_agent_url") or DEFAULT_LOCAL_AGENT_URL).strip(),
        "has_key": bool(effective_key),
        "agy_cli_available": find_agy_cli() is not None,
        "presets": RADIOLOGY_AI_PRESETS,
    }
    if mask_secret:
        out["api_key_masked"] = _mask_key(effective_key)
    else:
        out["api_key"] = effective_key
    return out


def save_ai_config(config_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    existing = load_ai_config(config_path, mask_secret=False)
    new_key = payload.get("api_key")
    final_key = (
        existing.get("api_key", "")
        if (new_key is None or str(new_key).startswith("••••"))
        else str(new_key).strip()
    )
    to_save = {
        "provider": "gemini",
        "image_model": str(payload.get("image_model") or existing.get("image_model") or DEFAULT_GEMINI_IMAGE_MODEL).strip(),
        "local_agent_url": str(payload.get("local_agent_url") or existing.get("local_agent_url") or DEFAULT_LOCAL_AGENT_URL).strip(),
        "api_key": final_key,
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(to_save, indent=2), encoding="utf-8")
    return load_ai_config(config_path, mask_secret=True)


def get_ai_studio_capabilities(
    ai_config_path: Path | None = None,
    gpu_config_path: Path | None = None,
) -> dict[str, Any]:
    agy_bin = find_agy_cli()
    cfg = load_ai_config(ai_config_path, mask_secret=True)
    return {
        "agy_cli_available": agy_bin is not None,
        "agy_cli_path": agy_bin,
        "local_agent_url": cfg.get("local_agent_url", DEFAULT_LOCAL_AGENT_URL),
        "gemini_has_key": bool(cfg.get("has_key")),
        "gemini_image_model": cfg.get("image_model", DEFAULT_GEMINI_IMAGE_MODEL),
        "ffdnet_available": find_ffdnet_model_path() is not None,
    }


def decode_data_url_image(image_data: str) -> Image.Image:
    raw = str(image_data or "").strip()
    if "," in raw and raw.lower().startswith("data:image/"):
        raw = raw.split(",", 1)[1]
    blob = base64.b64decode(raw, validate=False)
    img = Image.open(io.BytesIO(blob))
    img.load()
    return img


def encode_image_data_url(img: Image.Image, fmt: str = "PNG") -> str:
    buf = io.BytesIO()
    save_img = img if fmt.upper() == "PNG" else img.convert("RGB")
    save_img.save(buf, format=fmt.upper())
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    mime = "image/png" if fmt.upper() == "PNG" else "image/jpeg"
    return f"data:{mime};base64,{b64}"


def _call_agy_cli_image_edit(src_img: Image.Image, prompt: str, *, timeout_s: int = 120) -> Image.Image:
    agy_bin = find_agy_cli()
    if not agy_bin:
        raise FileNotFoundError(
            "Antigravity CLI (agy) not found on this machine. Install Antigravity CLI and run `agy login`."
        )

    with tempfile.TemporaryDirectory(prefix="pv_rad_agy_") as tmpdir:
        in_path = Path(tmpdir) / "input.png"
        out_path = Path(tmpdir) / "output.png"
        # Strip all metadata: save clean anonymized pixels only
        src_img.convert("RGB").save(in_path, format="PNG")

        agy_prompt = (
            f"Use the built-in `image-generator` subagent to edit the anonymized reference image at {in_path} "
            f"with these exact instructions: {prompt} "
            f"Save or copy the generated PNG image to {out_path}, and reply ONLY with the final absolute path."
        )
        cmd = [
            agy_bin,
            "-p",
            agy_prompt,
            "--model",
            DEFAULT_AGY_ORCHESTRATOR_MODEL,
            "--mode",
            "auto",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--print-timeout",
            f"{timeout_s}s",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=timeout_s + 20,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Antigravity CLI (Nano Banana) timed out.") from exc

        if out_path.is_file() and out_path.stat().st_size > 64:
            im = Image.open(out_path)
            im.load()
            return im.copy()

        resp_text = ""
        try:
            parsed = json.loads((proc.stdout or "").strip())
            resp_text = str(parsed.get("response") or "")
        except Exception:
            resp_text = (proc.stdout or "") + "\n" + (proc.stderr or "")

        for m in _IMG_PATH_RE.finditer(resp_text):
            cand = Path(m.group(1))
            if cand != in_path and cand.is_file() and cand.stat().st_size > 64:
                im = Image.open(cand)
                im.load()
                return im.copy()

        err_snip = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(
            f"Antigravity CLI did not produce an output image (exit={proc.returncode}): {err_snip}"
        )


def _call_local_agent_img2img(
    src_img: Image.Image,
    prompt: str,
    *,
    base_url: str = DEFAULT_LOCAL_AGENT_URL,
    timeout_s: float = 120.0,
) -> Image.Image:
    safe_base = _validate_loopback_url(base_url)
    buf = io.BytesIO()
    rgb = src_img.convert("RGB")
    rgb.save(buf, format="PNG")
    b64_in = base64.b64encode(buf.getvalue()).decode("ascii")

    w = max(256, min(1024, (rgb.width // 8) * 8 or 512))
    h = max(256, min(1024, (rgb.height // 8) * 8 or 512))
    payload = {
        "init_images": [b64_in],
        "prompt": prompt,
        "negative_prompt": "text, labels, patient name, watermark, blurry, lowres",
        "denoising_strength": 0.38,
        "steps": 20,
        "cfg_scale": 6.5,
        "width": w,
        "height": h,
    }

    url = f"{safe_base}/sdapi/v1/img2img"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Local Diffusion Agent unreachable at {url} ({exc.reason}). "
            "Start Automatic1111 / SD-WebUI Forge with --api on port 7860, or choose GPU Local DirectML / Antigravity CLI."
        ) from exc
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Local Diffusion Agent HTTP {exc.code} at {url}") from exc

    images = body.get("images") or []
    if not images:
        raise RuntimeError("Local Diffusion Agent returned no images.")
    raw_out = base64.b64decode(images[0])
    out_im = Image.open(io.BytesIO(raw_out))
    out_im.load()
    return out_im


def _call_gemini_image_rest(
    png_bytes: bytes,
    prompt: str,
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_IMAGE_MODEL,
    timeout_s: float = 90.0,
) -> tuple[bytes, str]:
    if not api_key:
        raise ValueError(
            "Missing Gemini API key. Configure your Gemini API key in GPU & AI Settings "
            "(or switch to Antigravity CLI to use your Google AI Ultra subscription with 0 API key)."
        )

    safe_model = model.strip().lstrip("models/")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{safe_model}:generateContent"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": base64.b64encode(png_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "responseModalities": ["IMAGE", "TEXT"],
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = ""
        try:
            err_text = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        if exc.code == 429:
            raise RuntimeError(f"Gemini Image quota / rate limit reached (HTTP 429): {err_text}") from exc
        if exc.code in (401, 403):
            raise RuntimeError(f"Gemini Image authentication error (HTTP {exc.code}): {err_text}") from exc
        if exc.code == 404:
            raise RuntimeError(
                f"Gemini Image model '{safe_model}' not found (HTTP 404). Try 'gemini-2.5-flash-image'. {err_text}"
            ) from exc
        raise RuntimeError(f"Gemini Image API error (HTTP {exc.code}): {err_text}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Gemini Image network error: {exc.reason}") from exc

    candidates = body.get("candidates") or []
    for cand in candidates:
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                if mime.startswith("image/"):
                    return base64.b64decode(inline["data"]), mime

    finish_reason = candidates[0].get("finishReason") if candidates else "NO_CANDIDATES"
    raise RuntimeError(f"Gemini Image returned no image payload (finishReason={finish_reason}).")


def enhance_radiology_image(
    image_data: str,
    *,
    mode: str = "local_directml",
    preset: str = "cinematic_anatomy",
    sigma: float = 16.0,
    custom_prompt: str = "",
    ai_config_path: Path | None = None,
    gpu_config_path: Path | None = None,
    model_override: str | None = None,
    local_agent_url: str | None = None,
) -> dict[str, Any]:
    """Enhance an anonymized radiology slice or 3D volume snapshot."""
    t0 = time.perf_counter()
    src_img = decode_data_url_image(image_data)
    if max(src_img.width, src_img.height) > 1536:
        src_img = src_img.copy()
        src_img.thumbnail((1536, 1536), Image.Resampling.LANCZOS)

    before_url = encode_image_data_url(src_img, "PNG")
    req_mode = str(mode or "local_directml").strip().lower()
    pinfo = RADIOLOGY_AI_PRESETS.get(preset, RADIOLOGY_AI_PRESETS["cinematic_anatomy"])
    prompt = pinfo["prompt"]
    extra = str(custom_prompt or "").strip()
    if extra:
        prompt = f"{prompt} Additional visual style hint (non-diagnostic): {extra[:280]}"

    if req_mode in ("local_directml", "local_gpu", "local_gpu_2x", "ffdnet"):
        gpu_cfg = load_gpu_config(gpu_config_path)
        device_label = "CPU Local"
        engine = "local_enhance"
        out_img = src_img

        if find_ffdnet_model_path() is not None:
            out_img, fmeta = run_ffdnet_denoise_image(src_img, sigma=sigma, config=gpu_cfg)
            device_label = str(fmeta.get("device_label") or fmeta.get("provider") or "DirectML GPU")
            engine = f"ffdnet_gray ({fmeta.get('provider', 'CPU')})"
        else:
            out_img = src_img.filter(ImageFilter.MedianFilter(size=3))

        if req_mode == "local_gpu_2x":
            new_w = min(2048, out_img.width * 2)
            new_h = min(2048, out_img.height * 2)
            out_img = out_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            model_label = "MIT FFDNet-Gray + 2x Super-Res" if "ffdnet" in engine else "Local 2x Super-Res"
        else:
            model_label = "MIT FFDNet-Gray (Local GPU)" if "ffdnet" in engine else "Local Denoise"

        if out_img.mode in ("RGB", "L"):
            out_img = ImageEnhance.Contrast(out_img).enhance(1.04)
            out_img = out_img.filter(ImageFilter.UnsharpMask(radius=1.0, percent=80, threshold=2))

        return {
            "image_data": encode_image_data_url(out_img, "PNG"),
            "before_data": before_url,
            "engine": engine,
            "model_used": model_label,
            "device_used": device_label,
            "preset": preset,
            "sigma": round(float(sigma), 1),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "illustrative_only": True,
            "zero_phi": True,
        }

    if req_mode == "agy_cli":
        out_img = _call_agy_cli_image_edit(src_img, prompt)
        return {
            "image_data": encode_image_data_url(out_img, "PNG"),
            "before_data": before_url,
            "engine": "agy_cli_nano_banana",
            "model_used": "Antigravity CLI (Nano Banana)",
            "device_used": "Google AI Ultra (CLI, Opt-In)",
            "preset": preset,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "illustrative_only": True,
            "zero_phi": True,
        }

    if req_mode == "local_agent":
        cfg = load_ai_config(ai_config_path, mask_secret=True)
        target_url = str(local_agent_url or cfg.get("local_agent_url") or DEFAULT_LOCAL_AGENT_URL).strip()
        out_img = _call_local_agent_img2img(src_img, prompt, base_url=target_url)
        return {
            "image_data": encode_image_data_url(out_img, "PNG"),
            "before_data": before_url,
            "engine": "local_diffusion_agent",
            "model_used": "Local Diffusion Agent (Img2Img)",
            "device_used": target_url,
            "preset": preset,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "illustrative_only": True,
            "zero_phi": True,
        }

    # Opt-in Cloud Illustrative: Google Gemini Image REST API (pixels only, zero PHI)
    cfg = load_ai_config(ai_config_path, mask_secret=False)
    api_key = str(cfg.get("api_key") or "").strip()
    model = str(model_override or cfg.get("image_model") or DEFAULT_GEMINI_IMAGE_MODEL).strip()

    clean_rgb = src_img.convert("RGB")
    buf = io.BytesIO()
    clean_rgb.save(buf, format="PNG")

    out_bytes, out_mime = _call_gemini_image_rest(
        buf.getvalue(),
        prompt,
        api_key=api_key,
        model=model,
    )
    b64 = base64.b64encode(out_bytes).decode("ascii")
    return {
        "image_data": f"data:{out_mime};base64,{b64}",
        "before_data": before_url,
        "engine": "gemini_image",
        "model_used": model,
        "device_used": "Google Gemini Cloud (Opt-In)",
        "preset": preset,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "illustrative_only": True,
        "zero_phi": True,
    }
