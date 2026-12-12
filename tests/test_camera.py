import shutil
import subprocess

import pytest

from reel_studio import render
from reel_studio.camera import EASE_SECONDS, MAX_ZOOM, Camera, capture_scale


def test_capture_scale_picks_whole_even_frames(monkeypatch):
    monkeypatch.delenv("REEL_CAPTURE_SCALE", raising=False)
    assert capture_scale(1920, 1080) == pytest.approx(4 / 3)
    # 1280 * 4/3 is not whole; 1.5 gives 1920x1080.
    assert capture_scale(1280, 720) == 1.5
    assert capture_scale(1080, 1350) == pytest.approx(4 / 3)
    # Already as large as a 2-core host records smoothly.
    assert capture_scale(2560, 1440) == 1.0


def test_capture_scale_can_be_configured(monkeypatch):
    monkeypatch.setenv("REEL_CAPTURE_SCALE", "1")
    assert capture_scale(1920, 1080) == 1.0
    monkeypatch.setenv("REEL_CAPTURE_SCALE", "2")
    assert capture_scale(1280, 720) == 2.0
    assert capture_scale(1920, 1080) == 1.0  # 3840x2160 is over the cap


def test_output_size_defaults_to_css_size_only_when_scaled():
    assert Camera(1920, 1080, 4 / 3).output_size(None) == (1920, 1080)
    assert Camera(1920, 1080, 4 / 3).output_size((1280, 720)) == (1280, 720)
    assert Camera(1920, 1080, 1.0).output_size(None) is None
    assert Camera(1920, 1080, 4 / 3).physical_size == (2560, 1440)


def test_moves_build_a_keyframe_track():
    camera = Camera(1920, 1080, 4 / 3)
    assert not camera.move(1.0, 1.0)  # already wide
    assert camera.move(2.0, 2.0, 1800, 100)
    zoom, cx, cy = camera.final_state()
    assert (zoom, cx, cy) == (2.0, 1800, 100)
    view = camera.view()
    # Clamped to the page, like zoompan: the frame cannot leave the recording.
    assert view == {"x": 960.0, "y": 0.0, "w": 960.0, "h": 540.0, "zoom": 2.0}
    assert not camera.move(3.0, 2.0, 1800, 100)
    assert camera.move(5.0, 1.0, 10, 10)
    assert camera.final_state() == (1.0, 960.0, 540.0)
    assert camera.state_at(4.0)[0] == 2.0
    assert camera.moves()


def test_zoom_is_clamped_and_same_instant_replaces():
    camera = Camera(1920, 1080)
    camera.move(1.0, 9.0, 960, 540)
    assert camera.final_state()[0] == MAX_ZOOM
    camera.move(1.0, 1.5, 960, 540)
    assert len(camera.keys) == 1
    assert camera.keys[0]["zoom"] == 1.5


def test_follow_pans_only_to_targets_outside_the_frame():
    camera = Camera(1920, 1080)
    assert camera.needs_follow({"x": 0, "y": 0, "width": 10, "height": 10}) is None
    camera.move(0.0, 2.0, 480, 270)  # top-left quarter
    inside = {"x": 400, "y": 250, "width": 100, "height": 40}
    assert camera.needs_follow(inside) is None
    outside = {"x": 1500, "y": 900, "width": 100, "height": 40}
    assert camera.needs_follow(outside) == (1550, 920)
    # Half in frame is not in frame.
    straddling = {"x": 900, "y": 250, "width": 120, "height": 40}
    assert camera.needs_follow(straddling) == (960, 270)


def test_a_wide_target_is_framed_from_its_start():
    camera = Camera(1920, 1080)
    # The test result panel: full width, its words at the left.
    panel = {"x": 330, "y": 640, "width": 1530, "height": 80}
    cx, cy = camera.aim(panel, 2.0)
    view_w = 1920 / 2.0
    assert cx - view_w / 2 < 330 < cx - view_w / 2 + view_w * 0.1  # first words in frame
    assert cy == 680
    # A target that fits is centred.
    assert camera.aim({"x": 100, "y": 100, "width": 200, "height": 50}, 2.0) == (200, 125)


def test_zoompan_is_skipped_without_moves_and_scoped_to_its_segment():
    camera = Camera(1920, 1080, 4 / 3)
    assert camera.zoompan(0.0, 5.0, (1920, 1080)) is None
    camera.move(10.0, 2.0, 1440, 270)
    camera.move(20.0, 1.0)
    # Before the push-in, and well after it pulled back: plain scale.
    assert camera.zoompan(0.0, 9.0, (1920, 1080)) is None
    assert camera.zoompan(30.0, 35.0, (1920, 1080)) is None
    # A segment that starts mid-push-in still eases it.
    mid = camera.zoompan(10.5, 12.0, (1920, 1080))
    assert mid is not None and "10.000" in mid and "s=1920x1080" in mid
    # Held at 2x: a constant zoom, no key of its own.
    held = camera.zoompan(15.0, 18.0, (1920, 1080))
    assert held is not None and "it-" not in held and "2.0000" in held
    # The pull-back at 20 s belongs to the next segment, not this one's padding.
    assert "20.000" not in camera.zoompan(15.0, 20.0, (1920, 1080))
    assert "20.000" in camera.zoompan(20.0, 22.0, (1920, 1080))


def test_camera_round_trips_through_its_file(tmp_path):
    camera = Camera(1920, 1080, 4 / 3)
    camera.move(1.0, 1.5, 300, 200)
    camera.save(tmp_path)
    loaded = Camera.load(tmp_path)
    assert loaded is not None
    assert loaded.keys == camera.keys and loaded.scale == camera.scale
    assert Camera.load(tmp_path / "missing") is None
    (tmp_path / "camera.json").write_text("{not json")
    assert Camera.load(tmp_path) is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_segment_keeps_its_padding_and_renders_the_camera(tmp_path):
    source = tmp_path / "screen.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=320x176:rate=25", "-t", "4", "-pix_fmt", "yuv420p",
         str(source)],
        check=True,
    )
    camera = Camera(240, 132, 4 / 3)
    camera.move(1.2, 2.0, 60, 40)
    segment = render._render_video_segment(
        source, 1.0, 1.0, 1.0 + EASE_SECONDS + 0.5, tmp_path / "segment.mp4",
        camera.output_size(None), camera,
    )
    # The tpad frames used to be cut off by an output-side -t.
    assert render.probe_duration(segment) == pytest.approx(1.5 + EASE_SECONDS, abs=0.08)
    assert render.probe_video_size(segment) == (240, 132)


def test_a_line_of_text_is_framed_from_its_first_word():
    camera = Camera(1920, 1080)
    # "The model answered" just right of a 260 px sidebar.
    line = {"x": 400, "y": 640, "width": 180, "height": 20}
    centred = camera.view((2.0, *camera.aim(line, 2.0)))
    led = camera.view((2.0, *camera.aim(line, 2.0, lead=True)))
    assert centred["x"] < 260  # centred, the sidebar is in the frame
    assert 260 < led["x"] < 400  # led: the sidebar is out, the line opens the frame
    assert led["x"] == pytest.approx(400 - 960 * 0.08)


def test_a_line_is_led_from_the_row_it_sits_in():
    camera = Camera(1920, 1080)
    # "requires approval" in the middle of a row that starts at x 300.
    words = {"x": 700, "y": 400, "width": 100, "height": 16,
             "starts": [{"x": 700, "width": 100}, {"x": 300, "width": 700}, {"x": 256, "width": 1664}]}
    view = camera.view((2.0, *camera.aim(words, 2.0, lead=True)))
    assert view["x"] == pytest.approx(256)  # the content column, as the words fit beside it
    assert view["x"] + view["w"] > 800  # the words are in frame


def test_a_column_start_beats_a_pad_that_reaches_into_the_sidebar():
    camera = Camera(1920, 1080)
    # An invoice number 33 px into a column that starts at the sidebar's edge.
    words = {"x": 289, "y": 600, "width": 160, "height": 16,
             "starts": [{"x": 289, "width": 160}, {"x": 256, "width": 1664}]}
    view = camera.view((2.1, *camera.aim(words, 2.1, lead=True)))
    assert view["x"] == pytest.approx(256)  # not 289 - 8 % of the frame, in the sidebar


def test_the_page_layout_is_no_row_to_lead_from():
    camera = Camera(1920, 1080)
    words = {"x": 400, "y": 640, "width": 180, "height": 20, "starts": [{"x": 0, "width": 1920}]}
    led = camera.view((2.0, *camera.aim(words, 2.0, lead=True)))
    assert led["x"] == pytest.approx(400 - 960 * 0.08)  # the sidebar stays out


def test_a_row_that_puts_the_words_past_the_middle_gives_way_to_their_cell():
    camera = Camera(1920, 1080)
    words = {"x": 800, "y": 400, "width": 100, "height": 16,
             "starts": [{"x": 100, "width": 1500}, {"x": 780, "width": 300}]}
    view = camera.view((2.0, *camera.aim(words, 2.0, lead=True)))
    assert view["x"] == pytest.approx(780)  # the cell, not the row
    middle = (850 - view["x"]) / view["w"]
    assert middle <= 0.6


def test_plan_segments_cuts_the_thinking_time():
    steps = [(10.0, None, 2.0), (40.0, None, 0.0), (41.0, None, 5.0)]
    segments, warnings = render.plan_segments(steps, 100.0)
    assert [s.name for s in segments] == ["lead", "0000", "0001", "0002"]
    assert segments[0].output_duration == 1.0  # lead-in capped
    assert segments[1].output_duration == pytest.approx(2.4)  # narration + tail, not 30 s
    assert segments[2].output_duration == pytest.approx(1.0)  # floor, capped by the next step
    assert segments[3].output_duration == pytest.approx(5.4)
    assert warnings == []
    held, warnings = render.plan_segments([(0.0, None, 3.0), (1.0, None, 0.0)], 5.0)
    assert held[0].source_duration == 1.0 and held[0].output_duration == pytest.approx(3.4)
    assert warnings[0]["needed_seconds"] == 3.0


def test_a_shot_ends_where_the_next_action_began_and_holds_its_last_frame():
    """A step's offset is when its action settled; the screen changed when the
    action began. Without the cut, the MS Learn shot ran into heise.de loading
    white, and the PII proof into the fresh chat page typed offscreen (Sluss
    take 5, 2026-11-03)."""
    steps = [(10.0, None, 6.0), (30.0, None, 2.0)]
    plain, _ = render.plan_segments(steps, 60.0, lead_in=False)
    assert plain[0].source_duration == pytest.approx(6.4)
    # The offscreen goto began at 14 s and settled at 30 s; the cut at 9 s is
    # this shot's own action and does not count.
    cut, warnings = render.plan_segments(steps, 60.0, lead_in=False, cuts=[9.0, 14.0])
    assert cut[0].source_duration == pytest.approx(4.0)
    assert cut[0].output_duration == pytest.approx(6.4)  # the line plays on over the last frame
    assert warnings == []  # held on purpose, not a step that ran out of footage
    assert cut[1].source_duration == pytest.approx(2.4)


def test_the_start_of_an_action_is_taken_after_its_line_is_synthesized():
    # TTS runs before the browser action, so the screen starts changing after
    # it; the cut taken at the top of act fell seconds early.
    import inspect
    from reel_studio.engine import BrowserSession

    source = inspect.getsource(BrowserSession.act)
    started = source.index("action_started_at = time.monotonic() - self.t0")
    assert source.index("clip = await synthesize(") < started < source.index("action_type = action.type")
    assert "self.timeline_cuts.append(action_started_at)" in source


def test_the_length_estimate_is_the_render_plan_not_the_clock():
    from types import SimpleNamespace
    from reel_studio.engine import BrowserSession
    from reel_studio.render import CARD_DURATION, RenderConfig

    fake = SimpleNamespace(
        timeline=[(10.0, None, 2.0), (400.0, None, 3.0)],
        render_config=RenderConfig(title="T", title_at="card", cta_url="https://example.com"),
        timeline_floors=[1.0, 1.0], timeline_speeds=[1.0, 1.0], timeline_glides=[None, None],
        timeline_cards=[False, False], timeline_cuts=[], timeline_hidden=[],
        offscreen_first=False,
    )
    estimate = BrowserSession.estimated_length(fake, 800.0)
    assert estimate == pytest.approx(1.0 + 2.4 + 3.4 + 2 * CARD_DURATION)


def test_a_shot_moves_the_camera_where_its_footage_starts():
    """The move is keyed to the step's video offset (after the action settled),
    not to when the act call began: that stretch is cut from the video, and a
    push-in eased there reached the video as a jump."""
    import inspect
    from reel_studio.engine import BrowserSession

    source = inspect.getsource(BrowserSession.act)
    applied = source.index("self.camera.move(offset, *self.pending_shot")
    assert applied > source.index("offset = action_completed_at")


def test_a_new_page_cuts_to_wide_instead_of_easing():
    camera = Camera(1920, 1080, 4 / 3)
    camera.move(10.0, 2.0, 400, 300)
    camera.move(20.0, 1.0, ease=0.0)
    assert camera.keys[-1]["ease"] == 0.0
    assert "ease" not in camera.keys[0]
    expression = camera.zoompan(19.5, 21.0, (1920, 1080))
    assert "/0.001," in expression  # a step, not a one-second ease
    assert "/1.000," not in expression.split("20.000")[1].split(")")[0]


def test_quiet_steps_are_short_and_the_lead_in_can_go():
    steps = [(5.0, None, 0.0), (10.0, None, 0.0), (20.0, None, 2.0)]
    segments, _ = render.plan_segments(steps, 60.0, floors=[1.0, render.QUIET_FLOOR, 1.0])
    assert [round(s.output_duration, 2) for s in segments] == [1.0, 1.4, 0.6, 2.4]
    no_lead, _ = render.plan_segments(steps, 60.0, lead_in=False)
    assert no_lead[0].name == "0000"


def test_a_move_can_take_its_own_time_and_a_time_lapse_runs_the_clock_faster():
    camera = Camera(1920, 1080)
    assert camera.move(1.0, 2.0, 960, 540, ease=2.5)
    assert camera.keys[-1]["ease"] == 2.5
    normal = camera.zoompan(0.0, 10.0, (1920, 1080))
    fast = camera.zoompan(0.0, 10.0, (1920, 1080), speed=4.0)
    assert "(0.000+it)" in normal and "it*4.0000" in fast


def test_a_portrait_video_of_a_phone_layout_is_captured_at_full_size():
    # 4:5 for LinkedIn: the panel's phone layout is 720 CSS pixels wide, and
    # the video should be 1080x1350 without upscaling (2026-10-12).
    from reel_studio.camera import capture_scale
    assert capture_scale(720, 900, (1080, 1350)) == 1.5
    assert capture_scale(720, 900) == 4 / 3  # unchanged without an output
    assert capture_scale(720, 900, (1080, 1000)) == 4 / 3  # not the same aspect: ignored
    assert capture_scale(1920, 1080, (1280, 720)) == 4 / 3  # downscaling as before


def test_output_size_larger_than_the_page_must_keep_its_aspect():
    from reel_studio.server import _resolve_output_size
    assert _resolve_output_size("1080x1350", 720, 900) == (1080, 1350)
    assert _resolve_output_size("1280x720", 1920, 1080) == (1280, 720)
    import pytest
    with pytest.raises(ValueError):
        _resolve_output_size("1080x1000", 720, 900)
    with pytest.raises(ValueError):
        _resolve_output_size("2160x2700", 720, 900)


def test_quiet_and_offscreen_steps_do_not_move_the_camera():
    # Take 15: quiet clicks on the phone layout's menu button whipped the
    # camera to the corner and back.
    import inspect
    from reel_studio.engine import BrowserSession
    source = inspect.getsource(BrowserSession.act)
    assert source.count("not (action.quiet or action.offscreen)") >= 2


def test_focus_text_prefers_the_page_content_over_its_sidebar():
    # Take 17: focus_text "reel-studio" pushed in on the sidebar entry, not
    # the reel-studio card, because the sidebar came first in the document.
    playwright = pytest.importorskip("playwright.async_api")
    import asyncio
    from types import SimpleNamespace
    from reel_studio.engine import BrowserSession

    html = """<body style="display:flex;margin:0">
      <aside class="sidebar" style="width:200px"><a href="#">reel-studio</a><a href="#">lobby</a></aside>
      <main><h1>Fleet</h1><div class="card"><h3 id="card">reel-studio</h3></div></main></body>"""

    async def run():
        async with playwright.async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as exc:  # no browser in this environment
                pytest.skip(f"chromium unavailable: {exc}")
            page = await browser.new_page()
            await page.set_content(html)
            target = await BrowserSession._visible_text_target(SimpleNamespace(page=page), "reel-studio")
            chosen = await target.evaluate("(el) => el.id")
            only = await BrowserSession._visible_text_target(SimpleNamespace(page=page), "lobby")
            only_tag = await only.evaluate("(el) => el.tagName")
            await browser.close()
            return chosen, only_tag

    chosen, only_tag = asyncio.run(run())
    assert chosen == "card"
    assert only_tag == "A"  # a text only in the sidebar is still found there


def test_the_pointer_is_nudged_off_a_link_after_a_click():
    # Take 20: the pointer left on a card's link put Chrome's address bubble
    # under the closing close-up.
    playwright = pytest.importorskip("playwright.async_api")
    import asyncio
    from reel_studio.engine import _POINTER_PARK_JS

    html = """<body style="margin:0"><a id="l" href="https://example.com/x"
      style="position:absolute;left:100px;top:100px;width:200px;height:60px;display:block">card</a>
      <p style="position:absolute;left:100px;top:300px">text</p></body>"""

    async def run():
        async with playwright.async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {exc}")
            page = await browser.new_page(viewport={"width": 800, "height": 600})
            await page.set_content(html)
            spot = await page.evaluate(_POINTER_PARK_JS, [200, 130])
            off_link = await page.evaluate(_POINTER_PARK_JS, [500, 400])
            await browser.close()
            return spot, off_link

    spot, off_link = asyncio.run(run())
    assert off_link is None  # not on a link: the pointer stays where it is
    x, y = spot
    assert not (100 <= x <= 300 and 100 <= y <= 160)  # off the link
    assert ((x - 200) ** 2 + (y - 130) ** 2) ** 0.5 <= 60  # and close by
