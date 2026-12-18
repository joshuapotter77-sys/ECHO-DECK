import os
import re
import html as html_module
import random
import time
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote
import aiohttp
from yarl import URL
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

if os.access(".env", os.R_OK):
    load_dotenv(".env")


PINK = 0xFF1493

intents = discord.Intents(guilds=True, voice_states=True)

queues: dict[int, list[dict]] = {}
now_playing: dict[int, dict] = {}
now_playing_messages: dict[int, discord.Message] = {}
progress_tasks: dict[int, asyncio.Task] = {}

TEMP_DIR = Path("/tmp/echo-deck")

# Only messages created by this bot are ever tracked for cleanup.
bot_messages: dict[int, list[discord.Message]] = {}


STATS_DB = Path(os.environ.get("ECHO_DECK_STATS_DB", "data/media_stats.db"))


def init_stats_db():
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS media_stats (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                songs_requested INTEGER NOT NULL DEFAULT 0,
                total_duration INTEGER NOT NULL DEFAULT 0,
                last_track TEXT,
                last_requested_at INTEGER,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS play_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                url TEXT,
                uploader TEXT,
                duration INTEGER NOT NULL DEFAULT 0,
                requester_id INTEGER,
                requester_name TEXT,
                played_at INTEGER NOT NULL,
                auto_dj INTEGER NOT NULL DEFAULT 0
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS
                idx_play_history_guild_played
            ON play_history (
                guild_id,
                played_at DESC
            )
        """)


        db.execute("""
            CREATE TABLE IF NOT EXISTS favorites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                uploader TEXT,
                duration INTEGER NOT NULL DEFAULT 0,
                thumbnail TEXT,
                created_at INTEGER NOT NULL,
                UNIQUE (guild_id, user_id, url)
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_favorites_user
            ON favorites (
                guild_id,
                user_id,
                created_at DESC
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE,
                created_at INTEGER NOT NULL,
                UNIQUE (guild_id, user_id, name)
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                playlist_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                uploader TEXT,
                duration INTEGER NOT NULL DEFAULT 0,
                thumbnail TEXT,
                added_at INTEGER NOT NULL
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_playlist_tracks
            ON playlist_tracks (
                playlist_id,
                position
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                autodj_enabled INTEGER NOT NULL DEFAULT 0,
                updated_by INTEGER,
                updated_at INTEGER
            )
        """)

        db.commit()


def _record_song_request_sync(
    guild_id: int,
    user_id: int,
    display_name: str,
    title: str,
    duration: int,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.execute(
            """
            INSERT INTO media_stats (
                guild_id,
                user_id,
                display_name,
                songs_requested,
                total_duration,
                last_track,
                last_requested_at
            )
            VALUES (?, ?, ?, 1, ?, ?, ?)

            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET
                display_name = excluded.display_name,
                songs_requested = songs_requested + 1,
                total_duration = total_duration + excluded.total_duration,
                last_track = excluded.last_track,
                last_requested_at = excluded.last_requested_at
            """,
            (
                guild_id,
                user_id,
                display_name,
                max(0, int(duration or 0)),
                title,
                int(time.time()),
            ),
        )
        db.commit()


async def record_song_request(
    guild_id: int,
    user_id: int,
    display_name: str,
    title: str,
    duration: int,
):
    try:
        await asyncio.to_thread(
            _record_song_request_sync,
            guild_id,
            user_id,
            display_name,
            title,
            duration,
        )
    except Exception as e:
        # Stats should never stop music playback.
        print(f"Stats write failed: {e}", flush=True)


def _get_leaderboard_sync(guild_id: int):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        return db.execute(
            """
            SELECT
                user_id,
                display_name,
                songs_requested,
                total_duration,
                last_track
            FROM media_stats
            WHERE guild_id = ?
            ORDER BY songs_requested DESC, total_duration DESC
            LIMIT 10
            """,
            (guild_id,),
        ).fetchall()


async def get_leaderboard(guild_id: int):
    return await asyncio.to_thread(
        _get_leaderboard_sync,
        guild_id,
    )


def _get_user_stats_sync(guild_id: int, user_id: int):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        row = db.execute(
            """
            SELECT
                display_name,
                songs_requested,
                total_duration,
                last_track
            FROM media_stats
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ).fetchone()

        if row is None:
            return None

        rank = db.execute(
            """
            SELECT COUNT(*) + 1
            FROM media_stats
            WHERE guild_id = ?
              AND songs_requested > ?
            """,
            (
                guild_id,
                row["songs_requested"],
            ),
        ).fetchone()[0]

        return {
            "display_name": row["display_name"],
            "songs_requested": row["songs_requested"],
            "total_duration": row["total_duration"],
            "last_track": row["last_track"],
            "rank": rank,
        }


async def get_user_stats(guild_id: int, user_id: int):
    return await asyncio.to_thread(
        _get_user_stats_sync,
        guild_id,
        user_id,
    )


def _record_play_history_sync(
    guild_id: int,
    track: dict,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.execute(
            """
            INSERT INTO play_history (
                guild_id,
                title,
                url,
                uploader,
                duration,
                requester_id,
                requester_name,
                played_at,
                auto_dj
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                track.get("title", "Unknown Track"),
                track.get("url"),
                track.get("uploader"),
                max(0, int(track.get("duration") or 0)),
                track.get("requested_by_id"),
                track.get("requested_by_name"),
                int(time.time()),
                1 if track.get("auto_dj") else 0,
            ),
        )

        db.commit()


async def record_play_history(
    guild_id: int,
    track: dict,
):
    try:
        await asyncio.to_thread(
            _record_play_history_sync,
            guild_id,
            track.copy(),
        )

    except Exception as e:
        # History must never interrupt music playback.
        print(
            f"History write failed: {e}",
            flush=True,
        )


def _get_play_history_sync(
    guild_id: int,
    limit: int = 10,
    requester_id: int | None = None,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        return db.execute(
            """
            SELECT
                id,
                title,
                url,
                uploader,
                duration,
                requester_id,
                requester_name,
                played_at,
                auto_dj
            FROM play_history
            WHERE guild_id = ?
              AND (? IS NULL OR (requester_id = ? AND auto_dj = 0))
            ORDER BY played_at DESC, id DESC
            LIMIT ?
            """,
            (
                guild_id,
                requester_id,
                requester_id,
                max(1, min(int(limit), 20)),
            ),
        ).fetchall()


async def get_play_history(
    guild_id: int,
    limit: int = 10,
    requester_id: int | None = None,
):
    return await asyncio.to_thread(
        _get_play_history_sync,
        guild_id,
        limit,
        requester_id,
    )


# ============================================================
# ECHO DECK SAVED MUSIC
# ============================================================

def _clean_playlist_name(name: str) -> str:
    return " ".join(name.strip().split())[:40]


def _favorite_add_sync(
    guild_id: int,
    user_id: int,
    display_name: str,
    track: dict,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        cur = db.execute(
            """
            INSERT OR IGNORE INTO favorites (
                guild_id,
                user_id,
                display_name,
                title,
                url,
                uploader,
                duration,
                thumbnail,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                user_id,
                display_name,
                track.get("title", "Unknown Track"),
                track.get("url"),
                track.get("uploader"),
                max(0, int(track.get("duration") or 0)),
                track.get("thumbnail"),
                int(time.time()),
            ),
        )
        db.commit()
        return cur.rowcount > 0


async def favorite_add(
    guild_id: int,
    user_id: int,
    display_name: str,
    track: dict,
):
    return await asyncio.to_thread(
        _favorite_add_sync,
        guild_id,
        user_id,
        display_name,
        track.copy(),
    )


def _favorites_get_sync(guild_id: int, user_id: int):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row
        return db.execute(
            """
            SELECT *
            FROM favorites
            WHERE guild_id = ?
              AND user_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 20
            """,
            (guild_id, user_id),
        ).fetchall()


async def favorites_get(guild_id: int, user_id: int):
    return await asyncio.to_thread(
        _favorites_get_sync,
        guild_id,
        user_id,
    )


def _favorite_find_sync(
    guild_id: int,
    user_id: int,
    text: str,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row
        text = text.strip()

        return db.execute(
            """
            SELECT *
            FROM favorites
            WHERE guild_id = ?
              AND user_id = ?
              AND title COLLATE NOCASE LIKE ?
            ORDER BY
                CASE
                    WHEN title COLLATE NOCASE = ?
                    THEN 0
                    ELSE 1
                END,
                created_at DESC
            LIMIT 1
            """,
            (
                guild_id,
                user_id,
                f"%{text}%",
                text,
            ),
        ).fetchone()


async def favorite_find(
    guild_id: int,
    user_id: int,
    text: str,
):
    return await asyncio.to_thread(
        _favorite_find_sync,
        guild_id,
        user_id,
        text,
    )


def _favorite_remove_sync(
    guild_id: int,
    user_id: int,
    text: str,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row
        text = text.strip()

        row = db.execute(
            """
            SELECT id, title
            FROM favorites
            WHERE guild_id = ?
              AND user_id = ?
              AND title COLLATE NOCASE LIKE ?
            ORDER BY
                CASE
                    WHEN title COLLATE NOCASE = ?
                    THEN 0
                    ELSE 1
                END,
                created_at DESC
            LIMIT 1
            """,
            (
                guild_id,
                user_id,
                f"%{text}%",
                text,
            ),
        ).fetchone()

        if row is None:
            return None

        db.execute(
            "DELETE FROM favorites WHERE id = ?",
            (row["id"],),
        )
        db.commit()

        return row["title"]


async def favorite_remove(
    guild_id: int,
    user_id: int,
    text: str,
):
    return await asyncio.to_thread(
        _favorite_remove_sync,
        guild_id,
        user_id,
        text,
    )


def _playlist_create_sync(
    guild_id: int,
    user_id: int,
    name: str,
):
    name = _clean_playlist_name(name)

    if not name:
        return False

    try:
        with closing(sqlite3.connect(STATS_DB)) as db, db:
            db.execute(
                """
                INSERT INTO playlists (
                    guild_id,
                    user_id,
                    name,
                    created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    guild_id,
                    user_id,
                    name,
                    int(time.time()),
                ),
            )
            db.commit()
            return True

    except sqlite3.IntegrityError:
        return False


async def playlist_create_db(
    guild_id: int,
    user_id: int,
    name: str,
):
    return await asyncio.to_thread(
        _playlist_create_sync,
        guild_id,
        user_id,
        name,
    )


def _playlists_list_sync(
    guild_id: int,
    user_id: int,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        return db.execute(
            """
            SELECT
                p.id,
                p.name,
                COUNT(t.id) AS track_count
            FROM playlists p
            LEFT JOIN playlist_tracks t
              ON t.playlist_id = p.id
            WHERE p.guild_id = ?
              AND p.user_id = ?
            GROUP BY p.id
            ORDER BY p.created_at DESC
            """,
            (guild_id, user_id),
        ).fetchall()


async def playlists_list(
    guild_id: int,
    user_id: int,
):
    return await asyncio.to_thread(
        _playlists_list_sync,
        guild_id,
        user_id,
    )


def _playlist_get_sync(
    guild_id: int,
    user_id: int,
    name: str,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        playlist = db.execute(
            """
            SELECT id, name
            FROM playlists
            WHERE guild_id = ?
              AND user_id = ?
              AND name COLLATE NOCASE = ?
            LIMIT 1
            """,
            (
                guild_id,
                user_id,
                _clean_playlist_name(name),
            ),
        ).fetchone()

        if playlist is None:
            return None, []

        tracks = db.execute(
            """
            SELECT *
            FROM playlist_tracks
            WHERE playlist_id = ?
            ORDER BY position
            """,
            (playlist["id"],),
        ).fetchall()

        return playlist, tracks


async def playlist_get(
    guild_id: int,
    user_id: int,
    name: str,
):
    return await asyncio.to_thread(
        _playlist_get_sync,
        guild_id,
        user_id,
        name,
    )


def _playlist_add_sync(
    guild_id: int,
    user_id: int,
    name: str,
    track: dict,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        playlist = db.execute(
            """
            SELECT id
            FROM playlists
            WHERE guild_id = ?
              AND user_id = ?
              AND name COLLATE NOCASE = ?
            LIMIT 1
            """,
            (
                guild_id,
                user_id,
                _clean_playlist_name(name),
            ),
        ).fetchone()

        if playlist is None:
            return "missing"

        count = db.execute(
            """
            SELECT COUNT(*)
            FROM playlist_tracks
            WHERE playlist_id = ?
            """,
            (playlist["id"],),
        ).fetchone()[0]

        if count >= 20:
            return "full"

        duplicate = db.execute(
            """
            SELECT 1
            FROM playlist_tracks
            WHERE playlist_id = ?
              AND url = ?
            LIMIT 1
            """,
            (
                playlist["id"],
                track.get("url"),
            ),
        ).fetchone()

        if duplicate:
            return "duplicate"

        db.execute(
            """
            INSERT INTO playlist_tracks (
                playlist_id,
                position,
                title,
                url,
                uploader,
                duration,
                thumbnail,
                added_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                playlist["id"],
                count + 1,
                track.get("title", "Unknown Track"),
                track.get("url"),
                track.get("uploader"),
                max(0, int(track.get("duration") or 0)),
                track.get("thumbnail"),
                int(time.time()),
            ),
        )

        db.commit()

        return "added"


async def playlist_add_db(
    guild_id: int,
    user_id: int,
    name: str,
    track: dict,
):
    return await asyncio.to_thread(
        _playlist_add_sync,
        guild_id,
        user_id,
        name,
        track.copy(),
    )


def _playlist_remove_sync(
    guild_id: int,
    user_id: int,
    name: str,
    position: int,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        playlist = db.execute(
            """
            SELECT id
            FROM playlists
            WHERE guild_id = ?
              AND user_id = ?
              AND name COLLATE NOCASE = ?
            LIMIT 1
            """,
            (
                guild_id,
                user_id,
                _clean_playlist_name(name),
            ),
        ).fetchone()

        if playlist is None:
            return None

        track = db.execute(
            """
            SELECT id, title
            FROM playlist_tracks
            WHERE playlist_id = ?
              AND position = ?
            LIMIT 1
            """,
            (
                playlist["id"],
                position,
            ),
        ).fetchone()

        if track is None:
            return None

        db.execute(
            "DELETE FROM playlist_tracks WHERE id = ?",
            (track["id"],),
        )

        db.execute(
            """
            UPDATE playlist_tracks
            SET position = position - 1
            WHERE playlist_id = ?
              AND position > ?
            """,
            (
                playlist["id"],
                position,
            ),
        )

        db.commit()

        return track["title"]


async def playlist_remove_db(
    guild_id: int,
    user_id: int,
    name: str,
    position: int,
):
    return await asyncio.to_thread(
        _playlist_remove_sync,
        guild_id,
        user_id,
        name,
        position,
    )


def _playlist_delete_sync(
    guild_id: int,
    user_id: int,
    name: str,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        row = db.execute(
            """
            SELECT id, name
            FROM playlists
            WHERE guild_id = ?
              AND user_id = ?
              AND name COLLATE NOCASE = ?
            LIMIT 1
            """,
            (
                guild_id,
                user_id,
                _clean_playlist_name(name),
            ),
        ).fetchone()

        if row is None:
            return None

        db.execute(
            "DELETE FROM playlist_tracks WHERE playlist_id = ?",
            (row["id"],),
        )

        db.execute(
            "DELETE FROM playlists WHERE id = ?",
            (row["id"],),
        )

        db.commit()

        return row["name"]


async def playlist_delete_db(
    guild_id: int,
    user_id: int,
    name: str,
):
    return await asyncio.to_thread(
        _playlist_delete_sync,
        guild_id,
        user_id,
        name,
    )


def _autodj_get_sync(guild_id: int) -> bool:
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        row = db.execute(
            """
            SELECT autodj_enabled
            FROM guild_settings
            WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchone()

        return bool(row and row[0])


async def autodj_get(guild_id: int) -> bool:
    return await asyncio.to_thread(
        _autodj_get_sync,
        guild_id,
    )


def _autodj_set_sync(
    guild_id: int,
    enabled: bool,
    user_id: int,
):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.execute(
            """
            INSERT INTO guild_settings (
                guild_id,
                autodj_enabled,
                updated_by,
                updated_at
            )
            VALUES (?, ?, ?, ?)

            ON CONFLICT(guild_id)
            DO UPDATE SET
                autodj_enabled = excluded.autodj_enabled,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (
                guild_id,
                int(enabled),
                user_id,
                int(time.time()),
            ),
        )
        db.commit()


async def autodj_set(
    guild_id: int,
    enabled: bool,
    user_id: int,
):
    await asyncio.to_thread(
        _autodj_set_sync,
        guild_id,
        enabled,
        user_id,
    )


def _autodj_recent_sync(guild_id: int):
    with closing(sqlite3.connect(STATS_DB)) as db, db:
        db.row_factory = sqlite3.Row

        return db.execute(
            """
            SELECT title, url
            FROM play_history
            WHERE guild_id = ?
            ORDER BY played_at DESC, id DESC
            LIMIT 12
            """,
            (guild_id,),
        ).fetchall()


async def autodj_recent(guild_id: int):
    return await asyncio.to_thread(
        _autodj_recent_sync,
        guild_id,
    )


# ---------------------------------------------------------------------------
# Auto-DJ
#
# Each server gets a "station" anchored to the last song a person asked for.
# Tracks come from YouTube's own radio mix for that song, which keeps the
# picks in the same style instead of drifting further away with every song.
# Auto-DJ picks never become the new anchor, which is what used to send the
# station off the rails after a few tracks.
# ---------------------------------------------------------------------------
autodj_stations: dict[int, dict] = {}

AUTODJ_MIN_SECONDS = 60
AUTODJ_MAX_SECONDS = 900
AUTODJ_MIX_SIZE = 40
AUTODJ_SKIP_WORDS = (
    "full album", "full ep", "greatest hits", "best of", "compilation",
    "nonstop", "non-stop", "mixtape", "dj set", "live stream", "livestream",
    "24/7", "1 hour", "one hour", "2 hour", "10 hours", "hour loop",
    "playlist", "megamix", "type beat", "karaoke", "instrumental version",
    "sleep music", "study music", "lofi mix", "full movie", "reaction",
)


def youtube_video_id(url: str):
    """Video id from any YouTube URL, else None."""
    if not url:
        return None

    parsed = urlparse(str(url))
    host = (parsed.hostname or "").lower()

    if host in {"youtu.be", "www.youtu.be"}:
        candidate = parsed.path.strip("/").split("/", 1)[0]
    elif host.endswith("youtube.com"):
        if parsed.path == "/watch":
            candidate = (parse_qs(parsed.query).get("v") or [""])[0]
        elif parsed.path.startswith(("/shorts/", "/live/", "/embed/")):
            parts = parsed.path.strip("/").split("/")
            candidate = parts[1] if len(parts) > 1 else ""
        else:
            candidate = ""
    else:
        return None

    return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate or "") else None


def looks_like_a_song(title: str, duration) -> bool:
    """Filter out mixes, hour-long uploads and other non-song results."""
    text = (title or "").casefold()

    if any(word in text for word in AUTODJ_SKIP_WORDS):
        return False

    if duration is None:
        return True

    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        return True

    return AUTODJ_MIN_SECONDS <= seconds <= AUTODJ_MAX_SECONDS


def _fetch_mix_sync(video_id: str):
    """YouTube's radio mix for one video, as flat entries."""
    url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
    opts = dict(YDL_SEARCH_OPTS)
    opts.update({
        "extract_flat": "in_playlist",
        "playlistend": AUTODJ_MIX_SIZE,
        "noplaylist": False,
    })

    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


async def fetch_mix_tracks(video_id: str):
    """Related songs for a seed video, newest station material first."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id or ""):
        return []

    try:
        info = await asyncio.to_thread(_fetch_mix_sync, video_id)
    except Exception as e:
        print(f"Auto-DJ mix lookup failed for {video_id}: {e}", flush=True)
        return []

    tracks = []

    for entry in (info or {}).get("entries") or []:
        if not entry:
            continue

        ident = entry.get("id")

        if not ident or not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(ident)):
            continue

        title = entry.get("title") or "Unknown title"

        if not looks_like_a_song(title, entry.get("duration")):
            continue

        tracks.append({
            "url": f"https://www.youtube.com/watch?v={ident}",
            "title": title,
            "duration": entry.get("duration"),
            "thumbnail": (
                (entry.get("thumbnails") or [{}])[-1].get("url")
                or f"https://i.ytimg.com/vi/{ident}/hqdefault.jpg"
            ),
            "uploader": entry.get("uploader") or entry.get("channel"),
        })

    return tracks


SONG_DECORATION = re.compile(
    r"""\s*[\(\[][^\)\]]*(official|lyric|audio|video|visuali[sz]er|remaster|
        hd|hq|4k|8k|mv|m/v|explicit|clean|full|live|version|edit|mix)[^\)\]]*[\)\]]""",
    re.IGNORECASE | re.VERBOSE,
)


def song_key(title: str) -> str:
    """
    Loose identity for a song, so the same track uploaded twice with
    different decoration ("... (Lyrics)" vs "... (Official Video)")
    is treated as one song.
    """
    text = (title or "").casefold()
    text = SONG_DECORATION.sub(" ", text)
    text = re.sub(r"\b(official|lyrics?|audio|video|remastered|hd|hq|4k|mv)\b", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)

    return " ".join(text.split())


def autodj_station(guild_id: int) -> dict:
    return autodj_stations.setdefault(guild_id, {
        "seed_url": None,
        "seed_title": "",
        "seed_artist": "",
        "pool": [],
        "played": set(),
        "played_keys": set(),
        "used_seeds": set(),
    })


def set_autodj_seed(guild_id: int, track: dict):
    """Anchor the station to a song a person chose."""
    url = track.get("url")
    station = autodj_station(guild_id)

    if url and station.get("seed_url") == url:
        return

    autodj_stations[guild_id] = {
        "seed_url": url,
        "seed_title": track.get("title") or "",
        "seed_artist": track.get("uploader") or "",
        "pool": [],
        "played": set(),
        "played_keys": {song_key(track.get("title"))} - {""},
        "used_seeds": set(),
    }


def clear_autodj_station(guild_id: int):
    autodj_stations.pop(guild_id, None)


async def build_autodj_track(guild: discord.Guild, previous: dict):
    """Pick the next Auto-DJ song for this server."""
    station = autodj_station(guild.id)

    # After a restart, or if Auto-DJ was switched on mid-song, anchor to
    # whatever is playing now.
    if not station.get("seed_url"):
        set_autodj_seed(guild.id, previous or {})
        station = autodj_station(guild.id)

    recent = await autodj_recent(guild.id)
    recent_urls = {row["url"] for row in recent if row["url"]}
    recent_keys = {song_key(row["title"]) for row in recent if row["title"]} - {""}
    previous_url = (previous or {}).get("url")

    # The same song re-uploaded under another link still counts as a repeat.
    blocked_keys = {
        song_key(station.get("seed_title")),
        song_key((previous or {}).get("title")),
    } - {""}

    def acceptable(candidate, strict=True):
        url = candidate.get("url")
        key = song_key(candidate.get("title"))

        if not url or url == previous_url or url == station.get("seed_url"):
            return False
        if key and key in blocked_keys:
            return False
        if url in station["played"] or (key and key in station["played_keys"]):
            return False
        if strict and (url in recent_urls or (key and key in recent_keys)):
            return False

        return True

    def finish(candidate, note):
        station["played"].add(candidate["url"])
        station["played_keys"].add(song_key(candidate.get("title")))
        station["played_keys"].discard("")
        candidate = dict(candidate)
        candidate["requested_by_id"] = None
        candidate["requested_by_name"] = "Auto-DJ"
        candidate["requested_by_mention"] = "Auto-DJ"
        candidate["auto_dj"] = True
        print(f"Auto-DJ {note}: {candidate.get('title')}", flush=True)
        return candidate

    # 1. Anything already queued up from the current mix.
    while station["pool"]:
        candidate = station["pool"].pop(0)

        if acceptable(candidate):
            return finish(candidate, "mix pick")

    # 2. Refill from YouTube's radio: first the anchor song, then songs the
    #    station has already played (same style, new branches).
    mix_seeds = []
    anchor_id = youtube_video_id(station.get("seed_url"))

    if anchor_id and anchor_id not in station["used_seeds"]:
        mix_seeds.append(anchor_id)

    branch_ids = [
        vid for vid in (youtube_video_id(u) for u in station["played"])
        if vid and vid not in station["used_seeds"]
    ]
    random.shuffle(branch_ids)
    mix_seeds.extend(branch_ids[:3])

    previous_id = youtube_video_id(previous_url)

    if previous_id and previous_id not in station["used_seeds"]:
        mix_seeds.append(previous_id)

    for seed_id in mix_seeds:
        station["used_seeds"].add(seed_id)
        tracks = await fetch_mix_tracks(seed_id)

        if not tracks:
            continue

        station["pool"] = [t for t in tracks if acceptable(t)]

        if station["pool"]:
            return finish(station["pool"].pop(0), "mix pick")

    # 3. No usable mix (non-YouTube anchor, or everything already played):
    #    search around the anchor artist and title.
    artist = (station.get("seed_artist") or "").strip()
    artist = re.sub(r"\s*-\s*Topic$", "", artist, flags=re.IGNORECASE)
    title = (station.get("seed_title") or "").strip()
    queries = []

    if artist:
        queries += [
            f"{artist} official audio",
            f"{artist} songs",
            f"artists similar to {artist}",
        ]

    if title:
        queries += [f"{title} official audio", f"songs like {title}"]

    for query in queries:
        try:
            candidate = await extract_track(query)
        except Exception as e:
            print(f"Auto-DJ search failed for {query!r}: {e}", flush=True)
            continue

        if not candidate or not looks_like_a_song(
            candidate.get("title"), candidate.get("duration")
        ):
            continue

        if acceptable(candidate):
            return finish(candidate, "search pick")

    # 4. Saved favourites, then older history, before giving up.
    def load_saved_rows():
        with closing(sqlite3.connect(STATS_DB)) as db, db:
            db.row_factory = sqlite3.Row

            favorites = db.execute(
                """
                SELECT title, url FROM favorites
                WHERE guild_id = ?
                ORDER BY created_at DESC LIMIT 40
                """,
                (guild.id,),
            ).fetchall()

            history = db.execute(
                """
                SELECT title, url FROM play_history
                WHERE guild_id = ? AND url IS NOT NULL
                ORDER BY played_at DESC, id DESC LIMIT 60
                """,
                (guild.id,),
            ).fetchall()

            return favorites, history

    favorites, older_history = await asyncio.to_thread(load_saved_rows)
    saved = [dict(row) for row in favorites] + [dict(row) for row in older_history]
    random.shuffle(saved)

    for row in saved:
        candidate = {
            "url": row.get("url"),
            "title": row.get("title") or "Unknown title",
            "duration": None,
            "thumbnail": None,
            "uploader": None,
        }

        if not acceptable(candidate, strict=False):
            continue

        try:
            full = await extract_track(candidate["url"])
        except Exception:
            continue

        if full and acceptable(full, strict=False):
            return finish(full, "replayed a saved track")

    # 5. Let the station start over rather than going silent.
    if station["played"]:
        print("Auto-DJ restarting the station from the anchor song.", flush=True)
        station["played"] = set()
        station["played_keys"] = set()
        station["used_seeds"] = set()
        station["pool"] = []

        if anchor_id:
            tracks = await fetch_mix_tracks(anchor_id)
            station["used_seeds"].add(anchor_id)
            station["pool"] = [t for t in tracks if acceptable(t, strict=False)]

            if station["pool"]:
                return finish(station["pool"].pop(0), "restarted the station")

    print("Auto-DJ could not find another track.", flush=True)
    return None


class VoiceUnavailable(Exception):
    """Safe instructions for the requesting user."""


async def join_player(interaction):
    guild = interaction.guild
    channel = getattr(interaction.user.voice, "channel", None)
    if not channel:
        raise VoiceUnavailable("Join a voice channel first.")
    voice = guild.voice_client
    if voice:
        if not voice.is_connected():
            raise VoiceUnavailable("Voice is reconnecting. Try again shortly.")
        if voice.channel != channel:
            raise VoiceUnavailable("Join my current voice channel to queue music.")
        return voice
    permissions = channel.permissions_for(guild.me)
    if not permissions.connect or not permissions.speak:
        raise VoiceUnavailable("I need Connect and Speak in this voice channel.")
    try:
        return await channel.connect()
    except Exception as error:
        print(f"Voice connection failed: {type(error).__name__}", flush=True)
        raise VoiceUnavailable("Could not join voice. Check the channel and try again.") from error


async def queue_saved_rows(
    interaction: discord.Interaction,
    rows,
):
    guild = interaction.guild
    voice = await join_player(interaction)

    queue = get_queue(guild.id)

    idle = (
        not queue
        and guild.id not in now_playing
        and not voice.is_playing()
        and not voice.is_paused()
    )

    added = 0
    failed = 0

    for row in rows:
        try:
            track = await extract_track(row["url"])
        except Exception as e:
            print(
                f"Saved track resolve failed: {e}",
                flush=True,
            )
            failed += 1
            continue

        track["requested_by_id"] = interaction.user.id
        track["requested_by_name"] = interaction.user.display_name
        track["requested_by_mention"] = interaction.user.mention
        set_autodj_seed(guild.id, track)

        queue.append(track)

        await record_song_request(
            guild.id,
            interaction.user.id,
            interaction.user.display_name,
            track.get("title", "Unknown Track"),
            track.get("duration", 0),
        )

        added += 1

    if idle and added and guild.id not in now_playing and guild.voice_client is voice:
        await play_next(guild)
        if guild.id in now_playing:
            message = await interaction.channel.send(embed=now_playing_embed(guild), view=MusicView(guild.id))
            now_playing_messages[guild.id] = message
            track_bot_message(message)
            await refresh_now_playing(guild)

    return added, failed




def track_bot_message(message: discord.Message):
    # Webhook/follow-up messages can occasionally arrive without
    # a guild object. Never let message cleanup break /play.
    if message.guild is None:
        return

    bot_messages.setdefault(message.guild.id, []).append(message)

    # Keep only a small recent history.
    bot_messages[message.guild.id] = bot_messages[message.guild.id][-25:]


async def cleanup_bot_messages(guild: discord.Guild, keep: discord.Message | None = None):
    messages = bot_messages.get(guild.id, [])
    if not messages:
        return

    remaining = []

    for message in messages:
        if keep is not None and message.id == keep.id:
            remaining.append(message)
            continue

        # Safety check: only delete messages authored by this bot.
        if bot.user and message.author.id != bot.user.id:
            remaining.append(message)
            continue

        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            remaining.append(message)

    bot_messages[guild.id] = remaining


async def cleanup_temp_file(track: dict):
    temp_path = track.get("temp_path")
    if not temp_path:
        return

    try:
        Path(temp_path).unlink(missing_ok=True)
    except OSError as e:
        print(f"Temp cleanup failed for {temp_path}: {e}", flush=True)

    track["temp_path"] = None


async def download_attachment(attachment: discord.Attachment) -> str:
    filename = Path(attachment.filename).name
    suffix = Path(filename).suffix.lower()

    allowed = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".webm"}
    if suffix not in allowed:
        raise RuntimeError(
            "Unsupported audio file. Use MP3, WAV, OGG, M4A, FLAC, AAC or WEBM."
        )

    if attachment.size and attachment.size > 50 * 1024 * 1024:
        raise RuntimeError("Audio uploads are limited to 50 MB.")

    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    path = TEMP_DIR / f"{int(time.time() * 1000)}-{safe_name}"

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                attachment.url,
                timeout=aiohttp.ClientTimeout(total=60)
            ) as response:
                if response.status != 200:
                    raise RuntimeError(
                        f"Discord returned HTTP {response.status} for the upload."
                    )

                data = await response.read()

        except asyncio.TimeoutError:
            raise RuntimeError("The Discord upload took too long to download.")
        except aiohttp.ClientError as e:
            raise RuntimeError(f"Couldn't download the Discord upload: {e}")

    if len(data) > 50 * 1024 * 1024:
        raise RuntimeError("Audio uploads are limited to 50 MB.")

    path.write_bytes(data)
    return str(path)


class GuildOnlyTree(app_commands.CommandTree):
    """Music commands need a server voice channel, so refuse them in DMs."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Echo Deck works inside a Discord server. Use it from a server text channel.",
                ephemeral=True,
            )
            return False
        return True


class EchoDeckBot(commands.Bot):
    async def setup_hook(self):
        # Commands are registered once, globally, so every server the bot
        # joins gets the same set without a per-server copy.
        global_synced = await self.tree.sync()
        print(f"Synced {len(global_synced)} global command(s)", flush=True)

    async def on_ready(self):
        print(f"Ready in {len(self.guilds)} server(s)", flush=True)

    async def on_guild_join(self, guild: discord.Guild):
        print(f"Joined server {guild.id}", flush=True)

    async def on_guild_remove(self, guild: discord.Guild):
        # Drop any in-memory playback state for the server that removed us.
        repeat_tracks.discard(guild.id)
        volumes.pop(guild.id, None)
        queues.pop(guild.id, None)
        now_playing.pop(guild.id, None)
        clear_autodj_station(guild.id)
        now_playing_messages.pop(guild.id, None)
        bot_messages.pop(guild.id, None)
        task = progress_tasks.pop(guild.id, None)
        if task:
            task.cancel()
        print(f"Removed from server {guild.id}", flush=True)


bot = EchoDeckBot(command_prefix="!", intents=intents, tree_cls=GuildOnlyTree,
               allowed_mentions=discord.AllowedMentions.none())


def can_manage_music(member: discord.Member) -> bool:
    """Use Discord permissions rather than role names, which differ by server."""
    return bool(
        member.guild_permissions.administrator
        or member.guild_permissions.manage_guild
        or (member.guild is not None and member.guild.owner_id == member.id)
    )


def in_voice(interaction: discord.Interaction) -> bool:
    return bool(interaction.user.voice and interaction.user.voice.channel)


def get_queue(guild_id: int) -> list[dict]:
    return queues.setdefault(guild_id, [])


# ---------------------------------------------------------------------------
# Supported music links
#
# PLAYABLE_HOSTS stream directly through yt-dlp.
# RESOLVE_HOSTS are looked up for "artist - title", then matched on YouTube,
# because those services do not hand out a playable audio stream.
# Anything not listed here is refused, so the bot can never be pointed at a
# private address or an arbitrary site.
# ---------------------------------------------------------------------------
PLAYABLE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be",
    "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com",
}
PLAYABLE_HOST_SUFFIXES = (".bandcamp.com",)

RESOLVE_HOSTS = {
    "open.spotify.com": "spotify",
    "play.spotify.com": "spotify",
    "spotify.link": "spotify",
    "link.tospotify.com": "spotify",
    "music.apple.com": "apple",
    "geo.music.apple.com": "apple",
    "itunes.apple.com": "apple",
    "music.amazon.com": "amazon",
    "music.amazon.co.uk": "amazon",
    "music.amazon.com.au": "amazon",
    "music.amazon.ca": "amazon",
    "music.amazon.de": "amazon",
    "amazon.com": "amazon",
    "www.deezer.com": "deezer",
    "deezer.com": "deezer",
    "link.deezer.com": "deezer",
    "dzr.page.link": "deezer",
    "tidal.com": "tidal",
    "www.tidal.com": "tidal",
    "listen.tidal.com": "tidal",
    "music.youtube.com.": "youtube",
    "pandora.com": "generic",
    "www.pandora.com": "generic",
    "napster.com": "generic",
    "audiomack.com": "generic",
    "www.audiomack.com": "generic",
    "music.yandex.com": "generic",
    "song.link": "odesli",
    "album.link": "odesli",
    "odesli.co": "odesli",
}
# Hosts the bot may call for metadata lookups (APIs behind the services above).
METADATA_HOSTS = {
    "open.spotify.com", "spotify.link", "link.tospotify.com", "play.spotify.com",
    "itunes.apple.com", "music.apple.com", "geo.music.apple.com",
    "api.deezer.com", "www.deezer.com", "deezer.com", "link.deezer.com", "dzr.page.link",
    "tidal.com", "www.tidal.com", "listen.tidal.com",
    "music.amazon.com", "music.amazon.co.uk", "music.amazon.com.au",
    "music.amazon.ca", "music.amazon.de", "amazon.com",
    "api.song.link", "song.link", "album.link", "odesli.co",
    "www.pandora.com", "pandora.com", "www.audiomack.com", "audiomack.com",
    "music.yandex.com", "napster.com",
}
MAX_LINK_TRACKS = 50          # cap on how much of an album/playlist is queued
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _url_host(url: str):
    """Return the lowercase hostname of a plain http(s) URL, else None."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None

    host = (parsed.hostname or "").lower().rstrip(".")

    if parsed.scheme not in {"http", "https"}:
        return None
    if parsed.username or parsed.password:
        return None
    if parsed.port not in {None, 80, 443}:
        return None
    if not host:
        return None

    return host


def is_supported_link(url: str) -> bool:
    """True for links yt-dlp may fetch directly (keeps it off private addresses)."""
    host = _url_host(url)

    if not host:
        return False

    return (
        host in PLAYABLE_HOSTS
        or host.endswith(PLAYABLE_HOST_SUFFIXES)
    )


def link_service(url: str):
    """'playable' for direct streams, a service name for lookup-only links, else None."""
    host = _url_host(url)

    if not host:
        return None
    if host in PLAYABLE_HOSTS or host.endswith(PLAYABLE_HOST_SUFFIXES):
        return "playable"

    return RESOLVE_HOSTS.get(host)


def looks_like_link(text: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text.strip()))


async def fetch_metadata(url: str, as_json: bool = False):
    """
    GET a page or API response from an allowlisted music service.

    Redirects are followed by hand so every hop is re-checked against the
    allowlist, and the body is size-capped.
    """
    timeout = aiohttp.ClientTimeout(total=20)
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "application/json" if as_json else "text/html,application/xhtml+xml",
    }
    current = url.strip()

    async with aiohttp.ClientSession(
        timeout=timeout,
        headers=headers,
        max_line_size=65536,   # some stores send very large headers
        max_field_size=65536,
    ) as session:
        for _ in range(6):
            host = _url_host(current)

            if not host or host not in METADATA_HOSTS:
                raise RuntimeError("That link is not a supported music service.")

            async with session.get(current, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")

                    if not location:
                        raise RuntimeError("That link redirected nowhere.")

                    current = str(URL(current).join(URL(location)))
                    continue

                if response.status != 200:
                    raise RuntimeError(
                        f"{host} returned status {response.status}."
                    )

                chunks, total = [], 0

                async for chunk in response.content.iter_chunked(65536):
                    chunks.append(chunk)
                    total += len(chunk)

                    if total > 4_000_000:
                        break

                text = b"".join(chunks).decode("utf-8", "replace")

                if as_json:
                    try:
                        return json.loads(text), current
                    except ValueError:
                        raise RuntimeError(f"{host} sent an unreadable response.")

                return text, current

    raise RuntimeError("That link redirected too many times.")


def _clean_text(value) -> str:
    return " ".join(html_module.unescape(str(value or "")).split())


def _seed(title, artist="") -> dict:
    title = _clean_text(title)
    artist = _clean_text(artist)
    return {"title": title, "artist": artist} if title else None


def _meta_content(page: str, *keys) -> str:
    """Pull a <meta> value by property/name, trying each key in order."""
    for key in keys:
        match = re.search(
            r'<meta[^>]+(?:property|name)=["\']' + re.escape(key)
            + r'["\'][^>]*content=["\']([^"\']*)["\']',
            page, re.IGNORECASE,
        ) or re.search(
            r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']'
            + re.escape(key) + r'["\']',
            page, re.IGNORECASE,
        )

        if match and match.group(1).strip():
            return _clean_text(match.group(1))

    return ""


async def resolve_spotify(url: str):
    """Spotify track, album, playlist or artist link -> list of song seeds."""
    match = re.search(
        r"(?:open\.spotify\.com|play\.spotify\.com)/(?:intl-[^/]+/)?"
        r"(track|album|playlist|artist|episode|show)/([A-Za-z0-9]+)",
        url,
    )

    if not match:
        # Short spotify.link URL: follow it first, then read the real one.
        page, final = await fetch_metadata(url)
        match = re.search(
            r"(?:open\.spotify\.com)/(?:intl-[^/]+/)?"
            r"(track|album|playlist|artist|episode|show)/([A-Za-z0-9]+)",
            final,
        ) or re.search(
            r"open\.spotify\.com/(?:intl-[^/]+/)?"
            r"(track|album|playlist|artist)/([A-Za-z0-9]+)",
            page,
        )

    if not match:
        raise RuntimeError("That Spotify link did not point at anything playable.")

    kind, ident = match.group(1), match.group(2)

    if kind in {"episode", "show"}:
        raise RuntimeError("Spotify podcasts can't be played. Try a song, album or playlist.")

    page, _ = await fetch_metadata(
        f"https://open.spotify.com/embed/{kind}/{ident}"
    )
    data = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S
    )
    seeds, label = [], ""

    if data:
        try:
            entity = (
                json.loads(data.group(1))
                .get("props", {}).get("pageProps", {})
                .get("state", {}).get("data", {}).get("entity", {})
            )
        except ValueError:
            entity = {}

        label = _clean_text(entity.get("title"))

        for item in (entity.get("trackList") or [])[:MAX_LINK_TRACKS]:
            seed = _seed(item.get("title"), item.get("subtitle"))

            if seed:
                seeds.append(seed)

        if not seeds and entity.get("title"):
            seeds.append(_seed(entity.get("title"), entity.get("subtitle")))

    if not seeds:
        # Fall back to the public oEmbed endpoint.
        info, _ = await fetch_metadata(
            "https://open.spotify.com/oembed?url=" + quote(url, safe=""),
            as_json=True,
        )
        seed = _seed(info.get("title"), info.get("author_name"))

        if not seed:
            raise RuntimeError("Spotify did not return track details.")

        seeds = [seed]
        label = seed["title"]

    return seeds, label or (seeds[0]["title"] if seeds else "")


async def resolve_apple(url: str):
    """Apple Music song, album or playlist link -> list of song seeds."""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    track_id = (query.get("i") or [None])[0]
    path = parsed.path

    ids = re.findall(r"/(\d{6,})", path)
    album_id = ids[-1] if ids else None
    is_song_page = "/song/" in path

    lookup = None

    if track_id and track_id.isdigit():
        lookup = f"https://itunes.apple.com/lookup?id={track_id}"
    elif is_song_page and album_id:
        lookup = f"https://itunes.apple.com/lookup?id={album_id}"
    elif album_id:
        lookup = (
            f"https://itunes.apple.com/lookup?id={album_id}"
            f"&entity=song&limit={MAX_LINK_TRACKS}"
        )

    lookups = [lookup] if lookup else []

    if track_id and album_id and not is_song_page:
        # Second chance: list the album and pick the linked track.
        lookups.append(
            f"https://itunes.apple.com/lookup?id={album_id}"
            f"&entity=song&limit={MAX_LINK_TRACKS}"
        )

    for attempt, lookup in enumerate(lookups):
        try:
            info, _ = await fetch_metadata(lookup, as_json=True)
        except RuntimeError:
            continue

        results = info.get("results") or []

        if attempt and track_id:
            # Keep only the track the link pointed at, if it is in the album.
            exact = [
                r for r in results
                if str(r.get("trackId") or "") == str(track_id)
            ]
            results = exact or results

        songs = [r for r in results if r.get("wrapperType") == "track"]
        collection = next(
            (r for r in results if r.get("wrapperType") == "collection"), None
        )
        seeds = []

        for row in songs[:MAX_LINK_TRACKS]:
            seed = _seed(row.get("trackName"), row.get("artistName"))

            if seed:
                seeds.append(seed)

        if seeds:
            label = _clean_text(
                (collection or {}).get("collectionName")
                or (seeds[0]["title"] if len(seeds) == 1 else "")
            )
            return seeds, label

    # Playlists and anything the lookup API does not cover: read the page tags.
    page, _ = await fetch_metadata(url)
    title = _meta_content(page, "apple:title", "og:title", "twitter:title")
    artist = ""

    pretty = re.match(r"^(.*?)\s+by\s+(.*?)\s+on Apple Music$", title, re.IGNORECASE)

    if pretty:
        title, artist = pretty.group(1), pretty.group(2)
    else:
        title = re.sub(r"\s+on Apple Music$", "", title, flags=re.IGNORECASE)
        artist = _meta_content(page, "music:musician_name", "og:music:musician")

    seed = _seed(title, artist)

    if not seed or seed["title"].casefold().startswith("apple music"):
        raise RuntimeError(
            "Apple Music didn't return the song details for that link. "
            "Try the song's own link, or paste the song name."
        )

    return [seed], seed["title"]


async def resolve_deezer(url: str):
    """Deezer track, album or playlist link -> list of song seeds."""
    match = re.search(r"deezer\.com/(?:[a-z]{2}/)?(track|album|playlist)/(\d+)", url)

    if not match:
        page, final = await fetch_metadata(url)
        match = re.search(
            r"deezer\.com/(?:[a-z]{2}/)?(track|album|playlist)/(\d+)", final
        ) or re.search(r"deezer\.com/(?:[a-z]{2}/)?(track|album|playlist)/(\d+)", page)

    if not match:
        raise RuntimeError("That Deezer link did not point at anything playable.")

    kind, ident = match.group(1), match.group(2)
    info, _ = await fetch_metadata(
        f"https://api.deezer.com/{kind}/{ident}", as_json=True
    )

    if info.get("error"):
        raise RuntimeError("Deezer could not find that.")

    if kind == "track":
        seed = _seed(info.get("title"), (info.get("artist") or {}).get("name"))

        if not seed:
            raise RuntimeError("Deezer did not return track details.")

        return [seed], seed["title"]

    rows = (info.get("tracks") or {}).get("data") or []
    seeds = []

    for row in rows[:MAX_LINK_TRACKS]:
        seed = _seed(
            row.get("title"),
            (row.get("artist") or {}).get("name")
            or (info.get("artist") or {}).get("name"),
        )

        if seed:
            seeds.append(seed)

    if not seeds:
        raise RuntimeError("That Deezer album or playlist looks empty.")

    return seeds, _clean_text(info.get("title"))


async def resolve_odesli(url: str):
    """song.link / album.link share pages -> song seed."""
    page, _ = await fetch_metadata(url)
    title = _meta_content(page, "og:title", "twitter:title")
    artist = _meta_content(page, "og:description", "twitter:description")

    # These pages title themselves "Song by Artist" and describe themselves
    # "Listen to Song by Artist on ...".
    pretty = re.match(r"^(.*?)\s+by\s+(.+)$", title, re.IGNORECASE)

    if pretty:
        title, artist = pretty.group(1), pretty.group(2)
    else:
        listen = re.match(
            r"^Listen to\s+(.*?)\s+by\s+([^.|]+)", artist, re.IGNORECASE
        )

        if listen:
            title, artist = listen.group(1), listen.group(2)
        else:
            artist = ""

    seed = _seed(title, artist)

    if not seed:
        raise RuntimeError("That share link did not return track details.")

    return [seed], seed["title"]


async def resolve_generic(url: str, service: str):
    """Tidal, Amazon Music and friends: read the page's own title tags."""
    page, _ = await fetch_metadata(url)
    title = _meta_content(page, "og:title", "twitter:title", "title")

    if not title:
        match = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        title = _clean_text(match.group(1)) if match else ""

    description = _meta_content(page, "og:description", "twitter:description")
    artist = ""

    for pattern in (
        r"^(.*?)\s+(?:by|-)\s+(.*?)\s+on (?:TIDAL|Amazon Music|Pandora|Audiomack)",
        r"^(.*?)\s+by\s+(.+)$",
    ):
        pretty = re.match(pattern, title, re.IGNORECASE)

        if pretty:
            title, artist = pretty.group(1), pretty.group(2)
            break

    title = re.sub(
        r"\s*[-|]\s*(TIDAL|Amazon Music|Pandora|Audiomack|Deezer|Napster).*$",
        "", title, flags=re.IGNORECASE,
    ).strip()

    if not artist and description:
        by_line = re.search(r"(?:by|Artist:)\s+([^.,|]{2,60})", description, re.IGNORECASE)

        if by_line:
            artist = _clean_text(by_line.group(1))

    seed = _seed(title, artist)
    placeholder = {
        "amazon music", "tidal", "pandora", "audiomack", "napster",
        "listen on tidal", "amazon", "music", "deezer", "yandex music",
    }

    if (
        not seed
        or len(seed["title"]) < 2
        or seed["title"].casefold() in placeholder
    ):
        raise RuntimeError(
            f"Couldn't read the song details from that {service} link "
            "(the page hides them from apps). Paste the song name instead, "
            "or use a YouTube, Spotify, Apple Music, SoundCloud or Deezer link."
        )

    return [seed], seed["title"]


async def resolve_music_link(url: str):
    """
    Turn a music-service link into song seeds.

    Returns (seeds, label); seeds are {"title", "artist"} dicts that get
    matched on YouTube for playback.
    """
    service = link_service(url)

    if service == "spotify":
        return await resolve_spotify(url)
    if service == "apple":
        return await resolve_apple(url)
    if service == "deezer":
        return await resolve_deezer(url)
    if service == "odesli":
        return await resolve_odesli(url)
    if service in {"tidal", "amazon", "generic"}:
        return await resolve_generic(url, service or "that site")

    raise RuntimeError("That link type isn't supported.")


def seed_query(seed: dict) -> str:
    """Build the YouTube search text for a resolved song."""
    title = seed.get("title", "")
    artist = seed.get("artist", "")

    if artist and artist.casefold() not in title.casefold():
        return f"{artist} - {title}"

    return title


def exact_youtube_url(url: str) -> str:
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    video_id = None

    if host in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/", 1)[0]

    elif host in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    }:
        if parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [None])[0]

        elif parsed.path.startswith(("/shorts/", "/live/")):
            parts = parsed.path.strip("/").split("/")
            if len(parts) > 1:
                video_id = parts[1]

    if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return f"https://www.youtube.com/watch?v={video_id}"

    return url.strip()


YDL_SEARCH_OPTS = {
    "format": "bestaudio/best",
    "js_runtimes": {"node": {}},
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    # Never fall back to yt-dlp's generic extractor (it fetches any URL).
    "allowed_extractors": ["youtube.*", "soundcloud.*", "Bandcamp.*"],
}


def youtube_score(search_term: str, entry: dict) -> int:
    def clean(value):
        return re.sub(
            r"[\W_]+",
            " ",
            (value or "").lower(),
        ).strip()

    query = clean(search_term)
    title = clean(entry.get("title"))

    uploader = clean(
        entry.get("uploader")
        or entry.get("channel")
        or entry.get("artist")
    )

    combined = f"{title} {uploader}"

    wanted = [
        word
        for word in query.split()
        if len(word) > 1
    ]

    candidate_words = set(combined.split())

    score = sum(
        word in candidate_words
        for word in wanted
    ) * 12

    if query == title:
        score += 80

    elif query and query in title:
        score += 45

    elif query and query in combined:
        score += 30

    unwanted = (
        "cover",
        "karaoke",
        "reaction",
        "review",
        "tutorial",
        "slowed",
        "reverb",
        "sped up",
        "nightcore",
        "instrumental",
        "remix",
        "live",
        "extended",
    )

    for phrase in unwanted:
        if phrase in title and phrase not in query:
            score -= 35

    if (
        "official audio" in title
        or "official video" in title
    ):
        score += 8

    if "topic" in uploader or "vevo" in uploader:
        score += 10

    return score


UNSUPPORTED_LINK_MESSAGE = (
    "That link isn't supported. Use YouTube, YouTube Music, Spotify, "
    "Apple Music, SoundCloud, Deezer, Tidal, Amazon Music, Bandcamp or "
    "a song.link share - or just type the song name."
)


async def extract_track(query: str) -> dict:
    """Resolve a search phrase, a playable link, or a music-service link."""
    original = query.strip()
    search_term = original

    if looks_like_link(original):
        service = link_service(original)

        if service is None:
            raise RuntimeError(UNSUPPORTED_LINK_MESSAGE)

        if service == "playable":
            target = exact_youtube_url(original)
        else:
            seeds, _ = await resolve_music_link(original)

            if not seeds:
                raise RuntimeError("That link did not contain a playable song.")

            search_term = seed_query(seeds[0])
            target = f"ytsearch8:{search_term}"

    else:
        target = f"ytsearch8:{original}"

    def run_extract():
        opts = dict(YDL_SEARCH_OPTS)

        if target.startswith("ytsearch"):
            opts["extract_flat"] = "in_playlist"

        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(
                target,
                download=False,
            )

    try:
        info = await asyncio.to_thread(run_extract)

    except yt_dlp.utils.DownloadError as e:
        raise RuntimeError(
            f"Couldn't find or access that: {e}"
        )

    if not info:
        raise RuntimeError(
            "No playable result found."
        )

    if "entries" in info:
        entries = [
            entry
            for entry in info["entries"]
            if entry
        ]

        if not entries:
            raise RuntimeError(
                "No playable result found."
            )

        if target.startswith("ytsearch"):
            info = max(
                entries,
                key=lambda entry: youtube_score(
                    search_term,
                    entry,
                ),
            )
        else:
            info = entries[0]

    resolved_url = (
        info.get("webpage_url")
        or info.get("original_url")
    )

    if (
        target.startswith("ytsearch")
        and not resolved_url
        and info.get("id")
    ):
        resolved_url = (
            "https://www.youtube.com/watch?v="
            f"{info['id']}"
        )

    return {
        "url": exact_youtube_url(
            str(resolved_url or target)
        ),
        "title": info.get(
            "title",
            "Unknown title",
        ),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploader": (
            info.get("uploader")
            or info.get("channel")
            or info.get("artist")
        ),
    }


async def get_audio_url(track: dict) -> str:
    if not is_supported_link(str(track.get("url", ""))):
        raise RuntimeError("That track link isn't from a supported music site.")

    def run_extract():
        with yt_dlp.YoutubeDL(YDL_SEARCH_OPTS) as ydl:
            return ydl.extract_info(track["url"], download=False)

    try:
        info = await asyncio.to_thread(run_extract)
    except yt_dlp.utils.DownloadError as e:
        raise RuntimeError(f"Couldn't get the audio stream: {e}")

    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise RuntimeError("Couldn't get the audio stream.")
        info = entries[0]

    audio_url = info.get("url")
    if not audio_url:
        raise RuntimeError("Couldn't get the audio stream.")

    return audio_url


def format_duration(seconds) -> str:
    if not seconds:
        return "0:00"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def make_progress_bar(elapsed: float, total: float, length: int = 20) -> str:
    if not total:
        return "\u25AC" * length
    filled = int((elapsed / total) * length)
    filled = max(0, min(length - 1, filled))
    return "\u25AC" * filled + "\U0001F518" + "\u25AC" * (length - filled - 1)


def now_playing_embed(
    guild: discord.Guild,
    elapsed: float = 0,
) -> discord.Embed:
    track = now_playing.get(guild.id)

    if not track:
        embed = discord.Embed(
            title="◉ ECHO DECK",
            description=(
                "### PLAYER IDLE\n"
                "Nothing is playing right now.\n\n"
                "Use `/play` to start a session."
            ),
            colour=PINK,
        )

        embed.add_field(
            name="STATUS",
            value="`● READY`",
            inline=True,
        )

        embed.add_field(
            name="QUEUE",
            value="`0 TRACKS`",
            inline=True,
        )

        embed.set_footer(
            text="Echo Deck"
        )

        return embed

    duration = track.get("duration") or 0

    if duration:
        elapsed = max(0, min(elapsed, duration))
    else:
        elapsed = max(0, elapsed)

    elapsed_str = format_duration(elapsed)
    duration_str = format_duration(duration)

    bar = make_progress_bar(
        elapsed,
        duration,
        length=16,
    )

    title = track.get("title", "Unknown Track")
    url = track.get("url")

    if url:
        title_line = f"## [{title}]({url})"
    else:
        title_line = f"## {title}"

    embed = discord.Embed(
        title="▶ ECHO DECK • NOW PLAYING",
        description=title_line,
        colour=PINK,
    )

    requester = (
        track.get("requested_by_mention")
        or track.get("requested_by_name")
        or "Unknown"
    )

    uploader = (
        track.get("uploader")
        or "Unknown source"
    )

    queue = get_queue(guild.id)

    embed.add_field(
        name="REQUESTED BY",
        value=requester,
        inline=True,
    )

    embed.add_field(
        name="SOURCE",
        value=f"**{uploader}**",
        inline=True,
    )

    embed.add_field(
        name="QUEUE",
        value=f"**{len(queue)}** waiting",
        inline=True,
    )

    embed.add_field(
        name="PROGRESS",
        value=(
            f"`{elapsed_str}`  {bar}  `{duration_str}`"
        ),
        inline=False,
    )

    if queue:
        upcoming = queue[0]

        next_requester = (
            upcoming.get("requested_by_mention")
            or upcoming.get("requested_by_name")
            or "Unknown"
        )

        embed.add_field(
            name="UP NEXT",
            value=(
                f"**{upcoming.get('title', 'Unknown Track')}**\n"
                f"`{format_duration(upcoming.get('duration'))}` "
                f"• {next_requester}"
            ),
            inline=False,
        )

    else:
        embed.add_field(
            name="UP NEXT",
            value="Queue is empty — use `/play` to add another track.",
            inline=False,
        )

    if track.get("thumbnail"):
        embed.set_thumbnail(
            url=track["thumbnail"]
        )

    embed.set_footer(
        text="Echo Deck"
    )

    state = "Paused" if "paused_at" in track else "Playing"
    repeat = "on" if guild.id in repeat_tracks else "off"
    embed.set_footer(text=f"{state} • Volume {volumes.get(guild.id, 100)}% • Repeat {repeat}")
    embed.timestamp = discord.utils.utcnow()

    return embed


async def clear_now_playing(guild: discord.Guild):
    guild_id = guild.id
    now_playing.pop(guild_id, None)

    task = progress_tasks.pop(guild_id, None)
    if task and not task.done():
        task.cancel()

    msg = now_playing_messages.get(guild_id)
    if msg:
        try:
            await msg.edit(embed=now_playing_embed(guild), view=None)
        except discord.HTTPException:
            pass


async def refresh_now_playing(guild: discord.Guild):
    guild_id = guild.id
    msg = now_playing_messages.get(guild_id)
    if not msg:
        return

    try:
        await msg.edit(embed=now_playing_embed(guild, elapsed=0), view=MusicView(guild_id))
    except discord.HTTPException:
        return

    old_task = progress_tasks.get(guild_id)
    if old_task and not old_task.done():
        old_task.cancel()

    progress_tasks[guild_id] = asyncio.create_task(progress_updater(guild))


async def progress_updater(guild: discord.Guild):
    guild_id = guild.id
    try:
        while True:
            await asyncio.sleep(10)

            track = now_playing.get(guild_id)
            msg = now_playing_messages.get(guild_id)
            voice = guild.voice_client

            if not track or not msg or not voice or not voice.is_connected():
                return
            if not (voice.is_playing() or voice.is_paused()):
                return

            elapsed = elapsed_seconds(track)
            duration = track.get("duration") or 0
            if duration and elapsed >= duration:
                return

            try:
                await msg.edit(embed=now_playing_embed(guild, elapsed=elapsed))
            except discord.HTTPException:
                return
    except asyncio.CancelledError:
        return


repeat_tracks: set[int] = set()
volumes: dict[int, int] = {}


def elapsed_seconds(track):
    return max(0, track.get("paused_at", time.time()) - track.get("started_at", time.time()))


async def notice(interaction, message):
    await interaction.response.send_message(message, ephemeral=True)


class VolumeModal(discord.ui.Modal, title="Set player volume"):
    level = discord.ui.TextInput(label="Volume from 0 to 100", max_length=3)

    async def on_submit(self, interaction):
        if not can_manage_music(interaction.user):
            return await notice(interaction, "Manage Server permission required.")
        value = self.level.value.strip()
        if not value.isdecimal() or int(value) > 100:
            return await notice(interaction, "Enter a number from 0 to 100.")
        volumes[interaction.guild.id] = int(value)
        voice = interaction.guild.voice_client
        if voice and isinstance(voice.source, discord.PCMVolumeTransformer):
            voice.source.volume = int(value) / 100
        await notice(interaction, f"Player volume set to {int(value)}%.")


class MusicView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=None)
        self.guild_id = guild_id

    async def interaction_check(self, interaction):
        if interaction.guild_id != self.guild_id:
            return False
        if interaction.data.get("custom_id") == "toggle":
            voice = interaction.guild.voice_client
            if voice and getattr(interaction.user.voice, "channel", None) != voice.channel:
                await notice(interaction, "Join my voice channel to pause or resume.")
                return False
        if interaction.data.get("custom_id") in {"skip", "stop", "shuffle", "repeat", "volume", "autodj"}:
            if not can_manage_music(interaction.user):
                await notice(interaction, "Manage Server permission required.")
                return False
        return True

    @discord.ui.button(label="Pause / Resume", style=discord.ButtonStyle.primary, custom_id="toggle")
    async def toggle(self, interaction, button):
        voice = interaction.guild.voice_client
        track = now_playing.get(self.guild_id)
        if voice and track and voice.is_playing():
            voice.pause()
            track["paused_at"] = time.time()
            return await notice(interaction, "Paused.")
        if voice and track and voice.is_paused():
            voice.resume()
            track["started_at"] += time.time() - track.pop("paused_at", time.time())
            return await notice(interaction, "Resumed.")
        await notice(interaction, "Nothing is playing.")

    @discord.ui.button(label="Skip", custom_id="skip")
    async def skip(self, interaction, button):
        voice = interaction.guild.voice_client
        if not voice or not (voice.is_playing() or voice.is_paused()):
            return await notice(interaction, "Nothing is playing.")
        repeat_tracks.discard(self.guild_id)
        voice.stop()
        await notice(interaction, "Skipped. Repeat is off.")

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, custom_id="stop")
    async def stop(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        voice = interaction.guild.voice_client
        repeat_tracks.discard(self.guild_id)
        clear_autodj_station(self.guild_id)
        pending = queues.pop(self.guild_id, [])
        current = now_playing.pop(self.guild_id, None)
        if voice:
            await voice.disconnect(force=True)
        for track in pending:
            await cleanup_temp_file(track)
        if current:
            await cleanup_temp_file(current)
            await cleanup_playback_file(current)
        await clear_now_playing(interaction.guild)
        await interaction.followup.send("Queue cleared and voice disconnected.", ephemeral=True)

    @discord.ui.button(label="Queue", custom_id="queue")
    async def queue(self, interaction, button):
        await queue_command(interaction)

    @discord.ui.button(label="Save", custom_id="save")
    async def save(self, interaction, button):
        await run_library(interaction, favorite)

    @discord.ui.button(label="Shuffle", row=1, custom_id="shuffle")
    async def shuffle(self, interaction, button):
        queue = get_queue(self.guild_id)
        if len(queue) < 2:
            return await notice(interaction, "Add at least two upcoming tracks to shuffle.")
        random.shuffle(queue)
        await notice(interaction, f"Shuffled {len(queue)} upcoming tracks.")

    @discord.ui.button(label="Repeat", row=1, custom_id="repeat")
    async def repeat(self, interaction, button):
        if self.guild_id not in now_playing:
            return await notice(interaction, "Play a track first.")
        repeat_tracks.symmetric_difference_update({self.guild_id})
        enabled = self.guild_id in repeat_tracks
        await notice(interaction, "Repeating this track." if enabled else "Repeat off.")

    @discord.ui.button(label="Auto-DJ", row=1, custom_id="autodj")
    async def auto(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        enabled = not await autodj_get(self.guild_id)
        await autodj_set(self.guild_id, enabled, interaction.user.id)
        await interaction.followup.send("Auto-DJ on." if enabled else "Auto-DJ off.", ephemeral=True)

    @discord.ui.button(label="Volume", row=1, custom_id="volume")
    async def volume(self, interaction, button):
        modal = VolumeModal()
        modal.level.default = str(volumes.get(self.guild_id, 100))
        await interaction.response.send_modal(modal)


async def download_playback_file(track: dict) -> str:
    """Download one remote track locally before Discord playback."""
    if not is_supported_link(str(track.get("url", ""))):
        raise RuntimeError("That track link isn't from a supported music site.")

    import uuid

    temp_dir = Path("/tmp/echo-deck")
    temp_dir.mkdir(parents=True, exist_ok=True)

    prefix = f"playback-{uuid.uuid4().hex}"
    outtmpl = str(temp_dir / f"{prefix}.%(ext)s")

    def run_download():
        opts = dict(YDL_SEARCH_OPTS)
        opts.update({
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "skip_download": False,
            "outtmpl": outtmpl,
        })

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(
                track["url"],
                download=True,
            )

            if not info:
                raise RuntimeError(
                    "yt-dlp returned no downloadable audio."
                )

            if "entries" in info:
                entries = [
                    entry
                    for entry in info["entries"]
                    if entry
                ]

                if not entries:
                    raise RuntimeError(
                        "yt-dlp returned no downloadable audio."
                    )

                info = entries[0]

            candidates = []

            requested = info.get("requested_downloads") or []
            for item in requested:
                filepath = item.get("filepath")
                if filepath:
                    candidates.append(filepath)

            filename = info.get("_filename")
            if filename:
                candidates.append(filename)

            try:
                candidates.append(
                    ydl.prepare_filename(info)
                )
            except Exception:
                pass

            for candidate in candidates:
                candidate_path = Path(candidate)

                if candidate_path.is_file():
                    return str(candidate_path)

            # Final fallback: find the unique file created
            # for this playback request.
            matches = [
                p
                for p in temp_dir.glob(f"{prefix}.*")
                if p.is_file()
                and not p.name.endswith(".part")
                and not p.name.endswith(".ytdl")
            ]

            if len(matches) == 1:
                return str(matches[0])

            raise RuntimeError(
                "Audio downloaded, but the local file could not be located."
            )

    try:
        return await asyncio.to_thread(run_download)

    except Exception as e:
        # Remove partial/failed downloads belonging only
        # to this playback request.
        for leftover in temp_dir.glob(f"{prefix}*"):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass

        if isinstance(e, RuntimeError):
            raise

        raise RuntimeError(
            f"Couldn't buffer the audio locally: {e}"
        ) from e


async def cleanup_playback_file(track: dict):
    path = track.pop("playback_temp_path", None)

    if not path:
        return

    try:
        Path(path).unlink(missing_ok=True)
    except OSError as e:
        print(
            f"Couldn't delete playback temp file {path}: {e}",
            flush=True,
        )


async def play_next(guild: discord.Guild):
    guild_id = guild.id
    queue = get_queue(guild_id)
    voice = guild.voice_client

    if not voice or not voice.is_connected():
        return

    if not queue:
        previous = now_playing.get(guild_id)

        if (
            previous
            and await autodj_get(guild_id)
        ):
            try:
                auto_track = await build_autodj_track(
                    guild,
                    previous,
                )

                if now_playing.get(guild_id) is not previous:
                    return
                if auto_track and not queue:
                    queue.append(auto_track)

            except Exception as e:
                print(
                    f"Auto-DJ failed: {e}",
                    flush=True,
                )

        if not queue:
            await clear_now_playing(guild)
            return

    track = queue.pop(0)
    track["started_at"] = time.time()
    now_playing[guild_id] = track

    try:
        if track.get("temp_path"):
            # Discord attachment already exists locally.
            audio_url = track["temp_path"]
        else:
            # Remote tracks are buffered locally first.
            audio_url = await download_playback_file(track)
            track["playback_temp_path"] = audio_url

        if now_playing.get(guild_id) is not track or not voice.is_connected():
            await cleanup_playback_file(track)
            await cleanup_temp_file(track)
            return
        before_options = ""

        audio = discord.FFmpegPCMAudio(
            audio_url,
            executable="ffmpeg",
            before_options=before_options,
            options="-vn -loglevel warning"
        )

        def after_play(error):
            if error:
                print(f"Playback error: {error}", flush=True)

            async def finish():
                await cleanup_playback_file(track)
                if now_playing.get(guild_id) is not track:
                    await cleanup_temp_file(track)
                    return
                if not error and guild_id in repeat_tracks:
                    queue.insert(0, track)
                else:
                    repeat_tracks.discard(guild_id)
                    await cleanup_temp_file(track)
                await play_next(guild)

            asyncio.run_coroutine_threadsafe(finish(), bot.loop)

        track["started_at"] = time.time()
        track.pop("paused_at", None)
        audio = discord.PCMVolumeTransformer(audio, volume=volumes.get(guild_id, 100) / 100)
        voice.play(audio, after=after_play)

        # Record history only after Discord accepts playback.
        await record_play_history(
            guild_id,
            track,
        )

        asyncio.create_task(refresh_now_playing(guild))

    except Exception as e:
        print(f"Playback setup error: {e}", flush=True)
        await cleanup_playback_file(track)
        await cleanup_temp_file(track)

        if now_playing.get(guild_id) is not track:
            return
        repeat_tracks.discard(guild_id)
        if queue:
            await play_next(guild)
        else:
            await clear_now_playing(guild)


@bot.tree.command(
    name="play",
    description="Play from YouTube, Spotify, Apple Music, SoundCloud, Deezer and more"
)
@app_commands.describe(
    query="Song name, or a track/album/playlist link from any major music service",
    attachment="Optional MP3/audio file uploaded to Discord"
)
async def play(
    interaction: discord.Interaction,
    query: str | None = None,
    attachment: discord.Attachment | None = None
):
    if not in_voice(interaction):
        await interaction.response.send_message(
            "🎧 Join a voice channel first.",
            ephemeral=True
        )
        return

    if not query and not attachment:
        await interaction.response.send_message(
            "❌ Give me a song/URL or attach an audio file.",
            ephemeral=True
        )
        return

    if query and attachment:
        await interaction.response.send_message(
            "❌ Use either a song/URL or an audio attachment, not both.",
            ephemeral=True
        )
        return

    await interaction.response.defer()

    guild = interaction.guild
    try:
        voice = await join_player(interaction)
    except VoiceUnavailable as error:
        return await interaction.followup.send(str(error), ephemeral=True)

    temp_path = None
    extra_seeds, collection_label = [], ""

    # Album, playlist and multi-song links: resolve the whole set, play the
    # first song now and add the rest in the background.
    if query and not attachment and looks_like_link(query):
        service = link_service(query)

        if service is None:
            await interaction.followup.send(
                f"❌ {UNSUPPORTED_LINK_MESSAGE}", ephemeral=True
            )
            return

        if service != "playable":
            try:
                seeds, collection_label = await resolve_music_link(query)
            except Exception:
                await interaction.followup.send(
                    "❌ Could not read that link. Check the URL or try a search.", ephemeral=True
                )
                return

            if not seeds:
                await interaction.followup.send(
                    "❌ That link did not contain a playable song.",
                    ephemeral=True,
                )
                return

            query = seed_query(seeds[0])
            extra_seeds = seeds[1:]

    try:
        if attachment:
            temp_path = await download_attachment(attachment)

            track = {
                "url": attachment.url,
                "title": attachment.filename,
                "duration": 0,
                "thumbnail": None,
                "uploader": interaction.user.display_name,
                "temp_path": temp_path,
            }
        else:
            track = await extract_track(query)

    except Exception:
        if temp_path:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except OSError:
                pass

        await interaction.followup.send(
            "❌ Could not load that audio. Try another source.",
            ephemeral=True
        )
        return

    track["requested_by_id"] = interaction.user.id
    track["requested_by_name"] = interaction.user.display_name
    track["requested_by_mention"] = interaction.user.mention
    set_autodj_seed(guild.id, track)

    queue = get_queue(guild.id)
    was_empty = (
        not queue
        and guild.id not in now_playing
        and not voice.is_playing()
        and not voice.is_paused()
    )

    queue.append(track)

    await record_song_request(
        guild.id,
        interaction.user.id,
        interaction.user.display_name,
        track.get("title", "Unknown"),
        track.get("duration") or 0,
    )

    if was_empty:
        await play_next(guild)
        await asyncio.sleep(0.8)

        embed = now_playing_embed(guild)
        msg = await interaction.followup.send(
            embed=embed,
            view=MusicView(guild.id)
        )

        now_playing_messages[guild.id] = msg
        track_bot_message(msg)
        await refresh_now_playing(guild)

        # Keep the current controller, remove only older bot messages.
        await cleanup_bot_messages(guild, keep=msg)

    else:
        embed = discord.Embed(
            title="💿 ADDED TO QUEUE",
            description=f"**[{track['title']}]({track['url']})**",
            colour=PINK
        )
        embed.add_field(
            name="Position",
            value=str(len(queue)),
            inline=True
        )
        embed.add_field(
            name="Duration",
            value=format_duration(track.get("duration")),
            inline=True
        )

        if track.get("thumbnail"):
            embed.set_thumbnail(url=track["thumbnail"])

        embed.set_footer(text="ECHO DECK • Music")

        msg = await interaction.followup.send(embed=embed)
        track_bot_message(msg)

        await cleanup_bot_messages(guild, keep=now_playing_messages.get(guild.id))

    if extra_seeds:
        asyncio.create_task(
            queue_remaining_seeds(
                guild,
                interaction.user,
                extra_seeds,
                collection_label,
                interaction.channel,
            )
        )


async def queue_remaining_seeds(guild, user, seeds, label, channel):
    """Add the rest of an album or playlist without holding up playback."""
    added = 0

    for seed in seeds:
        voice = guild.voice_client

        # Stop filling if playback was stopped or the bot left the channel.
        if guild.id not in queues or not voice or not voice.is_connected():
            break

        try:
            track = await extract_track(seed_query(seed))
        except Exception as e:
            print(f"Collection track failed ({seed_query(seed)}): {e}", flush=True)
            continue

        track["requested_by_id"] = user.id
        track["requested_by_name"] = user.display_name
        track["requested_by_mention"] = user.mention

        if guild.voice_client is not voice or not voice.is_connected():
            break
        get_queue(guild.id).append(track)
        added += 1

        if guild.id not in now_playing and not voice.is_playing() and not voice.is_paused():
            await play_next(guild)

    if not added or not channel:
        return

    embed = discord.Embed(
        title="📀 COLLECTION QUEUED",
        description=(
            f"Added **{added}** more track{'s' if added != 1 else ''}"
            + (f" from **{label}**" if label else "")
            + "."
        ),
        colour=PINK,
    )
    embed.set_footer(text="ECHO DECK • Music")

    try:
        msg = await channel.send(embed=embed)
        track_bot_message(msg)
    except discord.HTTPException:
        pass


async def queue_command(
    interaction: discord.Interaction,
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used in the server.",
            ephemeral=True,
        )
        return

    guild_id = interaction.guild.id
    queue = get_queue(guild_id)
    current = now_playing.get(guild_id)

    embed = discord.Embed(
        title="📜 ECHO DECK • QUEUE",
        colour=PINK,
    )

    if current:
        requester = (
            current.get("requested_by_mention")
            or current.get("requested_by_name")
            or "Unknown"
        )

        embed.description = (
            "### NOW PLAYING\n"
            f"**{current.get('title', 'Unknown Track')}**\n"
            f"`{format_duration(current.get('duration'))}` "
            f"• Requested by {requester}"
        )

        if current.get("thumbnail"):
            embed.set_thumbnail(
                url=current["thumbnail"]
            )

    else:
        embed.description = (
            "### PLAYER IDLE\n"
            "Nothing is currently playing."
        )

    if queue:
        lines = []

        for number, track in enumerate(
            queue[:10],
            start=1,
        ):
            requester = (
                track.get("requested_by_mention")
                or track.get("requested_by_name")
                or "Unknown"
            )

            lines.append(
                f"`{number:02}` **{track.get('title', 'Unknown Track')}**\n"
                f"└ `{format_duration(track.get('duration'))}` "
                f"• {requester}"
            )

        if len(queue) > 10:
            lines.append(
                f"\n…and **{len(queue) - 10}** more tracks."
            )

        embed.add_field(
            name=f"UP NEXT • {len(queue)} TRACKS",
            value="\n\n".join(lines),
            inline=False,
        )

    else:
        embed.add_field(
            name="UP NEXT",
            value="Queue is empty — use `/play` to add something.",
            inline=False,
        )

    total_seconds = sum(
        int(track.get("duration") or 0)
        for track in queue
    )

    embed.add_field(
        name="QUEUE LENGTH",
        value=f"**{len(queue)}** tracks",
        inline=True,
    )

    embed.add_field(
        name="TOTAL TIME",
        value=f"**{format_duration(total_seconds)}**",
        inline=True,
    )

    embed.set_footer(
        text="ECHO DECK • Echo Deck"
    )

    await interaction.response.send_message(
        embed=embed
    )


async def leaderboard(
    interaction: discord.Interaction,
):
    if interaction.guild is None:
        await interaction.followup.send(
            "This command can only be used in the server.",
            ephemeral=True,
        )
        return

    rows = await get_leaderboard(
        interaction.guild.id
    )

    embed = discord.Embed(
        title="🏆 ECHO DECK • LEADERBOARD",
        description=(
            "### this server TOP LISTENERS\n"
            "Ranked by successful song requests."
        ),
        colour=PINK,
    )

    if not rows:
        embed.add_field(
            name="NO STATS YET",
            value=(
                "Nobody has requested a track yet.\n"
                "Use `/play` to get on the board."
            ),
            inline=False,
        )

    else:
        medals = {
            1: "🥇",
            2: "🥈",
            3: "🥉",
        }

        lines = []

        for position, row in enumerate(
            rows,
            start=1,
        ):
            rank = medals.get(
                position,
                f"`#{position:02}`",
            )

            duration = format_duration(
                row["total_duration"]
            )

            lines.append(
                f"{rank} **{row['display_name']}**\n"
                f"└ **{row['songs_requested']}** songs "
                f"• `{duration}` queued"
            )

        embed.add_field(
            name="TOP 10",
            value="\n\n".join(lines),
            inline=False,
        )

        total_requests = sum(
            row["songs_requested"]
            for row in rows
        )

        embed.add_field(
            name="TOP 10 REQUESTS",
            value=f"**{total_requests}**",
            inline=True,
        )

        embed.add_field(
            name="CURRENT LEADER",
            value=f"**{rows[0]['display_name']}**",
            inline=True,
        )

    embed.set_footer(
        text="Echo Deck"
    )

    await interaction.followup.send(embed=embed, ephemeral=True)


async def mystats(
    interaction: discord.Interaction,
):
    if interaction.guild is None:
        await interaction.followup.send(
            "This command can only be used in the server.",
            ephemeral=True,
        )
        return

    stats = await get_user_stats(
        interaction.guild.id,
        interaction.user.id,
    )

    embed = discord.Embed(
        title="📊 ECHO DECK • YOUR STATS",
        colour=PINK,
    )

    if stats is None:
        embed.description = (
            f"### {interaction.user.display_name}\n"
            "No listening stats yet.\n\n"
            "Use `/play` to request your first track."
        )

    else:
        embed.description = (
            f"### {interaction.user.display_name}\n"
            f"ECHO DECK rank **#{stats['rank']}**"
        )

        embed.add_field(
            name="🏆 RANK",
            value=f"**#{stats['rank']}**",
            inline=True,
        )

        embed.add_field(
            name="🎵 REQUESTS",
            value=f"**{stats['songs_requested']}**",
            inline=True,
        )

        embed.add_field(
            name="⏱️ MUSIC QUEUED",
            value=(
                f"**{format_duration(stats['total_duration'])}**"
            ),
            inline=True,
        )

        embed.add_field(
            name="LAST REQUEST",
            value=(
                f"**{stats['last_track'] or 'Unknown'}**"
            ),
            inline=False,
        )

    embed.set_thumbnail(
        url=interaction.user.display_avatar.url
    )

    embed.set_footer(
        text="Echo Deck"
    )

    await interaction.followup.send(embed=embed, ephemeral=True)


async def my_history(interaction):
    await history(interaction, personal=True)


async def history(interaction: discord.Interaction, *, personal=False):
    rows = await get_play_history(
        interaction.guild.id, 10, interaction.user.id if personal else None
    )
    embed = discord.Embed(
        title="My recent requests" if personal else "Recent tracks in this server",
        colour=PINK,
    )
    if not rows:
        embed.description = "No matching plays yet. Use /play to start."
    for position, row in enumerate(rows, 1):
        title = discord.utils.escape_markdown((row["title"] or "Unknown track")[:80])
        who = "Auto-DJ" if row["auto_dj"] else row["requester_name"] or "Unknown"
        details = f"{format_duration(row['duration'])} • <t:{row['played_at']}:R>"
        if not personal:
            details += " • " + discord.utils.escape_markdown(who[:50])
        url = row["url"] or ""
        if re.fullmatch(r"https://[A-Za-z0-9./_?=&%-]{1,180}", url):
            details += f" • [Open track]({url})"
        # One field per track keeps long histories inside Discord's field limits.
        embed.add_field(name=f"{position}. {title}", value=details, inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


async def favorite(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.followup.send(
            "This command only works in the server.",
            ephemeral=True,
        )
        return

    track = now_playing.get(interaction.guild.id)

    if not track:
        await interaction.followup.send(
            "Nothing is playing right now.",
            ephemeral=True,
        )
        return

    if not track.get("url") or track.get("temp_path"):
        await interaction.followup.send(
            "Temporary uploaded audio can't be saved.",
            ephemeral=True,
        )
        return

    added = await favorite_add(
        interaction.guild.id,
        interaction.user.id,
        interaction.user.display_name,
        track,
    )

    embed = discord.Embed(
        title=(
            "💗 ECHO DECK • FAVORITED"
            if added
            else "💗 ECHO DECK • ALREADY SAVED"
        ),
        description=f"## {track.get('title', 'Unknown Track')}",
        colour=PINK,
    )

    embed.set_footer(
        text="Echo Deck"
    )
    embed.timestamp = discord.utils.utcnow()

    await interaction.followup.send(
        embed=embed,
        ephemeral=True,
    )


async def favorites(interaction: discord.Interaction):
    if interaction.guild is None:
        return

    rows = await favorites_get(
        interaction.guild.id,
        interaction.user.id,
    )

    embed = discord.Embed(
        title="💗 ECHO DECK • FAVORITES",
        colour=PINK,
    )

    if not rows:
        embed.description = (
            "No favorites yet.\n\n"
            "Use `/library → Save current track` while a song is playing."
        )

    else:
        lines = []

        for number, row in enumerate(rows, 1):
            title = row["title"]

            if len(title) > 65:
                title = title[:62] + "..."

            lines.append(
                f"`{number:02}` **{title}**\n"
                f"└ `{format_duration(row['duration'])}`"
            )

        embed.description = "\n\n".join(lines)

    embed.set_footer(
        text="Echo Deck"
    )

    await interaction.followup.send(
        embed=embed,
        ephemeral=True,
    )


async def playfavorite(
    interaction: discord.Interaction,
    title: str,
):
    if not in_voice(interaction):
        await interaction.followup.send(
            "🎧 Join a voice channel first.",
            ephemeral=True,
        )
        return

    row = await favorite_find(
        interaction.guild.id,
        interaction.user.id,
        title,
    )

    if row is None:
        await interaction.followup.send(
            "Couldn't find that Favorite.",
            ephemeral=True,
        )
        return


    added, failed = await queue_saved_rows(
        interaction,
        [row],
    )

    await interaction.followup.send(
        (
            f"💗 Queued **{row['title']}**."
            if added
            else "❌ Couldn't load that Favorite."
        ),
        ephemeral=True,
    )


async def unfavorite(
    interaction: discord.Interaction,
    title: str,
):
    removed = await favorite_remove(
        interaction.guild.id,
        interaction.user.id,
        title,
    )

    if removed is None:
        await interaction.followup.send(
            "Couldn't find that Favorite.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        f"💔 Removed **{removed}** from Favorites.",
        ephemeral=True,
    )


async def playlist_create(
    interaction: discord.Interaction,
    name: str,
):
    name = _clean_playlist_name(name)

    created = await playlist_create_db(
        interaction.guild.id,
        interaction.user.id,
        name,
    )

    if not created:
        await interaction.followup.send(
            "That playlist already exists or the name is invalid.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        f"📁 Created playlist **{name}**.",
        ephemeral=True,
    )


async def playlist_list(
    interaction: discord.Interaction,
):
    rows = await playlists_list(
        interaction.guild.id,
        interaction.user.id,
    )

    embed = discord.Embed(
        title="📁 ECHO DECK • PLAYLISTS",
        colour=PINK,
    )

    if not rows:
        embed.description = "You don't have any playlists yet."

    else:
        embed.description = "\n\n".join(
            f"**{row['name']}**\n└ {row['track_count']} tracks"
            for row in rows
        )

    embed.set_footer(
        text="Echo Deck"
    )

    await interaction.followup.send(
        embed=embed,
        ephemeral=True,
    )


async def playlist_add(
    interaction: discord.Interaction,
    name: str,
):
    track = now_playing.get(interaction.guild.id)

    if not track:
        await interaction.followup.send(
            "Nothing is playing right now.",
            ephemeral=True,
        )
        return

    if not track.get("url") or track.get("temp_path"):
        await interaction.followup.send(
            "Temporary uploaded audio can't be saved.",
            ephemeral=True,
        )
        return

    result = await playlist_add_db(
        interaction.guild.id,
        interaction.user.id,
        name,
        track,
    )

    messages = {
        "missing": "Couldn't find that playlist.",
        "full": "That playlist is full — maximum 20 tracks.",
        "duplicate": "That song is already in the playlist.",
    }

    if result != "added":
        await interaction.followup.send(
            messages.get(result, "Couldn't add the song."),
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        f"➕ Added **{track['title']}** to **{_clean_playlist_name(name)}**.",
        ephemeral=True,
    )


async def playlist_show(
    interaction: discord.Interaction,
    name: str,
):
    playlist, tracks = await playlist_get(
        interaction.guild.id,
        interaction.user.id,
        name,
    )

    if playlist is None:
        await interaction.followup.send(
            "Couldn't find that playlist.",
            ephemeral=True,
        )
        return

    embed = discord.Embed(
        title="📁 ECHO DECK • PLAYLIST",
        description=f"## {playlist['name']}",
        colour=PINK,
    )

    if not tracks:
        embed.add_field(
            name="EMPTY",
            value="Use `/library → Add current track to playlist` while a song is playing.",
            inline=False,
        )

    else:
        lines = []

        for row in tracks[:20]:
            title = row["title"]

            if len(title) > 60:
                title = title[:57] + "..."

            lines.append(
                f"`{row['position']:02}` **{title}** "
                f"• `{format_duration(row['duration'])}`"
            )

        embed.add_field(
            name=f"TRACKS • {len(tracks)}",
            value="\n".join(lines),
            inline=False,
        )

    embed.set_footer(
        text="Echo Deck"
    )

    await interaction.followup.send(
        embed=embed,
        ephemeral=True,
    )


async def playlist_play(
    interaction: discord.Interaction,
    name: str,
):
    if not in_voice(interaction):
        await interaction.followup.send(
            "🎧 Join a voice channel first.",
            ephemeral=True,
        )
        return

    playlist, tracks = await playlist_get(
        interaction.guild.id,
        interaction.user.id,
        name,
    )

    if playlist is None:
        await interaction.followup.send(
            "Couldn't find that playlist.",
            ephemeral=True,
        )
        return

    if not tracks:
        await interaction.followup.send(
            "That playlist is empty.",
            ephemeral=True,
        )
        return


    added, failed = await queue_saved_rows(
        interaction,
        tracks,
    )

    embed = discord.Embed(
        title="📁 ECHO DECK • PLAYLIST QUEUED",
        description=f"## {playlist['name']}",
        colour=PINK,
    )

    embed.add_field(
        name="QUEUED",
        value=f"**{added}** tracks",
        inline=True,
    )

    if failed:
        embed.add_field(
            name="FAILED",
            value=f"**{failed}**",
            inline=True,
        )

    embed.set_footer(
        text="Echo Deck"
    )

    await interaction.followup.send(embed=embed, ephemeral=True)


async def playlist_remove(
    interaction: discord.Interaction,
    name: str,
    position: int,
):
    if position < 1:
        await interaction.followup.send(
            "Position must be 1 or higher.",
            ephemeral=True,
        )
        return

    removed = await playlist_remove_db(
        interaction.guild.id,
        interaction.user.id,
        name,
        position,
    )

    if removed is None:
        await interaction.followup.send(
            "Couldn't find that playlist track.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        f"➖ Removed **{removed}**.",
        ephemeral=True,
    )


async def playlist_delete(
    interaction: discord.Interaction,
    name: str,
):
    deleted = await playlist_delete_db(
        interaction.guild.id,
        interaction.user.id,
        name,
    )

    if deleted is None:
        await interaction.followup.send(
            "Couldn't find that playlist.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        f"🗑️ Deleted playlist **{deleted}**.",
        ephemeral=True,
    )


LIBRARY_ACTIONS = {
    "My favorites": favorites,
    "Save current track": favorite,
    "Play a favorite": playfavorite,
    "Remove a favorite": unfavorite,
    "My playlists": playlist_list,
    "Create playlist": playlist_create,
    "Add current track to playlist": playlist_add,
    "View playlist": playlist_show,
    "Play playlist": playlist_play,
    "Remove track from playlist": playlist_remove,
    "Delete playlist": playlist_delete,
    "Recent tracks": history,
    "My recent requests": my_history,
    "My stats": mystats,
    "Server leaderboard": leaderboard,
}


async def run_library(interaction, action, *args):
    # Modals must open immediately. Only defer once the user has submitted.
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await action(interaction, *args)
    except VoiceUnavailable as error:
        await interaction.followup.send(str(error), ephemeral=True)
    except sqlite3.Error as error:
        print(f"Library failed: {type(error).__name__}", flush=True)
        await interaction.followup.send("Library unavailable. Try again shortly.", ephemeral=True)


class LibraryModal(discord.ui.Modal):
    def __init__(self, label, action):
        super().__init__(title=label)
        self.action = action
        favorite_action = action in (playfavorite, unfavorite)
        self.query = discord.ui.TextInput(
            label="Track title" if favorite_action else "Playlist name",
            max_length=200 if favorite_action else 50,
        )
        self.add_item(self.query)
        if action is playlist_remove:
            self.position = discord.ui.TextInput(label="Track number", max_length=5)
            self.add_item(self.position)

    async def on_submit(self, interaction):
        query = self.query.value.strip()
        if not query:
            return await notice(interaction, "Enter a title or name.")
        if self.action is playlist_remove:
            number = self.position.value.strip()
            if not number.isdecimal() or int(number) < 1:
                return await notice(interaction, "Enter a track number starting at 1.")
            return await run_library(interaction, self.action, query, int(number))
        await run_library(interaction, self.action, query)


class LibraryView(discord.ui.View):
    @discord.ui.select(placeholder="Choose a library action", options=[
        discord.SelectOption(label=label) for label in LIBRARY_ACTIONS
    ])
    async def select_action(self, interaction, select):
        label = select.values[0]
        action = LIBRARY_ACTIONS[label]
        if action in (favorite, favorites, playlist_list, history, my_history, mystats, leaderboard):
            return await run_library(interaction, action)
        await interaction.response.send_modal(LibraryModal(label, action))


@bot.tree.command(name="player", description="Open the player and queue controls")
async def player(interaction: discord.Interaction):
    guild = interaction.guild
    track = now_playing.get(guild.id)
    embed = now_playing_embed(guild, elapsed_seconds(track) if track else 0)
    await interaction.response.send_message(embed=embed, view=MusicView(guild.id), ephemeral=True)


@bot.tree.command(name="library", description="Favorites, playlists, history and stats")
async def library(interaction: discord.Interaction):
    await interaction.response.send_message(
        "Your library for this server", view=LibraryView(), ephemeral=True
    )


@bot.tree.command(name="help", description="Learn how to play and save music")
async def help_command(interaction: discord.Interaction):
    await notice(
        interaction,
        "**Music controls**\n"
        "`/play` joins voice and plays a search, link or upload.\n"
        "`/player` opens playback controls, the queue and Save.\n"
        "`/library` opens favorites, playlists, history and stats.\n"
        "`/help` shows this guide.\n"
        "Join my voice channel to queue, pause or resume.\\n"
        "Choose My recent requests in /library for your own plays here.\\n"
        "Skip, Stop, Shuffle, Repeat, Auto-DJ and Volume require Manage Server. "
        "Stop clears the queue and leaves voice. Skip turns repeat off.",
    )


if __name__ == "__main__":
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token or token == "put-your-discord-bot-token-here":
        raise SystemExit("Set DISCORD_BOT_TOKEN in .env before starting Echo Deck.")
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    STATS_DB.parent.mkdir(parents=True, exist_ok=True)
    init_stats_db()
    bot.run(token)
