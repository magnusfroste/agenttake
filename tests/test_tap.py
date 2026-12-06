"""A canvas game has nothing to name: Pianot's keys and Lilla Staden's BÖRJA!
are drawn, so a click by ref or text found nothing (skolappar.com,
2026-11-20). A tap presses a point of the screen, and a system beat can get
past a start screen offscreen and play the page on camera."""
from __future__ import annotations

import asyncio
import time
import types

import pytest
from pydantic import ValidationError

from reel_studio import storyboard as boards
from reel_studio.engine import TOUCH_MARK_JS, WINDOW_SIZE_JS, BrowserSession
from reel_studio.schema import Action, action_json_schema

GAME = "https://pianot.example/"


def check(beats):
    async def probe(url):
        return {"url": url, "status": 200, "content_type": "text/html"}
    return asyncio.run(boards.check_storyboard(beats, probe=probe, secrets=[]))


def test_a_tap_needs_points_on_the_screen():
    tap = Action(type="tap", points=[{"x": 0.5, "y": 0.9, "ms": 1200}])
    assert tap.points[0].ms == 1200
    with pytest.raises(ValidationError):
        Action(type="tap")
    with pytest.raises(ValidationError):
        Action(type="tap", points=[{"x": 1.4, "y": 0.5}])
    assert "points" in action_json_schema()["properties"]


def test_a_canvas_game_beat_needs_no_text_to_find():
    beat = {"shot": "system", "url": GAME, "start": ["Spela fritt", {"x": 0.5, "y": 0.93}],
            "taps": [{"x": 0.2, "y": 0.8}, {"x": 0.3, "y": 0.8}, {"x": 0.4, "y": 0.8, "ms": 900}],
            "line": "Pianot: noterna glider ner, och barnen spelar Blinka lilla stjärna."}
    report = check([beat])
    assert ("missing_field" not in {item["category"] for item in report["checklist"]})
    ops = boards.recipe(report["beats"][0])
    kinds = [(op["op"], op.get("action", {}).get("type")) for op in ops]
    assert kinds == [("act", "goto"), ("consent", None), ("act", "click"), ("act", "tap"), ("shot", None),
                     ("act", "tap")]
    goto, _, start_click, start_tap, shot, play = ops
    assert goto["action"]["settle_ms"] == 2000 and "wait_for_text" not in goto["action"]
    assert start_click["action"] == {"type": "click", "text": "Spela fritt", "offscreen": True, "settle_ms": 1000}
    assert start_tap["action"]["offscreen"] and start_tap["action"]["points"] == [{"x": 0.5, "y": 0.93, "ms": 0}]
    # The whole screen: a press near an edge stays in the frame.
    assert shot["zoom"] == 1.0 and shot["focus_text"] is None
    assert play["narration"] == beat["line"] and not play["action"].get("offscreen")
    assert [p["x"] for p in play["action"]["points"]] == [0.2, 0.3, 0.4]
    # Spread over the line, and done before it ends.
    seconds = boards.line_seconds(beat["line"], "sv")
    gaps = play["action"]["ms"] * 2 / 1000 + 0.9
    assert 0.25 <= play["action"]["ms"] / 1000 and gaps < seconds
    Action(**play["action"])


def test_words_behind_a_start_screen_are_waited_for_after_it():
    # Kodknäckaren (2026-12-06): a station's heading is hidden until its
    # button on the home screen is pressed.
    beat = {"shot": "system", "url": "https://kodknackaren.example/?s=caesar", "start": ["Caesarhjulet"],
            "setup": "M.caesar.set(0)", "wait_for_text": "yttre ring: klartext",
            "taps": [{"text": "▶"}], "line": "Vrid ringen, och det blir hemligt."}
    report = check([beat])
    ops = boards.recipe(report["beats"][0])
    goto, start = ops[0]["action"], ops[2]["action"]
    assert goto["type"] == "goto" and "wait_for_text" not in goto and goto["settle_ms"] == 2000
    assert start["type"] == "click" and start["text"] == "Caesarhjulet"
    assert ops[3] == {"op": "setup", "js": "M.caesar.set(0)"}
    wait = ops[4]["action"]
    assert wait["type"] == "wait" and wait["wait_for_text"] == "yttre ring: klartext" and wait["offscreen"]
    assert wait["wait_timeout_ms"] == boards.OPEN_TIMEOUT_MS
    Action(**wait)
    # Without a start screen the page is still waited on as it opens.
    plain = boards.recipe(check([{k: v for k, v in beat.items() if k != "start"}])["beats"][0])
    assert plain[0]["action"]["wait_for_text"] == "yttre ring: klartext"
    assert all(op.get("action", {}).get("type") != "wait" or not op["action"].get("offscreen") for op in plain)


def test_a_callout_on_a_beat_with_no_text_must_be_fixed():
    report = check([{"shot": "system", "url": GAME, "callout": "Pianot", "line": "Pianot."}])
    assert (1, "nothing_to_point_at") in {(i.get("beat"), i["category"]) for i in report["checklist"]
                                          if i["severity"] == "fix"}


def test_taps_on_a_page_with_text_keep_the_framing_on_it():
    beat = {"shot": "system", "url": GAME, "wait_for_text": "GAS", "taps": [{"x": 0.07, "y": 0.85, "ms": 2500}],
            "line": "Håll in gasen uppför backen."}
    ops = boards.recipe(check([beat])["beats"][0])
    assert ops[-1]["action"]["type"] == "tap" and ops[-1]["narration"] == beat["line"]
    assert any(op["op"] == "shot" and op["focus_text"] == "GAS" for op in ops)


def test_the_touch_dot_shows_where_a_press_lands():
    async def run():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {exc}")
            tab = await browser.new_page(viewport={"width": 1000, "height": 500})
            await tab.set_content("<canvas id=c width=1000 height=500></canvas><script>"
                                  "window.pressed=[];document.getElementById('c').addEventListener('pointerdown',"
                                  "e=>pressed.push([e.clientX,e.clientY]))</script>")
            session = types.SimpleNamespace(page=tab)
            session._touch_mark = types.MethodType(BrowserSession._touch_mark, session)
            await session._touch_mark(250.0, 400.0, True)
            dot = await tab.evaluate("(() => { const d = document.getElementById('__take_touch');"
                                     " return [d.style.left, d.style.top, d.style.opacity,"
                                     " getComputedStyle(d).pointerEvents]; })()")
            await tab.mouse.click(250, 400)
            size = await tab.evaluate(WINDOW_SIZE_JS)
            pressed = await tab.evaluate("window.pressed")
            await browser.close()
            return dot, pressed, size

    dot, pressed, size = asyncio.run(run())
    # Where a press lands is a share of the window itself: the browser runs
    # with no_viewport, so viewport_size says nothing.
    assert size == [1000, 500]
    assert dot == ["250px", "400px", "1", "none"]
    # The dot never takes the press itself.
    assert pressed == [[250, 400]]
    assert "pointerEvents" in TOUCH_MARK_JS


def test_a_press_with_an_end_is_a_drag():
    # Rännan's sticks are pulled from a tray onto the grid; a tap cannot
    # move one (skolappar.com, 2026-11-24).
    drag = Action(type="tap", points=[{"x": 0.3, "y": 0.9, "to_x": 0.2, "to_y": 0.2}])
    assert drag.points[0].is_drag and not Action(type="tap", points=[{"x": 0.3, "y": 0.9}]).points[0].is_drag
    with pytest.raises(ValidationError):
        Action(type="tap", points=[{"x": 0.3, "y": 0.9, "to_x": 0.2}])
    with pytest.raises(ValidationError):
        Action(type="tap", points=[{"x": 0.3, "y": 0.9, "to_x": 0.2, "to_y": 1.3}])
    item = action_json_schema()["properties"]["points"]["items"]["properties"]
    assert {"to_x", "to_y"} <= set(item)


def test_a_system_beat_drags_on_camera():
    beat = {"shot": "system", "url": GAME, "line": "Som Rännan, där vattnet ska hitta vägen till blomman.",
            "taps": [{"x": 0.32, "y": 0.88, "to_x": 0.2, "to_y": 0.2}, {"x": 0.32, "y": 0.88, "to_x": 0.3, "to_y": 0.35}]}
    play = boards.recipe(check([beat])["beats"][0])[-1]
    assert play["action"]["type"] == "tap" and play["narration"] == beat["line"]
    assert play["action"]["points"][0] == {"x": 0.32, "y": 0.88, "ms": 0, "to_x": 0.2, "to_y": 0.2}
    # The drags' own time is counted, so the gap between them leaves room.
    assert play["action"]["ms"] <= 2000


def test_a_drag_moves_the_piece_and_the_dot():
    async def run():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {exc}")
            tab = await browser.new_page(viewport={"width": 1000, "height": 500})
            await tab.set_content("<canvas id=c width=1000 height=500></canvas><script>"
                                  "window.log=[];const c=document.getElementById('c');"
                                  "c.addEventListener('pointerdown',e=>log.push(['down',e.clientX,e.clientY]));"
                                  "c.addEventListener('pointermove',e=>{if(e.buttons)log.push(['move',e.clientX,e.clientY])});"
                                  "c.addEventListener('pointerup',e=>log.push(['up',e.clientX,e.clientY]))</script>")
            session = types.SimpleNamespace(page=tab)
            session._touch_mark = types.MethodType(BrowserSession._touch_mark, session)
            session._drag_to = types.MethodType(BrowserSession._drag_to, session)
            await tab.mouse.move(300, 450)
            await tab.mouse.down()
            started = time.monotonic()
            end = await session._drag_to(300, 450, 200, 100, 600, True)
            took = time.monotonic() - started
            await tab.mouse.up()
            dot = await tab.evaluate("(() => { const d = document.getElementById('__take_touch');"
                                     " return [d.style.left, d.style.top]; })()")
            log = await tab.evaluate("window.log")
            await browser.close()
            return end, dot, log, took

    end, dot, log, took = asyncio.run(run())
    assert end == (200, 100)
    # The drag keeps its time: played in the page, not a round trip a move
    # (a 1 s drag lasted 8 s while recording, 2026-11-24).
    assert 0.55 < took < 1.2, took
    assert log[0] == ["down", 300, 450] and log[-1] == ["up", 200, 100]
    # The game hears the way there, not one jump.
    moves = [entry for entry in log if entry[0] == "move"]
    # Every 16 ms of the way: a game that counts moves (a rolling pin) gets them.
    assert len(moves) >= 20 and moves[-1][1:] == [200, 100]
    assert dot == ["200px", "100px"]


def test_a_busy_page_still_gets_every_move():
    """While recording the page was busy: a step came every ~60-90 ms and the
    rolling pin got too few moves to flatten the dough (Kotten take 3,
    2026-11-24). Late steps fire the moves they missed."""
    async def run():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as exc:
                pytest.skip(f"chromium unavailable: {exc}")
            tab = await browser.new_page(viewport={"width": 1000, "height": 500})
            await tab.set_content("<canvas id=c width=1000 height=500></canvas><script>"
                                  "window.n=0;document.getElementById('c').addEventListener('mousemove',e=>{if(e.buttons)n++});"
                                  "setInterval(()=>{const e=performance.now()+70;while(performance.now()<e){}},0)</script>")
            session = types.SimpleNamespace(page=tab)
            session._touch_mark = types.MethodType(BrowserSession._touch_mark, session)
            session._drag_to = types.MethodType(BrowserSession._drag_to, session)
            await tab.mouse.move(300, 450)
            await tab.mouse.down()
            started = time.monotonic()
            await session._drag_to(300, 450, 200, 100, 800, False)
            took = time.monotonic() - started
            await tab.mouse.up()
            count = await tab.evaluate("window.n")
            await browser.close()
            return count, took

    count, took = asyncio.run(run())
    # 800 ms is 50 slots of 16 ms: 49 played in the page plus the real last move.
    assert count >= 49, count
    assert took < 1.6, took
