import json
import shutil
import subprocess
from pathlib import Path

import pytest

from reel_studio import render


def test_card_text_wraps_long_titles_to_readable_lines():
    lines = render.wrap_card_text(
        "FlowWink: See the Signal. Move the Business.", max_chars=28
    )
    assert lines == ["FlowWink: See the Signal.", "Move the Business."]
    assert all(len(line) <= 28 for line in lines)


def test_card_text_keeps_short_text_on_one_line():
    assert render.wrap_card_text("Short title", max_chars=28) == ["Short title"]


def test_card_text_breaks_where_the_author_wrote_a_newline():
    lines = render.wrap_card_text("Liteit & Autoversio\nPrivata agenter för känslig data", max_chars=28)
    assert lines == ["Liteit & Autoversio", "Privata agenter för känslig", "data"]
    assert render.wrap_card_text("Liteit & Autoversio\nPrivat AI för känslig data", max_chars=28) == [
        "Liteit & Autoversio", "Privat AI för känslig data"]
    assert render.wrap_card_text("Utan API.\nBara skärmen.", max_chars=28) == ["Utan API.", "Bara skärmen."]
    assert render.wrap_card_text("One\n\nTwo", max_chars=28) == ["One", "Two"]




def _run_ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args], check=True)


def _has_stream(path, stream_type: str) -> bool:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", f"{stream_type}:0",
            "-show_entries", "stream=codec_type",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return bool(result.stdout.strip())


def _video_codec(path) -> str:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _audio_codec(path) -> str:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture
def media_dir(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required for render smoke tests")
    if not Path(render.FONT_PATH).is_file():
        pytest.skip(f"title-card font is missing: {render.FONT_PATH}")
    source = tmp_path / "input.mp4"
    clip_one = tmp_path / "clip-one.m4a"
    clip_two = tmp_path / "clip-two.m4a"
    _run_ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:d=6",
        "-pix_fmt", "yuv420p", "-c:v", "libx264", str(source),
    )
    _run_ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=300:duration=1.2",
        "-c:a", "aac", str(clip_one),
    )
    _run_ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
        "-c:a", "aac", str(clip_two),
    )
    return source, clip_one, clip_two


def _assert_playable(path) -> None:
    assert path.is_file()
    assert _video_codec(path) == "h264"
    assert _has_stream(path, "a")
    assert _audio_codec(path) == "aac"
    assert render.probe_duration(path) > 0


def test_render_paths(media_dir, tmp_path):
    source, clip_one, clip_two = media_dir
    steps = [(0.5, clip_one, 1.2), (3.0, clip_two, 1.0)]

    segmented = tmp_path / "segmented.mp4"
    body = render.segmented_render(source, steps, segmented)
    _assert_playable(segmented)
    assert body.duration > 0
    assert render.probe_video_size(segmented) == (640, 360)

    continuous = tmp_path / "continuous.mp4"
    render.mux_narration(
        source,
        [(offset, clip) for offset, clip, _ in steps],
        continuous,
    )
    _assert_playable(continuous)

    carded = tmp_path / "carded.mp4"
    carded_result = render.segmented_render(
        source,
        steps,
        carded,
        config=render.RenderConfig(
            title="Demo",
            title_at="card",
            subtitle="Sub",
            accent="#123456",
            cta_url="https://example.com",
            cta_text="Learn more",
            music="subtle",
        ),
    )
    _assert_playable(carded)
    assert carded_result.duration >= body.duration + 5.0
    assert render.probe_video_size(carded) == (640, 360)

    no_cards = tmp_path / "no-cards.mp4"
    render.segmented_render(source, steps, no_cards, config=render.RenderConfig())
    _assert_playable(no_cards)

    rerendered = tmp_path / "rerendered.mp4"
    render.rerender_narration(
        source,
        [(offset, clip) for offset, clip, _ in steps],
        rerendered,
    )
    _assert_playable(rerendered)


def _clip(path, colour, seconds=1.0, size="320x176"):
    _run_ffmpeg("-f", "lavfi", "-i", f"color=c={colour}:s={size}:r=25:d={seconds}",
                "-pix_fmt", "yuv420p", str(path))
    return path


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_transitions_cut_on_a_new_page_and_dissolve_a_jump(tmp_path):
    a = _clip(tmp_path / "a.mp4", "black")
    b = _clip(tmp_path / "b.mp4", "black")
    c = _clip(tmp_path / "c.mp4", "white")
    d = _clip(tmp_path / "d.mp4", "gray")
    pages = ["https://x/1", "https://x/1", "https://x/1", "https://x/2"]
    choices = render.choose_transitions([a, b, c, d], pages, tmp_path)
    assert choices[0] == 0.0  # nothing visible changed: a cut
    assert choices[1] == render.TIME_DISSOLVE  # black to white on one page
    assert choices[2] == 0.0  # a new page: a cut, however different


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_smooth_assembly_overlaps_and_keeps_the_narration(tmp_path):
    a = _clip(tmp_path / "a.mp4", "black", 2.0)
    b = _clip(tmp_path / "b.mp4", "white", 2.0)
    voice = tmp_path / "voice.m4a"
    _run_ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(voice))
    out = tmp_path / "out.mp4"
    config = render.RenderConfig(title="T", title_at="card", cta_url="https://example.com")
    render._assemble_smooth([a, b], ["p", "p"], [None, voice], out, (320, 176), config, tmp_path)
    expected = (render.CARD_DURATION + 2 + 2 + render.CARD_DURATION
                - render.CARD_FADE - render.TIME_DISSOLVE - render.CARD_FADE)
    assert render.probe_duration(out) == pytest.approx(expected, abs=0.15)
    assert _has_stream(out, "a")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_film_of_many_parts_is_joined_in_batches_to_the_same_length(tmp_path, monkeypatch):
    """81 parts in one pass hung ffmpeg at a guest's 512 processes (Hermes
    Fortnox take 1, 2026-12-12): batches must land every part where one pass
    would have put it."""
    colours = ["black", "white", "gray", "red", "blue"]
    paths = [_clip(tmp_path / f"p{number}.mp4", colour, 1.0) for number, colour in enumerate(colours)]
    pages = ["p"] * len(paths)
    config = render.RenderConfig()
    one = render._assemble_smooth(paths, pages, [None] * 5, tmp_path / "one.mp4", (320, 176), config, tmp_path)
    monkeypatch.setattr(render, "JOIN_BATCH", 2)
    batched = render._assemble_smooth(paths, pages, [None] * 5, tmp_path / "batched.mp4", (320, 176), config, tmp_path)
    assert batched == one
    assert (tmp_path / "join-002.mp4").exists() and not (tmp_path / "join-003.mp4").exists()
    assert render.probe_duration(tmp_path / "batched.mp4") == pytest.approx(
        render.probe_duration(tmp_path / "one.mp4"), abs=0.08)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_hero_card_is_built_on_a_still_from_the_video(tmp_path):
    video = _clip(tmp_path / "v.mp4", "teal", 1.0, "640x360")
    config = render.RenderConfig(title="Hero", cta_url="https://example.com")
    first, last = render.card_backgrounds(config, video, video, tmp_path)
    assert first is not None and last is not None
    card = tmp_path / "card.mp4"
    render._card(card, 640, 360, "#3b82f6", [("Hero", 36)], first)
    assert render.probe_duration(card) == pytest.approx(render.CARD_DURATION, abs=0.1)
    assert render.probe_video_size(card) == (640, 360)
    solid = render.RenderConfig(title="Hero", title_background="solid")
    assert render.card_backgrounds(solid, video, video, tmp_path) == (None, None)


def test_only_public_https_images_are_fetched():
    assert not render._public_https("http://example.com/a.png")
    assert not render._public_https("https://127.0.0.1/a.png")
    assert not render._public_https("https://localhost/a.png")
    assert not render._public_https("file:///etc/passwd")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
@pytest.mark.parametrize("transitions", ["smooth", "cuts"])
def test_the_render_records_where_each_part_landed(tmp_path, transitions):
    source = _clip(tmp_path / "screen.mp4", "teal", 6.0)
    config = render.RenderConfig(title="T", title_at="card", cta_url="https://example.com", transitions=transitions,
                                 title_background="solid")
    out = tmp_path / "video.mp4"
    result = render.segmented_render(source, [(1.0, None, 1.5), (3.0, None, 1.0)], out, (320, 176), config)
    kinds = [p["kind"] for p in result.timeline]
    assert kinds == ["intro", "lead", "step", "step", "outro"]
    assert [p["step"] for p in result.timeline if p["kind"] == "step"] == [0, 1]
    starts = [p["start"] for p in result.timeline]
    assert starts == sorted(starts) and result.timeline[-1]["start"] < result.duration
    parts = render.write_storyboard(tmp_path, out, result.timeline)
    assert all((tmp_path / "storyboard" / p["frame"]).is_file() for p in parts)
    assert render.read_storyboard(tmp_path) == parts


def test_a_time_lapse_keeps_all_its_footage_sped_up():
    steps = [(0.0, None, 0.0), (1.0, None, 0.0), (21.0, None, 2.0)]
    plain, _ = render.plan_segments(steps, 25.0, lead_in=False)
    fast, _ = render.plan_segments(steps, 25.0, lead_in=False, speeds=[1, 8, 1])
    # As recorded, the wait is cut to the step's floor; as a time-lapse all
    # twenty seconds are shown, eight times faster.
    assert plain[1].source_duration < 20
    assert fast[1].source_duration == pytest.approx(20.0)
    assert fast[1].output_duration == pytest.approx(2.5)
    assert fast[1].speed == 8
    # A line longer than the sped-up footage still gets its time.
    narrated, _ = render.plan_segments([(0.0, None, 6.0), (4.0, None, 0.0)], 8.0, lead_in=False, speeds=[4, 1])
    assert narrated[0].output_duration >= 6.0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_time_lapse_segment_lasts_its_planned_length(tmp_path):
    source = _clip(tmp_path / "s.mp4", "teal", 8.0)
    out = render._render_video_segment(source, 0.0, 8.0, 2.0, tmp_path / "seg.mp4", speed=4.0)
    assert render.probe_duration(out) == pytest.approx(2.0, abs=0.12)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_the_closing_card_carries_a_qr_code_of_the_link(tmp_path):
    pytest.importorskip("segno")
    qr = render.make_qr("https://github.com/magnusfroste/agenthotel", tmp_path / "qr.png")
    assert qr is not None and qr.is_file()
    plain = tmp_path / "plain.mp4"
    with_qr = tmp_path / "qr.mp4"
    config = render.RenderConfig(cta_url="https://example.com", closing_qr=False)
    render._closing_card(plain, 640, 360, config, None, tmp_path)
    render._closing_card(with_qr, 640, 360, render.RenderConfig(cta_url="https://example.com"), None, tmp_path)
    assert render.probe_duration(with_qr) == pytest.approx(render.CARD_DURATION, abs=0.1)

    def corner(path):
        # Mean luma of the bottom-right corner, where the code sits.
        data = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-ss", "1", "-i", str(path), "-frames:v", "1",
             "-vf", "crop=60:60:640-100:360-100,format=gray", "-f", "rawvideo", "-"],
            capture_output=True, check=True).stdout
        return sum(data) / len(data)

    assert corner(with_qr) > corner(plain) + 40  # white quiet zone on a dark card


def test_a_time_lapse_ends_when_the_screen_stops_changing():
    # The director thought for a minute after the answers came in: that
    # stillness is not part of the action.
    steps = [(0.0, None, 0.0), (60.0, None, 0.0)]
    fast, _ = render.plan_segments(steps, 70.0, lead_in=False, speeds=[4, 1], activity=lambda start, end: 6.0)
    assert fast[0].source_duration == pytest.approx(6.0 + render.LAPSE_TAIL)
    assert fast[0].output_duration == pytest.approx((6.0 + render.LAPSE_TAIL) / 4)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_active_seconds_finds_where_the_screen_settles(tmp_path):
    moving = tmp_path / "moving.mp4"
    _run_ffmpeg("-f", "lavfi", "-i", "testsrc=s=320x176:r=25:d=4", "-pix_fmt", "yuv420p", str(moving))
    still = _clip(tmp_path / "still.mp4", "black", 10.0)
    joined = tmp_path / "joined.mp4"
    _run_ffmpeg("-i", str(moving), "-i", str(still), "-filter_complex", "[0:v][1:v]concat=n=2:v=1[v]",
                "-map", "[v]", "-pix_fmt", "yuv420p", str(joined))
    assert render.active_seconds(joined, 0.0, 14.0) == pytest.approx(4.0, abs=0.5)
    # Still all the way: nothing to show but the tail.
    assert render.active_seconds(joined, 6.0, 14.0) == pytest.approx(0.0, abs=0.3)
    # Moving all the way: the whole window.
    assert render.active_seconds(moving, 0.0, 4.0) == pytest.approx(4.0)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_time_lapse_under_a_camera_move_is_still_sped_up(tmp_path):
    from reel_studio.camera import Camera
    source = _clip(tmp_path / "s.mp4", "teal", 8.0)
    camera = Camera(320, 176)
    camera.move(1.0, 2.0, 160, 88)
    out = render._render_video_segment(source, 0.0, 8.0, 2.0, tmp_path / "seg.mp4", (320, 176), camera, speed=4.0)
    assert render.probe_duration(out) == pytest.approx(2.0, abs=0.12)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_the_time_lapse_badge_leaves_with_the_fast_footage(tmp_path):
    # Take 15: a 4× step held for its line kept "4×" over a still frame.
    if not Path(render.FONT_PATH).is_file():
        pytest.skip("badge font missing")
    source = _clip(tmp_path / "s.mp4", "black", 4.0, "640x360")
    out = render._render_video_segment(source, 0.0, 4.0, 3.0, tmp_path / "seg.mp4", speed=4.0)

    def corner(t):
        data = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-ss", str(t), "-i", str(out), "-frames:v", "1",
             "-vf", "crop=120:60:640-130:30,format=gray", "-f", "rawvideo", "-"],
            capture_output=True, check=True).stdout
        return sum(data) / len(data)

    # The badge while 1 s of fast footage plays; a plain black frame on the hold.
    assert corner(0.4) > 1.0 and corner(2.5) < 0.5


def test_a_glide_keeps_its_whole_move_and_leaves_out_its_stalls():
    # A 12 s glide (its hold) with an 8 s line; the browser stalled 4 s in
    # the middle. The agent then thought for 30 s before the next step.
    steps = [(0.0, None, 12.0), (42.0, None, 0.0)]
    stalls = lambda start, end: [(3.0, 7.0)]
    segments, _ = render.plan_segments(
        steps, 50.0, lead_in=False, glides=[8.0, None], stalls=stalls,
    )
    glide = segments[0]
    assert glide.source_duration == pytest.approx(12.0 + render.SEGMENT_TAIL_PAD)
    assert glide.drop == ((3.0, 7.0),)
    # 12.4 s of footage less the 4 s stall; the line (8 s + pad) fits in it.
    assert glide.output_duration == pytest.approx(8.4)
    # A line longer than the moving footage still gets its time.
    long_line, _ = render.plan_segments(
        steps, 50.0, lead_in=False, glides=[11.0, None], stalls=stalls,
    )
    assert long_line[0].output_duration == pytest.approx(11.0 + render.SEGMENT_TAIL_PAD)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_glide_segment_cuts_its_stalls(tmp_path):
    source = tmp_path / "glide.mp4"
    # Moving for 2 s, still for 2 s, moving for 2 s.
    _run_ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=2",
                "-f", "lavfi", "-i", "color=c=gray:size=320x180:rate=25:duration=2",
                "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=2",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1[v]", "-map", "[v]",
                "-pix_fmt", "yuv420p", str(source))
    spans = render.frozen_spans(source, 0.0, 6.0)
    assert len(spans) == 1
    start, end = spans[0]
    assert start == pytest.approx(2.0, abs=0.1) and end == pytest.approx(4.0, abs=0.1)
    out = render._render_video_segment(source, 0.0, 6.0, 4.0, tmp_path / "seg.mp4", drop=spans)
    assert render.probe_duration(out) == pytest.approx(4.0, abs=0.12)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_document_glide_is_a_pan_down_the_full_page_image(tmp_path):
    # A "page" 400 CSS px wide and 1200 high at density 1, top half red and
    # bottom half blue; a 300 px viewport glides 900 px from the top.
    image = tmp_path / "glide-1000.jpg"
    _run_ffmpeg("-f", "lavfi", "-i", "color=c=red:size=400x600", "-f", "lavfi", "-i", "color=c=blue:size=400x600",
                "-filter_complex", "[0:v][1:v]vstack", "-frames:v", "1", str(image))
    (tmp_path / render.GLIDES_FILE).write_text(json.dumps([{
        "offset": 1.0, "image": image.name, "start": 0, "distance": 900,
        "view_height": 300, "ms": 2000, "scale": 1.0,
    }]))
    glides = render.load_glides(tmp_path)
    out = render._render_glide_pan(image, glides[1.0], 2.5, tmp_path / "pan.mp4", (400, 300))
    assert render.probe_duration(out) == pytest.approx(2.5, abs=0.1)

    def colour(at):
        data = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-ss", str(at), "-i", str(out), "-frames:v", "1",
             "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=True).stdout
        return tuple(data[:3])

    first, last = colour(0.0), colour(2.3)
    assert first[0] > 150 and first[2] < 100  # starts on the red top
    assert last[2] > 150 and last[0] < 100  # ends on the blue bottom


def _sparse_clip(path, seconds, fps):
    """A recording a busy host grabbed: few frames, each at the time it was taken."""
    _run_ffmpeg("-f", "lavfi", "-i", f"testsrc=s=320x176:r={fps}:d={seconds}",
                "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", str(path))
    return path


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_camera_segment_of_sparse_footage_lasts_its_time(tmp_path):
    # FlowWink take 4 (2026-11-18): the host grabbed 9-17 frames a second.
    # zoompan gives one frame per frame it gets, so counted at 25 fps a
    # second of that footage played in under half a second.
    from reel_studio.camera import Camera

    source = _sparse_clip(tmp_path / "s.mp4", 12.0, 9)
    camera = Camera(240, 132, 4 / 3)
    camera.move(4.0, 2.0, 60, 40)
    out = render._render_video_segment(source, 3.0, 6.0, 6.0, tmp_path / "seg.mp4",
                                       camera.output_size(None), camera)
    assert render.probe_duration(out) == pytest.approx(6.0, abs=0.05)
    held = render._render_video_segment(source, 3.0, 6.0, 8.0, tmp_path / "held.mp4",
                                        camera.output_size(None), camera)
    assert render.probe_duration(held) == pytest.approx(8.0, abs=0.05)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_a_segment_of_steady_footage_keeps_its_length(tmp_path):
    source = _clip(tmp_path / "s.mp4", "teal", 6.0)
    out = render._render_video_segment(source, 1.0, 3.0, 3.0, tmp_path / "seg.mp4")
    assert render.probe_duration(out) == pytest.approx(3.0, abs=0.05)
