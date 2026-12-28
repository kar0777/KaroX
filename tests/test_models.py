"""What KaroX knows about a model: built-in facts, the user's models.json, learned facts."""

import asyncio
import json

import pytest

from karox6.core.messages import image_payload
from karox6.core.session import Session, SessionConfig
from karox6.models import image_limit, model_info, rejects_images, remember
from karox6.providers.base import ProviderError
from karox6.providers.scripted import ScriptedProvider, Turn


@pytest.mark.parametrize(
    ("model", "vision", "window"),
    [
        ("claude-haiku-5-5", True, None),
        ("claude-sonnet-4-6", True, None),
        ("claude-sonnet-4-5-20250929", True, 200_000),
        ("claude-3-7-sonnet-latest", True, 200_000),
        ("claude-haiku-4-5", True, 200_000),
        ("anthropic/claude-opus-5", True, None),
        ("gpt-5.2", True, None),
        ("gpt-oss-120b", False, None),
        ("gemini-3-pro", True, None),
        ("deepseek-v4.1-flash", True, None),  # V4.1 Flash is multimodal
        ("deepseek-flash", True, None),
        ("deepseek/deepseek-chat:free", None, None),  # re-pointed between models
        ("deepseek-r1-distill", False, None),
        ("Qwen/Qwen3-VL-235B", True, None),
        ("zai-org/GLM-5.3-Flash", None, None),
        ("some-local-model", None, None),
    ],
)
def test_built_in_facts(model, vision, window):
    info = model_info(model)
    assert info.vision is vision
    assert info.context_window == window


def test_the_users_file_and_what_was_learned(tmp_path):
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "models": {
                    "zai-org/GLM-5.3-Flash": {"context_window": 200_000},
                    "my-local-*": {"vision": True, "context_window": "big"},
                    "deepseek-v4.1-flash": {"vision": True},
                }
            }
        )
    )
    glm = model_info("zai-org/GLM-5.3-Flash", tmp_path)
    assert (glm.vision, glm.context_window, glm.source) == (None, 200_000, "user")
    local = model_info("my-local-7b", tmp_path)
    assert (local.vision, local.context_window) == (True, None)  # a bad value is ignored
    assert model_info("deepseek-v4.1-flash", tmp_path).vision is True  # the user wins

    remember(tmp_path, "zai-org/GLM-5.3-Flash", vision=False)
    glm = model_info("zai-org/GLM-5.3-Flash", tmp_path)
    assert (glm.vision, glm.context_window) == (False, 200_000)
    data = json.loads((tmp_path / "models.json").read_text())
    assert data["learned"] == {"zai-org/GLM-5.3-Flash": {"vision": False}}
    assert "my-local-*" in data["models"]  # the user's part is kept as it was
    assert "pictures: no" in glm.describe()
    assert "200k" in glm.describe()


def test_rejects_images():
    assert rejects_images("bad_request", "Model does not support image input")
    assert rejects_images("bad_request", "Invalid content type: image_url")
    assert not rejects_images("bad_request", "max_tokens too large")
    assert not rejects_images("rate_limit", "image quota")
    mistral = "Total number of images exceeds the maximum allowed of 20."
    assert not rejects_images("bad_request", mistral)  # too many is not "takes none"
    assert image_limit("bad_request", mistral) == 20
    assert image_limit("bad_request", "Too many images: at most 5 images per request") == 5
    assert image_limit("bad_request", "image too large (max 5 MB)") is None
    assert image_limit("bad_request", "this model does not support image input") is None
    assert image_limit("bad_request", "too many images; max 5 MB") is None  # a size
    # "takes none" with an unrelated limit in the same message is still "takes none"
    assert rejects_images("bad_request", "image input is unsupported; max tokens is 4096")
    assert not rejects_images("bad_request", "image exceeds the maximum size of 5 MB")


@pytest.mark.parametrize(
    "message",
    [
        "messages.4.content.1.image.source.base64.data: Could not process image",
        "messages.0.content.1.image.source.base64.data: At least one of the image dimensions "
        "exceed max allowed size: 8000 pixels",
        "You uploaded an unsupported image. Please make sure your image has of one the "
        "following formats: ['png', 'jpeg', 'gif', 'webp'].",
        "The image data you provided does not represent a valid image.",
        "messages.0.content.1.image.source.base64: The image was specified using the image/png "
        "media type, but the image appears to be a image/jpeg image",
        "Unable to process input image. Please retry or report",
    ],
)
def test_one_bad_picture_is_left_out_and_the_model_keeps_its_eyes(tmp_path, message):
    refused = ProviderError("bad_request", message)
    provider = ScriptedProvider(
        [
            Turn(calls=[("shot", {})]),
            Turn(calls=[("shot", {})]),
            Turn(error=refused),
            Turn(text="done"),
        ]
    )
    home = tmp_path / "h"
    config = SessionConfig(model="claude-haiku-5-5", workspace=tmp_path, home=home)
    session = Session(config, provider, tools=[_picture_tool(tmp_path)])
    events = _run(session, "look", None)
    assert events[-1].status == "completed"
    assert not (home / "models.json").exists()  # nothing learned about the model
    first, second = [m for m in session.messages if m.images]
    sent = [i["path"] for m in provider.requests[-1].messages for i in m.images]
    assert sent == [i["path"] for i in first.images]  # only the new one is the culprit
    assert "provider refused it" in str(provider.requests[-1].messages)
    assert second.images


def test_a_request_too_large_for_its_pictures_keeps_the_newest(tmp_path, monkeypatch):
    from karox6.core import session as session_mod

    monkeypatch.setattr(session_mod, "BIG_PICTURES", 1)
    refused = ProviderError("bad_request", "Request exceeds the maximum size", status=413)
    provider = ScriptedProvider(
        [Turn(calls=[("shot", {})] * 3), Turn(error=refused), Turn(text="done")]
    )
    config = SessionConfig(model="claude-haiku-5-5", workspace=tmp_path, home=tmp_path / "h")
    events = _run(Session(config, provider, tools=[_picture_tool(tmp_path)]), "look", None)
    assert events[-1].status == "completed"
    assert sum(len(m.images) for m in provider.requests[-1].messages) == 1


def test_the_type_of_a_picture_comes_from_its_bytes(tmp_path):
    path = tmp_path / "photo.png"
    path.write_bytes(b"\xff\xd8\xff\xe0rest")
    payload = image_payload({"path": str(path), "media_type": "image/png"})
    assert payload is not None
    assert payload[0] == "image/jpeg"


def test_a_picture_limit_resends_fewer_and_learns_nothing(tmp_path):
    from karox6.core import session as session_mod

    limit = ProviderError("bad_request", "Total number of images exceeds the maximum allowed of 6.")
    calls = [("shot", {})] * session_mod.MAX_TOOL_PICTURES
    provider = ScriptedProvider(
        [Turn(calls=calls), Turn(calls=calls), Turn(error=limit), Turn(text="done")]
    )
    home = tmp_path / "h"
    config = SessionConfig(model="claude-haiku-5-5", workspace=tmp_path, home=home)
    session = Session(config, provider, tools=[_picture_tool(tmp_path)])
    events = _run(session, "look", None)
    assert events[-1].status == "completed"
    sent = [sum(len(m.images) for m in r.messages) for r in provider.requests]
    assert sent[-1] <= 3  # half the provider's limit after the refusal
    assert any("at most 6 pictures" in getattr(e, "text", "") for e in events)
    assert model_info("claude-haiku-5-5", home).vision is not False  # still sees


def _picture(tmp_path):
    from karox6.tools.screen import encode_png

    path = tmp_path / "shot.png"
    path.write_bytes(encode_png(2, 2, bytes([1, 2, 3]) * 4))
    return [{"path": str(path), "media_type": "image/png"}]


def _run(session, prompt, images):
    async def go():
        return [e async for e in session.run(prompt, images=images)]

    return asyncio.run(go())


def test_a_model_without_vision_gets_a_note_instead_of_the_picture(tmp_path):
    provider = ScriptedProvider([Turn(text="ok")])
    config = SessionConfig(model="deepseek-r1", workspace=tmp_path, home=tmp_path / "h")
    session = Session(config, provider)
    _run(session, "what is this?", _picture(tmp_path))
    sent = provider.requests[0].messages[-1]
    assert sent.images == []
    assert "shot.png" in sent.content
    assert "takes no pictures" in sent.content
    assert session.messages[0].images  # the stored conversation keeps the picture


def test_a_refused_picture_is_learned_and_the_request_sent_again(tmp_path):
    refusal = ProviderError("bad_request", "this model does not support image input", status=400)
    provider = ScriptedProvider([Turn(error=refusal), Turn(text="a cat, I guess")])
    home = tmp_path / "h"
    config = SessionConfig(model="zai-org/GLM-5.3-Flash", workspace=tmp_path, home=home)
    session = Session(config, provider)
    events = _run(session, "what is this?", _picture(tmp_path))
    assert events[-1].status == "completed"
    assert provider.requests[0].messages[-1].images
    assert provider.requests[1].messages[-1].images == []
    assert any(getattr(e, "kind", "") == "no_images" for e in events)
    assert model_info("zai-org/GLM-5.3-Flash", home).vision is False
    assert session.model().source == "learned"

    # a refusal that is not about pictures stays an error
    other = ProviderError("bad_request", "the image field is wrong", status=400)
    config2 = SessionConfig(model="claude-haiku-5-5", workspace=tmp_path, home=home)
    session2 = Session(config2, ScriptedProvider([Turn(error=other)]))
    assert _run(session2, "hi", None)[-1].status == "error"  # no pictures were sent


def _picture_tool(tmp_path):
    from karox6.tools.base import ToolResult

    shot = _picture(tmp_path)[0]["path"]

    class Shot:
        name, description, parameters, read_only = "shot", "take a picture", {}, True

        async def run(self, args, ctx):
            return ToolResult("took a picture", images=[__import__("pathlib").Path(shot)])

    return Shot()


@pytest.mark.parametrize(
    ("model", "shown"),
    # unknown is tried (a refusal is learned and the request goes again without them)
    [("claude-haiku-5-5", True), ("zai-org/GLM-5.3-Flash", True), ("deepseek-r1", False)],
)
def test_tool_pictures_follow_the_results_only_for_a_model_that_sees(tmp_path, model, shown):
    provider = ScriptedProvider([Turn(calls=[("shot", {}), ("shot", {})]), Turn(text="done")])
    config = SessionConfig(model=model, workspace=tmp_path, home=tmp_path / "h")
    session = Session(config, provider, extra_tools=[_picture_tool(tmp_path)])
    assert _run(session, "look", None)[-1].status == "completed"
    sent = provider.requests[1].messages
    roles = [m.role for m in sent]
    stored = [m for m in session.messages if m.role == "tool"]
    assert all(len(m.images) == 1 for m in stored)  # kept in the session either way
    assert all(not m.images for m in sent if m.role == "tool")  # never on the wire there
    if shown:
        assert roles[-3:] == ["tool", "tool", "user"]
        assert len(sent[-1].images) == 2
        assert "pictures from the tool results above: shot" in sent[-1].content
    else:
        assert roles[-2:] == ["tool", "tool"]
        assert not any(m.images for m in sent)


def test_read_of_a_picture_file_attaches_it(tmp_path, ctx):
    from karox6.tools.fs import ReadTool

    path = _picture(ctx.workspace)[0]["path"]
    result = asyncio.run(ReadTool().run({"file_path": path}, ctx))
    assert not result.is_error
    assert "is a picture (image/png" in result.content
    assert [str(p) for p in result.images] == [path]


def test_an_unknown_model_that_refuses_tool_pictures_learns_it(tmp_path):
    refusal = ProviderError("bad_request", "image input is not supported", status=400)
    provider = ScriptedProvider(
        [Turn(calls=[("shot", {})]), Turn(error=refusal), Turn(text="done")]
    )
    home = tmp_path / "h"
    config = SessionConfig(model="some-local-model", workspace=tmp_path, home=home)
    session = Session(config, provider, extra_tools=[_picture_tool(tmp_path)])
    events = _run(session, "look", None)
    assert events[-1].status == "completed"
    assert provider.requests[1].messages[-1].images  # tried: the model may see
    assert not any(m.images for m in provider.requests[2].messages)  # then without them
    assert model_info("some-local-model", home).vision is False


def test_a_refusal_is_learned_for_the_server_that_said_it(tmp_path):
    gateway, vendor = "https://gw.test/v1", "https://api.vendor.test"
    remember(tmp_path, "m-flash", gateway, vision=False)
    assert model_info("m-flash", tmp_path, gateway).vision is False
    assert model_info("m-flash", tmp_path, gateway + "/").source == "learned"
    assert model_info("m-flash", tmp_path, vendor).vision is None  # another route
    assert model_info("m-flash", tmp_path).vision is None
    remember(tmp_path, "m-old", vision=False)  # older KaroX: no server, any route
    assert model_info("m-old", tmp_path, vendor).vision is False


def test_a_conversation_is_shortened_below_the_models_price_step(tmp_path):
    """Haiku 5.5 costs five times as much per token once a prompt is over 100,000 tokens."""

    def threshold(model, **config):
        cfg = SessionConfig(model=model, workspace=tmp_path, home=tmp_path / "home", **config)
        return Session(cfg, ScriptedProvider([]))._threshold()

    for name in ("claude-haiku-5-5", "anthropic/claude-haiku-5.5"):
        assert model_info(name).price_step == 100_000
        assert threshold(name) == 90_000
    assert threshold("claude-sonnet-5-6") == 200_000  # every step reads it all again
    assert threshold("claude-sonnet-5-6", context_window=1_000_000) == 200_000
    assert threshold("claude-sonnet-5-6", context_limit=500_000) == 400_000
    assert (
        model_info("gpt-6.2-sol").price_step == model_info("openai/gpt-5.4").price_step == 272_000
    )
    assert model_info("gpt-5.2").price_step is None
    assert threshold("claude-haiku-4-5") < 160_000  # no step: its window decides
    assert threshold("claude-haiku-5-5", context_window=64_000) < 60_000  # the smaller limit
    assert threshold("claude-haiku-5-5", compact_at_tokens=200_000) == 200_000  # asked for

    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / "models.json").write_text(
        json.dumps({"models": {"my-model": {"price_step": 150_000}, "other": {"price_step": 0}}})
    )
    assert threshold("my-model") == 135_000
    assert threshold("other") == 200_000
