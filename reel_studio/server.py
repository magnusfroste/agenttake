"""FastMCP entry point for AgentTake (formerly reel-studio)."""

import asyncio
import time
from typing import Annotated, Any, Awaitable, Callable, Literal
import hmac
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.parse
from urllib.parse import urlparse
import uuid

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, Field, ValidationError
import uvicorn
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp

from .engine import BrowserSession, output_root
from . import store
from . import retention
from . import sensitive
from . import signature

# Every instance keeps its own backlog; the roadmap they share is the
# upstream project's issue tracker. An item is proposed there with a
# prefilled link, or filed outright when REEL_GITHUB_TOKEN is set.
UPSTREAM_REPO = os.environ.get("REEL_UPSTREAM_REPO", "magnusfroste/agenttake").strip().strip("/")
UPSTREAM_URL = f"https://github.com/{UPSTREAM_REPO}"
from .graphics import STYLES as GRAPHIC_STYLES, graphic_cues, load_graphics, title_cue
from .render import (
    FONT_PATH,
    PAGE_CHANGING_ACTIONS,
    RenderConfig,
    probe_duration,
    rerender_narration,
    segmented_render,
    segmented_render_enabled,
    read_storyboard,
    write_storyboard,
    subtitle_cues,
    wants_lead_in,
    burn_subtitles,
    STORYBOARD_DIR,
    WINDOW_MARGIN,
    QUIET_FLOOR,
    SEGMENT_FLOOR,
    CARD_TEXT_MAX,
    card_background,
    change_card,
    clean_card_text,
    read_cards,
    load_cards,
)
from . import pickup
from .camera import MAX_OUTPUT_SCALE, MAX_ZOOM, Camera
from . import review as checks
from . import storyboard as boards
from . import probe as scout
from . import sound as page_sound
from . import music as music_library
from .schema import TapPoint, secret_names, ACTION_CONTRACT, ACTION_TYPES, FRAMINGS, Action, action_json_schema, mask_stylesheet
from .tts import (
    TTSProviderError,
    elevenlabs_characters_left,
    elevenlabs_request,
    elevenlabs_configured,
    list_elevenlabs_voices,
    normalize_provider,
    synthesize,
    validate_provider,
)


LOCAL_ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
LOCAL_ALLOWED_ORIGINS = [
    "http://127.0.0.1",
    "http://127.0.0.1:*",
    "http://localhost",
    "http://localhost:*",
    "http://[::1]",
    "http://[::1]:*",
]


def transport_security_from_env() -> TransportSecuritySettings:
    """Build DNS-rebinding protection settings for local and public hosts."""
    allowed_hosts = list(LOCAL_ALLOWED_HOSTS)
    allowed_origins = list(LOCAL_ALLOWED_ORIGINS)
    configured = False

    public_base_url = os.environ.get("REEL_PUBLIC_BASE_URL", "").strip()
    if public_base_url:
        parsed = urlparse(public_base_url)
        if parsed.scheme and parsed.netloc and parsed.hostname:
            configured = True
            hostname = parsed.hostname
            host_pattern = f"[{hostname}]:*" if ":" in hostname else f"{hostname}:*"
            allowed_hosts.extend([parsed.netloc, host_pattern])
            origin = f"{parsed.scheme}://{parsed.netloc}"
            origin_pattern = f"{parsed.scheme}://{host_pattern.removesuffix(':*')}:*"
            allowed_origins.extend([origin, origin_pattern])

    for value in os.environ.get("REEL_ALLOWED_HOSTS", "").split(","):
        hostname = value.strip()
        if not hostname:
            continue
        configured = True
        allowed_hosts.extend([hostname, f"{hostname}:*"])

    if not configured:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(allowed_hosts)),
        allowed_origins=list(dict.fromkeys(allowed_origins)),
    )


mcp = FastMCP(
    "agenttake",
    instructions=(
        "AgentTake shoots narrated web films. To direct one, call director_guide first: it has the "
        "whole procedure. Then every reply says what comes next under `next`, and after finish "
        "review_session gives a `verdict`: fix, ready_for_approval or needs_human."
    ),
    transport_security=transport_security_from_env(),
)
sessions: dict[str, BrowserSession] = {}


def feedback_result(payload: dict, *screenshots: object) -> CallToolResult:
    """Return structured JSON plus an MCP image for each still available."""
    content: list[object] = [
        TextContent(type="text", text=json.dumps(payload)),
    ]
    for screenshot in screenshots:
        if screenshot:
            content.append(Image(path=screenshot).to_image_content())
    return CallToolResult(content=content, structuredContent=payload)


PAGE_STYLES = """
    :root { color-scheme: dark; font-family: Inter, ui-sans-serif, system-ui, sans-serif; }
    * { box-sizing: border-box; }
    body { margin: 0; background: #0d111a; color: #edf1f7; }
    main { max-width: 1020px; margin: 0 auto; padding: 34px 24px 88px; }
    nav { display: flex; justify-content: space-between; align-items: center; gap: 20px; }
    nav strong { color: #fff; letter-spacing: -.02em; }
    nav a, a { color: #9eb1ff; text-decoration: none; }
    nav a:hover, a:hover { text-decoration: underline; }
    .eyebrow { color: #8ea7ff; font-weight: 700; letter-spacing: .12em; text-transform: uppercase; }
    .hero { max-width: 820px; padding: 112px 0 72px; }
    h1 { font-size: clamp(2.9rem, 8vw, 6.5rem); letter-spacing: -.06em; line-height: .94; margin: 16px 0 28px; }
    h2 { color: #d4dcff; font-size: 1.8rem; margin: 54px 0 18px; }
    h3 { color: #fff; margin: 0 0 10px; }
    p, li { color: #b9c1d2; font-size: 1.05rem; line-height: 1.65; }
    .lede { font-size: 1.25rem; max-width: 680px; }
    .actions { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 30px; }
    .button { background: #8ea7ff; border-radius: 9px; color: #10131a; display: inline-block; font-weight: 750; padding: 12px 18px; }
    .button:hover { background: #b8c6ff; text-decoration: none; }
    .button.secondary { background: #1b2438; color: #dbe2ff; }
    .delete-button { background: #3a1220; border: 1px solid #8f3345; color: #ff9aa8; font-weight: 750; border-radius: 9px; display: inline-block; padding: 6px 12px; font-size: 0.85rem; cursor: pointer; }
    .delete-button:hover { background: #5a1c2e; }
    .video-card .delete-button { display: none; }
    body.managing .video-card .delete-button { display: inline-block; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; }
    .card, .endpoint { background: #151b28; border: 1px solid #2a354d; border-radius: 14px; padding: 20px; }
    .card p { margin: 0; }
    .steps { counter-reset: step; list-style: none; padding: 0; }
    .steps li { counter-increment: step; display: flex; gap: 14px; margin: 15px 0; }
    .steps li::before { content: counter(step); background: #7188ff; border-radius: 50%; color: #10131a; flex: 0 0 28px; font-weight: 800; height: 28px; line-height: 28px; text-align: center; }
    code, pre { background: #1b2130; border: 1px solid #303a52; border-radius: 10px; }
    code { padding: 2px 6px; color: #d5ddff; }
    pre { overflow-x: auto; padding: 18px; color: #d5ddff; }
    .endpoint { border-left: 3px solid #7188ff; border-radius: 0 12px 12px 0; }
    .tool { margin: 18px 0; }
    .tool code { color: #fff; font-size: 1rem; }
    .muted { color: #8490a8; }
    .theater-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 18px; }
    .video-card { overflow: hidden; padding: 0; }
    .video-card video { display: block; width: 100%; background: #080b11; }
    .video-card-body { padding: 18px; }
    .video-card h3 { overflow-wrap: anywhere; }
    .placeholder { border: 1px dashed #405070; border-radius: 14px; padding: 28px; text-align: center; }
    .backlog-item { position: relative; }
    .badges { display: flex; flex-wrap: wrap; gap: 7px; margin: 12px 0; }
    .badge { background: #263453; border-radius: 999px; color: #dbe2ff; font-size: .8rem; padding: 4px 9px; }
    .status-badge { border: 1px solid transparent; }
    .status-open { background: #263453; }
    .status-planned { background: #3d315f; border-color: #8d70d8; }
    .status-in_progress { background: #5b431d; border-color: #d59a37; }
    .status-shipped { background: #1f4d3b; border-color: #4db986; }
    .status-wont_fix { background: #303744; border-color: #68758b; }
    .backlog-item-muted { opacity: .62; }
    .backlog-item-muted h3 { text-decoration: line-through; }
    .status-summary { display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 28px; }
"""


# The AT monogram (AgentTake, formerly reel-studio): the tab icon, its PNG
# fallback and the badge on the share image are one mark. The PNG was still an
# "R" for Reel until 2026-10-27.
BRAND_BLUE = "#2563eb"
FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
<rect width="32" height="32" rx="7" fill="#2563eb"/>
<text x="16" y="21.5" text-anchor="middle" font-family="DejaVu Sans, Arial, Helvetica, sans-serif"
 font-size="15" font-weight="700" letter-spacing="-0.5" fill="#ffffff">AT</text>
</svg>"""


def page_shell(
    title: str,
    content: str,
    description: str = "",
    canonical_path: str = "/",
    base_url: str = "",
    structured_data: str = "",
    og_image_path: str | None = None,
    share_title: str | None = None,
    noindex: bool = False,
) -> str:
    """Wrap public page content in the shared landing/docs layout.

    og_image_path and share_title are what a link preview on LinkedIn, X or
    Slack shows — a watch page passes its own poster and title, so a shared
    video looks like the video and not like AgentTake.
    """
    escaped_title = html.escape(title)
    escaped_share_title = html.escape(share_title or f"{title} · AgentTake", quote=True)
    escaped_description = html.escape(description, quote=True)
    canonical_url = html.escape(
        f"{base_url.rstrip('/')}{canonical_path}", quote=True
    )
    # The brand assets carry their version in the URL: Cloudflare keeps them
    # four hours, and LinkedIn longer, so a new mark under the old URL showed
    # the old one (2026-10-27).
    og_image_path = og_image_path or f"/og.png?v={ASSET_VERSION}"
    og_image = html.escape(f"{base_url.rstrip('/')}{og_image_path}", quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escaped_title} · AgentTake</title>
  <meta name="description" content="{escaped_description}">
  <link rel="canonical" href="{canonical_url}">{'<meta name="robots" content="noindex">' if noindex else ''}
  <link rel="icon" href="/favicon.svg?v={ASSET_VERSION}" type="image/svg+xml">
  <link rel="alternate icon" href="/favicon.png?v={ASSET_VERSION}" type="image/png">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="AgentTake">
  <meta property="og:title" content="{escaped_share_title}">
  <meta property="og:description" content="{escaped_description}">
  <meta property="og:url" content="{canonical_url}">
  <meta property="og:image" content="{og_image}">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="{escaped_share_title}">
  <meta name="twitter:description" content="{escaped_description}">
  <meta name="twitter:image" content="{og_image}">
  {structured_data}
  <style>{PAGE_STYLES}</style>
</head>
<body>
  <main>
    <nav><strong>AgentTake</strong><span><a href="/">Home</a> · <a href="/theater">Theater</a> · <a href="/backlog">Backlog</a> · <a href="/bug_report">Bug reports</a> · <a href="/docs">Docs</a> · <a href="{UPSTREAM_URL}" rel="noopener">GitHub ↗</a></span></nav>
    {content}
  </main>
</body>
</html>"""


def mcp_endpoint() -> str:
    public_base_url = os.environ.get("REEL_PUBLIC_BASE_URL", "").rstrip("/")
    return f"{public_base_url}/mcp" if public_base_url else "/mcp"


def build_llms_txt(base_url: str) -> str:
    base = base_url.rstrip("/")
    return f"""# AgentTake

AgentTake turns any AI agent into a video director for narrated browser tutorials
and product demos. Bring your own agent, on any model: observe the UI, direct
deliberate actions, move the camera, narrate the story, and finish a polished MP4
with a public watch page.

Start with the `director` MCP prompt: it walks an agent through the whole loop.

## MCP

Endpoint: {base}/mcp
Authentication: `Authorization: Bearer <REEL_API_TOKEN>`

Core loop: `start_session` → `observe` → `act` with optional narration → `finish`.
Or a storyboard: `director_guide` (the shot menu and a 60-second template), then
`plan_storyboard(beats=[{{"shot": ..., "line": ..., "source": ...}}])` checks it without
recording (sources, URLs, secrets, length), `shoot_storyboard(session_id, plan_id)`
shoots each beat with a tested recipe, `shoot_beat` retakes one, and after `finish`
`apply_retakes` puts retakes in place before `rerender`.
Core tools include `start_session`, `observe`, `act`, `act_batch`, `finish`,
`get_status`, `get_session`, and `list_sessions`.
Camera: `begin_shot(framing=wide|medium|close, focus_text|focus_ref, move_seconds)`
before the step it is for, checked with `preview_shot` (a still of the exact frame);
`verify_shot` after. Step flags, inside the action: `quiet` (silent on purpose),
`offscreen` (done but cut — signing in), `speed` 2-16 (a labelled time-lapse).
A long render makes `finish` answer with a `job_id`; `finish_status(job_id)` reports
its progress and, when done, the video URL.
After `finish`: `storyboard` shows the film part by part; `edit_step` hides a step,
sets a hold or a speed, or gives it a `position` in the video (a beat recorded again
at the end of the session plays where it belongs, with its camera and glide);
`update_step_narration` rewrites a line, `edit_cards` a card; `rerender` applies them without recording
again. Before sharing, `set_watch_page` gives the watch page a title, a description
and the moment its link-preview image is taken from.
`subtitles=true` (start_session or rerender) burns the narration in, for feeds that play muted;
`subtitle_style` (`soft`, `box` or `solid`) sets how dark the box behind it is.
A `card` step (`{{"type": "card", "text": ..., "background": "brand" | "blur" | "#rrggbb"}}`)
cuts a full-screen text card into the film mid-way, with its narration spoken over it.
Secrets: type a password as `{{{{secret:NAME}}}}` and AgentTake types its own
`REEL_SECRET_NAME` and masks the field; `start_session` lists the names it has.
`start_session(mask=[...])` blurs CSS selectors from the first frame.
Formats: 1920x1080 by default; `output_size` larger than the page at the same
aspect records at that scale (a 720x900 page with `output_size` `1080x1350` is a
sharp 4:5 video of a site's phone layout). Voices: `list_voices`, Edge free by
default, ElevenLabs with `provider="elevenlabs"`. Music: `list_music`, a mood
or a track as `start_session(music=...)`, mixed under the voice by AgentTake.
`act_batch(session_id, steps)` runs a whole beat of actions in one call; each
step is `{{"action": ..., "narration": ...}}` and execution stops on first error.
Finished sessions can be removed explicitly with `delete_session(session_id,
confirm=true)`; this deletes media and metadata for only that session. Add
`force=true` to also remove a stale active session orphaned by a restart.
The theater's Manage mode deletes over HTTP with
`DELETE /api/videos/{{id}}?confirm=true` and the same bearer token.
A person approves a film on its watch page (`POST /api/videos/{{id}}/approve`,
the bearer token; `?revoke=true` withdraws it). `?replaces=<an older film's id>`
publishes it in that film's place: the older one is withdrawn, and its watch
link, already shared, redirects to the new one (`?stay=1` shows the old).

Optional `start_session` branding parameters: `title`, `subtitle`, `accent`,
`cta_url`, `cta_text` (a closing card with a QR code of the link), `transitions`
(`smooth` or `cuts`), `title_background`, and `music` (a mood or a track from `list_music`, or `none`).
Target text reliably with `scroll_to_text` and non-recording `assert_visible`.
Use `click_and_wait` (or `click` with `wait_for_url`, `wait_for_text`, and
`settle_ms`) so narration starts after the destination page is visibly ready.
The director can declare and verify shot intent with `begin_shot` and `verify_shot`.
Observed refs are semantic (for example `button:new-contact`) rather than
position-only indexes. Use `select_option` for native/custom dropdowns and
`press_key` for keyboard-driven controls (with no `ref` the key goes to the page —
Escape closes a menu). `click` with `text` and no `ref` clicks the visible element
showing that text. A `scroll` reports `scrolled`: the pixels that moved and which
element. An offscreen step may wait up to 600000 ms for slow text.
Pass the script as `start_session(beats=[{{"line": ..., "label": ...}}])`, one entry
per narrated line in order: `review_session` (and `finish`'s review) flags a planned
line that was not recorded or was recorded out of order, a near-empty frame under a
line, and a menu or popover left open from an earlier step; `get_status` lists the
beats still to come. `contact_sheet(session_id, every_seconds=2)` returns the URL of
the finished video as one tiled picture.
Use `review_session` before finishing to scan for leaked secrets or focus defects.
Edit finished narration with `update_step_narration`, then use `rerender`.
Storage retention uses `REEL_MAX_CLIPS` and `REEL_KEEP_RAW_CLIPS`; call the
token-protected `prune` tool to clean old finished sessions manually.

## Public resources

- `/theater` — finished narrated videos
- `/backlog` and `/bug_report` — this instance's backlog and bug reports, each item proposable upstream as a GitHub issue
- `get_signature` / `set_signature` — the house style (colours, type, sign-off, AI label, voice, writing rules) every film carries, versioned; the director reads it at the end of `director_guide`
- `/docs` — detailed API documentation
- `/api/videos`, `/api/backlog`, `/api/bug_reports` — JSON feeds

## Run your own

Open source (MIT): https://github.com/magnusfroste/agenttake — one Docker
container (`docker compose up -d --build`), 2 CPU cores and 2 GB RAM, on any
server, in Easypanel, or as a template in AgentHotel.

"""


def build_sitemap(base_url: str) -> str:
    base = base_url.rstrip("/")
    paths = ["/", "/theater", "/backlog", "/bug_report", "/docs"]
    urls = "\n".join(
        f"  <url><loc>{html.escape(base + path)}</loc></url>"
        for path in paths
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n"
        "</urlset>\n"
    )


def clean_display_title(title_or_url: str | None) -> str:
    """Return a safe, readable title stripped of tokens, passwords, and query blobs."""
    if not title_or_url or not str(title_or_url).strip():
        return "Untitled Demo"
    text = str(title_or_url).strip()
    if text.startswith(("http://", "https://")):
        try:
            parsed = urllib.parse.urlsplit(text)
            path = parsed.path.strip("/")
            if path:
                last_segment = path.split("/")[-1]
                slug = re.sub(r"[-_]+", " ", last_segment).strip()
                if slug:
                    return slug.title()
            netloc = parsed.netloc.split(":")[0]
            parts = [p for p in netloc.split(".") if p and p not in {"www", "com", "org", "net", "io", "app"}]
            if parts:
                return parts[-1].capitalize() + " Demo"
            return "Web Demo"
        except Exception:
            return "Product Demo"
    # Mask parameters or tokens if present
    cleaned = re.sub(r"(?:[?&/]|(?<=\s))(?:token|auth|key|secret|password|access_token)=[^&#\s]+", lambda m: m.group(0).split("=")[0] + "=[REDACTED]", text, flags=re.IGNORECASE)
    # Remove raw token strings
    cleaned = re.sub(r"\b(?:eyJ[a-zA-Z0-9_-]{10,}|[0-9a-fA-F]{32,64})\b", "[REDACTED]", cleaned)
    return cleaned.strip() or "Product Demo"


def sanitize_public_url(url: str | None) -> str:
    """Return a URL safe for public display: scheme, host, and path only.

    Query strings and fragments are dropped entirely so auth tokens or other
    secrets carried in URLs never leak through listings or metadata.
    """
    if not url or not str(url).strip():
        return ""
    try:
        parsed = urllib.parse.urlsplit(str(url).strip())
        if not parsed.scheme or not parsed.netloc:
            return ""
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, "", "")
        )
    except Exception:
        return ""


def build_robots(base_url: str) -> str:
    base = base_url.rstrip("/")
    return (
        "User-agent: *\n"
        "Allow: /\n"
        f"Sitemap: {base}/sitemap.xml\n"
        f"Agents: {base}/llms.txt\n"
    )


def _asset_cache_dir() -> Path:
    try:
        directory = output_root() / ".public-assets"
        directory.mkdir(parents=True, exist_ok=True)
        return directory
    except OSError:
        directory = Path(tempfile.gettempdir()) / "reel-studio-public-assets"
        directory.mkdir(parents=True, exist_ok=True)
        return directory


def _drawtext_escape(text: str) -> str:
    return (
        text.replace("\\", r"\\")
        .replace(":", r"\:")
        .replace("'", r"\'")
        .replace(",", r"\,")
        .replace("%", r"\%")
    )


# Part of the cached files' names: a new design gets new files. Generated
# once and kept, the favicon PNG stayed the old "R" for three weeks after the
# rename.
ASSET_VERSION = "at1"


def _bold_font() -> str:
    bold = FONT_PATH.replace("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")
    return bold if Path(bold).is_file() else FONT_PATH


def _generate_png_asset(path: Path, width: int, height: int) -> None:
    if not Path(FONT_PATH).is_file():
        raise RuntimeError(f"Asset font is missing: {FONT_PATH}")
    bold = _bold_font()
    if width == 32:
        filters = (
            f"drawtext=fontfile={bold}:text='AT':fontcolor=white:"
            "fontsize=15:x=(w-text_w)/2:y=(h-text_h)/2"
        )
        source = f"color=c={BRAND_BLUE}:s={width}x{height}:r=1:d=1"
    else:
        filters = ",".join(
            [
                f"drawbox=x=80:y=118:w=150:h=150:color={BRAND_BLUE}:t=fill",
                f"drawtext=fontfile={bold}:text='AT':fontcolor=white:"
                "fontsize=78:x=80+(150-text_w)/2:y=118+(150-text_h)/2",
                f"drawtext=fontfile={bold}:text='AgentTake':"
                "fontcolor=white:fontsize=96:x=268:y=140",
                f"drawtext=fontfile={FONT_PATH}:text='The ultimate tool for agentic directors':"
                "fontcolor=#b9c8ff:fontsize=38:x=84:y=330",
                f"drawtext=fontfile={FONT_PATH}:text='narrated browser tutorials, directed by AI agents':"
                "fontcolor=#9eb1ff:fontsize=24:x=86:y=535",
            ]
        )
        source = f"color=c=#1f2a44:s={width}x{height}:r=1:d=1"
    temporary = path.with_suffix(".tmp.png")
    subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source,
            "-vf", filters, "-frames:v", "1", str(temporary),
        ],
        check=True,
    )
    temporary.replace(path)


def favicon_png_path() -> Path:
    path = _asset_cache_dir() / f"favicon-{ASSET_VERSION}.png"
    if not path.is_file():
        _generate_png_asset(path, 32, 32)
    return path


def og_image_path() -> Path:
    path = _asset_cache_dir() / f"og-{ASSET_VERSION}.png"
    if not path.is_file():
        _generate_png_asset(path, 1200, 630)
    return path


def video_url(session_id: str) -> str:
    """Return the public relative URL for a finished session video.

    Versioned by the file's mtime, like the poster: a rerender writes the
    same path, and Cloudflare kept serving the old MP4 under the bare URL
    (take 2 of the Sluss film shipped the old line for a while)."""
    path = output_root() / session_id / "video.mp4"
    try:
        return f"/videos/{session_id}/video.mp4?v={int(path.stat().st_mtime)}"
    except OSError:
        return f"/videos/{session_id}/video.mp4"


def narrations_by_part(session: dict) -> dict[int, str]:
    """Each storyboard part's line. A part's "step" counts the steps that are
    in the video (offscreen and failed ones are not), not the session's step
    numbers — keyed by those, take 21's lines (steps 16-26, after an
    offscreen sign-in) matched no part and the video got no subtitles."""
    visible = [
        step for step in session.get("steps", [])
        if step.get("offset_seconds") is not None and not step.get("offscreen")
    ]
    return {number: step.get("narration_text") or "" for number, step in enumerate(visible)}


def offsets_by_part(session: dict) -> dict[int, float]:
    """Each storyboard part's step offset on the recording's clock, keyed as
    narrations_by_part is."""
    visible = [
        step for step in session.get("steps", [])
        if step.get("offset_seconds") is not None and not step.get("offscreen")
    ]
    return {number: float(step["offset_seconds"]) for number, step in enumerate(visible)}


TITLE_AT_HELP = (
    "Where the title and subtitle go. over (default): over the film's first footage, top left, for its first "
    "three seconds, so the film opens on the product and the hook line is heard at once. card: a 3-second "
    "title card before the film."
)


SIGNED_HELP = (
    "Whether the closing card carries the house's signature line (its signature_line, such as "
    "\"Directed by Hermes · AgentHotel\"). Default true. false for a film the house's director did not "
    "direct: the line is left out. The AI label stays on every film."
)


def _signed(session: dict) -> bool:
    """Whether a session's closing card carries the signature line: yes unless it said no."""
    return (session.get("start_args") or {}).get("signed") is not False


def _title_at(session: dict) -> str:
    """Where a session's film has its title: "over" unless it asked for a card.
    A film from before title_at existed had a card, and keeps it."""
    return "over" if (session.get("start_args") or {}).get("title_at") == "over" else "card"


def apply_subtitles(session_id: str) -> bool:
    """Burn the narration into a finished video when its session asks for it,
    and the film's graphics (callouts, lower thirds) whether it does or not.
    True when subtitles were written.

    Runs on the freshly rendered file (finish, rerender), so it is never
    applied twice. The storyboard stills are taken before, without text.
    """
    session = store.get_session(session_id)
    if not session or not session.get("video_path"):
        return False
    video = Path(session["video_path"])
    parts = read_storyboard(video.parent)
    cues = subtitle_cues(parts, narrations_by_part(session)) if session.get("subtitles") else []
    graphics = graphic_cues(parts, offsets_by_part(session), load_graphics(video.parent))
    if _title_at(session) == "over":
        card_offsets = {round(offset, 3) for offset in load_cards(video.parent)}
        offsets = offsets_by_part(session)
        footage = [part for part in parts
                   if not (part.get("step") in offsets and round(float(offsets[part["step"]]), 3) in card_offsets)]
        title = title_cue(footage, session.get("title") or "", session.get("subtitle") or "")
        if title:
            graphics = [title, *graphics]
    burn_subtitles(video, cues, session.get("subtitle_style") or "soft", graphics,
                   session.get("graphics_style") or None)
    return bool(cues)


def public_watch_url(session_id: str) -> str:
    """The film's watch page, absolute when this service knows its address."""
    return f"{os.environ.get('REEL_PUBLIC_BASE_URL', '').rstrip('/')}/watch/{session_id}"


def public_video_url(session_id: str) -> str | None:
    """The finished video's absolute URL at the address this service has now."""
    base = os.environ.get("REEL_PUBLIC_BASE_URL", "").rstrip("/")
    return f"{base}{video_url(session_id)}" if base else None


def display_title_for(session: dict) -> str:
    """The title a finished video is shown and shared under."""
    if (session.get("page_title") or "").strip():
        return session["page_title"].strip()
    return clean_display_title(session.get("title") or session.get("start_url") or "Video Demo")


POSTER_SIZE = (1200, 630)


def poster_path(session_id: str) -> Path:
    return output_root() / session_id / "poster.jpg"


def poster_seconds(session: dict) -> float:
    """Where the poster frame is taken: the chosen moment, else a third in —
    past any title card, into the product."""
    duration = float(session.get("duration_seconds") or 0.0)
    chosen = session.get("poster_at")
    if chosen is not None:
        return max(0.0, min(float(chosen), max(duration - 0.1, 0.0)))
    return round(duration * 0.33, 2) if duration > 0 else 0.0


def ensure_poster(session: dict, force: bool = False) -> Path | None:
    """A 1200x630 link-preview image from the video itself.

    The frame is fitted inside the card over a blurred, darkened copy of
    itself, so a 4:5 or 9:16 video fills the card as well as a 16:9 one.
    Rebuilt when the video is newer than the poster (a re-render).
    """
    video = Path(session["video_path"]) if session.get("video_path") else None
    if video is None or not video.is_file():
        return None
    path = poster_path(session["id"])
    if not force and path.is_file() and path.stat().st_mtime >= video.stat().st_mtime:
        return path
    width, height = POSTER_SIZE
    graph = (
        f"[0:v]split[a][b];"
        f"[a]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
        f"boxblur=30:2,eq=brightness=-0.22[bg];"
        f"[b]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2"
    )
    tmp = path.with_suffix(".tmp.jpg")
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{poster_seconds(session):.2f}", "-i", str(video),
         "-frames:v", "1", "-filter_complex", graph, "-q:v", "3", str(tmp)],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0 or not tmp.is_file():
        print(f"[agenttake] poster for {session['id']} failed: {(result.stderr or '')[-300:]}", flush=True)
        tmp.unlink(missing_ok=True)
        return None
    tmp.replace(path)
    return path


def poster_url(session: dict) -> str:
    """The poster's public path, versioned so a link preview that cached an
    older poster fetches the new one."""
    path = poster_path(session["id"])
    version = int(path.stat().st_mtime) if path.is_file() else 0
    return f"/videos/{session['id']}/poster.jpg?v={version}"


def format_duration(duration: float | None) -> str:
    return f"{duration:.1f}s" if duration is not None else "Duration unavailable"


def video_card(session: dict) -> str:
    session_id = html.escape(session["id"], quote=True)
    display_title = display_title_for(session)
    title = html.escape(display_title)
    duration = html.escape(format_duration(session.get("duration_seconds")))
    finished_at = html.escape(session.get("finished_at") or "Recently finished")
    return f"""
    <article class="video-card card" data-session-id="{session_id}">
      <a href="/watch/{session_id}" style="display:block; text-decoration:none;">
        <video controls preload="metadata" src="{video_url(session_id)}"></video>
      </a>
      <div class="video-card-body">
        <h3><a href="/watch/{session_id}" style="color:inherit;">{title}</a></h3>
        <p class="muted">{duration} · {finished_at}</p>
        <div style="margin-top:10px; display:flex; gap:10px;">
          <a class="button secondary" style="font-size:0.85rem; padding:6px 12px;" href="/watch/{session_id}">Watch Theater</a>
          <a class="button secondary" style="font-size:0.85rem; padding:6px 12px;" href="{video_url(session_id)}" download>Download</a>
          <button type="button" class="button secondary" style="font-size:0.85rem; padding:6px 12px;" data-share-path="/watch/{session_id}" data-share-title="{title}">Share</button>
          <button type="button" class="delete-button" data-delete-id="{session_id}" data-delete-title="{title}">Delete</button>
        </div>
      </div>
    </article>"""


def approval_banner(session_id: str, title: str, approved: bool, replaced_by: str | None = None,
                    published: list[dict] | None = None) -> str:
    """On a watch page: whether a person has approved this film, and the button.

    A film waiting for approval can take a published film's place: that film
    is withdrawn and its link, already posted, leads here. Kotten take 4
    replaced take 2 on 2026-11-24 by a withdraw and an approve, and the link
    in a post still showed take 2, marked as awaiting approval."""
    safe_id, safe_title = html.escape(session_id, quote=True), html.escape(title, quote=True)
    if replaced_by:
        safe_new = html.escape(replaced_by, quote=True)
        return (f'<div class="card" style="margin-bottom:16px;"><strong>Replaced.</strong> '
                f'Its link leads to <a href="/watch/{safe_new}">the film published in its place</a>. '
                f'<button type="button" class="button secondary" data-approve-id="{safe_id}" '
                f'data-approve-title="{safe_title}">Publish this one again</button></div>')
    if approved:
        return (f'<p class="muted" style="margin-bottom:16px;">Approved and listed in the theater. '
                f'<button type="button" class="delete-button" data-approve-id="{safe_id}" data-approve-title="{safe_title}" '
                f'data-approve-revoke="true">Withdraw</button></p>')
    others = [film for film in published or [] if film["id"] != session_id]
    choice = ""
    if others:
        options = "".join(
            f'<option value="{html.escape(film["id"], quote=True)}">'
            f'{html.escape(display_title_for(film))} · {html.escape(str(film.get("finished_at") or "")[:16])}</option>'
            for film in others[:30]
        )
        choice = (f' <label class="muted" style="margin-left:8px;">Replaces '
                  f'<select data-replaces-for="{safe_id}"><option value="">nothing</option>{options}</select></label>')
    return (f'<div class="card" style="margin-bottom:16px;"><strong>Awaiting approval.</strong> '
            f'Only people with the link can see this film. '
            f'<button type="button" class="button" data-approve-id="{safe_id}" data-approve-title="{safe_title}">Approve</button>'
            f'{choice}</div>')


def video_refresh_script(container_id: str, featured: bool = False) -> str:
    mode = "true" if featured else "false"
    return f"""<script>
    (() => {{
      const container = document.getElementById("{container_id}");
      const featured = {mode};
      const card = (item) => {{
        const article = document.createElement("article");
        article.className = "video-card card";
        article.dataset.sessionId = item.id;
        const player = document.createElement("video");
        player.controls = true;
        player.preload = "metadata";
        player.src = item.video_url || `/videos/${{item.id}}/video.mp4`;
        const body = document.createElement("div");
        body.className = "video-card-body";
        const heading = document.createElement("h3");
        heading.textContent = item.title || item.start_url || "Video Demo";
        const meta = document.createElement("p");
        meta.className = "muted";
        meta.textContent = `${{item.duration_seconds == null ? "Duration unavailable" : item.duration_seconds.toFixed(1) + "s"}} · ${{item.finished_at || "Recently finished"}}`;
        const del = document.createElement("button");
        del.type = "button";
        del.className = "delete-button";
        del.dataset.deleteId = item.id;
        del.dataset.deleteTitle = item.title || item.start_url || "Video Demo";
        del.textContent = "Delete";
        body.append(heading, meta, del);
        article.append(player, body);
        return article;
      }};
      const refresh = async () => {{
        try {{
          const response = await fetch("/api/videos", {{cache: "no-store"}});
          if (!response.ok) return;
          const items = await response.json();
          if (featured) {{
            const latest = items[0];
            if (!latest || container.dataset.sessionId === latest.id) return;
            container.replaceChildren(card(latest));
            container.dataset.sessionId = latest.id;
            return;
          }}
          const existing = new Set([...container.children].map((item) => item.dataset.sessionId));
          items.slice().reverse().forEach((item) => {{
            if (!existing.has(item.id)) container.prepend(card(item));
          }});
          const empty = container.querySelector("[data-empty]");
          if (empty && items.length) empty.remove();
        }} catch (_) {{}}
      }};
      setInterval(refresh, 10000);
    }})();
    </script>"""


def video_admin_script() -> str:
    """Client helpers for token-authorized deletion from public pages.

    The delete buttons never expose the server token. The admin supplies it
    through a browser prompt; it is kept in sessionStorage so a page reload
    does not re-ask, and every DELETE request still passes the same bearer
    check that protects the MCP endpoint.
    """
    return """<script>
    (() => {
      // Share: the watch page's own address. On a phone the system share
      // sheet; elsewhere the link goes to the clipboard and the button says so.
      document.addEventListener("click", async (event) => {
        const button = event.target.closest("[data-share-path]");
        if (!button) return;
        const url = location.origin + button.dataset.sharePath;
        const touch = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
        if (touch && navigator.share) {
          try { await navigator.share({ title: button.dataset.shareTitle || document.title, url }); return; }
          catch (error) { if (error && error.name === "AbortError") return; }
        }
        try {
          await navigator.clipboard.writeText(url);
        } catch (error) {
          window.prompt("Copy this link:", url);
          return;
        }
        const label = button.dataset.label || button.textContent;
        button.dataset.label = label;
        button.textContent = "Link copied ✓";
        setTimeout(() => { button.textContent = label; }, 2000);
      });
    })();
    (() => {
      const TOKEN_KEY = "reel-studio-admin-token";
      const askToken = (retry) => {
        let token = sessionStorage.getItem(TOKEN_KEY) || "";
        if (!token || retry) {
          token = window.prompt(
            retry
              ? "That token was rejected. Enter the AgentTake admin token:"
              : "Enter the AgentTake admin token (the REEL_API_TOKEN):",
            token);
          if (token === null) return "";
          token = token.trim();
          sessionStorage.setItem(TOKEN_KEY, token);
        }
        return token;
      };
      const deleteVideo = async (id, title, onDone) => {
        if (!window.confirm(`Delete "${title}"? This permanently removes the video, its recording, and all metadata.`)) return;
        let token = askToken(false);
        if (!token) return;
        const send = () => fetch(`/api/videos/${id}?confirm=true`, {
          method: "DELETE",
          headers: { Authorization: `Bearer ${token}` },
        });
        let response = await send();
        if (response.status === 401) {
          sessionStorage.removeItem(TOKEN_KEY);
          token = askToken(true);
          if (!token) return;
          response = await send();
        }
        if (!response.ok) {
          window.alert("Delete failed with status " + response.status + ". The video is still listed.");
          return;
        }
        onDone();
      };
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-delete-id]");
        if (!button) return;
        event.preventDefault();
        const article = button.closest(".video-card");
        deleteVideo(
          button.dataset.deleteId,
          button.dataset.deleteTitle || "this video",
          () => {
            if (article) {
              article.remove();
            } else if (window.location.pathname.startsWith("/watch/")) {
              window.location.replace("/theater");
            }
          },
        );
      });
      const authorized = async (send) => {
        let token = askToken(false);
        if (!token) return null;
        let response = await send(token);
        if (response.status === 401) {
          sessionStorage.removeItem(TOKEN_KEY);
          token = askToken(true);
          if (!token) return null;
          response = await send(token);
        }
        return response;
      };
      document.addEventListener("click", async (event) => {
        const button = event.target.closest("[data-approve-id]");
        if (!button) return;
        event.preventDefault();
        const revoke = button.dataset.approveRevoke === "true";
        const verb = revoke ? "Withdraw" : "Approve";
        const pick = document.querySelector(`[data-replaces-for="${button.dataset.approveId}"]`);
        const replaces = !revoke && pick && pick.value ? pick.value : "";
        const also = replaces ? ` It replaces "${pick.options[pick.selectedIndex].text}": that film is withdrawn and its link leads here.` : "";
        if (!window.confirm(`${verb} "${button.dataset.approveTitle}"?${also}`)) return;
        const query = revoke ? "?revoke=true" : (replaces ? `?replaces=${encodeURIComponent(replaces)}` : "");
        const response = await authorized((token) => fetch(
          `/api/videos/${button.dataset.approveId}/approve${query}`,
          { method: "POST", headers: { Authorization: `Bearer ${token}` } },
        ));
        if (!response) return;
        if (!response.ok) { window.alert(`${verb} failed with status ${response.status}.`); return; }
        window.location.reload();
      });
      const showPending = async () => {
        const section = document.getElementById("pending-videos");
        const list = document.getElementById("pending-list");
        if (!section || !list) return;
        const response = await authorized((token) => fetch("/api/videos/pending", {
          headers: { Authorization: `Bearer ${token}` }, cache: "no-store",
        }));
        if (!response || !response.ok) return;
        const items = await response.json();
        list.replaceChildren(...items.map((item) => {
          const card = document.createElement("article");
          card.className = "card";
          const link = document.createElement("a");
          link.href = `/watch/${item.id}`;
          link.textContent = item.title || item.id;
          const approve = document.createElement("button");
          approve.type = "button";
          approve.className = "button";
          approve.style.marginLeft = "12px";
          approve.dataset.approveId = item.id;
          approve.dataset.approveTitle = item.title || item.id;
          approve.textContent = "Approve";
          card.append(link, approve);
          return card;
        }));
        section.hidden = items.length === 0;
      };
      const toggle = document.getElementById("manage-toggle");
      if (toggle) {
        toggle.addEventListener("click", () => {
          const managing = document.body.classList.toggle("managing");
          toggle.textContent = managing ? "Done managing" : "Manage videos";
          if (managing) showPending();
          else document.getElementById("pending-videos").hidden = true;
        });
      }
    })();
    </script>"""


def landing_page(base_url: str = "/") -> str:
    """Render the marketing landing page without exposing credentials."""
    endpoint = html.escape(mcp_endpoint())
    latest = store.list_finished_sessions(approved=True)[:1]
    featured = latest[0] if latest else None
    featured_content = (
        f"""<div id="featured-video" data-session-id="{html.escape(featured["id"], quote=True)}">
          {video_card(featured)}
        </div>"""
        if featured
        else """<div id="featured-video" class="placeholder">
          <p>No videos yet. Your next finished storyboard will appear here.</p>
        </div>"""
    )
    content = f"""
    <section class="hero">
      <div class="eyebrow">Your AI product demo team</div>
      <h1>Give your product a demo it deserves.</h1>
      <p class="lede">AgentTake lets an AI agent log into your web app and
      autonomously produce cool, inspiring narrated demo and marketing videos.
      It is like having an employee who demos your product better than you can.</p>
      <p class="muted">Part of <a href="https://github.com/magnusfroste/agenthotel">AgentHotel</a>,
      where it comes installed as Take — and it runs anywhere on its own.</p>
      <div class="actions">
        <a class="button" href="/docs">Read the docs</a>
        <a class="button secondary" href="https://github.com/magnusfroste/agenttake">View on GitHub</a>
      </div>
    </section>
    <h2>Turn complex flows into compelling stories</h2>
    <p>Products with dozens of modules and intricate workflows are painful to
    record manually. Let an agent explore the UI, follow a storyboard, and
    turn the moments that matter into a polished narrated walkthrough.</p>
    <ol class="steps">
      <li><span><strong>Observe</strong> The agent sees the current page, screenshot, and interactive refs.</span></li>
      <li><span><strong>Act</strong> It clicks, types, scrolls, hovers, or navigates one deliberate step at a time.</span></li>
      <li><span><strong>Frame</strong> It pushes the camera in on what matters, and previews the exact frame first.</span></li>
      <li><span><strong>Narrate</strong> Each step explains the product story in a natural voice, with a caption for muted viewers.</span></li>
      <li><span><strong>Render</strong> The dead air between steps is cut; the film gets title and closing cards and a public page.</span></li>
      <li><span><strong>Edit</strong> The agent reads its storyboard and fixes a beat without shooting it again.</span></li>
    </ol>
    <h2>Latest from the theater</h2>
    {featured_content}
    <p><a class="button secondary" href="/theater">See all videos →</a></p>
    {video_refresh_script("featured-video", featured=True)}
    <h2>Connect your agent</h2>
    <p class="endpoint">MCP endpoint: <code>{endpoint}</code></p>
    <!-- Example placeholder: Bearer <YOUR_TOKEN> -->
    <pre><code>claude mcp add --transport http agenttake {endpoint} \
  --header "Authorization: Bearer &lt;YOUR_TOKEN&gt;"</code></pre>
    <p class="muted">Use the server's <code>REEL_API_TOKEN</code> as the
    placeholder. Never commit or share the real token.</p>
    <h2>Run your own</h2>
    <p>AgentTake is open source (MIT) and one Docker container: on your own
    server with <code>docker compose up -d --build</code>, in Easypanel, or as a
    template in AgentHotel. Or ask your agent to install it.</p>
    <p><a class="button secondary" href="https://github.com/magnusfroste/agenttake#run-it">How to run it →</a></p>
    """
    description = (
        "Turn any AI agent into a video director for narrated browser tutorials "
        "and polished product demos."
    )
    structured_data = (
        '<script type="application/ld+json">'
        + json.dumps({
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": "AgentTake",
            "applicationCategory": [
                "DeveloperApplication",
                "MultimediaApplication",
            ],
            "operatingSystem": "Any",
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
            "description": description,
            "url": base_url.rstrip("/") + "/",
        })
        + "</script>"
    )
    return page_shell(
        "Autonomous product demos", content, description, "/", base_url,
        structured_data,
    )


def _storyboard_by_step(session: dict) -> dict[int, dict]:
    """Each step's part of the finished video — start, length, still — by
    step index, from the storyboard the last render wrote. Steps that are not
    in the video (offscreen, failed) have none."""
    video_path = session.get("video_path")
    if not video_path:
        return {}
    parts = read_storyboard(Path(video_path).parent)
    visible = [
        step for step in session.get("steps", [])
        if step.get("offset_seconds") is not None and not step.get("offscreen")
    ]
    by_step: dict[int, dict] = {}
    for part in parts:
        if part.get("kind") == "step" and part.get("step") is not None and part["step"] < len(visible):
            by_step[visible[part["step"]]["idx"]] = part
    return by_step


def watch_page(session_id: str, base_url: str = "/") -> str | None:
    """Render a dedicated theater and watch view for a single finished session."""
    session = store.get_session(session_id)
    if not session or session.get("status") != "finished":
        return None
    title = display_title_for(session)
    ensure_poster(session)
    poster = poster_url(session)
    duration = format_duration(session.get("duration_seconds"))
    finished_at = session.get("finished_at") or "Recently finished"
    steps = session.get("steps", [])
    in_video = _storyboard_by_step(session)

    step_items = []
    for step in steps:
        idx = step.get("idx", 0) + 1
        narration = str(step.get("narration_text") or "")
        action_type = str(step.get("action_type") or "step")
        target = str(step.get("target") or "")
        part = in_video.get(step.get("idx"))
        if step.get("offscreen") or (in_video and part is None):
            # Set-up done off camera (signing in) or a failed attempt: listed,
            # but quietly, since the viewer never saw it.
            step_items.append(
                f"""<li class="sb-row sb-hidden"><span class="muted">Step {idx}: {html.escape(action_type)} — not in the video</span></li>"""
            )
            continue
        # Outside the f-string: a backslash inside an f-string expression is a
        # SyntaxError before Python 3.12, and CI runs 3.10.
        narration_html = html.escape(narration) if narration else '<span class="muted">(No narration)</span>'
        if part:
            at = part["start"]
            clock = f"{int(at // 60)}:{at % 60:04.1f}"
            still = (
                f'<img class="sb-still" loading="lazy" alt="" src="/videos/{session_id}/storyboard/{html.escape(part["frame"])}">'
                if part.get("frame") else '<div class="sb-still"></div>'
            )
            seek = f' data-seek="{at:.2f}" title="Play from here"'
        else:
            # A video rendered before storyboards: the step's recording time.
            try:
                clock = f"{float(step.get('offset_seconds') or 0.0):.1f}s"
            except (TypeError, ValueError):
                clock = ""
            still, seek = "", ""
        step_items.append(
            f"""<li class="sb-row"{seek}>
                {still}
                <div class="sb-text">
                    <div class="sb-head">
                        <strong>Step {idx}: {html.escape(action_type)} {html.escape(target)}</strong>
                        <span class="muted">{clock}</span>
                    </div>
                    <p>{narration_html}</p>
                </div>
            </li>"""
        )
    steps_html = "".join(step_items) if step_items else '<li class="muted">No step breakdown recorded.</li>'

    content = f"""
    <section class="hero" style="padding-bottom: 24px; padding-top: 40px;">
      <div style="margin-bottom: 16px;">
        <a href="/theater" style="color:#8ea7ff; text-decoration:none;">← Back to Theater</a>
      </div>
      <div class="eyebrow">Product Walkthrough</div>
      <h1 style="font-size: clamp(2.2rem, 5vw, 3.8rem);">{html.escape(title)}</h1>
      <p class="muted">{html.escape(duration)} · {html.escape(finished_at)}</p>
    </section>
    
    {approval_banner(session_id, title, bool(session.get("approved_at")), store.replacement_of(session_id),
                     None if session.get("approved_at") else store.list_finished_sessions(approved=True))}
    <div style="background:#080b11; border:1px solid #2a354d; border-radius:14px; overflow:hidden; margin-bottom:32px;">
      <video controls autoplay preload="auto" poster="{html.escape(poster, quote=True)}" style="width:100%; max-height:75vh; display:block;" src="{video_url(session_id)}"></video>
    </div>

    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:16px; margin-bottom:32px;">
      <div style="display:flex; gap:12px;">
        <a class="button" href="{video_url(session_id)}" download>Download MP4</a>
        <button type="button" class="button secondary" data-share-path="/watch/{session_id}" data-share-title="{html.escape(title, quote=True)}">Share link</button>
        <a class="button secondary" href="/theater">All Videos</a>
        <button type="button" class="delete-button" data-delete-id="{session_id}" data-delete-title="{html.escape(title, quote=True)}">Delete video</button>
      </div>
    </div>

    <h2>Storyboard & Narration Script</h2>
    <style>
      .sb-row {{ display:flex; gap:14px; align-items:flex-start; margin-bottom:10px; padding:10px; background:#1b2130; border-radius:10px; }}
      .sb-row[data-seek] {{ cursor:pointer; }}
      .sb-row[data-seek]:hover {{ background:#222a3d; }}
      .sb-still {{ width:192px; aspect-ratio:16/9; flex-shrink:0; border-radius:6px; background:#0d111a; object-fit:cover; }}
      .sb-text {{ flex:1; min-width:0; }}
      .sb-head {{ display:flex; justify-content:space-between; gap:10px; margin-bottom:4px; }}
      .sb-head strong {{ color:#8ea7ff; overflow-wrap:anywhere; }}
      .sb-text p {{ margin:0; font-size:0.95rem; color:#dbe2ff; }}
      .sb-hidden {{ padding:6px 10px; background:transparent; font-size:0.85rem; }}
      @media (max-width: 640px) {{ .sb-row {{ flex-direction:column; }} .sb-still {{ width:100%; }} }}
    </style>
    <ol style="list-style:none; padding:0;">
      {steps_html}
    </ol>
    <script>
      document.addEventListener("click", (event) => {{
        const row = event.target.closest("[data-seek]");
        const video = document.querySelector("video");
        if (!row || !video) return;
        video.currentTime = parseFloat(row.dataset.seek);
        video.play();
        video.scrollIntoView({{ behavior: "smooth", block: "center" }});
      }});
    </script>
    {video_admin_script()}
    """
    description = (session.get("page_description") or "").strip() or f"Watch the narrated demo for {title}."
    return page_shell(
        title,
        content,
        description,
        f"/watch/{session_id}",
        base_url,
        og_image_path=poster,
        share_title=title if (session.get("page_title") or "").strip() else None,
        noindex=not session.get("approved_at"),
    )


def theater_page(base_url: str = "/") -> str:
    """Render the public showcase of the films a person has approved."""
    videos = store.list_finished_sessions(approved=True)
    cards = "".join(video_card(video) for video in videos)
    if not cards:
        cards = '<div class="placeholder" data-empty><p>No finished videos yet. Check back soon.</p></div>'
    content = f"""
    <section class="hero" style="padding-bottom: 28px;">
      <div class="eyebrow">Public showcase</div>
      <h1>Theater.</h1>
      <p class="lede">Watch the latest narrated product stories directed by
      agents with AgentTake.</p>
      <button id="manage-toggle" class="button secondary" type="button" style="margin-top:16px;">Manage videos</button>
    </section>
    <section id="pending-videos" hidden style="margin-bottom:28px;">
      <h2>Awaiting approval</h2>
      <p class="muted">Only people with the link can see these.</p>
      <div id="pending-list" class="theater-grid"></div>
    </section>
    <div id="theater-videos" class="theater-grid">
      {cards}
    </div>
    {video_refresh_script("theater-videos")}
    {video_admin_script()}
    """
    return page_shell(
        "Public video theater",
        content,
        "Watch narrated browser tutorials directed entirely by AI agents.",
        "/theater",
        base_url,
    )


def _issue_body(item: dict) -> str:
    detail = (item.get("detail") or "").strip() or "(no detail)"
    return (
        f"{detail}\n\n"
        f"Category: {item['category']} · Severity: {item['severity']}\n"
        "Filed by a directing agent through AgentTake's `submit_backlog`."
    )


def upstream_issue_url(item: dict) -> str:
    """A prefilled new-issue link for a backlog item: the instance owner reads
    it, then proposes it upstream with one click and no token. Nothing about
    the instance goes along, and the text is theirs to edit before sending —
    an agent's detail can quote their pages."""
    query = urllib.parse.urlencode(
        {"title": item["title"], "body": _issue_body(item), "labels": "from-take"}
    )
    return f"{UPSTREAM_URL}/issues/new?{query}"


async def file_upstream_issue(item: dict) -> tuple[str | None, str | None]:
    """Open the item as an upstream issue when REEL_GITHUB_TOKEN is set, so the
    maintainer's own instances need no click. Returns (issue_url, error): no
    token gives (None, None); a refusal leaves the item local with its
    propose link and says why. Never raises."""
    token = os.environ.get("REEL_GITHUB_TOKEN", "").strip()
    if not token:
        return None, None
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"https://api.github.com/repos/{UPSTREAM_REPO}/issues",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "agenttake",
                },
                json={"title": item["title"], "body": _issue_body(item), "labels": ["from-take"]},
            )
    except Exception as exc:  # noqa: BLE001 - the backlog entry must survive any failure here
        return None, f"GitHub unreachable: {type(exc).__name__}"
    if response.status_code != 201:
        return None, f"GitHub answered {response.status_code}"
    url = str(response.json().get("html_url") or "")
    return (url or None), (None if url else "GitHub returned no issue URL")


def backlog_item(item: dict) -> str:
    title = html.escape(item["title"])
    detail = html.escape(item["detail"])
    category = html.escape(item["category"])
    severity = html.escape(item["severity"])
    status_key = (
        item["status"]
        if item["status"] in store.BACKLOG_STATUSES
        else "open"
    )
    status = html.escape(status_key)
    created_at = html.escape(item["created_at"])
    note = html.escape(item.get("note") or "")
    updated_at = html.escape(item.get("updated_at") or created_at)
    muted = " backlog-item-muted" if status_key in {"shipped", "wont_fix"} else ""
    if item.get("issue_url"):
        upstream = (f'<p><a href="{html.escape(item["issue_url"], quote=True)}" rel="noopener">'
                    'Filed upstream ↗</a></p>')
    else:
        upstream = (f'<p><a class="button secondary" href="{html.escape(upstream_issue_url(item), quote=True)}" '
                    'rel="noopener">Propose upstream →</a></p>')
    return f"""
    <article class="backlog-item card{muted}" data-backlog-id="{html.escape(item["id"], quote=True)}">
      <h3>{title}</h3>
      <div class="badges">
        <span class="badge">{category}</span>
        <span class="badge">{severity} severity</span>
        <span class="badge status-badge status-{status}">{status}</span>
      </div>
      <p>{detail or '<span class="muted">No additional detail.</span>'}</p>
      {f'<p class="muted">Note: {note}</p>' if note else ''}
      {upstream}
      <p class="muted">Updated {updated_at}</p>
    </article>"""


def backlog_status_summary(items: list[dict]) -> str:
    counts = {status: 0 for status in store.BACKLOG_STATUSES}
    for item in items:
        if item["status"] in counts:
            counts[item["status"]] += 1
    return "".join(
        f'<span class="badge status-badge status-{status}">'
        f'{status.replace("_", " ")}: {counts[status]}</span>'
        for status in store.BACKLOG_STATUSES
    )


def backlog_page(base_url: str = "/") -> str:
    """Render the public agent-improvement roadmap."""
    items = store.list_backlog()
    cards = "".join(backlog_item(item) for item in items)
    if not cards:
        cards = '<div class="placeholder"><p>No backlog items yet. Agents can submit the next improvement through MCP.</p></div>'
    content = f"""
    <section class="hero" style="padding-bottom: 28px;">
      <div class="eyebrow">This instance's backlog</div>
      <h1>Agent backlog.</h1>
    <p class="lede">What agents asked for while directing on this instance.
      Read an item, then propose it to the AgentTake project with one click;
      the roadmap every instance shares is
      <a href="{UPSTREAM_URL}/issues" rel="noopener">its issues on GitHub</a>.</p>
    <div class="status-summary">{backlog_status_summary(items)}</div>
    </section>
    <div class="theater-grid">
      {cards}
    </div>
    """
    return page_shell(
        "Agent backlog",
        content,
        "Improvements directing agents asked for on this instance, each one a click from the AgentTake project's issues.",
        "/backlog",
        base_url,
    )


def bug_report_page(base_url: str = "/") -> str:
    """Render the public bug-report roadmap."""
    items = store.list_backlog(category="bug")
    cards = "".join(backlog_item(item) for item in items)
    if not cards:
        cards = '<div class="placeholder"><p>No bug reports yet. Agents can submit one through MCP.</p></div>'
    content = f"""
    <section class="hero" style="padding-bottom: 28px;">
      <div class="eyebrow">This instance's bug reports</div>
      <h1>Bug reports.</h1>
    <p class="lede">Problems agents hit while recording on this instance.
      Read one, then propose it to the AgentTake project with one click; known
      bugs across instances are
      <a href="{UPSTREAM_URL}/issues" rel="noopener">its issues on GitHub</a>.</p>
    <div class="status-summary">{backlog_status_summary(items)}</div>
    </section>
    <div class="theater-grid">
      {cards}
    </div>
    """
    return page_shell(
        "Public bug reports",
        content,
        "Track known AgentTake bugs found while directing real product stories.",
        "/bug_report",
        base_url,
    )


def _resolve_output_size(
    requested: str | None,
    capture_width: int,
    capture_height: int,
) -> tuple[int, int] | None:
    value = requested or os.environ.get("REEL_OUTPUT_SIZE")
    if not value:
        return None
    try:
        width_text, height_text = value.lower().replace(" ", "").split("x", 1)
        width, height = int(width_text), int(height_text)
    except (TypeError, ValueError):
        raise ValueError("output_size must use WIDTHxHEIGHT, for example 1280x720")
    if width <= 0 or height <= 0:
        raise ValueError("output_size dimensions must be positive")
    if width > capture_width or height > capture_height:
        # Larger than the page: captured at that scale (camera.capture_scale),
        # same aspect, at most twice the page.
        scale = width / capture_width
        if abs(height / capture_height - scale) > 1e-6 or scale > MAX_OUTPUT_SCALE:
            raise ValueError(
                "output_size larger than the page must keep its aspect and be at most twice it "
                "(e.g. a 720x900 page with output_size 1080x1350)"
            )
        if width % 2 or height % 2:
            raise ValueError("output_size dimensions must be even")
    return width, height


def step_hold_seconds(step: dict, narration_duration: float) -> float:
    """How long a step holds in the video: the longer of its narration and
    its caption or annotation, as when it was recorded.

    rerender used the narration alone, so every caption held longer than its
    line was cut back to the line: a 73.8 s take came back at 67.2 s with the
    holds gone (2026-10-09). The caption's own length is stored with the step
    now; a step recorded before that has none, and keeps the old behaviour.
    """
    if step.get("action_type") == "wait" and float(step.get("speed") or 1.0) > 1.0:
        # A time-lapse wait's ms is the time it covers, shown sped up, not a
        # hold: a 10 s wait at 10x held 10 s (Hermes Fortnox take 1, 2026-12-12).
        return narration_duration
    return max(narration_duration, float(step.get("annotation_seconds") or 0.0))


SubtitleStyle = Literal["soft", "box", "solid"]
GraphicsStyle = Literal["label", "ink", "paper", "bare"]
GRAPHICS_STYLE_HELP = (
    "The look of this film's callouts and lower thirds (a storyboard system beat's callout and caption): "
    + "; ".join(f"{name}: {what}" for name, what in GRAPHIC_STYLES.items())
    + ". Left out, the house's own (the signature's graphics). Pick by the pages the film shows and the "
    "tone of the assignment."
)
SUBTITLE_STYLE_HELP = (
    "The box behind the subtitles: soft (default, about 40% black), box (about 75% black) "
    "or solid (opaque black). On light, busy pages white text over soft is hard to read: "
    "use box or solid there."
)


def _title_background(value: str) -> str:
    value = (value or "").strip()
    if value.lower() in {"solid", "auto"}:
        return value.lower()
    if value.startswith("https://") and len(value) <= 2000:
        return value
    return "auto"


def _render_config(
    title: str,
    subtitle: str,
    accent: str,
    cta_url: str,
    cta_text: str,
    music: str,
    transitions: str = "smooth",
    title_background: str = "auto",
    closing_qr: bool = True,
    title_at: str = "over",
    signed: bool = True,
) -> RenderConfig:
    normalized_accent = accent.strip()
    if not re.fullmatch(r"#?[0-9a-fA-F]{6}", normalized_accent):
        # Not given, or not a colour: the house's accent, from the signature.
        normalized_accent = signature.current().accent
    elif not normalized_accent.startswith("#"):
        normalized_accent = f"#{normalized_accent}"
    normalized_music = music_library.normalize(music)
    return RenderConfig(
        title=title.strip(),
        subtitle=subtitle.strip(),
        accent=normalized_accent,
        cta_url=cta_url.strip(),
        cta_text=cta_text.strip() or "Learn more",
        music=normalized_music,
        transitions="cuts" if transitions.strip().lower() == "cuts" else "smooth",
        title_background=_title_background(title_background),
        closing_qr=bool(closing_qr),
        title_at="card" if (title_at or "").strip().lower() == "card" else "over",
        signed=bool(signed),
    )


def docs_page(base_url: str = "/") -> str:
    """Render the detailed MCP and API reference."""
    endpoint = html.escape(mcp_endpoint())
    content = f"""
    <section class="hero" style="padding-bottom: 28px;">
      <div class="eyebrow">MCP API reference</div>
      <h1>Storyboard your product demo.</h1>
      <p class="lede">An agent like Claude loops through observe → act, adding
      narration to each step, until the story is complete.</p>
    </section>
    <p class="endpoint">MCP endpoint: <code>{endpoint}</code></p>
    <h2>Tools</h2>
    <div class="tool card"><h3><code>start_session(start_url, width, height, voice, provider?, output_size?, title?, subtitle?, accent?, cta_url?, cta_text?, music?, beats?)</code></h3>
      <p>Launch headed Chromium and begin recording.</p>
      <p><strong>Returns:</strong> <code>{{"session_id"}}</code>. Width defaults to
      1920, height to 1080, and voice to <code>en-US-JennyNeural</code>. The
      optional <code>output_size</code> (for example <code>1280x720</code>)
      downscales only the final MP4; capture stays at the requested viewport
      size. <code>REEL_OUTPUT_SIZE</code> provides the same default. TTS
      defaults to the free <code>edge</code> provider. Set provider to
      <code>elevenlabs</code> for premium voices; this requires
      <code>ELEVENLABS_API_KEY</code>. Optional title/subtitle and
      <code>cta_url</code>/<code>cta_text</code> add server-rendered three-second
      intro/outro cards; <code>accent</code> controls their hex background.
      Set <code>music</code> to a mood or a track id from <code>list_music</code>
      for music under the film, down under every line; it defaults to
      <code>none</code>.</p>
      <p><code>beats</code> is the script, in order:
      <code>[{{"line": "&lt;the exact narration&gt;", "label": "&lt;a short name&gt;"}}]</code>,
      one entry per narrated line. <code>review_session</code> and
      <code>finish</code> check every planned line was recorded, in order, and
      <code>get_status</code> lists the beats still to come.</p></div>
    <div class="tool card"><h3><code>observe(session_id)</code></h3>
      <p>Capture the current screen and discover interactive elements.</p>
      <p><strong>Returns:</strong> <code>{{"screenshot_path", "url", "title",
      "page_text", "elements":[], "refs_stale": false}}</code> plus a viewable image.
      Each element includes a stable <code>ref</code>, role, text, and bounding box.</p></div>
    <div class="tool card"><h3><code>act(session_id, action, narration?)</code></h3>
      <p>Perform one browser action. Add optional narration to hold the moment
      on screen while its voice clip is scheduled.</p>
      <p><strong>Returns:</strong> <code>{{"ok", "offset_seconds", "url",
      "title", "changed", "narration_duration", "padding_applied",
      "refs_stale"}}</code> plus a viewable image. In-flow failures return
      <code>{{"ok": false, "error": {{"type", "message"}}}}</code> and a
      current image when possible. Re-observe when <code>refs_stale</code> is true.</p>
      <p><strong>Actions:</strong>
      <code>goto{{url}}</code>, <code>click{{ref}}</code> or <code>click{{text}}</code>,
      <code>click_and_wait{{ref,target_text?,wait_for_url?,wait_for_text?,settle_ms?}}</code>,
      <code>type{{ref,text}}</code>, <code>select_option{{ref,text}}</code>,
      <code>press_key{{ref?,text}}</code>, <code>set_zoom{{text}}</code>,
      <code>annotate{{ref,text,style,ms,dim}}</code>,
      <code>scroll{{dy,ms?,ref?}}</code>,
      <code>scroll_to_text{{text}}</code>,
      <code>hover{{ref}}</code>, <code>highlight{{ref}}</code>,
      <code>card{{text,background?}}</code> (a full-screen text card cut into
      the film mid-way, its narration spoken over it; background
      <code>brand</code>, <code>blur</code> or a hex colour), and
      <code>wait{{ms}}</code>. Refs come from <code>observe</code>. Narration
      defaults to <code>after_settle</code>; use <code>before_action</code> only
      for deliberate pre-action narration. An annotation follows its target
      through scroll, resize, and layout changes and remains visible for the
      longer of its own duration and the narration duration. Use
      <code>target_text</code> when a parent navigation label and its child
      module have similar names. A <code>click</code> with <code>text</code> and no
      ref clicks the visible element showing that text; a <code>press_key</code>
      with no ref sends the key to the page. A <code>scroll</code> answers with
      <code>scrolled: {{"pixels", "requested", "element"}}</code> — what actually
      moved — and a warning when nothing did. <code>wait_timeout_ms</code> is up
      to 60000, or 600000 on an <code>offscreen</code> step.</p></div>
    <div class="tool card"><h3><code>assert_visible(session_id, text)</code></h3>
      <p>Check whether visible text is present without recording a storyboard
      step or changing the rendered video.</p>
      <p><strong>Returns:</strong> <code>{{"visible", "box", "in_viewport"}}</code>.
      A missing text match returns <code>visible: false</code>, not an error.</p></div>
    <div class="tool card"><h3><code>get_status(session_id)</code></h3>
      <p>Returns elapsed seconds, recorded step count, total narrated seconds,
      and estimated final video length.</p></div>
    <div class="tool card"><h3><code>list_sessions(limit=20)</code></h3>
      <p>Lists recent sessions from durable SQLite metadata, including status,
      step count, duration, and video URL.</p></div>
    <div class="tool card"><h3><code>get_session(session_id)</code></h3>
      <p>Returns the stored session row and ordered storyboard steps. Finished
      metadata remains available after a server restart; abandoned active
      sessions are reported as stale and are not resumed. The response also
      includes director storyboard shots.</p></div>
    <div class="tool card"><h3><code>begin_shot(session_id, shot_id, intent, framing, zoom?, focus_ref?, focus_text?)</code></h3>
      <p>Declare the director's intent before recording a scene, and move the
      camera: <code>wide</code> shows the whole page, <code>medium</code> pushes in
      to 1.5x and <code>close</code> to 2x on <code>focus_ref</code> or
      <code>focus_text</code>; an explicit zoom is between <code>1</code> and
      <code>2.5</code>. The move eases in over a second from the shot's first
      step.</p></div>
    <div class="tool card"><h3><code>verify_shot(session_id, shot_id, verified, verification_note?)</code></h3>
      <p>Record whether the intended focus was visible, readable, and aligned
      with the narration. Failed shots become <code>needs_review</code>.</p></div>
    <p class="muted">If a session has storyboard shots, <code>finish</code> refuses
    to publish while any shot is still <code>planned</code> or
    <code>needs_review</code>.</p>
    <div class="tool card"><h3><code>review_session(session_id)</code></h3>
      <p>Analyze storyboard steps and session metadata for security issues
      (accidental tokens, credentials, and URL secrets), focus/narration alignment,
      and ending quality before finishing or publishing.</p>
      <p>With <code>beats</code> planned at <code>start_session</code>, every
      planned line must be recorded, in order: a missing or out-of-order beat is
      a high-severity finding (<code>beat_missing</code>,
      <code>beat_out_of_order</code>). After <code>finish</code>, the frame under
      each narrated line is measured for detail, so a page that had not loaded is
      flagged (<code>blank_frame</code>), and a menu, listbox or popover opened by
      one step and still open under a later line is <code>overlay_left_open</code>.
      None of these can be <code>excellent</code>.</p></div>
    <div class="tool card"><h3><code>contact_sheet(session_id, every_seconds=2)</code></h3>
      <p>The finished video as one picture: a frame every few seconds, six to a
      row, each stamped with its time — the whole film at a glance.</p>
      <p><strong>Returns:</strong> <code>{{"ok": true, "url": "...", "every_seconds", "tiles", "rows"}}</code></p></div>
    <div class="tool card"><h3><code>set_watch_page(session_id, title?, description?, poster_at_seconds?)</code></h3>
      <p>Set what a finished video's public watch page and its link previews on
      LinkedIn, X or Slack show: the title, a description, and the moment of the
      film the 1200x630 preview image is taken from. Nothing is re-rendered.</p>
      <p><strong>Returns:</strong> <code>{{"ok": true, "watch_url": "...", "poster_url": "..."}}</code></p></div>
    <div class="tool card"><h3><code>audition_voice(text, voices, provider?)</code></h3>
      <p>Up to four voices read the same line, with their settings, language and
      model, and the reply is a page to send a person: one player per voice and
      the voice string to pass to <code>start_session</code>. Nothing is
      recorded.</p></div>
    <div class="tool card"><h3><code>probe(url, presses?, read?, stills?)</code></h3>
      <p>Scouts a page before a film, with no session or plan: opens it, does the
      presses (a button's text, a point, a drag) and answers with a still gridded
      in screen fractions and each press ringed, every visible button and canvas
      with its x, y, the values of JavaScript expressions (a game's state), the
      page's globals and its text. For a canvas game, where nothing has a name.</p></div>
    <div class="tool card"><h3><code>rehearse_beats(plan_id, beats, send_live?)</code></h3>
      <p>Tries beats in a real browser without recording, also behind a
      sign-in: ok or why not, the seconds it took, what the page showed, what
      the frame cuts, and a still. A live answer's prompt is not sent unless
      <code>send_live</code> is true.</p></div>
    <div class="tool card"><h3><code>reshoot_beat(session_id, beat)</code></h3>
      <p>Shoots one beat of a finished film again and cuts the film with it.
      The other beats stay as they are, and a failed beat leaves the film as
      it was.</p></div>
    <div class="tool card"><h3><code>edit_cards(session_id, card?, text?, background?, title?, subtitle?, cta_text?, cta_url?)</code></h3>
      <p>Lists or changes a finished video's mid-film cards, title and closing
      card. A change is also kept for a fresh take; <code>rerender</code> cuts
      it in.</p></div>
    <div class="tool card"><h3><code>update_step_narration(session_id, index, narration, voice?)</code></h3>
      <p>Replace the narration text (and optionally the voice) for one step
      in a finished session. The recorded browser video is not changed.</p>
      <p><strong>Returns:</strong> <code>{{"ok": true, "step": {{...}}}}</code>,
      or a structured error for an unknown session, unfinished session, or
      invalid step index.</p></div>
    <div class="tool card"><h3><code>rerender(session_id)</code></h3>
      <p>Re-synthesizes every current step narration at its recorded offset
      and replaces the audio on the existing video. The browser is not
      re-recorded and the video URL stays the same.</p>
      <p><strong>Returns:</strong> <code>{{"ok", "duration", "video_url",
      "warnings":[]}}</code>. Warnings identify steps whose narration is
      longer than the available gap; the last frame is held if audio extends
      past the original video.</p></div>
    <div class="tool card"><h3><code>submit_backlog(title, detail?, category?, severity?, session_id?)</code></h3>
      <p>Submit a tool-improvement request when the agent hits friction.
      Categories are <code>feature</code>, <code>bug</code>,
      <code>friction</code> or <code>signature</code> (the look or the voice
      of the house style); severities are <code>low</code>,
      <code>normal</code>, or <code>high</code>. Requests are stored in this
      instance's backlog, where each has a one-click link to propose it to the
      AgentTake project (<code>propose_url</code> in the result); with
      <code>REEL_GITHUB_TOKEN</code> set it is filed as an issue upstream right
      away and the result carries <code>issue_url</code>.</p></div>
    <div class="tool card"><h3><code>get_signature()</code></h3>
      <p>This instance's <strong>signature</strong>: the house style every
      film it makes carries — accent, ink and paper colours, the display, text
      and mono faces, the closing card's sign-off line and AI label, the house
      voice, and the rules narration is written by — with its version and
      changelog. The director never picks a look; <code>director_guide</code>
      ends with the signature, and a film records the version it was shot
      with. Set it as a file (<code>REEL_SIGNATURE</code>, or
      <code>signature.json</code> under <code>REEL_OUTPUT_DIR</code>) or with
      <code>set_signature</code>.</p></div>
    <div class="tool card"><h3><code>set_signature(document, note?)</code></h3>
      <p>Replace the signature. The version goes up by one and the note joins
      the changelog. A colour or font that does not parse keeps its default
      and is named under <code>problems</code>. The owner's tool; an agent
      that finds friction with the look files
      <code>submit_backlog(category="signature")</code>.</p></div>
    <div class="tool card"><h3><code>list_backlog(limit=50, status?)</code></h3>
      <p>List recent agent backlog requests, optionally filtered by status.
      This instance's backlog is at <a href="/backlog">/backlog</a> with a
      JSON feed at <code>/api/backlog</code>; the shared roadmap is
      <a href="{UPSTREAM_URL}/issues">the project's issues</a>.</p></div>
    <div class="tool card"><h3><code>update_backlog(id, status, note?)</code></h3>
      <p>Move a backlog item through <code>open</code>, <code>planned</code>,
      <code>in_progress</code>, <code>shipped</code>, or
      <code>wont_fix</code>, optionally recording resolution context. Unknown
      statuses normalize to <code>open</code>; unknown IDs return a structured
      error.</p></div>
    <p>Bug-category requests are also collected at the public
    <a href="/bug_report">/bug_report</a> page and
    <code>/api/bug_reports</code> feed.</p>
    <div class="tool card"><h3><code>finish(session_id)</code></h3>
      <p>Stop recording, mix narration, and render the final MP4.</p>
      <p><strong>Returns:</strong> <code>{{"ok", "status": "done", "video_path", "video_url", "review"}}</code>.
      The URL is present when <code>REEL_PUBLIC_BASE_URL</code> is configured.
      A render still running after about a minute answers
      <code>{{"status": "rendering", "job_id"}}</code> instead; calling finish
      again joins the same job.</p></div>
    <div class="tool card"><h3><code>finish_status(job_id)</code></h3>
      <p>Follow a finish that answered with a job id: <code>rendering</code>
      (with its stage, seconds so far and parts rendered), <code>done</code>
      (with the video URL and the review, as finish gives them) or
      <code>failed</code> (with the error).</p></div>
    <div class="tool card"><h3><code>edit_step(session_id, index, hidden?, hold_seconds?, speed?, position?)</code></h3>
      <p>Change one beat of a finished video, then <code>rerender</code>:
      leave it out, hold it longer, play it as a time-lapse, or give it another
      <code>position</code> in the video (0 is first). A beat recorded again at the
      end of a session plays where it belongs, with its camera moves and its
      glide; the answer lists the whole play order.</p></div>
    <div class="tool card"><h3><code>prune(max_clips?, keep_raw_clips?)</code></h3>
      <p>Run best-effort storage cleanup. <code>max_clips</code> keeps the
      newest finished sessions and removes older session directories and
      metadata. <code>keep_raw_clips</code> keeps <code>screen.mp4</code> only
      for the newest sessions; final public videos remain available after raw
      recordings are removed. Omitted values use
      <code>REEL_MAX_CLIPS</code> (default 50) and
      <code>REEL_KEEP_RAW_CLIPS</code> (default 0, keep all retained raw
      recordings).</p>
      <p><code>REEL_MAX_CLIPS</code> defaults to <code>50</code>; set it to
      <code>0</code> to disable pruning. <code>REEL_KEEP_RAW_CLIPS</code> defaults to <code>0</code>, retaining raw recordings for every retained
      session. Removing raw recordings preserves the public video but makes
      rerender unavailable.</p>
    </div>
    <div class="tool card"><h3><code>delete_session(session_id, confirm, force)</code></h3>
      <p>Delete one finished session, including its public MP4, raw recording,
      screenshots, narration clips, storyboard metadata, and theater entry.
      This requires <code>confirm=true</code>. Active sessions are protected
      unless <code>force=true</code> is passed, which aborts any live runtime
      and removes stale sessions orphaned by a restart.</p>
      <p><strong>HTTP:</strong> <code>DELETE /api/videos/{{session_id}}?confirm=true</code>
      performs the same deletion with the same bearer token and returns
      <code>{{"deleted": true, "session_id": ...}}</code>. The theater's
      <em>Manage videos</em> mode uses this endpoint.</p>
    </div>
    <div class="tool card"><h3><code>act_batch(session_id, steps)</code></h3>
      <p>Run up to 20 actions in one call. Each step is
      <code>{{"action": ..., "narration": ...}}</code> with the same contract as
      <code>act</code>. Steps execute in order and stop at the first failure,
      returning one result per executed step plus the final screenshot.</p>
    </div>
    <h2>The storyboard workflow</h2>
    <p>Give the agent a product story, then let it loop: call
    <code>observe</code>, choose one useful next step, call <code>act</code>
    with a concise narration, and repeat. Use the returned refs to target
    controls precisely. When the story lands, call <code>finish</code> to get
    the MP4 and its download URL.</p>
    <p>To refine a finished story cheaply, call
    <code>update_step_narration</code> for one or more steps, then call
    <code>rerender</code>. This rebuilds only the narration track while
    preserving the recorded browser timeline.</p>
    <h2>Auth and video delivery</h2>
    <p>MCP requests use
    <code>Authorization: Bearer &lt;REEL_API_TOKEN&gt;</code>. The token is
    configured with the server's <code>REEL_API_TOKEN</code> environment
    variable. Finished videos are public by default: browse
    <a href="/theater">/theater</a>, query <code>/api/videos</code>, or play
    the relative <code>video_url</code> directly without a token.</p>
    <p><a href="/">← Back to the AgentTake overview</a></p>
    """
    content += '<p class="muted">Agent brief: <a href="/llms.txt">/llms.txt</a></p>'
    return page_shell(
        "MCP and API docs",
        content,
        "Learn how AI agents use AgentTake to direct narrated browser tutorials.",
        "/docs",
        base_url,
    )


@mcp.custom_route("/", methods=["GET"], include_in_schema=False)
async def home(request: Request) -> Response:
    """Serve the public marketing landing page."""
    base = str(request.base_url).rstrip("/")
    return HTMLResponse(landing_page(base))


@mcp.custom_route("/docs", methods=["GET"], include_in_schema=False)
async def docs(request: Request) -> Response:
    """Serve the public MCP and API documentation."""
    base = str(request.base_url).rstrip("/")
    return HTMLResponse(docs_page(base))


@mcp.custom_route("/favicon.svg", methods=["GET"], include_in_schema=False)
async def favicon_svg(request: Request) -> Response:
    """Serve the inline brand favicon."""
    return Response(FAVICON_SVG, media_type="image/svg+xml")


@mcp.custom_route("/favicon.png", methods=["GET"], include_in_schema=False)
async def favicon_png(request: Request) -> Response:
    """Serve the cached raster favicon."""
    return FileResponse(favicon_png_path(), media_type="image/png")


@mcp.custom_route("/og.png", methods=["GET"], include_in_schema=False)
async def og_image(request: Request) -> Response:
    """Serve the cached social-share image."""
    return FileResponse(og_image_path(), media_type="image/png")


@mcp.custom_route("/robots.txt", methods=["GET"], include_in_schema=False)
async def robots(request: Request) -> Response:
    """Serve crawler guidance with a domain-local sitemap and agent brief."""
    base = str(request.base_url).rstrip("/")
    return Response(build_robots(base), media_type="text/plain")


@mcp.custom_route("/sitemap.xml", methods=["GET"], include_in_schema=False)
async def sitemap(request: Request) -> Response:
    """Serve the public static-page sitemap."""
    base = str(request.base_url).rstrip("/")
    return Response(build_sitemap(base), media_type="application/xml")


@mcp.custom_route("/llms.txt", methods=["GET"], include_in_schema=False)
async def llms(request: Request) -> Response:
    """Serve the concise agent-facing service brief."""
    base = str(request.base_url).rstrip("/")
    return Response(build_llms_txt(base), media_type="text/plain")


@mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
async def health(request: Request) -> Response:
    """Return a lightweight service health response."""
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/theater", methods=["GET"], include_in_schema=False)
async def theater(request: Request) -> Response:
    """Serve the public finished-video showcase."""
    base = str(request.base_url).rstrip("/")
    return HTMLResponse(theater_page(base))


@mcp.custom_route("/watch/{session_id}", methods=["GET"], include_in_schema=False)
async def watch(request: Request) -> Response:
    """Serve the dedicated theater watch page for a specific video."""
    session_id = request.path_params["session_id"]
    if not re.fullmatch(r"[0-9a-f]+", session_id):
        return HTMLResponse("<h1>Video not found</h1>", status_code=404)
    # A film published in this one's place: the link already posted leads
    # there. ?stay=1 shows this one, for the person who replaced it.
    replacement = store.replacement_of(session_id)
    if replacement and not request.query_params.get("stay"):
        return RedirectResponse(f"/watch/{replacement}", status_code=302)
    base = str(request.base_url).rstrip("/")
    html_content = watch_page(session_id, base)
    if not html_content:
        return HTMLResponse("<h1>Video not found or still processing</h1>", status_code=404)
    return HTMLResponse(html_content)


@mcp.custom_route("/api/videos", methods=["GET"], include_in_schema=False)
async def videos_api(request: Request) -> Response:
    """Return finished videos for public theater refreshes."""
    return JSONResponse(
        [
            {
                "id": video["id"],
                "start_url": sanitize_public_url(video["start_url"]),
                "title": display_title_for(video),
                "duration_seconds": video["duration_seconds"],
                "finished_at": video["finished_at"],
                "video_url": video_url(video["id"]),
            }
            for video in store.list_finished_sessions(approved=True)
        ]
    )


@mcp.custom_route("/api/videos/pending", methods=["GET"], include_in_schema=False)
async def videos_pending_api(request: Request) -> Response:
    """Finished films no person has approved yet. Needs the bearer token."""
    return JSONResponse(
        [
            {
                "id": video["id"],
                "title": display_title_for(video),
                "duration_seconds": video["duration_seconds"],
                "finished_at": video["finished_at"],
            }
            for video in store.list_finished_sessions(approved=False)
        ]
    )


@mcp.custom_route("/api/videos/{session_id}/approve", methods=["POST"], include_in_schema=False)
async def api_approve_video(request: Request) -> Response:
    """A person approves a film, or withdraws it with revoke=true.

    Protected by the bearer token, and on purpose not an MCP tool: the agent
    that made a film does not approve it.
    """
    session_id = request.path_params["session_id"]
    if not re.fullmatch(r"[0-9a-f]+", session_id):
        return JSONResponse({"approved": False, "reason": "not_found"}, status_code=404)
    approve = request.query_params.get("revoke", "").strip().lower() not in {"1", "true", "yes"}
    # replaces=<an older film's id>: that film is withdrawn and its link
    # leads to this one, so a post that shared it shows the new take.
    replaces = request.query_params.get("replaces", "").strip() or None
    if replaces is not None:
        older = store.get_session(replaces) if re.fullmatch(r"[0-9a-f]+", replaces) else None
        if not approve or replaces == session_id or not older or older.get("status") != "finished":
            return JSONResponse({"approved": False, "reason": "invalid_replaces",
                                 "message": "replaces names another finished film, and only on an approval"},
                                status_code=400)
    if not store.set_approved(session_id, approve, replaces):
        return JSONResponse({"approved": False, "reason": "not_found"}, status_code=404)
    return JSONResponse({"approved": approve, "session_id": session_id,
                         **({"replaces": replaces} if replaces else {})})


@mcp.custom_route("/backlog", methods=["GET"], include_in_schema=False)
async def backlog(request: Request) -> Response:
    """Serve the public agent-improvement roadmap."""
    base = str(request.base_url).rstrip("/")
    return HTMLResponse(backlog_page(base))


@mcp.custom_route("/api/backlog", methods=["GET"], include_in_schema=False)
async def backlog_api(request: Request) -> Response:
    """Return public backlog items as JSON."""
    return JSONResponse(store.list_backlog())


@mcp.custom_route("/bug_report", methods=["GET"], include_in_schema=False)
async def bug_report(request: Request) -> Response:
    """Serve the public bug-report roadmap."""
    base = str(request.base_url).rstrip("/")
    return HTMLResponse(bug_report_page(base))


@mcp.custom_route("/api/bug_reports", methods=["GET"], include_in_schema=False)
async def bug_reports_api(request: Request) -> Response:
    """Return public bug-category backlog items as JSON."""
    return JSONResponse(store.list_backlog(category="bug"))


# Sessions nobody is directing any more.
#
# A session records from start_session until finish. An agent that gave up on
# a take and started another left the first one recording — browser, X display
# and a 1080p encoder each — and on 2026-10-07 five of them ran at once on one
# CPU core, which is why every observe took tens of seconds. A session with no
# tool call for REEL_IDLE_TIMEOUT_SECONDS (default 900, 0 disables) is aborted:
# recording stops, its media stays on disk, and it is marked as ended without a
# video. Checked once a minute.
def idle_timeout_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("REEL_IDLE_TIMEOUT_SECONDS", "900")))
    except ValueError:
        return 900.0


def idle_session_ids(live: dict, now: float, timeout: float) -> list[str]:
    """Ids of live sessions untouched for longer than timeout (0 = never)."""
    if timeout <= 0:
        return []
    return [
        session_id for session_id, session in live.items()
        if now - (getattr(session, "last_activity", 0.0) or getattr(session, "t0", now)) > timeout
    ]


async def reap_idle_sessions(now: float | None = None) -> list[str]:
    reaped = []
    for session_id in idle_session_ids(sessions, time.monotonic() if now is None else now, idle_timeout_seconds()):
        if _finishing(session_id) or _shooting(session_id):
            continue  # rendering or shooting: no tool call is expected
        session = sessions.pop(session_id, None)
        if session is None:
            continue
        try:
            await session.abort()
        except Exception:
            pass
        store.mark_session_error(session_id)
        kept = _has_a_line(session_id) and _keep_for_rerender(session_id, session)
        reaped.append(session_id)
        print(f"[agenttake] stopped idle session {session_id}: no tool call for {idle_timeout_seconds():.0f}s"
              + ("; its recording is kept: edit the steps and rerender to cut it" if kept else ""), flush=True)
    return reaped


def _has_a_line(session_id: str) -> bool:
    """Whether a session recorded at least one narrated step: a take worth
    keeping, not one that was started and left. Hermes Fortnox take 3 sat
    idle after its agent finished (the director's waiter never fired) and
    was reaped with its whole booking recorded; it could only be cut after
    marking it by hand (2026-12-15). A reaped take with a line is now kept
    like a failed render, so edit_step, update_step_narration, edit_cards
    and rerender reach it."""
    stored = store.get_session(session_id) or {}
    return any((step.get("narration_text") or "").strip() for step in stored.get("steps") or [])


_reaper_task: asyncio.Task | None = None


def ensure_idle_reaper() -> None:
    """Start the once-a-minute idle check, the first time a session starts."""
    global _reaper_task
    if _reaper_task is not None and not _reaper_task.done():
        return

    async def loop() -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await reap_idle_sessions()
            except Exception as exc:  # never let the reaper die
                print(f"[agenttake] idle check failed: {exc}", flush=True)

    _reaper_task = asyncio.create_task(loop())


def _touch(session_id: str) -> None:
    session = sessions.get(session_id)
    if session is not None and hasattr(session, "touch"):
        session.touch()


DIRECTOR_PROMPT = """You are directing a narrated screen recording with AgentTake.
The screen records from start_session until finish, so plan first and record once.

A documentary-style film — a source on screen, a quote marked, text cards, a
product tour, a sign-in, live proof, a call to action — is best written as a
storyboard: director_guide has the shot menu and a 60-second template;
plan_storyboard checks the beats, shoot_storyboard records them with tested
recipes. What follows is the hand-directed way, act by act.

1. Before start_session: find your way around the site with your own browser
   tools, and write the script: the beats, and one or two sentences of narration
   per beat. Note what you need on the way: sign-in, cookie banner, inputs.
   Hand the script over as start_session(beats=[{"line": <the exact narration>,
   "label": <a short name>}, ...]), one entry per narrated line, in order. The
   review holds the take against it: a planned line not recorded, or recorded
   out of order, is a high-severity finding, and get_status lists the beats
   still to come. Speak each line exactly as planned.
2. One session at a time. Every session you start ends with finish, even a
   failed probe; discard probes with delete_session(confirm=True, force=True).
3. """ + ACTION_CONTRACT + """
4. Use act_batch for each beat (up to 20 steps): one round trip, not one per click.
   An action that starts something slow (a model answering, a build) gets
   wait_for_text with wait_timeout_ms up to 60000; if it still times out, the
   click already happened — wait for the result, do not press it again. An
   answer that takes minutes (a live agent at work) is waited for offscreen:
   with offscreen=true, wait_timeout_ms goes up to 600000.
   A scroll reports scrolled: the pixels that actually moved and which element
   moved. 0 means nothing moved — never narrate or report a glide that did not
   happen; pass ref to pick the list, or scroll the page first.
5. observe once per page and reuse its refs; observe(detail="refs") when you only
   need refs. Observe again after the URL changes or an action reports stale_refs.
   Something with no ref (a dashboard card) is clicked by its text: {"type":
   "click", "text": "Nordbrygg weekly report"}. A key for the page (Escape to
   close a menu) is press_key with text and no ref.
6. Narrate every step a viewer sees. Steps without narration are silent. Where the
   video will autoplay muted (LinkedIn, X), also put the key line on screen with a
   caption step. A caption with sticky=true stays until the next caption or page:
   use it for a beat that outlasts its line, such as waiting for an answer. A step
   that is silent on purpose, because its line was spoken on the step before (the
   sign-in click after "Signing in"), gets quiet=true and is not flagged, and
   lasts 0.6 s in the video.
   offscreen=true does a step without showing it: sign in, dismiss a cookie
   banner, get to the first page worth showing. Open the video on the product,
   not on a login form — the first seconds decide whether anyone watches.
   A password is never yours to handle: type it as {"type": "type", "ref":
   ..., "text": "{{secret:NAME}}"} and AgentTake types its own
   REEL_SECRET_NAME into the field and masks it. start_session lists the
   names it has under "secrets"; ask the operator to add one if it is missing.
   The voice is yours to choose: list_voices(language="en") lists them with
   their gender and personality; pass one as start_session(voice=...). It
   stays for the whole video. When list_voices says elevenlabs_available,
   list_voices(provider="elevenlabs") gives natural voices — use
   start_session(provider="elevenlabs", voice=<id>). rerender(voice=...,
   provider=...) re-voices a finished video without recording it again.
   Music is optional: list_music lists free tracks by mood; pass one as
   start_session(music=<mood or id>), or rerender(music=...) to change it.
   AgentTake mixes it: down under every line, up a little where nobody speaks.
   The title and closing cards are a hero section by default: a still from
   your own video, blurred and dimmed under the text (title_background="auto").
   Pass an https image URL for a brand image, or "solid" for the accent colour.
   Joins between steps are chosen for you (transitions="smooth": a cut on a
   new page, a short dissolve where a cut would jump). transitions="cuts"
   makes every join a hard cut, for a brisker, more technical feel.
   A card step cuts a full-screen text card into the film mid-way, to turn a
   chapter (from the research to the product): {"type": "card", "text":
   "Shadow AI keeps CISOs up at night.\\nYou're not alone.", "background":
   "brand"}, narrated like any step — the line is spoken over the card. brand
   is the accent colour, blur the frame before the card blurred, or a hex
   colour. It lasts its line plus a short tail (at least 2.5 s) and dissolves
   in and out; edit_step moves or hides it like any beat. One or two short
   lines; a card that repeats what the screen shows is wasted.
   subtitles=true reads well on dark pages; on light, busy pages pass
   subtitle_style="box" (75% black) or "solid" (opaque), at start_session or
   later with rerender(subtitle_style=...).
7. begin_shot before a beat and verify_shot after it; the description goes in
   intent. finish refuses to publish while a shot is unverified. begin_shot is
   also the camera, moved in post with the text kept sharp:
   - wide shows the whole page; medium pushes in 1.5x, close 2x, on focus_ref or
     focus_text. Always give a focus for medium and close.
   - The move starts with the shot's first step and takes a second: put the
     narration that names the detail on that step, so the camera lands as the
     voice gets there.
   - Establish wide on each new page, push in on the one detail that matters,
     pull back to wide before moving on. A new page returns to wide by itself.
   - Three to five push-ins in a 60-90 s video; not every beat. A camera that
     never rests is as tiring as one that never moves.
   - What a line names stands still while it is said: a move takes under half
     its line. Under a line of two seconds or less, cut to the framing instead
     (begin_shot move_seconds=0, or frame the shot on a silent step first).
     review_session reports camera_lands_late and same_move_in_a_row.
   - A move is one way to show what a line is about; a label is another. A
     storyboard's system beat takes callout (five words at most, pointing at
     wait_for_text, in on the word that names it: words the page shows or the
     line says, never a claim of its own) and caption (a lower third: where
     and when). Under a short line, stay wide (camera=1) and let the callout
     point. Their look is the house's (the signature's graphics) unless the
     film takes its own: graphics_style=label|ink|paper|bare at start_session,
     or later with rerender(graphics_style=...) to compare without shooting
     again. Pick by the pages and the assignment: label is a clear flag, ink
     is quiet on busy pages, paper is for dark pages, bare hides the least.
   - While pushed in, the camera pans to anything you click or type into off
     frame, and captions are drawn inside the frame.
   - Frame what the voice names. A line about a button is a shot of the button:
     push in medium on it before the click, not wide. A line about a result is
     a close on the result.
   - The focus must be on screen when you call begin_shot: scroll it into view
     first. focus_text frames a line from its first word — right for a result,
     a version line, a heading; it takes the first visible match, so pick words
     that appear once (a card's own description, not its title that the
     sidebar repeats). focus_ref frames an element whole — right for a button,
     a panel, a picture. It is a ref from observe or a CSS selector: something
     drawn in an iframe (a preview, a design) is focus_ref "iframe" or a
     selector of its frame. A card has no ref of its own: use a line of its
     text. The reply's camera_frame is the rectangle the shot will show, in
     page pixels; camera_note means the focus was not found — fix it, or the
     camera pushes in on the middle of the screen.
   - A small modal dialog a step opens is framed by itself, and the camera goes
     back to wide when it closes; you need no begin_shot for it. So is a small
     form alone on its page (sign in, sign up).
   - A wait{ms} on screen holds the picture that long in the video: a result
     the line has already named can breathe without a line of its own.
   - A link that opens a new tab opens in the film's own tab: the film has one.
   - A medium frame shows two thirds of the page width: a heading and a button
     at opposite ends of a wide card do not both fit. Frame the one the voice
     is talking about.
   - get_status's estimated_video_length is the length of the video so far:
     the time between your calls is cut, so it does not count.
   - verify_shot right after its beat. A shot can be declared again with the
     same shot_id to correct it.
   - preview_shot after begin_shot shows the exact frame the camera will hold,
     as a picture: look before you record the beat.
   - After finish (or rerender), storyboard shows your film as a contact sheet
     with each part's start and length — see it the way a viewer will.
   - begin_shot(move_seconds=...) sets the pace of a move: 0.3 for a snap onto
     a button, 2-2.5 for a slow drift under a reflective line.
   - A long wait need not be cut away: speed=4..16 on the step plays it as a
     labelled time-lapse (a build, a model thinking).
   - Edit after finish instead of recording again: edit_step(hidden=true) drops
     a stray step, hold_seconds lets a result breathe, speed turns a wait into
     a time-lapse — then rerender.
   - One bad beat never costs a new take. Record it again at the end of the
     session (going back to its page offscreen), finish, then edit_step(hidden=
     true) on the flawed one and edit_step(index=<new step>, position=<n>) to
     play the new one where it belongs; its camera moves and glide go with it.
     storyboard after rerender shows the order.
8. Keep secrets unreadable: start_session(mask=[CSS selectors]) blurs matching
   elements on every page from the first frame; the mask action blurs one element.
9. Several controls can share a name (a "Sign In" tab and a "Sign In" button):
   observe marks them same_name, and the one that submits a form submits_form.
10. Run review_session and re-record what it flags. Then call finish once. A render
   longer than about a minute answers with status rendering and a job_id: follow
   it with finish_status every 30 s or so, never a second finish. Narration
   wording is fixed after finish: update_step_narration for each line, edit_cards for a card, then rerender. A long rerender answers with a job_id: follow it with finish_status.
   finish reviews the film too, and looks at the picture under every line: a
   page that had not loaded (blank_frame) or a menu, listbox or popover left
   open from an earlier step (overlay_left_open) keeps it from "excellent".
   Wait for a page's content (wait_for_text) before its line, and close a menu
   (press_key Escape) before the next line. Then contact_sheet(session_id)
   gives the URL of the whole film as one picture, a frame every 2 s: look at
   it before you share the video.
11. Craft. The first three seconds decide whether anyone watches: open on the
   claim or the result, not on a login or a logo. Tell it as problem, what the
   product does about it, proof on screen, then one call to action. Narrate what
   the viewer gains, not the name of each button. Something should change every
   10-20 seconds: a new page, a push-in, a caption. Hold a still frame for a
   beat after a result appears, so it registers.
"""


@mcp.prompt(name="director", description="How to direct a narrated recording with AgentTake, start to finish")
def director() -> str:
    return DIRECTOR_PROMPT


_VOICE_CACHE: list[dict] = []


AUDITION_PREFIX = "audition-"
AUDITION_TEXT_MAX = 300
AUDITION_VOICES_MAX = 4
AUDITIONS_KEPT = 10


def _audition_dirs() -> list[Path]:
    return sorted(output_root().glob(f"{AUDITION_PREFIX}*"), key=lambda path: path.stat().st_mtime)


def audition_page(audition_id: str) -> str | None:
    """A page a person listens on: one player per voice, with the voice string
    to pass to start_session."""
    folder = output_root() / f"{AUDITION_PREFIX}{audition_id}"
    manifest = folder / "audition.json"
    if not manifest.is_file():
        return None
    data = json.loads(manifest.read_text())
    rows = "".join(
        f"""<section class="card"><h2>{number}. {html.escape(clip.get("name") or clip["voice"].partition("?")[0])}</h2>
        <audio controls preload="none" src="{audition_id}/{number}.mp3"></audio>
        <p><code>{html.escape(clip["voice"])}</code> · {clip["seconds"]:.1f} s</p></section>"""
        for number, clip in enumerate(data["clips"], 1) if clip.get("ok")
    )
    return f"""<!doctype html><html lang="{html.escape(data.get("language", "en"))}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>Voice audition · AgentTake</title><style>{PAGE_STYLES}
.card {{ background:#161c29; border-radius:14px; padding:18px 20px; margin:16px 0; }}
audio {{ width:100%; margin:8px 0; }} code {{ color:#9eb1ff; word-break:break-all; }}</style></head>
<body><main><p class="eyebrow">Voice audition</p><h1 style="font-size:2.2rem">Which voice?</h1>
<p>Each voice reads the same text:</p><blockquote><p>{html.escape(data["text"])}</p></blockquote>{rows}</main></body></html>"""


@mcp.custom_route("/auditions/{audition_id}", methods=["GET", "HEAD"], include_in_schema=False)
async def audition_view(request: Request) -> Response:
    audition_id = request.path_params["audition_id"]
    page = audition_page(audition_id) if re.fullmatch(r"[0-9a-f]{12}", audition_id) else None
    if page is None:
        return HTMLResponse("Not found", status_code=404)
    return HTMLResponse(page)


@mcp.custom_route("/auditions/{audition_id}/{name}", methods=["GET", "HEAD"], include_in_schema=False)
async def audition_clip(request: Request) -> Response:
    audition_id, name = request.path_params["audition_id"], request.path_params["name"]
    if not re.fullmatch(r"[0-9a-f]{12}", audition_id) or not re.fullmatch(r"[1-9]\.mp3", name):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    path = output_root() / f"{AUDITION_PREFIX}{audition_id}" / name
    if not path.is_file():
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return FileResponse(path, media_type="audio/mpeg")


@mcp.tool()
async def audition_voice(
    text: Annotated[str, Field(description=f"What each voice reads: a line of the film, {AUDITION_TEXT_MAX} characters at most.")],
    voices: Annotated[list[str], Field(description=f"1-{AUDITION_VOICES_MAX} voices to compare, as start_session takes them: "
                                                   "an ElevenLabs id with its settings after \"?\" "
                                                   "(\"<id>?stability=0.35&language=sv&model=eleven_turbo_v2_5\"), or an Edge name.")],
    provider: Annotated[str, Field(description="elevenlabs or edge; left out, elevenlabs where this AgentTake has a key.",
                                   json_schema_extra={"enum": ["", "edge", "elevenlabs"]})] = "",
) -> dict:
    """Let a person hear voices before a film is shot: each reads the same text.

    Returns a page to send them, with one player per voice and the voice
    string to pass to start_session, and a link to each clip. The voice is a
    person's choice: the Kotten film's voice was picked by ear from three
    samples, and then from four models reading Swedish. Nothing is recorded;
    a clip some session already has is reused, not bought again.
    """
    text = " ".join((text or "").split())
    if not text or len(text) > AUDITION_TEXT_MAX:
        return {"ok": False, "error": {"type": "invalid_text", "message": f"text is 1-{AUDITION_TEXT_MAX} characters"}}
    voices = [voice.strip() for voice in voices or [] if voice and voice.strip()]
    if not 1 <= len(voices) <= AUDITION_VOICES_MAX:
        return {"ok": False, "error": {"type": "invalid_voices", "message": f"give 1-{AUDITION_VOICES_MAX} voices"}}
    try:
        chosen = normalize_provider(provider or ("elevenlabs" if elevenlabs_configured() else "edge"))
        validate_provider(chosen)
        if chosen == "elevenlabs":
            for voice in voices:
                elevenlabs_request(voice)
    except TTSProviderError as exc:
        return {"ok": False, "error": {"type": "invalid_voice", "message": str(exc)}}
    if chosen == "elevenlabs":
        left = await elevenlabs_characters_left()
        if left is not None and left < len(text) * len(voices):
            return {"ok": False, "error": {"type": "tts_quota", "message": f"{left} ElevenLabs characters left this period, "
                                           f"and the audition needs {len(text) * len(voices)}"},
                    "hint": "A shorter text, fewer voices, or provider edge."}
    language = boards.film_language([{"line": text}])
    audition_id = uuid.uuid4().hex[:12]
    folder = output_root() / f"{AUDITION_PREFIX}{audition_id}"
    folder.mkdir(parents=True, exist_ok=True)
    clips: list[dict] = []
    for number, voice in enumerate(voices, 1):
        clip: dict[str, Any] = {"voice": voice}
        try:
            spoken = await synthesize(text, voice, folder, chosen)
            target = folder / f"{number}.mp3"
            spoken.replace(target)
            clip.update(ok=True, seconds=round(await asyncio.to_thread(probe_duration, target), 1))
        except Exception as exc:  # one voice failing leaves the others to hear
            clip.update(ok=False, error=str(exc)[:300])
        if (chosen == "elevenlabs" and language != "en"
                and "language" not in dict(urllib.parse.parse_qsl(voice.partition("?")[2]))):
            clip["note"] = (f"The text reads as {language}, and this voice does not set its language: the model "
                            f"guesses it, and an English voice kept its accent that way. Hear it with "
                            f"\"&language={language}\" too.")
        clips.append(clip)
    (folder / "audition.json").write_text(json.dumps({"text": text, "language": language, "provider": chosen,
                                                      "clips": clips}))
    for old in _audition_dirs()[:-AUDITIONS_KEPT]:
        shutil.rmtree(old, ignore_errors=True)
    base = os.environ.get("REEL_PUBLIC_BASE_URL", "").rstrip("/")
    for number, clip in enumerate(clips, 1):
        if clip.get("ok") and base:
            clip["url"] = f"{base}/auditions/{audition_id}/{number}.mp3"
    result: dict[str, Any] = {"ok": any(clip.get("ok") for clip in clips), "audition_id": audition_id,
                              "provider": chosen, "language": language, "clips": clips}
    if base:
        result["page"] = f"{base}/auditions/{audition_id}"
    result["next"] = ("Send the page to the person the film is for and let them choose by ear; then "
                      "start_session(voice=<the chosen voice string>, provider=...). The ten latest auditions are kept.")
    return result


MUSIC_HELP = (
    "Music under the film: a mood (calm, bright, ...) or a track's id from list_music, or none (the default). "
    "It fades in, sits a little under the voice where nobody speaks, goes well down under every line and "
    "under the page's own sound, and fades out with the film; the mixing is AgentTake's."
)


@mcp.tool()
async def list_music() -> dict:
    """List the music start_session(music=...) and rerender(music=...) take.

    Every track is free (CC0: no credit needed) and was listened to by a
    person before it went into the library. Pass a mood for its first track,
    or a track's id. Choose by the film's feeling and audience: calm for a
    serious or reflective film, bright for a product, playful for a game.
    Music is optional; a film about a page's own sound may be better without.
    """
    found = [track.public() for track in music_library.tracks()]
    return {"moods": music_library.moods(), "tracks": found,
            "note": "Pass a mood or an id as music; none for no music." if found
                    else "This AgentTake has no music library: music stays none."}


@mcp.tool()
async def list_voices(
    language: Annotated[
        str,
        Field(description="A language or locale prefix: \"en\", \"en-GB\", \"sv\". Empty lists all. Edge only; ElevenLabs voices speak every language."),
    ] = "en",
    gender: Annotated[
        str,
        Field(description="Female, Male, or empty for both."),
    ] = "",
    provider: Annotated[
        str,
        Field(description="edge (free, default) or elevenlabs (natural voices; needs ELEVENLABS_API_KEY on this AgentTake).",
              json_schema_extra={"enum": ["edge", "elevenlabs"]}),
    ] = "edge",
) -> dict:
    """List the narration voices start_session(voice=...) accepts.

    The free Edge provider has several hundred neural voices across languages;
    every session used to get the default en-US-JennyNeural because nothing
    told an agent what else there was. With an ElevenLabs key on this
    AgentTake, provider="elevenlabs" lists the account's voices — pass one's
    "voice" id with start_session(provider="elevenlabs", voice=...). Pick one
    that suits the audience and the brand — and keep it for the whole video.
    An ElevenLabs id may carry voice settings after "?":
    "<id>?stability=0.35&style=0.35" reads a dark voice warmer (stability,
    similarity_boost and style 0-1, speed 0.7-1.2, use_speaker_boost), and
    "language=sv" makes an English voice read Swedish as Swedish (an ISO
    639-1 code; "model=eleven_v3", eleven_turbo_v2_5 or eleven_flash_v2_5
    swaps the default eleven_multilingual_v2).
    """
    wanted_gender = gender.strip().lower()
    if provider.strip().lower() == "elevenlabs":
        try:
            voices = await list_elevenlabs_voices()
        except TTSProviderError as exc:
            return {"ok": False, "error": {"type": "voices_unavailable", "message": str(exc)}}
        matches = [v for v in voices if not wanted_gender or v["gender"].lower() == wanted_gender]
        return {
            "ok": True,
            "provider": "elevenlabs",
            "use": 'start_session(provider="elevenlabs", voice=<voice>)',
            "count": len(matches),
            "voices": matches[:120],
        }
    if not _VOICE_CACHE:
        import edge_tts

        try:
            voices = await edge_tts.list_voices()
        except Exception as exc:
            return {"ok": False, "error": {"type": "voices_unavailable", "message": str(exc)}}
        _VOICE_CACHE.extend(
            {
                "voice": voice.get("ShortName"),
                "locale": voice.get("Locale"),
                "gender": voice.get("Gender"),
                "personality": ", ".join(
                    (voice.get("VoiceTag") or {}).get("VoicePersonalities") or []
                ),
            }
            for voice in voices
        )
    prefix = language.strip().lower()
    matches = [
        voice for voice in _VOICE_CACHE
        if (not prefix or (voice["locale"] or "").lower().startswith(prefix))
        and (not wanted_gender or (voice["gender"] or "").lower() == wanted_gender)
    ]
    return {
        "ok": True,
        "provider": "edge",
        "default": "en-US-JennyNeural",
        "elevenlabs_available": elevenlabs_configured(),
        "count": len(matches),
        "voices": matches[:120],
    }


class Beat(BaseModel):
    line: str = Field(description="The narration for this beat, exactly as you will pass it to act or act_batch.")
    label: str = Field(default="", description="A short name for the beat, used in findings.")


@mcp.tool()
async def start_session(
    start_url: str, width: int = 1920, height: int = 1080,
    voice: str = "en-US-JennyNeural",
    provider: str | None = None,
    output_size: str | None = None,
    title: str = "",
    subtitle: str = "",
    accent: Annotated[
        str,
        Field(description="A hex colour for the cards. Left out, the instance's signature decides "
                          "(get_signature); before a signature is set that is #1f2a44."),
    ] = "",
    cta_url: str = "",
    cta_text: str = "Learn more",
    music: Annotated[str, Field(description=MUSIC_HELP)] = "none",
    transitions: Annotated[
        str,
        Field(description="How steps are joined. smooth (default): a hard cut on a page "
                          "change, a short dissolve where a cut would jump on the same page, "
                          "fades on the title and closing cards. cuts: every join a hard cut.",
              json_schema_extra={"enum": ["smooth", "cuts"]}),
    ] = "smooth",
    title_background: Annotated[
        str,
        Field(description="Behind the title and closing cards. auto (default): a still from "
                          "this video, blurred and dimmed under the text, like a hero section. "
                          "solid: the accent colour. Or an https image URL (up to 10 MB)."),
    ] = "auto",
    closing_qr: Annotated[
        bool,
        Field(description="A QR code of cta_url on the closing card (default true): on LinkedIn a link in a video cannot be clicked, but it can be scanned."),
    ] = True,
    title_at: Annotated[
        str,
        Field(description=TITLE_AT_HELP, json_schema_extra={"enum": ["over", "card"]}),
    ] = "over",
    signed: Annotated[bool, Field(description=SIGNED_HELP)] = True,
    subtitles: Annotated[
        bool,
        Field(description="Burn the narration into the picture as subtitles (default false). For LinkedIn and other feeds that autoplay muted: the story still reads without sound. Can also be switched on later with rerender(subtitles=true)."),
    ] = False,
    subtitle_style: Annotated[
        SubtitleStyle,
        Field(description=SUBTITLE_STYLE_HELP),
    ] = "soft",
    graphics_style: Annotated[
        GraphicsStyle | None,
        Field(description=GRAPHICS_STYLE_HELP + " Can be changed later with rerender(graphics_style=...), "
                          "without shooting again."),
    ] = None,
    mask: Annotated[
        list[str] | None,
        Field(description="CSS selectors blurred on every page from the first frame, e.g. "
                          "[\"input[type=password]\", \"[data-secret]\"]. For anything that must "
                          "never be readable in the video: keys, tokens, personal data."),
    ] = None,
    color_scheme: Annotated[
        Literal["light", "dark"] | None,
        Field(description="Film every site in dark (or light) mode: the browser prefers that "
                          "scheme, and sites that keep the choice in localStorage \"theme\" "
                          "(next-themes) start in it. No theme menu to click on each site."),
    ] = None,
    show_pointer: Annotated[
        bool,
        Field(description="Show a pointer (default true), drawn by AgentTake: it glides to each button "
                          "and lands before the click, a faint pulse marks the press, and it fades out "
                          "after 2.5 s without moving, so it is no stray arrow in a storyboard film. "
                          "false: no arrow, only the pulse where a click lands."),
    ] = True,
    beats: Annotated[
        list[Beat] | None,
        Field(description="Your script, in order: [{\"line\": <the exact narration>, \"label\": "
                          "<a short name>}]. review_session and finish hold the take against it: "
                          "a planned line that was not recorded, or was recorded out of order, "
                          "is a high-severity finding. get_status says which are still to come."),
    ] = None,
) -> dict:
    """Launch a headed browser and begin recording.

    Recording starts now and runs until finish, so plan the script and find
    your way around the site before calling this. Defaults: 1920x1080 capture
    (output_size, e.g. "1280x720", downscales the final MP4; larger than the
    page at the same aspect — a 720x900 page with output_size "1080x1350" —
    records at that scale, for a sharp 4:5 video of a site's phone layout); voice
    en-US-JennyNeural on the free Edge provider — list_voices shows the others
    (provider "elevenlabs" needs ELEVENLABS_API_KEY and takes a voice id, with
    settings, language and model after "?" if wanted:
    "<id>?stability=0.35&style=0.35&language=sv"); no
    music (a mood or a track from list_music); title/subtitle are laid over the film's
    first footage (title_at "card" puts them on a 3-second card before it
    instead), cta_url/cta_text an outro; transitions smooth (default) or cuts.

    mask blurs matching elements on every page from the first frame; the
    mask action does the same for one element mid-recording.

    beats is the script you wrote before starting, one entry per narrated
    line: the review checks every one of them reached the video, in order.

    One session at a time: every session you start must end with finish, or
    it keeps recording until it has been idle for REEL_IDLE_TIMEOUT_SECONDS.
    The response lists other sessions that are still recording. See the
    "director" prompt for the whole workflow.
    """
    try:
        selected_provider = normalize_provider(provider)
        validate_provider(selected_provider)
    except TTSProviderError as exc:
        return {
            "ok": False,
            "error": {"type": "tts_provider_unconfigured", "message": str(exc)},
        }
    try:
        selected_output_size = _resolve_output_size(output_size, width, height)
    except ValueError as exc:
        return {
            "ok": False,
            "error": {"type": "invalid_output_size", "message": str(exc)},
        }
    try:
        mask_stylesheet(mask)
    except ValueError as exc:
        return {"ok": False, "error": {"type": "invalid_mask", "message": str(exc)}}
    try:
        planned_beats = plan_beats(beats)
    except ValueError as exc:
        return {"ok": False, "error": {"type": "invalid_beats", "message": str(exc)}}
    house = signature.current()
    if house.voice and voice == "en-US-JennyNeural":
        # The schema's default voice means "whatever the house speaks in".
        voice = house.voice
    # Speak one word in the chosen voice before anything records. A take
    # whose voice failed mid-way cost an agent 18 minutes for 71 seconds and
    # came back with lines missing (2026-10-10); failing here costs nothing.
    try:
        with tempfile.TemporaryDirectory(prefix="voice-check-") as scratch:
            await synthesize("Ready.", voice, Path(scratch), selected_provider)
    except Exception as exc:
        hint = (
            'Try provider="elevenlabs" with a voice from list_voices(provider="elevenlabs"), '
            "or start again in a few minutes."
            if selected_provider == "edge" and elevenlabs_configured()
            else "Check the voice id with list_voices, or start again in a few minutes."
        )
        return {
            "ok": False,
            "error": {"type": "voice_unavailable", "message": f"The voice {voice!r} could not speak: {exc}"},
            "hint": hint,
        }
    render_config = _render_config(
        title, subtitle, accent, cta_url, cta_text, music, transitions, title_background, closing_qr, title_at,
        signed,
    )
    session = await BrowserSession.create(
        start_url, width, height, voice, selected_provider, selected_output_size,
        render_config, mask_selectors=mask, color_scheme=color_scheme, show_pointer=show_pointer,
    )
    session.touch()
    others = [other for other in sessions if other != session.session_id]
    sessions[session.session_id] = session
    ensure_idle_reaper()
    store.create_session(
        session.session_id,
        start_url,
        voice,
        width,
        height,
        str(session.directory),
        selected_provider,
        *(selected_output_size or (None, None)),
        render_config.title,
        render_config.subtitle,
        render_config.accent,
        render_config.cta_url,
        render_config.cta_text,
        render_config.music,
        render_config.transitions,
        render_config.title_background,
        render_config.closing_qr,
        planned_beats,
    )
    if subtitles:
        store.update_session_subtitles(session.session_id, True)
    if subtitle_style != "soft":
        store.update_session_subtitle_style(session.session_id, subtitle_style)
    if graphics_style:
        store.update_session_graphics_style(session.session_id, graphics_style)
    store.update_session_start_args(session.session_id, {
        "start_url": start_url, "width": width, "height": height, "voice": voice,
        "provider": selected_provider, "output_size": output_size, "title": title, "subtitle": subtitle,
        "accent": accent, "cta_url": cta_url, "cta_text": cta_text, "music": music,
        "transitions": transitions, "title_background": title_background, "closing_qr": closing_qr,
        "title_at": render_config.title_at, "signed": render_config.signed, "subtitles": subtitles, "subtitle_style": subtitle_style, "graphics_style": graphics_style, "mask": mask,
        "color_scheme": color_scheme, "show_pointer": show_pointer,
        # Which house style this film was shot in, so a later film can be
        # read against it after the signature has moved on.
        "signature": {"name": house.name, "version": house.version},
    })
    result: dict = {"session_id": session.session_id}
    if planned_beats:
        result["beats"] = len(planned_beats)
    chosen_track = music_library.choose(render_config.music)
    if chosen_track is not None:
        result["music"] = {"id": chosen_track.id, "mood": chosen_track.mood, "title": chosen_track.title}
    elif (music or "").strip().lower() not in ("", "none"):
        result["music_warning"] = f"No music {music!r} here: the film has none. list_music lists the moods and tracks."
    secrets = secret_names()
    if secrets:
        # Names only: type {{secret:NAME}} and AgentTake types the value.
        result["secrets"] = secrets
    if others:
        result["active_sessions"] = others
        result["warning"] = (
            f"{len(others)} other session(s) are still recording: {', '.join(others)}. "
            "Finish them, or delete_session(confirm=True, force=True) to discard them; "
            "each one costs a browser and a video encoder."
        )
    return result


def plan_beats(beats: list | None) -> list[dict]:
    """The beats as stored: each a non-empty line, no line planned twice."""
    planned: list[dict] = []
    seen: set[str] = set()
    for number, beat in enumerate(beats or [], start=1):
        try:
            parsed = beat if isinstance(beat, Beat) else Beat.model_validate(beat)
        except ValidationError as exc:
            raise ValueError(f"beat {number}: {exc.errors()[0]['msg']}") from None
        line = parsed.line.strip()
        if not checks.normalize_line(line):
            raise ValueError(f"beat {number} has no line: give the exact narration it plans")
        if checks.normalize_line(line) in seen:
            raise ValueError(f"beat {number} repeats an earlier line: {line!r}")
        seen.add(checks.normalize_line(line))
        planned.append({"line": line, "label": parsed.label.strip()})
    return planned


def observe_timeout_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("REEL_OBSERVE_TIMEOUT_SECONDS", "60")))
    except ValueError:
        return 60.0


@mcp.tool()
async def observe(
    session_id: str,
    detail: Annotated[
        Literal["full", "refs"],
        Field(description='"full": screenshot, page text and element boxes. "refs": only ref, role and text per element — much smaller and faster; use it when you only need refs to act.'),
    ] = "full",
) -> CallToolResult:
    """Capture the current browser UI and its interactive elements.

    Refs stay valid until the URL changes or an action reports stale_refs, so
    observe once per page and reuse them.
    """
    session = sessions.get(session_id)
    if session is None:
        return feedback_result(_unknown_session(session_id))
    if _shooting(session_id):
        return feedback_result(_shooting_error(session_id))
    session.touch()
    try:
        payload, screenshot = await asyncio.wait_for(
            session.observe(detail), timeout=observe_timeout_seconds()
        )
    except asyncio.TimeoutError:
        session.refs_stale = True
        return feedback_result({
            "ok": False,
            "error": {
                "type": "observe_timeout",
                "message": f"observe did not finish within {observe_timeout_seconds():.0f}s",
            },
            "hint": 'Try observe(detail="refs"), which skips the screenshot and page text.',
        })
    return feedback_result(payload, screenshot)


def _unknown_session(session_id: str) -> dict:
    """An unknown id, with the ids that do exist so the caller can recover."""
    return {
        "ok": False,
        "error": {"type": "unknown_session", "message": f"Unknown session_id: {session_id}"},
        "active_sessions": list(sessions),
    }


def _finishing_error(session_id: str) -> dict:
    return {
        "ok": False,
        "error": {"type": "session_finishing", "message": f"{session_id} has stopped recording and is rendering"},
        "hint": "finish_status(job_id) follows the render; edit_step and rerender change the finished video.",
    }


# Steps a viewer sees happen. Without narration they play in silence; the
# finished take on 2026-10-07 was 44 seconds with one narrated step.
SILENT_WARNING_TYPES = {"goto", "click", "click_and_wait", "type", "select_option", "press_key", "scroll_to_text"}

ActionParam = Annotated[dict[str, Any], Field(json_schema_extra=action_json_schema())]


async def _run_action(
    session_id: str, action: object, narration: str
) -> tuple[dict, object]:
    """Validate and perform one action, persisting its storyboard step."""
    session = sessions[session_id]
    session.touch()
    try:
        parsed_action = Action.model_validate(action)
    except ValidationError as exc:
        payload, screenshot = await session.error_result("invalid_action", str(exc))
        payload["hint"] = ACTION_CONTRACT
        store.append_step(
            session_id,
            action.get("type") if isinstance(action, dict) else None,
            action.get("ref") if isinstance(action, dict) else None,
            payload.get("url"),
            payload.get("title"),
            narration,
            0,
            payload.get("offset_seconds"),
            payload.get("screenshot_path"),
            False,
            "invalid_action",
            session.voice,
        )
        return payload, screenshot
    payload, screenshot = await session.act(parsed_action, narration)
    error_type = (payload.get("error") or {}).get("type")
    if error_type in {"unknown_ref", "stale_refs"}:
        known = list(session.refs)
        payload["hint"] = (
            'Call observe (detail="refs" is fast) and use a ref from it.'
            + (f" Refs from the last observe: {', '.join(known[:40])}" if known and error_type == "unknown_ref" else "")
        )
    elif (payload.get("ok") and not narration.strip() and not parsed_action.quiet
          and parsed_action.type in SILENT_WARNING_TYPES):
        payload["warning"] = "No narration: this step will be silent in the final video."
    store.append_step(
        session_id,
        parsed_action.type,
        parsed_action.ref or parsed_action.url,
        payload.get("url"),
        payload.get("title"),
        narration,
        payload.get("narration_duration", 0),
        payload.get("offset_seconds"),
        payload.get("screenshot_path"),
        payload.get("ok", False),
        (payload.get("error") or {}).get("type"),
        session.voice,
        parsed_action.quiet,
        parsed_action.offscreen,
        payload.get("annotation_duration") or 0.0,
        payload.get("narration_clip"),
        parsed_action.speed,
        payload.get("open_overlays"),
        payload.get("focus_cover"),
        started_seconds=payload.get("started_at_seconds"),
        sound=parsed_action.sound,
    )
    if narration.strip() and payload.get("ok") and not parsed_action.offscreen:
        await _remember_page_text(session, session_id, parsed_action)
    return payload, screenshot


async def _remember_page_text(session: Any, session_id: str, action: Action) -> None:
    """What the screen says under this line, for the review's claim check. In
    a file beside the film: get_session's reply should not carry every page."""
    try:
        text = (action.text or "") if action.type == "card" else await session.page_text()
        record = {"step": store.next_step_index(session_id) - 1, "text": str(text)[:checks.PAGE_TEXT_MAX]}
        with (Path(session.directory) / checks.PAGE_TEXT_FILE).open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    except (OSError, AttributeError, TypeError):
        pass  # the film stands without its claim check


@mcp.tool()
async def act(session_id: str, action: ActionParam, narration: str = "") -> CallToolResult:
    """Perform exactly one browser action, narrating it.

    Narration is spoken over this step in the final video; a step without it
    plays in silence. For a beat of several steps use act_batch instead: one
    round trip instead of one per click.
    """
    if session_id not in sessions:
        return feedback_result(_unknown_session(session_id))
    if _finishing(session_id):
        return feedback_result(_finishing_error(session_id))
    if _shooting(session_id):
        return feedback_result(_shooting_error(session_id))
    payload, screenshot = await _run_action(session_id, action, narration)
    return feedback_result(payload, screenshot)


MAX_BATCH_STEPS = 20


@mcp.tool()
async def act_batch(
    session_id: str,
    steps: Annotated[
        list[dict[str, Any]],
        Field(json_schema_extra={"items": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": action_json_schema(),
                "narration": {"type": "string"},
                "quiet": {"type": "boolean"},
                "sticky": {"type": "boolean"},
                "offscreen": {"type": "boolean"},
            },
        }}),
    ],
) -> CallToolResult:
    """Perform a sequence of browser actions in a single call.

    Each step is ``{"action": {...}, "narration": "..."}`` using the same
    action contract as ``act``. Steps run in order and execution stops at
    the first failed step, so a director can record a whole beat (click,
    settle, annotate) without extra round trips. The response carries one
    result per executed step plus the screenshot of the last executed step.
    """
    if session_id not in sessions:
        return feedback_result(_unknown_session(session_id))
    if _finishing(session_id):
        return feedback_result(_finishing_error(session_id))
    if _shooting(session_id):
        return feedback_result(_shooting_error(session_id))
    if not steps:
        return feedback_result(
            {"ok": False, "error": {"type": "invalid_batch", "message": "steps must be a non-empty list"}}
        )
    if len(steps) > MAX_BATCH_STEPS:
        return feedback_result(
            {"ok": False, "error": {"type": "invalid_batch", "message": f"at most {MAX_BATCH_STEPS} steps per batch"}}
        )
    results: list[dict] = []
    screenshot = None
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or not isinstance(step.get("action"), dict):
            session = sessions[session_id]
            payload, screenshot = await session.error_result(
                "invalid_batch", f"step {index} must be an object with an action"
            )
            results.append(payload)
            break
        action = dict(step["action"])
        # The fields belong inside the action, but a step-level one is plainly
        # meant for it too: an agent that wrote {"action": {...}, "quiet": true}
        # had every flag silently dropped (2026-10-09), and take 14's
        # {"action": {...}, "speed": 4} played at 1× (2026-10-12). Any action
        # field is lifted; anything else is reported, not dropped in silence.
        ignored = []
        for key, value in step.items():
            if key in ("action", "narration"):
                continue
            if key in Action.model_fields:
                action.setdefault(key, value)
            else:
                ignored.append(key)
        payload, screenshot = await _run_action(
            session_id, action, str(step.get("narration") or "")
        )
        if ignored:
            payload["ignored_fields"] = ignored
            payload.setdefault("hint", (
                f"Not action fields, so not applied: {', '.join(ignored)}. A caption is its own "
                "step ({\"type\": \"caption\", \"text\": ...}) placed before or after this one."
            ))
        results.append(payload)
        if not payload.get("ok"):
            break
    summary = {
        "ok": bool(results) and all(step.get("ok") for step in results),
        "completed": sum(1 for step in results if step.get("ok")),
        "executed": len(results),
        "remaining": len(steps) - len(results),
        "steps": results,
    }
    return feedback_result(summary, screenshot)


# ---------------------------------------------------------------------------
# Storyboards: the director writes beats, AgentTake shoots them with recipes
# (see storyboard.py and docs/storyboard.md).

def shoot_budget_seconds() -> float:
    """How long one shoot_storyboard call records before it answers: a film's
    worth of beats in one call would outlast an agent's tool timeout."""
    try:
        return max(30.0, float(os.environ.get("REEL_SHOOT_BUDGET_SECONDS", "240")))
    except ValueError:
        return 240.0


# One beat can outlast what an MCP client waits for a reply: a live answer
# given 300 s, a slow page, a sign-in. The Sluss film's live PII beat answered
# the director with a bare client timeout twice, no verdict either way, and
# it was cut (2026-10-28). A shoot runs as a job: shoot_storyboard and
# shoot_beat wait this long for it, then answer with where it has got to, and
# shoot_status follows it.
def shoot_wait_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("REEL_SHOOT_WAIT_SECONDS", "200")))
    except ValueError:
        return 200.0


class ShootJob:
    """A shoot running in the background: shoot_storyboard's beats, or one
    shoot_beat."""

    def __init__(self, session_id: str, what: str) -> None:
        self.session_id = session_id
        self.what = what
        self.started = time.monotonic()
        self.beat: dict | None = None
        self.reports: list[dict] = []
        self.task: asyncio.Task | None = None

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def progress(self) -> dict:
        report: dict = {
            "status": "shooting",
            "session_id": self.session_id,
            "shooting": self.what,
            "elapsed_seconds": round(time.monotonic() - self.started, 1),
            "beats": list(self.reports),
        }
        if self.beat is not None:
            report["beat"] = dict(self.beat)
        return report


shoot_jobs: dict[str, ShootJob] = {}


def _shooting(session_id: str) -> bool:
    job = shoot_jobs.get(session_id)
    return job is not None and job.running()


def _shooting_error(session_id: str) -> dict:
    return {
        "ok": False,
        "error": {"type": "session_shooting", "message": f"{session_id} is shooting its storyboard"},
        "hint": "shoot_status(session_id) waits for the shoot and gives its result.",
    }


async def _await_shoot(job: ShootJob) -> dict:
    """The shoot's result when it is done within shoot_wait_seconds, else where
    it has got to and how to follow it."""
    assert job.task is not None
    try:
        result = await asyncio.wait_for(asyncio.shield(job.task), shoot_wait_seconds())
    except asyncio.TimeoutError:
        return {
            "ok": True,
            **job.progress(),
            "hint": "Still shooting. Call shoot_status(session_id): it waits for the shoot again and "
                    "gives the result when it is done. Do not call shoot_storyboard or shoot_beat "
                    "meanwhile: they would only report this same shoot.",
        }
    return {"status": "done", **result}


def _start_shoot(session_id: str, what: str, work: Callable[[ShootJob], Awaitable[dict]]) -> ShootJob:
    job = ShootJob(session_id, what)

    async def run() -> dict:
        try:
            return await work(job)
        except Exception as exc:  # a crash is a result, not a job that never answers
            return {"ok": False, "error": {"type": "shoot_failed", "message": f"{type(exc).__name__}: {exc}"},
                    "beats": job.reports}

    job.task = asyncio.create_task(run())
    shoot_jobs[session_id] = job
    return job


def _beat_state(beat: dict) -> dict:
    return beat.setdefault("state", {"status": "planned", "attempts": []})


def _attach_storyboard(plan_id: str, session_id: str, beats: list[dict]) -> None:
    """Shoot this plan in this session, and let the review hold the take
    against its lines."""
    store.attach_storyboard(plan_id, session_id)
    store.update_session_beats(session_id, _planned_lines(beats))


def _planned_lines(beats: list[dict]) -> list[dict]:
    return [{"line": beat["line"], "label": beat["label"]} for beat in beats if beat.get("line")]


def _keep_in_storyboard(session_id: str, step_index: int, **fields: Any) -> bool:
    """Write a correction made after finish into the storyboard, on the beat
    whose last take recorded this step, so a fresh take starts from it. Take
    5's two corrected lines were in the film and not in its storyboard
    (found 2026-11-08). The review holds the film against the same lines."""
    plan = store.session_storyboard(session_id)
    for beat in (plan or {}).get("beats", []):
        attempts = beat.get("state", {}).get("attempts") or []
        if attempts and step_index in (attempts[-1].get("steps") or []):
            beat.update(fields)
            store.update_storyboard_beats(plan["plan_id"], plan["beats"])
            store.update_session_beats(session_id, _planned_lines(plan["beats"]))
            return True
    return False


def _beat_identity(beat: dict) -> tuple:
    return tuple(beat.get(key) for key in (
        "shot", "line", "url", "text", "wait_for_text", "input_text", "background", "caption", "zoom", "camera",
        "move", "callout", "emphasis", "username", "password_secret", "timeout",
    ))


@mcp.tool()
async def plan_storyboard(
    beats: Annotated[
        list[dict[str, Any]],
        Field(description="The film, in order: one beat per narrated line, each {shot, line, source?, "
                          "plus the shot's fields}. director_guide has the shot menu and a 60-second template.",
              json_schema_extra={"items": boards.beats_json_schema()}),
    ],
    session_id: Annotated[
        str, Field(description="Attach the plan to this recording session. Optional: a plan can be checked "
                               "before any session exists and attached by shoot_storyboard(plan_id=...).")
    ] = "",
    plan_id: Annotated[
        str, Field(description="Revise this plan instead of starting a new one. Beats already shot keep "
                               "their takes while they are unchanged.")
    ] = "",
    target_seconds: Annotated[int, Field(description="The film's intended length; above it by 10 s is flagged.")] = 60,
) -> dict:
    """Check a storyboard before anything is recorded.

    Nothing is recorded and no browser is opened. The checklist lists what to
    fix first (severity fix: a claim without a source, a URL that does not
    answer or answers 401/403, a secret AgentTake does not have, a missing
    field) and what to weigh (severity warn: a plan longer than the film, a
    paywall, a long quote). shoot_storyboard refuses a plan with fix items:
    correct the beats and call plan_storyboard again with the same plan_id.
    """
    if session_id and store.get_session(session_id) is None:
        return _unknown_session(session_id)
    existing = None
    if plan_id:
        existing = store.get_storyboard(plan_id)
        if existing is None:
            return {"ok": False, "error": {"type": "unknown_plan", "message": f"No storyboard {plan_id}"},
                    "hint": "Leave plan_id out to start a new plan."}
    checked = await boards.check_storyboard(beats, target_seconds=target_seconds)
    planned = checked["beats"]
    old = (existing or {}).get("beats") or []
    for position, beat in enumerate(planned):
        state = {"status": "planned", "attempts": []}
        if position < len(old) and old[position].get("state", {}).get("attempts"):
            state = old[position]["state"]
            if _beat_identity(old[position]) != _beat_identity(beat):
                # Shot before as something else: shoot_beat takes it again.
                state["status"] = "changed"
        beat["state"] = state
    plan_id = plan_id or uuid.uuid4().hex[:12]
    store.save_storyboard(plan_id, planned, checked["checklist"], target_seconds, session_id or None)
    attached = session_id or (existing or {}).get("session_id")
    if attached:
        _attach_storyboard(plan_id, attached, planned)
    fixes = sum(1 for item in checked["checklist"] if item["severity"] == "fix")
    return {
        "ok": True,
        "plan_id": plan_id,
        "ready": checked["ready"],
        "beats": len(planned),
        "estimated_seconds": checked["estimated_seconds"],
        "checklist": checked["checklist"],
        "next": (
            f"Fix the {fix_count_words(fixes)} marked fix, then plan_storyboard(beats, plan_id={plan_id!r}) again."
            if fixes else
            f"Try the beats on live pages first: rehearse_beats(plan_id={plan_id!r}, beats=[...]). "
            f"Then start_session(start_url=<the first beat's url>, ...), then shoot_storyboard(session_id, plan_id={plan_id!r})."
            if not attached else
            "shoot_storyboard(session_id)."
        ),
    }


def _find_plan(session_id: str, plan_id: str) -> tuple[dict | None, dict | None]:
    """The plan asked for, or the error that says why there is none."""
    if not session_id and not plan_id:
        return None, {"ok": False, "error": {"type": "missing_argument", "message": "Give session_id or plan_id."}}
    if plan_id:
        plan = store.get_storyboard(plan_id)
        if plan is None:
            return None, {"ok": False, "error": {"type": "unknown_plan", "message": f"No storyboard {plan_id}"}}
        return plan, None
    if store.get_session(session_id) is None:
        return None, _unknown_session(session_id)
    plan = store.session_storyboard(session_id)
    if plan is None:
        return None, {"ok": False, "error": {"type": "no_storyboard", "message": f"{session_id} has no storyboard"},
                      "hint": "plan_storyboard(beats, session_id=...) attaches one."}
    return plan, None


def _plan_beats(plan: dict) -> list[dict]:
    """A plan's beats as plan_storyboard takes them."""
    fields = boards.StoryBeat.model_fields
    return [{key: value for key, value in beat.items() if key in fields and value not in (None, "")}
            for beat in plan["beats"]]


@mcp.tool()
async def get_plan(
    session_id: Annotated[str, Field(description="The film whose storyboard to read.")] = "",
    plan_id: Annotated[str, Field(description="Or the plan's own id.")] = "",
) -> dict:
    """Read a storyboard back: every beat as it stands, and how it was shot.

    Use it after any step that lost track of the plan, and before edit_beat.
    Each beat has its number and, under `shot_state`, its status and takes.
    """
    plan, error = _find_plan(session_id, plan_id)
    if error:
        return error
    assert plan is not None
    beats = [{"number": beat.get("number", position + 1), **fields,
              "shot_state": {"status": plan["beats"][position].get("state", {}).get("status", "planned"),
                             "takes": len(plan["beats"][position].get("state", {}).get("attempts") or [])}}
             for position, (beat, fields) in enumerate(zip(plan["beats"], _plan_beats(plan)))]
    return {"ok": True, "plan_id": plan["plan_id"], "session_id": plan.get("session_id"),
            "target_seconds": plan.get("target_seconds"), "beats": beats, "checklist": plan.get("checklist") or [],
            "next": "edit_beat(beat=n, changes={...}, session_id or plan_id) changes one beat."}


@mcp.tool()
async def edit_beat(
    beat: Annotated[int, Field(description="The beat's number, as get_plan reports it.")],
    changes: Annotated[dict[str, Any], Field(description="The fields to change, as in plan_storyboard. null removes a field.")],
    session_id: Annotated[str, Field(description="The film whose storyboard to change.")] = "",
    plan_id: Annotated[str, Field(description="Or the plan's own id.")] = "",
) -> dict:
    """Change one beat of a storyboard, leaving every other beat as it is.

    The whole plan is checked again, as plan_storyboard would. Beats already
    shot keep their takes. A changed beat of a finished film goes into the
    film with reshoot_beat.
    """
    plan, error = _find_plan(session_id, plan_id)
    if error:
        return error
    assert plan is not None
    fields = boards.StoryBeat.model_fields
    unknown = sorted(key for key in changes if key not in fields)
    if unknown or not changes:
        return {"ok": False, "error": {"type": "unknown_field", "message": f"Not a beat's field: {', '.join(unknown) or 'no changes given'}"},
                "hint": f"A beat has: {', '.join(fields)}."}
    beats = _plan_beats(plan)
    if not 1 <= beat <= len(beats):
        return {"ok": False, "error": {"type": "unknown_beat", "message": f"beat is 1-{len(beats)}"}}
    changed = dict(beats[beat - 1])
    for key, value in changes.items():
        if value is None:
            changed.pop(key, None)
        else:
            changed[key] = value
    # A beat that does not parse is dropped from a plan, takes and all: a
    # press held 10 s (the most is 5) took video 1's tracks beat out of its
    # finished film (skolappar, 2026-11-26). Refuse the change instead.
    _, items = boards.parse_storyboard([changed])
    invalid = [item for item in items if item["category"] == "invalid_beat"]
    if invalid:
        return {"ok": False, "error": {"type": "invalid_beat", "message": "; ".join(item["message"] for item in invalid)},
                "hint": "Nothing was changed: the beat is as it was. Fix the field and edit_beat again."}
    beats[beat - 1] = changed
    result = await plan_storyboard(beats, plan_id=plan["plan_id"], target_seconds=int(plan.get("target_seconds") or 60))
    if not result.get("ok"):
        return result
    attached = store.get_session(plan["session_id"]) if plan.get("session_id") else None
    fixes = [item for item in result["checklist"] if item["severity"] == "fix"]
    if not fixes and attached and attached.get("status") == "finished":
        result["next"] = f"reshoot_beat({plan['session_id']!r}, beat={beat}), then review_session."
    return {**result, "beat": beat, "changed": sorted(changes)}


def fix_count_words(count: int) -> str:
    return "item" if count == 1 else f"{count} items"


async def _shoot_beat(session_id: str, plan: dict, beat: dict, retake: bool,
                      job: ShootJob | None = None) -> dict:
    live = sessions[session_id]
    if job is not None:
        job.beat = {"beat": beat["number"], "label": beat["label"], "shot": beat["shot"]}
    before = store.next_step_index(session_id)
    started = time.monotonic()
    outcome = await boards.run_ops(live, session_id, boards.beat_ops(plan["beats"], beat, retake), _run_action)
    fallback = None
    card = boards.source_card_beat(beat)
    if not outcome["ok"] and outcome["reason"].startswith("focus_covered") and card is not None:
        # The text is on the page, under a dialog or an ad: the take is
        # left out and the beat is shown as a card quoting it. The first
        # Sluss film played 22 s of source beats under a consent dialog.
        covered = outcome["reason"]
        left_out = []
        for step in (store.get_session(session_id) or {}).get("steps", []):
            if step["idx"] >= before and step.get("ok") and not step.get("offscreen"):
                store.edit_step(session_id, step["idx"], hidden=True)
                if step.get("offset_seconds") is not None:
                    left_out.append(float(step["offset_seconds"]))
        # finish renders from the live timeline, not the store.
        live.leave_out(left_out)
        outcome = await boards.run_ops(live, session_id, boards.recipe(card), _run_action)
        fallback = "source_card"
        if outcome["ok"]:
            outcome["notes"] = [f"the page was covered ({covered.removeprefix('focus_covered: ')}): "
                                "shown as a source card quoting it", *outcome.get("notes", [])]
        else:
            outcome["reason"] = f"{covered}; the source card failed too: {outcome['reason']}"
    after = store.next_step_index(session_id)
    recorded = [step for step in (store.get_session(session_id) or {}).get("steps", [])
                if before <= step["idx"] < after]
    visible = [step["idx"] for step in recorded if step.get("ok") and not step.get("offscreen")]
    state = _beat_state(beat)
    state["attempts"].append({
        "steps": [step["idx"] for step in recorded], "visible": visible, "retake": retake,
        "ok": outcome["ok"], **({"reason": outcome["reason"]} if not outcome["ok"] else {}),
        **({"fallback": fallback} if fallback else {}),
    })
    state["status"] = "ok" if outcome["ok"] else "failed"
    state.pop("placed", None)
    store.update_storyboard_beats(plan["plan_id"], plan["beats"])
    report: dict = {"beat": beat["number"], "label": beat["label"], "shot": beat["shot"],
                    "ok": outcome["ok"], "steps": visible, "seconds": round(time.monotonic() - started, 1)}
    if not outcome["ok"]:
        report["reason"] = outcome["reason"]
    if retake:
        report["retake"] = True
    if fallback:
        report["fallback"] = fallback
    if outcome.get("notes"):
        report["notes"] = outcome["notes"]
    if job is not None:
        job.reports.append(report)
        job.beat = None
    return report


def _live_plan(session_id: str, plan_id: str = "") -> tuple[dict | None, dict | None]:
    if session_id not in sessions:
        return None, _unknown_session(session_id)
    if _finishing(session_id):
        return None, _finishing_error(session_id)
    plan = store.get_storyboard(plan_id) if plan_id else store.session_storyboard(session_id)
    if plan is None:
        return None, {
            "ok": False,
            "error": {"type": "no_storyboard",
                      "message": f"No storyboard {plan_id}" if plan_id else f"{session_id} has no storyboard"},
            "hint": "plan_storyboard(beats) checks one and gives its plan_id.",
        }
    if plan.get("session_id") != session_id:
        _attach_storyboard(plan["plan_id"], session_id, plan["beats"])
    fixes = [item for item in plan["checklist"] if item["severity"] == "fix"]
    if fixes:
        return None, {
            "ok": False,
            "error": {"type": "storyboard_not_ready", "message": f"{len(fixes)} checklist item(s) to fix first"},
            "checklist": fixes,
            "hint": f"Correct the beats and plan_storyboard(beats, plan_id={plan['plan_id']!r}) again.",
        }
    return plan, None


def _shoot_next_hint(plan: dict) -> str:
    states = [(beat, _beat_state(beat)) for beat in plan["beats"]]
    if any(state["status"] == "planned" for _, state in states):
        return "Call shoot_storyboard(session_id) again: it continues with the next beat."
    redo = [beat["number"] for beat, state in states if state["status"] in ("failed", "changed")]
    if redo:
        return (f"Retake beat{'s' if len(redo) > 1 else ''} {', '.join(map(str, redo))} with "
                "shoot_beat(session_id, beat=<n>) — fix it with plan_storyboard(plan_id=...) first if the "
                "reason calls for it. Then review_session and finish; after finish, apply_retakes(session_id) "
                "puts every retake where its beat belongs, then rerender(session_id).")
    if any(len(state["attempts"]) > 1 for _, state in states):
        return ("Every beat is shot. review_session, then finish; after finish, apply_retakes(session_id) "
                "puts the retakes in place, then rerender(session_id).")
    return "Every beat is shot. review_session, then finish."


@mcp.tool()
async def shoot_storyboard(
    session_id: str,
    plan_id: Annotated[str, Field(description="The plan to shoot; omit when plan_storyboard attached it to this session.")] = "",
) -> dict:
    """Shoot the storyboard's beats, in order, each with its tested recipe.

    Beats not shot yet are recorded one after another, every narrated step
    waiting for its text first. A call records for a few minutes at most and
    then answers: call again and it carries on with the next beat. A beat that
    fails is reported with its reason and the shoot goes on (a failed login
    stops it: what follows needs the sign-in). Retake a beat with shoot_beat.

    A call answers within about three minutes. A shoot still running then is
    reported with status shooting and the beat it is on: follow it with
    shoot_status(session_id).
    """
    job = shoot_jobs.get(session_id)
    if job is not None and job.running():
        return await _await_shoot(job)
    plan, error = _live_plan(session_id, plan_id)
    if error:
        return error
    assert plan is not None
    shortfall = await _voice_quota_shortfall(session_id, plan)
    if shortfall:
        return shortfall
    sessions[session_id].touch()
    return await _await_shoot(_start_shoot(
        session_id, "storyboard", lambda job: _shoot_storyboard_now(session_id, plan, job)))


async def _voice_quota_shortfall(session_id: str, plan: dict) -> dict | None:
    """Refuse a shoot the ElevenLabs account cannot speak to the end.

    Counts the characters of the beats still to shoot whose line has no clip
    yet in this voice (a reused clip costs nothing), against what the account
    has left. None when it fits, or when ElevenLabs cannot tell.
    """
    session = store.get_session(session_id) or {}
    if (session.get("provider") or "edge") != "elevenlabs":
        return None
    voice = session.get("voice") or ""
    needed = sum(
        len(beat.get("line") or "") for beat in plan["beats"]
        if _beat_state(beat)["status"] == "planned" and (beat.get("line") or "").strip()
        and store.spoken_clip(beat["line"], voice, "elevenlabs") is None
    )
    if not needed:
        return None
    left = await elevenlabs_characters_left()
    if left is None or left >= needed:
        return None
    return {
        "ok": False,
        "error": {"type": "voice_quota",
                  "message": f"ElevenLabs has {left} characters left this period; the beats still to "
                             f"shoot need about {needed}. Nothing was recorded."},
        "hint": "Ask the operator to top up the ElevenLabs plan, or start a session with a voice from "
                "list_voices() on the free Edge provider.",
    }


async def _shoot_storyboard_now(session_id: str, plan: dict, job: ShootJob) -> dict:
    budget = shoot_budget_seconds()
    started = time.monotonic()
    shot: list[dict] = []
    stopped = None
    for beat in plan["beats"]:
        if _beat_state(beat)["status"] != "planned":
            continue
        # At least one beat per call, however slow.
        if shot and time.monotonic() - started > budget:
            stopped = "time"
            break
        report = await _shoot_beat(session_id, plan, beat, retake=False, job=job)
        shot.append(report)
        if not report["ok"] and beat["shot"] == "login":
            stopped = "login"
            break
    states = [_beat_state(beat) for beat in plan["beats"]]
    result: dict = {
        "ok": all(report["ok"] for report in shot) and stopped != "login",
        "plan_id": plan["plan_id"],
        "beats": shot,
        "done": sum(1 for state in states if state["status"] == "ok"),
        "failed": [beat["number"] for beat in plan["beats"] if _beat_state(beat)["status"] == "failed"],
        "to_come": [beat["number"] for beat in plan["beats"] if _beat_state(beat)["status"] == "planned"],
        "next": _shoot_next_hint(plan),
    }
    if stopped == "login":
        result["next"] = ("The sign-in failed, so the beats after it were not shot. Fix it (the secret, "
                          "wait_for_text) and shoot_beat(session_id, beat=<the login beat>), then "
                          "shoot_storyboard(session_id) for the rest.")
    return result


@mcp.tool()
async def shoot_beat(
    session_id: str,
    beat: Annotated[int, Field(description="The beat's number, 1 first, as plan_storyboard and shoot_storyboard report it.")],
) -> dict:
    """Shoot one beat again: a retake, recorded at the end of the session.

    For a beat that failed, or one that shot but should look better. The
    recipe opens the beat's page itself. After finish, apply_retakes(session_id)
    hides the earlier take and plays this one where the beat belongs; then
    rerender. The next beat not shot yet is shot here as itself, not a retake.
    Like shoot_storyboard, a beat still shooting after about three minutes is
    reported with status shooting: follow it with shoot_status(session_id).
    """
    job = shoot_jobs.get(session_id)
    if job is not None and job.running():
        return await _await_shoot(job)
    plan, error = _live_plan(session_id)
    if error:
        return error
    assert plan is not None
    sessions[session_id].touch()
    beats = plan["beats"]
    if not 1 <= beat <= len(beats):
        return {"ok": False, "error": {"type": "unknown_beat", "message": f"beat is 1-{len(beats)}"}}
    target = beats[beat - 1]
    retake = _beat_state(target)["status"] != "planned"
    if not retake and any(_beat_state(other)["status"] == "planned" for other in beats[:beat - 1]):
        return {"ok": False,
                "error": {"type": "beat_not_reached", "message": f"beat {beat} has not been shot yet"},
                "hint": "shoot_storyboard shoots the beats in order; shoot_beat retakes one already shot."}

    async def work(job: ShootJob) -> dict:
        report = await _shoot_beat(session_id, plan, target, retake=retake, job=job)
        return {**report, "next": _shoot_next_hint(plan)}

    return await _await_shoot(_start_shoot(session_id, f"beat {beat}", work))


@mcp.tool()
async def fresh_take(
    session_id: Annotated[str, Field(description="The session to shoot again, finished or not.")],
) -> dict:
    """Shoot a storyboard film again, from its first beat, in a new session.

    After finish, shoot_beat no longer works: a flaw the contact sheet shows
    is mended in the edit, or in a fresh take. This starts the new session
    exactly as the first one was started (size, voice, cards, subtitles,
    mask, colour scheme) and gives it a copy of the storyboard with every beat
    still to shoot, so nothing has to be kept in your own files. Unchanged
    lines reuse their voice clips. The reply lists the beats: to change one,
    plan_storyboard(beats, plan_id=<the new plan_id>) before shooting. The
    earlier session is left as it is.
    """
    stored = store.get_session(session_id)
    if stored is None:
        return _unknown_session(session_id)
    if _shooting(session_id) or _finishing(session_id):
        return {"ok": False, "error": {"type": "session_busy", "message": f"{session_id} is still shooting or rendering"},
                "hint": "shoot_status or finish_status first."}
    plan = store.session_storyboard(session_id)
    if plan is None:
        return {"ok": False, "error": {"type": "no_storyboard", "message": f"{session_id} has no storyboard"},
                "hint": "fresh_take repeats a storyboard film; a film made with act is shot again with start_session."}
    start_args = stored.get("start_args")
    if not start_args:
        return {"ok": False,
                "error": {"type": "no_start_settings",
                          "message": f"{session_id} was started before AgentTake kept a session's settings"},
                "hint": "start_session again with the same settings, then plan_storyboard(beats) and shoot_storyboard."}
    # The signature a film was shot in is a record, not a setting: the fresh
    # take is shot in the house style of today, and records that. The same
    # goes for how many fresh takes it descends from.
    started = await start_session(**{key: value for key, value in start_args.items()
                                     if key not in ("signature", "generation")})
    if not started.get("session_id"):
        return started
    new_id = started["session_id"]
    fresh = store.get_session(new_id) or {}
    store.update_session_start_args(new_id, {**(fresh.get("start_args") or start_args),
                                             "generation": int(start_args.get("generation") or 0) + 1})
    beats = [{**beat, "state": {"status": "planned", "attempts": []}} for beat in plan["beats"]]
    plan_id = uuid.uuid4().hex[:12]
    store.save_storyboard(plan_id, beats, plan["checklist"], plan.get("target_seconds") or 60, new_id)
    _attach_storyboard(plan_id, new_id, beats)
    fields = boards.StoryBeat.model_fields
    result: dict = {
        "ok": True,
        "session_id": new_id,
        "plan_id": plan_id,
        "from_session": session_id,
        "beats": [{key: value for key, value in beat.items() if key in fields and value not in (None, "")}
                  for beat in plan["beats"]],
        "next": "shoot_storyboard(session_id). To change a beat first, plan_storyboard(beats, "
                f"plan_id={plan_id!r}) with the beats above, edited.",
    }
    for key in ("secrets", "warning", "active_sessions"):
        if key in started:
            result[key] = started[key]
    return result


REHEARSE_MAX_BEATS = 6
REHEARSE_MAX_SECONDS = 240.0
REHEARSAL_PREFIX = "rehearsal-"
rehearsal_jobs: dict[str, "FinishJob"] = {}


async def _rehearsal_act(live: Any, action: dict, narration: str) -> tuple[dict, object]:
    """One action of a rehearsal: no voice, no step stored. A line's text is
    still checked for what lies over it, as it is when the beat is shot."""
    parsed = Action.model_validate(action)
    payload, _ = await live.act(parsed, "")
    if narration.strip() and payload.get("ok") and parsed.wait_for_text:
        try:
            payload["focus_cover"] = await live.cover_of(parsed.wait_for_text)
        except Exception:
            payload["focus_cover"] = None
    return payload, None


REHEARSAL_TEXT_CHARS, REHEARSAL_TEXT_BEFORE = 3000, 300


def _page_excerpt(full: str, anchor: str | None, main: str = "") -> str:
    """What a director can read of the page: around the words the beat is
    about, else the page's main content. The start of a page is its navigation
    (a final-test agent could not read a Wikipedia article through it)."""
    at = full.lower().find(" ".join(anchor.split()).lower()) if anchor else -1
    if at >= 0:
        start = max(0, at - REHEARSAL_TEXT_BEFORE)
        return full[start:start + REHEARSAL_TEXT_CHARS]
    return (" ".join(main.split()) or full)[:REHEARSAL_TEXT_CHARS]


async def _rehearse_one(job: "FinishJob", live: Any, beat: dict, send_live: bool, out: Path,
                        plan_beats: list[dict] | None = None, continues: bool = False) -> dict:
    number = beat["number"]
    job.stage = f"beat {number}"
    started = time.monotonic()
    camera = getattr(live, "camera", None)
    if camera is not None:
        # Each beat is framed from wide, as if it were the only one.
        camera.keys.clear()

    async def act(_: str, action: dict, narration: str) -> tuple[dict, object]:
        return await _rehearsal_act(live, action, narration)

    ops = boards.rehearsal_ops(beat, send_live, plan_beats, continues)
    # What the page plays during the beat, on the page's own clock.
    sound_page, sound_since = live.page.url, await page_sound.page_now(live.page)
    outcome = await boards.run_ops(live, job.session_id, ops, act)
    report: dict[str, Any] = {"beat": number, "label": beat["label"], "shot": beat["shot"], "ok": outcome["ok"],
                              "seconds": round(time.monotonic() - started, 1)}
    if beat.get("stays"):
        report["page_state"] = (f"went on from beat {number - 1}, as when shot" if continues else
                                f"brought there first with the presses of the beats before it on {beat['url']}"
                                if plan_beats is not None and boards.page_state_ops(plan_beats, beat) else
                                "opened afresh: the beats before it on this page were not played")
    if not outcome["ok"]:
        report["reason"] = outcome["reason"]
    if outcome.get("notes"):
        report["notes"] = outcome["notes"]
    heard = await page_sound.heard(live.page, sound_since if live.page.url == sound_page else 0.0)
    if heard:
        report["sounds"] = heard
    sound_notes = page_sound.sound_notes(heard)
    if beat.get("sound") and not heard:
        sound_notes.append(f"sound is {beat['sound']}, but the page played nothing during the beat: it would be "
                           "silent. The press that starts the sound has to be one of the beat's taps")
    if sound_notes:
        report["notes"] = [*report.get("notes", []), *sound_notes]
    if beat["shot"] == "live_answer" and not send_live:
        found = bool((await live.form_fields()).get("message"))
        report["not_sent"] = "The prompt was not sent. send_live=true sends it, and it lands in the product's log."
        if outcome["ok"] and not found:
            report.update(ok=False, reason="no message field on the page")
    if beat["shot"] != "login":
        # What the screen shows, also when the beat failed: it says why.
        report["url"] = live.page.url
        full = " ".join((await live.page_text()).split())
        anchor = beat.get("wait_for_text") or beat.get("text") or beat.get("until_text")
        report["page_text"] = _page_excerpt(full, anchor, await live.main_text())
        report["page_text_chars"] = len(full)
        still, frame = await live.frame_preview()
        if still:
            target = out / f"beat-{number}.jpg"
            shutil.move(str(still), target)
            report["still"] = str(target)
            report["camera_frame"] = frame
        keys = [key for key in (camera.keys if camera is not None else []) if key.get("facts")]
        if keys:
            step = {"idx": number, "offset_seconds": keys[-1]["t"], "offscreen": False, "ok": True,
                    "narration_text": beat.get("line") or "-", "action_type": "wait"}
            framed = Camera(camera.width, camera.height, camera.scale, [keys[-1]])
            report["findings"] = [
                {key: value for key, value in finding.items() if key not in ("location", "at_seconds")}
                for finding in checks.shot_findings(framed, [step])
            ]
    return report


# A rehearsal's page is slowed down as a recording slows it: while recording,
# a page's own timers ran every 60-90 ms instead of 16, and a drag that
# passed every rehearsal fell short on camera (Kotten take 3, 2026-11-24).
# 1 turns it off.
def rehearsal_cpu_slowdown() -> float:
    try:
        return max(1.0, float(os.environ.get("REEL_REHEARSAL_CPU_SLOWDOWN", "4")))
    except ValueError:
        return 4.0


async def _slow_down(live: Any, rate: float) -> bool:
    """Slow the rehearsal page's CPU down by ``rate``; False where it cannot."""
    if rate <= 1.0:
        return False
    try:
        cdp = await live.page.context.new_cdp_session(live.page)
        await cdp.send("Emulation.setCPUThrottlingRate", {"rate": rate})
        return True
    except Exception:
        return False


async def _run_rehearsal(job: "FinishJob", beats: list[dict], send_live: bool, size: tuple[int, int],
                         color_scheme: str | None, plan_beats: list[dict] | None = None) -> dict:
    out = output_root() / job.session_id
    live = None
    try:
        for old in output_root().glob(f"{REHEARSAL_PREFIX}*"):
            if old != out:
                shutil.rmtree(old, ignore_errors=True)
        out.mkdir(parents=True, exist_ok=True)
        start = next((beat.get("url") or beat.get("page_url") for beat in beats
                      if str(beat.get("url") or beat.get("page_url") or "").startswith("http")), "about:blank")
        live = await BrowserSession.create(
            start, size[0], size[1], "en-US-JennyNeural", "edge",
            mask_selectors=["input[type=password]", "[data-secret]"], color_scheme=color_scheme, show_pointer=False,
        )
        slowdown = rehearsal_cpu_slowdown()
        slowed = await _slow_down(live, slowdown)
        began = time.monotonic()
        reports: list[dict] = []
        not_reached: list[int] = []
        last_ok: int | None = None
        for beat in beats:
            if time.monotonic() - began > REHEARSE_MAX_SECONDS:
                not_reached.append(beat["number"])
                continue
            if beat["shot"] == "card" and boards.render_card_action(beat) is not None:
                reports.append({"beat": beat["number"], "label": beat["label"], "shot": "card", "ok": True,
                                "seconds": 0.0, "notes": ["a card is drawn by the render: nothing to rehearse"]})
                continue
            report = await _rehearse_one(job, live, beat, send_live, out, plan_beats,
                                         continues=last_ok == beat["number"] - 1)
            reports.append(report)
            last_ok = beat["number"] if report["ok"] else None
        result: dict[str, Any] = {"ok": True, "status": "done", "job_id": job.session_id, "beats": reports}
        if slowed:
            result["cpu_slowdown"] = (f"the page ran {slowdown:g}x slower, as a recording slows it: what works "
                                      "here works on camera")
        if not_reached:
            result["not_reached"] = not_reached
            result["hint"] = f"Out of time after {REHEARSE_MAX_SECONDS:g} s: rehearse the rest in another call."
        return result
    except Exception as exc:  # a job's failure is reported, never lost
        return {"ok": False, "status": "failed", "job_id": job.session_id,
                "error": {"type": "rehearsal_failed", "message": str(exc)}}
    finally:
        if live is not None:
            try:
                await live.abort()
            except Exception:
                pass
            shutil.rmtree(live.directory, ignore_errors=True)


async def _rehearsal_reply(job: "FinishJob") -> CallToolResult:
    assert job.task is not None
    try:
        result = await asyncio.wait_for(asyncio.shield(job.task), FINISH_WAIT_SECONDS)
    except asyncio.TimeoutError:
        return feedback_result({"ok": True, "status": "rehearsing", "job_id": job.session_id, "stage": job.stage,
                                "hint": "Still rehearsing. Call rehearse_status(job_id) until status is done."})
    if result.get("status") == "done":
        result = {**result, "next": "A beat that failed or a finding: change it with plan_storyboard(beats, plan_id) "
                                    "and rehearse it again. Otherwise start_session, then shoot_storyboard."}
    return feedback_result(result, *[beat.get("still") for beat in result.get("beats", [])])


@mcp.tool()
async def rehearse_beats(
    plan_id: Annotated[str, Field(description="The plan_storyboard plan the beats are in.")],
    beats: Annotated[list[int], Field(description="The numbers of the beats to try, six at most: the ones that "
                                                  "depend on a live page. A sign-in before them is done for you.")],
    send_live: Annotated[bool, Field(description="Really send a live_answer's prompt. Off by default: a sent "
                                                 "prompt lands in the product's own log and moves its numbers.")] = False,
    width: int = 1920,
    height: int = 1080,
    color_scheme: Annotated[str | None, Field(description="light or dark, as start_session will have it.")] = None,
) -> CallToolResult:
    """Try beats of a plan in a real browser, without recording anything.

    Each beat runs its own recipe, on the page it will be shot on, also behind
    a sign-in. No voice is spoken and no session is made. For each beat: ok or
    why not, the seconds it took, the address and text the page showed, what
    the frame cut or lost (findings), and a still of the frame. Fix a beat with
    plan_storyboard(beats, plan_id) and try it again before start_session. A
    long rehearsal answers with a job_id: follow it with rehearse_status.
    """
    plan = store.get_storyboard(plan_id)
    if plan is None:
        return feedback_result({"ok": False, "error": {"type": "unknown_plan", "message": f"No storyboard {plan_id}"}})
    if not 1 <= len(beats) <= REHEARSE_MAX_BEATS:
        return feedback_result({"ok": False, "error": {"type": "invalid_beats",
                                                       "message": f"Rehearse 1-{REHEARSE_MAX_BEATS} beats at a time"}})
    known = {beat["number"]: beat for beat in plan["beats"]}
    unknown = [number for number in beats if number not in known]
    if unknown:
        return feedback_result({"ok": False, "error": {"type": "unknown_beat", "message": f"No beat {unknown[0]}: "
                                                       f"this plan has 1-{len(plan['beats'])}"}})
    if sessions or any(job.running() for job in (*finish_jobs.values(), *rehearsal_jobs.values())):
        return feedback_result({"ok": False, "error": {"type": "busy", "message": "A recording, a render or a rehearsal is running"},
                                "hint": "Rehearse before start_session, one at a time."})
    last = max(beats)
    chosen = [beat for beat in plan["beats"]
              if beat["number"] in beats or (beat["shot"] == "login" and beat["number"] < last)]
    job_id = f"{REHEARSAL_PREFIX}{uuid.uuid4().hex[:12]}"
    job = FinishJob(job_id, None, 0, tool="rehearse_beats")
    job.task = asyncio.create_task(_run_rehearsal(job, chosen, send_live, (width, height), color_scheme,
                                                  plan["beats"]))
    rehearsal_jobs[job_id] = job
    return await _rehearsal_reply(job)


@mcp.tool()
async def rehearse_status(
    job_id: Annotated[str, Field(description="The job_id rehearse_beats answered with.")],
) -> CallToolResult:
    """Follow a rehearsal that was still running when it answered."""
    job = rehearsal_jobs.get(job_id)
    if job is None:
        return feedback_result({"ok": False, "error": {"type": "unknown_job", "message": f"No rehearsal {job_id}"}})
    return await _rehearsal_reply(job)


PROBE_PREFIX = "probe-"
PROBE_SECONDS = 150.0
PROBE_STILLS_MAX = 6
# How long probe listens for a sound its presses started to end.
PROBE_SOUND_WAIT_MS = 12000


async def _probe(url: str, presses: list, reads: list[str], wait_for_text: str | None, each: bool,
                 size: tuple[int, int], color_scheme: str | None) -> CallToolResult:
    out = output_root() / f"{PROBE_PREFIX}{uuid.uuid4().hex[:12]}"
    for old in output_root().glob(f"{PROBE_PREFIX}*"):
        shutil.rmtree(old, ignore_errors=True)
    out.mkdir(parents=True, exist_ok=True)
    live = await BrowserSession.create(
        url, size[0], size[1], "en-US-JennyNeural", "edge",
        mask_selectors=["input[type=password]", "[data-secret]"], color_scheme=color_scheme, show_pointer=False,
    )
    try:
        async def act(_: str, action: dict, narration: str) -> tuple[dict, object]:
            return await _rehearsal_act(live, action, narration)

        stills: list[Path] = []
        opened = await boards.run_ops(live, "probe", boards._open(url, wait_for_text), act)
        result: dict[str, Any] = {"ok": opened["ok"], "url": url}
        steps: list[dict] = []
        if not opened["ok"]:
            result["reason"] = opened["reason"]
        else:
            if each:
                still = await scout.gridded_still(live.page, out / "0-opened.jpg")
                if still:
                    stills.append(still)
            for number, press in enumerate(presses, 1):
                done = await boards.run_ops(live, "probe", boards._start([press]), act)
                step: dict[str, Any] = {"press": number, "ok": done["ok"]}
                if not done["ok"]:
                    step["reason"] = done["reason"]
                if each:
                    if reads:
                        step["read"] = await scout.read_values(live.page, reads)
                    mark = scout.press_mark(press)
                    still = await scout.gridded_still(live.page, out / f"{number}-pressed.jpg", [mark] if mark else [])
                    if still:
                        stills.append(still)
                steps.append(step)
                if not done["ok"]:
                    result["ok"] = False
                    break
        if not each:
            marks = [mark for mark in map(scout.press_mark, presses[:len(steps)]) if mark]
            still = await scout.gridded_still(live.page, out / "end.jpg", marks)
            if still:
                stills.append(still)
        if steps:
            result["presses"] = steps
        if reads:
            result["read"] = await scout.read_values(live.page, reads)
        # A sound still playing is heard out, so its length is known.
        await page_sound.wait_quiet(live.page, PROBE_SOUND_WAIT_MS)
        heard = await page_sound.heard(live.page)
        if heard:
            result["sounds"] = heard
            notes = page_sound.sound_notes(heard)
            if notes:
                result["sound_notes"] = notes
        result["now_at"] = live.page.url
        result["elements"] = await scout.elements(live.page)
        result["globals"] = await scout.page_globals(live.page)
        full = " ".join((await live.page_text()).split())
        result["page_text"] = _page_excerpt(full, wait_for_text, await live.main_text())
        result["coordinates"] = ("x and y are fractions of the screen, 0-1 from the top left, as a system beat's "
                                 "start and taps take them; the still's grid marks every tenth, and each press "
                                 "is ringed with its number.")
        result["next"] = ("Probe again with the presses that worked and the next one, until the page shows what "
                          "the line says. Then put them in a system beat: start for the way past a start screen, "
                          "taps for what plays on camera, and a read that turned true as its expect. "
                          "sounds lists what the page played (at: seconds after it opened): a beat's sound "
                          "puts it in the film, first to comment on it after it is heard. "
                          "plan_storyboard, then rehearse_beats.")
        return feedback_result(result, *stills[-PROBE_STILLS_MAX:])
    finally:
        try:
            await live.abort()
        except Exception:
            pass
        shutil.rmtree(live.directory, ignore_errors=True)


@mcp.tool()
async def probe(
    url: Annotated[str, Field(description="The page to scout, http(s).")],
    presses: Annotated[list[str | TapPoint] | None, Field(
        description=f"Up to {scout.PROBE_PRESSES_MAX} presses, in order, as a system beat's start takes them: a "
                    "button's text, or {x, y} fractions of the screen, with to_x, to_y to drag (ms its time)."
    )] = None,
    read: Annotated[list[str] | None, Field(
        description=f"Up to {scout.PROBE_READS_MAX} JavaScript expressions to read in the page after the presses, "
                    "as a beat's expect is read: a game's state (SCENES.bakery.rollDone, Object.keys(SCENES), "
                    "G.scene) or the page's (document.title)."
    )] = None,
    wait_for_text: Annotated[str | None, Field(description="Words to wait for before the first press.")] = None,
    stills: Annotated[Literal["end", "each"], Field(
        description="end: one still after the last press. each: one after the page opens and one after each "
                    "press, with the reads at each step."
    )] = "end",
    width: int = 1440,
    height: int = 810,
    color_scheme: Annotated[str | None, Field(description="light or dark, as start_session will have it.")] = None,
) -> CallToolResult:
    """Scout a page before a film: open it, press, and see where things are.

    Nothing is recorded and no session or plan is needed. The reply has a
    still of the page with a grid of screen fractions and each press ringed
    where it landed, every visible button, link, field and canvas with its
    middle as x, y fractions, the values of the expressions in read, the
    page's globals and its text. A canvas game draws its buttons, so the grid
    is how to find them: probe, look, adjust a press, probe again. The
    fractions are what a system beat's start and taps take, and a read that
    turns true after the presses is the beat's expect.
    """
    if not str(url).startswith(("http://", "https://")):
        return feedback_result({"ok": False, "error": {"type": "invalid_url", "message": "url must be http(s)"}})
    presses, reads = list(presses or []), [expr for expr in (read or []) if str(expr).strip()]
    if len(presses) > scout.PROBE_PRESSES_MAX or len(reads) > scout.PROBE_READS_MAX:
        return feedback_result({"ok": False, "error": {
            "type": "too_many", "message": f"{scout.PROBE_PRESSES_MAX} presses and {scout.PROBE_READS_MAX} reads at most"}})
    if sessions or any(job.running() for job in (*finish_jobs.values(), *rehearsal_jobs.values())):
        return feedback_result({"ok": False, "error": {"type": "busy", "message": "A recording, a render or a rehearsal is running"},
                                "hint": "Probe before start_session, or when it is done."})
    try:
        return await asyncio.wait_for(
            _probe(url, presses, reads, wait_for_text, stills == "each", (width, height), color_scheme), PROBE_SECONDS)
    except asyncio.TimeoutError:
        return feedback_result({"ok": False, "error": {"type": "probe_timeout",
                                                       "message": f"The probe took more than {PROBE_SECONDS:g} s"},
                                "hint": "Fewer presses, or a wait_for_text the page really shows."})
    except Exception as exc:  # a broken browser is reported, never raised
        return feedback_result({"ok": False, "error": {"type": "probe_failed", "message": str(exc)}})


@mcp.tool()
async def shoot_status(session_id: str) -> dict:
    """Follow a shoot that was still running when shoot_storyboard or
    shoot_beat answered.

    Waits for it again, up to about three minutes, then gives status done
    with the result shoot_storyboard or shoot_beat would have given, or
    status shooting with the beat it is on and the beats reported so far.
    """
    job = shoot_jobs.get(session_id)
    if job is None:
        return {"ok": False, "error": {"type": "no_shoot", "message": f"No shoot in {session_id}"},
                "hint": "shoot_storyboard(session_id) starts one."}
    return await _await_shoot(job)


@mcp.tool()
async def apply_retakes(session_id: str) -> dict:
    """After finish: put every retake where its beat belongs.

    For each beat shot more than once, the earlier takes are left out of the
    video and the last one plays in their place. Then call rerender(session_id)
    to cut the video in that order; storyboard shows it.
    """
    session, error = _editable_session(session_id)
    if error:
        return error
    assert session is not None
    plan = store.session_storyboard(session_id)
    if plan is None:
        return {"ok": False, "error": {"type": "no_storyboard", "message": f"{session_id} has no storyboard"}}
    placed, skipped = _place_retakes(session_id, plan)
    result: dict = {"ok": True, "placed": placed}
    if skipped:
        result["skipped"] = skipped
    result["hint"] = ("rerender(session_id) cuts the video in this order; storyboard shows it."
                      if placed else "No retakes to place.")
    return result


def _place_retakes(session_id: str, plan: dict) -> tuple[list[dict], list[dict]]:
    """Hide earlier takes of each retaken beat and play the last where it belongs."""
    placed: list[dict] = []
    skipped: list[dict] = []
    beats = plan["beats"]
    for position, beat in enumerate(beats):
        state = _beat_state(beat)
        attempts = state["attempts"]
        if len(attempts) < 2 or state.get("placed"):
            continue
        last = attempts[-1]
        if not last["ok"] or not last["visible"]:
            skipped.append({"beat": beat["number"], "reason": last.get("reason") or "the retake shows nothing"})
            continue
        earlier = [idx for attempt in attempts[:-1] for idx in attempt["visible"]]
        for idx in earlier:
            store.edit_step(session_id, idx, hidden=True)
        anchor = earlier[0] if earlier else next(
            (b["state"]["attempts"][-1]["visible"][0] for b in beats[position + 1:]
             if b.get("state", {}).get("attempts") and b["state"]["attempts"][-1]["visible"]
             and not b["state"]["attempts"][-1].get("retake")),
            None,
        )
        if anchor is not None:
            steps = (store.get_session(session_id) or {}).get("steps", [])
            at = [step["idx"] for step in store.play_order(steps)].index(anchor)
            for offset, idx in enumerate(last["visible"]):
                store.move_step(session_id, idx, at + offset)
        state["placed"] = True
        placed.append({"beat": beat["number"], "hidden": earlier, "plays": last["visible"],
                       "moved": anchor is not None})
    store.update_storyboard_beats(plan["plan_id"], beats)
    return placed, skipped


async def _shoot_pickup(job: "FinishJob", session: dict, plan: dict, target: dict) -> dict:
    """Shoot one beat in a recording of its own and join it onto the session's."""
    session_id = job.session_id
    directory = Path(session["video_path"]).parent
    args = session.get("start_args") or {}
    start = next((url for url in (target.get("url"), target.get("page_url")) if str(url or "").startswith("http")), "about:blank")
    size = (int(session["output_width"]), int(session["output_height"])) if session.get("output_width") and session.get("output_height") else None
    state = _beat_state(target)
    status, before = state["status"], store.next_step_index(session_id)
    report: dict | None = None
    live = await BrowserSession.create(
        start, int(args.get("width") or 1920), int(args.get("height") or 1080), session["voice"], session.get("provider", "edge"),
        size, None, mask_selectors=args.get("mask") or ["input[type=password]", "[data-secret]"],
        color_scheme=args.get("color_scheme"), show_pointer=bool(args.get("show_pointer", False)),
    )
    sessions[session_id] = live
    try:
        job.stage = "shooting"

        async def act(_: str, action: dict, narration: str) -> tuple[dict, object]:
            return await _rehearsal_act(live, action, narration)

        # A sign-in before the beat, as the film had: nothing of it is kept.
        for beat in plan["beats"]:
            if beat["shot"] == "login" and beat["number"] < target["number"]:
                signed_in = await boards.run_ops(live, session_id, boards.recipe(beat, retake=True), act)
                if not signed_in["ok"]:
                    report = {"beat": target["number"], "ok": False, "reason": f"the sign-in failed: {signed_in['reason']}"}
                    break
        if report is None:
            report = await _shoot_beat(session_id, plan, target, retake=True)
            # The recording has to outlast the line, or its last frame is
            # frozen under the end of it: the recording stops right after the
            # beat here, where a film's next beat would have kept it going.
            spoken = [float(step.get("narration_duration") or 0.0) for step in (store.get_session(session_id) or {}).get("steps", [])
                      if step["idx"] >= before and (step.get("narration_text") or "").strip()]
            if report["ok"] and spoken:
                await asyncio.sleep(min(spoken[-1] + PICKUP_TAIL_SECONDS, 40.0))
    finally:
        sessions.pop(session_id, None)
        await live.abort()
    if not report["ok"]:
        # The film stands as it was: nothing of the failed pickup is kept.
        store.delete_steps_from(session_id, before)
        if state["attempts"] and (state["attempts"][-1].get("steps") or [-1])[0] >= before:
            state["attempts"].pop()
        state["status"] = status
        store.update_storyboard_beats(plan["plan_id"], plan["beats"])
        shutil.rmtree(live.directory, ignore_errors=True)
        return {"ok": False, "status": "failed", "beat": target["number"],
                "error": {"type": "reshoot_failed", "message": report.get("reason") or "the beat failed"},
                "hint": "The film is unchanged. Fix the beat with plan_storyboard(beats, plan_id) and try it with rehearse_beats."}
    job.stage = "joining"
    picked = Path(live.directory)
    offset = await asyncio.to_thread(pickup.join_recordings, directory / "screen.mp4", picked / "screen.mp4")
    store.shift_steps(session_id, before, offset)
    await asyncio.to_thread(pickup.take_in, directory, picked, offset, getattr(live, "camera", None))
    shutil.rmtree(picked, ignore_errors=True)
    job.stage = "rendering"
    placed, _ = _place_retakes(session_id, plan)
    current = store.get_session(session_id)
    assert current is not None
    result = await _rerender(job, current, None, None, None, None)
    if result.get("ok"):
        result["next"] = "review_session(session_id): its verdict says whether the film is ready."
    return {**result, "beat": target["number"], "take": len(state["attempts"]), "placed": placed}


async def _run_pickup(job: "FinishJob", session: dict, plan: dict, target: dict) -> dict:
    try:
        return await _shoot_pickup(job, session, plan, target)
    except Exception as exc:  # a job's failure is reported, never lost
        return {"ok": False, "status": "failed", "error": {"type": "reshoot_failed", "message": str(exc)}}


@mcp.tool()
async def reshoot_beat(
    session_id: str,
    beat: Annotated[int, Field(description="The beat's number, as plan_storyboard reports it.")],
) -> dict:
    """Shoot one beat of a finished film again and cut the film with it.

    Change the beat first with edit_beat if it needs changing, and try it
    with rehearse_beats. Only this beat is recorded, a
    sign-in before it is done for you, unchanged lines reuse their voice, and
    the other beats stay exactly as they are. If the beat fails, the film is
    left as it was. A beat gets three takes in all. It answers like finish:
    follow finish_status while status is rendering, then review_session.
    """
    job = finish_jobs.get(session_id)
    if job is not None and job.running():
        return await _await_finish(job)
    session, error = _editable_session(session_id)
    if error:
        return error
    assert session is not None
    plan = store.session_storyboard(session_id)
    if plan is None:
        return {"ok": False, "error": {"type": "no_storyboard", "message": f"{session_id} has no storyboard"}}
    target = next((candidate for candidate in plan["beats"] if candidate["number"] == beat), None)
    if target is None:
        return {"ok": False, "error": {"type": "unknown_beat", "message": f"beat is 1-{len(plan['beats'])}"}}
    if target["shot"] == "login" or (target["shot"] == "card" and boards.render_card_action(target) is not None):
        return {"ok": False, "error": {"type": "nothing_to_reshoot", "message": f"a {target['shot']} has no footage in the film"},
                "hint": "A card is changed with edit_cards, then rerender."}
    if len(_beat_state(target)["attempts"]) >= MAX_BEAT_TAKES:
        return {"ok": False, "error": {"type": "reshoot_limit", "message": f"beat {beat} has had {MAX_BEAT_TAKES} takes"},
                "hint": "Report it: more is a person's call."}
    if not (Path(session["video_path"]).parent / "screen.mp4").is_file():
        return {"ok": False, "error": {"type": "recording_missing", "message": "The session's recording was pruned"},
                "hint": "fresh_take(session_id) shoots the film again."}
    if sessions or any(other.running() for other in (*finish_jobs.values(), *rehearsal_jobs.values())):
        return {"ok": False, "error": {"type": "busy", "message": "A recording, a render or a rehearsal is running"},
                "hint": "Try again when it is done."}
    job = FinishJob(session_id, Path(session["video_path"]).parent, 0, tool="reshoot_beat")
    job.task = asyncio.create_task(_run_pickup(job, session, plan, target))
    finish_jobs[session_id] = job
    return await _await_finish(job)


async def _run_purge(job: "FinishJob", session: dict, plan: dict) -> dict:
    try:
        directory = Path(session["video_path"]).parent
        job.stage = "blanking"
        result = await asyncio.to_thread(retention.purge_replaced_takes, job.session_id, session.get("steps", []), plan, directory)
        return {**result, "next": "review_session(session_id). The film is unchanged."}
    except Exception as exc:  # a job's failure is reported, never lost
        return {"ok": False, "status": "failed", "error": {"type": "purge_failed", "message": str(exc)}}


@mcp.tool()
async def purge_replaced_takes(
    session_id: str,
    confirm: Annotated[bool, Field(description="true removes them for good.")] = False,
) -> dict:
    """Remove what a replaced take left behind, for good.

    A retake leaves the earlier take in the recording, and in the page text,
    voice clips and screenshots beside it. When the earlier take showed
    something it must not, this paints it black in the recording and deletes
    the rest. The film is not touched. After it those takes cannot come back.
    Answers like finish: follow finish_status while status is rendering.
    """
    job = finish_jobs.get(session_id)
    if job is not None and job.running():
        return await _await_finish(job)
    session, error = _editable_session(session_id)
    if error:
        return error
    assert session is not None
    plan = store.session_storyboard(session_id)
    if plan is None:
        return {"ok": False, "error": {"type": "no_storyboard", "message": f"{session_id} has no storyboard"}}
    if not confirm:
        indexes, ranges = retention.replaced_takes(session.get("steps", []), plan)
        return {"ok": False, "reason": "confirmation_required", "steps": len(indexes), "stretches": len(ranges),
                "hint": "purge_replaced_takes(session_id, confirm=True) removes them for good."}
    if sessions or any(other.running() for other in (*finish_jobs.values(), *rehearsal_jobs.values())):
        return {"ok": False, "error": {"type": "busy", "message": "A recording, a render or a rehearsal is running"},
                "hint": "Try again when it is done."}
    job = FinishJob(session_id, Path(session["video_path"]).parent, 0, tool="purge_replaced_takes")
    job.task = asyncio.create_task(_run_purge(job, session, plan))
    finish_jobs[session_id] = job
    return await _await_finish(job)


def director_guide_text() -> str:
    """docs/storyboard.md: in the checkout, or next to the app in the image."""
    for candidate in (Path(__file__).resolve().parent.parent / "docs" / "storyboard.md",
                      Path.cwd() / "docs" / "storyboard.md"):
        if candidate.is_file():
            handbook = candidate.read_text(encoding="utf-8")
            break
    else:
        handbook = "The director handbook (docs/storyboard.md) is not installed with this AgentTake."
    # The house style comes last: the director reads the shot menu and the
    # rules, then the voice this instance's films speak in.
    return handbook.rstrip() + "\n\n" + signature.guide_section(signature.current())


@mcp.tool()
async def director_guide() -> str:
    """The director handbook for storyboards: the shot menu, a 60-second story
    template and the rules (a source for every claim, headlines and short
    quotes only, never a synthetic real person), and this instance's house
    style: the voice to write in. Read it before plan_storyboard."""
    return director_guide_text()


@mcp.tool()
async def get_signature() -> dict:
    """This instance's signature: the house style every film it makes carries
    (colours, type, the closing card's sign-off and AI label, the house voice,
    the rules narration is written by) with its version and changelog. The
    director does not choose a look; it writes in this voice. A film records
    the signature version it was shot with."""
    current = signature.current()
    _, problems = signature.load()
    result = current.to_dict()
    result["path"] = str(signature.signature_path())
    result["is_default"] = current.is_default
    if problems:
        result["problems"] = problems
    return result


@mcp.tool()
async def set_signature(
    document: Annotated[
        dict,
        Field(description="The whole signature as JSON: name, accent, ink (empty: the accent), paper, "
                          "display_font, text_font, mono_font (fontconfig family names), cards (footage or solid), "
                          "marks, graphics (the look of callouts and lower thirds: label, ink, paper or bare), "
                          "signature_line, ai_label, voice, tone (a list of writing rules). Keys left out keep "
                          "the default."),
    ],
    note: Annotated[
        str,
        Field(description="What changed and why, for the changelog: one line."),
    ] = "",
) -> dict:
    """Replace this instance's signature. The version goes up by one and the
    note joins the changelog, so films shot before and after can be told
    apart. A colour or font that does not parse keeps its default and is named
    under problems; the save still happens. The owner's tool: an agent that
    finds friction with the look files it with submit_backlog(category="signature")
    instead."""
    saved, problems = signature.save(document, note)
    result = saved.to_dict()
    result["path"] = str(signature.signature_path())
    if problems:
        result["problems"] = problems
    return result


@mcp.prompt(name="storyboard", description="How to write a storyboard AgentTake shoots: the shot menu, a 60-second template, the rules")
def storyboard_prompt() -> str:
    return director_guide_text()


@mcp.tool()
async def assert_visible(session_id: str, text: str) -> dict:
    """Check for visible text without recording a storyboard step."""
    _touch(session_id)
    session = sessions.get(session_id)
    if session is None:
        return {
            "ok": False,
            "error": {
                "type": "unknown_session",
                "message": f"Unknown session_id: {session_id}",
            },
        }
    return await session.assert_visible(text)


@mcp.tool()
async def get_status(session_id: str) -> dict:
    """Return recording progress and an estimated final video length.

    With beats planned at start_session, also which are recorded and which
    are still to come.
    """
    _touch(session_id)
    session = sessions.get(session_id)
    if session is not None:
        status = session.status()
    else:
        status = store.get_status(session_id)
        if status is None:
            raise KeyError(f"Unknown session_id: {session_id}")
    stored = store.get_session(session_id)
    if stored and stored.get("beats"):
        comparison = checks.compare_beats(stored["beats"], stored.get("steps", []))
        status["beats"] = {
            "planned": comparison["planned"],
            "recorded_in_order": comparison["in_order"],
            "to_come": [beat["label"] for beat in comparison["missing"]],
            "out_of_order": [beat["label"] for beat in comparison["out_of_order"]],
        }
    return status


@mcp.tool()
async def list_sessions(limit: int = 20) -> list[dict]:
    """List recent recording sessions with token-free start URLs."""
    sessions_found = store.list_sessions(limit)
    for session in sessions_found:
        session["start_url"] = sanitize_public_url(session.get("start_url"))
        if session.get("video_url"):
            session["video_url"] = public_video_url(session["id"]) or session["video_url"]
    return sessions_found


@mcp.tool()
async def get_session(session_id: str) -> dict:
    """Return a durable session and its ordered storyboard steps."""
    session = store.get_session(session_id)
    if session is None:
        raise KeyError(f"Unknown session_id: {session_id}")
    if session.get("video_url"):
        session["video_url"] = public_video_url(session_id) or session["video_url"]
    return session


@mcp.tool()
async def begin_shot(
    session_id: str,
    shot_id: str,
    intent: str,
    framing: Annotated[
        str,
        Field(description="How much of the page the shot shows: wide, medium or close.",
              json_schema_extra={"enum": list(FRAMINGS)}),
    ],
    zoom: Annotated[
        float | None,
        Field(description="Overrides the framing's zoom: 1 (whole page) to 2.5. Kept as given: a focus_ref "
                          "element too big for it is centred, not shown whole."),
    ] = None,
    focus_ref: str | None = None,
    focus_text: str | None = None,
    move_seconds: Annotated[
        float | None,
        Field(description="How long the camera move takes: 0.2 (a snap) to 3 (a slow drift), or 0 for a cut "
                          "to the framing. Default 1. Keep it under half the line it plays under."),
    ] = None,
) -> dict:
    """Declare a director storyboard shot, and move the camera for it.

    wide shows the whole page; medium pushes in 1.5x and close 2x on focus_ref
    or focus_text. The move eases in over a second from the shot's next step.
    """
    _touch(session_id)
    if store.get_session(session_id) is None:
        return {"ok": False, "error": {"type": "unknown_session", "message": session_id}}
    framing = framing.strip().lower()
    if framing not in FRAMINGS:
        # Describe the shot in intent; framing is one of three words.
        return {
            "ok": False,
            "error": {"type": "invalid_framing", "message": framing},
            "hint": f"framing is one of {', '.join(FRAMINGS)}; put the description in intent.",
        }
    if zoom is not None and not 1.0 <= zoom <= MAX_ZOOM:
        return {
            "ok": False,
            "error": {"type": "invalid_zoom", "message": f"zoom must be 1-{MAX_ZOOM:g}"},
            "hint": "zoom is the camera: 1 is the whole page. To shrink the page itself, use the set_zoom action.",
        }
    if not intent.strip() or not shot_id.strip():
        return {"ok": False, "error": {"type": "invalid_shot", "message": "shot_id and intent are required"}}
    try:
        shot = store.begin_shot(
            session_id, shot_id.strip(), intent.strip(), framing, zoom,
            focus_ref.strip() if focus_ref else None,
            focus_text.strip() if focus_text else None,
        )
    except Exception as exc:
        return {"ok": False, "error": {"type": "shot_error", "message": str(exc)}}
    result: dict = {"ok": True, "shot": shot}
    live = sessions.get(session_id)
    if live is not None:
        result.update(await live.set_shot(
            framing, zoom,
            focus_ref.strip() if focus_ref else None,
            focus_text.strip() if focus_text else None,
            move_seconds,
            # A zoom the director gave is the zoom: an element too big for it
            # is centred, not the zoom lowered until it fits.
            keep_zoom=zoom is not None,
        ))
    return result


@mcp.tool()
async def preview_shot(session_id: str) -> CallToolResult:
    """See the frame the next shot will show, before you record the beat.

    After begin_shot: a still of exactly what the camera will frame (zoom,
    clamping and all), cut from the live page. Without a pending shot, the
    current frame. Check that the detail your line names is in it.
    """
    _touch(session_id)
    live = sessions.get(session_id)
    if live is None:
        return feedback_result(_unknown_session(session_id))
    if _shooting(session_id):
        return feedback_result(_shooting_error(session_id))
    try:
        still, frame = await live.frame_preview()
    except Exception as exc:
        return feedback_result({"ok": False, "error": {"type": "preview_failed", "message": str(exc)}})
    return feedback_result({"ok": True, "camera_frame": frame, "pending_shot": live.pending_shot is not None}, still)


@mcp.tool()
async def storyboard(session_id: str) -> CallToolResult:
    """The finished video as a contact sheet: one still per part, with where
    it starts and how long it lasts.

    Read it after finish or rerender to see your film the way a viewer will:
    a part that holds too long, a push-in that missed, a beat with no
    picture change. Parts are numbered; each step part names its step and
    its line.
    """
    session = store.get_session(session_id)
    if session is None or not session.get("video_path"):
        return feedback_result({"ok": False, "error": {"type": "not_finished", "message": "Finish the session first"}})
    directory = Path(session["video_path"]).parent
    parts = read_storyboard(directory)
    if not parts:
        return feedback_result({
            "ok": False,
            "error": {"type": "no_storyboard", "message": "This video was rendered before storyboards existed."},
            "hint": "rerender(session_id) builds one.",
        })
    visible = [s for s in session.get("steps", []) if s.get("offset_seconds") is not None and not s.get("offscreen")]
    rows = []
    for number, part in enumerate(parts):
        row = {"part": number, "kind": part["kind"], "start": part["start"], "duration": part["duration"]}
        if part["kind"] == "step" and part.get("step") is not None and part["step"] < len(visible):
            step = visible[part["step"]]
            row.update({"step": step["idx"], "action": step.get("action_type"),
                        "narration": (step.get("narration_text") or "")[:100]})
        if part["duration"] > 8:
            row["note"] = "holds over 8 s — is something changing on screen?"
        rows.append(row)
    sheet = await asyncio.to_thread(_contact_sheet, directory, parts)
    return feedback_result({"ok": True, "duration": session.get("duration_seconds"), "parts": rows}, sheet)


def _contact_sheet(directory: Path, parts: list[dict]) -> Path | None:
    """Tile the storyboard stills, each labelled with its part number and times."""
    frames_dir = directory / STORYBOARD_DIR
    labelled = []
    for number, part in enumerate(parts):
        if not part.get("frame") or not (frames_dir / part["frame"]).is_file():
            continue
        label = f"{number}  {part['start']:.1f}s  +{part['duration']:.1f}s"
        out = frames_dir / f"label-{number:03d}.jpg"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-i", str(frames_dir / part["frame"]),
             "-vf", (f"scale=320:180,drawbox=x=0:y=0:w=iw:h=26:color=black@0.65:t=fill,"
                     f"drawtext=fontfile={FONT_PATH}:text='{label}':fontcolor=white:fontsize=15:x=8:y=5"),
             str(out)],
            check=False,
        )
        if out.is_file():
            labelled.append(out)
    if not labelled:
        return None
    columns = 4
    rows = (len(labelled) + columns - 1) // columns
    listing = frames_dir / "labels.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in labelled))
    sheet = frames_dir / "sheet.jpg"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
         "-vf", f"tile={columns}x{rows}:padding=4:color=0x0d111a", "-frames:v", "1", "-q:v", "4", str(sheet)],
        check=False,
    )
    for path in labelled:
        path.unlink(missing_ok=True)
    listing.unlink(missing_ok=True)
    return sheet if sheet.is_file() else None


CONTACT_SHEET_NAME = "contact-sheet.jpg"


@mcp.tool()
async def contact_sheet(
    session_id: str,
    every_seconds: Annotated[
        float,
        Field(description="One frame every this many seconds (default 2, at least 0.5). A long "
                          "film is spaced out to at most 96 frames; the reply says the interval used."),
    ] = 2,
) -> CallToolResult:
    """The whole finished video as one picture: a frame every few seconds,
    six to a row, each stamped with its time.

    The reply carries the picture itself, scaled down, and the URL of the
    full-size one. Look at it before you share the film: a blank page under a
    line, a menu left open, a beat that never happened all show at a glance
    — storyboard has one still per part and can miss what happens inside a
    part.
    """
    session = store.get_session(session_id)
    if session is None:
        return feedback_result(_unknown_session(session_id))
    video_path_value = session.get("video_path")
    if not video_path_value or not Path(video_path_value).is_file():
        return feedback_result({"ok": False, "error": {"type": "not_finished", "message": "Finish the session first"}})
    video = Path(video_path_value)
    # The file's own length: the stored one can fall short of it (80.1 s
    # stored, 83 s in the file, for the last Nordbrygg take), and a sheet one
    # row short drops the film's last frames.
    try:
        duration = await asyncio.to_thread(probe_duration, video)
    except Exception:
        duration = float(session.get("duration_seconds") or 0.0)
    frames_dir = video.parent / STORYBOARD_DIR
    frames_dir.mkdir(exist_ok=True)
    sheet = frames_dir / CONTACT_SHEET_NAME
    layout = await asyncio.to_thread(checks.write_contact_sheet, video, sheet, duration, every_seconds)
    if layout is None:
        return feedback_result({"ok": False, "error": {"type": "contact_sheet_failed", "message": "ffmpeg could not tile the video"}})
    base = os.environ.get("REEL_PUBLIC_BASE_URL", "").rstrip("/")
    # The version keeps a viewer from showing the sheet of an earlier render.
    url = f"{base}/videos/{session_id}/{STORYBOARD_DIR}/{CONTACT_SHEET_NAME}?v={int(sheet.stat().st_mtime)}"
    small = await asyncio.to_thread(checks.write_small_sheet, sheet, frames_dir / f"small-{CONTACT_SHEET_NAME}")
    return feedback_result({"ok": True, "url": url, "path": str(sheet), "duration": round(duration, 2), **layout,
                            "next": "Go through it beat by beat against your lines. Then review_session's verdict."}, small)


@mcp.tool()
async def edit_step(
    session_id: str,
    index: Annotated[int, Field(description="The step's index, as storyboard and get_session list it.")],
    hidden: Annotated[bool | None, Field(description="true leaves the step out of the video; false brings it back.")] = None,
    hold_seconds: Annotated[float | None, Field(description="Hold the step at least this long (0-20 s): a still beat after a result.")] = None,
    speed: Annotated[float | None, Field(description="1 plays it as recorded; 2-16 shows all its footage until the next step as a labelled time-lapse.")] = None,
    position: Annotated[int | None, Field(description="The step's place in the video, 0 first: it plays there and the steps from there on move down one. A beat recorded at the end of the session moves to where it belongs; its camera moves and glide go with it.")] = None,
) -> dict:
    """Edit one beat of a finished video without recording it again.

    Leave a stray step out, hold a result a little longer, turn a wait into
    a time-lapse, or move a beat recorded late to where it belongs — then
    call rerender to cut the video again. Use storyboard to find the step
    and to see the result.
    """
    session, error = _editable_session(session_id)
    if error:
        return error
    if hold_seconds is not None and not 0 <= hold_seconds <= 20:
        return {"ok": False, "error": {"type": "invalid_edit", "message": "hold_seconds is 0-20"}}
    if speed is not None and not 1 <= speed <= 16:
        return {"ok": False, "error": {"type": "invalid_edit", "message": "speed is 1-16"}}
    if position is not None and not 0 <= position < len(session["steps"]):
        return {"ok": False, "error": {"type": "invalid_edit",
                                       "message": f"position is 0-{len(session['steps']) - 1}"}}
    plan = store.session_storyboard(session_id)
    purged = {int(idx) for beat in (plan or {}).get("beats", []) for attempt in beat.get("state", {}).get("attempts") or []
              if attempt.get("purged") for idx in attempt.get("steps") or []}
    if hidden is False and index in purged:
        return {"ok": False, "error": {"type": "invalid_edit", "message": f"Step {index} was removed with purge_replaced_takes."}}
    step = store.edit_step(session_id, index, hidden, hold_seconds, speed)
    if step is None:
        return {"ok": False, "error": {"type": "unknown_step", "message": f"No step {index}"}}
    result = {"ok": True, "step": {k: step.get(k) for k in ("idx", "action_type", "offscreen", "annotation_seconds", "speed")},
              "hint": "Call rerender(session_id) to cut the video with this edit; storyboard shows the result."}
    if position is not None:
        order = store.move_step(session_id, index, position) or []
        result["step"]["position"] = order.index(index)
        # The whole play order, by step index, so the next move can be
        # counted from it.
        result["order"] = order
    return result


@mcp.tool()
async def verify_shot(
    session_id: str,
    shot_id: str,
    verified: bool,
    verification_note: str = "",
) -> dict:
    """Record whether a storyboard shot met its teaching criterion."""
    _touch(session_id)
    try:
        stored = store.get_shot(session_id, shot_id.strip())
        if stored is None:
            raise ValueError(f"unknown shot: {shot_id}")
        note = verification_note.strip()
        # The live page says something only about the shot being recorded
        # now. Checked for an earlier shot, it failed whenever the director
        # had moved on to another page, and the only way to pass was to go
        # back — which put the detour in the video (2026-10-09).
        shots_so_far = (store.get_session(session_id) or {}).get("shots", [])
        is_current = bool(shots_so_far) and shots_so_far[-1]["shot_id"] == shot_id.strip()
        if verified and stored.get("focus_text") and is_current:
            live = sessions.get(session_id)
            if live is not None:
                visible = await live.assert_visible(stored["focus_text"])
                if not visible.get("visible"):
                    verified = False
                    note = note or f"Focus text not visible: {stored['focus_text']}"
        shot = store.verify_shot(session_id, shot_id.strip(), verified, note)
    except ValueError as exc:
        return {"ok": False, "error": {"type": "shot_not_found", "message": str(exc)}}
    return {"ok": True, "shot": shot}


def pending_shots(session: dict | None) -> list[dict]:
    """Return storyboard shots that are not explicitly verified."""
    if not session:
        return []
    return [shot for shot in session.get("shots", []) if shot.get("status") != "verified"]


def _editable_session(session_id: str) -> tuple[dict | None, dict | None]:
    session = store.get_session(session_id)
    if session is None:
        return None, {
            "ok": False,
            "error": {
                "type": "unknown_session",
                "message": f"Unknown session_id: {session_id}",
            },
        }
    if _finishing(session_id):
        # A rerender reads the lines when it starts and stores them as it
        # goes: an edit made meanwhile would be lost.
        return None, {
            "ok": False,
            "error": {"type": "session_busy", "message": f"{session_id} is still rendering"},
            "hint": "finish_status(job_id) until it is done, then edit and rerender.",
        }
    video_path = Path(session["video_path"]) if session.get("video_path") else None
    if _render_failed(session):
        # Its render failed but the recording is kept: edits and rerender
        # make the video (see _keep_for_rerender).
        return session, None
    if session["status"] != "finished" or video_path is None or not video_path.is_file():
        return None, {
            "ok": False,
            "error": {
                "type": "session_not_finished",
                "message": "Narration editing requires a finished session with a video.",
            },
            # The clips of a live take are already laid into its timeline;
            # an edit belongs to the finished video, where rerender re-times it.
            "hint": "Call finish first, then update_step_narration for each line and rerender once.",
        }
    return session, None


@mcp.tool()
async def update_step_narration(
    session_id: str,
    index: int,
    narration: str,
    voice: str | None = None,
) -> dict:
    """Change one line of a finished video; rerender then speaks it.

    The line is also written into the session's storyboard, so a fresh_take
    starts from it: in_storyboard says whether it was.
    """
    session, error = _editable_session(session_id)
    if error:
        return error
    if index < 0 or index >= len(session["steps"]):
        return {
            "ok": False,
            "error": {
                "type": "step_not_found",
                "message": f"Unknown step index: {index}",
            },
        }
    updated = store.update_step_narration(
        session_id, index, narration.strip(), voice.strip() if voice else None
    )
    kept = bool(narration.strip()) and _keep_in_storyboard(session_id, index, line=narration.strip())
    return {"ok": True, "step": updated, "in_storyboard": kept, "next": "rerender(session_id) speaks the line."}


BRANDING_FIELDS = ("title", "subtitle", "cta_text", "cta_url")


def _cards_report(session_id: str, session: dict) -> dict:
    directory = Path(session["video_path"]).parent
    steps = {round(float(step["offset_seconds"]), 3): step["idx"] for step in session.get("steps", [])
             if step.get("action_type") == "card" and step.get("offset_seconds") is not None}
    return {
        "cards": [{"card": number, "step": steps.get(round(float(card["offset"]), 3)),
                   "text": card["text"], "background": card.get("background") or "brand"}
                  for number, card in enumerate(read_cards(directory))],
        **{field: session.get(field) or "" for field in BRANDING_FIELDS},
    }


@mcp.tool()
async def edit_cards(
    session_id: str,
    card: Annotated[int | None, Field(description="Which mid-film card to change, from 0, as the reply lists them.")] = None,
    text: Annotated[str | None, Field(description="The card's new text: one or two lines, 140 characters at most.")] = None,
    background: Annotated[str | None, Field(description="The card's new background: brand, blur or a hex colour such as #0b1320.")] = None,
    title: Annotated[str | None, Field(description="The title card's text. An empty string leaves the title card out.")] = None,
    subtitle: Annotated[str | None, Field(description="The small line under the title.")] = None,
    cta_text: Annotated[str | None, Field(description="The closing card's words.")] = None,
    cta_url: Annotated[str | None, Field(description="The closing card's address, and its QR code.")] = None,
) -> dict:
    """See or change the cards of a finished video.

    With only session_id it lists them: every mid-film card, the title and
    the closing card. A change goes into the session's storyboard and start
    settings as well, so a fresh_take carries it. Call rerender to cut the
    video with it. To change what is spoken over a card, use
    update_step_narration.
    """
    session, error = _editable_session(session_id)
    if error:
        return error
    assert session is not None
    directory = Path(session["video_path"]).parent
    branding = {field: value.strip() for field, value in
                (("title", title), ("subtitle", subtitle), ("cta_text", cta_text), ("cta_url", cta_url))
                if value is not None}
    if branding.get("cta_url") and not re.fullmatch(r"https?://\S+", branding["cta_url"]):
        return {"ok": False, "error": {"type": "invalid_edit", "message": "cta_url is an http(s) address"}}
    in_storyboard: bool | None = None
    if card is None and (text is not None or background is not None):
        return {"ok": False, "error": {"type": "invalid_edit", "message": "Say which card: card=0 is the first"},
                **_cards_report(session_id, session)}
    if card is not None:
        cards = read_cards(directory)
        if not 0 <= card < len(cards):
            return {"ok": False, "error": {"type": "unknown_card", "message": f"No card {card}: this film has {len(cards)}"},
                    **_cards_report(session_id, session)}
        if text is None and background is None:
            return {"ok": False, "error": {"type": "invalid_edit", "message": "Give the card a new text or background"}}
        changes: dict[str, str] = {}
        if text is not None:
            cleaned = clean_card_text(text)
            if not cleaned or len(cleaned) > CARD_TEXT_MAX:
                return {"ok": False, "error": {"type": "invalid_edit",
                                               "message": f"A card's text is 1-{CARD_TEXT_MAX} characters: one or two lines"}}
            changes["text"] = cleaned
        if background is not None:
            colour = card_background(background)
            if colour is None:
                return {"ok": False, "error": {"type": "invalid_edit",
                                               "message": "A card's background is brand, blur or a hex colour such as #0b1320"}}
            changes["background"] = colour
        offset = round(float(cards[card]["offset"]), 3)
        change_card(directory, offset, **changes)
        step = next((step["idx"] for step in session.get("steps", [])
                     if step.get("action_type") == "card" and step.get("offset_seconds") is not None
                     and round(float(step["offset_seconds"]), 3) == offset), None)
        in_storyboard = step is not None and _keep_in_storyboard(session_id, step, **changes)
    if branding:
        store.update_session_branding(session_id, branding)
        if session.get("start_args"):
            store.update_session_start_args(session_id, {**session["start_args"], **branding})
    changed = card is not None or bool(branding)
    current = store.get_session(session_id) or session
    result: dict = {"ok": True, **_cards_report(session_id, current)}
    if in_storyboard is not None:
        result["in_storyboard"] = in_storyboard
    result["hint"] = ("Call rerender(session_id) to cut the video with this."
                      if changed else "edit_cards(session_id, card=0, text=...) changes a card.")
    return result


@mcp.tool()
async def set_watch_page(
    session_id: str,
    title: Annotated[
        str | None,
        Field(description="The title the watch page and every shared link show, e.g. 'AgentHotel — your agents, always on'. Does not touch the video's title card."),
    ] = None,
    description: Annotated[
        str | None,
        Field(description="One or two sentences under the title in a link preview on LinkedIn, X or Slack."),
    ] = None,
    poster_at_seconds: Annotated[
        float | None,
        Field(description="The moment in the video the preview image is taken from. Default: a third of the way in. Pick a frame where the product is on screen and readable."),
    ] = None,
) -> dict:
    """Set what a finished video's public watch page and its link previews show.

    The preview image is made from the video itself: the chosen frame,
    1200x630, fitted over a blurred copy of itself so any aspect ratio fills
    the card. Nothing is re-rendered. Returns the watch URL and the poster URL;
    look at the poster before sharing.
    """
    session, error = _editable_session(session_id)
    if error:
        return error
    if poster_at_seconds is not None and poster_at_seconds < 0:
        return {"ok": False, "error": {"type": "invalid_argument", "message": "poster_at_seconds must be 0 or more"}}
    store.update_watch_page(
        session_id,
        page_title=title.strip() if title is not None else None,
        page_description=description.strip() if description is not None else None,
        poster_at=poster_at_seconds,
    )
    session = store.get_session(session_id)
    poster = await asyncio.to_thread(ensure_poster, session, poster_at_seconds is not None)
    base = os.environ.get("REEL_PUBLIC_BASE_URL", "").rstrip("/")
    return {
        "ok": True,
        "title": display_title_for(session),
        "description": session.get("page_description") or "",
        "poster_at_seconds": poster_seconds(session),
        "watch_url": f"{base}/watch/{session_id}",
        "poster_url": f"{base}{poster_url(session)}" if poster else None,
    }


@mcp.tool()
async def rerender(
    session_id: str,
    voice: Annotated[
        str | None,
        Field(description="Re-voice the whole video with this voice (from list_voices). Omit to keep the voice it has."),
    ] = None,
    provider: Annotated[
        str | None,
        Field(description="The voice's provider, edge or elevenlabs, when voice is given."),
    ] = None,
    subtitles: Annotated[
        bool | None,
        Field(description="true burns the narration into the picture as subtitles, false takes them out. Omit to keep what the video has."),
    ] = None,
    subtitle_style: Annotated[
        SubtitleStyle | None,
        Field(description=SUBTITLE_STYLE_HELP + " Omit to keep the style the session has."),
    ] = None,
    graphics_style: Annotated[
        GraphicsStyle | None,
        Field(description=GRAPHICS_STYLE_HELP + " Omit to keep the look the film has."),
    ] = None,
    title_at: Annotated[
        str | None,
        Field(description=TITLE_AT_HELP + " Omit to keep where the film has it.",
              json_schema_extra={"enum": ["over", "card"]}),
    ] = None,
    signed: Annotated[
        bool | None,
        Field(description=SIGNED_HELP + " Omit to keep what the film has."),
    ] = None,
    title_background: Annotated[
        str | None,
        Field(description="What the title and closing cards stand on: auto (the film's first and last frame), "
                          "solid (the house's colour), or an https image. Omit to keep it."),
    ] = None,
    music: Annotated[
        str | None,
        Field(description=MUSIC_HELP + " Omit to keep the music the film has."),
    ] = None,
) -> dict:
    """Rebuild narration audio and mux it onto an existing finished video.

    With voice (and provider), every line is spoken again in that voice — the
    same take with another narrator, no re-recording. Without, lines that
    have not changed reuse their recorded audio.

    A render that takes longer than about a minute answers with status
    rendering and a job_id: follow it with finish_status, and do not call
    rerender again. It runs to the end, subtitles included, even when this
    call is cut off.
    """
    job = finish_jobs.get(session_id)
    if job is not None and job.running():
        return await _await_finish(job)
    session, error = _editable_session(session_id)
    if error:
        return error
    assert session is not None
    if title_at in ("over", "card"):
        args = session.get("start_args") or {}
        store.update_session_start_args(session_id, {**args, "title_at": title_at})
        session["start_args"] = {**args, "title_at": title_at}
    if signed is not None:
        args = session.get("start_args") or {}
        store.update_session_start_args(session_id, {**args, "signed": bool(signed)})
        session["start_args"] = {**args, "signed": bool(signed)}
    if title_background is not None:
        # A finished film can change what its cards stand on, as start_session
        # sets it (#132). The skolappar flash before an opening card was the
        # lead-in finish kept, not the ground (engine.keeps_lead_in).
        store.update_session_branding(session_id, {"title_background": _title_background(title_background)})
        session["title_background"] = _title_background(title_background)
    if music is not None:
        # Other music, or none, without recording again.
        chosen = music_library.normalize(music)
        if chosen == "none" and music.strip().lower() not in ("", "none"):
            return {"ok": False, "error": {"type": "unknown_music",
                    "message": f"No music {music!r} here. list_music lists the moods and tracks."}}
        store.update_session_branding(session_id, {"music": chosen})
        session["music"] = chosen
    job = FinishJob(session_id, Path(session["video_path"]).parent, 0, tool="rerender")
    job.task = asyncio.create_task(
        _run_rerender(job, session, voice, provider, subtitles, subtitle_style, graphics_style))
    finish_jobs[session_id] = job
    return await _await_finish(job)


async def _run_rerender(job: "FinishJob", session: dict, voice: str | None, provider: str | None,
                        subtitles: bool | None, subtitle_style: str | None,
                        graphics_style: str | None = None) -> dict:
    """rerender's work, run as a job: a call cut off at the client's timeout
    used to stop it before the subtitles (Sluss takes 4 and 5, 2026-11-03)."""
    try:
        return await _rerender(job, session, voice, provider, subtitles, subtitle_style, graphics_style)
    except Exception as exc:  # a job's failure is reported, never lost
        return {"ok": False, "status": "failed",
                "error": {"type": "rerender_failed", "message": str(exc)}}


async def _rerender(job: "FinishJob", session: dict, voice: str | None, provider: str | None,
                    subtitles: bool | None, subtitle_style: str | None,
                    graphics_style: str | None = None) -> dict:
    session_id = job.session_id
    new_voice = (voice or "").strip() or None
    new_provider = None
    if new_voice:
        try:
            new_provider = normalize_provider(provider or session.get("provider") or "edge")
            validate_provider(new_provider)
        except TTSProviderError as exc:
            return {"ok": False, "error": {"type": "tts_provider_unconfigured", "message": str(exc)}}
        store.update_session_voice(session_id, new_voice, new_provider)
        session["voice"], session["provider"] = new_voice, new_provider
    video_path = Path(session["video_path"])
    output_dir = video_path.parent
    source_video = output_dir / "screen.mp4"
    if not source_video.is_file() or source_video.stat().st_size == 0:
        return {
            "ok": False,
            "error": {
                "type": "recording_missing",
                "message": f"Recording is missing or empty: {source_video}",
            },
        }
    clips: list[tuple[float, Path]] = []
    render_steps: list[tuple[float, Path | None, float]] = []
    warnings = []
    render_config = _render_config(
        session.get("title", ""),
        session.get("subtitle", ""),
        session.get("accent", "#1f2a44"),
        session.get("cta_url", ""),
        session.get("cta_text", "Learn more"),
        session.get("music", "none"),
        session.get("transitions") or "smooth",
        session.get("title_background") or "auto",
        bool(session.get("closing_qr", 1)),
        _title_at(session),
        _signed(session),
    )
    video_duration = await asyncio.to_thread(probe_duration, source_video)
    render_pages: list[str] = []
    render_floors: list[float] = []
    render_speeds: list[float] = []
    render_glides: list[float | None] = []
    render_order: list[int] = []
    render_cuts: list[float] = []
    render_sounds: list[str | None] = []
    render_hidden: list[float] = []
    lead_in = wants_lead_in(session["steps"])
    steps = session["steps"]
    # Where each step plays (edit_step position); the steps themselves stay in
    # recording order, which is what the storyboard's part numbers count.
    places = {step["idx"]: place for place, step in enumerate(store.play_order(steps))}
    for index, step in enumerate(steps):
        offset = step.get("offset_seconds")
        if offset is None:
            continue
        narration = (step.get("narration_text") or "").strip()
        clip: Path | None = None
        duration = 0.0
        if narration:
            voice = new_voice or step.get("voice") or session["voice"]
            # The recorded clip is reused while its line is unchanged: a
            # rerender to fix a camera move or a card no longer depends on the
            # TTS service being up, and is faster. A new voice speaks it again.
            stored = None if new_voice else step.get("narration_clip")
            if stored and (output_dir / stored).is_file():
                clip = output_dir / stored
            else:
                clip = await synthesize(
                    narration, voice, output_dir, session.get("provider", "edge")
                )
            duration = await asyncio.to_thread(probe_duration, clip)
            store.update_step_narration(
                session_id, index, narration, voice, narration_duration=duration,
                narration_clip=clip.name,
            )
            clips.append((offset, clip))
        else:
            duration = float(step.get("narration_duration") or 0.0)
        if step.get("action_type") in PAGE_CHANGING_ACTIONS:
            # Where the shot before this action ends. A take recorded before
            # starts were stored has only the settle time, which is later.
            started = step.get("started_seconds")
            render_cuts.append(float(offset if started is None else started))
        if step.get("offscreen"):
            started = step.get("started_seconds")
            render_hidden.append(float(offset if started is None else started))
            continue
        render_steps.append((offset, clip, step_hold_seconds(step, duration)))
        render_pages.append(step.get("url") or "")
        render_floors.append(QUIET_FLOOR if step.get("quiet") else SEGMENT_FLOOR)
        render_speeds.append(float(step.get("speed") or 1.0))
        # A glide is the one scroll that stores a hold: its own length.
        is_glide = step.get("action_type") == "scroll" and float(step.get("annotation_seconds") or 0.0) > 0
        render_glides.append(duration if is_glide else None)
        render_order.append(places[step["idx"]])
        render_sounds.append(step.get("sound") or None)
    reordered = render_order != sorted(render_order)
    if segmented_render_enabled():
        output_width = session.get("output_width")
        output_height = session.get("output_height")
        output_size = (
            (int(output_width), int(output_height))
            if output_width and output_height
            else None
        )
        result = await asyncio.to_thread(
            segmented_render, source_video, render_steps, video_path, output_size,
            render_config, Camera.load(output_dir), render_pages,
            render_floors, lead_in, render_speeds, render_glides,
            order=render_order, cuts=render_cuts, sounds=render_sounds,
            hidden=render_hidden,
        )
        await asyncio.to_thread(write_storyboard, output_dir, video_path, getattr(result, "timeline", []) or [])
        warnings = result.warnings
        duration = result.duration
    else:
        output_width = session.get("output_width")
        output_height = session.get("output_height")
        output_size = (
            (int(output_width), int(output_height))
            if output_width and output_height
            else None
        )
        await asyncio.to_thread(
            rerender_narration, source_video, clips, video_path, output_size,
            render_config, Camera.load(output_dir),
        )
        duration = await asyncio.to_thread(probe_duration, video_path)
        if reordered:
            warnings = ["Steps play in recording order: moving a step needs the segmented render (REEL_SEGMENTED)."]
    if _render_failed(session):
        # The first render that works finishes the session.
        store.finish_session(session_id, str(video_path), public_video_url(session_id) or None, duration)
    store.update_session_duration(session_id, duration)
    # What a person approved is not this cut any more.
    store.set_approved(session_id, False)
    if subtitles is not None:
        store.update_session_subtitles(session_id, subtitles)
    if subtitle_style is not None:
        store.update_session_subtitle_style(session_id, subtitle_style)
    if graphics_style is not None:
        store.update_session_graphics_style(session_id, graphics_style)
    job.stage = "subtitles"
    try:
        subtitled = await asyncio.to_thread(apply_subtitles, session_id)
    except Exception as exc:
        subtitled = False
        warnings = list(warnings) + [f"Subtitles could not be added: {exc}"]
    else:
        if not subtitled and (store.get_session(session_id) or {}).get("subtitles"):
            warnings = list(warnings) + ["This film has subtitles on, but no line matched a part: the video has none."]
    return {
        "ok": True,
        "status": "done",
        "subtitles": subtitled,
        "duration": round(duration, 3),
        # From the address the service has now, not the one stored at finish:
        # after a move to another hostname the stored URL is dead.
        "video_url": public_video_url(session_id) or session["video_url"],
        "warnings": warnings,
        "next": "review_session(session_id): its verdict says whether the film is ready.",
    }


@mcp.tool()
async def submit_backlog(
    title: str,
    detail: str = "",
    category: str = "feature",
    severity: str = "normal",
    session_id: str | None = None,
) -> dict:
    """Submit an agent tool-improvement request to this instance's backlog.

    The result carries propose_url, a prefilled link the instance owner can
    open to file it upstream — or, with REEL_GITHUB_TOKEN set, issue_url of
    the issue filed right away.
    """
    title = title.strip()
    if not title:
        raise ValueError("title must not be empty")
    category = category.strip().lower()
    if category not in {"feature", "bug", "friction", "signature"}:
        category = "feature"
    severity = severity.strip().lower()
    if severity not in {"low", "normal", "high"}:
        severity = "normal"
    item = store.create_backlog(
        title,
        detail.strip(),
        category,
        severity,
        session_id,
    )
    issue_url, error = await file_upstream_issue(item)
    if issue_url:
        return store.set_backlog_issue(item["id"], issue_url) or item
    item["propose_url"] = upstream_issue_url(item)
    if error:
        item["upstream_error"] = error
    return item


@mcp.tool()
async def list_backlog(limit: int = 50, status: str | None = None) -> list[dict]:
    """List agent backlog requests from durable metadata."""
    return store.list_backlog(limit, status.strip().lower() if status else None)


@mcp.tool()
async def update_backlog(
    id: str,
    status: str,
    note: str | None = None,
) -> dict:
    """Update a backlog item's roadmap status and resolution note."""
    item = store.update_backlog(id.strip(), status, note)
    if item is None:
        return {
            "ok": False,
            "error": {
                "type": "backlog_not_found",
                "message": f"Unknown backlog id: {id}",
            },
        }
    return item


def _extract_review_frames(session_id: str, video_path: Path, duration: float | None) -> list[dict]:
    """Extract stable representative JPEGs for human/editorial review."""
    if not video_path.is_file() or not duration or duration <= 0:
        return []
    review_dir = video_path.parent / "review_frames"
    review_dir.mkdir(parents=True, exist_ok=True)
    labels = (("opening", 0.05), ("transition", 0.35), ("focus", 0.65), ("ending", 0.92))
    frames: list[dict] = []
    for label, ratio in labels:
        timestamp = min(max(duration * ratio, 0.0), max(duration - 0.05, 0.0))
        frame_path = review_dir / f"{label}.jpg"
        command = [
            "ffmpeg", "-y", "-ss", f"{timestamp:.3f}", "-i", str(video_path),
            "-frames:v", "1", "-q:v", "3", str(frame_path),
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if frame_path.is_file() and frame_path.stat().st_size > 0:
            frames.append({"label": label, "timestamp_seconds": round(timestamp, 3), "path": str(frame_path)})
    return frames


BLOCKS_EXCELLENT = {"beat_missing", "beat_out_of_order", "blank_frame", "overlay_left_open", "focus_covered",
                    "blank_flash", "focus_cropped", "claim_contradicted", "step_not_in_film", "sensitive_on_screen"}


@mcp.tool()
async def review_session(session_id: str) -> dict:
    """Analyze a recording or finished session for secrets, alignment, pacing, and review frames.

    With beats planned at start_session, every planned line must be recorded,
    in order. After finish, the film itself is measured: a screen that goes
    empty, a picture that changes under a line, a long still, text the frame
    cuts, what a line is about being too small or out of frame, a number the
    screen does not show. A finding names its beat, at_seconds, what was
    measured, and in `fix` what to do about it. claims_to_check lists the lines
    that state a share ("nearly half") with the percentages on their screen:
    compare them yourself.

    `verdict` says where the film stands: not_finished, fix (with what to do
    in `next`), ready_for_approval, or needs_human when what is left takes a
    person. A person approves a film; nothing here publishes one.
    """
    session = store.get_session(session_id)
    if session is None:
        return {
            "ok": False,
            "error": {
                "type": "unknown_session",
                "message": f"Unknown session_id: {session_id}",
            },
        }
    
    findings: list[dict] = []
    
    # 1. Secret and Token Leak Scan
    secret_patterns = [
        (re.compile(r"([?&])(?:token|auth|key|secret|password|access_token)=([^&#\s]+)", re.IGNORECASE), "URL auth/token parameter"),
        (re.compile(r"\beyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\b"), "JWT token string"),
        (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{36,}\b"), "GitHub token"),
        (re.compile(r"\b(?:sk|pk)_[a-zA-Z0-9]{20,}\b"), "API key"),
    ]
    
    # Check session metadata
    for field in ("start_url", "title", "subtitle", "cta_url"):
        val = str(session.get(field) or "")
        for pat, label in secret_patterns:
            if pat.search(val):
                findings.append({
                    "category": "security_secret_leak",
                    "severity": "high",
                    "location": f"session.{field}",
                    "message": f"Potential secret or token detected in {field} ({label})",
                })
                
    # Check steps
    steps = session.get("steps", [])
    total_narration_words = 0
    for step in steps:
        idx = step.get("idx", 0)
        for field in ("url", "title", "narration_text", "target"):
            val = str(step.get(field) or "")
            for pat, label in secret_patterns:
                if pat.search(val):
                    findings.append({
                        "category": "security_secret_leak",
                        "severity": "high",
                        "location": f"step[{idx}].{field}",
                        "message": f"Potential secret or token detected in step {idx+1} {field} ({label})",
                    })
        narration = (step.get("narration_text") or "").strip()
        if narration:
            total_narration_words += len(narration.split())
            
        # 2. Focus and Narration Alignment check
        action_type = step.get("action_type")
        target = step.get("target") or ""
        duration = step.get("narration_duration", 0.0) or 0.0
        if (action_type in {"click", "click_and_wait", "annotate"} and not narration
                and len(steps) > 1 and not step.get("quiet") and not step.get("offscreen")):
            findings.append({
                "category": "focus_narration_alignment",
                "severity": "low",
                "location": f"step[{idx}]",
                "message": f"Visual emphasis action '{action_type}' on '{target}' has no accompanying narration",
            })
            
    # 2b. Narration coverage. A take where most visible steps are silent
    # plays as a screen recording with a voice that comes and goes.
    # A silent step right after a narrated one belongs to that line — the
    # common shape is a caption step that carries the narration and the click
    # that follows it. Counting those as silent called a fully narrated take
    # "mostly silent" (2026-10-09).
    previous_narrated: set[int] = set()
    for position in range(1, len(steps)):
        if (steps[position - 1].get("narration_text") or "").strip():
            previous_narrated.add(position)
    visible = [step for position, step in enumerate(steps)
               if step.get("action_type") in SILENT_WARNING_TYPES
               and step.get("ok", True) and not step.get("quiet") and not step.get("offscreen")
               and position not in previous_narrated]
    silent = [step for step in visible if not (step.get("narration_text") or "").strip()]
    if len(visible) >= 4 and len(silent) * 2 > len(visible):
        findings.append({
            "category": "narration_coverage",
            "severity": "medium",
            "location": "session",
            "message": f"{len(silent)} of {len(visible)} visible steps have no narration; the video will be mostly silent",
        })

    # 2c. Camera. A minute of the same wide frame plays as a screen capture,
    # not a film; product videos change something every 10-20 seconds.
    live = sessions.get(session_id)
    camera = live.camera if live is not None else None
    video_path_value = session.get("video_path")
    if camera is None and isinstance(video_path_value, str) and video_path_value:
        camera = Camera.load(Path(video_path_value).parent)
    estimated = float(session.get("duration_seconds") or 0.0) or sum(
        float(step.get("narration_duration") or 0.0) for step in steps
    )
    if camera is not None and estimated >= 40 and not camera.moves():
        findings.append({
            "category": "camera_static",
            "severity": "low",
            "location": "session",
            "message": "The camera never moves: push in on the key detail of a beat with begin_shot(framing='close', focus_ref=...), then back to wide",
        })

    # 2d. The script. Takes of the Nordbrygg film skipped beats and scored
    # 95-100 (2026-10-25): nothing knew what was planned.
    beats = session.get("beats") or []
    comparison = checks.compare_beats(beats, steps) if beats else None
    if comparison is not None:
        findings.extend(checks.beat_findings(comparison))

    # 2e. A menu or popover opened by one step and still open under a later
    # step's line.
    findings.extend(checks.overlay_findings(steps))

    # 2f. The text a line is about, under a dialog, a banner or an ad.
    findings.extend(checks.focus_findings(steps))

    # 3. Ending Quality & Structure
    if not steps:
        findings.append({
            "category": "ending_quality",
            "severity": "high",
            "location": "session",
            "message": "Session has no recorded storyboard steps",
        })
    else:
        last_step = steps[-1]
        last_narration = (last_step.get("narration_text") or "").strip()
        last_duration = last_step.get("narration_duration", 0.0) or 0.0
        if last_step.get("action_type") in {"type", "scroll"} and not last_narration:
            findings.append({
                "category": "ending_quality",
                "severity": "medium",
                "location": f"step[{last_step.get('idx', 0)}]",
                "message": "Video finishes abruptly on a mechanical action without a closing hold or wrap-up narration",
            })
            
    video_path_value = session.get("video_path")
    video_path = Path(video_path_value) if isinstance(video_path_value, str) and video_path_value else None
    review_frames = (
        _extract_review_frames(session_id, video_path, session.get("duration_seconds"))
        if video_path is not None else []
    )
    # 4. The picture under every line: a page that had not loaded plays as a
    # blank screen with a voice over it.
    step_frames: list[dict] = []
    parts = read_storyboard(video_path.parent) if video_path is not None else []
    if video_path is not None and video_path.is_file():
        step_frames = await asyncio.to_thread(
            checks.step_frames, video_path, parts, steps,
            video_path.parent / "review_frames",
        )
        findings.extend(checks.blank_frame_findings(step_frames))
        # 5. The moving picture, measured frame by frame.
        margin = WINDOW_MARGIN if "window" in signature.current().marks else 0.0
        scanned = await asyncio.to_thread(checks.scan_frames, video_path, checks.SCAN_FPS, margin)
        holds: dict[int, list[float]] = {}
        if camera is not None:
            for step in steps:
                if step.get("offset_seconds") is not None and not step.get("offscreen") and (step.get("narration_text") or "").strip():
                    moves = camera.hold_moves([(float(step["offset_seconds"]), float(step.get("narration_duration") or 0.0))])
                    if moves:
                        holds[int(step["idx"])] = [move["seconds_in"] for move in moves]
            # An emphasis push is a change the film meant, like a hold move.
            for entry in camera.emphasis:
                for step in steps:
                    start = step.get("offset_seconds")
                    if start is None or step.get("offscreen"):
                        continue
                    into = float(entry["t"]) - float(start)
                    if 0 <= into <= float(step.get("narration_duration") or 0.0):
                        holds.setdefault(int(step["idx"]), []).append(round(into, 3))
                        break
        findings.extend(await asyncio.to_thread(checks.film_findings, scanned, parts, steps, checks.SCAN_FPS, holds))

    findings.extend(checks.lost_step_findings(parts, steps))
    if session.get("output_dir"):
        findings.extend(await asyncio.to_thread(checks.talk_over_findings, Path(session["output_dir"]), steps))

    # 6. What each shot framed, and what each line claims.
    findings.extend(checks.shot_findings(camera, steps))
    findings.extend(checks.move_findings(camera, steps, parts))
    if session.get("output_dir"):
        findings.extend(checks.graphic_findings(graphic_cues(
            parts, offsets_by_part(session), load_graphics(Path(session["output_dir"])))))
    claims_to_check: list[dict] = []
    if session.get("output_dir"):
        texts = checks.read_page_texts(Path(session["output_dir"]))
        claims, claims_to_check = checks.claim_findings(steps, texts)
        findings.extend(claims)
        findings.extend(sensitive.findings(steps, texts, checks.frame_texts(camera, steps)))
    _place_findings(findings, session_id, steps, parts)

    # Pedagogical pacing score
    score = 100
    for f in findings:
        if f["severity"] == "high":
            score -= 35
        elif f["severity"] == "medium":
            score -= 15
        elif f["severity"] == "low":
            score -= 5
    score = max(0, score)
    quality_status = "excellent" if score >= 85 else ("acceptable" if score >= 60 else "needs_revision")
    if quality_status == "excellent" and any(f["category"] in BLOCKS_EXCELLENT for f in findings):
        # A film missing a beat, or with a blank screen or a stray menu on
        # screen, is not excellent whatever else it gets right.
        quality_status = "acceptable"

    result = {
        "ok": True,
        "session_id": session_id,
        "director_score": score,
        "quality_status": quality_status,
        "step_count": len(steps),
        "total_narration_words": total_narration_words,
        "review_frames": review_frames,
        "step_frames": step_frames,
        "findings": findings,
    }
    if claims_to_check:
        result["claims_to_check"] = claims_to_check
    result.update(_verdict(session_id, session, findings, claims_to_check))
    result["approved"] = bool(session.get("approved_at"))
    if comparison is not None:
        result["beats"] = comparison
    return result


# A fresh take costs a whole shoot and can break beats that were fine, so an
# agent gets one before a person decides (Sluss take 6's fresh take cut its
# GitHub beat mid-word while it mended the audit beat).
MAX_UNATTENDED_FRESH_TAKES = 1
# A beat's first take and two more, as for a beat that fails while shooting.
MAX_BEAT_TAKES = 3
PICKUP_TAIL_SECONDS = 1.0


def _verdict(session_id: str, session: dict, findings: list[dict], claims_to_check: list[dict]) -> dict:
    """Where the film stands, and what to do next: what lets an agent run the
    loop from the replies alone."""
    high = [finding for finding in findings if finding["severity"] == "high"]
    if session.get("status") != "finished":
        return {"verdict": "not_finished", "next": (
            ["Retake what the high findings name with shoot_beat(session_id, beat=n), then finish(session_id)."]
            if high else ["finish(session_id), then follow finish_status if it answers with a job_id."]
        )}
    exposed = [finding for finding in findings if finding["category"] == "sensitive_on_screen"]
    if exposed:
        # Not the agent's to wave through: a film is a publication.
        return {"verdict": "needs_human", "next": [
            *[f"Beat {finding.get('beat', '?')}: {finding['message']} {finding['fix']}" for finding in exposed[:8]],
            "Do not hand this film over as ready. Mend it and call review_session again, or report it to a person.",
        ]}
    plan = store.session_storyboard(session_id)
    waiting = [beat for beat in (plan or {}).get("beats", [])
               if len(beat.get("state", {}).get("attempts") or []) > 1 and not beat["state"].get("placed")
               and beat["state"]["attempts"][-1].get("ok") and beat["state"]["attempts"][-1].get("visible")]
    if waiting:
        return {"verdict": "fix", "next": [
            "Retakes are not in place yet: apply_retakes(session_id), then rerender(session_id), then review_session(session_id)."
        ]}
    open_findings = [finding for finding in findings if finding["severity"] in ("high", "medium")]
    compare = (["Compare each line in claims_to_check with the percentages beside it. A line the screen "
                "contradicts is changed with update_step_narration, then rerender."]
               if claims_to_check else [])
    look = "Look at contact_sheet(session_id) against your beats: the measures cannot tell whether the picture is what the line means."
    if not open_findings:
        return {"verdict": "ready_for_approval", "next": [
            *compare, look, f"Hand the film to whoever commissioned it. A person approves it on its watch page ({public_watch_url(session_id)}), "
            "which lists it in the theater. Until then only people with the link can see it."
        ]}
    lines = [f"Beat {finding.get('beat', '?')} ({finding.get('label') or finding.get('location')}), "
             f"{finding['category']}: {finding.get('fix') or finding['message']}" for finding in open_findings[:8]]
    used = int((session.get("start_args") or {}).get("generation") or 0)
    takes = {beat.get("number"): len(beat.get("state", {}).get("attempts") or []) for beat in (plan or {}).get("beats", [])}
    can_reshoot = any(finding.get("beat") in takes and takes[finding["beat"]] < MAX_BEAT_TAKES for finding in open_findings)
    if used < MAX_UNATTENDED_FRESH_TAKES or can_reshoot:
        return {"verdict": "fix", "next": [
            *lines, *compare,
            "Mend in the edit when the footage is right (edit_step, edit_cards, update_step_narration, then "
            "rerender). When one beat's footage is wrong, change it with edit_beat(beat=n, changes, session_id) and "
            "reshoot_beat(session_id, beat=n). When most of the film is wrong, one fresh_take(session_id). "
            "Then review_session on the film you keep.",
        ]}
    return {"verdict": "needs_human", "next": [
        f"This film has had {used} fresh take; another one is a person's call. Mend what the edit can, then report what is left:",
        *lines, *compare,
    ]}


def _place_findings(findings: list[dict], session_id: str, steps: list[dict], parts: list[dict]) -> None:
    """Say which beat a finding is on and where in the film it starts."""
    plan = store.session_storyboard(session_id)
    beats: dict[int, dict] = {}
    for beat in (plan or {}).get("beats", []):
        attempts = beat.get("state", {}).get("attempts") or []
        for idx in (attempts[-1].get("steps") or []) if attempts else []:
            beats[idx] = beat
    visible = [step for step in steps if step.get("offset_seconds") is not None and not step.get("offscreen")]
    starts = {int(visible[part["step"]].get("idx", 0)): float(part["start"]) for part in parts
              if part.get("kind") == "step" and part.get("step") is not None and part["step"] < len(visible)}
    for finding in findings:
        match = re.fullmatch(r"step\[(\d+)\]", str(finding.get("location")))
        if match:
            idx = int(match.group(1))
            if idx in beats:
                finding["beat"], finding["label"] = beats[idx].get("number"), beats[idx].get("label")
            if finding.get("at_seconds") is None and idx in starts:
                finding["at_seconds"] = round(starts[idx], 2)
        if finding.get("at_seconds") is None:
            finding.pop("at_seconds", None)


# A render can outlast what an MCP client waits for a reply: five-minute
# renders timed out, and directors called finish again while the first was
# still running (2026-10-25). finish waits this long, then answers with a job
# id that finish_status follows; a second finish joins the running job.
FINISH_WAIT_SECONDS = 55.0


class FinishJob:
    """A finish or a rerender running in the background, kept until the
    process ends: it goes on when the call that started it is cut off."""

    def __init__(self, session_id: str, directory: Path | None, planned_parts: int, tool: str = "finish") -> None:
        self.session_id = session_id
        self.directory = directory
        self.planned_parts = planned_parts
        self.tool = tool
        self.started = time.monotonic()
        self.stage = "rendering"
        self.task: asyncio.Task | None = None

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def progress(self) -> dict:
        report = {
            "status": "rendering",
            "job_id": self.session_id,
            "stage": self.stage,
            "elapsed_seconds": round(time.monotonic() - self.started, 1),
        }
        if self.stage == "rendering" and self.directory is not None:
            # The segmented render writes one file per part into a temporary
            # folder beside the video: counting them is the render's progress.
            report["parts_rendered"] = sum(
                1 for _ in self.directory.glob(".segments-*/segment-*.mp4")
            )
            if self.planned_parts:
                report["parts_planned"] = self.planned_parts
        return report


finish_jobs: dict[str, FinishJob] = {}


def _finishing(session_id: str) -> bool:
    job = finish_jobs.get(session_id)
    return job is not None and job.running()


async def _await_finish(job: FinishJob) -> dict:
    """The finish's result when it is done within FINISH_WAIT_SECONDS, else
    where it has got to and how to follow it."""
    assert job.task is not None
    try:
        return await asyncio.wait_for(asyncio.shield(job.task), FINISH_WAIT_SECONDS)
    except asyncio.TimeoutError:
        return {
            "ok": True,
            **job.progress(),
            "hint": "The video is still rendering. Call finish_status(job_id) about every 30 s "
            f"until status is done; it then gives the video URL{' and the review' if job.tool == 'finish' else ''}. "
            f"Do not call {job.tool} again: it would only report this same job.",
        }


@mcp.tool()
async def finish_status(
    job_id: Annotated[str, Field(description="The job_id finish or rerender answered with (the session id).")],
) -> dict:
    """Follow a finish or a rerender that was still rendering when it answered.

    status is rendering (with the stage, seconds so far and parts rendered),
    done (with video_url, and the review after a finish), or failed (with
    the error).
    """
    job = finish_jobs.get(job_id)
    if job is None:
        stored = store.get_session(job_id)
        if stored is not None and stored.get("status") == "finished":
            # Rendered before this process started: the stored result.
            return {"ok": True, "status": "done", "job_id": job_id,
                    "video_path": stored.get("video_path"),
                    "video_url": public_video_url(job_id) or stored.get("video_url")}
        return {"ok": False, "error": {"type": "unknown_job", "message": f"No finish job: {job_id}"},
                "hint": "finish(session_id) starts one; its job_id is the session id."}
    if job.running():
        return {"ok": True, **job.progress()}
    assert job.task is not None
    result = job.task.result()
    return {"job_id": job_id, **result}


@mcp.tool()
async def finish(session_id: str) -> dict:
    """Stop recording and render the final MP4.

    A render that takes longer than about a minute answers with status
    rendering and a job_id: follow it with finish_status, and do not call
    finish again.
    """
    job = finish_jobs.get(session_id)
    if job is not None and job.running():
        return await _await_finish(job)
    if _shooting(session_id):
        return _shooting_error(session_id)
    session = sessions.get(session_id)
    if session is None:
        stored = store.get_session(session_id)
        if stored is not None and stored.get("status") == "finished":
            return {
                "ok": False,
                "error": {
                    "type": "already_finished",
                    "message": f"Session already finished: {session_id}",
                },
            }
        if stored is not None and _render_failed(stored):
            return {
                "ok": False,
                "error": {"type": "render_failed",
                          "message": f"{session_id} was recorded but its render failed; the recording is kept."},
                "hint": "rerender(session_id) renders it again; edit_step first to leave steps out.",
            }
        return {
            "ok": False,
            "error": {
                "type": "unknown_session",
                "message": f"Unknown session_id: {session_id}",
            },
        }
    stored = store.get_session(session_id)
    steps = (stored or {}).get("steps") or []
    if not any(step.get("ok") for step in steps):
        # Rendering nothing is not a result, and neither is a take in which
        # every step failed: an invalid action is stored as a step too, so
        # counting steps alone let a session of nothing but errors render
        # (found verifying #25 live). Say so, and leave the session running so
        # it can still be recorded — or discarded on purpose.
        return {
            "ok": False,
            "error": {
                "type": "empty_session",
                "message": "No steps were recorded in this session." if not steps
                else f"None of the {len(steps)} recorded steps succeeded.",
            },
            "hint": "Record at least one successful act, or discard the session with delete_session(confirm=True, force=True).",
        }
    pending = pending_shots(stored)
    if pending:
        return {
            "ok": False,
            "error": {
                "type": "shot_review_required",
                "message": "Verify all storyboard shots before publishing: "
                + "; ".join(
                    f"{shot['shot_id']} is {shot.get('status')}"
                    + (f" ({shot['verification_note']})" if shot.get("verification_note") else "")
                    for shot in pending
                ),
                "pending_shots": [shot["shot_id"] for shot in pending],
            },
            "hint": "verify_shot(session_id, shot_id, verified=True) once you have checked the "
            "shot; an earlier shot is not checked against the page on screen now. "
            "begin_shot with the same shot_id replaces a shot.",
        }
    directory = getattr(session, "directory", None)
    job = FinishJob(
        session_id, Path(directory) if directory else None,
        len(getattr(session, "timeline", None) or []),
    )
    job.task = asyncio.create_task(_run_finish(job, session))
    finish_jobs[session_id] = job
    return await _await_finish(job)


async def _run_finish(job: FinishJob, session: Any) -> dict:
    """Render, publish and review a session: finish's work, run as a job."""
    try:
        return await _render_and_publish(job, session)
    except Exception as exc:  # a job's failure is reported, never lost
        return {"ok": False, "status": "failed",
                "error": {"type": "finish_failed", "message": str(exc)}}


def _render_failed(stored: dict) -> bool:
    """A session whose render failed with its recording kept (see
    _keep_for_rerender): an error that has a video path."""
    video_path = stored.get("video_path")
    return (stored.get("status") == "error" and bool(video_path)
            and (Path(video_path).parent / "screen.mp4").is_file())


def _keep_for_rerender(session_id: str, session: Any) -> bool:
    """After a failed render, keep a recorded session editable.

    The browser is closed by then, so the live session is gone; it used to
    be dropped by the idle reaper as an error, with its recording on disk and
    no tool that could reach it: Hermes Fortnox take 1's join hung, and the
    83 MB recording could only be rendered again by hand (2026-12-12).
    """
    directory = getattr(session, "directory", None)
    if not directory:
        return False
    recording = Path(directory) / "screen.mp4"
    if not recording.is_file() or recording.stat().st_size == 0:
        return False
    store.mark_render_failed(session_id, str(Path(directory) / "video.mp4"))
    sessions.pop(session_id, None)
    return True

async def _render_and_publish(job: FinishJob, session: Any) -> dict:
    session_id = job.session_id
    try:
        video_path = await session.finish()
        duration = await asyncio.to_thread(probe_duration, video_path)
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error": {"type": "recording_missing", "message": str(exc)},
        }
    except Exception as exc:
        kept = _keep_for_rerender(session_id, session)
        return {
            "ok": False,
            "status": "failed",
            "error": {"type": "finish_failed", "message": str(exc)},
            **({"hint": "The recording is kept: edit_step / update_step_narration if needed, "
                        "then rerender(session_id) renders it again."} if kept else {}),
        }
    public_base_url = os.environ.get("REEL_PUBLIC_BASE_URL", "").rstrip("/")
    video_url = (
        f"{public_base_url}/videos/{session_id}/video.mp4"
        if public_base_url
        else None
    )
    store.finish_session(
        session_id,
        str(video_path),
        video_url,
        duration,
    )
    job.stage = "subtitles"
    try:
        await asyncio.to_thread(apply_subtitles, session_id)
    except Exception as exc:  # the video stands without them
        print(f"[agenttake] subtitles for {session_id} failed: {exc}", flush=True)
    job.stage = "review"
    # A finished MP4 is not automatically an editorially safe deliverable.
    # Run the durable review while the session metadata is still available and
    # return the report alongside the artifact so callers cannot silently skip
    # the quality/security gate.
    review = await review_session(session_id)
    try:
        await asyncio.to_thread(retention.prune_from_env)
    except Exception:
        pass
    sessions.pop(session_id, None)
    # After subtitles: burning them rewrites the file, and the URL is versioned by it.
    return {"ok": True, "status": "done", "video_path": str(video_path),
            "video_url": public_video_url(session_id) or video_url, "review": review,
            **{key: review[key] for key in ("verdict", "next") if isinstance(review, dict) and key in review}}


@mcp.tool()
async def prune(
    max_clips: int | None = None,
    keep_raw_clips: int | None = None,
) -> dict:
    """Prune finished session media using configured or supplied limits."""
    configured_max, configured_raw = retention.retention_settings()
    if max_clips is None:
        max_clips = configured_max
    if keep_raw_clips is None:
        keep_raw_clips = configured_raw
    return await asyncio.to_thread(
        retention.prune_storage, max_clips, keep_raw_clips
    )


async def perform_session_delete(session_id: str, force: bool = False) -> dict:
    """Abort any live runtime when forced, then remove media and metadata."""
    session_id = session_id.strip()
    live = sessions.get(session_id)
    if live is not None:
        if not force:
            return {
                "deleted": False,
                "session_id": session_id,
                "reason": "active_session_requires_force",
            }
        try:
            await live.abort()
        except Exception:
            pass
        sessions.pop(session_id, None)
    return await asyncio.to_thread(
        retention.delete_session_storage, session_id, force
    )


@mcp.tool()
async def delete_session(
    session_id: str, confirm: bool = False, force: bool = False
) -> dict:
    """Delete one finished session after explicit confirmation.

    With ``force=True`` a stale active session (for example one orphaned by
    a server restart) is also removed: any live browser runtime is aborted
    first, then media and metadata are deleted.
    """
    if not confirm:
        return {
            "deleted": False,
            "session_id": session_id,
            "reason": "confirmation_required",
        }
    return await perform_session_delete(session_id, force)


@mcp.custom_route(
    "/api/videos/{session_id}", methods=["DELETE"], include_in_schema=False
)
async def api_delete_video(request: Request) -> Response:
    """Delete one finished session over HTTP (used by the theater UI).

    Protected by the same bearer token as MCP. Requires ``confirm=true``;
    ``force=true`` additionally removes a stale active session.
    """
    session_id = request.path_params["session_id"]
    if not re.fullmatch(r"[0-9a-f]+", session_id):
        return JSONResponse(
            {"deleted": False, "session_id": session_id, "reason": "not_found"},
            status_code=404,
        )

    def flag(name: str) -> bool:
        return request.query_params.get(name, "").strip().lower() in {
            "1", "true", "yes",
        }

    if not flag("confirm"):
        return JSONResponse(
            {
                "deleted": False,
                "session_id": session_id,
                "reason": "confirmation_required",
            },
            status_code=400,
        )
    result = await perform_session_delete(session_id, flag("force"))
    if result.get("deleted"):
        return JSONResponse(result, status_code=200)
    status_map = {
        "not_found": 404,
        "active_session_requires_force": 409,
    }
    return JSONResponse(
        result, status_code=status_map.get(result.get("reason"), 400)
    )


@mcp.custom_route(
    "/videos/{session_id}/storyboard/{name}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def storyboard_still(request: Request) -> Response:
    """A still from a finished video's storyboard (public, like the video)."""
    session_id = request.path_params["session_id"]
    name = request.path_params["name"]
    if not re.fullmatch(r"[0-9a-f]+", session_id) or not re.fullmatch(r"(part-\d{3}|sheet|contact-sheet)\.jpg", name):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    path = output_root() / session_id / STORYBOARD_DIR / name
    if not path.is_file():
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return FileResponse(path, media_type="image/jpeg")


@mcp.custom_route(
    "/videos/{session_id}/poster.jpg",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def video_poster(request: Request) -> Response:
    """A finished video's link-preview image (public, like the video)."""
    session_id = request.path_params["session_id"]
    if not re.fullmatch(r"[0-9a-f]+", session_id):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    session = store.get_session(session_id)
    if not session or session.get("status") != "finished":
        return JSONResponse({"detail": "Not found"}, status_code=404)
    path = await asyncio.to_thread(ensure_poster, session)
    if path is None:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=300"})


@mcp.custom_route(
    "/videos/{session_id}/video.mp4",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def download_video(request: Request) -> Response:
    """Serve a finished video from the configured persistent output directory."""
    session_id = request.path_params["session_id"]
    if not re.fullmatch(r"[0-9a-f]+", session_id):
        return JSONResponse({"detail": "Video not found"}, status_code=404)
    video_path = output_root() / session_id / "video.mp4"
    if not video_path.is_file():
        return JSONResponse({"detail": "Video not found"}, status_code=404)
    # A ?v= URL names one render and never changes; the bare link (already
    # shared, or typed) must pick up a rerender within a minute.
    cache = "public, max-age=31536000, immutable" if request.query_params.get("v") else "public, max-age=60"
    return FileResponse(video_path, media_type="video/mp4", headers={"Cache-Control": cache})


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require a configured bearer token for every HTTP request."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        super().__init__(app)
        self.token = token

    async def dispatch(self, request: Request, call_next) -> Response:
        public_video = re.fullmatch(r"/videos/[^/]+/(video\.mp4|poster\.jpg|storyboard/[a-z0-9-]+\.jpg)", request.url.path)
        public_watch = re.fullmatch(r"/watch/[^/]+", request.url.path)
        # A voice audition is for a person without a token to hear: its id is
        # unguessable, and only the ten latest are kept.
        public_audition = re.fullmatch(r"/auditions/[0-9a-f]{12}(/[1-9]\.mp3)?", request.url.path)
        if request.method in {"GET", "HEAD"} and (
            request.url.path in {
                "/",
                "/docs",
                "/favicon.svg",
                "/favicon.png",
                "/og.png",
                "/robots.txt",
                "/sitemap.xml",
                "/llms.txt",
                "/health",
                "/theater",
                "/api/videos",
                "/backlog",
                "/api/backlog",
                "/bug_report",
                "/api/bug_reports",
            }
            or public_video
            or public_watch
            or public_audition
        ):
            return await call_next(request)
        authorization = request.headers.get("authorization", "")
        scheme, _, supplied_token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied_token, self.token
        ):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        return await call_next(request)


def run_http() -> None:
    token = os.environ.get("REEL_API_TOKEN")
    if not token:
        raise RuntimeError(
            "REEL_API_TOKEN must be set when REEL_TRANSPORT=http; "
            "refusing to start without HTTP authentication"
        )
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    app = BearerAuthMiddleware(mcp.streamable_http_app(), token)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    transport = os.environ.get("REEL_TRANSPORT", "stdio").lower()
    if transport == "stdio":
        store.init_schema()
        mcp.run()
    elif transport == "http":
        run_http()
    else:
        raise RuntimeError(
            f"Unsupported REEL_TRANSPORT={transport!r}; use 'stdio' or 'http'"
        )
