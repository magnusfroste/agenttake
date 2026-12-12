"""A long take with a live agent: Hermes Fortnox take 1 (2026-12-12).

Hermes booked a receipt and showed it on its own screen while the film waited
on three approval cards. The take ran 48 minutes of recording, and five things
broke on the way to a 49 s film: the join hung, the failed finish left the
recording unreachable, a time-lapse swallowed the steps hidden after it, a
wait's ms held the picture even sped up, and an explicit zoom came out lower.
"""
from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest

from reel_studio import render


def test_a_time_lapse_ends_at_the_first_hidden_step_after_it():
    steps = [(10.0, None, 0.0), (1000.0, None, 0.0)]
    segments, _ = render.plan_segments(steps, 1100.0, speeds=[12.0, 1.0], lead_in=False, hidden=[70.0, 500.0])
    lapse = segments[0]
    assert lapse.speed == 12.0
    assert lapse.source_duration == pytest.approx(60.0)
    # Without hidden steps it runs on to the next step in the video, as before.
    segments, _ = render.plan_segments(steps, 1100.0, speeds=[12.0, 1.0], lead_in=False)
    assert segments[0].source_duration == pytest.approx(990.0)


def test_a_time_lapse_wait_holds_its_line_not_its_ms():
    from reel_studio.server import step_hold_seconds

    lapse = {"action_type": "wait", "speed": 10.0, "annotation_seconds": 10.0}
    assert step_hold_seconds(lapse, 0.0) == 0.0
    assert step_hold_seconds(lapse, 3.5) == 3.5
    held = {"action_type": "wait", "speed": 1.0, "annotation_seconds": 10.0}
    assert step_hold_seconds(held, 3.5) == 10.0


def test_an_explicit_zoom_on_a_big_element_is_kept_and_centred():
    from reel_studio.engine import BrowserSession

    frame = types.SimpleNamespace(width=1280, height=720)
    canvas = {"x": 473.0, "y": 137.0, "width": 800.0, "height": 500.0}
    fitted = BrowserSession._above_band(frame, canvas, 1.6)
    kept = BrowserSession._above_band(frame, canvas, 1.6, keep=True)
    assert fitted[0] < 1.3
    assert kept[0] == 1.6 and kept[1] == pytest.approx(873.0)


@pytest.fixture()
def studio(tmp_path, monkeypatch):
    monkeypatch.setenv("REEL_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("REEL_DB_PATH", str(tmp_path / "long.db"))
    from reel_studio import server, store

    store.init_schema()
    return server, store


class _FailingSession:
    def __init__(self, directory: Path):
        self.directory = directory

    async def finish(self) -> Path:
        raise RuntimeError("ffmpeg hung on the join")


def test_a_failed_render_keeps_the_recording_editable(studio, tmp_path):
    server, store = studio
    folder = tmp_path / "s-long"
    folder.mkdir()
    (folder / "screen.mp4").write_bytes(b"recording")
    store.create_session("s-long", "https://example.com/", "en-US-JennyNeural", 1280, 720, str(folder))
    session = _FailingSession(folder)
    server.sessions["s-long"] = session
    job = server.FinishJob("s-long", folder, 0)
    result = asyncio.run(server._render_and_publish(job, session))
    assert result["ok"] is False and "rerender" in result["hint"]
    assert "s-long" not in server.sessions
    stored = store.get_session("s-long")
    assert stored["status"] == "error" and stored["video_path"] == str(folder / "video.mp4")
    editable, error = server._editable_session("s-long")
    assert error is None and editable["id"] == "s-long"
    answer = asyncio.run(server.finish("s-long"))
    assert answer["error"]["type"] == "render_failed"


def test_a_failed_render_without_a_recording_is_not_kept(studio, tmp_path):
    server, store = studio
    folder = tmp_path / "s-empty"
    folder.mkdir()
    store.create_session("s-empty", "https://example.com/", "en-US-JennyNeural", 1280, 720, str(folder))
    session = _FailingSession(folder)
    result = asyncio.run(server._render_and_publish(server.FinishJob("s-empty", folder, 0), session))
    assert "hint" not in result
    assert server._editable_session("s-empty")[1]["error"]["type"] == "session_not_finished"
