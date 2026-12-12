"""Durable SQLite metadata for recording sessions and storyboard steps."""

from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Sequence
import uuid

from .engine import output_root


_lock = threading.Lock()
BACKLOG_STATUSES = ("open", "planned", "in_progress", "shipped", "wont_fix")
BACKLOG_COLUMNS = (
    "id, title, detail, category, severity, session_id, status, "
    "note, updated_at, created_at, issue_url"
)


def db_path() -> Path:
    configured = os.environ.get("REEL_DB_PATH")
    return Path(configured).expanduser() if configured else output_root() / "reel-studio.db"


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_schema() -> None:
    with _lock, _connect() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                start_url TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('active', 'finished', 'error')),
                voice TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'edge',
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                output_width INTEGER,
                output_height INTEGER,
                title TEXT NOT NULL DEFAULT '',
                subtitle TEXT NOT NULL DEFAULT '',
                accent TEXT NOT NULL DEFAULT '#1f2a44',
                cta_url TEXT NOT NULL DEFAULT '',
                cta_text TEXT NOT NULL DEFAULT 'Learn more',
                music TEXT NOT NULL DEFAULT 'none',
                created_at TEXT NOT NULL,
                finished_at TEXT,
                output_dir TEXT NOT NULL,
                video_path TEXT,
                video_url TEXT,
                duration_seconds REAL
            );
            CREATE TABLE IF NOT EXISTS steps (
                session_id TEXT NOT NULL REFERENCES sessions(id),
                idx INTEGER NOT NULL,
                action_type TEXT,
                target TEXT,
                url TEXT,
                title TEXT,
                narration_text TEXT,
                voice TEXT,
                narration_duration REAL NOT NULL DEFAULT 0,
                offset_seconds REAL,
                screenshot_path TEXT,
                ok INTEGER NOT NULL,
                error_type TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (session_id, idx)
            );
            CREATE INDEX IF NOT EXISTS steps_session_idx
                ON steps (session_id, idx);
            CREATE TABLE IF NOT EXISTS shots (
                session_id TEXT NOT NULL REFERENCES sessions(id),
                shot_idx INTEGER NOT NULL,
                shot_id TEXT NOT NULL,
                intent TEXT NOT NULL,
                framing TEXT NOT NULL,
                zoom REAL,
                focus_ref TEXT,
                focus_text TEXT,
                status TEXT NOT NULL DEFAULT 'planned',
                verified INTEGER,
                verification_note TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (session_id, shot_id)
            );
            CREATE INDEX IF NOT EXISTS shots_session_idx
                ON shots (session_id, shot_idx);
            CREATE TABLE IF NOT EXISTS storyboards (
                plan_id TEXT PRIMARY KEY,
                session_id TEXT,
                beats TEXT NOT NULL,
                checklist TEXT NOT NULL,
                target_seconds INTEGER NOT NULL DEFAULT 60,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS storyboards_session_idx
                ON storyboards (session_id);
            CREATE TABLE IF NOT EXISTS backlog (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                detail TEXT NOT NULL,
                category TEXT NOT NULL,
                severity TEXT NOT NULL,
                session_id TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                note TEXT,
                updated_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS backlog_created_idx
                ON backlog (created_at DESC);
            """
        )
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(steps)").fetchall()
        }
        if "voice" not in columns:
            connection.execute("ALTER TABLE steps ADD COLUMN voice TEXT")
        if "quiet" not in columns:
            connection.execute(
                "ALTER TABLE steps ADD COLUMN quiet INTEGER NOT NULL DEFAULT 0"
            )
        if "offscreen" not in columns:
            connection.execute(
                "ALTER TABLE steps ADD COLUMN offscreen INTEGER NOT NULL DEFAULT 0"
            )
        if "annotation_seconds" not in columns:
            connection.execute(
                "ALTER TABLE steps ADD COLUMN annotation_seconds REAL NOT NULL DEFAULT 0"
            )
        if "narration_clip" not in columns:
            connection.execute("ALTER TABLE steps ADD COLUMN narration_clip TEXT")
        if "speed" not in columns:
            connection.execute("ALTER TABLE steps ADD COLUMN speed REAL NOT NULL DEFAULT 1")
        if "open_overlays" not in columns:
            # JSON counts of the menus, listboxes and popovers on screen after
            # the step; NULL where nobody looked (an error, an older take).
            connection.execute("ALTER TABLE steps ADD COLUMN open_overlays TEXT")
        if "focus_cover" not in columns:
            # JSON {points, covered, by, text}: how much of the text a
            # narrated step waited for was under something else; NULL where
            # the step waited for no text.
            connection.execute("ALTER TABLE steps ADD COLUMN focus_cover TEXT")
        if "position" not in columns:
            connection.execute("ALTER TABLE steps ADD COLUMN position INTEGER")
        if "started_seconds" not in columns:
            # When the action began changing the page; offset_seconds is when
            # it settled. NULL on a take recorded before this.
            connection.execute("ALTER TABLE steps ADD COLUMN started_seconds REAL")
        if "sound" not in columns:
            # The page's own sound in the film for this step: "full",
            # "under", or "" (silent).
            connection.execute("ALTER TABLE steps ADD COLUMN sound TEXT NOT NULL DEFAULT ''")
        session_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "provider" not in session_columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN provider TEXT NOT NULL DEFAULT 'edge'"
            )
        if "approved_at" not in session_columns:
            # A person's approval. Films that were already public stay so.
            connection.execute("ALTER TABLE sessions ADD COLUMN approved_at TEXT")
            connection.execute("UPDATE sessions SET approved_at = finished_at WHERE status = 'finished'")
        if "replaced_by" not in session_columns:
            # The film a person published in this one's place: its old link
            # leads there (Kotten take 2 and take 4, 2026-11-24).
            connection.execute("ALTER TABLE sessions ADD COLUMN replaced_by TEXT")
        for column in ("output_width", "output_height"):
            if column not in session_columns:
                connection.execute(f"ALTER TABLE sessions ADD COLUMN {column} INTEGER")
        for column, definition in (
            ("title", "TEXT NOT NULL DEFAULT ''"),
            ("subtitle", "TEXT NOT NULL DEFAULT ''"),
            ("accent", "TEXT NOT NULL DEFAULT '#1f2a44'"),
            ("cta_url", "TEXT NOT NULL DEFAULT ''"),
            ("cta_text", "TEXT NOT NULL DEFAULT 'Learn more'"),
            ("music", "TEXT NOT NULL DEFAULT 'none'"),
            ("transitions", "TEXT NOT NULL DEFAULT 'smooth'"),
            ("title_background", "TEXT NOT NULL DEFAULT 'auto'"),
            ("closing_qr", "INTEGER NOT NULL DEFAULT 1"),
            # The public watch page, apart from the video: what a shared link
            # shows. Not the title card — changing these never re-renders.
            ("page_title", "TEXT NOT NULL DEFAULT ''"),
            ("page_description", "TEXT NOT NULL DEFAULT ''"),
            ("poster_at", "REAL"),
            # Narration burned into the picture, for feeds that play muted.
            ("subtitles", "INTEGER NOT NULL DEFAULT 0"),
            # How dark the box behind them is: soft, box or solid.
            ("subtitle_style", "TEXT NOT NULL DEFAULT 'soft'"),
            # The look of this film's callouts and lower thirds
            # (graphics.STYLES); empty: the house's (signature.graphics).
            ("graphics_style", "TEXT NOT NULL DEFAULT ''"),
            # The director's planned beats, JSON [{"line", "label"}]: what
            # review_session holds the recorded narration against.
            ("beats", "TEXT"),
            # start_session's arguments, JSON: what fresh_take starts the
            # next session with.
            ("start_args", "TEXT"),
        ):
            if column not in session_columns:
                connection.execute(
                    f"ALTER TABLE sessions ADD COLUMN {column} {definition}"
                )
        backlog_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(backlog)").fetchall()
        }
        if "note" not in backlog_columns:
            connection.execute("ALTER TABLE backlog ADD COLUMN note TEXT")
        if "updated_at" not in backlog_columns:
            connection.execute("ALTER TABLE backlog ADD COLUMN updated_at TEXT")
        if "issue_url" not in backlog_columns:
            # The upstream issue the item was filed as; NULL until it is.
            connection.execute("ALTER TABLE backlog ADD COLUMN issue_url TEXT")
        connection.execute(
            "UPDATE backlog SET updated_at = created_at WHERE updated_at IS NULL"
        )


def normalize_backlog_status(value: str | None) -> str:
    normalized = (value or "").strip().lower()
    return normalized if normalized in BACKLOG_STATUSES else "open"


def _safe_persisted_url(url: str) -> str:
    """Persist only the non-sensitive URL components for session metadata."""
    try:
        parsed = urllib.parse.urlsplit(str(url).strip())
        if parsed.scheme and parsed.netloc:
            return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except ValueError:
        pass
    return ""


def create_session(
    session_id: str,
    start_url: str,
    voice: str,
    width: int,
    height: int,
    output_dir: str,
    provider: str = "edge",
    output_width: int | None = None,
    output_height: int | None = None,
    title: str = "",
    subtitle: str = "",
    accent: str = "#1f2a44",
    cta_url: str = "",
    cta_text: str = "Learn more",
    music: str = "none",
    transitions: str = "smooth",
    title_background: str = "auto",
    closing_qr: bool = True,
    beats: list[dict] | None = None,
) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            """
            INSERT INTO sessions
                (id, start_url, status, voice, provider, width, height,
                 output_width, output_height, title, subtitle, accent, cta_url,
                 cta_text, music, created_at, output_dir, transitions, title_background, closing_qr,
                 beats)
            VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id, _safe_persisted_url(start_url), voice, provider, width, height,
                output_width, output_height, title, subtitle, accent, cta_url,
                cta_text, music, _now(), output_dir, transitions, title_background, int(closing_qr),
                json.dumps(beats) if beats else None,
            ),
        )


def append_step(
    session_id: str,
    action_type: str | None,
    target: str | None,
    url: str | None,
    title: str | None,
    narration_text: str,
    narration_duration: float,
    offset_seconds: float | None,
    screenshot_path: str | None,
    ok: bool,
    error_type: str | None,
    voice: str | None = None,
    quiet: bool = False,
    offscreen: bool = False,
    annotation_seconds: float = 0.0,
    narration_clip: str | None = None,
    speed: float = 1.0,
    open_overlays: dict[str, int] | None = None,
    focus_cover: dict | None = None,
    started_seconds: float | None = None,
    sound: str = "",
) -> None:
    init_schema()
    with _lock, _connect() as connection:
        next_idx = connection.execute(
            "SELECT COALESCE(MAX(idx) + 1, 0) FROM steps WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO steps
                (session_id, idx, action_type, target, url, title, narration_text,
                 voice, narration_duration, offset_seconds, screenshot_path, ok,
                 error_type, created_at, quiet, offscreen, annotation_seconds, narration_clip, speed,
                 open_overlays, focus_cover, started_seconds, sound)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                next_idx,
                action_type,
                target,
                url,
                title,
                narration_text,
                voice,
                narration_duration,
                offset_seconds,
                screenshot_path,
                int(ok),
                error_type,
                _now(),
                int(quiet),
                int(offscreen),
                float(annotation_seconds or 0.0),
                narration_clip,
                float(speed or 1.0),
                json.dumps(open_overlays) if open_overlays is not None else None,
                json.dumps(focus_cover) if focus_cover is not None else None,
                started_seconds,
                sound or "",
            ),
        )


def spoken_clip(text: str, voice: str, provider: str) -> Path | None:
    """A clip a session already has for exactly this line, voice and provider.

    A line costs the same every time it is synthesized, and a director that
    re-records a take speaks most of it again: take 13 of the FlowWink film
    ran ElevenLabs out of quota on lines take 12 had already paid for
    (2026-10-25). The newest clip whose file still exists wins.
    """
    init_schema()
    with _lock, _connect() as connection:
        rows = connection.execute(
            """
            SELECT sessions.output_dir, steps.narration_clip
            FROM steps JOIN sessions ON sessions.id = steps.session_id
            WHERE steps.narration_text = ? AND steps.voice = ? AND sessions.provider = ?
              AND steps.narration_clip IS NOT NULL AND steps.narration_clip != ''
            ORDER BY steps.created_at DESC
            """,
            (text, voice, provider),
        ).fetchall()
    for output_dir, clip in rows:
        path = Path(output_dir) / clip
        if path.is_file() and path.stat().st_size > 0:
            return path
    return None


def update_step_narration(
    session_id: str,
    index: int,
    narration: str,
    voice: str | None = None,
    narration_duration: float | None = None,
    narration_clip: str | None = None,
) -> dict[str, Any] | None:
    init_schema()
    with _lock, _connect() as connection:
        row = connection.execute(
            "SELECT * FROM steps WHERE session_id = ? AND idx = ?",
            (session_id, index),
        ).fetchone()
        if row is None:
            return None
        # The stored clip stays valid only while its words and voice do; a new
        # clip passed in replaces it.
        unchanged = row["narration_text"] == narration and (voice is None or voice == row["voice"])
        clip = narration_clip or (row["narration_clip"] if unchanged else None)
        connection.execute(
            "UPDATE steps SET narration_clip = ? WHERE session_id = ? AND idx = ?",
            (clip, session_id, index),
        )
        if narration_duration is None:
            connection.execute(
                """
                UPDATE steps
                SET narration_text = ?, voice = COALESCE(?, voice)
                WHERE session_id = ? AND idx = ?
                """,
                (narration, voice, session_id, index),
            )
        else:
            connection.execute(
                """
                UPDATE steps
                SET narration_text = ?, voice = COALESCE(?, voice),
                    narration_duration = ?
                WHERE session_id = ? AND idx = ?
                """,
                (narration, voice, narration_duration, session_id, index),
            )
        updated = connection.execute(
            "SELECT * FROM steps WHERE session_id = ? AND idx = ?",
            (session_id, index),
        ).fetchone()
    return dict(updated)


def edit_step(
    session_id: str,
    index: int,
    hidden: bool | None = None,
    hold_seconds: float | None = None,
    speed: float | None = None,
) -> dict[str, Any] | None:
    """Change how a recorded step appears in the video; rerender applies it.

    hidden leaves the step out of the video (as if done offscreen), hold sets
    how long it holds at least (its caption length), speed plays its footage
    as a time-lapse.
    """
    init_schema()
    with _lock, _connect() as connection:
        row = connection.execute(
            "SELECT * FROM steps WHERE session_id = ? AND idx = ?", (session_id, index)
        ).fetchone()
        if row is None:
            return None
        if hidden is not None:
            connection.execute(
                "UPDATE steps SET offscreen = ? WHERE session_id = ? AND idx = ?",
                (int(hidden), session_id, index),
            )
        if hold_seconds is not None:
            connection.execute(
                "UPDATE steps SET annotation_seconds = ? WHERE session_id = ? AND idx = ?",
                (float(hold_seconds), session_id, index),
            )
        if speed is not None:
            connection.execute(
                "UPDATE steps SET speed = ? WHERE session_id = ? AND idx = ?",
                (float(speed), session_id, index),
            )
        updated = connection.execute(
            "SELECT * FROM steps WHERE session_id = ? AND idx = ?", (session_id, index)
        ).fetchone()
    return dict(updated)


def play_order(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Steps in the order the video plays them: as recorded, unless
    move_step has given them places."""
    return sorted(
        steps,
        key=lambda step: (step["position"] if step.get("position") is not None else step["idx"], step["idx"]),
    )


def move_step(session_id: str, index: int, position: int) -> list[int] | None:
    """Give a step another place in the video: it plays at ``position`` in the
    play order (0 is first), and the steps from there on move down one.

    Every step's place is written, so the order is whole and later moves
    count from it. Returns the step indices in their new order, or None
    when there is no such step.
    """
    init_schema()
    with _lock, _connect() as connection:
        rows = connection.execute(
            "SELECT idx, position FROM steps WHERE session_id = ?", (session_id,)
        ).fetchall()
        order = [step["idx"] for step in play_order([dict(row) for row in rows])]
        if index not in order:
            return None
        order.remove(index)
        order.insert(max(0, min(position, len(order))), index)
        connection.executemany(
            "UPDATE steps SET position = ? WHERE session_id = ? AND idx = ?",
            [(place, session_id, idx) for place, idx in enumerate(order)],
        )
    return order


def update_session_voice(session_id: str, voice: str, provider: str) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            "UPDATE sessions SET voice = ?, provider = ? WHERE id = ?",
            (voice, provider, session_id),
        )


def update_session_subtitles(session_id: str, on: bool) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute("UPDATE sessions SET subtitles = ? WHERE id = ?", (int(bool(on)), session_id))


def update_session_branding(session_id: str, fields: dict[str, str]) -> None:
    """A finished film's title and closing card (edit_cards)."""
    init_schema()
    allowed = {key: value for key, value in fields.items() if key in {"title", "subtitle", "cta_text", "cta_url",
                                                                     "title_background", "music"}}
    if not allowed:
        return
    assignments = ", ".join(f"{key} = ?" for key in allowed)
    with _lock, _connect() as connection:
        connection.execute(f"UPDATE sessions SET {assignments} WHERE id = ?", (*allowed.values(), session_id))


def update_session_start_args(session_id: str, start_args: dict[str, Any]) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute("UPDATE sessions SET start_args = ? WHERE id = ?", (json.dumps(start_args), session_id))


def update_session_subtitle_style(session_id: str, style: str) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute("UPDATE sessions SET subtitle_style = ? WHERE id = ?", (style, session_id))


def update_session_graphics_style(session_id: str, style: str) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute("UPDATE sessions SET graphics_style = ? WHERE id = ?", (style, session_id))


def update_watch_page(
    session_id: str,
    page_title: str | None = None,
    page_description: str | None = None,
    poster_at: float | None = None,
) -> None:
    """Set what a finished video's watch page and its link previews show."""
    init_schema()
    fields, values = [], []
    for column, value in (("page_title", page_title), ("page_description", page_description), ("poster_at", poster_at)):
        if value is not None:
            fields.append(f"{column} = ?")
            values.append(value)
    if not fields:
        return
    with _lock, _connect() as connection:
        connection.execute(
            f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?",
            (*values, session_id),
        )


def update_session_duration(session_id: str, duration_seconds: float) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            "UPDATE sessions SET duration_seconds = ? WHERE id = ?",
            (duration_seconds, session_id),
        )


def finish_session(
    session_id: str,
    video_path: str,
    video_url: str | None,
    duration_seconds: float,
) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            """
            UPDATE sessions
            SET status = 'finished', finished_at = ?, video_path = ?,
                video_url = ?, duration_seconds = ?
            WHERE id = ?
            """,
            (_now(), video_path, video_url, duration_seconds, session_id),
        )


def mark_session_error(session_id: str) -> None:
    """Record that a session ended without a video (abandoned or aborted)."""
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            "UPDATE sessions SET status = 'error', finished_at = ? WHERE id = ? AND status = 'active'",
            (_now(), session_id),
        )


def mark_render_failed(session_id: str, video_path: str) -> None:
    """Record that a session's recording is kept but its render failed: an
    error with a video path, which edits and rerender can still finish."""
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            "UPDATE sessions SET status = 'error', finished_at = ?, video_path = ? WHERE id = ?",
            (_now(), video_path, session_id),
        )


def list_sessions(limit: int = 20) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 100))
    init_schema()
    with _lock, _connect() as connection:
        rows = connection.execute(
            """
            SELECT s.*, COUNT(st.idx) AS step_count
            FROM sessions s
            LEFT JOIN steps st ON st.session_id = s.id
            GROUP BY s.id
            ORDER BY s.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [{**dict(row), "beats": _from_json(row["beats"], [])} for row in rows]


def list_finished_sessions(approved: bool | None = None) -> list[dict[str, Any]]:
    """Finished films, newest first: all of them, or only those a person has
    (approved=True) or has not (approved=False) approved."""
    init_schema()
    condition = {None: "", True: " AND approved_at IS NOT NULL", False: " AND approved_at IS NULL"}[approved]
    with _lock, _connect() as connection:
        rows = connection.execute(
            f"""
            SELECT id, start_url, title, page_title, duration_seconds, finished_at, video_path,
                   video_url, output_dir, approved_at
            FROM sessions
            WHERE status = 'finished'{condition}
            ORDER BY finished_at DESC, created_at DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def set_approved(session_id: str, approved: bool, replaces: str | None = None) -> bool:
    """A person's decision on a finished film. False when there is no such film.

    With ``replaces``, that older film is withdrawn and its link leads to this
    one. Approving a film again by itself takes back where its link led."""
    init_schema()
    with _lock, _connect() as connection:
        changed = connection.execute(
            "UPDATE sessions SET approved_at = CASE WHEN ? THEN ? ELSE NULL END, "
            "replaced_by = CASE WHEN ? THEN NULL ELSE replaced_by END WHERE id = ? AND status = 'finished'",
            (int(approved), _now(), int(approved), session_id),
        ).rowcount
        if changed and approved and replaces:
            connection.execute(
                "UPDATE sessions SET approved_at = NULL, replaced_by = ? WHERE id = ? AND status = 'finished'",
                (session_id, replaces),
            )
    return bool(changed)


def replacement_of(session_id: str, depth: int = 10) -> str | None:
    """The approved film that took this one's place, followed through those
    replaced in turn to the last one published; None when none of them is."""
    init_schema()
    found: str | None = None
    seen = {session_id}
    with _lock, _connect() as connection:
        current = session_id
        for _ in range(depth):
            row = connection.execute("SELECT replaced_by FROM sessions WHERE id = ?", (current,)).fetchone()
            target = row["replaced_by"] if row else None
            if not target or target in seen:
                break
            seen.add(target)
            approved = connection.execute(
                "SELECT approved_at FROM sessions WHERE id = ? AND status = 'finished'", (target,)
            ).fetchone()
            # A film replaced in turn is withdrawn: go on to the one after it.
            if approved and approved["approved_at"]:
                found = target
            current = target
    return found


def delete_session(session_id: str) -> None:
    """Delete a session and its storyboard steps atomically."""
    init_schema()
    with _lock, _connect() as connection:
        connection.execute("DELETE FROM steps WHERE session_id = ?", (session_id,))
        connection.execute("DELETE FROM shots WHERE session_id = ?", (session_id,))
        connection.execute("DELETE FROM storyboards WHERE session_id = ?", (session_id,))
        connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def delete_orphan_storyboards(older_than_days: int = 7) -> int:
    """Remove plans whose film is gone, and plans never attached to a film
    that have lain for ``older_than_days``. A plan holds what a film typed."""
    init_schema()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
    with _lock, _connect() as connection:
        return connection.execute(
            """
            DELETE FROM storyboards
            WHERE (session_id IS NOT NULL AND session_id NOT IN (SELECT id FROM sessions))
               OR (session_id IS NULL AND updated_at < ?)
            """,
            (cutoff,),
        ).rowcount


def create_backlog(
    title: str,
    detail: str,
    category: str,
    severity: str,
    session_id: str | None,
) -> dict[str, Any]:
    init_schema()
    item = {
        "id": uuid.uuid4().hex,
        "title": title,
        "detail": detail,
        "category": category,
        "severity": severity,
        "session_id": session_id,
        "status": "open",
        "note": None,
        "updated_at": _now(),
        "created_at": _now(),
        "issue_url": None,
    }
    with _lock, _connect() as connection:
        connection.execute(
            """
            INSERT INTO backlog
                (id, title, detail, category, severity, session_id, status,
                 note, updated_at, created_at, issue_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            tuple(item.values()),
        )
    return item


def set_backlog_issue(item_id: str, issue_url: str) -> dict[str, Any] | None:
    """Record the upstream issue an item was filed as (server.file_upstream_issue)."""
    init_schema()
    with _lock, _connect() as connection:
        cursor = connection.execute(
            "UPDATE backlog SET issue_url = ?, updated_at = ? WHERE id = ?",
            (issue_url, _now(), item_id),
        )
        if cursor.rowcount == 0:
            return None
        row = connection.execute(
            f"SELECT {BACKLOG_COLUMNS} FROM backlog WHERE id = ?", (item_id,)
        ).fetchone()
    return dict(row)


def list_backlog(
    limit: int = 50,
    status: str | None = None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 100))
    init_schema()
    with _lock, _connect() as connection:
        clauses = []
        parameters: list[Any] = []
        if status:
            clauses.append("status = ?")
            parameters.append(normalize_backlog_status(status))
        if category:
            clauses.append("category = ?")
            parameters.append(category)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(limit)
        rows = connection.execute(
            f"""
            SELECT {BACKLOG_COLUMNS}
            FROM backlog
            {where}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            parameters,
        ).fetchall()
    return [dict(row) for row in rows]


def update_backlog(
    item_id: str,
    status: str,
    note: str | None = None,
) -> dict[str, Any] | None:
    init_schema()
    updated_at = _now()
    normalized_status = normalize_backlog_status(status)
    normalized_note = note.strip() if note is not None else None
    with _lock, _connect() as connection:
        cursor = connection.execute(
            """
            UPDATE backlog
            SET status = ?, note = ?, updated_at = ?
            WHERE id = ?
            """,
            (normalized_status, normalized_note, updated_at, item_id),
        )
        if cursor.rowcount == 0:
            return None
        row = connection.execute(
            f"SELECT {BACKLOG_COLUMNS} FROM backlog WHERE id = ?", (item_id,)
        ).fetchone()
    return dict(row)


def begin_shot(
    session_id: str,
    shot_id: str,
    intent: str,
    framing: str,
    zoom: float | None = None,
    focus_ref: str | None = None,
    focus_text: str | None = None,
) -> dict[str, Any]:
    """Persist a director's planned shot for a session.

    Declaring a shot_id again replaces it and sets it back to planned, so a
    director can correct a shot instead of hitting a UNIQUE constraint.
    """
    init_schema()
    now = _now()
    with _lock, _connect() as connection:
        updated = connection.execute(
            """
            UPDATE shots
            SET intent = ?, framing = ?, zoom = ?, focus_ref = ?, focus_text = ?,
                status = 'planned', verified = NULL, verification_note = NULL,
                updated_at = ?
            WHERE session_id = ? AND shot_id = ?
            """,
            (intent, framing, zoom, focus_ref, focus_text, now, session_id, shot_id),
        ).rowcount
        if updated:
            row = connection.execute(
                "SELECT * FROM shots WHERE session_id = ? AND shot_id = ?",
                (session_id, shot_id),
            ).fetchone()
            return dict(row)
        next_idx = connection.execute(
            "SELECT COALESCE(MAX(shot_idx) + 1, 0) FROM shots WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO shots
                (session_id, shot_idx, shot_id, intent, framing, zoom, focus_ref,
                 focus_text, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?, ?)
            """,
            (session_id, next_idx, shot_id, intent, framing, zoom, focus_ref,
             focus_text, now, now),
        )
    return get_shot(session_id, shot_id) or {}


def get_shot(session_id: str, shot_id: str) -> dict[str, Any] | None:
    init_schema()
    with _lock, _connect() as connection:
        row = connection.execute(
            "SELECT * FROM shots WHERE session_id = ? AND shot_id = ?",
            (session_id, shot_id),
        ).fetchone()
    return dict(row) if row else None


def verify_shot(
    session_id: str,
    shot_id: str,
    verified: bool,
    verification_note: str = "",
) -> dict[str, Any]:
    """Record whether a planned shot met its visual teaching criterion."""
    init_schema()
    status = "verified" if verified else "needs_review"
    with _lock, _connect() as connection:
        cursor = connection.execute(
            """
            UPDATE shots
            SET status = ?, verified = ?, verification_note = ?, updated_at = ?
            WHERE session_id = ? AND shot_id = ?
            """,
            (status, int(verified), verification_note.strip(), _now(), session_id, shot_id),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"unknown shot: {shot_id}")
    return get_shot(session_id, shot_id) or {}


def get_session(session_id: str) -> dict[str, Any] | None:
    init_schema()
    with _lock, _connect() as connection:
        session = connection.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if session is None:
            return None
        steps = connection.execute(
            "SELECT * FROM steps WHERE session_id = ? ORDER BY idx",
            (session_id,),
        ).fetchall()
        shots = connection.execute(
            "SELECT * FROM shots WHERE session_id = ? ORDER BY shot_idx",
            (session_id,),
        ).fetchall()
    result = dict(session)
    result["beats"] = _from_json(result.get("beats"), [])
    result["start_args"] = _from_json(result.get("start_args"), None)
    result["steps"] = [
        {**dict(step), "open_overlays": _from_json(step["open_overlays"], None),
         "focus_cover": _from_json(step["focus_cover"], None)} for step in steps
    ]
    result["shots"] = [dict(shot) for shot in shots]
    return result


def _from_json(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except ValueError:
        return default


def get_status(session_id: str) -> dict[str, Any] | None:
    session = get_session(session_id)
    if session is None:
        return None
    steps = session["steps"]
    narrated = sum(step["narration_duration"] or 0 for step in steps)
    duration = session["duration_seconds"]
    return {
        "elapsed_seconds": duration or 0,
        "recorded_steps": len(steps),
        "total_narrated_seconds": round(narrated, 3),
        "estimated_video_length": duration or 0,
        "status": session["status"],
        "stale": session["status"] == "active",
    }


def save_storyboard(
    plan_id: str, beats: list[dict], checklist: list[dict], target_seconds: int = 60,
    session_id: str | None = None,
) -> None:
    """A storyboard plan_storyboard checked: its beats (each with the state
    shooting gives it) and the checklist."""
    init_schema()
    now = _now()
    with _lock, _connect() as connection:
        connection.execute(
            """
            INSERT INTO storyboards (plan_id, session_id, beats, checklist, target_seconds, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plan_id) DO UPDATE SET
                session_id = COALESCE(excluded.session_id, storyboards.session_id),
                beats = excluded.beats, checklist = excluded.checklist,
                target_seconds = excluded.target_seconds, updated_at = excluded.updated_at
            """,
            (plan_id, session_id, json.dumps(beats), json.dumps(checklist), target_seconds, now, now),
        )


def _storyboard(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result = dict(row)
    result["beats"] = _from_json(result["beats"], [])
    result["checklist"] = _from_json(result["checklist"], [])
    return result


def get_storyboard(plan_id: str) -> dict[str, Any] | None:
    init_schema()
    with _lock, _connect() as connection:
        row = connection.execute("SELECT * FROM storyboards WHERE plan_id = ?", (plan_id,)).fetchone()
    return _storyboard(row)


def session_storyboard(session_id: str) -> dict[str, Any] | None:
    """The storyboard a session shoots: the last one attached to it."""
    init_schema()
    with _lock, _connect() as connection:
        row = connection.execute(
            "SELECT * FROM storyboards WHERE session_id = ? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    return _storyboard(row)


def attach_storyboard(plan_id: str, session_id: str) -> None:
    init_schema()
    with _lock, _connect() as connection:
        # One storyboard per session: an earlier one lets go of it.
        connection.execute(
            "UPDATE storyboards SET session_id = NULL WHERE session_id = ? AND plan_id != ?",
            (session_id, plan_id),
        )
        connection.execute(
            "UPDATE storyboards SET session_id = ?, updated_at = ? WHERE plan_id = ?",
            (session_id, _now(), plan_id),
        )


def update_storyboard_beats(plan_id: str, beats: list[dict]) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            "UPDATE storyboards SET beats = ?, updated_at = ? WHERE plan_id = ?",
            (json.dumps(beats), _now(), plan_id),
        )


def update_session_beats(session_id: str, beats: list[dict]) -> None:
    """The planned lines review_session holds the take against."""
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            "UPDATE sessions SET beats = ? WHERE id = ?",
            (json.dumps(beats) if beats else None, session_id),
        )


def shift_steps(session_id: str, from_index: int, seconds: float) -> None:
    """Move steps later on the recording's clock: a pickup joined onto it."""
    init_schema()
    with _lock, _connect() as connection:
        connection.execute(
            "UPDATE steps SET offset_seconds = offset_seconds + ?, started_seconds = started_seconds + ? "
            "WHERE session_id = ? AND idx >= ?",
            (seconds, seconds, session_id, from_index),
        )


def delete_steps_from(session_id: str, from_index: int) -> None:
    init_schema()
    with _lock, _connect() as connection:
        connection.execute("DELETE FROM steps WHERE session_id = ? AND idx >= ?", (session_id, from_index))


def scrub_steps(session_id: str, indexes: Sequence[int]) -> None:
    """Empty these steps of what they recorded. The rows stay, out of the film:
    the renderer counts steps by their place in the list."""
    init_schema()
    with _lock, _connect() as connection:
        connection.executemany(
            "UPDATE steps SET target = '', url = '', title = '', narration_text = '', narration_clip = NULL, "
            "screenshot_path = NULL, offscreen = 1 WHERE session_id = ? AND idx = ?",
            [(session_id, int(index)) for index in indexes])


def next_step_index(session_id: str) -> int:
    init_schema()
    with _lock, _connect() as connection:
        return connection.execute(
            "SELECT COALESCE(MAX(idx) + 1, 0) FROM steps WHERE session_id = ?", (session_id,)
        ).fetchone()[0]
