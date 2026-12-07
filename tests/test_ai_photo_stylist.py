"""Tests for the AI Photo Stylist plugin."""

from io import BytesIO
from unittest.mock import MagicMock
import zipfile
import json
from pathlib import Path

import pytest
from PIL import Image


AI_PHOTO_STYLIST_CONFIG = {
    "id": "ai_photo_stylist",
    "display_name": "AI Photo Stylist",
    "class": "AIPhotoStylist",
}


def assert_valid_image(img, expected_size=None):
    assert isinstance(img, Image.Image)
    assert img.size[0] > 0 and img.size[1] > 0
    if expected_size:
        assert img.size == expected_size


def _create_test_image(path, size=(120, 80), color="blue"):
    image = Image.new("RGB", size, color)
    image.save(path)


@pytest.fixture
def plugin(monkeypatch, tmp_path):
    from plugins.ai_photo_stylist.ai_photo_stylist import AIPhotoStylist

    upload_dir = tmp_path / "uploads"
    cached_dir = tmp_path / "cached"
    usage_state_path = tmp_path / "style_usage.json"
    upload_dir.mkdir()
    cached_dir.mkdir()

    monkeypatch.setattr(AIPhotoStylist, "_upload_dir", staticmethod(lambda: upload_dir))
    monkeypatch.setattr(AIPhotoStylist, "_cached_dir", staticmethod(lambda: cached_dir))
    monkeypatch.setattr(AIPhotoStylist, "_usage_state_path", staticmethod(lambda: usage_state_path))
    instance = AIPhotoStylist(AI_PHOTO_STYLIST_CONFIG)
    instance._test_upload_dir = upload_dir
    instance._test_cached_dir = cached_dir
    instance._test_usage_state_path = usage_state_path
    return instance


def _write_usage_state(plugin, photos):
    plugin._test_usage_state_path.write_text(
        json.dumps({"version": 1, "photos": photos}),
        encoding="utf-8",
    )


def _read_usage_state(plugin):
    return json.loads(plugin._test_usage_state_path.read_text(encoding="utf-8"))


def test_loads_user_vibe_pic_format(plugin):
    vibes = plugin._load_vibes()
    assert vibes
    assert {"id", "name", "prompt"} <= set(vibes[0].keys())
    assert vibes[0]["name"] == "浮世繪風格 (Ukiyo-e)"


def test_vibe_prompts_do_not_hardcode_display_orientation(plugin):
    prompts = " ".join(vibe["prompt"].lower() for vibe in plugin._load_vibes())
    assert "horizontal composition" not in prompts
    assert "landscape orientation" not in prompts
    assert "vertical composition" not in prompts
    assert "portrait orientation" not in prompts


def test_settings_template_includes_cached_image_count(plugin):
    _create_test_image(plugin._test_cached_dir / "first.png")
    _create_test_image(plugin._test_cached_dir / "second.jpg")
    (plugin._test_cached_dir / ".gitignore").write_text("*\n", encoding="utf-8")
    (plugin._test_cached_dir / "notes.txt").write_text("not an image\n", encoding="utf-8")

    template = plugin.generate_settings_template()

    assert template["cached_image_count"] == 2
    assert [item["name"] for item in template["cached_images"]] == ["first.png", "second.jpg"]


def test_settings_template_points_tiles_at_the_thumbnail_route(plugin):
    _create_test_image(plugin._test_upload_dir / "source.png")
    _create_test_image(plugin._test_cached_dir / "cached.png")

    template = plugin.generate_settings_template()

    upload_url = template["available_images"][0]["thumbnail_url"]
    cached_url = template["cached_images"][0]["thumbnail_url"]
    assert upload_url.startswith("/plugin/ai_photo_stylist/thumbnail/upload/source.png?v=")
    assert cached_url.startswith("/plugin/ai_photo_stylist/thumbnail/cached/cached.png?v=")


def test_saving_a_cached_image_also_writes_its_thumbnail(plugin):
    path = plugin._save_cached_image(
        Image.new("RGB", (1600, 1200), "red"), "/photos/source.jpg", {"id": "ukiyo"}
    )

    thumbs = list((plugin._test_cached_dir / "thumbs").glob("*.jpg"))
    assert [t.stem for t in thumbs] == [Path(path).stem]
    with Image.open(thumbs[0]) as thumb:
        assert max(thumb.size) == 320
    # The thumbs folder must not show up as a cached image itself.
    assert [item["path"] for item in plugin._get_cached_images()] == [path]


def test_missing_gemini_key_raises(plugin, mock_device_config, tmp_path):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = None

    with pytest.raises(RuntimeError, match="Google Gemini API Key"):
        plugin.generate_image({"imageFiles[]": [str(img_path)]}, mock_device_config)


def test_missing_openai_key_raises(plugin, mock_device_config, tmp_path):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = None

    with pytest.raises(RuntimeError, match="OpenAI API Key"):
        plugin.generate_image({
            "provider": "openai",
            "imageFiles[]": [str(img_path)],
        }, mock_device_config)


def test_missing_1min_key_raises(plugin, mock_device_config, tmp_path):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = None

    with pytest.raises(RuntimeError, match="1min.ai API Key"):
        plugin.generate_image({
            "provider": "1min",
            "imageFiles[]": [str(img_path)],
        }, mock_device_config)


def test_generate_image_uses_1min_provider(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "one-min-key"
    plugin._generate_with_1min = MagicMock(return_value=Image.new("RGB", (1024, 640), "blue"))
    plugin._generate_with_gemini = MagicMock()
    plugin._generate_with_openai = MagicMock()

    img = plugin.generate_image({
        "provider": "1min",
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "oneMinImageModel": "qwen-image-3.0",
        "fitMode": "fit",
    }, mock_device_config)

    assert_valid_image(img, (800, 480))
    mock_device_config.load_env_key.assert_called_with("ONE_MIN_AI_API_KEY")
    plugin._generate_with_1min.assert_called_once()
    args = plugin._generate_with_1min.call_args.args
    assert args[0] == "one-min-key"
    assert args[1] == "qwen-image-3.0"
    assert args[2] == str(img_path)
    plugin._generate_with_gemini.assert_not_called()
    plugin._generate_with_openai.assert_not_called()


def test_generate_image_uses_nano_banana_2_1_by_default(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))

    plugin.generate_image({
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "fitMode": "fit",
    }, mock_device_config)

    assert plugin._generate_with_gemini.call_args.args[1] == "gemini-nano-banana-2.1"


def test_generate_image_maps_legacy_gemini_models(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))

    plugin.generate_image({
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "geminiImageModel": "gemini-3.1-flash-image",
        "fitMode": "fit",
    }, mock_device_config)
    assert plugin._generate_with_gemini.call_args.args[1] == "gemini-nano-banana-2.1"

    plugin.generate_image({
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "geminiImageModel": "gemini-2.5-flash-image",
        "fitMode": "fit",
    }, mock_device_config)
    assert plugin._generate_with_gemini.call_args.args[1] == "gemini-3.1-flash-lite-image"

    plugin.generate_image({
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "geminiImageModel": "gemini-3-pro-image",
        "fitMode": "fit",
    }, mock_device_config)
    assert plugin._generate_with_gemini.call_args.args[1] == "gemini-3-pro-image"


def test_generate_image_caches_success(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))

    img = plugin.generate_image({
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "fitMode": "fit",
    }, mock_device_config)

    assert_valid_image(img, (800, 480))
    cached = list(plugin._test_cached_dir.glob("*.png"))
    assert len(cached) == 1
    prompt = plugin._generate_with_gemini.call_args.args[3]
    assert "horizontal composition, landscape orientation" in prompt
    assert "vertical composition, portrait orientation" not in prompt


def test_build_prompt_uses_external_default_prompt(plugin):
    prompt = plugin._build_prompt(
        {"prompt": "vivid folk art portrait"},
        "",
        orientation="vertical",
    )

    assert prompt.startswith("vivid folk art portrait\n\n")
    assert "vertical composition, portrait orientation" in prompt
    assert "spirit of their likeness" in prompt
    assert "never stretch or squash the people" in prompt
    assert "readable lettering" in prompt
    assert "limited tonal range" not in prompt


def test_custom_vibe_prompt_overrides_selected_vibe(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))

    img = plugin.generate_image({
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "customVibePrompt": "bold woodblock portrait with flat ink shapes",
        "fitMode": "fit",
    }, mock_device_config)

    assert_valid_image(img, (800, 480))
    args = plugin._generate_with_gemini.call_args.args
    assert args[3].startswith("bold woodblock portrait with flat ink shapes")
    state = _read_usage_state(plugin)["photos"]
    used_vibes = state[plugin._history_key_for_image(img_path)]
    assert len(used_vibes) == 1
    assert used_vibes[0].startswith("custom_")


def test_generate_image_uses_openai_provider(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "openai-key"
    plugin._generate_with_openai = MagicMock(return_value=Image.new("RGB", (1024, 640), "green"))
    plugin._generate_with_gemini = MagicMock()

    img = plugin.generate_image({
        "provider": "openai",
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "openaiImageModel": "gpt-image-2",  # legacy id, migrated to Flare
        "openaiImageQuality": "high",
        "fitMode": "fit",
    }, mock_device_config)

    assert_valid_image(img, (800, 480))
    mock_device_config.load_env_key.assert_called_with("OPEN_AI_SECRET")
    plugin._generate_with_openai.assert_called_once()
    args = plugin._generate_with_openai.call_args.args
    assert args[1] == "gpt-image-2.5-flare"
    assert args[5] == "high"
    plugin._generate_with_gemini.assert_not_called()


def test_generation_error_uses_cached_fallback(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    cached_path = plugin._test_cached_dir / "fallback.png"
    _create_test_image(img_path)
    _create_test_image(cached_path, size=(300, 200), color="red")
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(side_effect=RuntimeError("Gemini down"))

    img = plugin.generate_image({
        "imageFiles[]": [str(img_path)],
        "vibeId": plugin._load_vibes()[0]["id"],
        "fitMode": "fit",
    }, mock_device_config)

    assert_valid_image(img, (800, 480))


def test_generation_error_without_cache_raises(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(side_effect=RuntimeError("Gemini down"))

    with pytest.raises(RuntimeError, match="Gemini down"):
        plugin.generate_image({"imageFiles[]": [str(img_path)]}, mock_device_config)


def test_rejects_non_plugin_upload_path(plugin, mock_device_config, tmp_path):
    img_path = tmp_path / "outside.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "gemini-key"

    with pytest.raises(RuntimeError, match="Invalid source photo path"):
        plugin.generate_image({"sourceImagePath": str(img_path)}, mock_device_config)


def test_random_photo_and_vibe(plugin, mock_device_config):
    first = plugin._test_upload_dir / "first.png"
    second = plugin._test_upload_dir / "second.png"
    _create_test_image(first)
    _create_test_image(second)
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))

    img = plugin.generate_image({
        "imageFiles[]": [str(first), str(second)],
        "randomizePhoto": "true",
        "randomizeVibe": "true",
    }, mock_device_config)

    assert_valid_image(img, (800, 480))


def test_random_photo_can_serve_cached_image_without_gemini(plugin, mock_device_config, monkeypatch):
    cached = plugin._test_cached_dir / "cached.png"
    _create_test_image(cached, size=(300, 200), color="red")
    mock_device_config.load_env_key.return_value = None
    plugin._generate_with_gemini = MagicMock()

    monkeypatch.setattr(
        "plugins.ai_photo_stylist.ai_photo_stylist.random.choice",
        lambda candidates: str(cached),
    )

    img = plugin.generate_image({
        "randomizePhoto": "true",
        "includeCachedInRandom": "true",
        "fitMode": "fit",
    }, mock_device_config)

    assert_valid_image(img, (800, 480))
    mock_device_config.load_env_key.assert_not_called()
    plugin._generate_with_gemini.assert_not_called()


def test_random_photo_prefers_never_styled_upload(plugin, mock_device_config, monkeypatch):
    first = plugin._test_upload_dir / "first.png"
    second = plugin._test_upload_dir / "second.png"
    _create_test_image(first)
    _create_test_image(second)
    vibes = plugin._load_vibes()
    settings = {
        "imageFiles[]": [str(first), str(second)],
        "randomizePhoto": "true",
        "randomizeVibe": "true",
    }
    _write_usage_state(plugin, {
        plugin._history_key_for_image(first): [vibes[0]["id"]],
    })
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.ai_photo_stylist.random.choice",
        lambda candidates: candidates[0],
    )

    img = plugin.generate_image(settings, mock_device_config)

    assert_valid_image(img, (800, 480))
    assert _read_usage_state(plugin)["photos"][plugin._history_key_for_image(second)]


def test_random_vibe_prefers_unused_style_for_source(plugin, mock_device_config, monkeypatch):
    source = plugin._test_upload_dir / "source.png"
    _create_test_image(source)
    vibes = plugin._load_vibes()
    settings = {
        "imageFiles[]": [str(source)],
        "randomizeVibe": "true",
    }
    _write_usage_state(plugin, {
        plugin._history_key_for_image(source): [vibes[0]["id"]],
    })
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.ai_photo_stylist.random.choice",
        lambda candidates: candidates[0],
    )

    img = plugin.generate_image(settings, mock_device_config)

    assert_valid_image(img, (800, 480))
    assert _read_usage_state(plugin)["photos"] == {
        plugin._history_key_for_image(source): [vibes[0]["id"], vibes[1]["id"]],
    }


def test_random_photo_prefers_sources_with_unused_styles(plugin, mock_device_config, monkeypatch):
    first = plugin._test_upload_dir / "first.png"
    second = plugin._test_upload_dir / "second.png"
    _create_test_image(first)
    _create_test_image(second)
    vibe_ids = [vibe["id"] for vibe in plugin._load_vibes()]
    settings = {
        "imageFiles[]": [str(first), str(second)],
        "randomizePhoto": "true",
        "randomizeVibe": "true",
    }
    _write_usage_state(plugin, {
        plugin._history_key_for_image(first): list(vibe_ids),
        plugin._history_key_for_image(second): [vibe_ids[0]],
    })
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.ai_photo_stylist.random.choice",
        lambda candidates: candidates[0],
    )

    img = plugin.generate_image(settings, mock_device_config)

    assert_valid_image(img, (800, 480))
    state = _read_usage_state(plugin)["photos"]
    assert state[plugin._history_key_for_image(second)] == [vibe_ids[0], vibe_ids[1]]


def test_random_photo_resets_history_after_all_combinations_used(plugin, mock_device_config, monkeypatch):
    first = plugin._test_upload_dir / "first.png"
    second = plugin._test_upload_dir / "second.png"
    _create_test_image(first)
    _create_test_image(second)
    vibe_ids = [vibe["id"] for vibe in plugin._load_vibes()]
    settings = {
        "imageFiles[]": [str(first), str(second)],
        "randomizePhoto": "true",
        "randomizeVibe": "true",
    }
    _write_usage_state(plugin, {
        plugin._history_key_for_image(first): list(vibe_ids),
        plugin._history_key_for_image(second): list(vibe_ids),
    })
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.ai_photo_stylist.random.choice",
        lambda candidates: candidates[0],
    )

    img = plugin.generate_image(settings, mock_device_config)

    assert_valid_image(img, (800, 480))
    assert _read_usage_state(plugin)["photos"] == {
        plugin._history_key_for_image(first): [vibe_ids[0]],
    }


def test_generation_error_does_not_mark_style_used(plugin, mock_device_config):
    source = plugin._test_upload_dir / "source.png"
    cached = plugin._test_cached_dir / "fallback.png"
    _create_test_image(source)
    _create_test_image(cached, size=(300, 200), color="red")
    settings = {
        "imageFiles[]": [str(source)],
        "randomizeVibe": "true",
    }
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(side_effect=RuntimeError("Gemini down"))

    img = plugin.generate_image(settings, mock_device_config)

    assert_valid_image(img, (800, 480))
    assert not plugin._test_usage_state_path.exists()
    assert "lastStyledVibeId" not in settings


def test_generate_image_removes_legacy_usage_settings(plugin, mock_device_config):
    source = plugin._test_upload_dir / "source.png"
    _create_test_image(source)
    settings = {
        "imageFiles[]": [str(source)],
        "styleUsageHistory": {"legacy": ["vibe"]},
        "lastStyledSourceImagePath": "old-source",
        "lastStyledVibeId": "old-vibe",
    }
    mock_device_config.load_env_key.return_value = "gemini-key"
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (640, 360), "green"))

    img = plugin.generate_image(settings, mock_device_config)

    assert_valid_image(img, (800, 480))
    assert "styleUsageHistory" not in settings
    assert "lastStyledSourceImagePath" not in settings
    assert "lastStyledVibeId" not in settings


def test_vertical_orientation(plugin, mock_device_config):
    img_path = plugin._test_upload_dir / "source.png"
    _create_test_image(img_path)
    mock_device_config.load_env_key.return_value = "gemini-key"
    mock_device_config.get_config.side_effect = lambda key=None, default=None: (
        "vertical" if key == "orientation" else default
    )
    plugin._generate_with_gemini = MagicMock(return_value=Image.new("RGB", (360, 640), "green"))

    img = plugin.generate_image({"imageFiles[]": [str(img_path)]}, mock_device_config)

    assert_valid_image(img, (480, 800))
    prompt = plugin._generate_with_gemini.call_args.args[3]
    assert "vertical composition, portrait orientation" in prompt
    assert "horizontal composition, landscape orientation" not in prompt


def test_openai_size_selection(plugin):
    gpt_image_2_size = plugin._openai_size_for_model("gpt-image-2.5-sunburst", (800, 480))
    width, height = [int(part) for part in gpt_image_2_size.split("x")]
    assert width % 16 == 0
    assert height % 16 == 0
    assert 655360 <= width * height <= 8294400
    assert max(width, height) <= 3840
    assert width > height


def test_openai_quality_normalization(plugin):
    assert plugin._normalize_openai_quality("high") == "high"
    assert plugin._normalize_openai_quality("AUTO") == "auto"
    assert plugin._normalize_openai_quality("invalid") == "medium"


def test_cleanup_only_removes_plugin_uploads(plugin, tmp_path):
    inside = plugin._test_upload_dir / "inside.png"
    outside = tmp_path / "outside.png"
    _create_test_image(inside)
    _create_test_image(outside)

    plugin.cleanup({"imageFiles[]": [str(inside), str(outside)]})

    assert not inside.exists()
    assert outside.exists()


def test_download_cached_images_zip(client, monkeypatch, tmp_path):
    cached_dir = tmp_path / "cached"
    cached_dir.mkdir()
    _create_test_image(cached_dir / "first.png")
    _create_test_image(cached_dir / "second.jpg")
    (cached_dir / "notes.txt").write_text("not an image\n", encoding="utf-8")

    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._cached_dir",
        lambda: str(cached_dir),
    )

    resp = client.get("/plugin/ai_photo_stylist/download_cached")

    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    with zipfile.ZipFile(BytesIO(resp.data)) as zf:
        assert sorted(zf.namelist()) == ["first.png", "second.jpg"]


def test_download_single_cached_image(client, monkeypatch, tmp_path):
    cached_dir = tmp_path / "cached"
    cached_dir.mkdir()
    _create_test_image(cached_dir / "first.png")

    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._cached_dir",
        lambda: str(cached_dir),
    )

    resp = client.get("/plugin/ai_photo_stylist/download_cached/first.png")

    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert "first.png" in resp.headers["Content-Disposition"]


def test_download_single_cached_image_rejects_path_traversal(client, monkeypatch, tmp_path):
    cached_dir = tmp_path / "cached"
    cached_dir.mkdir()
    _create_test_image(cached_dir / "first.png")

    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._cached_dir",
        lambda: str(cached_dir),
    )

    resp = client.get("/plugin/ai_photo_stylist/download_cached/../first.png")

    assert resp.status_code == 400


def test_delete_cached_image_does_not_update_upload_settings(client, monkeypatch, mock_device_config, tmp_path):
    upload_dir = tmp_path / "uploads"
    cached_dir = tmp_path / "cached"
    upload_dir.mkdir()
    cached_dir.mkdir()
    cached_file = cached_dir / "cached.png"
    _create_test_image(cached_file)

    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._upload_dir",
        lambda: str(upload_dir),
    )
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._cached_dir",
        lambda: str(cached_dir),
    )

    resp = client.post(
        "/plugin/ai_photo_stylist/delete_image",
        json={"file_path": str(cached_file)},
    )

    assert resp.status_code == 200
    assert not cached_file.exists()
    mock_device_config.update_value.assert_not_called()


def test_upload_ai_photo_stylist_image_saves_thumbnail(client, monkeypatch, tmp_path):
    upload_dir = tmp_path / "uploads"
    cached_dir = tmp_path / "cached"
    thumb_dir = upload_dir / "thumbs"
    upload_dir.mkdir()
    cached_dir.mkdir()
    thumb_dir.mkdir()

    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._upload_dir",
        lambda: str(upload_dir),
    )
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._cached_dir",
        lambda: str(cached_dir),
    )
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._thumb_dir",
        lambda: str(thumb_dir),
    )

    original = BytesIO()
    Image.new("RGB", (120, 80), "blue").save(original, format="PNG")
    original.seek(0)
    thumbnail = BytesIO()
    Image.new("RGB", (40, 30), "green").save(thumbnail, format="JPEG")
    thumbnail.seek(0)

    resp = client.post(
        "/plugin/ai_photo_stylist/upload_image",
        data={
            "file": (original, "source.png"),
            "thumbnail": (thumbnail, "source.jpg"),
        },
        content_type="multipart/form-data",
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert (upload_dir / "source.png").exists()
    assert (thumb_dir / "source.jpg").exists()
    assert "thumbnail_url" in data


def test_delete_upload_image_removes_thumbnail(client, monkeypatch, mock_device_config, tmp_path):
    upload_dir = tmp_path / "uploads"
    cached_dir = tmp_path / "cached"
    thumb_dir = upload_dir / "thumbs"
    upload_dir.mkdir()
    cached_dir.mkdir()
    thumb_dir.mkdir()
    upload_file = upload_dir / "source.png"
    thumb_file = thumb_dir / "source.jpg"
    _create_test_image(upload_file)
    _create_test_image(thumb_file, size=(40, 30), color="green")
    mock_device_config.get_config.return_value = {"imageFiles[]": [str(upload_file)]}

    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._upload_dir",
        lambda: str(upload_dir),
    )
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._cached_dir",
        lambda: str(cached_dir),
    )
    monkeypatch.setattr(
        "plugins.ai_photo_stylist.api._thumb_dir",
        lambda: str(thumb_dir),
    )

    resp = client.post(
        "/plugin/ai_photo_stylist/delete_image",
        json={"file_path": str(upload_file)},
    )

    assert resp.status_code == 200
    assert not upload_file.exists()
    assert not thumb_file.exists()


def test_extract_1min_image_url():
    from plugins.ai_photo_stylist.ai_photo_stylist import _extract_1min_image_url

    # 1. temporaryUrl
    assert _extract_1min_image_url({"aiRecord": {"temporaryUrl": "https://example.com/temp.png"}}) == "https://example.com/temp.png"

    # 2. full url in resultObject list
    payload_list_full = {
        "aiRecord": {
            "aiRecordDetail": {
                "resultObject": ["https://cdn.example.com/image.png"]
            }
        }
    }
    assert _extract_1min_image_url(payload_list_full) == "https://cdn.example.com/image.png"

    # 3. relative path in resultObject list
    payload_list_rel = {
        "aiRecord": {
            "aiRecordDetail": {
                "resultObject": ["generated/output_123.png"]
            }
        }
    }
    assert _extract_1min_image_url(payload_list_rel) == "https://asset.1min.ai/generated/output_123.png"

    # 4. relative path as string
    payload_str_rel = {
        "aiRecord": {
            "aiRecordDetail": {
                "resultObject": "generated/output_456.png"
            }
        }
    }
    assert _extract_1min_image_url(payload_str_rel) == "https://asset.1min.ai/generated/output_456.png"


def test_generate_with_1min_uploads_source_and_edits(plugin, monkeypatch):
    import requests

    posts = []
    mock_img_bytes = BytesIO()
    Image.new("RGB", (1536, 1024), "purple").save(mock_img_bytes, format="PNG")
    src_path = plugin._test_upload_dir / "source_1min.png"
    _create_test_image(src_path)

    class MockResponse:
        def __init__(self, body=None, content=b""):
            self._body = body
            self.content = content

        def raise_for_status(self):
            pass

        def json(self):
            return self._body

    def mock_post(url, headers=None, json=None, files=None, timeout=None):
        posts.append({"url": url, "headers": headers, "json": json, "files": files})
        if files is not None:
            return MockResponse({"asset": {"key": "images/source.jpg"}})
        return MockResponse({"aiRecord": {"temporaryUrl": "https://asset.1min.ai/test_img.png"}})

    def mock_get(url, timeout=None):
        return MockResponse(content=mock_img_bytes.getvalue())

    monkeypatch.setattr(requests, "post", mock_post)
    monkeypatch.setattr(requests, "get", mock_get)

    def edit_call(model, dims=(800, 480)):
        posts.clear()
        img = plugin._generate_with_1min("test-key", model, src_path, "sample prompt", dims)
        assert_valid_image(img)
        upload, edit = posts
        assert upload["url"] == "https://api.1min.ai/api/assets"
        assert upload["files"]["asset"][2] == "image/jpeg"
        assert edit["url"] == "https://api.1min.ai/api/features"
        assert edit["json"]["type"] == "IMAGE_EDITOR"
        assert edit["json"]["promptObject"]["imageUrl"] == "images/source.jpg"
        assert edit["json"]["promptObject"]["prompt"] == "sample prompt"
        return edit["json"]

    # 1. Gemini preview model
    payload = edit_call("gemini-3.1-flash-image-preview")
    assert payload["model"] == "gemini-3.1-flash-image-preview"
    assert payload["promptObject"]["imageSize"] == "2K"

    # 2. Qwen Image 3.0 with vertical dimensions
    payload = edit_call("qwen-image-3.0-pro", (480, 800))
    assert payload["model"] == "qwen-image-3.0-pro"
    assert (payload["promptObject"]["width"], payload["promptObject"]["height"]) == (1024, 1536)

    # 3. GPT-image model with horizontal dimensions
    payload = edit_call("gpt-image-2.5-sunburst")
    assert payload["model"] == "gpt-image-2.5-sunburst"
    assert payload["promptObject"]["size"] == "1536x1024"
    assert payload["promptObject"]["quality"] == "medium"

    # 4. Retired GPT Image 1/2 and removed Grok ids fall back to the default Flare model
    assert edit_call("gpt-image-1")["model"] == "gpt-image-2.5-flare"
    assert edit_call("grok-2-image-1212")["model"] == "gpt-image-2.5-flare"

    # 5. Legacy Gemini 2.5 Flash id maps to 1min.ai's editor id
    assert edit_call("gemini-2-5-flash-image")["model"] == "gemini-2.5-flash-image"


class _FakeGeminiError(Exception):
    """Stands in for google-genai's APIError, which carries the HTTP status on .code."""

    def __init__(self, code, message="boom"):
        super().__init__(f"{code} {message}")
        self.code = code


def test_gemini_retries_transient_server_errors(monkeypatch):
    from plugins.ai_photo_stylist import ai_photo_stylist as mod

    slept = []
    monkeypatch.setattr(mod.time, "sleep", lambda s: slept.append(s))
    attempts = []

    def create():
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise _FakeGeminiError(504, "Gateway Timeout")
        return "interaction"

    assert mod._call_gemini_with_retry(create) == "interaction"
    assert len(attempts) == 3
    assert slept == list(mod.GEMINI_RETRY_BACKOFF_SECONDS)


def test_gemini_gives_up_after_max_attempts(monkeypatch):
    from plugins.ai_photo_stylist import ai_photo_stylist as mod

    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    attempts = []

    def create():
        attempts.append(1)
        raise _FakeGeminiError(504, "Gateway Timeout")

    with pytest.raises(_FakeGeminiError):
        mod._call_gemini_with_retry(create)
    assert len(attempts) == mod.GEMINI_MAX_ATTEMPTS


def test_gemini_does_not_retry_client_errors(monkeypatch):
    from plugins.ai_photo_stylist import ai_photo_stylist as mod

    monkeypatch.setattr(mod.time, "sleep", lambda s: pytest.fail("must not back off on 4xx"))
    attempts = []

    def create():
        attempts.append(1)
        raise _FakeGeminiError(400, "invalid_request")

    with pytest.raises(_FakeGeminiError):
        mod._call_gemini_with_retry(create)
    assert len(attempts) == 1


def test_gemini_retries_sdk_server_error_without_status_code(monkeypatch):
    from plugins.ai_photo_stylist import ai_photo_stylist as mod

    class ServerError(Exception):
        pass

    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    attempts = []

    def create():
        attempts.append(1)
        if len(attempts) < 2:
            raise ServerError("upstream unavailable")
        return "interaction"

    assert mod._call_gemini_with_retry(create) == "interaction"
    assert len(attempts) == 2


def _patch_api_dirs(monkeypatch, tmp_path):
    upload_dir = tmp_path / "uploads"
    cached_dir = tmp_path / "cached"
    upload_dir.mkdir()
    cached_dir.mkdir()
    monkeypatch.setattr("plugins.ai_photo_stylist.api._upload_dir", lambda: str(upload_dir))
    monkeypatch.setattr("plugins.ai_photo_stylist.api._cached_dir", lambda: str(cached_dir))
    monkeypatch.setattr("plugins.ai_photo_stylist.api._thumb_dir", lambda: str(upload_dir / "thumbs"))
    return upload_dir, cached_dir


@pytest.mark.parametrize("kind", ["upload", "cached"])
def test_thumbnail_route_makes_a_small_preview_on_first_use(client, monkeypatch, tmp_path, kind):
    upload_dir, cached_dir = _patch_api_dirs(monkeypatch, tmp_path)
    source_dir = upload_dir if kind == "upload" else cached_dir
    _create_test_image(source_dir / "big.png", size=(2400, 1600))

    resp = client.get(f"/plugin/ai_photo_stylist/thumbnail/{kind}/big.png?v=1")

    assert resp.status_code == 200
    assert resp.mimetype == "image/jpeg"
    assert "max-age" in resp.headers["Cache-Control"]
    with Image.open(BytesIO(resp.data)) as thumb:
        assert thumb.size == (320, 213)
    assert (source_dir / "thumbs" / "big.jpg").is_file()


def test_thumbnail_route_rebuilds_a_preview_older_than_its_source(client, monkeypatch, tmp_path):
    import os

    upload_dir, _ = _patch_api_dirs(monkeypatch, tmp_path)
    (upload_dir / "thumbs").mkdir()
    stale = upload_dir / "thumbs" / "photo.jpg"
    _create_test_image(stale, size=(10, 10), color="green")
    os.utime(stale, (1, 1))
    _create_test_image(upload_dir / "photo.png", size=(640, 640))

    resp = client.get("/plugin/ai_photo_stylist/thumbnail/upload/photo.png")

    with Image.open(BytesIO(resp.data)) as thumb:
        assert thumb.size == (320, 320)


@pytest.mark.parametrize("path, status", [
    ("/plugin/ai_photo_stylist/thumbnail/upload/../secret.png", 400),
    ("/plugin/ai_photo_stylist/thumbnail/upload/notes.txt", 400),
    ("/plugin/ai_photo_stylist/thumbnail/other/a.png", 404),
    ("/plugin/ai_photo_stylist/thumbnail/upload/missing.png", 404),
])
def test_thumbnail_route_rejects_bad_requests(client, monkeypatch, tmp_path, path, status):
    _patch_api_dirs(monkeypatch, tmp_path)
    assert client.get(path).status_code == status


def test_delete_cached_image_removes_its_thumbnail(client, monkeypatch, mock_device_config, tmp_path):
    _, cached_dir = _patch_api_dirs(monkeypatch, tmp_path)
    cached_file = cached_dir / "cached.png"
    _create_test_image(cached_file)
    (cached_dir / "thumbs").mkdir()
    thumb_file = cached_dir / "thumbs" / "cached.jpg"
    _create_test_image(thumb_file)

    resp = client.post("/plugin/ai_photo_stylist/delete_image", json={"file_path": str(cached_file)})

    assert resp.status_code == 200
    assert not thumb_file.exists()


def test_upload_without_browser_thumbnail_returns_thumbnail_route(client, monkeypatch, tmp_path):
    _patch_api_dirs(monkeypatch, tmp_path)
    original = BytesIO()
    Image.new("RGB", (120, 80), "blue").save(original, format="PNG")
    original.seek(0)

    resp = client.post(
        "/plugin/ai_photo_stylist/upload_image",
        data={"file": (original, "source.png")},
        content_type="multipart/form-data",
    )

    assert resp.get_json()["thumbnail_url"].startswith("/plugin/ai_photo_stylist/thumbnail/upload/source.png?v=")


def _dns_error():
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    reason = NewConnectionError(None, "Failed to resolve 'api.1min.ai'")
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/api/assets", reason=reason))


def _http_error_response(status):
    import requests

    resp = MagicMock()
    resp.status_code = status
    err = requests.exceptions.HTTPError(f"{status} Error")
    err.response = resp
    resp.raise_for_status.side_effect = err
    resp.json.return_value = {}
    return resp


def _ok_response(body=None):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = body
    return resp


@pytest.fixture
def source_1min(plugin):
    path = plugin._test_upload_dir / "source_retry.png"
    _create_test_image(path)
    return path


@pytest.fixture
def sleeps(monkeypatch):
    import plugins.ai_photo_stylist.ai_photo_stylist as module

    recorded = []
    monkeypatch.setattr(module.time, "sleep", recorded.append)
    return recorded


def test_1min_upload_retries_dns_failure_then_succeeds(plugin, source_1min, sleeps, monkeypatch):
    import requests

    calls = []

    def fake_post(url, **kwargs):
        kwargs["files"]["asset"][1].read()  # consume the buffer like a real upload
        calls.append(url)
        if len(calls) == 1:
            raise _dns_error()
        return _ok_response({"asset": {"key": "images/source.jpg"}})

    monkeypatch.setattr(requests, "post", fake_post)

    assert plugin._upload_1min_asset("key", source_1min) == "images/source.jpg"
    assert len(calls) == 2
    assert sleeps == [2]


def test_1min_upload_gives_up_after_max_attempts(plugin, source_1min, sleeps, monkeypatch):
    import requests

    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        raise _dns_error()

    monkeypatch.setattr(requests, "post", fake_post)

    with pytest.raises(RuntimeError, match="asset upload failed"):
        plugin._upload_1min_asset("key", source_1min)
    assert len(calls) == 4
    assert sleeps == [2, 6, 15]


def test_1min_upload_does_not_retry_client_errors(plugin, source_1min, sleeps, monkeypatch):
    import requests

    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        return _http_error_response(400)

    monkeypatch.setattr(requests, "post", fake_post)

    with pytest.raises(RuntimeError, match="asset upload failed"):
        plugin._upload_1min_asset("key", source_1min)
    assert len(calls) == 1
    assert sleeps == []


def _edit_flow_post(edit_results, edit_calls):
    def fake_post(url, **kwargs):
        if kwargs.get("files") is not None:
            kwargs["files"]["asset"][1].read()
            return _ok_response({"asset": {"key": "images/source.jpg"}})
        edit_calls.append(url)
        result = edit_results[len(edit_calls) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    return fake_post


def test_1min_edit_retries_dns_failure_and_gateway_errors(plugin, source_1min, sleeps, monkeypatch):
    import requests

    png = BytesIO()
    Image.new("RGB", (64, 64), "green").save(png, format="PNG")
    download = _ok_response()
    download.content = png.getvalue()

    edit_calls = []
    results = [
        _dns_error(),
        _http_error_response(503),
        _ok_response({"aiRecord": {"temporaryUrl": "https://asset.1min.ai/out.png"}}),
    ]
    monkeypatch.setattr(requests, "post", _edit_flow_post(results, edit_calls))
    monkeypatch.setattr(requests, "get", lambda url, **kw: download)

    img = plugin._generate_with_1min("key", "gpt-image-2.5-flare", source_1min, "prompt", (800, 480))

    assert_valid_image(img)
    assert len(edit_calls) == 3
    assert sleeps == [2, 6]


def test_1min_edit_does_not_retry_read_timeout(plugin, source_1min, sleeps, monkeypatch):
    # The request may already have been accepted (and billed); retrying could double-charge.
    import requests

    edit_calls = []
    monkeypatch.setattr(
        requests, "post", _edit_flow_post([requests.exceptions.ReadTimeout("slow")], edit_calls)
    )

    with pytest.raises(RuntimeError, match="image edit request failed"):
        plugin._generate_with_1min("key", "gpt-image-2.5-flare", source_1min, "prompt", (800, 480))
    assert len(edit_calls) == 1
    assert sleeps == []
