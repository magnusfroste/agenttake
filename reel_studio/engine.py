"""Browser and recording lifecycle for one directed video session."""

from dataclasses import dataclass, field
import asyncio
import hashlib
import json
import tempfile
import shutil
import os
from pathlib import Path
import subprocess
import time
import uuid
import re
from typing import Any, Iterable, Sequence, cast

from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from .render import (
    recording_problem,
    CARD_DURATION,
    CARD_TEXT_MAX,
    GLIDE_RAMP_IN,
    GLIDE_RAMP_OUT,
    GLIDES_FILE,
    PAGE_CHANGING_ACTIONS,
    QUIET_FLOOR,
    SEGMENT_FLOOR,
    card_background,
    clean_card_text,
    mux_narration,
    plan_segments,
    probe_duration,
    record_card,
    segmented_render,
    segmented_render_enabled,
    write_storyboard,
    RenderConfig,
    start_recording,
    stop_recording,
)
from .camera import EMPHASIS_SECONDS, EASE_SECONDS, FRAMING_ZOOM, Camera, capture_scale, landing_ease
from .annotations import (
    annotation_hold_seconds,
    annotation_id,
    annotation_script,
    caption_script,
    validate_annotation,
)
from .refs import semantic_ref
from . import signature as sig
from .pointer import GLIDE_SECONDS as POINTER_GLIDE_SECONDS, pointer_script
from .graphics import (CALLOUT_AFTER_MOVE, CALLOUT_LEAD, CALLOUT_MIN_SECONDS, callout_seconds, cue_share,
                       frame_box, record_graphic)
from .review import FOCUS_COVER_JS, OPEN_OVERLAYS_JS, PANELS_JS, SHOT_FACTS_JS, describe_cover, focus_covered
from .schema import DRAG_MS, resolve_secret, secret_names, Action, mask_stylesheet
from .tts import synthesize
from . import sound as page_sound


DEFAULT_OUTPUT_DIR = Path("/home/ubuntu/.video-director/sessions")




# How an element is found again later: a unique id, test id, label, name or
# placeholder, then link target or button text, then its path. Shared, verbatim,
# by _stable_selector and the one-pass collector below.
_STABLE_SELECTOR_JS = """(el) => {
                const escape = (value) => {
                    if (globalThis.CSS && CSS.escape) return CSS.escape(value);
                    return value.replace(/[^a-zA-Z0-9_-]/g, (char) => `\\${char}`);
                };
                const tag = el.tagName.toLowerCase();
                const id = el.getAttribute('id');
                if (id && document.querySelectorAll(`#${escape(id)}`).length === 1) {
                    return `#${escape(id)}`;
                }
                for (const attribute of ['data-testid', 'aria-label', 'name', 'placeholder']) {
                    const value = el.getAttribute(attribute);
                    if (!value) continue;
                    const selector = `${tag}[${attribute}=${JSON.stringify(value)}]`;
                    if (document.querySelectorAll(selector).length === 1) return selector;
                }
                const href = el.getAttribute('href');
                if (tag === 'a' && href) {
                    const selector = `a[href=${JSON.stringify(href)}]`;
                    if (document.querySelectorAll(selector).length === 1) return selector;
                }
                const text = (el.innerText || '').trim().split(/\\n+/)[0].replace(/\\s+/g, ' ');
                if (text && ['a', 'button', 'label', '[role=button]'].some((role) =>
                    role === tag || role === '[role=button]' && el.getAttribute('role') === 'button'
                )) {
                    const shortText = text.slice(0, 120);
                    const target = el.getAttribute('role') === 'button' ? '[role="button"]' : tag;
                    // :has-text matches every element of that kind whose text
                    // contains this, case-insensitively, and the action takes
                    // the first. A login page with a "Sign In" tab above a
                    // "Sign In" submit button sent every click to the tab
                    // (2026-10-08). Use the text only when it is unique; else
                    // fall through to the position path, which always is.
                    const needle = shortText.toLowerCase();
                    const rivals = Array.from(document.querySelectorAll(target)).filter((other) =>
                        (other.innerText || '').toLowerCase().includes(needle)
                    );
                    if (rivals.length === 1) {
                        return `${target}:has-text(${JSON.stringify(shortText)})`;
                    }
                }
                const parts = [];
                while (el && el.nodeType === 1 && el !== document.body) {
                    let index = 1;
                    let sibling = el.previousElementSibling;
                    while (sibling) {
                        if (sibling.tagName === el.tagName) index += 1;
                        sibling = sibling.previousElementSibling;
                    }
                    parts.unshift(`${el.tagName.toLowerCase()}:nth-of-type(${index})`);
                    el = el.parentElement;
                }
                return parts.join(" > ");
            }"""

# One pass over every matched element, inside the page, replacing a loop of
# separate round trips per element. Visibility mirrors Playwright's is_visible:
# a non-empty box and not visibility:hidden.
_COLLECT_ELEMENTS_JS = (
    "(elements) => {\n"
    "    const stableSelector = " + _STABLE_SELECTOR_JS + ";\n"
    """    const out = [];
    elements.forEach((el, index) => {
        const rect = el.getBoundingClientRect();
        if (!(rect.width > 0 && rect.height > 0)) return;
        if (getComputedStyle(el).visibility === 'hidden') return;
        const tag = el.tagName.toLowerCase();
        const role = el.getAttribute('role') || tag;
        let text = ['input', 'textarea', 'select'].includes(role) ? '' : (el.innerText || '').trim();
        if (!text) text = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
        const type = (el.getAttribute('type') || '').toLowerCase();
        const submits = (tag === 'button' && (type === 'submit' || (!type && el.form)))
            || (tag === 'input' && type === 'submit');
        out.push({
            index, role, text, submits,
            box: {x: rect.x, y: rect.y, width: rect.width, height: rect.height},
            selector: stableSelector(el),
        });
    });
    return out;
}"""
)


# Chrome's own popups are browser UI, not page content: no mask reaches them,
# and they sit on top of the recording. A real profile (needed for fullscreen,
# see screen_geometry) offers to save every password typed into it — after an
# agent signed in, "Save password?" stayed in the corner of the whole video,
# showing the account's email (2026-10-08). The profile is written with the
# password manager, autofill, translation and notification prompts off.
QUIET_PREFERENCES = {
    "credentials_enable_service": False,
    "credentials_enable_autosignin": False,
    "profile": {
        "password_manager_enabled": False,
        "default_content_setting_values": {"notifications": 2, "geolocation": 2},
    },
    "autofill": {"profile_enabled": False, "credit_card_enabled": False},
    "translate": {"enabled": False},
    "browser": {"check_default_browser": False},
}

QUIET_FLAGS = [
    "--disable-features=PasswordManagerOnboarding,PasswordLeakDetection,Translate,AutofillServerCommunication",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
]


def write_quiet_profile(profile_dir: Path) -> None:
    default = profile_dir / "Default"
    default.mkdir(parents=True, exist_ok=True)
    (default / "Preferences").write_text(json.dumps(QUIET_PREFERENCES))


FULLSCREEN_NOTICE_SECONDS = 6.0


def screen_geometry(width: int, height: int, scale: float = 1.0) -> dict:
    """The X screen and browser window that make a recording show only the page.

    The browser was launched with --kiosk, then given a new context — and a new
    context opens an ordinary window. With no window manager under Xvfb, kiosk
    never took effect: every recording showed Chrome's tab and address bars,
    and the window grew past the screen, so the bottom ~85 pixels of each page —
    captions included — were never in the video (found 2026-10-08, when an
    agent's captions came out as a 2-pixel sliver).

    A persistent context started with --start-fullscreen does fill the screen,
    but one pixel short each way. So the X screen is one pixel larger than the
    recording, and the recorder grabs exactly width x height from the top-left:
    measured at 1920x1080, 1280x720 and 1080x1350, the page covers the recorded
    frame edge to edge, with no browser chrome.

    With a device scale factor (hi-res capture for the camera), the X screen
    and the recording are in physical pixels while --window-size is in CSS
    pixels: width x height gives a viewport of exactly width x height CSS
    pixels filling the physical frame (measured at 1920x1080 and 4/3; one
    pixel more made the page two CSS pixels too large and clipped its edges).
    """
    physical_w, physical_h = round(width * scale), round(height * scale)
    if scale == 1.0:
        window = [f"--window-size={width + 1},{height + 1}"]
    else:
        window = [
            f"--window-size={width},{height}",
            f"--force-device-scale-factor={scale:.10g}",
        ]
    return {
        "screen": f"{physical_w + 1}x{physical_h + 1}x24",
        "record_size": (physical_w, physical_h),
        "browser_args": [
            *window,
            "--window-position=0,0",
            "--start-fullscreen",
            *QUIET_FLAGS,
        ],
    }

# How the page measures browser chrome: the window's outer size minus its
# viewport, in CSS pixels. 0 x 0 in fullscreen; Chrome's tab strip and
# address bar are 87 pixels high.
CHROME_PIXELS_JS = "[window.outerHeight - window.innerHeight, window.outerWidth - window.innerWidth]"


async def ensure_fullscreen(context, page, settle_ms: int = 1200) -> bool:
    """Put the browser back in fullscreen if it is showing its chrome.

    --start-fullscreen was enough for every take until take 12 (2026-10-11),
    which showed Chrome's tab strip and address bar from its first frame to
    its last; a browser started the same way in the same container came up
    in fullscreen, so the cause was not found. This checks instead of
    trusting the flag, and asks Chrome for fullscreen over CDP when it is
    not (measured: 87 px of chrome before, 0 after). True when the page
    fills the window.
    """
    try:
        if await page.evaluate(CHROME_PIXELS_JS) == [0, 0]:
            return True
        cdp = await context.new_cdp_session(page)
        window = (await cdp.send("Browser.getWindowForTarget"))["windowId"]
        # A window that believes it is fullscreen ignores a second request.
        await cdp.send("Browser.setWindowBounds", {"windowId": window, "bounds": {"windowState": "normal"}})
        await cdp.send("Browser.setWindowBounds", {"windowId": window, "bounds": {"windowState": "fullscreen"}})
        await page.wait_for_timeout(settle_ms)
        return await page.evaluate(CHROME_PIXELS_JS) == [0, 0]
    except Exception:
        return False


# The nearest point to (x, y) that is not on a link, or null when (x, y)
# is not on one. Searched in rings of 16 directions, 12 px apart, inside the
# viewport, and kept MARGIN px clear, so an ad that grows a little does not
# reach it. A frame counts as a link: an ad is a frame, and the links inside
# it are invisible from the page. On TechTarget the pointer the consent
# click left behind sat on a Google ad that loaded under it, and the
# close-up of the quote carried "https://googleads.g.doubleclick.net/…" in
# Chrome's status bubble (2026-10-28).
_POINTER_PARK_JS = """([x, y]) => {
  // [title]: a pointer resting on it shows the browser's tooltip, which the
  // recording keeps (an iframe's title over certera.ink's opening shot, 2026-11-10).
  const LINK = 'a[href], [role=link], iframe, frame, embed, object, [title]';
  const MARGIN = 16;
  const onLink = (px, py) => { const el = document.elementFromPoint(px, py); return !!(el && el.closest(LINK)); };
  const clear = (px, py) => !onLink(px, py) && !onLink(px - MARGIN, py) && !onLink(px + MARGIN, py)
    && !onLink(px, py - MARGIN) && !onLink(px, py + MARGIN);
  if (!onLink(x, y)) return null;
  const w = window.innerWidth, h = window.innerHeight;
  for (let r = 12; r <= Math.max(w, h); r += 12) {
    for (let i = 0; i < 16; i++) {
      const a = (i / 16) * 2 * Math.PI;
      const px = x + r * Math.cos(a), py = y + r * Math.sin(a);
      if (px < 2 || py < 2 || px > w - 2 || py > h - 2) continue;
      if (clear(px, py)) return [px, py];
    }
  }
  return null;
}"""

# A scroll with ms glides there instead of jumping: dy pixels over ms, eased
# in and out. What it moves, first match wins: the scrollable box at or
# around ref when one is given; the largest scrollable box in the topmost
# open dialog — a side sheet sits off-centre, and in take 4 a glide meant
# for FlowWink's block library moved nothing because the middle of the
# screen was the dimmed page behind it (2026-10-24); what a wheel at the
# middle of the screen would scroll; the document. behavior "instant" keeps
# a site's CSS smooth scrolling from adding its own animation on top. A
# stall makes the glide longer, never jumpy; the render cuts the stall.
# Resolves with [distance moved, whether it moved the document, where it
# started, the viewport's height, the name of what moved].
GLIDE_SCROLL_MAX_MS = 20000
# A glide to a text (scroll with ms and text) stops with the text this far
# down the viewport: a heading near the top, its section below it.
GLIDE_TEXT_TOP = 0.18

# How far set_shot(lift=True) moves the frame's centre below its focus, as a
# share of the frame's height: the focus sits at about a third of the frame,
# above the band burned-in subtitles take.
SUBTITLE_LIFT = 0.17

# A modal dialog smaller than this share of the screen is framed by the camera
# when a step leaves it open, at most this deep: a bulk-sign dialog filled a
# fifth of a dark 1080p frame and read as an empty screen (certera.ink,
# 2026-11-10). The camera goes back to wide when the dialog closes.
DIALOG_MAX_SHARE = 0.55
DIALOG_ZOOM = 1.6
# An element is framed whole in the part of the frame above the subtitles:
# FRAME_BAND is that band's share of the frame's height, FRAME_PAD the margin
# kept around the element.
FRAME_BAND = 0.15
FRAME_PAD = 0.04
# The box of what an iframe shows, in the iframe's own pixels: from its body
# down while the children fill clearly less than their parent. A design studio
# draws a 1277x599 diploma at the top of a 1317x910 preview frame; framing the
# frame came out at 1.07x, no close-up at all (certera.ink, 2026-11-10).
#
# With ``backdrop`` (a share of the viewport) it measures a page instead: a
# painted box at least that big is the page's background, not the thing, and
# a lone wrapper as big as its parent is gone through (body > #root > a
# full-screen centring div > the form).
IFRAME_CONTENT_JS = """(backdrop) => {
  const union = (els) => {
    let u = null;
    for (const e of els) {
      const b = e.getBoundingClientRect();
      if (b.width < 3 || b.height < 3) continue;
      u = u ? {l: Math.min(u.l, b.left), t: Math.min(u.t, b.top), r: Math.max(u.r, b.right), b: Math.max(u.b, b.bottom)}
            : {l: b.left, t: b.top, r: b.right, b: b.bottom};
    }
    return u;
  };
  const area = (u) => (u.r - u.l) * (u.b - u.t);
  // A box with no size (a toast region, an empty row) is not on screen.
  const sized = (e) => { const b = e.getBoundingClientRect(); return b.width >= 3 && b.height >= 3; };
  // A painted box is the thing itself (a card, a diploma): its text is
  // smaller than it, but the frame is the box.
  const painted = (e) => {
    const s = getComputedStyle(e);
    return s.backgroundImage !== "none"
      || (s.backgroundColor !== "rgba(0, 0, 0, 0)" && s.backgroundColor !== "transparent")
      || (parseFloat(s.borderTopWidth) > 0 && s.borderTopStyle !== "none");
  };
  const screen = backdrop ? backdrop * innerWidth * innerHeight : Infinity;
  let level = Array.from(document.body ? document.body.children : []).filter(sized);
  let box = union(level);
  for (let i = 0; box && i < 12; i++) {
    if (level.length === 1 && painted(level[0]) && area(box) < screen) break;
    const kids = level.flatMap((e) => Array.from(e.children)).filter(sized);
    const inner = union(kids);
    if (!inner) break;
    const wrapper = backdrop && level.length === 1 && kids.length === 1;
    if (area(inner) >= 0.8 * area(box) && !wrapper) break;
    level = kids;
    box = inner;
  }
  return box && {x: box.l, y: box.t, width: box.r - box.l, height: box.b - box.t};
}"""
# A form alone on a page — sign in, sign up — fills a sliver of a 1080p frame
# and read as an empty screen (certera.ink take 6, 2026-11-11). Smaller than
# FORM_MAX_SHARE of the screen, with a field in it, the camera frames it.
FORM_MAX_SHARE = 0.35
SMALL_FORM_JS = """() => {
  const content = (""" + IFRAME_CONTENT_JS + """)(0.8);
  if (!content) return null;
  const inside = (b) => b.width > 0 && b.height > 0
    && b.left >= content.x - 1 && b.right <= content.x + content.width + 1
    && b.top >= content.y - 1 && b.bottom <= content.y + content.height + 1;
  const fields = document.querySelectorAll("input:not([type=hidden]), textarea, select");
  return Array.from(fields).some((e) => inside(e.getBoundingClientRect())) ? content : null;
}"""
# The box of the largest open modal dialog, or null. Modal: aria-modal, a
# <dialog> shown with showModal(), or a dialog over a backdrop that covers the
# screen (Radix and most kits do not set aria-modal). A popover is not modal.
MODAL_BOX_JS = """() => {
  const vw = innerWidth, vh = innerHeight;
  const shown = (el) => {
    const s = getComputedStyle(el), b = el.getBoundingClientRect();
    return b.width > 40 && b.height > 40 && s.visibility !== "hidden" && s.display !== "none"
      && Number(s.opacity) > 0.5 && b.bottom > 0 && b.right > 0 && b.top < vh && b.left < vw ? b : null;
  };
  const backdrop = (dialog) => [[4, 4], [vw - 5, 4], [4, vh - 5], [vw - 5, vh - 5]].every(([x, y]) => {
    const el = document.elementFromPoint(x, y);
    if (!el || dialog.contains(el)) return false;
    const b = el.getBoundingClientRect(), s = getComputedStyle(el);
    return (s.position === "fixed" || s.position === "absolute") && b.width >= vw * 0.95 && b.height >= vh * 0.95;
  });
  let best = null;
  for (const el of document.querySelectorAll("[role=dialog], [role=alertdialog], dialog[open]")) {
    const b = shown(el);
    if (!b) continue;
    const modal = el.getAttribute("aria-modal") === "true"
      || (el.matches("dialog") && el.matches(":modal")) || backdrop(el);
    if (modal && (!best || b.width * b.height > best.width * best.height))
      best = {x: b.x, y: b.y, width: b.width, height: b.height};
  }
  return best;
}"""

# What the page's iframes hold, to see when a click's result has been drawn in
# one: a template clicked in a design studio is drawn in an iframe a moment
# after the click, and its line played over the studio before it (certera.ink,
# 2026-11-10). A frame of another origin reads the same every time.
FRAMES_SIGNATURE_JS = """() => Array.from(document.querySelectorAll("iframe")).map((f) => {
  try {
    const d = f.contentDocument;
    return d ? d.readyState + ":" + (d.body ? d.body.innerHTML.length : 0) : "-";
  } catch (e) { return "x"; }
}).join("|")"""
FRAMES_SETTLE_MS = 3000
FRAMES_POLL_MS = 250

WINDOW_SIZE_JS = "[window.innerWidth, window.innerHeight]"
# A tap's press, and the pause between two presses of one step.
TAP_PRESS_MS = 140
TAP_GAP_MS = 600
# A drag's way from its press to its end, played in the page: a move every
# 16 ms by the page's own clock, eased, as pointermove and mousemove with the
# button held, to whatever is under the point (the dot takes no events); the
# finger dot follows. Resolves when the time is up.
DRAG_JS = """({x, y, tx, ty, ms, shown}) => new Promise((resolve) => {
  const start = performance.now();
  const fire = (px, py) => {
    const target = document.elementFromPoint(px, py) || document.body;
    const common = {bubbles: true, cancelable: true, composed: true, view: window,
      clientX: px, clientY: py, screenX: px, screenY: py, button: 0, buttons: 1};
    try {
      target.dispatchEvent(new PointerEvent("pointermove",
        Object.assign({pointerId: 1, pointerType: "mouse", isPrimary: true}, common)));
    } catch (e) {}
    target.dispatchEvent(new MouseEvent("mousemove", common));
  };
  // A move for every 16 ms of the way, by the clock: a step that came late
  // (a busy page while recording) fires the moves it missed, so a game that
  // counts moves gets the same number however loaded the page is.
  const slots = Math.max(1, Math.ceil(ms / 16));
  let fired = 0;
  const at = (t) => { const e = t * t * (3 - 2 * t); return [x + (tx - x) * e, y + (ty - y) * e]; };
  const step = () => {
    const t = Math.min(1, (performance.now() - start) / ms);
    const due = Math.min(slots - 1, Math.floor(t * slots));
    while (fired < due) { fired += 1; const p = at(fired / slots); fire(p[0], p[1]); }
    const [px, py] = at(t);
    if (shown) {
      const dot = document.getElementById("__take_touch");
      if (dot) { dot.style.left = px + "px"; dot.style.top = py + "px"; }
    }
    if (t >= 1) resolve(); else setTimeout(step, 16);
  };
  step();
})"""
TOUCH_MARK_JS = """({x, y, down}) => {
  let dot = document.getElementById("__take_touch");
  if (!dot) {
    dot = document.createElement("div");
    dot.id = "__take_touch";
    Object.assign(dot.style, {position: "fixed", width: "54px", height: "54px", margin: "-27px 0 0 -27px",
      borderRadius: "50%", background: "rgba(255,255,255,0.55)", border: "2px solid rgba(20,20,20,0.28)",
      boxShadow: "0 2px 12px rgba(0,0,0,0.25)", pointerEvents: "none", zIndex: "2147483647",
      opacity: "0", transform: "scale(0.8)", transition: "opacity 0.22s ease, transform 0.22s ease"});
    document.documentElement.appendChild(dot);
  }
  dot.style.left = x + "px";
  dot.style.top = y + "px";
  dot.style.opacity = down ? "1" : "0";
  dot.style.transform = down ? "scale(1)" : "scale(1.35)";
}"""

# A film has one tab: a link that opens a new one would be recorded over the
# session's page, untracked (certera.ink's "Open" link, 2026-11-10). Such links
# and window.open load in the session's own tab instead.
SAME_TAB_JS = """(() => {
  document.addEventListener("click", (e) => {
    const a = e.target && e.target.closest ? e.target.closest("a[target]") : null;
    if (a && a.target && a.target !== "_self" && a.target !== "_top" && a.target !== "_parent") a.target = "_self";
  }, true);
  const open = window.open;
  window.open = function (url, ...rest) {
    if (url) { location.href = url; return window; }
    return open.call(this, url, ...rest);
  };
})()"""

# Hides the consent managers among the given selectors that are on screen, and
# lets the page scroll again; returns the first one hidden, or null. A manager's
# root is often an empty box around fixed children, so a child counts too. The
# hiding is inline and important: Google's dialog wins over a stylesheet rule.
_HIDE_CONSENT_JS = """(selectors) => {
    const boxed = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const shown = (el) => getComputedStyle(el).display !== 'none'
        && (boxed(el) || Array.from(el.querySelectorAll('*')).slice(0, 80).some(boxed));
    let first = null;
    for (const sel of selectors) {
        let els = [];
        try { els = Array.from(document.querySelectorAll(sel)).filter(shown); } catch (e) { continue; }
        for (const el of els) el.style.setProperty('display', 'none', 'important');
        if (els.length && !first) first = sel;
    }
    if (!first) return null;
    for (const el of [document.documentElement, document.body]) {
        el.style.setProperty('overflow', 'auto', 'important');
        el.style.setProperty('position', 'static', 'important');
    }
    return first;
}"""

# Whether a button sits in a cookie or consent banner, and not in the page
# itself. A button's label alone is not enough: an approval card in an admin
# has a "Reject" button too, and on 2026-11-16 a rehearsal of a FlowWink film
# clicked it, rejecting the purchase order the film was about. A button
# counts when an ancestor names consent in its id, class, role or label, or
# when the fixed, sticky or dialog box it sits in talks about cookies,
# consent or privacy, or when it is in a frame whose page does (consent
# managers often live in an iframe of their own).
_CONSENT_CONTEXT_JS = """(el) => {
    const NAMED = /cookie|consent|gdpr|privacy|cmp|onetrust|didomi|usercentrics|cookiebot|truste|samtycke|kakor|datenschutz/i;
    const TALKS = /cookie|consent|kakor|samtycke|privacy|integritet|personuppgift|datenschutz|gdpr|tracking/i;
    const named = (node) => {
        const parts = [node.id, typeof node.className === 'string' ? node.className : '',
                       node.getAttribute && node.getAttribute('aria-label'),
                       node.getAttribute && node.getAttribute('data-testid')];
        const by = node.getAttribute && node.getAttribute('aria-labelledby');
        if (by) for (const id of by.split(/\\s+/)) {
            const label = document.getElementById(id);
            if (label) parts.push(label.textContent || '');
        }
        return NAMED.test(parts.filter(Boolean).join(' '));
    };
    for (let node = el; node && node !== document.body && node !== document.documentElement;
         node = node.parentElement) {
        if (named(node)) return true;
        const style = getComputedStyle(node);
        const boxed = style.position === 'fixed' || style.position === 'sticky' || node.tagName === 'DIALOG'
            || ['dialog', 'alertdialog', 'region'].includes(node.getAttribute('role') || '');
        if (boxed) {
            const text = (node.innerText || '').slice(0, 4000);
            if (TALKS.test(text)) return true;
        }
    }
    if (window !== window.top) return TALKS.test((document.body && document.body.innerText || '').slice(0, 4000));
    return false;
}"""

# What form_fields needs to know about an input to tell what it is for.
_DESCRIBE_FIELD_JS = """(el) => ({
    tag: el.tagName.toLowerCase(),
    type: (el.getAttribute('type') || '').toLowerCase(),
    hints: [el.name, el.id, el.getAttribute('autocomplete'), el.getAttribute('placeholder'),
            el.getAttribute('aria-label')].filter(Boolean).join(' ').toLowerCase(),
    disabled: !!el.disabled || el.readOnly === true,
})"""

_USERNAME_HINT = re.compile(r"user|e-?mail|login|e-?post|account|användar")
_MESSAGE_HINT = re.compile(r"message|ask|chat|prompt|question|send|skriv|fråga|meddelande")


def pick_form_fields(fields: list[dict]) -> dict[str, str]:
    """The username, password and message fields among described inputs, in
    page order: {"username": ref, "password": ref, "message": ref}, each only
    when found."""
    usable = [f for f in fields if not f.get("disabled") and f.get("type") not in ("hidden", "submit", "button", "checkbox", "radio")]
    found: dict[str, str] = {}
    password_at = next((i for i, f in enumerate(usable) if f.get("type") == "password"), None)
    if password_at is not None:
        found["password"] = usable[password_at]["ref"]
        before = [f for f in usable[:password_at] if f.get("tag") == "input"]
        named = [f for f in before if f.get("type") == "email" or _USERNAME_HINT.search(f.get("hints", ""))]
        if named or before:
            found["username"] = (named or before)[-1]["ref"]
    texts = [f for f in usable if f.get("tag") == "textarea" or f.get("type") in ("", "text", "search")]
    message = ([f for f in texts if f.get("tag") == "textarea" and _MESSAGE_HINT.search(f.get("hints", ""))]
               or [f for f in texts if f.get("tag") == "textarea"]
               or [f for f in texts if _MESSAGE_HINT.search(f.get("hints", ""))])
    if message and password_at is None:
        found["message"] = message[0]["ref"]
    return found
# What a scroll moved, named so a director can tell the page from a list in
# a dialog: "document", or a tag with its id, two classes and its label.
_DESCRIBE_SCROLLER_JS = """(el) => {
    if (el === (document.scrollingElement || document.documentElement)) return 'document';
    let name = el.tagName.toLowerCase();
    if (el.id) name += '#' + el.id;
    const classes = [...el.classList].slice(0, 2);
    if (classes.length) name += '.' + classes.join('.');
    const label = el.getAttribute('aria-label') || el.getAttribute('role');
    return label ? `${name} (${label})` : name;
  }"""
_GLIDE_SCROLL_JS = """([dy, ms, anchor, rampIn, rampOut]) => new Promise((resolve) => {
  const describe = """ + _DESCRIBE_SCROLLER_JS + """;
  const scrolls = (el) => {
    const s = getComputedStyle(el).overflowY;
    return (s === 'auto' || s === 'scroll' || s === 'overlay') && el.scrollHeight > el.clientHeight + 1;
  };
  const area = (el) => el.clientWidth * el.clientHeight;
  const up = (el) => {
    for (; el && el !== document.body && el !== document.documentElement; el = el.parentElement) {
      if (scrolls(el)) return el;
    }
    return null;
  };
  const inside = (root) => {
    let best = scrolls(root) ? root : null;
    for (const el of root.querySelectorAll('*')) {
      if (scrolls(el) && (!best || area(el) > area(best))) best = el;
    }
    return best;
  };
  const shown = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const dialogs = [...document.querySelectorAll('[role=dialog], [aria-modal=true], dialog[open]')].filter(shown);
  let box = anchor ? (up(anchor) || inside(anchor)) : null;
  if (!box && dialogs.length) box = inside(dialogs[dialogs.length - 1]);
  if (!box) box = up(document.elementFromPoint(innerWidth / 2, innerHeight / 2));
  box = box || document.scrollingElement || document.documentElement;
  // The glide's own clock moves at most 50 ms a frame, so after a stall it
  // carries on from where it was instead of leaping ahead.
  // A dy past either end stops there, and the ease lands on it.
  const start = box.scrollTop;
  const dist = Math.max(-start, Math.min(dy, box.scrollHeight - box.clientHeight - start));
  let last = performance.now(), clock = 0;
  // render.glide_ease: slow in, a steady middle, a short landing.
  const v = 1 / (1 - rampIn / 2 - rampOut / 2);
  const ease = (x) => x < rampIn ? v * x * x / (2 * rampIn)
    : x <= 1 - rampOut ? v * (rampIn / 2 + x - rampIn)
    : 1 - v * (1 - x) * (1 - x) / (2 * rampOut);
  const frame = (now) => {
    clock += Math.min(now - last, 50);
    last = now;
    const x = Math.min(1, clock / ms);
    box.scrollTo({ top: start + dist * ease(x), behavior: 'instant' });
    if (x < 1) requestAnimationFrame(frame);
    else resolve([box.scrollTop - start, box === (document.scrollingElement || document.documentElement),
                  start, box.clientHeight, describe(box)]);
  };
  requestAnimationFrame(frame);
})"""

# A wheel scroll has no say in what it moves, so what moved is measured: every
# scrollable box's position is marked before the wheel and compared after the
# settle, and the one that moved furthest is reported. A director wrote up a
# glide that never happened (2026-10-25); a step now says what it did.
_SCROLL_MARK_JS = """() => {
  const doc = document.scrollingElement || document.documentElement;
  const boxes = [...document.querySelectorAll('*')].filter((el) => el.scrollHeight > el.clientHeight + 1);
  window.__reelScrollMarks = [doc, ...boxes].map((el) => [el, el.scrollTop]);
}"""
_SCROLL_MOVED_JS = """() => {
  const describe = """ + _DESCRIBE_SCROLLER_JS + """;
  const marks = window.__reelScrollMarks || [];
  delete window.__reelScrollMarks;
  let best = null;
  for (const [el, top] of marks) {
    const moved = el.scrollTop - top;
    if (el.isConnected && (!best || Math.abs(moved) > Math.abs(best[1]))) best = [el, moved];
  }
  return best && best[1] ? [Math.round(best[1]), describe(best[0])] : [0, null];
}"""


def scroll_report(requested: int, moved: int, element: str | None, glide: bool = False) -> dict:
    """What a scroll step tells its director: the pixels that actually moved
    and what moved, with a warning when nothing did."""
    report: dict = {"scrolled": {"pixels": moved, "requested": requested, "element": element}}
    if requested and not moved:
        report["warning"] = (
            f"Nothing scrolled: 0 of {requested} px"
            + (" — the video holds a still page for this glide" if glide else "")
            + ". Already at the end, or the wrong box: pass ref to pick the list to move."
        )
    return report


def color_scheme_script(scheme: str) -> str:
    """Seeds a site's own theme choice before its scripts run.

    Emulating prefers-color-scheme reaches only sites that follow the system;
    a site with its own default (FlowWink's Nordbrygg defaults to light) keeps
    it until a visitor picks from its theme menu, and in takes 14 and 15 of the
    FlowWink film the director's clicks there did not hold (2026-10-25). Sites
    on next-themes keep that pick in localStorage "theme": seeded here when the
    site has none, every page starts in the scheme. A choice the site already
    stored is left alone.
    """
    return (
        "(() => { try { if (!localStorage.getItem('theme')) "
        f"localStorage.setItem('theme', {json.dumps(scheme)}); }} catch (e) {{}} }})()"
    )


# How many text matches focus_text ranks; a word that is everywhere on a
# page should not cost a round trip per occurrence.
MAX_TEXT_CANDIDATES = 20

# When get_by_text finds nothing: the smallest visible element whose text,
# loosely compared, holds the wanted text, marked so a locator can reach it.
# Loosely: dashes, quotes, spaces, ellipses and case are made alike, and a dash
# standing between spaces drops out. The Sluss film waited for "Dry-run — test
# a prompt" and never matched it, though "test a prompt" did (2026-10-28).
_LOOSE_TEXT_JS = r"""([wanted, mark]) => {
  const loose = (s) => (s || "").normalize("NFKC").toLowerCase()
    .replace(/[\u200B-\u200D\uFEFF]/g, "")
    .replace(/[\u2010-\u2015\u2212\u2E3A\u2E3B]/g, "-")
    .replace(/[\u2018\u2019\u201A\u201B\u2032\u00B4`]/g, "'")
    .replace(/[\u201C\u201D\u201E\u201F\u2033\u00AB\u00BB]/g, '"')
    .replace(/\s+-+\s+/g, " ").replace(/\s+/g, " ").trim();
  const target = loose(wanted);
  if (!target) return false;
  const skip = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "HEAD"]);
  const shown = (el) => {
    const box = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    return box.width > 0 && box.height > 0 && style.visibility !== "hidden" && style.display !== "none";
  };
  let found = null;
  const visit = (el) => {
    if (skip.has(el.tagName) || !loose(el.textContent).includes(target)) return;
    for (const child of el.children) {
      visit(child);
      if (found) return;
    }
    if (!found && shown(el) && loose(el.innerText).includes(target)) found = el;
  };
  visit(document.body);
  document.querySelectorAll(`[data-take-text="${mark}"]`).forEach((el) => el.removeAttribute("data-take-text"));
  if (!found) return false;
  found.setAttribute("data-take-text", mark);
  return true;
}"""

# (in navigation chrome, font size in px) for a text match.
_TEXT_RANK_JS = """(el) => {
  const chrome = el.closest('nav, aside, header, footer, [role=navigation], [role=menu], '
    + '[role=menubar], [role=banner], [role=complementary], [class*=sidebar], [class*=topbar]');
  return [chrome ? 1 : 0, parseFloat(getComputedStyle(el).fontSize) || 0];
}"""


def text_that_appeared(before: str, after: str, limit: int = 600) -> str:
    """The lines visible after an action that were not there before it.

    What a wait_for_text miss reports alongside "did not appear". The Sluss
    film's proof beat waited 300 s for "never left the house" while the page
    said "Stopped by your policy — nothing was sent to any model": the chat
    still held an earlier prompt, so Sluss blocked the request instead of
    routing it, and nothing in the error said so (2026-10-28).
    """
    seen = {line.strip() for line in before.splitlines()}
    new = [line.strip() for line in after.splitlines() if line.strip() and line.strip() not in seen]
    text = " | ".join(new)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def output_root() -> Path:
    return Path(os.environ.get("REEL_OUTPUT_DIR", str(DEFAULT_OUTPUT_DIR))).expanduser()


def _free_display() -> int:
    for number in range(99, 200):
        if not Path(f"/tmp/.X11-unix/X{number}").exists():
            return number
    raise RuntimeError("No free X display found")


def keeps_lead_in(session: "BrowserSession") -> bool:
    """Whether finish keeps the second of footage before the first step, as
    render.wants_lead_in decides it for rerender: not when the film opens on a
    step done offscreen, nor on a card. finish asked only about offscreen, so
    a film opening on a card showed the start page, never meant to be seen,
    between the title and the card on its first render; rerender dropped it
    (skolappar takes 1 and 2, 2026-11-20)."""
    if session.offscreen_first:
        return False
    cards = session.timeline_cards
    return not (session.timeline and cards and cards[0])


@dataclass
class BrowserSession:
    session_id: str
    start_url: str
    width: int
    height: int
    voice: str
    provider: str
    output_size: tuple[int, int] | None
    render_config: RenderConfig
    directory: Path
    display_number: int
    xvfb: subprocess.Popen[bytes]
    playwright: object
    browser: Browser
    context: BrowserContext
    page: Page
    recorder: subprocess.Popen[bytes]
    t0: float
    # The recording's size when it last grew, and when (monotonic): a stalled
    # recorder is told to the director at the step, not at the review.
    recording_size: int = 0
    recording_grew_at: float = 0.0
    recording_lost_at: float | None = None
    refs: dict[str, str] = field(default_factory=dict)
    narrations: list[tuple[float, Path, str]] = field(default_factory=list)
    timeline: list[tuple[float, Path | None, float]] = field(default_factory=list)
    # The URL each timeline step ended on: a page change is a hard cut.
    timeline_pages: list[str] = field(default_factory=list)
    # Each timeline step's minimum length in the video: QUIET_FLOOR for a step
    # silent on purpose, SEGMENT_FLOOR otherwise.
    timeline_floors: list[float] = field(default_factory=list)
    # When each page-changing action began, visible or offscreen: the shot
    # before it ends there (render.plan_segments cuts).
    timeline_cuts: list[float] = field(default_factory=list)
    # Each timeline step's page sound in the film: "full", "under" or None.
    timeline_sounds: list[str | None] = field(default_factory=list)
    # The page's sound: this session's PulseAudio sink (name, module) and
    # the ffmpeg recording it, beside screen.mp4. None without PulseAudio.
    sound_sink: tuple[str, str] | None = None
    sound_recorder: subprocess.Popen[bytes] | None = None
    # The sink's level as it plays: where a heard page pauses (sound.Ear).
    ear: Any = None
    # How the last wait for a heard page ended, for the step's result.
    listened: dict | None = None
    # When (on the session clock) that wait ended: the pause the ear heard.
    heard_until: float | None = None
    # When the screen recording was started, on time.monotonic().
    screen_started: float | None = None
    # A step done offscreen before anything was shown: the video then opens on
    # the first visible step rather than on the page it was set up from.
    offscreen_first: bool = False
    refs_stale: bool = True
    runtime_closed: bool = False
    # Monotonic time of the last tool call on this session; see touch().
    last_activity: float = 0.0
    # The browser profile made for this session; removed when it closes.
    profile_dir: Path | None = None
    annotation_counter: int = 0
    camera: Camera | None = None
    # A shot declared by begin_shot; the camera moves when its first step
    # starts, since the time between tool calls is cut from the video.
    pending_shot: tuple[float, float | None, float | None] | None = None
    # How long the pending shot's move takes (begin_shot move_seconds).
    pending_ease: float = EASE_SECONDS
    # How the pending move is tied to its line (set_shot land): "cut", "move" or None.
    pending_land: str | None = None
    # What the next shot frames, measured when it is set up (review.shot_findings).
    pending_facts: dict | None = None
    # The graphics the next narrated step shows (set_graphics): a callout,
    # a caption, and the words on the page they go with.
    pending_graphics: dict | None = None
    # The camera is framing an open dialog on its own (_frame_dialog).
    dialog_framed: bool = False
    # The camera is framing a small form alone on its page (_frame_form).
    form_framed: bool = False
    # Tabs the page opened anyway; the next step loads them in its own tab.
    popups: list = field(default_factory=list)
    # Each timeline step's speed: above 1, its footage plays as a time-lapse.
    timeline_speeds: list[float] = field(default_factory=list)
    # Recording times of the steps done offscreen: a time-lapse ends at the
    # first one after it (plan_segments hidden).
    timeline_hidden: list[float] = field(default_factory=list)
    # Each timeline step's narration length when it is a glide, else None.
    timeline_glides: list[float | None] = field(default_factory=list)
    # Each timeline step: True when it is a mid-film card (cards.json).
    timeline_cards: list[bool] = field(default_factory=list)
    # A sticky caption on screen: (annotation id, label), redrawn when the
    # camera moves so it stays inside the frame.
    sticky_caption: tuple[str, str] | None = None
    # Where the last click, hover or park left the pointer, in viewport CSS
    # pixels; None before anything moved it. Playwright does not report it.
    pointer: tuple[float, float] | None = None
    # The pointer rests on something on purpose: a hover step's menu.
    pointer_held: bool = False
    # The film shows the pointer (pointer.py): a click waits for it to glide there.
    show_pointer: bool = False

    def leave_out(self, offsets: Iterable[float]) -> None:
        """Leave steps already recorded out of the video, as if done offscreen.

        finish renders from this timeline, not from the store: a covered
        source beat that the storyboard reshot as a card was hidden in the
        store only, and its footage under the cookie dialog still played
        before the card (Agentanbud take 4, 2026-10-30).
        """
        drop = {round(offset, 3) for offset in offsets}
        keep = [index for index, (offset, _, _) in enumerate(self.timeline) if round(offset, 3) not in drop]
        if len(keep) == len(self.timeline):
            return
        if 0 not in keep:
            # The film no longer opens on that step's page.
            self.offscreen_first = True
        # A dropped step is left out like an offscreen one: a time-lapse
        # before it ends where it began.
        self.timeline_hidden = sorted([*getattr(self, "timeline_hidden", []),
                                       *(offset for offset, _, _ in self.timeline if round(offset, 3) in drop)])
        for name in ("timeline", "timeline_pages", "timeline_floors", "timeline_speeds",
                     "timeline_glides", "timeline_cards", "timeline_sounds"):
            values = getattr(self, name, None)
            if values is None:
                continue
            setattr(self, name, [values[index] for index in keep if index < len(values)])
        self.narrations = [entry for entry in self.narrations if round(entry[0], 3) not in drop]

    @classmethod
    async def create(
        cls,
        start_url: str,
        width: int,
        height: int,
        voice: str,
        provider: str = "edge",
        output_size: tuple[int, int] | None = None,
        render_config: RenderConfig | None = None,
        mask_selectors: list[str] | None = None,
        color_scheme: str | None = None,
        show_pointer: bool = True,
    ) -> "BrowserSession":
        session_id = uuid.uuid4().hex
        mask_css = mask_stylesheet(mask_selectors)
        directory = output_root() / session_id
        directory.mkdir(parents=True, exist_ok=True)
        display_number = _free_display()
        display = f":{display_number}"
        scale = capture_scale(width, height, output_size)
        geometry = screen_geometry(width, height, scale)
        xvfb = subprocess.Popen(
            ["Xvfb", display, "-screen", "0", geometry["screen"], "-ac"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(50):
            if Path(f"/tmp/.X11-unix/X{display_number}").exists():
                break
            await asyncio.sleep(0.1)
        else:
            xvfb.terminate()
            raise RuntimeError("Xvfb did not start")

        playwright = await async_playwright().start()
        # A fresh profile per session: no cookie or login carries from one
        # recording to the next. Removed again in _close_runtime.
        profile_dir = Path(tempfile.mkdtemp(prefix="reel-profile-"))
        write_quiet_profile(profile_dir)
        # The page's sound plays into a sink of this session's own.
        sink = await asyncio.to_thread(page_sound.open_sink, session_id)
        # A short buffer: by default Chrome's sound reached the sink a second
        # or more after the picture, and by a varying amount (2026-11-25).
        sound_env = {"PULSE_SINK": sink[0], "PULSE_LATENCY_MSEC": page_sound.PULSE_LATENCY_MSEC} if sink else {}
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir),
            headless=False,
            env={**os.environ, "DISPLAY": display, **sound_env},
            args=geometry["browser_args"],
            no_viewport=True,
            **({"color_scheme": color_scheme} if color_scheme else {}),
        )
        # A persistent context has no separate Browser; closing the context
        # closes the browser, which is what _close_runtime needs.
        browser = context
        # Chrome's own "Please fill out this field" bubble showed over a
        # login form while an agent's hook caption played (2026-10-09). It is
        # browser chrome, not page content; validation itself still runs.
        await context.add_init_script(
            "document.addEventListener('invalid', (e) => e.preventDefault(), true);"
        )
        await context.add_init_script(SAME_TAB_JS)
        # What the page plays, for a beat that waits for it to end and for
        # what probe and a rehearsal report.
        await context.add_init_script(page_sound.SOUND_JS)
        # The pointer the film shows is drawn in the page (pointer.py): the
        # screen's own never moves under Playwright's clicks.
        await context.add_init_script(pointer_script(show_pointer))
        if color_scheme:
            await context.add_init_script(color_scheme_script(color_scheme))
        if mask_css:
            # Applied by the browser before any page script runs, on every page
            # and frame, so a masked element is blurred from its first frame —
            # a secret never flashes past before an agent gets to mask it.
            await context.add_init_script(
                "(() => { const css = " + json.dumps(mask_css) + ";"
                " const add = () => { const s = document.createElement('style');"
                " s.dataset.reelMask = 'session'; s.textContent = css;"
                " (document.head || document.documentElement).appendChild(s); };"
                " if (document.documentElement) add();"
                " else document.addEventListener('DOMContentLoaded', add); })()"
            )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(start_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(500)
        if not await ensure_fullscreen(context, page):
            for stop in (browser.close, playwright.stop):
                try:
                    await stop()
                except Exception:
                    pass
            try:
                xvfb.terminate()
                xvfb.wait(timeout=5)
            except Exception:
                pass
            shutil.rmtree(profile_dir, ignore_errors=True)
            page_sound.close_sink(sink[1] if sink else None)
            raise RuntimeError(
                "The browser would not go fullscreen, so the recording would show its tab "
                "and address bars. Nothing was recorded; start the session again."
            )
        # Entering fullscreen, Chrome shows "To exit full screen, press and hold
        # Esc" over the top of the page for about five seconds (measured: gone
        # by 5.6 s, and it does not return on navigation or with the pointer at
        # the top edge). It is timed from the first page shown, not from launch:
        # counted from launch, a slow first page left it in the first seconds
        # of an agent's video. Recording starts after it.
        await asyncio.sleep(FULLSCREEN_NOTICE_SECONDS)
        screen_started = time.monotonic()
        recorder = start_recording(
            display, *geometry["record_size"], directory / "screen.mp4", draw_mouse=False
        )
        sound_recorder = page_sound.start_capture(sink[0], directory / page_sound.CAPTURE_FILE) if sink else None
        # Give ffmpeg one frame before t0 is recorded.
        await asyncio.sleep(0.4)
        if recorder.poll() is not None:
            exit_code = recorder.returncode
            try:
                await browser.close()
            except Exception:
                pass
            try:
                await playwright.stop()
            except Exception:
                pass
            try:
                xvfb.terminate()
                xvfb.wait(timeout=5)
            except Exception:
                pass
            shutil.rmtree(profile_dir, ignore_errors=True)
            if sound_recorder is not None:
                stop_recording(sound_recorder)
            page_sound.close_sink(sink[1] if sink else None)
            raise RuntimeError(
                f"Screen recorder exited during startup (exit code {exit_code})"
            )
        session = cls(
            session_id, start_url, width, height, voice, provider, output_size,
            render_config or RenderConfig(), directory, display_number, xvfb,
            playwright, browser, context, page, recorder, time.monotonic(),
        )
        session.profile_dir = profile_dir
        session.show_pointer = show_pointer
        session.sound_sink = sink
        session.sound_recorder = sound_recorder
        session.ear = page_sound.open_ear(sink[0]) if sink else None
        # Where the sound recording sits against the screen's is written when
        # it stops, from when its clock says it started (CaptureClock).
        session.screen_started = screen_started
        session.camera = Camera(width, height, scale)
        # A lambda: Playwright cannot wrap a builtin such as list.append.
        context.on("page", lambda popup: session.popups.append(popup))
        # Where the pointer is from the start, so the first shot parks it too:
        # left where the display put it, it rested on the opening shot's
        # diploma, under the iframe's tooltip, in three takes (2026-11-10).
        try:
            await page.mouse.move(width / 2, height / 2)
            session.pointer = (width / 2, height / 2)
        except Exception:
            pass
        return session

    async def _grab_display(self, output: Path, crop: dict | None = None, scale_to: str | None = None) -> bool:
        """One frame of the X display the recorder grabs, as a JPEG.

        Playwright's page.screenshot re-renders the page, and the recording
        caught it: in take 15 (720x900 at device scale 1.5, 2026-10-12) a
        frame shrank to the top-left with white around it at the moment of
        each screenshot — after a step, and at a preview_shot. Reading the
        screen the recorder already reads never touches the page. crop is a
        CSS-pixel box; scale_to an ffmpeg scale.
        """
        scale = self.camera.scale if self.camera is not None else 1.0
        physical = f"{round(self.width * scale)}x{round(self.height * scale)}"
        filters = []
        if crop:
            filters.append(
                f"crop={round(crop['w'] * scale)}:{round(crop['h'] * scale)}"
                f":{round(crop['x'] * scale)}:{round(crop['y'] * scale)}"
            )
        if scale_to:
            filters.append(f"scale={scale_to}")
        result = await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-loglevel", "error", "-y", "-f", "x11grab", "-draw_mouse", "0", "-video_size", physical,
             "-i", f":{self.display_number}.0", "-frames:v", "1",
             *(["-vf", ",".join(filters)] if filters else []), "-q:v", "4", str(output)],
            capture_output=True,
        )
        return result.returncode == 0 and output.is_file()

    async def _capture_glide(
        self, offset: float, start: float, distance: float, view_height: float, ms: int
    ) -> None:
        """Keep the whole page as one image, for the render to glide over.

        Painted live, a glide down a page with a large hero image came out as
        a staircase on the two-core host: Chrome painted about one frame a
        second while it scrolled (take 6, 2026-10-25). After the live glide
        every section has loaded and animated in; the render pans over this
        image at 25 fps instead, and the live footage is not used. Inner
        panels and dialogs are not on it, and keep their live footage.
        """
        image = self.directory / f"glide-{int(offset * 1000)}.jpg"
        try:
            scale = await self.page.evaluate("devicePixelRatio")
            await self.page.screenshot(path=str(image), type="jpeg", quality=90, full_page=True)
        except PlaywrightError:
            return
        record = self.directory / GLIDES_FILE
        glides = json.loads(record.read_text()) if record.is_file() else []
        glides.append({
            "offset": round(offset, 3), "image": image.name, "start": start,
            "distance": distance, "view_height": view_height, "ms": ms, "scale": scale,
        })
        record.write_text(json.dumps(glides))

    async def page_text(self) -> str:
        """The page's text as a reader sees it: what a live answer is read
        from (storyboard.watch_answer). Empty mid-navigation."""
        try:
            return await self.page.evaluate("() => document.body ? document.body.innerText : ''")
        except PlaywrightError:
            return ""

    async def main_text(self) -> str:
        """The page's main content, without its navigation, where it has one."""
        try:
            return await self.page.evaluate(
                "() => { const el = document.querySelector('main, article, [role=main], #content');"
                " return el ? el.innerText : ''; }"
            )
        except PlaywrightError:
            return ""

    async def capture_screenshot(self) -> Path:
        screenshot = self.directory / f"screenshot-{int(time.time() * 1000)}.jpg"
        if await self._grab_display(screenshot, scale_to=f"{self.width}:{self.height}"):
            return screenshot
        scale = self.camera.scale if self.camera is not None else 1.0
        if scale == 1.0:
            await self.page.screenshot(path=str(screenshot), type="jpeg", quality=80)
            return screenshot
        # Taken at the capture density and scaled to CSS size afterwards, so
        # boxes an agent reads off it are in CSS pixels. Playwright's
        # scale="css" switches the live page to scale 1 while it captures,
        # and the recording caught it: after every step the page shrank to
        # 3/4 in the top-left corner with white around it for a few frames
        # (the "flicker between pans", 2026-10-09).
        raw = screenshot.with_suffix(".raw.jpg")
        await self.page.screenshot(path=str(raw), type="jpeg", quality=90)
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-loglevel", "error", "-y", "-i", str(raw),
             "-vf", f"scale={self.width}:{self.height}", "-q:v", "4",
             str(screenshot)],
            check=True,
        )
        raw.unlink(missing_ok=True)
        return screenshot

    async def _stable_selector(self, item: Locator) -> str:
        return await item.evaluate(_STABLE_SELECTOR_JS)

    def touch(self) -> None:
        """Note that an agent is still directing this session."""
        self.last_activity = time.monotonic()

    async def observe(self, detail: str = "full") -> tuple[dict, Path | None]:
        """Capture the page and its interactive elements.

        Elements are collected in one pass inside the page. The previous loop
        asked the browser seven or so questions per element — visible? box?
        role? text? selector? — so a page with a few hundred controls took
        tens of seconds and, on a busy host, timed out (2026-10-07). The rules
        are unchanged: same selector, same visibility test as Playwright's
        (a non-empty box and not visibility:hidden), same text and refs.

        ``detail="refs"`` skips the screenshot and page text and returns only
        ref, role and text per element: what an agent needs to act, at a
        fraction of the size.
        """
        screenshot = await self.capture_screenshot() if detail != "refs" else None
        self.refs.clear()
        collected = await self.page.locator(
            "a,button,input,textarea,select,[role=button],[onclick]"
        ).evaluate_all(_COLLECT_ELEMENTS_JS)
        elements = []
        used_refs: set[str] = set()
        # Two controls with one name — the "Sign In" tab and the "Sign In"
        # button of a login form — got refs a suffix apart and nothing else
        # to tell them by; an agent clicked the tab, nothing submitted, and the
        # sign-in had to be recorded twice (2026-10-08). Say how many share a
        # name, and which of them submits a form.
        name_counts: dict[tuple[str, str], int] = {}
        for item in collected:
            key = (item["role"], item["text"].strip().lower())
            name_counts[key] = name_counts.get(key, 0) + 1
        for item in collected:
            role, text = item["role"], item["text"]
            ref = semantic_ref(role, text, item["index"], used_refs)
            self.refs[ref] = item["selector"]
            element = {"ref": ref, "role": role, "text": text}
            if detail != "refs":
                element["box"] = item["box"]
            shared = name_counts[(role, text.strip().lower())]
            if shared > 1:
                element["same_name"] = shared
            if item.get("submits"):
                element["submits_form"] = True
            elements.append(element)
        self.refs_stale = False
        payload: dict = {
            "url": self.page.url,
            "title": await self.page.title(),
            "elements": elements,
            "refs_stale": False,
            "detail": detail,
        }
        if detail != "refs":
            payload["screenshot_path"] = str(screenshot)
            payload["page_text"] = (await self.page.locator("body").inner_text())[:4000]
        return payload, screenshot

    async def _inject_spotlight(self, target: Locator) -> None:
        await target.evaluate(
            """(el) => {
                const rect = el.getBoundingClientRect();
                const accent = 'rgba(255, 193, 7, 0.95)';
                const node = document.createElement('div');
                node.dataset.videoDirectorSpotlight = 'true';
                Object.assign(node.style, {
                    position: 'fixed',
                    left: `${rect.left - 14}px`,
                    top: `${rect.top - 14}px`,
                    width: `${rect.width + 28}px`,
                    height: `${rect.height + 28}px`,
                    border: `3px solid ${accent}`,
                    borderRadius: '18px',
                    boxShadow: '0 0 0 6px rgba(255, 193, 7, 0.3), 0 0 30px 12px rgba(255, 193, 7, 0.75)',
                    pointerEvents: 'none',
                    zIndex: '2147483647',
                    transition: 'opacity 420ms ease, transform 420ms ease',
                    transform: 'scale(0.94)',
                    opacity: '1',
                });
                const halo = document.createElement('div');
                halo.dataset.videoDirectorCursorHalo = 'true';
                Object.assign(halo.style, {
                    position: 'fixed',
                    left: `${rect.left + rect.width / 2 - 18}px`,
                    top: `${rect.top + rect.height / 2 - 18}px`,
                    width: '36px', height: '36px', borderRadius: '50%',
                    border: `2px solid ${accent}`,
                    boxShadow: '0 0 0 4px rgba(255, 193, 7, 0.28), 0 0 22px rgba(255, 193, 7, 0.8)',
                    pointerEvents: 'none', zIndex: '2147483647',
                    animation: 'cursor-halo 900ms ease-out',
                });
                const pulse = document.createElement('div');
                pulse.dataset.videoDirectorClickPulse = 'true';
                Object.assign(pulse.style, {
                    position: 'fixed',
                    left: `${rect.left + rect.width / 2 - 7}px`,
                    top: `${rect.top + rect.height / 2 - 7}px`,
                    width: '14px', height: '14px', borderRadius: '50%',
                    background: accent, pointerEvents: 'none', zIndex: '2147483647',
                    animation: 'click-pulse 650ms ease-out',
                });
                const style = document.createElement('style');
                style.dataset.videoDirectorSpotlightStyle = 'true';
                style.textContent = `
                    @keyframes cursor-halo { from { transform: scale(.72); opacity: .95; } to { transform: scale(1.45); opacity: 0; } }
                    @keyframes click-pulse { from { transform: scale(.7); opacity: .95; } to { transform: scale(3.2); opacity: 0; } }
                `;
                document.head.appendChild(style);
                document.body.append(node, halo, pulse);
                requestAnimationFrame(() => {
                    node.style.transform = 'scale(1.04)';
                    node.style.opacity = '0';
                });
                setTimeout(() => {
                    node.remove(); halo.remove(); pulse.remove(); style.remove();
                }, 900);
            }"""
        )

    async def _clear_spotlights(self) -> None:
        await self.page.locator(
            "[data-video-director-spotlight]"
        ).evaluate_all("(nodes) => nodes.forEach((node) => node.remove())")

    async def _body_text(self) -> str:
        try:
            return await self.page.locator("body").inner_text(timeout=2000)
        except PlaywrightError:
            return ""

    async def _visible_text_target(self, text: str, exact: bool = False) -> Locator | None:
        text = text.strip()
        if not text:
            return None
        matches = self.page.get_by_text(text, exact=exact)
        # The first visible match in document order was the sidebar's entry
        # whenever a name was also a nav link: focus_text "reel-studio" pushed
        # in on the panel's sidebar, not its reel-studio card, in take 17
        # (2026-10-13). Rank visible matches instead: page content before
        # navigation chrome, then larger text, then document order.
        best = None
        for index in range(min(await matches.count(), MAX_TEXT_CANDIDATES)):
            candidate = matches.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                in_chrome, font_size = await candidate.evaluate(_TEXT_RANK_JS)
            except PlaywrightError:
                continue
            rank = (in_chrome, -font_size, index)
            if best is None or rank < best[0]:
                best = (rank, candidate)
        if best is None and not exact:
            return await self._loose_text_target(text)
        return best[1] if best else None

    async def _loose_text_target(self, text: str) -> Locator | None:
        """The text found loosely (_LOOSE_TEXT_JS), or None."""
        mark = hashlib.sha1(text.encode()).hexdigest()[:12]
        try:
            if await self.page.evaluate(_LOOSE_TEXT_JS, [text, mark]):
                return self.page.locator(f'[data-take-text="{mark}"]').first
        except PlaywrightError:
            pass
        return None

    async def _text_click_target(self, text: str) -> Locator | None:
        """What a click by text lands on: the visible element whose text is
        exactly it, else one containing it, raised to the button or link it
        sits in. A card with an onclick of its own takes the click from the
        text inside it."""
        target = await self._visible_text_target(text, exact=True) or await self._visible_text_target(text)
        if target is None:
            return None
        control = target.locator(
            "xpath=ancestor-or-self::*[self::a or self::button or @role='button' "
            "or @role='link' or @role='tab' or @role='menuitem' or @role='option'][1]"
        ).first
        try:
            if await control.count() and await control.is_visible():
                return control
        except PlaywrightError:
            pass
        return target

    async def _action_target(
        self, action: Action, actionable: bool = False
    ) -> Locator | None:
        """Resolve an action ref, optionally narrowing it to exact visible text."""
        assert action.ref is not None
        target = self.page.locator(self.refs[action.ref]).first
        if not action.target_text:
            return target
        base_handle = await target.element_handle()
        exact = self.page.get_by_text(action.target_text.strip(), exact=True)
        for index in range(await exact.count()):
            candidate = exact.nth(index)
            try:
                candidate_handle = await candidate.element_handle()
                in_target = (
                    candidate_handle
                    and base_handle
                    and await target.evaluate(
                        "(el, candidate) => el === candidate || el.contains(candidate)",
                        candidate_handle,
                    )
                )
                if not in_target or not await candidate.is_visible():
                    continue
                if actionable:
                    control = candidate.locator(
                        "xpath=ancestor-or-self::*[self::a or self::button "
                        "or self::input or self::textarea or self::select "
                        "or @role='button'][1]"
                    ).first
                    if await control.count():
                        return control
                return candidate
            except PlaywrightError:
                continue
        return None

    async def _box_in_viewport(self, box: dict | None) -> bool:
        if not box:
            return False
        viewport = self.page.viewport_size or {
            "width": self.width,
            "height": self.height,
        }
        return (
            box["x"] < viewport["width"]
            and box["y"] < viewport["height"]
            and box["x"] + box["width"] > 0
            and box["y"] + box["height"] > 0
        )

    async def set_shot(
        self,
        framing: str,
        zoom: float | None = None,
        focus_ref: str | None = None,
        focus_text: str | None = None,
        move_seconds: float | None = None,
        lift: bool = False,
        fit: bool = False,
        panels: bool = False,
        keep_zoom: bool = False,
        land: str | None = None,
    ) -> dict:
        """Aim the camera for the next step: framing, or an explicit zoom, on a focus.

        The move starts with the next recorded step, so the push-in lands
        while that step's narration names the thing it frames. ``lift`` puts
        the focus in the upper part of the frame instead of its middle, clear
        of the band burned-in subtitles take: a highlighted quote under the
        subtitle of the line that reads it cannot be read. ``fit`` lowers the
        zoom, when it must, until the whole focus is in frame: a quote the
        line reads cannot lose its end off the edge. ``panels`` frames a page
        of cards so the frame's edge runs between them (Camera.frame_panels);
        ``keep_zoom`` is a zoom the beat asked for, which it then does not lower.
        ``land`` ties the move to the line it plays under: it has landed by
        LAND_SHARE of the line, and under a line too short for a move it is a
        cut to the framing ("cut") or the shortest move ("move"). A
        ``move_seconds`` of 0 is a cut whatever the line.
        """
        level = zoom if zoom is not None else FRAMING_ZOOM.get(framing, 1.0)
        level = max(1.0, level)
        asked = level
        box = None
        box_is_text = False
        panel_frame: dict = {}
        note = ""
        target = None
        if level > 1.0:
            if focus_ref:
                # A ref from the latest observe, or else a CSS selector: a
                # director framed a diploma drawn in an iframe with
                # focus_ref "iframe", which is no ref, and the camera pushed in
                # on the middle of the screen, cutting the diploma's top and
                # right edge (certera.ink, 2026-11-10).
                known = focus_ref in self.refs and not self.refs_stale
                target = self.page.locator(self.refs[focus_ref] if known else focus_ref).first
                try:
                    box = await target.bounding_box(timeout=2000)
                except (PlaywrightError, PlaywrightTimeoutError):
                    box = None
            if box is None and focus_text:
                target = await self._visible_text_target(focus_text, exact=False)
                if target is not None:
                    box = await self._text_box(target, focus_text)
                    box_is_text = True
            if box is None:
                note = (
                    (f"focus_ref {focus_ref!r} is neither a ref from the latest observe nor a CSS selector "
                     "of an element on screen. " if focus_ref else "")
                    + "No focus box on screen: the camera pushes in on the current centre and follows "
                    "the next clicked element. Call observe for a fresh ref, or give focus_text."
                )
        # An element is framed whole, above the subtitles: close on a diploma or
        # a panel cut it at 2x. A line of text is framed from its start instead
        # (aim's lead). What an iframe frames is what it shows, not its box.
        element_frame = None
        if box and not box_is_text and self.camera is not None:
            box = await self._iframe_content_box(target, box) or box
            element_frame = self._above_band(box, level, keep=keep_zoom)
            level = element_frame[0]
        elif box and fit and self.camera is not None:
            level = self.camera.fit_zoom(box, level, SUBTITLE_LIFT if lift else 0.0)
        cx = cy = None
        if box and element_frame:
            cx, cy = element_frame[1], element_frame[2]
        elif box:
            if self.camera is not None:
                # Words are read from their start: frame a text focus from
                # the start of the row or card it sits in, not around its
                # middle (Camera.lead_edge).
                cx, cy = self.camera.aim(box, level, lead=box_is_text)
                if panels:
                    panel_frame = await self._frame_panels(box, level, keep_zoom)
                    if panel_frame:
                        level, cx = panel_frame["zoom"], panel_frame["cx"]
                        cy = self.camera.aim(box, level)[1]
            else:
                cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            if lift:
                cy += self.height / level * SUBTITLE_LIFT
        self.pending_shot = (level, cx, cy)
        self.pending_ease = (EASE_SECONDS if move_seconds is None else
                             0.0 if move_seconds <= 0 else min(max(move_seconds, 0.2), 3.0))
        self.pending_land = land if land in ("cut", "move") else None
        result: dict = {"camera_zoom": level}
        if level < asked:
            result["camera_fit"] = f"zoom {level:.2f} instead of {asked:g}, so the whole focus is in frame"
        if self.camera is not None:
            # What the frame will show, in CSS pixels: the centre is clamped so
            # the frame stays on the page, and an agent should not have to crop
            # screenshots to find out what it got (agent feedback, 2026-10-09).
            current = self.camera.final_state()
            state = (level, cx if cx is not None else current[1],
                     cy if cy is not None else current[2])
            frame = self.camera.view(state if level > 1.0 else (1.0, 0.0, 0.0))
            result["camera_frame"] = {k: round(frame[k]) for k in ("x", "y", "w", "h")}
            self.pending_facts = await self._shot_facts(frame, box, target if box else None) if level > 1.0 else None
            if self.pending_facts and panel_frame:
                self.pending_facts.update({key: panel_frame[key] for key in ("panels", "row_camera", "panel_camera")})
        if box:
            result["camera_centre"] = {"x": round(cx or 0), "y": round(cy or 0)}
        if note:
            result["camera_note"] = note
        return result

    async def _frame_dialog(self) -> None:
        """Frame a small modal dialog the step left open; back to wide when it closes.

        Only when the camera is wide or already on a dialog: a shot the
        director framed is theirs.
        """
        if self.camera is None:
            return
        try:
            box = await self.page.evaluate(MODAL_BOX_JS)
        except PlaywrightError:
            return
        small = bool(box) and box["width"] * box["height"] < DIALOG_MAX_SHARE * self.width * self.height
        if small:
            if self.camera.final_state()[0] > 1.01 and not self.dialog_framed:
                return
            # Lifted the subtitle_lift way, the 512x472 bulk-sign dialog came
            # out at 1.14x and was left wide (certera.ink take 2, 2026-11-10).
            level, cx, cy = self._above_band(box, DIALOG_ZOOM)
            if level < 1.15:
                return
            self.pending_shot = (level, cx, cy)
            self.pending_ease = EASE_SECONDS
            self.pending_facts = None
            self.dialog_framed = True
        elif self.dialog_framed and not box:
            self.pending_shot = (1.0, None, None)
            self.pending_ease = EASE_SECONDS
            self.pending_facts = None
            self.dialog_framed = False
        elif not box:
            await self._frame_form()

    async def _frame_form(self) -> None:
        """Frame a small form alone on its page (sign in, sign up); back to wide
        when the page holds more than that.

        Only when the camera is wide or already on the form: a shot the
        director framed is theirs.
        """
        if self.camera is None:
            return
        try:
            box = await self.page.evaluate(SMALL_FORM_JS)
        except PlaywrightError:
            return
        small = bool(box) and box["width"] * box["height"] < FORM_MAX_SHARE * self.width * self.height
        if small:
            if self.camera.final_state()[0] > 1.01 and not self.form_framed:
                return
            level, cx, cy = self._above_band(box, DIALOG_ZOOM)
            if level < 1.15:
                return
            self.pending_shot = (level, cx, cy)
            self.pending_ease = EASE_SECONDS
            self.pending_facts = None
            self.form_framed = True
        elif self.form_framed:
            self.pending_shot = (1.0, None, None)
            self.pending_ease = EASE_SECONDS
            self.pending_facts = None
            self.form_framed = False

    def _above_band(self, box: dict, zoom: float, keep: bool = False) -> tuple[float, float, float]:
        """(zoom, cx, cy) that shows a box whole, up to ``zoom``, in the part of
        the frame above the subtitle band, with a margin around it. ``keep``
        is a zoom the director asked for: the box is centred at that zoom even
        when it is too big to be seen whole (a voucher inside a remote screen
        pane, Hermes Fortnox take 1, 2026-12-12: 1.6 came out as 1.1)."""
        width, height = max(box["width"], 1.0), max(box["height"], 1.0)
        level = zoom if keep else min(zoom, self.width * (1 - 2 * FRAME_PAD) / width,
                                      self.height * (1 - FRAME_BAND - 2 * FRAME_PAD) / height)
        level = max(level, 1.0)
        view_height = self.height / level
        top = box["y"] + height / 2 - view_height * (1 - FRAME_BAND) / 2
        return level, box["x"] + width / 2, top + view_height / 2

    async def _iframe_content_box(self, target, box: dict) -> dict | None:
        """What an iframe shows, in page pixels; None when the focus is no iframe."""
        try:
            if await target.evaluate("(e) => e.tagName") != "IFRAME":
                return None
            frame = await (await target.element_handle()).content_frame()
            inner = await frame.evaluate(IFRAME_CONTENT_JS) if frame else None
        except PlaywrightError:
            return None
        if not inner:
            return None
        # Clipped to the iframe: what is scrolled out of it is not on screen.
        x0 = max(box["x"] + inner["x"], box["x"])
        y0 = max(box["y"] + inner["y"], box["y"])
        x1 = min(box["x"] + inner["x"] + inner["width"], box["x"] + box["width"])
        y1 = min(box["y"] + inner["y"] + inner["height"], box["y"] + box["height"])
        if x1 - x0 < 20 or y1 - y0 < 20:
            return None
        return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}

    async def _frames_settled(self) -> None:
        """Wait, up to FRAMES_SETTLE_MS, until the page's iframes stop changing."""
        try:
            last = await self.page.evaluate(FRAMES_SIGNATURE_JS)
            if not last:
                return
            steady = 0
            deadline = time.monotonic() + FRAMES_SETTLE_MS / 1000
            while time.monotonic() < deadline and steady < 2:
                await self.page.wait_for_timeout(FRAMES_POLL_MS)
                current = await self.page.evaluate(FRAMES_SIGNATURE_JS)
                loading = any(part.startswith(("loading", "interactive")) for part in current.split("|"))
                steady = steady + 1 if current == last and not loading else 0
                last = current
        except PlaywrightError:
            return  # mid-navigation: the step has settled as far as it can

    async def _adopt_popups(self) -> str | None:
        """Load a tab the page opened anyway in the session's own tab, and close it."""
        url = None
        while self.popups:
            popup = self.popups.pop(0)
            if popup is self.page:
                continue
            try:
                await popup.wait_for_load_state("commit", timeout=5000)
            except (PlaywrightError, PlaywrightTimeoutError):
                pass
            if popup.url and popup.url != "about:blank":
                url = popup.url
            try:
                await popup.close()
            except PlaywrightError:
                pass
        if url:
            try:
                await self.page.bring_to_front()
                await self.page.goto(url, wait_until="domcontentloaded")
            except PlaywrightError:
                return None
            self.refs_stale = True
        return url

    async def _frame_panels(self, box: dict, zoom: float, keep_zoom: bool) -> dict:
        """Where to put the frame on a page of panels; {} when it has none."""
        try:
            found = await self.page.evaluate(PANELS_JS)
        except PlaywrightError:
            return {}
        return self.camera.frame_panels(found, box, zoom, keep_zoom) if self.camera is not None and found else {}

    async def _shot_facts(self, frame: dict, box: dict | None, target: Locator | None) -> dict | None:
        """What this shot will have in its frame, for the review."""
        try:
            facts = await self.page.evaluate(SHOT_FACTS_JS, frame)
            if box is not None:
                facts["focus"] = {key: round(box[key], 1) for key in ("x", "y", "width", "height")}
            if target is not None:
                facts["font_px"] = await target.evaluate(
                    "(el) => parseFloat(getComputedStyle(el).fontSize) * (el.currentCSSZoom || 1)"
                )
            return facts
        except PlaywrightError:
            return None

    async def _text_box(self, target: Locator, text: str) -> dict | None:
        """The box of the words themselves, not of the element holding them.

        get_by_text resolves to an element, and a block element is as wide as
        its container even when its text is a short line at the left.
        """
        try:
            box = await target.evaluate(
                """(el, needle) => {
                    const want = needle.toLowerCase().replace(/\\s+/g, ' ').trim();
                    const rectOf = (range) => {
                        const b = range.getBoundingClientRect();
                        return b.width && b.height
                            ? {x: b.x, y: b.y, width: b.width, height: b.height} : null;
                    };
                    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                    let node;
                    while ((node = walker.nextNode())) {
                        const at = node.data.toLowerCase().indexOf(want);
                        if (at < 0) continue;
                        const range = document.createRange();
                        range.setStart(node, at);
                        range.setEnd(node, Math.min(node.data.length, at + want.length));
                        const rect = rectOf(range);
                        if (!rect) continue;
                        // The boxes the words sit in, out to the page's
                        // layout: the camera leads a line from where its
                        // row or card starts, not from the word. A start
                        // something else lies over (a sidebar over the
                        // page's column) is not where the row is seen to open.
                        rect.starts = [];
                        const mid = rect.y + rect.height / 2;
                        for (let a = node.parentElement; a && a !== document.body; a = a.parentElement) {
                            const b = a.getBoundingClientRect();
                            if (!(b.width && b.height && b.x <= rect.x + 0.5 && b.y <= rect.y + 0.5
                                    && b.bottom >= rect.y + rect.height - 0.5)) continue;
                            const hit = document.elementFromPoint(Math.max(b.x, 0) + 1, mid);
                            if (hit && a.contains(hit)) rect.starts.push({x: b.x, width: b.width});
                        }
                        return rect;
                    }
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    return rectOf(range);
                }""",
                text.strip(),
            )
        except PlaywrightError:
            box = None
        if box:
            return box
        try:
            return await target.bounding_box()
        except PlaywrightError:
            return None

    def _camera_now(self) -> float:
        return time.monotonic() - self.t0

    async def _follow(self, target: Locator) -> None:
        """Pan to a target that is outside the zoomed view, before acting on it."""
        if self.camera is None:
            return
        try:
            # A link to another page: the click ends this shot, and a pan to
            # it — to a sidebar entry, usually — only showed as a half-second
            # drift before the cut (2026-10-09).
            if await target.evaluate(
                "(el) => { const a = el.closest('a[href]'); if (!a) return false;"
                " const to = new URL(a.href, location.href);"
                " return to.origin + to.pathname + to.search"
                "   !== location.origin + location.pathname + location.search; }"
            ):
                return
            box = await target.bounding_box()
        except PlaywrightError:
            return
        centre = self.camera.needs_follow(box)
        if centre is None:
            return
        zoom = self.camera.final_state()[0]
        if self.camera.move(self._camera_now(), zoom, *centre):
            await self._redraw_sticky_caption()
            # Let the pan land before the click, so the viewer sees where it
            # goes before it happens.
            await asyncio.sleep(EASE_SECONDS)

    async def _park_pointer(self, x: float, y: float) -> None:
        """Move the pointer off a link or frame, the shortest way: after a
        click, and before every visible step (_clear_pointer).

        A pointer left on a link makes Chrome show the link's address in a
        status bubble at the bottom of the window, and the recording keeps
        it: "https://panel.example.com/agent/hermes-…" under a close-up in
        take 20 (2026-10-13). The pointer is visible in the video, so it is
        nudged to the nearest spot that is not a link, not sent to a corner.
        """
        try:
            spot = await self.page.evaluate(_POINTER_PARK_JS, [x, y])
            if spot:
                await self.page.mouse.move(spot[0], spot[1], steps=6)
                x, y = spot
        except PlaywrightError:
            pass
        self.pointer = (x, y)

    async def _touch_mark(self, x: float, y: float, down: bool) -> None:
        """A soft dot where a tap presses, as a phone's screen recording shows
        a finger: there is no arrow on a tablet, and a press on a canvas
        game showed nothing of its own."""
        try:
            await self.page.evaluate(TOUCH_MARK_JS, {"x": x, "y": y, "down": down})
        except PlaywrightError:
            pass

    async def _drag_to(self, x: float, y: float, to_x: float, to_y: float, ms: int, shown: bool) -> tuple[float, float]:
        """Moves a held press to to_x, to_y over ms, eased, the dot along
        with it; returns where it ends.

        The way there is played inside the page (DRAG_JS), a move for every
        16 ms by its own clock, late steps catching up, and the last move is
        a real one. Sent one
        by one from here, each move waited for the page: while recording a
        step took ~130 ms, so a 1 s drag lasted 8 s and the render cut the
        bun before it reached the oven; and a game that counts moves (a
        rolling pin flattens the dough a little per move) needs them all
        (skolappar.com, 2026-11-24). Under load a step still came every
        ~60-90 ms and the pin got 15-20 moves, not the 18 the dough needed
        inside it, so the late steps now fire the moves they missed."""
        try:
            await self.page.evaluate(
                DRAG_JS, {"x": x, "y": y, "tx": to_x, "ty": to_y, "ms": max(ms, 1), "shown": shown}
            )
        except PlaywrightError:
            pass
        await self.page.mouse.move(to_x, to_y)
        if shown:
            await self._touch_mark(to_x, to_y, True)
        return to_x, to_y

    async def _clear_pointer(self) -> None:
        """Before a visible step: move the pointer off whatever is under it now.

        A click parks it once, but the page goes on under a pointer that
        stays put: a consent banner's button closes and an ad loads where it
        was, a scroll or a new page brings a link under it. A hover step's
        pointer is left where the step put it.
        """
        if self.pointer is None or self.pointer_held:
            return
        await self._park_pointer(*self.pointer)

    async def _note_pointer(self, target: Locator, held: bool = False) -> None:
        """Remember where a click or hover on target leaves the pointer."""
        try:
            box = await target.bounding_box()
        except PlaywrightError:
            box = None
        if box:
            self.pointer = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.pointer_held = held

    async def _redraw_sticky_caption(self) -> None:
        if self.sticky_caption is None:
            return
        caption_id, label = self.sticky_caption
        try:
            await self.page.evaluate(
                caption_script(),
                {"id": caption_id, "label": label, "duration_ms": 0,
                 "sticky": True, "view": self._caption_view(),
                 "delay_ms": int(EASE_SECONDS * 1000)},
            )
        except PlaywrightError:
            self.sticky_caption = None

    def set_graphics(self, callout: str | None = None, caption: str | None = None,
                     target_text: str | None = None, emphasis: str | None = None) -> None:
        """Graphics for the next narrated step, burned in at render
        (graphics.py): a callout pointing at target_text, in on the word of
        the line that names it, and a caption, a lower third for the step.
        ``emphasis`` is words of the line: on them the camera pushes in a
        little toward target_text (Camera.emphasize)."""
        callout, caption, emphasis = (callout or "").strip(), (caption or "").strip(), (emphasis or "").strip()
        self.pending_graphics = (
            {"callout": callout, "caption": caption, "target_text": (target_text or "").strip(),
             "emphasis": emphasis}
            if callout or caption or emphasis else None
        )

    async def _graphic_entry(self, line: str, line_seconds: float, move_seconds: float) -> dict:
        """What the pending graphics show on the step that starts now: where
        the words they go with are in the frame the camera ends on, and when
        the callout comes in. A callout whose words are not in that frame is
        not shown ("dropped" says why)."""
        wanted = self.pending_graphics or {}
        view = (self.camera.view() if self.camera is not None
                else {"x": 0.0, "y": 0.0, "w": float(self.width), "h": float(self.height), "zoom": 1.0})
        box = None
        if wanted.get("target_text"):
            try:
                target = await self._visible_text_target(wanted["target_text"])
                box = frame_box(await self._text_box(target, wanted["target_text"]) if target is not None else None, view)
            except PlaywrightError:
                box = None
        entry: dict = {}
        if wanted.get("emphasis") and self.camera is not None:
            share = cue_share(wanted["emphasis"], line)
            if share is None:
                entry["emphasis_dropped"] = f"the line does not say {wanted['emphasis']!r}"
            elif line_seconds <= 0:
                # A rehearsal has no voice: nothing to time the push on, and nothing wrong.
                pass
            else:
                at = max(share * line_seconds - CALLOUT_LEAD, move_seconds + CALLOUT_AFTER_MOVE)
                if at < line_seconds - EMPHASIS_SECONDS:
                    focus = None
                    if wanted.get("target_text"):
                        try:
                            target = await self._visible_text_target(wanted["target_text"])
                            focus = await self._text_box(target, wanted["target_text"]) if target is not None else None
                        except PlaywrightError:
                            focus = None
                    entry["emphasis"] = {"at": round(at, 2), "hold": round(line_seconds - at, 2), "focus": focus}
                else:
                    entry["emphasis_dropped"] = f"{wanted['emphasis']!r} comes too late in the line for a push"
        if wanted.get("caption"):
            entry["caption"] = {"text": wanted["caption"], **({"box": box} if box else {})}
        if wanted.get("callout"):
            if box is None:
                entry["dropped"] = f"the words it points at ({wanted.get('target_text')!r}) are not in the frame"
            else:
                entry["callout"] = {
                    "text": wanted["callout"], "box": box,
                    "at": callout_seconds(wanted["callout"], line, line_seconds, move_seconds, line_seconds),
                }
        return entry

    def _move_seconds(self, line_seconds: float) -> float:
        """How long the pending shot's move takes under a line this long: a
        move tied to its line has landed while most of the line is still to
        be said, and is a cut where the line is too short for a move."""
        if self.pending_land and line_seconds > 0:
            return landing_ease(self.pending_ease, line_seconds, self.pending_land)
        return self.pending_ease

    def _shot_moves_camera(self) -> bool:
        if self.camera is None or self.pending_shot is None:
            return False
        level, cx, cy = self.pending_shot
        current = self.camera.final_state()
        target = (max(level, 1.0),
                  current[1] if cx is None else cx,
                  current[2] if cy is None else cy)
        if target[0] == 1.0 and current[0] == 1.0:
            return False
        return any(abs(a - b) > 0.5 for a, b in
                   zip(self.camera.view(target).values(), self.camera.view(current).values()))

    def _caption_view(self) -> dict | None:
        """The frame a caption drawn now will be seen in.

        A declared shot moves the camera when its step's footage starts, so a
        caption on that step belongs to the shot's frame, not the current one.
        """
        if self.camera is None:
            return None
        if self.pending_shot is not None:
            level, cx, cy = self.pending_shot
            _, current_cx, current_cy = self.camera.final_state()
            if level <= 1.0:
                return None
            view = self.camera.view((
                level,
                current_cx if cx is None else cx,
                current_cy if cy is None else cy,
            ))
        else:
            view = self.camera.view()
        return view if view["zoom"] > 1.0 else None

    async def frame_preview(self) -> tuple[Path | None, dict | None]:
        """A still of what the next shot will show: the pending shot's frame,
        or the current one, cropped from the live page.

        Taken at the capture density with a clip — not scale="css", which
        flickers the live page (see capture_screenshot) — and scaled to 960 px.
        """
        if self.camera is None:
            return None, None
        if self.pending_shot is not None:
            level, cx, cy = self.pending_shot
            _, current_cx, current_cy = self.camera.final_state()
            state = (max(level, 1.0), current_cx if cx is None else cx, current_cy if cy is None else cy)
            frame = self.camera.view(state if state[0] > 1.0 else (1.0, 0.0, 0.0))
        else:
            frame = self.camera.view()
        raw = self.directory / f"preview-{int(time.time() * 1000)}.raw.jpg"
        out = raw.with_name(raw.name.replace(".raw", ""))
        if await self._grab_display(out, crop=frame, scale_to="960:-2"):
            return out, {k: round(frame[k]) for k in ("x", "y", "w", "h")} | {"zoom": round(frame["zoom"], 2)}
        await self.page.screenshot(
            path=str(raw), type="jpeg", quality=85,
            clip={"x": frame["x"], "y": frame["y"], "width": frame["w"], "height": frame["h"]},
        )
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-loglevel", "error", "-y", "-i", str(raw), "-vf", "scale=960:-2", "-q:v", "4", str(out)],
            check=True,
        )
        raw.unlink(missing_ok=True)
        return out, {k: round(frame[k]) for k in ("x", "y", "w", "h")} | {"zoom": round(frame["zoom"], 2)}

    async def cover_of(self, text: str) -> dict | None:
        """Whether a dialog, a banner or an ad lies over this text (rehearsal)."""
        target = await self._visible_text_target(text)
        return {**await target.evaluate(FOCUS_COVER_JS), "text": text} if target is not None else None

    async def dismiss_consent(
        self, refuse: Sequence[str], managers: Sequence[str] = (), notice: Sequence[str] = ()
    ) -> str | None:
        """Get a cookie banner out of the picture without agreeing to anything.

        First a button that refuses or keeps only what is necessary. Failing
        that, a known consent manager on screen is hidden: The Register's
        Google dialog offers only "Consent" and "Manage options", and covered
        the source for the first 20 s of a film. Hiding it agrees to nothing.
        Last, a button that only acknowledges a notice ("Got it"). Never an
        accept button. Not a recorded step: it is done between steps, in
        footage the render cuts. Returns what was done, or None.
        """
        clicked = await self._click_labelled(refuse)
        if clicked:
            return clicked
        if managers:
            try:
                hidden = await self.page.evaluate(_HIDE_CONSENT_JS, list(managers))
            except PlaywrightError:
                hidden = None
            if hidden:
                await self.page.wait_for_timeout(300)
                return f"hid {hidden}"
        return await self._click_labelled(notice)

    async def _click_labelled(self, labels: Sequence[str]) -> str | None:
        """Click the first visible button whose whole label is one of these
        and that sits in a consent banner (_CONSENT_CONTEXT_JS), in the page
        or in its frames (consent managers often live in an iframe). Returns
        the label clicked, or None."""
        if not labels:
            return None
        pattern = re.compile(
            "^\\s*(?:" + "|".join(re.escape(label) for label in labels) + ")\\s*$", re.IGNORECASE
        )
        for frame in self.page.frames:
            try:
                buttons = await frame.get_by_role("button", name=pattern).all()
            except PlaywrightError:
                continue
            for button in buttons:
                try:
                    if not await button.is_visible():
                        continue
                    # Only a button in a consent banner: never "Reject" on an
                    # approval card, "OK" in a form or "Dismiss" on a notice
                    # the film is about.
                    if not await button.evaluate(_CONSENT_CONTEXT_JS):
                        continue
                    label = (await button.inner_text()).strip()
                    await self._note_pointer(button)
                    await button.click(timeout=3000)
                    await self.page.wait_for_timeout(600)
                    return label or "button"
                except PlaywrightError:
                    continue
        return None

    async def form_fields(self) -> dict[str, str]:
        """The refs of a sign-in form's username and password fields and of a
        chat's message box, from the latest observe: what a storyboard's
        login and live_answer shots type into."""
        described = []
        for ref, selector in self.refs.items():
            if ref.split(":", 1)[0] not in ("input", "textarea", "textbox"):
                continue
            try:
                about = await self.page.locator(selector).first.evaluate(_DESCRIBE_FIELD_JS)
            except PlaywrightError:
                continue
            described.append({"ref": ref, **about})
        return pick_form_fields(described)

    async def assert_visible(self, text: str) -> dict:
        target = await self._visible_text_target(text)
        if target is None:
            return {"visible": False, "box": None, "in_viewport": False}
        box = await target.bounding_box()
        return {
            "visible": True,
            "box": box,
            "in_viewport": await self._box_in_viewport(box),
        }

    async def _press_box(self, text: str) -> dict | None:
        """Where the visible element showing ``text`` is, exactly first
        (a button "1" among "1", "7", "10"), then containing it."""
        for exact in (True, False):
            found = self.page.get_by_text(text, exact=exact)
            try:
                count = await found.count()
            except Exception:
                continue
            for index in range(min(count, 20)):
                candidate = found.nth(index)
                try:
                    if await candidate.is_visible():
                        box = await candidate.bounding_box()
                        if box and box["width"] > 0 and box["height"] > 0:
                            return box
                except Exception:
                    continue
        return None

    async def error_result(self, error_type: str, message: str) -> tuple[dict, Path | None]:
        screenshot: Path | None = None
        try:
            screenshot = await self.capture_screenshot()
        except PlaywrightError:
            pass
        return {
            "ok": False,
            "error": {"type": error_type, "message": message},
            "url": self.page.url,
            "title": await self.page.title(),
            "refs_stale": self.refs_stale,
            **({"screenshot_path": str(screenshot)} if screenshot else {}),
        }, screenshot

    def recording_check(self) -> dict | None:
        """Whether the screen recording still takes the session; once it has
        stopped, every later step has no footage, so say where it stopped.
        A session with no recorder (a rehearsal, a test's stand-in) has
        nothing to lose."""
        if getattr(self, "recorder", None) is None:
            return None
        now = time.monotonic()
        try:
            size = (self.directory / "screen.mp4").stat().st_size
        except OSError:
            size = 0
        if size > self.recording_size:
            self.recording_size, self.recording_grew_at = size, now
        elif not self.recording_grew_at:
            self.recording_grew_at = now
        problem = recording_problem(self.recorder.poll() is None, size, self.recording_size, self.recording_grew_at, now)
        if problem is None:
            return None
        if self.recording_lost_at is None:
            self.recording_lost_at = self.recording_grew_at - self.t0
        return {
            "reason": problem,
            "footage_ends_at_seconds": round(self.recording_lost_at, 1),
            "message": (
                f"The screen recording stopped at about {self.recording_lost_at:.0f} s ({problem}): this step "
                "and every later one have no footage, and no rerender brings them back. Stop shooting this "
                "session and report it; the beats from there on need a new session."
            ),
        }

    async def act(self, action: Action, narration: str = "") -> tuple[dict, Path | None]:
        if not action.offscreen:
            await self._clear_pointer()
        offset = time.monotonic() - self.t0
        heard_until, self.heard_until = self.heard_until, None
        clip: Path | None = None
        duration = 0.0
        action_box: dict | None = None
        action_in_viewport: bool | None = None
        scroll_moved: float | None = None
        live_annotation_id: str | None = None
        annotation_duration = 0.0
        glide_started_at: float | None = None
        pressed_page_at: float | None = None
        # A card step's (text, background); see render.CARDS_FILE.
        card: tuple[str, str] | None = None
        # What a scroll moved: (pixels, the element's name).
        scrolled: tuple[int, str | None] | None = None
        settled_by: dict[str, str] = {}
        # Where the pointer was left by a click, to move it off a link.
        pointer: tuple[float, float] | None = None
        action_finished_at: float | None = None
        action_completed_at: float | None = None
        before_url = self.page.url
        before_text = await self._body_text() if action.wait_for_text else ""
        if action.ref and self.refs_stale:
            return await self.error_result(
                "stale_refs",
                "Element refs are stale; call observe again before using a ref.",
            )
        if action.offscreen and narration.strip():
            return await self.error_result(
                "invalid_action",
                "An offscreen step is cut from the video, so it cannot be narrated. "
                "Narrate the first visible step instead.",
            )
        if narration:
            try:
                clip = await synthesize(
                    narration, self.voice, self.directory, self.provider
                )
                duration = probe_duration(clip)
            except Exception as exc:
                return await self.error_result("narration_failed", str(exc))
        # The line is synthesized first, so the screen starts changing here,
        # not when act was called.
        action_started_at = time.monotonic() - self.t0
        try:
            action_type = action.type
            if action_type == "caption":
                label = (action.text or "").strip()
                duration_ms = action.ms or max(250, int(round(duration * 1000)))
                if not label:
                    return await self.error_result("invalid_action", "caption requires text")
                if duration_ms > 30000:
                    return await self.error_result("invalid_action", "caption duration must be 30000 ms or less")
                self.annotation_counter += 1
                live_annotation_id = annotation_id("caption", self.annotation_counter)
                # A shot declared for this step moves the camera when its
                # footage starts, after the settle. Drawn for the new frame
                # straight away, the caption showed at half size and grew with
                # the zoom; it appears once the move has landed instead.
                delay_ms = (
                    action.settle_ms + int(self._move_seconds(duration) * 1000)
                    if self._shot_moves_camera() else 0
                )
                annotation_duration = (duration_ms + delay_ms) / 1000
                await self.page.evaluate(
                    caption_script(),
                    {"id": live_annotation_id, "label": label, "duration_ms": duration_ms,
                     "sticky": action.sticky, "view": self._caption_view(),
                     "delay_ms": delay_ms},
                )
                # Any caption replaces a sticky one.
                self.sticky_caption = (live_annotation_id, label) if action.sticky else None
            elif action_type == "tap":
                # Presses on the screen itself, for a page with nothing to
                # name: a canvas game draws its keys (skolappar.com,
                # 2026-11-20). Its line plays from the first press, as a
                # glide's does from its first frame.
                # The window's own size: the browser runs with no_viewport, so
                # viewport_size is None, and a fallback of 1920x1080 put every
                # press a third too far out on a 1440x810 page (2026-11-20).
                width, height = await self.page.evaluate(WINDOW_SIZE_JS)
                shown = not (action.quiet or action.offscreen)
                for index, point in enumerate(action.points or []):
                    if index:
                        await self.page.wait_for_timeout(action.ms or TAP_GAP_MS)
                    x, y = point.x * width, point.y * height
                    if point.text:
                        # The button that shows the words, where the page
                        # put it this time.
                        box = await self._press_box(point.text)
                        if box is None:
                            return await self.error_result(
                                "element_not_found", f"No visible button shows {point.text!r} to press")
                        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                    await self.page.mouse.move(x, y)
                    if glide_started_at is None:
                        glide_started_at = time.monotonic() - self.t0
                        # The page's clock at the first press: where what it
                        # plays sits on the session's clock.
                        pressed_page_at = await page_sound.page_now(self.page) if action.until_quiet else None
                    if shown:
                        await self._touch_mark(x, y, True)
                    await self.page.mouse.down()
                    if point.is_drag:
                        x, y = await self._drag_to(x, y, point.to_x * width, point.to_y * height,
                                                   point.ms or DRAG_MS, shown)
                    else:
                        await self.page.wait_for_timeout(point.ms or TAP_PRESS_MS)
                    await self.page.mouse.up()
                    if shown:
                        await self._touch_mark(x, y, False)
                    pointer = (x, y)
                self.pointer, self.pointer_held = pointer, False
                if action.until_quiet:
                    # The page is heard before the line comments on it:
                    # Tomten's greeting, a word read aloud. To its end, or
                    # with listen to its first pause after that long.
                    self.listened = await page_sound.wait_heard(self.page, self.ear, action.listen_ms)
                    if pressed_page_at and glide_started_at is not None:
                        page_sound.record_sources(self.directory, await page_sound.heard(self.page, pressed_page_at - 0.5),
                                                  pressed_page_at, glide_started_at)
                    # react holds the camera on the page that long more.
                    self.heard_until = time.monotonic() - self.t0 + action.then_ms / 1000
                if (action.then_ms or action.until_quiet) and glide_started_at is not None:
                    # Held from the first press, which is where the step
                    # starts in the video, to then_ms after the last.
                    pressed = time.monotonic() - self.t0 - glide_started_at
                    annotation_duration = max(annotation_duration, pressed + action.then_ms / 1000)
            elif action_type == "card":
                # Nothing happens in the browser: the render cuts a card in
                # here instead of this step's footage.
                text = clean_card_text(action.text)
                background = card_background(action.background)
                if not text:
                    return await self.error_result("invalid_action", "card requires text")
                if len(text) > CARD_TEXT_MAX:
                    return await self.error_result(
                        "invalid_action", f"card text is {CARD_TEXT_MAX} characters at most: one or two lines"
                    )
                if background is None:
                    return await self.error_result(
                        "invalid_action", "card background is brand, blur or a hex colour such as #0b1320"
                    )
                if action.offscreen:
                    return await self.error_result(
                        "invalid_action", "A card is shown in the video; it cannot be offscreen"
                    )
                card = (text, background)
            elif action_type == "goto":
                if not action.url:
                    return await self.error_result("invalid_action", "goto requires url")
                # Offscreen, a slow page costs nothing on screen: give it the
                # step's own wait. GitHub's repository page missed 15 s on a
                # busy two-core host and failed a beat (2026-10-28).
                timeout = max(15000, action.wait_timeout_ms) if action.offscreen else 15000
                await self.page.goto(action.url, wait_until="domcontentloaded", timeout=timeout)
            elif action_type == "scroll_to_text":
                if not action.text or not action.text.strip():
                    return await self.error_result(
                        "invalid_action", "scroll_to_text requires text"
                    )
                target = await self._visible_text_target(action.text)
                if target is None:
                    return await self.error_result(
                        "text_not_found",
                        f"Visible text not found: {action.text}",
                    )
                box_before = await target.bounding_box()
                await target.scroll_into_view_if_needed(timeout=5000)
                action_box = await target.bounding_box()
                if box_before and action_box:
                    scroll_moved = abs(action_box["y"] - box_before["y"]) + abs(action_box["x"] - box_before["x"])
                action_in_viewport = await self._box_in_viewport(action_box)
            elif action_type == "set_zoom":
                try:
                    level = float((action.text or "").strip())
                except ValueError:
                    return await self.error_result(
                        "invalid_action", "set_zoom requires a numeric level"
                    )
                if not 0.5 <= level <= 2.0:
                    return await self.error_result(
                        "invalid_action", "set_zoom level must be between 0.5 and 2.0"
                    )
                await self.page.evaluate(
                    "(level) => { document.documentElement.style.zoom = String(level); }",
                    level,
                )
            elif action_type == "annotate":
                # Words on a page, a quote in an article, have no ref: with
                # target_text and no ref the mark goes round those words.
                by_text = not action.ref and bool((action.target_text or "").strip())
                if not by_text and (not action.ref or action.ref not in self.refs):
                    return await self.error_result(
                        "unknown_ref", f"Unknown element ref: {action.ref}"
                        + " (annotate also takes target_text and no ref)"
                    )
                normalized = validate_annotation(
                    action.style, action.text or "", action.ms or 2500
                )
                target = (await self._visible_text_target(action.target_text or "") if by_text
                          else await self._action_target(action))
                if target is None:
                    return await self.error_result(
                        "target_text_not_found",
                        f"Exact visible target text not found: {action.target_text}"
                        if not by_text else f"Visible text not found: {action.target_text}",
                    )
                await target.wait_for(state="visible", timeout=5000)
                await target.scroll_into_view_if_needed(timeout=5000)
                if not (action.quiet or action.offscreen):
                    await self._follow(target)
                box = (await self._text_box(target, action.target_text or "") if by_text
                       else await target.bounding_box())
                if not box:
                    return await self.error_result(
                        "focus_target_not_visible", f"Target has no viewport box: {action.ref or action.target_text}"
                    )
                self.annotation_counter += 1
                live_annotation_id = annotation_id(action.ref or "text", self.annotation_counter)
                annotation_duration = cast(float, normalized["duration_ms"]) / 1000
                visual_duration_ms = max(
                    cast(int, normalized["duration_ms"]), int(round(duration * 1000))
                )
                await target.evaluate(
                    "(el, id) => el.setAttribute('data-video-director-annotation-target', id)",
                    live_annotation_id,
                )
                await self.page.evaluate(
                    annotation_script(),
                    {
                        "id": live_annotation_id,
                        "kind": normalized["kind"],
                        "label": normalized["label"],
                        **({"accent": sig.current().accent} if not sig.current().is_default else {}),
                        "duration_ms": visual_duration_ms,
                        "dim": action.dim,
                        "box": box,
                        # Marked by text, the box is the words' own, not
                        # their paragraph's: it stays where it was drawn.
                        "selector": None if by_text else (
                            f"[data-video-director-annotation-target="
                            f"{live_annotation_id!r}]"
                        ),
                        "follow_target": not by_text,
                    },
                )
            elif action_type == "press_key" and not action.ref:
                # No element to aim at: the key goes to the page, as a person
                # pressing Escape to close a menu would send it (2026-10-25:
                # the director could not close one without a ref).
                key = (action.text or "").strip()
                if not key:
                    return await self.error_result(
                        "invalid_action", "press_key requires text"
                    )
                await self.page.keyboard.press(key)
            elif action_type in {"click", "click_and_wait", "type", "select_option", "press_key", "hover", "highlight", "mask", "unmask"}:
                if (action_type in {"click", "click_and_wait"} and not action.ref
                        and (action.text or "").strip()):
                    # A dashboard's session card had no ref, and the director
                    # could not open it (2026-10-25): click what shows the text.
                    target = await self._text_click_target(action.text or "")
                    if target is None:
                        return await self.error_result(
                            "text_not_found",
                            f"No visible element shows the text: {action.text}",
                        )
                else:
                    if not action.ref or action.ref not in self.refs:
                        return await self.error_result(
                            "unknown_ref", f"Unknown element ref: {action.ref}"
                            + (" (click also takes text and no ref)" if action_type in {"click", "click_and_wait"} else "")
                        )
                    target = self.page.locator(self.refs[action.ref])
                    if await target.count() == 0:
                        return await self.error_result(
                            "unknown_ref", f"Element ref no longer matches: {action.ref}"
                        )
                    target = target.first
                    if action.target_text:
                        target = await self._action_target(action, actionable=True)
                        if target is None:
                            return await self.error_result(
                                "target_text_not_found",
                                f"Exact visible target text not found: {action.target_text}",
                            )
                await target.wait_for(state="visible", timeout=5000)
                await target.scroll_into_view_if_needed(timeout=5000)
                # A quiet or offscreen step is not watched: a pan to it — to
                # the phone layout's menu button in a corner, in take 15 —
                # only showed as a whip to the corner and back (2026-10-12).
                if action_type not in {"mask", "unmask"} and not (action.quiet or action.offscreen):
                    await self._follow(target)
                if action_type in {"click", "click_and_wait"}:
                    # A click is marked by the pointer's own pulse; the yellow
                    # halo it used to get read as an effect for its own sake
                    # (research 2026-11-18). Asked for by name, it still comes.
                    if action.spotlight and "spotlight" in action.model_fields_set:
                        await self._inject_spotlight(target)
                    clicked_box = await target.bounding_box()
                    if clicked_box:
                        pointer = (clicked_box["x"] + clicked_box["width"] / 2,
                                   clicked_box["y"] + clicked_box["height"] / 2)
                        self.pointer, self.pointer_held = pointer, False
                        if self.show_pointer and not (action.quiet or action.offscreen):
                            # The arrow glides to the button and lands before
                            # the press: the viewer sees where the click goes.
                            await self.page.mouse.move(*pointer)
                            await asyncio.sleep(POINTER_GLIDE_SECONDS)
                    await target.click()
                    await self.page.wait_for_timeout(500)
                    await self._clear_spotlights()
                elif action_type == "type":
                    # {{secret:NAME}}: reel-studio types its own
                    # REEL_SECRET_NAME, so a password never passes through
                    # the directing model (gpt-5.6-luna would not take one
                    # from its environment, take 16, 2026-10-12). The field
                    # is marked data-secret, so a mask blurs it on screen.
                    secret_name, secret_value = resolve_secret(action.text or "")
                    if secret_name is not None:
                        if secret_value is None:
                            return await self.error_result(
                                "unknown_secret",
                                f"AgentTake has no secret {secret_name}. Its operator sets "
                                f"REEL_SECRET_{secret_name} in AgentTake's environment; it has: "
                                f"{', '.join(secret_names()) or 'none'}.",
                            )
                        await target.evaluate("(el) => el.setAttribute('data-secret', '')")
                        await target.fill(secret_value)
                    else:
                        await target.fill(action.text or "")
                elif action_type == "select_option":
                    option_text = (action.text or "").strip()
                    if not option_text:
                        return await self.error_result(
                            "invalid_action", "select_option requires text"
                        )
                    tag_name = await target.evaluate("(el) => el.tagName.toLowerCase()")
                    if tag_name == "select":
                        await target.select_option(label=option_text)
                    else:
                        await target.click()
                        option = self.page.get_by_role(
                            "option", name=option_text, exact=False
                        ).first
                        await self._note_pointer(option)
                        await option.click(timeout=5000)
                elif action_type == "press_key":
                    key = (action.text or "").strip()
                    if not key:
                        return await self.error_result(
                            "invalid_action", "press_key requires text"
                        )
                    await target.press(key)
                elif action_type == "hover":
                    await target.hover()
                    await self._note_pointer(target, held=True)
                elif action_type == "mask":
                    await target.evaluate(
                        "(el) => { el.dataset.reelMaskedFilter = el.style.filter || '';"
                        " el.style.setProperty('filter', 'blur(9px)', 'important'); }"
                    )
                elif action_type == "unmask":
                    await target.evaluate(
                        "(el) => { el.style.filter = el.dataset.reelMaskedFilter || '';"
                        " delete el.dataset.reelMaskedFilter; }"
                    )
                else:
                    if action.spotlight:
                        await self._inject_spotlight(target)
                    await target.evaluate(
                        "(el) => { el.dataset.videoDirectorOldOutline = el.style.outline; "
                        "el.style.outline = '4px solid #ff3b30'; }"
                    )
                    await self.page.wait_for_timeout(1500)
                    await self._clear_spotlights()
                    await target.evaluate(
                        "(el) => { el.style.outline = el.dataset.videoDirectorOldOutline || ''; "
                        "delete el.dataset.videoDirectorOldOutline; }"
                    )
            elif action_type == "scroll":
                if action.ms:
                    glide_ms = min(action.ms, GLIDE_SCROLL_MAX_MS)
                    anchor = None
                    if action.ref:
                        if action.ref not in self.refs:
                            return await self.error_result(
                                "unknown_ref", f"Unknown element ref: {action.ref}"
                            )
                        anchor = await self.page.locator(self.refs[action.ref]).first.element_handle(
                            timeout=5000
                        )
                    dy = action.dy
                    if action.text and action.text.strip():
                        # Glide until the text sits near the top: a tour that
                        # stops at the section its line is about.
                        target = await self._visible_text_target(action.text)
                        box = await target.bounding_box() if target is not None else None
                        if box is None:
                            return await self.error_result(
                                "text_not_found", f"Visible text not found: {action.text}"
                            )
                        view_height = (self.page.viewport_size or {"height": 1080})["height"]
                        dy = round(box["y"] - view_height * GLIDE_TEXT_TOP)
                    glide_started_at = time.monotonic() - self.t0
                    moved, on_document, glide_from, view_height, mover = await self.page.evaluate(
                        _GLIDE_SCROLL_JS, [dy, glide_ms, anchor, GLIDE_RAMP_IN, GLIDE_RAMP_OUT]
                    )
                    scrolled = (round(moved), mover)
                    # The glide is the footage: the step holds for all of it,
                    # stalls included (the render cuts those).
                    annotation_duration = max(
                        annotation_duration, time.monotonic() - self.t0 - glide_started_at
                    )
                    if on_document and moved:
                        await self._capture_glide(
                            glide_started_at, glide_from, moved, view_height, glide_ms
                        )
                else:
                    await self.page.evaluate(_SCROLL_MARK_JS)
                    await self.page.mouse.wheel(0, action.dy)
            elif action_type == "wait":
                await self.page.wait_for_timeout(action.ms)
                # A wait on screen is a hold the director asked for: the
                # render kept 1.4 s of a 3 s wait on the studio after sign-in,
                # and the design waiting there flashed by (certera.ink take 6,
                # 2026-11-11).
                # A time-lapse wait is shown sped up, not held: its ms is
                # the time it covers (Hermes Fortnox take 1, 2026-12-12).
                if not action.offscreen and action.speed <= 1.0:
                    annotation_duration = max(annotation_duration, min(action.ms / 1000, 20.0))
            action_finished_at = time.monotonic() - self.t0
            if self.page.url != before_url:
                self.refs_stale = True
                # A new page: whatever the camera framed is gone. Back to
                # wide, as a cut: the new page is a cut in the video too, and
                # an eased zoom-out showed its first second at the old zoom.
                if self.camera is not None:
                    self.camera.move(action_finished_at, 1.0, ease=0.0)
                self.dialog_framed = self.form_framed = False
                # A sticky caption belonged to the old page. In a single-page
                # app the old page's DOM — and the caption — survives the
                # navigation, so it is removed rather than forgotten.
                self.sticky_caption = None
                try:
                    await self.page.evaluate(
                        "() => document.querySelectorAll('[data-reel-sticky]')"
                        ".forEach((el) => el.remove())"
                    )
                except PlaywrightError:
                    pass
            try:
                await self.page.wait_for_load_state("domcontentloaded", timeout=2000)
            except PlaywrightTimeoutError:
                pass
            if action.wait_for_url:
                try:
                    await self.page.wait_for_url(
                        f"**{action.wait_for_url}**", timeout=action.wait_timeout_ms
                    )
                    settled_by["url_contains"] = action.wait_for_url
                except PlaywrightTimeoutError as exc:
                    return await self.error_result(
                        "page_not_settled",
                        f"URL did not contain {action.wait_for_url!r}: {exc}",
                    )
            if action.wait_for_text:
                deadline = time.monotonic() + action.wait_timeout_ms / 1000
                while time.monotonic() < deadline:
                    # Contained text, not the element's whole text: "The model
                    # answered" never matched "✓ The model answered in 17.4s.
                    # Chat will work.", so a test that passed read as a
                    # failure and cancelled the rest of the batch (2026-10-08).
                    if await self._visible_text_target(action.wait_for_text, exact=False):
                        settled_by["visible_text"] = action.wait_for_text
                        break
                    await self.page.wait_for_timeout(100)
                else:
                    appeared = text_that_appeared(before_text, await self._body_text())
                    shown = (
                        f" The page showed instead: {appeared}"
                        if appeared
                        else " Nothing new appeared on the page."
                    )
                    return await self.error_result(
                        "page_not_settled",
                        f"Visible text did not appear within "
                        f"{action.wait_timeout_ms} ms: {action.wait_for_text}.{shown} "
                        "The action itself already ran — do not repeat it; wait "
                        "for the text with a wait step, and set wait_timeout_ms "
                        "(up to 60000, or 600000 on an offscreen step) for slow answers.",
                    )
            await self.page.wait_for_timeout(action.settle_ms)
            await self._adopt_popups()
            await self._frames_settled()
            if action_type == "scroll" and scrolled is None:
                try:
                    moved, mover = await self.page.evaluate(_SCROLL_MOVED_JS)
                    scrolled = (int(moved), mover)
                except PlaywrightError:
                    pass
            if pointer is not None:
                await self._park_pointer(*pointer)
            action_completed_at = time.monotonic() - self.t0
        except PlaywrightTimeoutError as exc:
            if self.page.url != before_url:
                self.refs_stale = True
            return await self.error_result("timeout", str(exc))
        except (PlaywrightError, ValueError) as exc:
            try:
                await self._clear_spotlights()
            except PlaywrightError:
                pass
            if self.page.url != before_url:
                self.refs_stale = True
            return await self.error_result("action_failed", str(exc))
        # A glide is filmed from its first frame, so its line plays over the
        # move; timed after the action, the move fell in the gap between
        # steps that the render cuts. Its first frame is when it starts, not
        # when act was called: the narration is synthesized in between, and
        # take 4 opened on four seconds of a still page and lost the end of
        # the glide (2026-10-24).
        if action_type in PAGE_CHANGING_ACTIONS:
            self.timeline_cuts.append(action_started_at)
        glide = action_type == "scroll" and bool(action.ms)
        if (glide or action_type == "tap") and glide_started_at is not None:
            offset = glide_started_at
        elif not glide and action.narration_timing == "after_action" and action_finished_at is not None:
            offset = action_finished_at
        elif not glide and action.narration_timing == "after_settle" and action_completed_at is not None:
            # TTS is prepared before the browser action; align narration with
            # the settled visual state rather than with synthesis start.
            offset = action_completed_at
        if heard_until is not None and narration.strip() and not action.offscreen:
            # The line after a heard page starts where the ear heard its
            # pause, not where this step came round: the step before ended,
            # was reported, and this line was synthesized in between, and
            # the line came in two seconds late, mid-sentence in the day's
            # voice (julkalender, 2026-11-25). The footage from the pause is
            # this step's, the page going on under the line.
            offset = min(offset, heard_until)
        if self.pending_shot is None and card is None and not action.offscreen:
            await self._frame_dialog()
        moved_seconds = 0.0
        if self.pending_shot is not None and self.camera is not None and card is None:
            # The shot's move starts where this step's footage starts in the
            # video: at its narration, after the action has settled. Timed
            # from the start of the act call, it eased during the action and
            # the settle — footage the segmented render cuts — so most
            # push-ins reached the video as a jump to the zoomed frame, not a
            # move (found comparing cut boundaries, 2026-10-09).
            ease = self._move_seconds(duration)
            if self.camera.move(offset, *self.pending_shot, ease=ease):
                moved_seconds = ease
                if self.pending_facts:
                    self.camera.keys[-1]["facts"] = self.pending_facts
                await self._redraw_sticky_caption()
            self.pending_shot = None
            self.pending_land = None
        graphic: dict = {}
        if self.pending_graphics and not action.offscreen and card is None:
            # Placed in the frame the camera ends on, which is known now.
            graphic = await self._graphic_entry(narration, duration, moved_seconds)
            self.pending_graphics = None
            if graphic.get("callout"):
                # Read before the step ends, under however short a line.
                annotation_duration = max(annotation_duration, graphic["callout"]["at"] + CALLOUT_MIN_SECONDS)
            if graphic.get("emphasis") and self.camera is not None:
                push = graphic["emphasis"]
                self.camera.emphasize(offset + push["at"], push["hold"], push.get("focus"))
        hold_duration = annotation_hold_seconds(duration, annotation_duration)
        if action.offscreen:
            # Done, but not part of the video: it adds nothing to the timeline
            # the renderer cuts from, so the footage around it is cut away.
            if not self.timeline:
                self.offscreen_first = True
            self.timeline_hidden.append(action_started_at)
        else:
            if clip:
                self.narrations.append((offset, clip, narration))
            self.timeline.append((offset, clip, hold_duration))
            self.timeline_pages.append(self.page.url)
            self.timeline_floors.append(QUIET_FLOOR if action.quiet else SEGMENT_FLOOR)
            self.timeline_speeds.append(action.speed)
            self.timeline_glides.append(duration if glide else None)
            self.timeline_cards.append(card is not None)
            self.timeline_sounds.append(action.sound or None)
            if card is not None:
                record_card(self.directory, offset, *card)
            shown = {key: graphic[key] for key in ("callout", "caption") if graphic.get(key)}
            if shown:
                record_graphic(self.directory, offset, shown)
        if hold_duration and card is None:
            elapsed = time.monotonic() - (self.t0 + offset)
            padding_applied = elapsed < hold_duration
            if elapsed < hold_duration:
                await asyncio.sleep(hold_duration - elapsed)
        else:
            padding_applied = False
        if live_annotation_id and not (
            self.sticky_caption and self.sticky_caption[0] == live_annotation_id
        ):
            await self.page.evaluate(
                "(id) => document.querySelector(`[data-annotation-id=\"${id}\"]`)?.remove()",
                live_annotation_id,
            )
        # Checked after every step: a browser that has left fullscreen shows its
        # chrome in every frame from then on.
        chrome_restored = False
        try:
            if await self.page.evaluate(CHROME_PIXELS_JS) != [0, 0]:
                chrome_restored = await ensure_fullscreen(self.page.context, self.page)
        except PlaywrightError:
            pass  # mid-navigation: the next step checks again
        # What the line plays over: a menu left open from an earlier step is
        # in every frame of it (FlowWink film, 2026-10-25). review_session
        # reads the counts.
        try:
            open_overlays = await self.page.evaluate(OPEN_OVERLAYS_JS)
        except PlaywrightError:
            open_overlays = None
        # And whether the text the line waited for is in front: a consent
        # dialog over a headline passes wait_for_text (focus_findings).
        focus_cover = None
        if narration.strip() and not action.offscreen and action.wait_for_text:
            try:
                target = await self._visible_text_target(action.wait_for_text)
                if target is not None:
                    focus_cover = {**await target.evaluate(FOCUS_COVER_JS), "text": action.wait_for_text}
            except PlaywrightError:
                focus_cover = None
        screenshot = await self.capture_screenshot()
        result = {
            "ok": True,
            "offset_seconds": round(offset, 3),
            "url": self.page.url,
            "title": await self.page.title(),
            "changed": self.page.url != before_url,
            "narration_duration": round(duration, 3),
            # The clip's file name in the session directory, so a rerender
            # can reuse it while the line is unchanged.
            **({"narration_clip": clip.name} if clip else {}),
            "visual_hold_duration": round(hold_duration, 3),
            "padding_applied": padding_applied,
            **({"listened": self.listened} if self.listened else {}),
            "refs_stale": self.refs_stale,
            "screenshot_path": str(screenshot),
        }
        self.listened = None
        if open_overlays is not None:
            result["open_overlays"] = open_overlays
        if graphic:
            result["graphics"] = {key: ({k: v for k, v in value.items() if k != "focus"} if key == "emphasis" else value)
                                  for key, value in graphic.items()}
        lost = self.recording_check()
        if lost:
            result["recording_lost"] = lost
        if focus_cover is not None:
            result["focus_cover"] = focus_cover
            if focus_covered(focus_cover):
                result["warning"] = (
                    f"This line plays over a covered page: {describe_cover(focus_cover)}. "
                    "Close or avoid it and retake the step."
                )
        if settled_by:
            result["settled_by"] = settled_by
        if action_completed_at is not None:
            result["settled_at_seconds"] = round(action_completed_at, 3)
        result["started_at_seconds"] = round(action_started_at, 3)
        if action_type == "scroll_to_text":
            result.update({"box": action_box, "in_viewport": action_in_viewport})
            if scroll_moved is not None:
                # Whether the page moved to get there: a camera that stays on
                # the page pans to the text, or cuts when the page jumped.
                result["moved_px"] = round(scroll_moved)
        if scrolled is not None:
            result.update(scroll_report(action.dy, *scrolled, glide=glide))
        if live_annotation_id:
            result["annotation_id"] = live_annotation_id
        if live_annotation_id or glide or annotation_duration:
            result["annotation_duration"] = round(annotation_duration, 3)
        if card is not None:
            result["card"] = {"text": card[0], "background": card[1]}
            result["hint"] = (
                "The video shows this card here, with this step's line spoken over it; the "
                "screenshot is the page behind it. storyboard after finish shows the card."
            )
        if chrome_restored:
            result["hint"] = (
                "The browser had left fullscreen and showed its tab and address bars; it is back "
                "in fullscreen now. Chrome shows an 'exit full screen' notice for about 5 s — do "
                "the next steps offscreen or wait 6 s before the next visible beat, and check "
                "storyboard for frames with the bars."
            )
        return result, screenshot

    def status(self) -> dict:
        elapsed = time.monotonic() - self.t0
        narrated = sum(probe_duration(clip) for _, clip, _ in self.narrations)
        return {
            "elapsed_seconds": round(elapsed, 3),
            "recorded_steps": len(self.timeline),
            "total_narrated_seconds": round(narrated, 3),
            "estimated_video_length": round(self.estimated_length(elapsed), 3),
        }

    def estimated_length(self, elapsed: float) -> float:
        """How long the finished video will be if the session ends now.

        It used to be the wall-clock time since start, which counts the
        minutes an agent spends thinking between calls; those are cut from
        the video. An agent read 800 s on a take that rendered at 92 s and
        suspected its pauses were being recorded (2026-10-09). This is the
        renderer's own plan for the steps so far, plus the title and
        call-to-action cards.
        """
        if not segmented_render_enabled():
            return elapsed
        segments, _ = plan_segments(
            self.timeline, max(elapsed, 0.001), self.timeline_floors,
            keeps_lead_in(self), self.timeline_speeds, None, self.timeline_glides,
            cards=self.timeline_cards, cuts=self.timeline_cuts, hidden=getattr(self, "timeline_hidden", None),
        )
        cards = CARD_DURATION * (
            bool(self.render_config.title.strip() and self.render_config.title_at == "card")
            + bool(self.render_config.cta_url.strip())
        )
        return sum(segment.output_duration for segment in segments) + cards

    def _stop_sound(self) -> None:
        ear, self.ear = self.ear, None
        if ear is not None:
            ear.close()
        recorder, self.sound_recorder = self.sound_recorder, None
        if recorder is None:
            return
        stopped_at = time.monotonic()
        try:
            stop_recording(recorder)
        except Exception:
            pass
        capture = self.directory / page_sound.CAPTURE_FILE
        clock = getattr(recorder, "clock", None)
        started = clock.started if clock is not None and clock.started is not None else (
            page_sound.anchored_start(capture, stopped_at) if capture.is_file() else None)
        screen_started = self.screen_started
        if started is not None and screen_started is not None:
            # The sound recording's time of the screen recording's start.
            page_sound.record_span(self.directory, page_sound.CAPTURE_FILE, 0.0,
                                   screen_started - started - page_sound.SCREEN_START_LAG)

    def _finish_media(self) -> Path:
        stop_recording(self.recorder)
        self._stop_sound()
        video = self.directory / "screen.mp4"
        size = video.stat().st_size if video.is_file() else 0
        if size == 0:
            raise FileNotFoundError(
                f"Recording is missing or empty: {video} (size={size} bytes)"
            )
        try:
            probe_duration(video)
        except Exception as exc:
            raise RuntimeError(
                f"Recording is unreadable: {video} (size={size} bytes): {exc}"
            ) from exc
        final = self.directory / "video.mp4"
        if self.camera is not None:
            self.camera.save(self.directory)
        if segmented_render_enabled():
            result = segmented_render(
                video, self.timeline, final, self.output_size,
                self.render_config, self.camera, self.timeline_pages,
                self.timeline_floors, keeps_lead_in(self), self.timeline_speeds,
                self.timeline_glides, cuts=self.timeline_cuts,
                sounds=self.timeline_sounds, hidden=self.timeline_hidden,
            )
            write_storyboard(self.directory, final, result.timeline)
        else:
            mux_narration(
                video,
                [(offset, clip) for offset, clip, _ in self.narrations],
                final,
                self.output_size,
                self.render_config,
                self.camera,
            )
        if not final.is_file() or final.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not produce a playable video")
        return final

    async def finish(self) -> Path:
        try:
            return await asyncio.to_thread(self._finish_media)
        finally:
            await self._close_runtime()

    async def abort(self) -> None:
        """Tear down the runtime without producing a video (force delete)."""
        try:
            stop_recording(self.recorder)
        except Exception:
            pass
        self._stop_sound()
        await self._close_runtime()

    async def _close_runtime(self) -> None:
        if not self.runtime_closed:
            try:
                await self.browser.close()
            except Exception:
                pass
            try:
                await self.playwright.stop()
            except Exception:
                pass
            try:
                self.xvfb.terminate()
            except Exception:
                pass
            try:
                self.xvfb.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.xvfb.kill()
            if self.profile_dir is not None:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            self._stop_sound()
            page_sound.close_sink(self.sound_sink[1] if self.sound_sink else None)
            self.runtime_closed = True
