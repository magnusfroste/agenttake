"""Storyboards: the director writes the film, AgentTake shoots it.

Sixteen takes of the FlowWink film failed on procedure, never on writing: an
intro skipped, a menu left open, a glide reported as moving when it did not
(2026-10-25). A director model is good at research and at writing lines; it is
not good at issuing seventy low-level acts in the right order. So the director
hands over beats — {shot, line, source?, plus the shot's fields} — and each
shot type is a recipe of engine actions that has been shot before.

This module is the part that needs no browser: the beat model, the checks
plan_storyboard runs before anything records, the recipes (pure functions from
a beat to a list of ops) and the runner that plays ops against a session.
"""

from __future__ import annotations

import asyncio
import html
import re
import time
import unicodedata
import urllib.parse
from typing import Any, Awaitable, Callable, Literal, get_args

from pydantic import BaseModel, Field, ValidationError

from . import sensitive
from . import signature as sig
from . import sound as page_sound
from .camera import PUSH_ZOOM
from .graphics import check_callout, check_caption, cue_share, said_at
from .review import describe_cover, focus_covered, normalize_line
from .schema import DRAG_MS, OFFSCREEN_WAIT_MAX_MS, TapPoint, secret_names, tap_points_json_schema


ShotType = Literal[
    "source", "highlight", "source_card", "card", "image", "page_tour", "login", "system", "live_answer", "cta",
]
SHOT_TYPES: tuple[str, ...] = get_args(ShotType)

# What each shot needs besides its line, and what it does with it: the menu
# the director picks from, stated once for the tool schema, the checks and
# the handbook.
# The shots whose recipe moves the camera: only these take a beat's camera.
CAMERA_SHOTS = {"source", "highlight", "system", "live_answer", "cta"}
# How the camera gets to its framing. Left out, the shot decides: a push-in
# that has landed early in the line, a cut under a line too short for a move,
# and on a page the beat before already shows, a pan to the new words.
MoveKind = Literal["push", "cut", "stay"]
MOVE_KINDS: tuple[str, ...] = get_args(MoveKind)
# The longest a push-in takes, and a pan across a page the camera stays on:
# under a line both have landed by camera.LAND_SHARE of it.
PUSH_SECONDS = 0.7
PAN_SECONDS = 0.8
SHOT_FIELDS: dict[str, str] = {
    "source": "url, wait_for_text (the headline): opens the article, closes a consent banner offscreen without accepting it, "
              "settles, then a slow push-in on the headline",
    "highlight": "text (a short quote on the page), url optional (default: the page before), source: "
                 "scrolls to the words, marks them, close shot kept above the subtitle band",
    "source_card": "source (the article), text (its headline or a short quote, word for word), publication "
                   "optional (default: the site's name), date optional: the quote on a clean card with the "
                   "publication, the date and the URL, for a source the camera cannot show (a paywall, a 403, "
                   "a page covered by dialogs)",
    "card": "text, background optional (auto, brand, blur, a colour, or an https image), source when it states a number",
    "image": "url (an https image), caption optional (a lower third): a slow Ken Burns drift over the still",
    "page_tour": "url, wait_for_text optional, until_text optional (a heading further down): a glide from the "
                 "hero, slow at first, to until_text or as far as a readable pace gets in the line, once per page",
    "login": "url (the sign-in page), username, password_secret (a secret's NAME), wait_for_text (what the "
             "page after sign-in shows): signs in offscreen, line optional",
    "system": "url, wait_for_text, zoom optional (page zoom 0.5-2, for readable text), camera optional (how "
              "close the camera goes, 1-2.5, default 1.3), move optional, callout optional (a label of five "
              "words at most that points at wait_for_text, in on the word of the line that names it), caption "
              "optional (a lower third for the beat: where and when, \"02:14 · Inbox\"): a page, or one "
              "section of a page, framed on wait_for_text; the push-in has landed early in the line, a short "
              "line cuts straight to the framing, and a beat on the page the beat before shows stays there "
              "and pans; wait_for_text may be left out on a page with no text to find (a canvas game): "
              "the shot then shows the whole screen; start optional (presses done offscreen after the page "
              "opens, to get past a start screen: a button's text, or {x, y} as fractions of the screen for a "
              "drawn one); taps optional (presses on camera while the line plays: a list of {x, y, ms}, "
              "fractions of the screen, ms holds a press — a key played, a pedal held; with to_x and to_y a "
              "press drags there over ms, default 700 — a piece pulled onto a board; a soft dot marks each); "
              "setup optional (a JavaScript statement run offscreen before the camera rolls: a game's own "
              "hook to fix a random task, window.__kl.setTask(7, 0)); "
              "expect optional (a JavaScript expression true once the presses did what the line says: "
              "SCENES.bakery.rollDone; still false, the beat failed); react optional (seconds, up to 6, the "
              "camera stays on the game after the last press so its answer is seen before the cut); sound "
              "optional (the page's own sound: under, heard under the line; first, the taps' sound heard "
              "at full level and then the line, a commentator's; listen optional, about the seconds heard: the line comes in at the next pause)",
    "live_answer": "input_text, wait_for_text optional (words the answer must have), timeout optional (seconds, "
                   "default 120), url optional (default: the page before): sends offscreen, waits until the "
                   "answer stops growing, shows it; camera optional (1-2.5, default 1.5)",
    "cta": "url, wait_for_text optional: the page the viewer should go to",
}

# Shots that take graphics over the page: a callout and a lower third.
GRAPHIC_SHOTS = {"system"}

# Shots that state something about the world: the viewer is owed where it
# comes from. A card counts when it carries a number.
CLAIM_SHOTS = {"source", "highlight", "source_card"}
# Shots that show a source's own page: when its text is covered there, the
# beat is shot as a source card instead.
CARD_FALLBACK_SHOTS = {"source", "highlight"}
# Behind a sign-in: a 401 or a redirect to a login form is expected there.
PRIVATE_SHOTS = {"system", "live_answer"}

# 150 words a minute, the pace of the voices AgentTake uses.
WORDS_PER_SECOND = 2.5
# A Swedish read is slower: the Agentanbud film planned at 55 s cut at 72 s
# with an ElevenLabs voice (2026-10-30), about 1.9 words a second.
WORDS_PER_SECOND_BY_LANGUAGE = {"en": WORDS_PER_SECOND, "sv": 1.9}
# What the source marks say, in the film's language: "Source:" over a
# Swedish film read as a mistake (Agentanbud, 2026-10-30).
SOURCE_LABEL = {"en": "Source", "sv": "Källa"}
QUOTE_LABEL = {"en": "Quote", "sv": "Citat"}
# Common words no English line has: "En stund tillsammans. Varje dag, fram
# till jul." has no å, ä or ö and none of the first ten (Kotten, 2026-11-24).
_SWEDISH = re.compile(r"[åäö]|\b(?:och|är|det|att|inte|för|som|med|den|har|ett|vi|ni|av|hur|vad|vill|ska|"
                      r"varje|fram|tillsammans|också|bara|eller)\b", re.IGNORECASE)
# The least a shot holds however short its line: a glide needs time to move,
# a card time to be read.
SHOT_MIN_SECONDS = {"card": 2.5, "source_card": 3.0, "image": 3.0, "page_tour": 6.0}
DEFAULT_MIN_SECONDS = 1.5
# A "one minute" film may run a little over; past this it is not one minute.
LENGTH_TOLERANCE_SECONDS = 10
LONG_LINE_WORDS = 35
LONG_QUOTE_CHARS = 200

# A scroll to a beat's words that moved the page less than this did not jump.
PAGE_MOVED_PX = 4
GLIDE_MIN_MS = 6000
GLIDE_MAX_MS = 20000
# How fast a tour moves on average with no until_text, in CSS px a second.
# A tour used to glide to the footer in its line's time: sluss.eu is 13,700 px
# and went by at 2,000 px a second, too fast to follow (take 2, 2026-11-02).
# At this pace a six-second line covers about two and a half screens.
PAGE_TOUR_PX_PER_SECOND = 400
OPEN_TIMEOUT_MS = 30000
# A live answer has landed when the page's new text, the question left out,
# has stopped growing this long; under ANSWER_MIN_CHARS it is a "thinking"
# indicator, not an answer yet.
ANSWER_QUIET_SECONDS = 3.0
ANSWER_MIN_CHARS = 20
ANSWER_POLL_SECONDS = 0.5
# A beat's expect is read in the page for this long after its presses. The
# bakery's dough never rolled in Kotten take 3 (2026-11-24) and nothing said
# so until a contact sheet showed a still oven: a canvas game has no words to
# wait for, so the game's own state is what tells.
EXPECT_SECONDS = 4.0
EXPECT_POLL_SECONDS = 0.25
EXPECT_MAX_CHARS = 300
# A beat's react: seconds the camera stays on the game after the last press.
REACT_MAX_SECONDS = 6.0
SIGN_IN_TIMEOUT_MS = 30000
IMAGE_READY = "image ready"
IMAGE_FAILED = "image failed"

# A cookie banner is closed without agreeing to anything: a button that
# refuses, else the consent manager is hidden from the page, else a button
# that only acknowledges a notice. There is no accept label on purpose.
CONSENT_REFUSE = (
    "Reject all", "Reject all cookies", "Reject", "Decline all", "Decline", "Refuse all", "Deny all", "Deny",
    "Do not consent", "Continue without accepting", "Only essential", "Essential only",
    "Only essential cookies", "Only necessary", "Necessary only", "Necessary cookies only",
    "Use necessary cookies only", "Endast nödvändiga", "Neka alla", "Avvisa alla",
    "Tillåt nödvändiga", "Tillåt endast nödvändiga",  # SVT (2026-10-31)
    "Alle ablehnen", "Nur notwendige", "Tout refuser", "Continuer sans accepter",
)
CONSENT_MANAGERS = (
    ".fc-consent-root",                                   # Google Funding Choices (The Register)
    "#onetrust-consent-sdk", "#CybotCookiebotDialog", "#usercentrics-root", "#usercentrics-cmp-ui",
    "#didomi-host", ".qc-cmp2-container", "[id^='sp_message_container']",
    "#truste-consent-track", ".truste_box_overlay", "#cmpbox", "#cmpbox2",
    "#cookie-information-template-wrapper", "#coiOverlay",  # Cookie Information (upphandlingsmyndigheten.se)
    "dialog.CookieConsent__root",                         # SVT
    "iframe[title*='consent' i]",
)
CONSENT_NOTICE = ("Got it", "OK", "Okay", "I understand", "Dismiss")


class StoryBeat(BaseModel):
    shot: ShotType = Field(description="The shot type: " + "; ".join(f"{k}: {v}" for k, v in SHOT_FIELDS.items()))
    line: str = Field(default="", description="The narration for this beat, spoken once over the shot.")
    label: str = Field(default="", description="A short name for the beat, used in reports.")
    source: str | None = Field(default=None, description="The URL a claim comes from.")
    url: str | None = None
    wait_for_text: str | None = None
    text: str | None = None
    background: str | None = None
    caption: str | None = None
    publication: str | None = None
    date: str | None = None
    username: str | None = None
    password_secret: str | None = None
    zoom: float | None = Field(default=None, ge=0.5, le=2.0, description="system: the page's own zoom.")
    camera: float | None = Field(
        default=None, ge=1.0, le=2.5,
        description="How close the camera goes: 1 is the whole page, 2.5 the closest. "
                    "source, highlight, system, live_answer and cta have a default of their own.",
    )
    move: MoveKind | None = Field(
        default=None,
        description="How the camera gets to its framing: push (wide, then a push-in that has landed early in "
                    "the line), cut (the shot opens already framed and stands still), stay (system: the page "
                    "the beat before shows is not opened again, the camera pans to wait_for_text). Left out, "
                    "the shot picks by the line's length and the page.",
    )
    callout: str | None = Field(
        default=None,
        description="system: a label that points at wait_for_text while the line plays, as a news programme "
                    "flashes a key figure: five words at most, words the page shows or the line says, never "
                    "a claim of its own. It comes in on the word of the line that names it.",
    )
    emphasis: str | None = Field(
        default=None,
        description="system: words of the line, word for word: as they are said the camera pushes in a "
                    "little (8 %, a quarter of a second) toward wait_for_text and lets go when the line ends. "
                    "Once or twice a film, on the word that carries the point; on every beat it is noise.",
    )
    input_text: str | None = None
    until_text: str | None = Field(default=None, description="page_tour: the heading the glide stops at.")
    start: list[str | TapPoint] | None = Field(
        default=None,
        description="system: presses done offscreen after the page opens, to get past a start screen: a "
                    "button's text, or {x, y} as fractions of the screen for a button a canvas draws.",
    )
    taps: list[TapPoint] | None = Field(
        default=None,
        description="system: presses on camera while the line plays, spread over it: {x, y, ms} as fractions "
                    "of the screen, ms holding a press (a pedal); with to_x, to_y the press drags there over ms "
                    "(default 700). For a page with nothing to name: a canvas game. {text} presses the button "
                    "that shows those words, wherever it is: answers a page shuffles.",
    )
    setup: str | None = Field(
        default=None,
        description="system: a JavaScript statement run in the page offscreen, after the start presses and "
                    "before the camera rolls: a game's own hook to fix what it would draw at random, so the "
                    "line and the presses fit it (window.__kl.setTask(7, 0): Klockan asks for seven), or "
                    "Math.random held for one call (Tiokamrater: always 9 + ? = 10). It changes only the "
                    "filmed browser, never the page itself; never use it to show what a real user would not see.",
    )
    expect: str | None = Field(
        default=None,
        description="system: a JavaScript expression that is true once the beat's presses did what the line "
                    "says, read in the page right after them (up to 4 s): SCENES.bakery.rollDone, "
                    "document.body.innerText.includes('Blomman är glad'). Still false, the beat failed: a "
                    "rehearsal says so, a shoot reports it failed so it is retaken. For a canvas game, where "
                    "there are no words to wait for.",
    )
    react: float | None = Field(
        default=None, ge=0, le=REACT_MAX_SECONDS,
        description="system with taps: seconds the camera stays on the page after the last press, however "
                    "soon the line ends, so what the press sets off is seen before the cut: a card that flies "
                    "in, an oven that bakes. 1.5-3 for an animation; left out, the beat ends with its line.",
    )
    sound: Literal["under", "first"] | None = Field(
        default=None,
        description="system: the page's own sound in the film. under: heard under the line, lower than the "
                    "voice (a game's words read aloud). first: the taps' sound is heard first at full level "
                    "(Tomten's greeting), and the line comes when the page has gone quiet, a comment on what "
                    "was heard; needs taps. Left out, the page is silent.",
    )
    listen: float | None = Field(
        default=None, ge=1, le=page_sound.QUIET_WAIT_MAX_MS / 1000,
        description="sound first: about the seconds the page is heard before the line, when it goes on "
                    "after what the line comments on (Tomten's greeting, then the day's voice: listen 8). "
                    "The line comes in at the page's first pause after that, as a person waits for the end "
                    f"of a sentence (at most {page_sound.PAUSE_SEARCH_MS // 1000} s later). Left out, the line comes "
                    "in where the first sound the page plays ends and it pauses (the greeting, not the day's "
                    f"voice after it), or once it goes quiet, up to {page_sound.QUIET_WAIT_MAX_MS // 1000} s.",
    )
    timeout: float = Field(default=120, ge=1, le=OFFSCREEN_WAIT_MAX_MS / 1000)


def beats_json_schema() -> dict[str, Any]:
    """The beat object as inline JSON Schema (no $ref, as for actions)."""
    properties: dict[str, Any] = {
        "shot": {"type": "string", "enum": list(SHOT_TYPES),
                 "description": "; ".join(f"{k}: {v}" for k, v in SHOT_FIELDS.items())},
        "line": {"type": "string", "description": "The narration, spoken once over the shot"},
        "label": {"type": "string"},
        "source": {"type": "string", "description": "The URL a claim comes from"},
        "zoom": {"type": "number", "minimum": 0.5, "maximum": 2.0, "description": "system: the page's own zoom"},
        "camera": {"type": "number", "minimum": 1.0, "maximum": 2.5,
                   "description": "How close the camera goes: 1 is the whole page. source, highlight, system, "
                                  "live_answer and cta only"},
        "move": {"type": "string", "enum": list(MOVE_KINDS),
                 "description": "How the camera gets to its framing: push, cut (opens framed, stands still) or "
                                "stay (system: stays on the page the beat before shows and pans). Left out, "
                                "the shot picks by the line's length and the page"},
        "callout": {"type": "string",
                    "description": "system: a label pointing at wait_for_text, five words at most, words the "
                                   "page shows or the line says; in on the word of the line that names it"},
        "emphasis": {"type": "string",
                     "description": "system: words of the line; as they are said the camera pushes in 8 % "
                                    "toward wait_for_text. Once or twice a film, on the word that carries the point"},
        "timeout": {"type": "number", "minimum": 1, "maximum": OFFSCREEN_WAIT_MAX_MS / 1000},
        "setup": {"type": "string", "maxLength": EXPECT_MAX_CHARS,
                  "description": "system: a JavaScript statement run offscreen after the start presses: a "
                                 "game's own hook to fix a random task (window.__kl.setTask(7, 0))"},
        "expect": {"type": "string", "maxLength": EXPECT_MAX_CHARS,
                   "description": "system: a JavaScript expression true once the presses did what the line says "
                                  "(SCENES.bakery.rollDone); still false 4 s after them, the beat failed"},
        "react": {"type": "number", "minimum": 0, "maximum": REACT_MAX_SECONDS,
                  "description": "system with taps: seconds the camera stays on the page after the last press, "
                                 "so the game's answer to it (a card flying in) is seen before the cut"},
        "sound": {"type": "string", "enum": ["under", "first"],
                  "description": "system: the page's own sound in the film. under: under the line; first: the "
                                 "taps' sound at full level, then the line as a comment on it (needs taps)"},
        "listen": {"type": "number", "minimum": 1, "maximum": page_sound.QUIET_WAIT_MAX_MS / 1000,
                   "description": "sound first: about the seconds the page is heard before the line; it comes "
                                  "in at the page's next pause; left out, where the first sound it "
                                  "plays ends and it pauses (a greeting, not what follows it)"},
        "start": {"type": "array",
                  "description": "system: presses done offscreen after the page opens (a start screen): a "
                                 "button's text, or {x, y} as fractions of the screen",
                  "items": {"anyOf": [{"type": "string"}, tap_points_json_schema()["items"]]}},
        "taps": {**tap_points_json_schema(),
                 "description": "system: presses on camera spread over the line: {x, y, ms}, fractions of the "
                                "screen; ms holds a press; {text} presses the button showing those words, "
                                "wherever the page put it (answers it shuffles)"},
    }
    for name in ("url", "wait_for_text", "text", "background", "caption", "publication", "date", "username",
                 "password_secret", "input_text", "until_text"):
        properties[name] = {"type": "string"}
    return {"type": "object", "required": ["shot"], "properties": properties}


REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "source": ("url", "wait_for_text"),
    "highlight": ("text",),
    "source_card": ("text",),
    "card": ("text",),
    "image": ("url",),
    "page_tour": ("url",),
    "login": ("url", "password_secret"),
    "system": ("url",),
    "live_answer": ("input_text",),
    "cta": ("url",),
}
# The shots that may leave url out and stay on the page the beat before opened.
INHERITS_URL = {"highlight", "live_answer"}


def _item(beat: int | None, label: str, severity: str, category: str, message: str) -> dict:
    item = {"severity": severity, "category": category, "message": message}
    if beat is not None:
        item = {"beat": beat, "label": label, **item}
    return item


def _is_http(url: str | None) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url or "")
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def domain(url: str | None) -> str:
    try:
        host = urllib.parse.urlsplit(url or "").hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.")


def same_address(first: str | None, second: str | None) -> bool:
    """Whether two URLs are one page: the fragment and a trailing slash aside."""
    def key(url: str | None) -> tuple | None:
        try:
            parsed = urllib.parse.urlsplit(url or "")
        except ValueError:
            return None
        return (parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), parsed.query) if parsed.netloc else None
    return key(first) is not None and key(first) == key(second)


def tour_page(url: str) -> str:
    """One page whatever anchor or trailing slash names it: www.x.org/#features is x.org."""
    parsed = urllib.parse.urlsplit(url)
    return f"{domain(url)}{parsed.path.rstrip('/')}?{parsed.query}"


def has_statistic(text: str | None) -> bool:
    return bool(re.search(r"\d", text or ""))


def line_seconds(line: str, language: str = "en") -> float:
    words = len((line or "").split())
    pace = WORDS_PER_SECOND_BY_LANGUAGE.get(language, WORDS_PER_SECOND)
    return words / pace + 0.3 if words else 0.0


def film_language(beats: list[dict]) -> str:
    """The film's language, from its lines: "sv" when most read as Swedish."""
    lines = [beat.get("line") or "" for beat in beats if (beat.get("line") or "").strip()]
    swedish = sum(1 for line in lines if _SWEDISH.search(line))
    return "sv" if lines and swedish * 2 >= len(lines) else "en"


def beat_seconds(beat: dict) -> float:
    line = line_seconds(beat.get("line", ""), beat.get("language", "en"))
    # The last press lands at about four fifths of the line; react runs from there.
    reacted = line * 0.8 + float(beat.get("react") or 0) if beat.get("taps") and beat.get("react") else 0.0
    if beat.get("sound") == "first" and beat.get("taps"):
        # The page is heard before the line: a guess at how long, until a
        # rehearsal says what it played.
        heard = float(beat.get("listen") or page_sound.FIRST_ESTIMATE_SECONDS)
        return line + heard + float(beat.get("react") or 0)
    return max(line, reacted,
               SHOT_MIN_SECONDS.get(beat["shot"], DEFAULT_MIN_SECONDS if beat.get("line") else 0.0))


def parse_storyboard(raw: list | None) -> tuple[list[dict], list[dict]]:
    """The beats, normalized, and what is wrong with their shape.

    Every beat comes back, broken ones included, so the checklist can name
    them all at once; a beat that does not parse at all is left out. A beat
    that may stay on the page before gets that page's url as ``page_url``,
    and a highlight on a page a source beat opened inherits its source. If an
    image or a card shot as a page came between, the browser is no longer on
    that page, and the beat gets ``reopens`` to open it again.
    """
    beats: list[dict] = []
    items: list[dict] = []
    seen_lines: dict[str, int] = {}
    seen_tours: dict[str, int] = {}
    page_url: str | None = None
    page_source: str | None = None
    # Whether the browser has left page_url for a page of the video's own.
    left_page = False
    # The system beat the browser is still on: its url and page zoom.
    system_page: tuple[str, float | None] | None = None
    for number, entry in enumerate(raw or [], start=1):
        try:
            parsed = entry if isinstance(entry, StoryBeat) else StoryBeat.model_validate(entry)
        except ValidationError as exc:
            error = exc.errors()[0]
            where = ".".join(str(part) for part in error.get("loc", ())) or "beat"
            items.append(_item(number, str((entry or {}).get("label") or "") if isinstance(entry, dict) else "",
                               "fix", "invalid_beat", f"{where}: {error['msg']}"))
            continue
        beat = {k: (v.strip() if isinstance(v, str) else v)
                for k, v in parsed.model_dump().items()}
        for name in ("text", "caption"):
            if beat.get(name):
                # An escaped newline is a newline (see render.card_text_lines).
                beat[name] = beat[name].replace("\\n", "\n")
        beat["number"] = number
        beat["label"] = beat["label"] or f"{number} {beat['shot']}"
        label = beat["label"]
        shot = beat["shot"]
        for name in REQUIRED_FIELDS[shot]:
            if not beat.get(name) and not (name == "url" and shot in INHERITS_URL):
                items.append(_item(number, label, "fix", "missing_field", f"a {shot} shot needs {name}"))
        if not beat["line"] and shot != "login":
            items.append(_item(number, label, "fix", "missing_line",
                               "every shot but login is narrated: give the exact line"))
        if beat["line"]:
            key = normalize_line(beat["line"])
            if key in seen_lines:
                items.append(_item(number, label, "fix", "repeated_line",
                                   f"the line repeats beat {seen_lines[key]}: every line is spoken once"))
            seen_lines.setdefault(key, number)
            if len(beat["line"].split()) > LONG_LINE_WORDS:
                items.append(_item(number, label, "warn", "long_line",
                                   f"{len(beat['line'].split())} words: split it, one thought per beat"))
        for name in ("url", "source"):
            if beat.get(name) and not _is_http(beat[name]):
                items.append(_item(number, label, "fix", "invalid_url", f"{name} must be an http(s) URL"))
        if shot == "image" and beat.get("url") and not beat["url"].startswith("https://"):
            items.append(_item(number, label, "fix", "invalid_url", "an image url must be https"))
        if beat.get("camera") is not None and shot not in CAMERA_SHOTS:
            items.append(_item(number, label, "warn", "camera_not_used",
                               f"a {shot} shot has no camera move, so camera does nothing here"))
        if beat.get("move") and shot not in CAMERA_SHOTS:
            items.append(_item(number, label, "warn", "move_not_used",
                               f"a {shot} shot has no camera move, so move does nothing here"))
        if shot == "system" and beat.get("url"):
            # Two beats on one page are one shot with two framings: opened
            # again, the second cut back to wide and pushed in once more.
            same_page = system_page == (beat["url"], beat.get("zoom")) and not left_page
            if beat.get("move") in (None, "stay") and same_page:
                beat["stays"] = True
            elif beat.get("move") == "stay":
                items.append(_item(number, label, "fix", "nothing_to_stay_on",
                                   "move=stay keeps the camera on the page the beat before shows: that beat "
                                   "must be a system shot with the same url and zoom"))
        elif beat.get("move") == "stay":
            items.append(_item(number, label, "fix", "nothing_to_stay_on",
                               "move=stay is for a system shot on the page the system beat before shows"))
        if beat.get("callout"):
            wrong = check_callout(beat["callout"])
            if shot not in GRAPHIC_SHOTS:
                items.append(_item(number, label, "warn", "callout_not_used",
                                   f"a callout points at what a system shot frames: a {shot} shot shows none"))
            elif wrong:
                items.append(_item(number, label, "fix", "long_callout", wrong))
        if beat.get("emphasis"):
            if shot not in GRAPHIC_SHOTS:
                items.append(_item(number, label, "warn", "emphasis_not_used",
                                   f"emphasis pushes in toward what a system shot frames: a {shot} shot has none"))
            elif cue_share(beat["emphasis"], beat.get("line") or "") is None:
                items.append(_item(number, label, "fix", "emphasis_not_in_line",
                                   f"emphasis {beat['emphasis']!r} is not in the line: give words the line says, "
                                   "so the push lands as they are spoken"))
        if shot == "system" and not beat.get("wait_for_text"):
            for name in ("callout", "emphasis"):
                if beat.get(name):
                    items.append(_item(number, label, "fix", "nothing_to_point_at",
                                       f"{name} points at wait_for_text, and this beat has none: give the "
                                       "words it should point at, or leave it out"))
        if beat.get("setup"):
            if shot != "system":
                items.append(_item(number, label, "warn", "setup_not_used",
                                   f"setup runs on a system shot's page before its presses: a {shot} shot "
                                   "has none"))
            elif len(beat["setup"]) > EXPECT_MAX_CHARS:
                items.append(_item(number, label, "fix", "long_setup",
                                   f"setup is one statement of {EXPECT_MAX_CHARS} characters at most"))
        if beat.get("expect"):
            if shot != "system":
                items.append(_item(number, label, "warn", "expect_not_used",
                                   f"expect is read on a system shot's page after its presses: a {shot} shot "
                                   "has none"))
            elif len(beat["expect"]) > EXPECT_MAX_CHARS:
                items.append(_item(number, label, "fix", "long_expect",
                                   f"expect is one expression of {EXPECT_MAX_CHARS} characters at most"))
        if beat.get("sound"):
            if shot != "system":
                items.append(_item(number, label, "warn", "sound_not_used",
                                   f"sound is the page's own sound on a system shot: a {shot} shot has none"))
            elif beat["sound"] == "first" and not beat.get("taps"):
                items.append(_item(number, label, "fix", "sound_first_without_taps",
                                   "sound first plays what the beat's taps set off before the line: give the "
                                   "beat the taps on camera that start the sound (a door, a card), or use under"))
        if beat.get("listen") and not (beat.get("sound") == "first" and beat.get("taps")):
            items.append(_item(number, label, "warn", "listen_not_used",
                               "listen is how long a sound first beat hears the page before its line: this "
                               "beat is not one, so it is not used"))
        if beat.get("react") and not beat.get("taps"):
            items.append(_item(number, label, "warn", "react_not_used",
                               "react keeps the camera on the page after a beat's last press: this beat has no "
                               "taps, so it ends with its line"))
        for name in ("start", "taps"):
            if beat.get(name) and shot != "system":
                items.append(_item(number, label, "warn", f"{name}_not_used",
                                   f"{name} presses on a system shot's page: a {shot} shot has none"))
        if beat.get("taps") and beat.get("camera") and beat["camera"] > 1.0 and not beat.get("wait_for_text"):
            items.append(_item(number, label, "warn", "taps_off_frame",
                               "with no wait_for_text the camera pushes in on the middle, and a press near "
                               "an edge falls outside the frame: leave camera out, or frame what is pressed"))
        if beat.get("caption") and shot in GRAPHIC_SHOTS:
            wrong = check_caption(beat["caption"])
            if wrong:
                items.append(_item(number, label, "fix", "long_caption", wrong))
        if shot == "card" and beat.get("background") and not _background_ok(beat["background"]):
            items.append(_item(number, label, "fix", "invalid_background",
                               "background is auto, brand, blur, a colour (#123456, navy) or an https image URL"))
        if beat.get("url") and shot not in ("card", "image"):
            beat["page_url"] = beat["url"]
        elif shot in INHERITS_URL:
            if page_url is None:
                items.append(_item(number, label, "fix", "missing_field",
                                   f"a {shot} shot without url stays on the page before, and there is none"))
            beat["page_url"] = page_url
            beat["inherits_url"] = True
            if left_page and page_url:
                beat["reopens"] = True
        if shot in CLAIM_SHOTS and not beat.get("source"):
            # The page a quote is on is its source: the article a source shot
            # or the highlight itself opens. A highlight on a page some other
            # shot opened (a product tour) names its source itself.
            beat["source"] = beat.get("url") or (page_source if beat.get("inherits_url") else None)
        if shot in ("highlight", "source_card") and beat.get("text") and len(beat["text"]) > LONG_QUOTE_CHARS:
            items.append(_item(number, label, "warn", "long_quote",
                               f"{len(beat['text'])} characters: show a headline or a short quote, not a passage"))
        if (shot in CLAIM_SHOTS or (shot == "card" and has_statistic(beat.get("text")))) and not beat.get("source"):
            items.append(_item(number, label, "fix", "missing_source",
                               "a claim needs its source: add source=<the URL it comes from>"))
        elif "%" in beat["line"] or re.search(r"\bper ?cent\b", beat["line"], re.I):
            if not beat.get("source"):
                items.append(_item(number, label, "warn", "unsourced_number",
                                   "the line states a figure: put its source on this beat"))
        if shot == "live_answer" and beat.get("wait_for_text") and beat.get("input_text") and (
                beat["wait_for_text"].lower() in beat["input_text"].lower()):
            items.append(_item(number, label, "fix", "ambiguous_wait",
                               "wait_for_text is in input_text, so the question itself would match: "
                               "wait for words only the answer has"))
        if shot == "login" and not beat.get("wait_for_text"):
            items.append(_item(number, label, "warn", "unchecked_sign_in",
                               "give wait_for_text, something the page after sign-in shows, "
                               "or a failed sign-in goes unnoticed until the next beat"))
        if shot == "page_tour" and _is_http(beat.get("url")):
            # Every tour glides to the footer, so a second tour of the page
            # plays the same sections again under a different line: the first
            # Hermes storyboard toured agenthotel.org four times from four
            # anchors, and the footer was on screen under four lines (2026-10-28).
            page = tour_page(beat["url"])
            if page in seen_tours:
                items.append(_item(number, label, "fix", "repeated_tour",
                                   f"beat {seen_tours[page]} already tours this page, and a tour glides to the "
                                   "footer: the same sections would play under this line. To speak about one "
                                   "section, use a system shot (url, wait_for_text=<the section's heading>)"))
            seen_tours.setdefault(page, number)
        if shot in ("login", "source_card"):
            # Where a sign-in lands is the app's to say: a beat after it that
            # stays on the page names its url, so a retake can go back to it.
            # A source card leaves the browser on the card.
            page_url = page_source = None
            left_page = False
            system_page = None
        elif beat.get("url") and shot not in ("card", "image"):
            system_page = (beat["url"], beat.get("zoom")) if shot == "system" else None
            page_url = beat["url"]
            page_source = beat.get("source") if shot == "source" else None
            left_page = False
        elif shot == "image" or (shot == "card" and beat.get("text") and render_card_action(beat) is None):
            # Planning kept the article for the highlight after an image, but
            # shooting the image opened the image's page, and the highlight
            # looked for its quote there (Perch Scan, 2026-11-04). A card the
            # render cuts in leaves the browser where it was.
            left_page = True
        elif beat.get("reopens"):
            left_page = False
        beats.append(beat)
    return beats, items


_COLOR = re.compile(r"^(#[0-9a-fA-F]{3,8}|[a-zA-Z]{3,20})$")


def _background_ok(value: str) -> bool:
    return value in ("auto", "brand", "blur") or bool(_COLOR.match(value)) or value.startswith("https://")


PAYWALL_MARKERS = (
    re.compile(r'"isAccessibleForFree"\s*:\s*"?false', re.I),
    re.compile(r"subscribe to (?:continue|read|keep reading)", re.I),
    re.compile(r"(?:this (?:article|story) is|only) (?:for|available to) subscribers", re.I),
    re.compile(r"already a subscriber\?", re.I),
)
# An element the page hides is not a wall. Every TechTarget article carries
# its content gate's form, display: none and switched off — "Already a
# subscriber?" and all — and an article that reads in full was planned as a
# paywall (2026-10-28). A metered wall a script reveals later does not
# reach a recording either: each session starts with a fresh profile. Up to
# the first closing tag of the same name: a nested one leaves the rest in,
# which can only keep a marker, never invent one.
_HIDDEN = re.compile(
    r"<(\w+)\b[^>]*\bstyle\s*=\s*[\"'][^\"']*display\s*:\s*none[^>]*>.*?</\1\s*>", re.I | re.S
)


def looks_paywalled(html: str) -> bool:
    shown = _HIDDEN.sub(" ", html)
    return any(marker.search(shown) for marker in PAYWALL_MARKERS)


def loose_text(text: str | None) -> str:
    """Text as the engine's loose match sees it (engine._LOOSE_TEXT_JS):
    dashes, quotes, invisible and repeated spaces, ellipses and case alike."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub("[\u200b-\u200d\ufeff]", "", text)
    text = re.sub("[\u2010-\u2015\u2212\u2e3a\u2e3b]", "-", text)
    text = re.sub("[\u2018\u2019\u201a\u201b\u2032\u00b4`]", "'", text)
    text = re.sub("[\u201c\u201d\u201e\u201f\u2033\u00ab\u00bb]", '"', text)
    return re.sub(r"\s+", " ", re.sub(r"\s+-+\s+", " ", text)).strip()


_NOT_TEXT = re.compile(r"<(script|style|noscript|template)\b.*?</\1\s*>|<!--.*?-->", re.I | re.S)


def html_text(document: str) -> str:
    """The words of an HTML page: scripts, styles and tags left out."""
    return html.unescape(re.sub(r"<[^>]+>", " ", _NOT_TEXT.sub(" ", document)))


def quote_on_page(quote: str, page_text: str) -> bool:
    """Every part of the quote is in the page's text, loosely matched; an
    ellipsis marks words left out."""
    parts = [loose_text(part) for part in re.split(r"\[?(?:\.\.\.|\u2026)\]?", quote)]
    return all(part in page_text for part in parts if part)


BROWSER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36"
)


async def probe_url(url: str) -> dict:
    """How a URL answers: status, whether it looks paywalled, whether a bot
    check stood in the way. Never raises."""
    import httpx

    result: dict[str, Any] = {"url": url}
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=12.0,
            headers={"User-Agent": BROWSER_AGENT, "Accept-Language": "en,sv;q=0.8"},
        ) as client:
            async with client.stream("GET", url) as response:
                result["status"] = response.status_code
                result["final_url"] = str(response.url)
                result["content_type"] = response.headers.get("content-type", "")
                result["challenge"] = (
                    response.headers.get("cf-mitigated") == "challenge"
                    or (response.status_code == 403 and "cloudflare" in response.headers.get("server", "").lower())
                )
                body = b""
                if "html" in result["content_type"]:
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > 400_000:
                            break
                text = body.decode("utf-8", "replace")
                result["paywall"] = looks_paywalled(text)
                if text:
                    result["text"] = loose_text(html_text(text))
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
    return result


ProbeFn = Callable[[str], Awaitable[dict]]


async def check_storyboard(
    raw: list | None,
    probe: ProbeFn | None = None,
    secrets: list[str] | None = None,
    target_seconds: int = 60,
) -> dict:
    """Everything plan_storyboard reports, without recording anything.

    ``fix`` items keep shoot_storyboard from starting; ``warn`` items are
    for the director to weigh.
    """
    beats, items = parse_storyboard(raw)
    language = film_language(beats)
    for beat in beats:
        beat["language"] = language
    if not raw:
        items.append(_item(None, "", "fix", "empty_storyboard", "beats is empty: write the film first"))
    estimated = round(sum(beat_seconds(beat) for beat in beats), 1)
    if estimated > target_seconds + LENGTH_TOLERANCE_SECONDS:
        items.append(_item(None, "", "warn", "over_length",
                           f"about {estimated:.0f} s of narration for a {target_seconds} s film: "
                           "cut lines or beats (150 words is a minute)"))
    known = {name.upper() for name in (secret_names() if secrets is None else secrets)}
    for beat in beats:
        wanted = [(beat.get("password_secret") or "").upper(), _secret_name(beat.get("username"))]
        for name in filter(None, wanted):
            name = name.removeprefix("REEL_SECRET_")
            if name not in known:
                items.append(_item(beat["number"], beat["label"], "fix", "unknown_secret",
                                   f"AgentTake has no secret {name}: its operator sets REEL_SECRET_{name}; "
                                   f"it has {', '.join(sorted(known)) or 'none'}"))
    for beat, name, hit in sensitive.storyboard_items(beats):
        items.append(_item(beat["number"], beat["label"], "fix" if hit["blocks"] else "warn", "sensitive_in_storyboard",
                           f"{name} holds {hit['label']} ({hit['value']}). "
                           + (sensitive.REPLACE_NUMBER if hit["kind"] == "personal_number" else
                              "A film must not show anything that belongs to a real person or account.")))
    urls: dict[str, list[tuple[dict, str]]] = {}
    for beat in beats:
        for name in ("url", "source"):
            if _is_http(beat.get(name)):
                urls.setdefault(beat[name], []).append((beat, name))
    probe = probe or probe_url
    answers = await asyncio.gather(*(probe(url) for url in urls))
    for answer, (url, uses) in zip(answers, urls.items()):
        for beat, name in uses:
            items.extend(_url_items(beat, name, url, answer))
    items.extend(sign_in_items(beats, dict(zip(urls, answers))))
    items.sort(key=lambda item: (item["severity"] != "fix", item.get("beat") or 0))
    return {
        "beats": beats,
        "checklist": items,
        "ready": not any(item["severity"] == "fix" for item in items),
        "estimated_seconds": estimated,
    }


# A page that sends a visitor to a sign-in: its address ends up on one of
# these paths.
SIGN_IN_PATH = re.compile(r"/(log-?in|sign-?in|auth|sso)(/|$)", re.IGNORECASE)


def sends_to_sign_in(url: str, answer: dict, private: bool) -> bool:
    """Redirected to a sign-in page; or, for a page only a signed-in user
    sees (system, live_answer), answered 401 or 403. A public page that
    answers 401 is already forbidden_url."""
    final = answer.get("final_url") or ""
    if final and final != url and SIGN_IN_PATH.search(urllib.parse.urlsplit(final).path):
        return True
    return private and answer.get("status") in (401, 403) and not answer.get("challenge")


def sign_in_items(beats: list[dict], answers: dict[str, dict]) -> list[dict]:
    """A beat that opens a page behind a sign-in before any login beat has
    signed in to that site. The Sluss film's console beat came before its
    login beat and failed on the sign-in page (2026-10-28); a login is shot
    offscreen, so moving it first costs nothing on screen."""
    items = []
    signed_in: set[str] = set()
    logins = [(beat["number"], urllib.parse.urlsplit(beat["url"]).hostname)
              for beat in beats if beat["shot"] == "login" and _is_http(beat.get("url"))]
    for beat in beats:
        url = beat.get("url")
        if beat["shot"] == "login":
            if _is_http(url):
                signed_in.add(urllib.parse.urlsplit(url).hostname)
            continue
        if not _is_http(url) or url not in answers:
            continue
        host = urllib.parse.urlsplit(url).hostname
        if host in signed_in or not sends_to_sign_in(url, answers[url], beat["shot"] in PRIVATE_SHOTS):
            continue
        later = [number for number, login_host in logins if login_host == host and number > beat["number"]]
        if later:
            items.append(_item(beat["number"], beat["label"], "fix", "before_sign_in",
                               f"{url} sends a visitor to the sign-in, and the login beat {later[0]} comes "
                               "after this one: move the login before it (it is shot offscreen, so it costs "
                               "nothing on screen)"))
        elif answers[url].get("status") not in (401, 403):  # a 401 is private_url already
            # Signed in some other way, perhaps: weigh it, do not refuse it.
            items.append(_item(beat["number"], beat["label"], "warn", "behind_sign_in",
                               f"{url} sends a visitor to the sign-in, and no login beat signs in to {host}: "
                               "add one before it, or show a public page"))
    return items


def _secret_name(value: str | None) -> str | None:
    from .schema import SECRET_PLACEHOLDER

    match = SECRET_PLACEHOLDER.match(value or "")
    return (match.group(1) or match.group(2)).upper() if match else None


def _url_items(beat: dict, name: str, url: str, answer: dict) -> list[dict]:
    number, label, shot = beat["number"], beat["label"], beat["shot"]
    private = shot in PRIVATE_SHOTS and name == "url"
    status = answer.get("status")
    if answer.get("error"):
        return [_item(number, label, "fix", "unreachable_url", f"{name} {url} did not answer: {answer['error']}")]
    if shot == "source_card":
        return _card_source_items(beat, url, answer)
    if status in (401, 403):
        if private:
            return [_item(number, label, "warn", "private_url",
                          f"{name} answers {status}: fine behind the sign-in a login beat does before it")]
        if answer.get("challenge"):
            return [_item(number, label, "warn", "bot_check",
                          f"{name} {url} answers {status} behind a bot check: it may still open in the "
                          "recording browser, but find another source if the shot fails")]
        hint = (" or show it as a source_card (source, text: the quote)" if shot in CARD_FALLBACK_SHOTS
                else "")
        return [_item(number, label, "fix", "forbidden_url",
                      f"{name} {url} answers {status}: the camera cannot open it — find a public source{hint}")]
    if status is not None and status >= 400:
        return [_item(number, label, "fix", "broken_url", f"{name} {url} answers {status}")]
    found: list[dict] = []
    if answer.get("paywall"):
        found.append(_item(number, label, "warn", "paywall",
                           f"{name} {url} looks paywalled: show the headline only, find an open source, "
                           "or show it as a source_card"))
    if (shot == "page_tour" and name == "url" and beat.get("until_text") and answer.get("text")
            and not quote_on_page(beat["until_text"], answer["text"])):
        found.append(_item(number, label, "warn", "until_text_not_on_page",
                           f"until_text is not in the text of {url}: copy the heading as the page shows it, "
                           "or the tour fails (a page its scripts build may still have it)"))
    if shot == "image" and name == "url" and status and not str(answer.get("content_type", "")).startswith("image/"):
        found.append(_item(number, label, "warn", "not_an_image",
                           f"url answers {answer.get('content_type') or 'no content type'}, not an image"))
    return found


def _card_source_items(beat: dict, url: str, answer: dict) -> list[dict]:
    """A source card quotes a page the viewer is not shown: the page must
    exist, and the quote must be on it. A page AgentTake cannot read (a
    paywall, a 403) is the reason for a card, so it is a warning there."""
    number, label, status = beat["number"], beat["label"], answer.get("status")
    if status in (401, 403) or answer.get("paywall") or answer.get("challenge"):
        why = f"answers {status}" if status in (401, 403) else "is paywalled"
        return [_item(number, label, "warn", "unverified_quote",
                      f"source {url} {why}, so AgentTake cannot check the quote: the card shows it as you "
                      "wrote it — check it word for word against the article")]
    if status is not None and status >= 400:
        return [_item(number, label, "fix", "broken_url", f"source {url} answers {status}")]
    if answer.get("text") and beat.get("text") and not quote_on_page(beat["text"], answer["text"]):
        return [_item(number, label, "warn", "quote_not_on_page",
                      f"the quote is not in the text of {url}: a card says the source says it, so copy it "
                      "word for word (a page its scripts build may still have it)")]
    return []


# ---------------------------------------------------------------------------
# The pages AgentTake draws itself: a card, a source card, a still image.

def _data_url(document: str) -> str:
    return "data:text/html;charset=utf-8," + urllib.parse.quote(document)


_PAGE_BASE = """<!doctype html><html><head><meta charset="utf-8"><style>
:root{color-scheme:light dark;--bg:#f4f1ea;--fg:#14161c;--muted:#5d6270}
@media (prefers-color-scheme: dark){:root{--bg:#0f1420;--fg:#f4f5f8;--muted:#a3a9b8}}
html,body{margin:0;height:100%;overflow:hidden;background:var(--bg);color:var(--fg);
font-family:Inter,"Segoe UI",system-ui,sans-serif}
</style>"""


def card_page(text: str, background: str | None = None, source: str | None = None,
              language: str = "en") -> str:
    """A full-screen card: the text on a colour or a dimmed image.

    auto (the default) follows the session's color_scheme. A data: URL, so
    the card is a page like any other: the recording, the cut on a new page
    and the camera all work on it unchanged.
    """
    background = (background or "auto").strip()
    if background in ("brand", "blur"):
        background = "auto"  # the render's own backgrounds; a page has neither
    style = ""
    if background.startswith("https://"):
        style = (f"background:linear-gradient(rgba(5,8,15,.62),rgba(5,8,15,.62)),"
                 f"url('{html.escape(background, quote=True)}') center/cover;color:#fff")
    elif background != "auto" and _COLOR.match(background):
        style = f"background:{background};color:#fff"
    paragraphs = "".join(f"<p>{html.escape(part)}</p>" for part in text.split("\n") if part.strip())
    label = SOURCE_LABEL.get(language, SOURCE_LABEL["en"])
    credit = (f'<div class="credit">{label}: {html.escape(domain(source))}</div>' if source else "")
    signature = sig.current()
    document = _PAGE_BASE + """<style>
body{display:flex;align-items:center;justify-content:center;font-family:__DISPLAY__,Inter,"Segoe UI",system-ui,sans-serif}
.card{max-width:72vw;text-align:center;font-weight:700;font-size:clamp(40px,4.6vw,92px);line-height:1.15;
letter-spacing:-.01em}
.card p{margin:.15em 0}
.credit{position:fixed;right:5vw;top:5vh;font-size:22px;opacity:.75;font-weight:500}
</style></head><body style="__STYLE__"><div class="card">__TEXT__</div>__CREDIT__</body></html>"""
    return _data_url(document.replace("__STYLE__", style).replace("__TEXT__", paragraphs)
                     .replace("__CREDIT__", credit).replace("__DISPLAY__", _css_family(signature.display_font)))


def source_display(url: str, limit: int = 64) -> str:
    """The URL as a card prints it: no scheme, no www, no query, shortened."""
    parsed = urllib.parse.urlsplit(url)
    shown = domain(url) + parsed.path.rstrip("/")
    return shown if len(shown) <= limit else shown[:limit - 1] + "\u2026"


def source_card_page(quote: str, source: str, publication: str | None = None, date: str | None = None) -> str:
    """A source as a television documentary shows one: the publication and
    the date above, the quote large, the address below. For a page the
    camera cannot show cleanly; it says what the article says, nothing more.

    The quote marks are drawn by CSS, so the quote's own words are what
    wait_for_text finds. The address sits above the band burned-in
    subtitles take, like an image's lower third.
    """
    publication = publication or domain(source)
    quote = quote.replace("\n", " ").strip()
    size = "clamp(34px,3.6vw,68px)" if len(quote) <= 110 else "clamp(26px,2.7vw,50px)"
    dated = f'<div class="date">{html.escape(date)}</div>' if date else ""
    signature = sig.current()
    document = _PAGE_BASE + """<style>
:root{--accent:__ACCENT__;--rule:rgba(127,127,127,.35)}
body{display:flex;flex-direction:column;justify-content:center;padding:0 9vw;box-sizing:border-box;
font-family:__DISPLAY__,Inter,"Segoe UI",system-ui,sans-serif}
.head{position:fixed;left:9vw;top:9vh;border-left:6px solid var(--accent);padding-left:18px}
.pub{font-size:clamp(20px,1.9vw,34px);font-weight:800;letter-spacing:.08em;text-transform:uppercase}
.date{margin-top:6px;font-size:clamp(16px,1.3vw,24px);color:var(--muted)}
.quote{font-family:Georgia,"Times New Roman",serif;font-size:__SIZE__;line-height:1.28;max-width:78vw;
margin:0;position:relative}
.quote::before{content:"\\201C";position:absolute;left:-.55em;top:-.05em;color:var(--accent)}
.quote::after{content:"\\201D";color:var(--accent)}
.url{position:fixed;left:9vw;right:9vw;bottom:20vh;padding-top:14px;border-top:1px solid var(--rule);
font:500 clamp(15px,1.15vw,22px) __MONO__,ui-monospace,"DejaVu Sans Mono",monospace;color:var(--muted)}
</style></head><body><div class="head"><div class="pub">__PUB__</div>__DATE__</div>
<p class="quote">__QUOTE__</p><div class="url">__URL__</div></body></html>"""
    # The accent the house signs with marks the quote; the default signature
    # keeps the documentary red the source card has always had.
    accent = "#c8102e" if signature.is_default else signature.accent
    return _data_url(
        document.replace("__SIZE__", size).replace("__PUB__", html.escape(publication))
        .replace("__DATE__", dated).replace("__QUOTE__", html.escape(quote))
        .replace("__URL__", html.escape(source_display(source)))
        .replace("__ACCENT__", accent).replace("__DISPLAY__", _css_family(signature.display_font))
        .replace("__MONO__", _css_family(signature.mono_font))
    )


def _css_family(name: str) -> str:
    """A font family name as CSS quotes it."""
    return '"' + name.replace('"', "").replace("\\", "") + '"'


def source_card_beat(beat: dict) -> dict | None:
    """The beat as a source card: what a source or highlight beat becomes
    when its page covers the text. The text was found on the page, so the
    card quotes what the source says."""
    quote = beat.get("text") or beat.get("wait_for_text")
    if beat.get("shot") not in CARD_FALLBACK_SHOTS or not beat.get("source") or not quote:
        return None
    return {**beat, "shot": "source_card", "text": quote, "fallback_of": beat["shot"]}


def image_page(url: str, caption: str | None = None, source: str | None = None) -> str:
    """A still with a slow Ken Burns drift and an optional lower third.

    The lower third sits above the band burned-in subtitles take. Once the
    image has loaded the page adds "image ready" (transparent, but visible
    to wait_for_text), or "image failed" when it cannot load, so the step
    waits for the picture and a broken one fails the beat.
    """
    lower = ""
    if caption:
        lower = f'<div class="lower"><span>{html.escape(caption)}</span></div>'
    credit = f'<div class="credit">{html.escape(domain(source))}</div>' if source else ""
    document = _PAGE_BASE + """<style>
body{background:#000}
img{position:fixed;inset:0;width:100%;height:100%;object-fit:cover;transform-origin:60% 40%;
animation:kb 24s linear forwards}
@keyframes kb{from{transform:scale(1) translate(0,0)}to{transform:scale(1.14) translate(-1.5%,-1%)}}
.lower{position:fixed;left:6vw;bottom:19vh;max-width:60vw}
.lower span{display:inline-block;background:rgba(10,14,24,.82);color:#fff;border-left:6px solid #ffd166;
padding:14px 26px;font-size:clamp(24px,2.1vw,42px);font-weight:650;line-height:1.25}
.credit{position:fixed;right:3vw;top:3vh;color:#fff;opacity:.7;font-size:18px;text-shadow:0 1px 3px #000}
.status{position:fixed;left:0;top:0;opacity:0;font-size:10px}
</style></head><body>
<img src="__URL__" alt="" onload="mark('__READY__')" onerror="mark('__FAILED__')">__LOWER____CREDIT__
<script>function mark(t){var s=document.createElement('span');s.className='status';s.textContent=t;
document.body.appendChild(s)}</script></body></html>"""
    return _data_url(
        document.replace("__URL__", html.escape(url, quote=True)).replace("__LOWER__", lower)
        .replace("__CREDIT__", credit).replace("__READY__", IMAGE_READY).replace("__FAILED__", IMAGE_FAILED)
    )


# ---------------------------------------------------------------------------
# Recipes: a beat to the ops that shoot it.
#
# An op is one of
#   {"op": "act", "action": {...}, "narration": str}   — one engine action
#   {"op": "consent"}                                  — close a cookie banner
#   {"op": "shot", "zoom", "focus_text", "move_seconds", "lift", "fit"}  — the camera
#   {"op": "observe"}                                  — fresh refs and form fields
#   {"op": "graphics", "callout", "caption", "target_text", "line"}  — what the next narrated step shows
# An action's ref "@username", "@password" or "@message" is the field of that
# kind the last observe found.

def _act(action: dict, narration: str = "") -> dict:
    return {"op": "act", "action": action, "narration": narration}


def _shot(zoom: float, focus_text: str | None = None, move_seconds: float = 1.0, lift: bool = False,
          fit: bool = False, panels: bool = False, keep_zoom: bool = False, land: str | None = None,
          stays: bool = False) -> dict:
    return {"op": "shot", "zoom": zoom, "focus_text": focus_text, "move_seconds": move_seconds, "lift": lift,
            "fit": fit, "panels": panels, "keep_zoom": keep_zoom, "land": land, "stays": stays}


def _move(kind: str | None, zoom: float, drift_seconds: float, same_page: bool = False) -> dict:
    """How a shot's camera gets to its framing: the move's length, and how it
    is tied to the line it plays under (set_shot's land).

    A drift up to PUSH_ZOOM is slow on purpose: its frame shows what the line
    is about from the first word. Anything closer is a push-in on a detail,
    and the detail has to stand still while the line names it: the move has
    landed early in the line, and a line too short for that gets a cut to the
    framing — or, on a page the film is already on, the shortest pan, since a
    cut inside one page is a jump.
    """
    if kind == "cut":
        return {"move_seconds": 0.0}
    if same_page:
        return {"move_seconds": PAN_SECONDS, "land": "move"}
    if kind == "push":
        return {"move_seconds": PUSH_SECONDS, "land": "move"}
    if zoom < PUSH_ZOOM:
        return {"move_seconds": drift_seconds}
    return {"move_seconds": PUSH_SECONDS, "land": "cut"}


def _graphics(beat: dict, target_text: str | None) -> list[dict]:
    """The beat's callout and lower third, for its narrated step."""
    if not (beat.get("callout") or beat.get("caption") or beat.get("emphasis")):
        return []
    return [{"op": "graphics", "callout": beat.get("callout"), "caption": beat.get("caption"),
             "emphasis": beat.get("emphasis"), "target_text": target_text, "line": beat.get("line", "")}]


def _open(url: str, wait_for_text: str | None) -> list[dict]:
    goto: dict[str, Any] = {"type": "goto", "url": url, "offscreen": True}
    if wait_for_text:
        goto.update(wait_for_text=wait_for_text, wait_timeout_ms=OPEN_TIMEOUT_MS, settle_ms=800)
    else:
        goto["settle_ms"] = 2000
    return [_act(goto), {"op": "consent"}]


def _found(line: str, text: str) -> dict:
    """The beat's narrated step, on a page where it found these words: with
    the house's trace mark, a line in its accent draws itself under them."""
    if "trace" not in sig.current().marks:
        return _say(line, text)
    return _act({"type": "annotate", "target_text": text, "text": "found", "style": "trace", "ms": 2500,
                 "wait_for_text": text}, line)


def _say(line: str, wait_for_text: str | None = None) -> dict:
    """The beat's narrated step: hold the frame for the line, after checking
    that what it talks about is on screen."""
    action: dict[str, Any] = {"type": "wait", "ms": 300}
    if wait_for_text:
        action["wait_for_text"] = wait_for_text
    return _act(action, line)


def _point(press: Any) -> dict:
    point = press.model_dump() if isinstance(press, BaseModel) else dict(press)
    return {k: point[k] for k in ("x", "y", "ms", "to_x", "to_y", "text") if point.get(k) is not None}


def _start(presses: list | None) -> list[dict]:
    """A system beat's way past a start screen, offscreen: a button by its
    text, or a point for a button a canvas draws."""
    ops = []
    for press in presses or []:
        if isinstance(press, str):
            ops.append(_act({"type": "click", "text": press, "offscreen": True, "settle_ms": 1000}))
        else:
            ops.append(_act({"type": "tap", "points": [_point(press)], "offscreen": True, "settle_ms": 1000}))
    return ops


def _play(line: str, taps: list, language: str = "en", react: float | None = None,
          sound: str | None = None) -> dict:
    """The beat's narrated step on a page played on camera: the presses
    spread over the line, the last one done before it ends, and with react
    the camera on the page that long after it."""
    points = [_point(tap) for tap in taps]
    # A drag takes its move's time even when it names none.
    held_ms = sum(point.get("ms") or (DRAG_MS if "to_x" in point else 0) for point in points)
    line_ms = line_seconds(line, language) * 1000
    gap = (line_ms * 0.8 - held_ms) / max(1, len(points))
    tap: dict[str, Any] = {"type": "tap", "points": points, "ms": int(min(2000, max(250, gap)))}
    if react:
        tap["then_ms"] = int(react * 1000)
    if sound == "under":
        tap["sound"] = "under"
    return _act(tap, line)


def _heard_first(line: str, taps: list, react: float | None = None, listen: float | None = None) -> list[dict]:
    """A beat whose page is heard before its line: the taps on camera, held
    until what they set off has been heard to the end (and react after it),
    then the line, a comment on it, with the page under it."""
    tap: dict[str, Any] = {"type": "tap", "points": [_point(tap) for tap in taps], "quiet": True,
                           "until_quiet": True, "sound": "full"}
    if listen:
        tap["listen_ms"] = int(listen * 1000)
    if react:
        tap["then_ms"] = int(react * 1000)
    said = _say(line)
    said["action"]["sound"] = "under"
    return [_act(tap), said]


def glide_ms(line: str, language: str = "en") -> int:
    return int(min(GLIDE_MAX_MS, max(GLIDE_MIN_MS, line_seconds(line, language) * 1000 + 1000)))


def recipe(beat: dict, retake: bool = False) -> list[dict]:
    """The ops that shoot one beat.

    ``retake``: the beat is shot again at the end of the session, so a beat
    that normally stays on the page before opens that page itself, as it does
    when an image or a card page came between (``reopens``).
    """
    shot, line = beat["shot"], beat.get("line", "")
    wait_text = beat.get("wait_for_text")
    camera = beat.get("camera")
    move = beat.get("move")
    reopen = (retake or beat.get("reopens")) and beat.get("inherits_url") and beat.get("page_url")
    if shot == "source":
        return [
            *_open(beat["url"], wait_text),
            _act({"type": "scroll_to_text", "text": wait_text, "offscreen": True}),
            # Wide, then a slow push-in on the headline while the line plays.
            # Gentle: a full-width headline at 1.25x lost its last words off
            # both edges at 1280x720 (TNW, 2026-10-28).
            _shot(camera or 1.12, wait_text, **_move(move, camera or 1.12, 3.0)),
            _found(line, wait_text),
        ]
    if shot == "highlight":
        text = beat["text"]
        ops = _open(beat["url"], text) if beat.get("url") else (_open(beat["page_url"], text) if reopen else [])
        language = beat.get("language", "en")
        mark = beat.get("caption") or (
            f"{SOURCE_LABEL.get(language, 'Source')}: {domain(beat['source'])}" if beat.get("source")
            else QUOTE_LABEL.get(language, "Quote"))
        return [
            *ops,
            _act({"type": "scroll_to_text", "text": text, "offscreen": True}),
            # Close, but never closer than the whole quote: a standfirst that
            # wraps is as wide as its column, and at 1.8x it lost its last
            # words off the right edge (TechTarget, 2026-10-28).
            # On the page the beat before shows, it pans there; a cut would
            # be a jump inside one page.
            _shot(camera or 1.8, text, lift=True, fit=True,
                  **_move(move, camera or 1.8, 1.2, same_page=not ops and move != "push")),
            _act({"type": "annotate", "target_text": text, "text": mark, "style": "marker",
                  "ms": 4000, "wait_for_text": text}, line),
        ]
    if shot == "source_card":
        first_words = " ".join(beat["text"].replace("\n", " ").split()[:6])
        return [
            _act({"type": "goto", "url": source_card_page(beat["text"], beat["source"], beat.get("publication"),
                                                          beat.get("date")),
                  "offscreen": True, "wait_for_text": first_words, "settle_ms": 300}),
            _shot(1.06, None, move_seconds=3.0),
            _say(line, first_words),
        ]
    if shot == "card":
        render_card = render_card_action(beat)
        if render_card is not None:
            return [_act(render_card, line)]
        first_words = " ".join(beat["text"].split("\n")[0].split()[:6])
        return [
            _act({"type": "goto", "url": card_page(beat["text"], beat.get("background"), beat.get("source"),
                                                    beat.get("language", "en")),
                  "offscreen": True, "wait_for_text": first_words, "settle_ms": 300}),
            _shot(1.06, None, move_seconds=3.0),
            _say(line, first_words),
        ]
    if shot == "image":
        return [
            _act({"type": "goto", "url": image_page(beat["url"], beat.get("caption"), beat.get("source")),
                  "offscreen": True, "wait_for_text": IMAGE_READY, "wait_timeout_ms": 20000, "settle_ms": 300}),
            _say(line, IMAGE_READY),
        ]
    if shot == "page_tour":
        ms = glide_ms(line, beat.get("language", "en"))
        glide: dict[str, Any] = {"type": "scroll", "ms": ms}
        if beat.get("until_text"):
            glide["text"] = beat["until_text"]
        else:
            glide["dy"] = round(ms / 1000 * PAGE_TOUR_PX_PER_SECOND)
        return [*_open(beat["url"], wait_text), _act(glide, line)]
    if shot == "login":
        ops = [*_open(beat["url"], None), {"op": "observe"}]
        if beat.get("username"):
            ops.append(_act({"type": "type", "ref": "@username", "text": beat["username"], "offscreen": True}))
        submit: dict[str, Any] = {"type": "press_key", "ref": "@password", "text": "Enter", "offscreen": True,
                                  "settle_ms": 1500}
        if wait_text:
            submit.update(wait_for_text=wait_text, wait_timeout_ms=SIGN_IN_TIMEOUT_MS)
        ops += [
            _act({"type": "type", "ref": "@password", "text": "{{secret:%s}}" % beat["password_secret"],
                  "offscreen": True}),
            _act(submit),
        ]
        if line:
            ops += [{"op": "consent"}, _say(line, wait_text)]
        return ops
    if shot == "system":
        # A retake is shot at the end of the session, so it opens its page.
        stays = bool(beat.get("stays")) and not retake
        # Behind a start screen the words are only there once it is passed
        # (Kodknäckaren's stations, 2026-12-06): wait for them after it.
        started = bool(beat.get("start"))
        ops = _open(beat["url"], None if started else wait_text)
        if beat.get("zoom"):
            ops.append(_act({"type": "set_zoom", "text": f"{beat['zoom']:g}", "offscreen": True}))
        ops += _start(beat.get("start"))
        if stays:
            # Opened all the same if the browser is somewhere else: the beat
            # before failed, or the shoot was taken up again.
            ops = [{"op": "stay", "url": beat["url"], "open": ops}]
        if beat.get("setup"):
            # Whether the page was opened or stayed on.
            ops.append({"op": "setup", "js": beat["setup"]})
        if started and wait_text:
            ops.append(_act({"type": "wait", "ms": 300, "wait_for_text": wait_text,
                             "wait_timeout_ms": OPEN_TIMEOUT_MS, "offscreen": True}))
        sound = beat.get("sound")
        if beat.get("taps") and sound == "first":
            said = _heard_first(line, beat["taps"], beat.get("react"), beat.get("listen"))
        elif beat.get("taps"):
            said = _play(line, beat["taps"], beat.get("language", "en"), beat.get("react"), sound)
        elif wait_text:
            said = _found(line, wait_text)
        else:
            said = _say(line)
        said = said if isinstance(said, list) else [said]
        if sound == "under":
            for op in said:
                op["action"].setdefault("sound", "under")
        check = [{"op": "expect", "js": beat["expect"], "seconds": EXPECT_SECONDS}] if beat.get("expect") else []
        if not wait_text:
            # Nothing to frame on: the whole screen, as a canvas game fills it.
            zoom = camera or 1.0
            return [*ops, _shot(zoom, None, keep_zoom=camera is not None, stays=stays,
                                **_move(move, zoom, 2.5, same_page=stays)), *said, *check]
        return [
            *ops,
            _act({"type": "scroll_to_text", "text": wait_text, "offscreen": True}),
            _shot(camera or 1.3, wait_text, panels=True, keep_zoom=camera is not None, stays=stays,
                  **_move(move, camera or 1.3, 2.5, same_page=stays)),
            *_graphics(beat, wait_text),
            *said,
            *check,
        ]
    if shot == "live_answer":
        # Sent offscreen, then the page is read until the answer stops
        # growing: waiting for words the director predicted gave no verdict
        # when the answer said something else (demo.sluss.eu, 2026-10-28).
        # "@answer" is the text the answer op framed: wait_for_text if given,
        # else the answer's first words.
        ops = _open(beat["url"], None) if beat.get("url") else (_open(beat["page_url"], None) if reopen else [])
        return [
            *ops,
            {"op": "observe"},
            _act({"type": "type", "ref": "@message", "text": beat["input_text"], "offscreen": True}),
            {"op": "answer_start"},
            _act({"type": "press_key", "ref": "@message", "text": "Enter", "offscreen": True}),
            {"op": "answer", "timeout": float(beat.get("timeout", 120)), "expect": wait_text,
             "question": beat["input_text"]},
            _act({"type": "scroll_to_text", "text": "@answer", "offscreen": True}),
            # The answer is on the page the question was typed on: a pan.
            _shot(camera or 1.5, "@answer", lift=True,
                  **_move(move, camera or 1.5, 1.2, same_page=move != "push")),
            _found(line, "@answer"),
        ]
    if shot == "cta":
        # The words to act on are often below the fold: without the scroll
        # the shot framed the hero instead (Sluss take 3, 2026-11-02).
        scroll = [_act({"type": "scroll_to_text", "text": wait_text, "offscreen": True})] if wait_text else []
        return [
            *_open(beat["url"], wait_text),
            *scroll,
            _shot(camera or 1.12, wait_text, **_move(move, camera or 1.12, 3.0)),
            _say(line, wait_text),
        ]
    raise ValueError(f"unknown shot {shot!r}")


def page_state_ops(beats: list[dict], beat: dict) -> list[dict]:
    """Offscreen ops that bring a fresh page to where a beat that stays on it
    takes over: the page opened as the first beat on it opens it, then the
    presses of every beat on it before this one.

    Opened afresh, the bakery's oven beat found the game on its first scene,
    the dentist, because the bun it bakes was made in the beat before
    (Kotten rehearsal, 2026-11-24). Empty for a beat that opens its own page.
    """
    if not beat.get("stays"):
        return []
    by_number = {other["number"]: other for other in beats}
    chain: list[dict] = []
    number = beat["number"] - 1
    while number in by_number:
        chain.insert(0, by_number[number])
        if not by_number[number].get("stays"):
            break
        number -= 1
    if not chain or chain[0].get("stays") or chain[0]["shot"] != "system":
        return []
    opener = chain[0]
    ops = _open(opener["url"], opener.get("wait_for_text"))
    if opener.get("zoom"):
        ops.append(_act({"type": "set_zoom", "text": f"{opener['zoom']:g}", "offscreen": True}))
    ops += _start(opener.get("start"))
    for earlier in chain:
        ops += _start(earlier.get("taps"))
    return ops


def beat_ops(beats: list[dict], beat: dict, retake: bool = False) -> list[dict]:
    """The ops that shoot a beat. A retake of a beat that stays on the page
    before first brings the page to the state that beat left it in: opened
    again on its own it would start the game over."""
    state = page_state_ops(beats, beat) if retake else []
    if state:
        return [*state, *recipe(beat, retake=False)]
    return recipe(beat, retake=retake)


def rehearsal_ops(beat: dict, send_live: bool = False, beats: list[dict] | None = None,
                  continues: bool = False) -> list[dict]:
    """A beat's recipe for a rehearsal: it opens its own page, and a live
    answer stops before the prompt is sent unless asked to send it, because a
    sent prompt lands in the product's log and moves its numbers.

    A beat that stays on the page before goes on from it when that beat was
    just rehearsed (``continues``), else it is brought there first with the
    earlier beats' presses (``beats``, the whole plan)."""
    if beat.get("stays") and continues:
        ops = recipe(beat, retake=False)
    elif beats is not None and page_state_ops(beats, beat):
        ops = beat_ops(beats, beat, retake=True)
    else:
        ops = recipe(beat, retake=True)
    if beat["shot"] != "live_answer" or send_live:
        return ops
    stop = next(number for number, op in enumerate(ops) if op["op"] == "answer_start")
    return [op for op in ops[:stop] if op.get("action", {}).get("ref") != "@message"]


# The render's own card (the card action, where this AgentTake has it) takes
# one or two short lines on the brand colour, a blur of the frame before, or a
# hex colour, and fades in and out. A card it cannot draw — an image behind
# the text, a named colour, a long text — is drawn as a page instead.
RENDER_CARD_TEXT_MAX = 140
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def render_card_action(beat: dict) -> dict | None:
    from .schema import ACTION_TYPES

    if "card" not in ACTION_TYPES:
        return None
    background = (beat.get("background") or "auto").strip()
    if background == "auto":
        background = "brand"
    if not (background in ("brand", "blur") or _HEX.match(background)):
        return None
    if len(beat["text"]) > RENDER_CARD_TEXT_MAX:
        return None
    return {"type": "card", "text": beat["text"], "background": background}


RunAction = Callable[[str, dict, str], Awaitable[tuple[dict, Any]]]


def new_text(before: str, now: str, question: str = "") -> str:
    """What the page says now that it did not before, the question left out:
    what lies between the longest common start and end of the two texts."""
    start = 0
    limit = min(len(before), len(now))
    while start < limit and before[start] == now[start]:
        start += 1
    end = 0
    while end < limit - start and before[len(before) - 1 - end] == now[len(now) - 1 - end]:
        end += 1
    added = now[start:len(now) - end]
    if question.strip():
        added = added.replace(question.strip(), " ")
    return re.sub(r"[ \t]+", " ", re.sub(r"\s*\n\s*", "\n", added)).strip()


def answer_focus(text: str) -> str:
    """Words to frame an answer by, when the director named none: the start
    of its first line with three words or more."""
    for line in text.splitlines():
        words = line.split()
        if len(words) >= 3:
            return " ".join(words[:8])
    return " ".join(text.split()[:8])


async def watch_answer(
    read_text: Callable[[], Awaitable[str]], before: str, question: str, timeout: float,
    quiet: float | None = None, poll: float | None = None,
    clock: Callable[[], float] | None = None, sleep: Callable[[float], Awaitable[Any]] | None = None,
) -> dict:
    """Read the page until its new text has stopped growing for ``quiet``
    seconds, or ``timeout`` has passed. Returns the text, whether it
    settled, and the seconds it took."""
    import time
    quiet = ANSWER_QUIET_SECONDS if quiet is None else quiet
    poll = ANSWER_POLL_SECONDS if poll is None else poll
    clock = clock or time.monotonic
    sleep = sleep or asyncio.sleep
    started = clock()
    text, changed = "", started
    while True:
        current = new_text(before, await read_text(), question)
        now = clock()
        if current != text:
            text, changed = current, now
        elif len(text) >= ANSWER_MIN_CHARS and now - changed >= quiet:
            return {"text": text, "settled": True, "seconds": round(now - started, 1)}
        if now - started >= timeout:
            return {"text": text, "settled": False, "seconds": round(now - started, 1)}
        await sleep(poll)


def answer_verdict(watched: dict, expect: str | None, timeout: float) -> tuple[str | None, str | None, str | None]:
    """(the text to frame, a failure reason, a note) for a watched answer."""
    text = watched["text"]
    said = text if len(text) <= 160 else text[:157] + "..."
    if not text:
        return None, f"no_answer: nothing new appeared on the page in {timeout:g} s", None
    still = "" if watched["settled"] else f" (still growing after {watched['seconds']:g} s)"
    if expect and expect.lower() not in text.lower():
        return None, (f"answer_without_text: the answer does not contain {expect!r}{still}; it said: {said!r}. "
                      "Wait for words it does say, or leave wait_for_text out"), None
    note = f"the answer was still growing after {watched['seconds']:g} s; it is shown as it was" if still else None
    return expect or answer_focus(text), None, note


def _with_answer(op: dict, answer: str) -> dict:
    """The op with "@answer" replaced by the text the answer op framed."""
    if op.get("focus_text") == "@answer":
        op = {**op, "focus_text": answer}
    action = op.get("action")
    if action and "@answer" in (action.get("text"), action.get("wait_for_text")):
        op = {**op, "action": {key: answer if value == "@answer" else value for key, value in action.items()}}
    return op


# Compiled by the browser's devtools, not eval, so a page whose CSP forbids
# eval is read too, in its own global scope.
SETUP_JS = """() => {
  try { %s; } catch (e) { return {ok: false, error: String(e).slice(0, 200)}; }
  return {ok: true};
}"""
# After a setup the page redraws what it was told.
SETUP_SETTLE_SECONDS = 0.6

EXPECT_JS = """() => {
  let value;
  try { value = (%s); } catch (e) { return {met: false, value: "an error: " + e}; }
  let shown;
  try { shown = JSON.stringify(value); } catch (e) { shown = String(value); }
  return {met: !!value, value: shown === undefined ? String(value) : shown.slice(0, 120)};
}"""


async def read_expect(page: Any, expression: str, seconds: float = EXPECT_SECONDS,
                      poll: float = EXPECT_POLL_SECONDS) -> tuple[bool, str, float]:
    """(met, the value as shown, seconds it took): read a beat's expect in the
    page until it is true or ``seconds`` have passed. Read in the page's own
    global scope, so a game's top-level names (SCENES, G) are there."""
    started = time.monotonic()
    value = "not read"
    while True:
        try:
            answer = await page.evaluate(EXPECT_JS % expression)
            if answer.get("met"):
                return True, answer.get("value", ""), round(time.monotonic() - started, 1)
            value = answer.get("value", "")
        except Exception as exc:  # a page that navigated away mid-read
            value = f"not readable: {str(exc).splitlines()[0][:120]}"
        if time.monotonic() - started >= seconds:
            return False, value, round(time.monotonic() - started, 1)
        await asyncio.sleep(poll)


async def run_ops(session: Any, session_id: str, ops: list[dict], run_action: RunAction) -> dict:
    """Play a recipe's ops against a live session, in order, stopping at the
    first that fails. Returns ok, and on a failure the reason."""
    fields: dict[str, str] = {}
    notes: list[str] = []
    before = ""
    answer: str | None = None
    # Whether the last scroll to a beat's words moved the page.
    page_moved = False
    ops = list(ops)
    # Graphics set for a beat that failed before its line are not this beat's.
    if hasattr(session, "set_graphics"):
        session.set_graphics()
    for number, op in enumerate(ops):
        kind = op["op"]
        if kind == "stay":
            if not same_address(getattr(getattr(session, "page", None), "url", None), op["url"]):
                ops[number + 1:number + 1] = op["open"]
                notes.append("not on the page the beat before shows: opened it")
            continue
        if kind == "answer_start":
            before = await session.page_text()
            continue
        if kind == "setup":
            try:
                done = await session.page.evaluate(SETUP_JS % op["js"])
            except Exception as exc:  # a page that navigated away
                done = {"ok": False, "error": str(exc).splitlines()[0][:200]}
            if not done.get("ok"):
                return {"ok": False, "op": number, "notes": notes,
                        "reason": f"setup_failed: {op['js']!r} threw {done.get('error')}: check the hook's "
                                  "name with probe(read=[...]) on the page"}
            await asyncio.sleep(SETUP_SETTLE_SECONDS)
            continue
        if kind == "expect":
            met, value, seconds = await read_expect(session.page, op["js"], op.get("seconds", EXPECT_SECONDS))
            if not met:
                return {"ok": False, "op": number, "notes": notes,
                        "reason": f"expect_unmet: {op['js']!r} was {value} {seconds:g} s after the presses: the "
                                  "page did not get where the line says. Check the presses against the still, "
                                  "or rehearse the beat on its own"}
            continue
        if kind == "answer":
            watched = await watch_answer(session.page_text, before, op.get("question", ""), op["timeout"])
            answer, reason, note = answer_verdict(watched, op.get("expect"), op["timeout"])
            if reason:
                return {"ok": False, "op": number, "notes": notes, "reason": reason}
            if note:
                notes.append(note)
            continue
        if answer is not None:
            op = _with_answer(op, answer)
        if kind == "consent":
            try:
                clicked = await session.dismiss_consent(CONSENT_REFUSE, CONSENT_MANAGERS, CONSENT_NOTICE)
            except Exception:
                clicked = None
            if clicked:
                notes.append(f"closed a consent banner ({clicked})")
            continue
        if kind == "observe":
            await session.observe("refs")
            fields = await session.form_fields()
            continue
        if kind == "shot":
            zoom = op["zoom"]
            move_seconds, land = op.get("move_seconds"), op.get("land")
            if op.get("stays") and page_moved:
                # The page scrolled to the words offscreen, which is a jump
                # in the film: the camera cuts with it instead of panning
                # across a page that is no longer the one it was framing.
                move_seconds, land = 0.0, None
            result = await session.set_shot(
                "wide" if zoom <= 1.0 else "medium", zoom, None, op.get("focus_text"),
                move_seconds, lift=op.get("lift", False), fit=op.get("fit", False),
                panels=op.get("panels", False), keep_zoom=op.get("keep_zoom", False), land=land,
            )
            # A shot with no focus pushes in on the centre on purpose.
            if result.get("camera_note") and op.get("focus_text"):
                notes.append(result["camera_note"])
            continue
        if kind == "graphics":
            callout = op.get("callout")
            if callout and said_at(callout, op.get("line", "")) is None and not quote_on_page(
                    callout, loose_text(await session.page_text())):
                # A label is the page's words or the line's, never a claim of
                # its own: the film would state what no source says.
                notes.append(f"callout_not_shown: {callout!r} is neither on the page nor in the line, word "
                             "for word; use words the page shows or the line says")
                callout = None
            session.set_graphics(callout, op.get("caption"), op.get("target_text"), op.get("emphasis"))
            continue
        action = dict(op["action"])
        ref = action.get("ref") or ""
        if ref.startswith("@"):
            if not fields.get(ref[1:]):
                return {"ok": False, "op": number, "notes": notes,
                        "reason": f"no {ref[1:]} field found on {getattr(getattr(session, 'page', None), 'url', 'the page')}"}
            action["ref"] = fields[ref[1:]]
        payload, _ = await run_action(session_id, action, op.get("narration", ""))
        if not payload.get("ok"):
            error = payload.get("error") or {}
            return {"ok": False, "op": number, "notes": notes, "action": action["type"],
                    "reason": f"{action['type']}: {error.get('type', 'failed')}: {error.get('message', '')}".strip()}
        if action["type"] == "scroll_to_text":
            page_moved = float(payload.get("moved_px") or 0) > PAGE_MOVED_PX
        if (payload.get("graphics") or {}).get("dropped"):
            notes.append(f"callout_not_shown: {payload['graphics']['dropped']}")
        if (payload.get("graphics") or {}).get("emphasis_dropped"):
            notes.append(f"emphasis_not_shown: {payload['graphics']['emphasis_dropped']}")
        if op.get("narration") and focus_covered(payload.get("focus_cover")):
            # The step went through, but its line plays over a dialog, a
            # banner or an ad: a beat nobody can read is not shot.
            return {"ok": False, "op": number, "notes": notes, "action": action["type"],
                    "reason": f"focus_covered: {describe_cover(payload['focus_cover'])}. Close or avoid it, "
                              "or give the beat another url or wait_for_text"}
        if action["type"] == "scroll" and action.get("ms") and not (payload.get("scrolled") or {}).get("pixels"):
            notes.append("the glide moved nothing: the page is no taller than the screen")
    return {"ok": True, "notes": notes}
