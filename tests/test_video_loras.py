import re
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
import json

import video_loras as vl
from test_loras import login
from test_rapid_v23 import studio
from video_workflow import build_video_workflow

ADMIN = "/admin/video-loras"
NAME = "ltx25/a.safetensors"


def adapter():
    header = json.dumps({"layer.lora_" + part + ".weight":
                         {"dtype": "F32", "shape": [1, 1], "data_offsets": [i, i + 4]}
                         for part, i in (("A", 0), ("B", 4))}).encode()
    header += b" " * (-len(header) % 8)
    return len(header).to_bytes(8, "little") + header + bytes(8)


@pytest.fixture
def ui(studio, monkeypatch, tmp_path):
    root = tmp_path / "adapters"
    root.mkdir()
    monkeypatch.setattr(vl, "ROOT", root)
    monkeypatch.setattr(studio, "VIDEO_ENABLED", True)
    with TestClient(studio.app) as client:
        assert client.get(ADMIN).status_code == 403
        login(client)
        token = re.search('name="csrf_token" value="([^"]+)"', client.get(ADMIN).text)[1]
        yield client, token


def test_upload_permissions_and_atomic_publish(ui, studio):
    client, token = ui
    url = ADMIN + "?upload=a.safetensors"
    headers = {"x-csrf-token": token}
    assert client.post(url, content=adapter()).status_code == 403
    assert client.post(url, headers=headers, content=adapter()).status_code == 200
    assert NAME in client.get("/videos").text
    assert client.post(url, headers=headers, content=adapter()).status_code == 400
    assert (vl.ROOT / "a.safetensors").read_bytes() == adapter()
    with studio.db() as conn:
        conn.execute("UPDATE users SET is_admin=0")
    assert client.get(ADMIN).status_code == 403
    assert client.post(url, headers=headers, content=adapter()).status_code == 403


@pytest.mark.parametrize("filename", ["../a.safetensors", "file.pt", "bad.safetensors"])
def test_bad_upload(ui, filename):
    client, token = ui
    response = client.post(ADMIN, params={"upload": filename},
                           headers={"x-csrf-token": token}, content=b"invalid")
    assert response.status_code == 400
    assert not list(vl.ROOT.iterdir())


def test_settings_and_stale_selection(ui, studio):
    client, token = ui
    (vl.ROOT / "a.safetensors").write_bytes(adapter())
    data = dict(csrf_token=token, filename=NAME, trigger="sunlight", strength="0.35")
    assert client.post(ADMIN, data=data).status_code == 200
    assert NAME not in client.get("/videos").text
    job = dict(csrf_token=token, prompt="boat", generation_job_id=uuid.uuid4().hex, lora=NAME)
    assert client.post("/video-jobs", data=job).status_code == 400
    client.post(ADMIN, data=dict(data, enabled="on"))
    assert vl.catalog(studio.db)[NAME] == dict(trigger="sunlight", strength=0.35, enabled=True)
    assert "sunlight" in client.get("/videos").text
    assert client.post(ADMIN, data=dict(data, strength="nan")).status_code == 400


def test_combined_job(ui, studio, monkeypatch):
    client, token = ui
    other = "ltx25/b.safetensors"
    for name in (NAME, other):
        (vl.ROOT / name[6:]).write_bytes(adapter())
        client.post(ADMIN, data=dict(csrf_token=token, filename=name, enabled="on",
                                     trigger="sunlight", strength="0.4"))
    render = AsyncMock()
    async def simulate(*args, **kwargs):
        args[-2].write_bytes(b"test")
    render.side_effect = simulate
    monkeypatch.setattr(studio, "render_video", render)
    monkeypatch.setattr(studio, "send_video_webhook", AsyncMock())
    job = dict(csrf_token=token, prompt="boat", generation_job_id=uuid.uuid4().hex,
               lora=[NAME, other])
    job["weight:" + NAME] = "0.75"
    assert client.post("/video-jobs", data=job).status_code == 202
    args = render.call_args.args
    assert args[0] == "boat, sunlight"
    assert args[4] == [(NAME, 0.75), (other, 0.4)]
    graph = build_video_workflow(*args[:5])
    second = graph[graph["15"]["inputs"]["model"][0]]["inputs"]
    first = graph[second["model"][0]]["inputs"]
    assert second["lora_name"] == other and second["strength_model"] == 0.4
    assert first == dict(model=["1", 0], lora_name=NAME, strength_model=0.75)
    assert build_video_workflow("boat", 3, "landscape")["15"]["inputs"]["model"] == ["1", 0]


@pytest.mark.parametrize("duration,quality,width,height", [
    (8, "detail", 960, 544), (12, "standard", 640, 384),
])
def test_video_dimensions_and_audio(duration, quality, width, height):
    graph = build_video_workflow("boat", duration, "landscape", quality=quality)
    assert graph["8"]["inputs"] == dict(width=width, height=height, length=duration * 24 + 1, batch_size=1)
    assert graph["12"]["inputs"]["frames_number"] == duration * 24 + 1


def test_video_options_checked_before_queue(ui):
    client, token = ui
    data = dict(csrf_token=token, prompt="boat", generation_job_id=uuid.uuid4().hex)
    for bad in (dict(duration=12, quality="detail"), dict(duration=30),
                dict(prompt_expansion="invalid"), dict(quality="invalid")):
        assert client.post("/video-jobs", data=dict(data, **bad)).status_code == 400


def test_video_expansion_preserves_triggers_and_checks_rules(ui, studio, monkeypatch, tmp_path):
    import asyncio
    from generation_progress import GenerationJob
    rewrite = AsyncMock(return_value="A boat moving across a pond")
    monkeypatch.setattr(studio, "rewrite_prompt", rewrite)
    checked = []
    monkeypatch.setattr(studio, "blocked_match", lambda text: checked.append(text) or "blocked")
    job = GenerationJob(uuid.uuid4().hex, 1)
    with pytest.raises(ValueError, match="blocked"):
        asyncio.run(studio.render_video("boat", 8, "landscape", None, [], tmp_path / "out.mp4",
                                        job, expansion="heretic", triggers=["sunlight"]))
    assert rewrite.call_args.kwargs["video_seconds"] == 8
    assert checked == ["A boat moving across a pond, sunlight"]
