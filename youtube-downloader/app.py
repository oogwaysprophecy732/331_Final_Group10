import re
import shutil
import sqlite3
import urllib.parse
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

HERE = Path(__file__).resolve().parent
LIBRARY = HERE / "library"
DATABASE = HERE / "library.sqlite3"
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
app = FastAPI()


class DownloadRequest(BaseModel):
    url: str


def connect():
    db = sqlite3.connect(DATABASE)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize_database():
    LIBRARY.mkdir(exist_ok=True)
    with connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS artists (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                youtube_channel_id TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                youtube_playlist_id TEXT UNIQUE,
                source_url TEXT NOT NULL,
                artwork TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS songs (
                id INTEGER PRIMARY KEY,
                youtube_id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                artist_id INTEGER REFERENCES artists(id) ON DELETE SET NULL,
                thumbnail_url TEXT,
                duration_seconds INTEGER,
                source_url TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_name TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS playlist_songs (
                playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                PRIMARY KEY (playlist_id, song_id),
                UNIQUE (playlist_id, position)
            );
            CREATE INDEX IF NOT EXISTS idx_songs_artist ON songs(artist_id);
            CREATE INDEX IF NOT EXISTS idx_playlist_songs_position ON playlist_songs(playlist_id, position);
        """)
        playlist_columns = {row[1] for row in db.execute("PRAGMA table_info(playlists)")}
        if "artwork" not in playlist_columns:
            db.execute("ALTER TABLE playlists ADD COLUMN artwork TEXT")


@app.on_event("startup")
def startup():
    initialize_database()


def valid_youtube_url(url):
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme in {"http", "https"} and parsed.hostname in YOUTUBE_HOSTS


def safe_stem(value):
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", value).strip(" .")
    return (value or "audio")[:180]


def entry_info(info):
    if info.get("entries") is not None:
        return [entry for entry in info["entries"] if entry and entry.get("id")]
    return [info]


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")


@app.get("/api/library")
def library():
    with connect() as db:
        songs = db.execute("""
            SELECT s.id, s.youtube_id, s.title, s.thumbnail_url, s.duration_seconds,
                   s.file_name, s.created_at, a.name AS artist,
                   GROUP_CONCAT(p.title, ' · ') AS playlists
            FROM songs s LEFT JOIN artists a ON a.id = s.artist_id
            LEFT JOIN playlist_songs ps ON ps.song_id = s.id
            LEFT JOIN playlists p ON p.id = ps.playlist_id
            GROUP BY s.id ORDER BY s.created_at DESC, s.id DESC
        """).fetchall()
        playlists = db.execute("""
            SELECT p.id, p.title, p.youtube_playlist_id, p.created_at, COUNT(ps.song_id) AS song_count,
                   COALESCE(p.artwork, (SELECT s.thumbnail_url FROM playlist_songs AS first_song
                       JOIN songs AS s ON s.id = first_song.song_id
                       WHERE first_song.playlist_id = p.id ORDER BY first_song.position LIMIT 1)) AS artwork
            FROM playlists p LEFT JOIN playlist_songs ps ON ps.playlist_id = p.id
            GROUP BY p.id ORDER BY p.created_at DESC, p.id DESC
        """).fetchall()
    return {"songs": [dict(row) for row in songs], "playlists": [dict(row) for row in playlists]}


@app.get("/api/audio/{song_id}")
def audio(song_id: int):
    with connect() as db:
        song = db.execute("SELECT file_path, file_name FROM songs WHERE id = ?", (song_id,)).fetchone()
    if not song:
        raise HTTPException(status_code=404, detail="Song not found.")
    path = HERE / song["file_path"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Audio file is missing from the library.")
    return FileResponse(path, filename=song["file_name"], media_type="audio/mpeg" if path.suffix == ".mp3" else "audio/mp4")


@app.post("/api/download")
def download(data: DownloadRequest):
    url = data.url.strip()
    if not valid_youtube_url(url):
        raise HTTPException(status_code=400, detail="Please enter a YouTube video or playlist URL.")

    inspect_options = {"quiet": True, "extract_flat": "in_playlist", "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(inspect_options) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as error:
        raise HTTPException(status_code=422, detail=f"Could not read this YouTube URL: {error}")

    entries = entry_info(info)
    if not entries:
        raise HTTPException(status_code=422, detail="No videos were found at this URL.")
    is_playlist = info.get("_type") in {"playlist", "multi_video"} or info.get("entries") is not None
    playlist_name = info.get("title") or "YouTube Playlist"
    playlist_id = info.get("id") if is_playlist else None
    options = {"quiet": True, "noplaylist": True, "outtmpl": str(LIBRARY / "%(id)s.%(ext)s")}
    if shutil.which("ffmpeg"):
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    else:
        options["format"] = "bestaudio[ext=m4a]/bestaudio"

    saved = []
    failures = []
    with yt_dlp.YoutubeDL(options) as ydl:
        for position, entry in enumerate(entries, 1):
            video_id = entry.get("id")
            video_url = entry.get("webpage_url") or entry.get("url")
            if not video_url or not video_url.startswith("http"):
                video_url = f"https://www.youtube.com/watch?v={video_id}"
            try:
                detailed = ydl.extract_info(video_url, download=True)
                detailed_entries = entry_info(detailed)
                if not detailed_entries:
                    raise yt_dlp.utils.DownloadError("No video metadata returned.")
                item = detailed_entries[0]
                requested = item.get("requested_downloads") or detailed.get("requested_downloads") or []
                downloaded_path = Path(requested[0]["filepath"]) if requested and requested[0].get("filepath") else Path(ydl.prepare_filename(item))
                if not downloaded_path.exists():
                    # FFmpeg changes the extension after yt-dlp prepares the source name.
                    candidates = list(LIBRARY.glob(f"{video_id}.*"))
                    downloaded_path = next((p for p in candidates if p.is_file()), downloaded_path)
                if not downloaded_path.is_file():
                    raise yt_dlp.utils.DownloadError("Download finished without an audio file.")
                artist_name = item.get("uploader") or item.get("channel") or item.get("creator") or "Unknown artist"
                channel_id = item.get("channel_id") or item.get("uploader_id")
                title = item.get("title") or f"YouTube video {video_id}"
                stored_name = f"{safe_stem(title)}{downloaded_path.suffix}"
                final_path = LIBRARY / f"{video_id}{downloaded_path.suffix}"
                if downloaded_path.resolve() != final_path.resolve():
                    shutil.move(str(downloaded_path), final_path)
                with connect() as db:
                    db.execute("INSERT OR IGNORE INTO artists(name, youtube_channel_id) VALUES (?, ?)", (artist_name, channel_id))
                    artist = db.execute("SELECT id FROM artists WHERE name = ?", (artist_name,)).fetchone()
                    db.execute("""
                        INSERT INTO songs(youtube_id, title, artist_id, thumbnail_url, duration_seconds, source_url, file_path, file_name)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(youtube_id) DO UPDATE SET title=excluded.title, artist_id=excluded.artist_id,
                            thumbnail_url=excluded.thumbnail_url, duration_seconds=excluded.duration_seconds,
                            source_url=excluded.source_url, file_path=excluded.file_path, file_name=excluded.file_name
                    """, (video_id, title, artist["id"], item.get("thumbnail"), item.get("duration"),
                          item.get("webpage_url") or video_url, str(final_path.relative_to(HERE)), stored_name))
                    song = db.execute("SELECT id FROM songs WHERE youtube_id = ?", (video_id,)).fetchone()
                    if is_playlist:
                        db.execute("INSERT OR IGNORE INTO playlists(title, youtube_playlist_id, source_url) VALUES (?, ?, ?)",
                                   (playlist_name, playlist_id, url))
                        pl = db.execute("SELECT id FROM playlists WHERE youtube_playlist_id IS ?", (playlist_id,)).fetchone()
                        db.execute("INSERT INTO playlist_songs(playlist_id, song_id, position) VALUES (?, ?, ?) "
                                   "ON CONFLICT(playlist_id, song_id) DO UPDATE SET position=excluded.position",
                                   (pl["id"], song["id"], position))
                        db.execute("UPDATE playlists SET artwork = COALESCE(artwork, ?) WHERE id = ?",
                                   (item.get("thumbnail"), pl["id"]))
                saved.append({"id": song["id"], "title": title, "artist": artist_name})
            except yt_dlp.utils.DownloadError as error:
                failures.append({"title": entry.get("title") or video_id, "error": str(error)})

    if not saved:
        detail = failures[0]["error"] if failures else "No songs were downloaded."
        raise HTTPException(status_code=422, detail=f"Could not add songs to your library: {detail}")
    return {"playlist": playlist_name if is_playlist else None, "added": saved, "failed": failures}
