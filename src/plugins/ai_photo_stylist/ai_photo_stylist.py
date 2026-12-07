"""AI Photo Stylist plugin — restyles uploaded photos with Gemini image models."""

from io import BytesIO
from pathlib import Path
from plugins.base_plugin.base_plugin import BasePlugin
from plugins.ai_photo_stylist.thumbnails import ensure_thumbnail, thumbnail_url
from PIL import Image, ImageDraw, ImageFont
from utils.app_utils import get_font, resolve_path, sanitize_filename
import base64
import hashlib
import json
import logging
import math
import os
import random
import re
import subprocess
import time

logger = logging.getLogger(__name__)

ONE_MIN_FEATURES_URL = "https://api.1min.ai/api/features"
ONE_MIN_ASSETS_URL = "https://api.1min.ai/api/assets"
ONE_MIN_ASSET_BASE_URL = "https://asset.1min.ai"
# Only models that accept a source image via 1min.ai's IMAGE_EDITOR feature —
# a stylist has to restyle the user's photo, so text-only generators don't fit.
ONE_MIN_IMAGE_MODELS = {
    "gpt-image-2.5-sunburst": "GPT Image 2.5 Sunburst (1min.ai)",
    "gpt-image-2.5-flare": "GPT Image 2.5 Flare (1min.ai)",
    "gemini-3.1-flash-image-preview": "Gemini 3.1 Flash Image Preview (1min.ai)",
    "gemini-3-pro-image-preview": "Gemini 3 Pro Image Preview (1min.ai)",
    "gemini-2.5-flash-image": "Gemini 2.5 Flash Image (1min.ai)",
    "qwen-image-3.0": "Qwen Image 3.0 Edit (1min.ai)",
    "qwen-image-3.0-pro": "Qwen Image 3.0 Pro Edit (1min.ai)",
}
DEFAULT_ONE_MIN_MODEL = "gpt-image-2.5-flare"
ONE_MIN_MODEL_ALIASES = {
    "gemini-3-pro": "gemini-3-pro-image-preview",
    "gemini-3.1-flash": "gemini-3.1-flash-image-preview",
    "gemini-2.5-flash": "gemini-2.5-flash-image",
    "gemini-2-5-flash-image": "gemini-2.5-flash-image",
}
# 1min.ai rejects source images above 10MB; re-encode to stay well under it.
ONE_MIN_UPLOAD_MAX_EDGE = 2048

def _has_key(v) -> bool:
    return bool(v and str(v).strip())


def _load_1min_api_key(device_config=None) -> str:
    key_names = ("ONE_MIN_AI_API_KEY", "ONE_MIN_API_KEY", "ONEMIN_API_KEY", "1MIN_API_KEY")
    if device_config and hasattr(device_config, "load_env_key"):
        for key_name in key_names:
            value = device_config.load_env_key(key_name)
            if _has_key(value):
                return str(value).strip()
    for key_name in key_names:
        value = os.getenv(key_name)
        if _has_key(value):
            return str(value).strip()
    return ""


def _one_min_headers(api_key: str) -> dict:
    return {
        "Content-Type": "application/json",
        "API-KEY": api_key,
    }


def _extract_1min_image_url(payload: dict) -> str:
    record = payload.get("aiRecord") or {}
    temporary_url = (record.get("temporaryUrl") or "").strip()
    if temporary_url:
        return temporary_url
    detail = record.get("aiRecordDetail") or {}
    result = detail.get("resultObject")
    if isinstance(result, list) and result:
        first = str(result[0] or "").strip()
        if first.startswith(("http://", "https://")):
            return first
        if first:
            return f"{ONE_MIN_ASSET_BASE_URL}/{first.lstrip('/')}"
    elif isinstance(result, str) and result.strip():
        first = result.strip()
        if first.startswith(("http://", "https://")):
            return first
        if first:
            return f"{ONE_MIN_ASSET_BASE_URL}/{first.lstrip('/')}"
    return ""


def _raise_for_1min_status(resp, action: str) -> None:
    try:
        resp.raise_for_status()
    except Exception as e:
        detail = ""
        try:
            body = resp.json()
            detail = json.dumps(body, ensure_ascii=False)
        except Exception:
            detail = (getattr(resp, "text", "") or "").strip()
        if detail:
            raise RuntimeError(f"{action}: {e}; response: {detail}") from e
        raise RuntimeError(f"{action}: {e}") from e


ONE_MIN_RETRY_BACKOFF_SECONDS = (2, 6, 15)
ONE_MIN_MAX_ATTEMPTS = len(ONE_MIN_RETRY_BACKOFF_SECONDS) + 1
ONE_MIN_RETRY_STATUS_CODES = (502, 503, 504)


def _is_connect_failure(exc) -> bool:
    """True when the request never reached 1min.ai (DNS, refused, connect timeout)."""
    import requests
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        reason = getattr(exc.args[0], "reason", None) if exc.args else None
        return isinstance(reason, (NewConnectionError, ConnectTimeoutError))
    return False


def _is_retryable_1min_error(exc, idempotent: bool) -> bool:
    """Retry transient failures only.

    Non-idempotent calls (image edit, which spends credits) retry only when the
    request provably never reached the server, or on gateway errors. Idempotent
    calls (asset upload, image download) also retry timeouts and dropped connections.
    """
    import requests

    if _is_connect_failure(exc):
        return True
    response = getattr(getattr(exc, "__cause__", None), "response", None)
    if getattr(response, "status_code", None) in ONE_MIN_RETRY_STATUS_CODES:
        return True
    if idempotent and isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    return False


def _call_1min_with_retry(action: str, call, idempotent: bool):
    for attempt in range(1, ONE_MIN_MAX_ATTEMPTS + 1):
        try:
            return call()
        except Exception as exc:
            if attempt >= ONE_MIN_MAX_ATTEMPTS or not _is_retryable_1min_error(exc, idempotent):
                raise
            delay = ONE_MIN_RETRY_BACKOFF_SECONDS[attempt - 1]
            logger.warning(
                f"{action} transient error on attempt {attempt}/{ONE_MIN_MAX_ATTEMPTS}, "
                f"retrying in {delay}s: {str(exc)[:200]}"
            )
            time.sleep(delay)


GEMINI_IMAGE_MODELS = [
    "gemini-nano-banana-2.1",
    "gemini-3.1-flash-lite-image",
    "gemini-3-pro-image",
]
DEFAULT_GEMINI_MODEL = "gemini-nano-banana-2.1"
# Older saved settings may still reference previous Nano Banana ids.
LEGACY_GEMINI_MODEL_MAP = {
    "gemini-2.5-flash-image": "gemini-3.1-flash-lite-image",
    "gemini-3.1-flash-image": "gemini-nano-banana-2.1",
    "gemini-3.1-flash-image-preview": "gemini-nano-banana-2.1",
    "gemini-3-pro-image-preview": "gemini-3-pro-image",
}
GEMINI_INTERACTION_TIMEOUT_SECONDS = 300
GEMINI_RETRY_STATUS_CODES = (500, 502, 503, 504)
GEMINI_RETRY_BACKOFF_SECONDS = (5, 15)
GEMINI_MAX_ATTEMPTS = len(GEMINI_RETRY_BACKOFF_SECONDS) + 1
OPENAI_IMAGE_MODELS = ["gpt-image-2.5-flare", "gpt-image-2.5-sunburst"]
DEFAULT_OPENAI_MODEL = "gpt-image-2.5-flare"
LEGACY_OPENAI_IMAGE_MODELS = {"gpt-image-1": DEFAULT_OPENAI_MODEL, "gpt-image-2": DEFAULT_OPENAI_MODEL}
OPENAI_IMAGE_QUALITIES = {"auto", "low", "medium", "high"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".webp", ".heif", ".heic", ".avif"}
USAGE_STATE_VERSION = 1
LEGACY_USAGE_HISTORY_KEY = "styleUsageHistory"
DEFAULT_PROMPT_TEMPLATE = {
    "prompt_parts": [
        "{vibe_prompt}",
        (
            "Transform the provided photograph into a complete hand-made artwork in that style. Use the photo "
            "only as source material for who is present, their pose, expression, hairstyle, clothing, and the "
            "spirit of their likeness. Redraw the face and body with the marks, color, and light of the selected "
            "style, so the result keeps the person's recognizable impression without the original photo's skin "
            "texture, lighting, or camera look. Keep the same number of people and their general relationships. "
            "Adapt the composition to {composition}, keep the main subject large and clear, and regenerate the "
            "whole background in the same art style. Keep everyone's natural face and body proportions: never "
            "stretch or squash the people to fit the frame, and fill any extra space by extending the background "
            "in the same style. The image should read clearly on a medium-resolution e-paper "
            "display, with bold shapes and clear contrast. The finished picture is one illustration, painting, "
            "print, drawing, or poster, with no title, caption, signature, watermark, logo, or readable lettering."
        ),
    ]
}


def _gemini_status_code(exc):
    """Best-effort HTTP status code out of a google-genai exception."""
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    value = getattr(getattr(exc, "response", None), "status_code", None)
    return value if isinstance(value, int) else None


def _is_retryable_gemini_error(exc) -> bool:
    """Only transient server-side failures are worth another call; 4xx are deterministic."""
    if _gemini_status_code(exc) in GEMINI_RETRY_STATUS_CODES:
        return True
    return any(cls.__name__ == "ServerError" for cls in type(exc).__mro__)


def _call_gemini_with_retry(create_interaction):
    for attempt in range(1, GEMINI_MAX_ATTEMPTS + 1):
        try:
            return create_interaction()
        except Exception as exc:
            if attempt >= GEMINI_MAX_ATTEMPTS or not _is_retryable_gemini_error(exc):
                raise
            delay = GEMINI_RETRY_BACKOFF_SECONDS[attempt - 1]
            logger.warning(
                f"Gemini transient error on attempt {attempt}/{GEMINI_MAX_ATTEMPTS}, "
                f"retrying in {delay}s: {exc}"
            )
            time.sleep(delay)


class AIPhotoStylist(BasePlugin):
    """Restyles plugin-owned uploaded photos and caches generated outputs."""

    @classmethod
    def get_blueprint(cls):
        """Return the AI Photo Stylist API blueprint."""
        from . import api

        return api.ai_photo_stylist_bp

    def generate_settings_template(self):
        template_params = super().generate_settings_template()
        template_params["api_key"] = {
            "required": True,
            "service": "1min.ai, OpenAI, or Google Gemini",
            "expected_key": "ONE_MIN_AI_API_KEY, OPEN_AI_SECRET, or GOOGLE_GEMINI_SECRET",
        }
        template_params["available_images"] = self._get_available_images()
        template_params["cached_images"] = self._get_cached_images()
        template_params["cached_image_count"] = len(template_params["cached_images"])
        template_params["one_min_models"] = [
            {"id": model_id, "label": label}
            for model_id, label in ONE_MIN_IMAGE_MODELS.items()
        ]
        template_params.update(self._get_core_patch_template_params())

        try:
            template_params["vibes"] = self._load_vibes()
            template_params["vibes_error"] = ""
        except RuntimeError as exc:
            template_params["vibes"] = []
            template_params["vibes_error"] = str(exc)

        return template_params

    def _get_core_patch_template_params(self):
        params = {
            "core_needs_patch": False,
            "core_patch_missing": [],
            "core_auto_patch_started": False,
        }
        try:
            from .patch_core import check_core_patched

            is_patched, missing = check_core_patched()
            params["core_needs_patch"] = not is_patched
            params["core_patch_missing"] = missing
            if is_patched:
                return params

            patch_script = Path(self.get_plugin_dir("patch-core.sh"))
            if patch_script.is_file():
                subprocess.Popen(
                    ["bash", str(patch_script)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                params["core_auto_patch_started"] = True
        except Exception as exc:
            logger.warning("Could not check or start AI Photo Stylist core patch: %s", exc)
        return params

    def generate_image(self, settings, device_config):
        logger.info("=== AI Photo Stylist Plugin: Starting image generation ===")

        dimensions = self._get_dimensions(device_config)
        fit_mode = settings.get("fitMode", "fit")
        show_caption = settings.get("showCaption") == "true"
        self._remove_legacy_usage_settings(settings)

        image_path, is_cached_image = self._select_source_image(settings)
        if is_cached_image:
            logger.info(f"AI Photo Stylist selected cached image directly: {os.path.basename(image_path)}")
            return self.image_loader.from_file(image_path, dimensions, resize=True, fit_mode=fit_mode)

        vibe = self._select_vibe(settings, image_path)
        orientation = device_config.get_config("orientation")
        final_prompt = self._build_prompt(vibe, settings.get("customPrompt", ""), orientation)
        provider = settings.get("provider", "gemini")

        try:
            if provider in ("1min", "1min.ai"):
                api_key = _load_1min_api_key(device_config)
                if not api_key:
                    raise RuntimeError("1min.ai API Key not configured. Add ONE_MIN_AI_API_KEY in Settings > API Keys.")
                model = settings.get("oneMinImageModel", DEFAULT_ONE_MIN_MODEL)
                generated = self._generate_with_1min(api_key, model, image_path, final_prompt, dimensions)
            elif provider == "openai":
                api_key = device_config.load_env_key("OPEN_AI_SECRET")
                if not api_key:
                    raise RuntimeError("OpenAI API Key not configured. Add OPEN_AI_SECRET in Settings > API Keys.")
                model = settings.get("openaiImageModel", DEFAULT_OPENAI_MODEL)
                model = LEGACY_OPENAI_IMAGE_MODELS.get(model, model)
                if model not in OPENAI_IMAGE_MODELS:
                    raise RuntimeError("Invalid OpenAI image model provided.")
                quality = self._normalize_openai_quality(settings.get("openaiImageQuality", "medium"))
                generated = self._generate_with_openai(api_key, model, image_path, final_prompt, dimensions, quality)
            elif provider == "gemini":
                api_key = device_config.load_env_key("GOOGLE_GEMINI_SECRET")
                if not api_key:
                    raise RuntimeError("Google Gemini API Key not configured. Add GOOGLE_GEMINI_SECRET in Settings > API Keys.")
                model = settings.get("geminiImageModel", DEFAULT_GEMINI_MODEL)
                model = LEGACY_GEMINI_MODEL_MAP.get(model, model)
                if model not in GEMINI_IMAGE_MODELS:
                    raise RuntimeError("Invalid Gemini image model provided.")
                generated = self._generate_with_gemini(api_key, model, image_path, final_prompt, dimensions)
            else:
                raise RuntimeError("Invalid AI provider provided.")

            cached_path = self._save_cached_image(generated, image_path, vibe)
            self._mark_style_used(settings, image_path, vibe)
            logger.info(f"Cached generated image: {cached_path}")

            image = self.image_loader.resize_image(generated, dimensions, fit_mode=fit_mode)
            if show_caption:
                image = self._add_caption(image, image_path, vibe)

            logger.info("=== AI Photo Stylist Plugin: Image generation complete ===")
            return image

        except Exception as exc:
            logger.exception(f"AI Photo Stylist generation failed, attempting cached fallback: {exc}")
            fallback = self._load_random_cached_image(dimensions, fit_mode)
            if fallback:
                logger.info("AI Photo Stylist served a cached fallback image")
                return fallback
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f"AI Photo Stylist failed and no cached images are available: {str(exc)[:120]}")

    def _get_dimensions(self, device_config):
        dimensions = device_config.get_resolution()
        if device_config.get_config("orientation") == "vertical":
            return dimensions[::-1]
        return dimensions

    def _get_available_images(self):
        images = []
        upload_dir = self._upload_dir()
        if not upload_dir.is_dir():
            return images

        for path in sorted(upload_dir.iterdir()):
            if path.name.startswith(".") or path.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            images.append({
                "name": path.name,
                "path": str(path),
                "thumbnail_url": thumbnail_url("upload", path),
            })
        return images

    def _get_cached_images(self):
        images = []
        cached_dir = self._cached_dir()
        if not cached_dir.is_dir():
            return images

        for path in sorted(cached_dir.iterdir()):
            if path.name.startswith(".") or path.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            images.append({
                "name": path.name,
                "path": str(path),
                "thumbnail_url": thumbnail_url("cached", path),
            })
        return images

    def _load_vibes(self):
        vibes_path = Path(self.get_plugin_dir(os.path.join("resources", "vibe-pic.json")))
        if not vibes_path.is_file():
            raise RuntimeError("Missing vibe-pic.json. Place it in ai_photo_stylist/resources.")

        try:
            with vibes_path.open(encoding="utf-8") as f:
                raw_vibes = json.load(f)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid vibe-pic.json: {exc}") from exc

        if not isinstance(raw_vibes, list):
            raise RuntimeError("Invalid vibe-pic.json: root value must be a list.")

        vibes = []
        seen = set()
        for index, item in enumerate(raw_vibes):
            if not isinstance(item, dict):
                raise RuntimeError(f"Invalid vibe-pic.json: item {index + 1} must be an object.")

            name = (item.get("name") or item.get("style_name") or "").strip()
            prompt = (item.get("prompt") or "").strip()
            vibe_id = (item.get("id") or self._slugify(name) or f"vibe_{index + 1}").strip()

            if not name or not prompt:
                raise RuntimeError(f"Invalid vibe-pic.json: item {index + 1} needs style_name/name and prompt.")
            if vibe_id in seen:
                raise RuntimeError(f"Invalid vibe-pic.json: duplicate vibe id '{vibe_id}'.")

            seen.add(vibe_id)
            vibes.append({
                "id": vibe_id,
                "name": name,
                "prompt": prompt,
            })

        if not vibes:
            raise RuntimeError("Invalid vibe-pic.json: at least one vibe is required.")
        return vibes

    def _select_source_image(self, settings):
        image_paths = settings.get("imageFiles[]", [])
        if isinstance(image_paths, str):
            image_paths = [image_paths]
        image_paths = [path for path in image_paths if path]

        if settings.get("randomizePhoto") == "true":
            candidates = [path for path in image_paths if self._is_valid_upload_path(path)]
            if not candidates:
                candidates = [item["path"] for item in self._get_available_images()]
            cached_candidates = []
            if settings.get("includeCachedInRandom") == "true":
                cached_candidates = self._get_cached_image_paths()
            if not candidates and not cached_candidates:
                raise RuntimeError("No AI Photo Stylist images found. Upload photos in this plugin first.")

            if candidates:
                candidates = self._prioritize_random_source_candidates(candidates, settings)
                selected = random.choice(candidates)
                return selected, False

            selected = random.choice(cached_candidates)
            return selected, True

        image_path = settings.get("sourceImagePath") or (image_paths[0] if image_paths else "")
        if not image_path:
            raise RuntimeError("No source photo selected. Upload and select a photo first.")
        if not self._is_valid_upload_path(image_path):
            raise RuntimeError("Invalid source photo path.")
        if not os.path.isfile(image_path):
            raise RuntimeError("Selected source photo was not found. Re-select or upload it again.")
        return image_path, False

    def _select_vibe(self, settings, image_path=None):
        custom_vibe = self._custom_vibe_from_settings(settings)
        if custom_vibe:
            return custom_vibe

        vibes = self._load_vibes()
        if settings.get("randomizeVibe") == "true":
            if image_path:
                unused_vibes = self._unused_vibes_for_source(settings, image_path, vibes)
                if unused_vibes:
                    return random.choice(unused_vibes)
            return random.choice(vibes)

        vibe_id = settings.get("vibeId", "")
        vibe = next((item for item in vibes if item["id"] == vibe_id), None)
        if vibe:
            return vibe
        if not vibe_id and vibes:
            return vibes[0]
        raise RuntimeError("Selected vibe was not found in vibe-pic.json.")

    def _custom_vibe_from_settings(self, settings):
        prompt = (settings.get("customVibePrompt") or "").strip()
        if not prompt:
            return None
        digest = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:12]
        return {
            "id": f"custom_{digest}",
            "name": "Custom Prompt",
            "prompt": prompt,
        }

    def _prioritize_random_source_candidates(self, candidates, settings):
        custom_vibe = self._custom_vibe_from_settings(settings)
        vibes = [custom_vibe] if custom_vibe else self._load_vibes()
        vibe_ids = {vibe["id"] for vibe in vibes}
        state = self._load_usage_state()
        history = state["photos"]
        candidates = list(dict.fromkeys(candidates))
        self._prune_usage_state(state, candidates)

        if settings.get("randomizeVibe") == "true":
            unused_sources = [
                path for path in candidates
                if not (set(history.get(self._history_key_for_image(path), [])) & vibe_ids)
            ]
            if unused_sources:
                return unused_sources

            sources_with_unused_vibes = [
                path for path in candidates
                if vibe_ids - set(history.get(self._history_key_for_image(path), []))
            ]
            if sources_with_unused_vibes:
                return sources_with_unused_vibes

            self._reset_usage_history(candidates, state)
            return candidates

        vibe_id = settings.get("vibeId", "")
        selected_vibe = next((item for item in vibes if item["id"] == vibe_id), vibes[0])
        unused_sources = [
            path for path in candidates
            if selected_vibe["id"] not in set(history.get(self._history_key_for_image(path), []))
        ]
        if unused_sources:
            never_styled_sources = [
                path for path in unused_sources
                if not (set(history.get(self._history_key_for_image(path), [])) & vibe_ids)
            ]
            return never_styled_sources or unused_sources

        self._reset_usage_history(candidates, state)
        return candidates

    def _unused_vibes_for_source(self, settings, image_path, vibes):
        history = self._load_usage_state()["photos"]
        used_vibes = set(history.get(self._history_key_for_image(image_path), []))
        return [vibe for vibe in vibes if vibe["id"] not in used_vibes]

    def _mark_style_used(self, settings, image_path, vibe):
        state = self._load_usage_state()
        history = state["photos"]
        key = self._history_key_for_image(image_path)
        used_vibes = history.setdefault(key, [])
        if vibe["id"] not in used_vibes:
            used_vibes.append(vibe["id"])
        self._save_usage_state(state)

    def _reset_usage_history(self, current_image_paths, state=None):
        state = state or self._load_usage_state()
        current_keys = {self._history_key_for_image(path) for path in current_image_paths}
        state["photos"] = {
            key: value for key, value in state["photos"].items()
            if key not in current_keys
        }
        self._save_usage_state(state)

    def _prune_usage_state(self, state, current_image_paths):
        current_keys = {self._history_key_for_image(path) for path in current_image_paths}
        pruned = {
            key: value for key, value in state["photos"].items()
            if key in current_keys
        }
        if pruned != state["photos"]:
            state["photos"] = pruned
            self._save_usage_state(state)

    def _load_usage_state(self):
        state_path = self._usage_state_path()
        if not state_path.is_file():
            return {"version": USAGE_STATE_VERSION, "photos": {}}

        try:
            with state_path.open(encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"Could not load AI Photo Stylist usage state, starting fresh: {exc}")
            return {"version": USAGE_STATE_VERSION, "photos": {}}

        if not isinstance(state, dict):
            return {"version": USAGE_STATE_VERSION, "photos": {}}
        history = state.get("photos", {})
        if not isinstance(history, dict):
            history = {}

        clean_history = {}
        for image_key, vibe_ids in history.items():
            if not isinstance(image_key, str):
                continue
            if isinstance(vibe_ids, str):
                vibe_ids = [vibe_ids]
            if not isinstance(vibe_ids, list):
                continue
            clean_history[image_key] = [vibe_id for vibe_id in vibe_ids if isinstance(vibe_id, str)]
        return {"version": USAGE_STATE_VERSION, "photos": clean_history}

    def _save_usage_state(self, state):
        state_path = self._usage_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": USAGE_STATE_VERSION,
            "photos": state.get("photos", {}),
        }
        tmp_path = state_path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp_path, state_path)

    def _remove_legacy_usage_settings(self, settings):
        settings.pop(LEGACY_USAGE_HISTORY_KEY, None)
        settings.pop("lastStyledSourceImagePath", None)
        settings.pop("lastStyledVibeId", None)

    def _history_key_for_image(self, image_path):
        try:
            resolved_path = str(Path(image_path).resolve())
        except OSError:
            resolved_path = str(image_path)
        return hashlib.sha1(resolved_path.encode("utf-8")).hexdigest()[:16]

    def _build_prompt(self, vibe, custom_prompt, orientation="horizontal"):
        composition = "vertical composition, portrait orientation"
        if orientation != "vertical":
            composition = "horizontal composition, landscape orientation"

        prompt_parts = [
            part.replace("{vibe_prompt}", vibe["prompt"]).replace("{composition}", composition)
            for part in self._load_default_prompt_parts()
        ]
        custom_prompt = (custom_prompt or "").strip()
        if custom_prompt:
            prompt_parts.append(custom_prompt)
        return "\n\n".join(prompt_parts)

    def _load_default_prompt_parts(self):
        prompt_path = Path(self.get_plugin_dir(os.path.join("resources", "default-prompt.json")))
        if not prompt_path.is_file():
            return DEFAULT_PROMPT_TEMPLATE["prompt_parts"]

        try:
            with prompt_path.open(encoding="utf-8") as f:
                prompt_template = json.load(f)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid default-prompt.json: {exc}") from exc

        if not isinstance(prompt_template, dict):
            raise RuntimeError("Invalid default-prompt.json: root value must be an object.")

        prompt_parts = prompt_template.get("prompt_parts")
        if not isinstance(prompt_parts, list):
            raise RuntimeError("Invalid default-prompt.json: prompt_parts must be a list.")

        clean_parts = [part.strip() for part in prompt_parts if isinstance(part, str) and part.strip()]
        if not clean_parts:
            raise RuntimeError("Invalid default-prompt.json: prompt_parts must include at least one prompt string.")
        if not any("{vibe_prompt}" in part for part in clean_parts):
            raise RuntimeError("Invalid default-prompt.json: prompt_parts must include {vibe_prompt}.")

        return clean_parts

    def _generate_with_gemini(self, api_key, model, image_path, prompt, dimensions):
        try:
            from google import genai
        except ImportError as exc:
            raise RuntimeError('Google Gemini SDK not installed. Run: pip install "google-genai>=2.3.0"') from exc

        api_key = api_key.encode("ascii", errors="ignore").decode("ascii").strip()
        client = genai.Client(api_key=api_key)
        if not hasattr(client, "interactions"):
            raise RuntimeError('Google Gemini SDK too old for the Interactions API. Run: pip install -U "google-genai>=2.3.0"')

        aspect_ratio = "16:9" if dimensions[0] >= dimensions[1] else "9:16"
        buf = BytesIO()
        with Image.open(image_path) as input_image:
            input_image.convert("RGB").save(buf, format="PNG")
        source_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        buf.close()

        # 影像模型不支援 background interaction（400 invalid_request），
        # 只能同步呼叫並拉長 HTTP timeout 等待生成完成。
        # 生成太久時 Google 的 gateway 會先回 504，屬暫時性錯誤，退避重試。
        interaction = _call_gemini_with_retry(
            lambda: client.interactions.create(
                model=model,
                input=[
                    {"type": "text", "text": prompt},
                    {"type": "image", "data": source_b64, "mime_type": "image/png"},
                ],
                response_format={"type": "image", "aspect_ratio": aspect_ratio},
                timeout=GEMINI_INTERACTION_TIMEOUT_SECONDS,
            )
        )

        status = getattr(interaction, "status", None)
        if status not in (None, "completed"):
            raise RuntimeError(f"Gemini interaction finished with status: {status}")

        output_image = getattr(interaction, "output_image", None)
        data = getattr(output_image, "data", None)
        if data:
            if isinstance(data, str):
                data = base64.b64decode(data)
            image_buf = BytesIO(data)
            image = Image.open(image_buf).convert("RGB").copy()
            image_buf.close()
            return image

        raise RuntimeError("Gemini returned no image in response.")

    def _generate_with_1min(self, api_key: str, model: str, image_path, prompt: str, dimensions: tuple[int, int]) -> Image.Image:
        import requests

        api_key = (api_key or "").encode("ascii", errors="ignore").decode("ascii").strip()
        model = ONE_MIN_MODEL_ALIASES.get(model, model)
        if model not in ONE_MIN_IMAGE_MODELS:
            logger.warning(f"Unknown 1min.ai model '{model}', falling back to {DEFAULT_ONE_MIN_MODEL}")
            model = DEFAULT_ONE_MIN_MODEL

        source_path = self._upload_1min_asset(api_key, image_path)
        prompt_object = self._one_min_editor_prompt_object(model, source_path, prompt, dimensions)

        size_desc = prompt_object.get("size") or prompt_object.get("imageSize")
        if "width" in prompt_object:
            size_desc = f"{prompt_object['width']}x{prompt_object['height']}"
        logger.info(f"Editing image via 1min.ai: model={model}, source={source_path}, size={size_desc or 'default'}")

        def edit_request():
            response = requests.post(
                ONE_MIN_FEATURES_URL,
                headers=_one_min_headers(api_key),
                json={
                    "type": "IMAGE_EDITOR",
                    "model": model,
                    "promptObject": prompt_object,
                },
                timeout=(10, 180),
            )
            _raise_for_1min_status(response, "1min.ai image edit request failed")
            return response

        try:
            resp = _call_1min_with_retry("1min.ai image edit", edit_request, idempotent=False)
        except Exception as e:
            if isinstance(e, RuntimeError):
                raise
            raise RuntimeError(f"1min.ai image edit request failed: {e}") from e

        image_url = _extract_1min_image_url(resp.json())
        if not image_url:
            raise RuntimeError("1min.ai returned no usable image URL.")

        def download():
            response = requests.get(image_url, timeout=(10, 60))
            response.raise_for_status()
            return response

        try:
            r = _call_1min_with_retry("1min.ai image download", download, idempotent=True)
            image = Image.open(BytesIO(r.content)).convert("RGB")
            return image
        except Exception as e:
            raise RuntimeError(f"Failed to download image from 1min.ai ({image_url}): {e}") from e

    def _upload_1min_asset(self, api_key: str, image_path) -> str:
        """Upload the source photo to 1min.ai's Asset API and return its storage path."""
        import requests

        buf = BytesIO()
        with Image.open(image_path) as input_image:
            image = input_image.convert("RGB")
            image.thumbnail((ONE_MIN_UPLOAD_MAX_EDGE, ONE_MIN_UPLOAD_MAX_EDGE))
            image.save(buf, format="JPEG", quality=92)
        buf.seek(0)

        def upload():
            buf.seek(0)
            response = requests.post(
                ONE_MIN_ASSETS_URL,
                headers={"API-KEY": api_key},
                files={"asset": ("source.jpg", buf, "image/jpeg")},
                timeout=(10, 60),
            )
            _raise_for_1min_status(response, "1min.ai asset upload failed")
            return response

        try:
            resp = _call_1min_with_retry("1min.ai asset upload", upload, idempotent=True)
        except Exception as e:
            if isinstance(e, RuntimeError):
                raise
            raise RuntimeError(f"1min.ai asset upload failed: {e}") from e
        finally:
            buf.close()

        payload = resp.json()
        path = ((payload.get("asset") or {}).get("key") or (payload.get("fileContent") or {}).get("path") or "").strip()
        if not path:
            raise RuntimeError("1min.ai asset upload returned no asset path.")
        return path

    def _one_min_editor_prompt_object(self, model: str, source_path: str, prompt: str, dimensions: tuple[int, int]) -> dict:
        w, h = dimensions
        is_horizontal = w >= h
        long_edge, short_edge = 1536, 1024
        width, height = (long_edge, short_edge) if is_horizontal else (short_edge, long_edge)

        if model in ("gemini-3.1-flash-image-preview", "gemini-3-pro-image-preview"):
            return {
                "imageUrl": source_path,
                "prompt": prompt,
                "imageSize": "2K",
                "temperature": 1.0,
                "topP": 0.95,
            }
        if model == "gemini-2.5-flash-image":
            return {
                "imageUrl": source_path,
                "prompt": prompt,
            }
        if model in ("qwen-image-3.0", "qwen-image-3.0-pro"):
            return {
                "imageUrl": source_path,
                "prompt": prompt,
                "n": 1,
                "width": width,
                "height": height,
            }
        # gpt-image-2.5-sunburst, gpt-image-2.5-flare
        return {
            "imageUrl": source_path,
            "prompt": prompt,
            "n": 1,
            "size": f"{width}x{height}",
            "quality": "medium",
            "output_format": "png",
        }

    def _generate_with_openai(self, api_key, model, image_path, prompt, dimensions, quality):
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise RuntimeError("OpenAI SDK not installed. Run: pip install openai") from exc

        api_key = api_key.encode("ascii", errors="ignore").decode("ascii").strip()
        client = OpenAI(api_key=api_key)

        size = self._openai_size_for_model(model, dimensions)
        request_args = {
            "model": model,
            "prompt": prompt,
            "image": self._openai_image_file(image_path),
            "quality": quality,
            "size": size,
        }
        logger.info(f"OpenAI Photo Stylist settings: model={model}, quality={quality}, size={size}")

        try:
            response = client.images.edit(**request_args)
        finally:
            request_args["image"].close()

        return self._openai_response_to_image(response)

    def _openai_response_to_image(self, response):
        image_base64 = getattr(response.data[0], "b64_json", None)
        if image_base64:
            buf = BytesIO(base64.b64decode(image_base64))
            image = Image.open(buf).convert("RGB").copy()
            buf.close()
            return image

        image_url = getattr(response.data[0], "url", None)
        if image_url:
            from utils.http_client import get_http_session
            session = get_http_session()
            download = session.get(image_url, timeout=30)
            download.raise_for_status()
            buf = BytesIO(download.content)
            image = Image.open(buf).convert("RGB").copy()
            buf.close()
            return image

        raise RuntimeError("OpenAI returned no image data.")

    def _openai_image_file(self, image_path):
        buf = BytesIO()
        with Image.open(image_path) as input_image:
            input_image.convert("RGB").save(buf, format="PNG")
        buf.seek(0)
        buf.name = "source.png"
        return buf

    def _openai_size_for_model(self, model, dimensions):
        width, height = dimensions
        if width <= 0 or height <= 0:
            return "1024x1024"

        return self._openai_gpt_image_2_size(width, height)

    def _openai_gpt_image_2_size(self, width, height):
        max_edge = 3840
        min_pixels = 655360
        max_pixels = 8294400
        ratio = width / height

        if ratio > 3:
            width = height * 3
        elif ratio < 1 / 3:
            height = width * 3

        pixels = width * height
        scale = math.sqrt(min_pixels / pixels) if pixels < min_pixels else 1
        if max(width, height) * scale > max_edge:
            scale = max_edge / max(width, height)
        if width * height * scale * scale > max_pixels:
            scale = math.sqrt(max_pixels / (width * height))

        target_w = self._round_up_to_multiple(width * scale, 16)
        target_h = self._round_up_to_multiple(height * scale, 16)

        while target_w * target_h < min_pixels:
            if target_w <= target_h:
                target_w += 16
            else:
                target_h += 16
        while target_w * target_h > max_pixels or max(target_w, target_h) > max_edge:
            if target_w >= target_h and target_w > 16:
                target_w -= 16
            elif target_h > 16:
                target_h -= 16
            else:
                break

        return f"{int(target_w)}x{int(target_h)}"

    @staticmethod
    def _round_up_to_multiple(value, multiple):
        return int(math.ceil(value / multiple) * multiple)

    @staticmethod
    def _normalize_openai_quality(quality):
        quality = (quality or "medium").strip().lower()
        return quality if quality in OPENAI_IMAGE_QUALITIES else "medium"

    def _save_cached_image(self, image, image_path, vibe):
        cached_dir = self._cached_dir()
        cached_dir.mkdir(parents=True, exist_ok=True)

        source_stem = Path(image_path).stem
        source_stem = sanitize_filename(source_stem)[:48] or "photo"
        vibe_id = sanitize_filename(vibe["id"])[:48] or "vibe"
        digest = hashlib.sha1(f"{image_path}:{vibe['id']}:{time.time()}".encode("utf-8")).hexdigest()[:8]
        filename = f"{int(time.time())}_{source_stem}_{vibe_id}_{digest}.png"
        path = cached_dir / filename
        image.convert("RGB").save(path, format="PNG")
        # Made now, while the picture is still decoded, so the settings page
        # never has to read the full PNG back just to show a tile.
        ensure_thumbnail(path, self._cached_thumbnail_dir(), image=image)
        return str(path)

    def _load_random_cached_image(self, dimensions, fit_mode):
        candidates = self._get_cached_image_paths()
        if not candidates:
            return None
        image_path = random.choice(candidates)
        return self.image_loader.from_file(image_path, dimensions, resize=True, fit_mode=fit_mode)

    def _get_cached_image_paths(self):
        return [item["path"] for item in self._get_cached_images()]

    def _add_caption(self, image, image_path, vibe):
        img = image.convert("RGBA") if image.mode != "RGBA" else image
        draw = ImageDraw.Draw(img, "RGBA")
        width, height = img.size
        title = f"{Path(image_path).stem} · {vibe['name']}"

        font_size = max(13, int(height * 0.03))
        try:
            font = get_font("Jost", font_size, "bold")
        except Exception:
            font = ImageFont.load_default()

        padding = max(8, int(height * 0.018))
        max_text_width = width - padding * 2
        bbox = draw.textbbox((0, 0), title, font=font)
        while bbox[2] - bbox[0] > max_text_width and len(title) > 8:
            title = title[:-4] + "..."
            bbox = draw.textbbox((0, 0), title, font=font)

        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        bar_h = text_h + padding * 2
        bar_top = height - bar_h
        draw.rectangle([0, bar_top, width, height], fill=(0, 0, 0, 165))
        draw.text(((width - text_w) // 2, bar_top + padding), title, font=font, fill=(255, 255, 255, 245))
        return img.convert("RGB")

    def _is_valid_upload_path(self, image_path):
        upload_dir = self._upload_dir().resolve()
        try:
            path = Path(image_path).resolve()
        except OSError:
            return False
        return path.is_file() and upload_dir in path.parents and path.suffix.lower() in IMAGE_EXTENSIONS

    def cleanup(self, settings):
        image_paths = settings.get("imageFiles[]", [])
        if isinstance(image_paths, str):
            image_paths = [image_paths]
        for image_path in image_paths:
            if not self._is_valid_upload_path(image_path):
                continue
            try:
                os.remove(image_path)
                logger.info(f"Deleted AI Photo Stylist upload: {image_path}")
            except OSError as exc:
                logger.warning(f"Failed to delete AI Photo Stylist upload {image_path}: {exc}")

    @staticmethod
    def _upload_dir():
        return Path(resolve_path(os.path.join("static", "images", "ai_photo_stylist", "uploads")))

    @staticmethod
    def _cached_dir():
        return Path(resolve_path(os.path.join("static", "images", "ai_photo_stylist", "cached")))

    @staticmethod
    def _cached_thumbnail_dir():
        return AIPhotoStylist._cached_dir() / "thumbs"

    @staticmethod
    def _usage_state_path():
        return Path(resolve_path(os.path.join("static", "images", "ai_photo_stylist", "style_usage.json")))

    @staticmethod
    def _slugify(value):
        value = value.lower()
        value = re.sub(r"[^a-z0-9]+", "_", value)
        return value.strip("_")
