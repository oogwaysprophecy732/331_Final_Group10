import base64
import binascii
import json
import os
import re
import shutil
import sqlite3
import threading
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import yt_dlp
from fastapi import FastAPI, HTTPException, Response, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

HERE = Path(__file__).resolve().parent
LIBRARY = HERE / "library"
ARTWORK = HERE / "artwork"
DATABASE = HERE / "library.sqlite3"
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


app = FastAPI()

# Front-end files referenced by index.html (/css/style.css, /js/app.js, /assets/...).
# Only folders that exist are served; restart the server after adding one.
for static_dir in ("css", "js", "assets"):
    if (HERE / static_dir).is_dir():
        app.mount(f"/{static_dir}", StaticFiles(directory=HERE / static_dir), name=static_dir)
ARTWORK.mkdir(exist_ok=True)
app.mount("/artwork", StaticFiles(directory=ARTWORK), name="artwork")

# Imports run one at a time in the background; the page polls their progress.
jobs = {}
jobs_lock = threading.Lock()
executor = ThreadPoolExecutor(max_workers=1)


class ImportRequest(BaseModel):
    url: str | None = None


class PlaylistRequest(BaseModel):
    name: str


class PlaylistEditRequest(BaseModel):
    name: str | None = None
    artwork_data: str | None = None
    reset_name: bool = False
    reset_artwork: bool = False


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
        if "original_title" not in playlist_columns:
            # The name a playlist had when it was created, for "Reset name".
            db.execute("ALTER TABLE playlists ADD COLUMN original_title TEXT")
            db.execute("UPDATE playlists SET original_title = title")
        for song in db.execute("SELECT id FROM songs").fetchall():
            place_song_files(db, song["id"])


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


# --- Audio files on disk -----------------------------------------------------
#
# A song that belongs to playlists has a copy in each playlist's folder,
# library/<playlist name>/<song title> [<video id>].mp3. A song in no playlist
# lives in library/ as <video id>.mp3. place_song_files() makes the disk match
# the database and is called whenever a song's playlists change.

def playlist_folder(playlist_title):
    return LIBRARY / safe_stem(playlist_title or "YouTube Playlist")


def playlist_file_name(song_title, video_id, suffix):
    # Readable name for browsing the folder; the video ID keeps it unique.
    return f"{safe_stem(song_title)[:150]} [{video_id}]{suffix}"


def find_song_files(video_id):
    found = [path for path in LIBRARY.glob(f"{video_id}.*") if path.is_file()]
    marker = f" [{video_id}]."
    for folder in LIBRARY.iterdir():
        if folder.is_dir():
            found.extend(path for path in folder.iterdir() if path.is_file() and marker in path.name)
    return found


def place_song_files(db, song_id):
    song = db.execute("SELECT youtube_id, title, file_path FROM songs WHERE id = ?", (song_id,)).fetchone()
    if not song:
        return
    existing = find_song_files(song["youtube_id"])
    if not existing:
        return
    recorded = HERE / song["file_path"]
    source = recorded if recorded.is_file() else existing[0]
    folders = [playlist_folder(row["title"]) for row in db.execute(
        "SELECT p.title FROM playlist_songs ps JOIN playlists p ON p.id = ps.playlist_id "
        "WHERE ps.song_id = ? ORDER BY p.id", (song_id,))]
    if folders:
        desired = [folder / playlist_file_name(song["title"], song["youtube_id"], source.suffix) for folder in folders]
    else:
        desired = [LIBRARY / f"{song['youtube_id']}{source.suffix}"]
    desired_paths = {os.path.normcase(path.resolve()) for path in desired}
    spare = [path for path in existing if os.path.normcase(path.resolve()) not in desired_paths]
    for target in desired:
        if target.is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if spare:
            os.replace(spare.pop(), target)
        else:
            shutil.copy2(next(path for path in desired if path.is_file()), target)
    for path in spare:
        path.unlink(missing_ok=True)
    for folder in {path.parent for path in existing} - {LIBRARY}:
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    db.execute("UPDATE songs SET file_path = ? WHERE id = ?", (str(desired[0].relative_to(HERE)), song_id))


# --- Serializers -------------------------------------------------------------

SONG_COLUMNS = """
    SELECT s.id, s.title, a.name AS artist, s.thumbnail_url AS artwork, s.created_at AS date_added
    FROM songs s LEFT JOIN artists a ON a.id = s.artist_id
"""

PLAYLIST_QUERY = """
    SELECT p.id, p.title, p.original_title, p.artwork AS custom_artwork, p.youtube_playlist_id,
           COUNT(ps.song_id) AS song_count,
           COALESCE(p.artwork, (SELECT s.thumbnail_url FROM playlist_songs AS first_song
               JOIN songs AS s ON s.id = first_song.song_id
               WHERE first_song.playlist_id = p.id ORDER BY first_song.position LIMIT 1)) AS artwork
    FROM playlists p LEFT JOIN playlist_songs ps ON ps.playlist_id = p.id
"""


def serialize_song(row):
    date_added = row["date_added"]
    if date_added and "T" not in date_added:
        date_added = f"{date_added.replace(' ', 'T')}Z"
    return {"id": row["id"], "title": row["title"], "artist": row["artist"] or "Unknown artist",
            "album": None, "file": f"/music/{row['id']}", "artwork": row["artwork"],
            "date_added": date_added}


def serialize_playlist(row):
    return {"id": row["id"], "name": row["title"], "original_name": row["original_title"] or row["title"],
            "song_count": row["song_count"], "artwork": row["artwork"],
            "custom_artwork": row["custom_artwork"], "youtube_playlist_id": row["youtube_playlist_id"]}


def get_playlist_or_404(db, playlist_id):
    playlist = db.execute(PLAYLIST_QUERY + " WHERE p.id = ? GROUP BY p.id", (playlist_id,)).fetchone()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found.")
    return playlist


def name_taken(db, name, except_id=None):
    return db.execute("SELECT 1 FROM playlists WHERE title = ? COLLATE NOCASE AND id IS NOT ?",
                      (name, except_id)).fetchone() is not None


def folder_taken(db, name, except_id=None):
    # Two playlists whose names differ only by characters Windows can't use
    # in folder names would share a folder.
    folder = os.path.normcase(playlist_folder(name))
    return any(os.path.normcase(playlist_folder(row["title"])) == folder
               for row in db.execute("SELECT title FROM playlists WHERE id IS NOT ?", (except_id,)))


def next_position(db, playlist_id):
    return db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM playlist_songs WHERE playlist_id = ?",
                      (playlist_id,)).fetchone()[0]


# --- Front-end files ---------------------------------------------------------

@app.get("/")
@app.get("/index.html")
def index():
    return FileResponse(HERE / "index.html")


@app.get("/service-worker.js")
def service_worker():
    return FileResponse(HERE / "service-worker.js", media_type="application/javascript")


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(HERE / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/music/{song_id}")
def music(song_id: int):
    with connect() as db:
        song = db.execute("SELECT file_path, file_name FROM songs WHERE id = ?", (song_id,)).fetchone()
    if not song:
        raise HTTPException(status_code=404, detail="Song not found.")
    path = HERE / song["file_path"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Audio file is missing from the library.")
    return FileResponse(path, filename=song["file_name"], content_disposition_type="inline",
                        media_type="audio/mpeg" if path.suffix == ".mp3" else "audio/mp4")


# --- Songs -------------------------------------------------------------------

@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/songs")
def get_songs():
    with connect() as db:
        rows = db.execute(SONG_COLUMNS + " ORDER BY s.created_at DESC, s.id DESC").fetchall()
    return [serialize_song(row) for row in rows]


@app.delete("/api/songs/{song_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_song_from_library(song_id: int):
    with connect() as db:
        song = db.execute("SELECT youtube_id FROM songs WHERE id = ?", (song_id,)).fetchone()
        if not song:
            raise HTTPException(status_code=404, detail="Song not found in the library.")
        files = find_song_files(song["youtube_id"])
        for path in files:
            try:
                path.unlink(missing_ok=True)
            except PermissionError:
                raise HTTPException(status_code=409, detail="That song's file is in use. Stop playing it and try again.")
        db.execute("DELETE FROM songs WHERE id = ?", (song_id,))
        for folder in {path.parent for path in files} - {LIBRARY}:
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/api/song-playlists")
def get_song_playlists():
    with connect() as db:
        rows = db.execute("SELECT song_id, playlist_id FROM playlist_songs").fetchall()
    memberships = {}
    for row in rows:
        memberships.setdefault(str(row["song_id"]), []).append(row["playlist_id"])
    return memberships


# --- Playlists ---------------------------------------------------------------

@app.get("/api/playlists")
def get_playlists():
    with connect() as db:
        rows = db.execute(PLAYLIST_QUERY + " GROUP BY p.id ORDER BY p.title COLLATE NOCASE").fetchall()
    return [serialize_playlist(row) for row in rows]


@app.post("/api/playlists", status_code=status.HTTP_201_CREATED)
def create_playlist(data: PlaylistRequest):
    name = data.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Enter a playlist name.")
    with connect() as db:
        if name_taken(db, name) or folder_taken(db, name):
            raise HTTPException(status_code=409, detail="A playlist with that name already exists.")
        cursor = db.execute("INSERT INTO playlists(title, original_title, source_url) VALUES (?, ?, '')", (name, name))
        return serialize_playlist(get_playlist_or_404(db, cursor.lastrowid))


@app.put("/api/playlists/{playlist_id}")
def edit_playlist(playlist_id: int, data: PlaylistEditRequest):
    with connect() as db:
        playlist = get_playlist_or_404(db, playlist_id)
        if data.reset_name:
            name = playlist["original_title"] or playlist["title"]
        else:
            name = data.name.strip() if data.name is not None else playlist["title"]
        if not name:
            raise HTTPException(status_code=400, detail="Enter a playlist name.")
        if name_taken(db, name, playlist_id) or folder_taken(db, name, playlist_id):
            raise HTTPException(status_code=409, detail="A playlist with that name already exists.")

        artwork = playlist["custom_artwork"]
        if data.reset_artwork:
            artwork = None
        elif data.artwork_data:
            try:
                header, encoded = data.artwork_data.split(",", 1)
                extension = IMAGE_TYPES.get(header.removeprefix("data:").removesuffix(";base64"))
                if not extension:
                    raise ValueError("Choose a PNG, JPEG, WebP or GIF image.")
                image = base64.b64decode(encoded, validate=True)
                if not image or len(image) > 10 * 1024 * 1024:
                    raise ValueError("Choose an image smaller than 10 MB.")
            except (ValueError, binascii.Error) as error:
                raise HTTPException(status_code=400, detail=str(error) or "Choose a valid image file.") from error
            file_name = f"playlist-{uuid4().hex}.{extension}"
            (ARTWORK / file_name).write_bytes(image)
            artwork = f"/artwork/{file_name}"
        if playlist["custom_artwork"] != artwork and (playlist["custom_artwork"] or "").startswith("/artwork/"):
            (ARTWORK / playlist["custom_artwork"].removeprefix("/artwork/")).unlink(missing_ok=True)

        db.execute("UPDATE playlists SET title = ?, artwork = ? WHERE id = ?", (name, artwork, playlist_id))
        if name != playlist["title"]:
            # Move the playlist's songs into the folder for the new name.
            for row in db.execute("SELECT song_id FROM playlist_songs WHERE playlist_id = ?", (playlist_id,)).fetchall():
                place_song_files(db, row["song_id"])
        return serialize_playlist(get_playlist_or_404(db, playlist_id))

# Delete Playlist
@app.delete("/api/playlists/{playlist_id}")
def delete_playlist(playlist_id: int, delete_songs: bool = False):
    """Delete a playlist. Its songs stay in the library unless delete_songs is true,
    in which case they are removed from the library entirely (and so from any other playlist)."""
    deleted_ids, kept_ids = [], []
    with connect() as db:
        playlist = get_playlist_or_404(db, playlist_id)
        song_ids = [row["song_id"] for row in db.execute(
            "SELECT song_id FROM playlist_songs WHERE playlist_id = ?", (playlist_id,))]
        db.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        custom_artwork = playlist["custom_artwork"] or ""
        if custom_artwork.startswith("/artwork/"):
            (ARTWORK / custom_artwork.removeprefix("/artwork/")).unlink(missing_ok=True)
        for song_id in song_ids:
            if delete_songs:
                song = db.execute("SELECT youtube_id FROM songs WHERE id = ?", (song_id,)).fetchone()
                files = find_song_files(song["youtube_id"]) if song else []
                try:
                    for path in files:
                        path.unlink(missing_ok=True)
                except PermissionError:
                    kept_ids.append(song_id)
                else:
                    db.execute("DELETE FROM songs WHERE id = ?", (song_id,))
                    deleted_ids.append(song_id)
                    for folder in {path.parent for path in files} - {LIBRARY}:
                        if folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                    continue
            else:
                kept_ids.append(song_id)
            try:
                place_song_files(db, song_id)
            except PermissionError:
                pass
    return {"deleted_song_ids": deleted_ids, "kept_song_count": len(kept_ids)}


@app.get("/api/playlists/{playlist_id}/songs")
def get_playlist_songs(playlist_id: int):
    with connect() as db:
        get_playlist_or_404(db, playlist_id)
        rows = db.execute(SONG_COLUMNS + " JOIN playlist_songs ps ON ps.song_id = s.id "
                          "WHERE ps.playlist_id = ? ORDER BY ps.position", (playlist_id,)).fetchall()
    return [serialize_song(row) for row in rows]


@app.post("/api/playlists/{playlist_id}/songs/{song_id}", status_code=status.HTTP_204_NO_CONTENT)
def add_song_to_playlist(playlist_id: int, song_id: int):
    with connect() as db:
        get_playlist_or_404(db, playlist_id)
        if not db.execute("SELECT 1 FROM songs WHERE id = ?", (song_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Song not found.")
        db.execute("INSERT OR IGNORE INTO playlist_songs(playlist_id, song_id, position) VALUES (?, ?, ?)",
                   (playlist_id, song_id, next_position(db, playlist_id)))
        place_song_files(db, song_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.delete("/api/playlists/{playlist_id}/songs/{song_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_song_from_playlist(playlist_id: int, song_id: int):
    with connect() as db:
        get_playlist_or_404(db, playlist_id)
        db.execute("DELETE FROM playlist_songs WHERE playlist_id = ? AND song_id = ?", (playlist_id, song_id))
        try:
            place_song_files(db, song_id)
        except PermissionError:
            pass  # File in use; the next server start tidies it.
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- YouTube import ----------------------------------------------------------

def unique_playlist_name(db, name, youtube_playlist_id):
    name = name.strip() or "YouTube Playlist"
    if name_taken(db, name) or folder_taken(db, name):
        name = f"{name} ({youtube_playlist_id[-6:]})"
    return name


def resolve_import_playlist(db, info, url, target_playlist_id):
    """Return the playlist row id that imported songs join, or None for a single video."""
    is_playlist = info.get("_type") in {"playlist", "multi_video"} or info.get("entries") is not None
    youtube_playlist_id = info.get("id") if is_playlist else None
    if target_playlist_id is not None:
        playlist = db.execute("SELECT id, youtube_playlist_id FROM playlists WHERE id = ?", (target_playlist_id,)).fetchone()
        if not playlist:
            raise ValueError("Playlist not found.")
        if youtube_playlist_id and not playlist["youtube_playlist_id"]:
            linked = db.execute("SELECT title FROM playlists WHERE youtube_playlist_id = ?", (youtube_playlist_id,)).fetchone()
            if linked:
                raise ValueError(f"That YouTube playlist is already linked to “{linked['title']}”.")
            db.execute("UPDATE playlists SET youtube_playlist_id = ?, source_url = ? WHERE id = ?",
                       (youtube_playlist_id, url, target_playlist_id))
        return target_playlist_id
    if not is_playlist:
        return None
    existing = db.execute("SELECT id FROM playlists WHERE youtube_playlist_id = ?", (youtube_playlist_id,)).fetchone()
    if existing:
        return existing["id"]
    name = unique_playlist_name(db, info.get("title") or "YouTube Playlist", youtube_playlist_id)
    cursor = db.execute("INSERT INTO playlists(title, original_title, youtube_playlist_id, source_url) VALUES (?, ?, ?, ?)",
                        (name, name, youtube_playlist_id, url))
    return cursor.lastrowid


def download_song(ydl, video_id, video_url):
    """Download one video's audio into library/ and save its metadata. Returns the song id."""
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
    final_path = LIBRARY / f"{video_id}{downloaded_path.suffix}"
    if downloaded_path.resolve() != final_path.resolve():
        os.replace(downloaded_path, final_path)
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
              item.get("webpage_url") or video_url, str(final_path.relative_to(HERE)),
              f"{safe_stem(title)}{final_path.suffix}"))
        return db.execute("SELECT id FROM songs WHERE youtube_id = ?", (video_id,)).fetchone()["id"]


def import_youtube(url, progress, target_playlist_id=None):
    inspect_options = {"quiet": True, "extract_flat": "in_playlist", "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(inspect_options) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as error:
        raise ValueError(f"Could not read this YouTube URL: {error}") from error
    entries = entry_info(info)
    if not entries:
        raise ValueError("No videos were found at this URL.")
    with connect() as db:
        playlist_id = resolve_import_playlist(db, info, url, target_playlist_id)
        playlist_name = db.execute("SELECT title FROM playlists WHERE id = ?", (playlist_id,)).fetchone()["title"] if playlist_id else None

    options = {"quiet": True, "noplaylist": True, "outtmpl": str(LIBRARY / "%(id)s.%(ext)s")}
    if shutil.which("ffmpeg"):
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    else:
        options["format"] = "bestaudio[ext=m4a]/bestaudio"

    imported = skipped = 0
    unavailable = []
    ordered_song_ids = []
    with yt_dlp.YoutubeDL(options) as ydl:
        for position, entry in enumerate(entries, 1):
            video_id = entry.get("id")
            progress(position, len(entries), entry.get("title") or video_id)
            video_url = entry.get("webpage_url") or entry.get("url")
            if not video_url or not video_url.startswith("http"):
                video_url = f"https://www.youtube.com/watch?v={video_id}"
            with connect() as db:
                known = db.execute("SELECT id, file_path FROM songs WHERE youtube_id = ?", (video_id,)).fetchone()
            if known and (HERE / known["file_path"]).is_file():
                song_id = known["id"]
                skipped += 1
            else:
                try:
                    song_id = download_song(ydl, video_id, video_url)
                    imported += 1
                except yt_dlp.utils.DownloadError as error:
                    reason = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[\w-]+:\s*)?", "", str(error))
                    unavailable.append({"title": entry.get("title") or video_id, "reason": reason})
                    continue
            with connect() as db:
                if playlist_id:
                    db.execute("INSERT OR IGNORE INTO playlist_songs(playlist_id, song_id, position) VALUES (?, ?, ?)",
                               (playlist_id, song_id, next_position(db, playlist_id)))
                place_song_files(db, song_id)
            ordered_song_ids.append(song_id)

    if playlist_id and ordered_song_ids:
        with connect() as db:
            # YouTube's order first, then any songs added to the playlist by hand.
            current = [row["song_id"] for row in db.execute(
                "SELECT song_id FROM playlist_songs WHERE playlist_id = ? ORDER BY position", (playlist_id,))]
            order = list(dict.fromkeys(ordered_song_ids + current))
            db.execute("UPDATE playlist_songs SET position = -position WHERE playlist_id = ?", (playlist_id,))
            db.executemany("UPDATE playlist_songs SET position = ? WHERE playlist_id = ? AND song_id = ?",
                           [(index, playlist_id, song_id) for index, song_id in enumerate(order, 1)])
    return {"imported": imported, "skipped": skipped, "unavailable": unavailable, "playlist": playlist_name}


def start_job(url, target_playlist_id=None):
    job_id = str(uuid4())
    with jobs_lock:
        jobs[job_id] = {"state": "queued", "position": 0, "total": 0, "title": None}

    def progress(position, total, title):
        with jobs_lock:
            jobs[job_id].update({"state": "importing", "position": position, "total": total, "title": title})

    def run():
        try:
            result = import_youtube(url, progress, target_playlist_id)
            with jobs_lock:
                jobs[job_id].update({"state": "complete", "result": result})
        except Exception as error:
            with jobs_lock:
                jobs[job_id].update({"state": "failed", "error": str(error)})

    executor.submit(run)
    return {"job_id": job_id}


@app.post("/api/import-youtube", status_code=status.HTTP_202_ACCEPTED)
def start_import(data: ImportRequest):
    url = (data.url or "").strip()
    if not valid_youtube_url(url):
        raise HTTPException(status_code=400, detail="Enter a YouTube video or playlist URL.")
    return start_job(url)


@app.post("/api/playlists/{playlist_id}/sync-youtube", status_code=status.HTTP_202_ACCEPTED)
def sync_youtube_playlist(playlist_id: int, data: ImportRequest):
    with connect() as db:
        playlist = get_playlist_or_404(db, playlist_id)
    url = (data.url or "").strip()
    if not url and playlist["youtube_playlist_id"]:
        url = f"https://www.youtube.com/playlist?list={urllib.parse.quote(playlist['youtube_playlist_id'])}"
    if not valid_youtube_url(url):
        raise HTTPException(status_code=400, detail="Paste this playlist’s YouTube link to connect it.")
    return start_job(url, playlist_id)


@app.get("/api/import-youtube/{job_id}")
def get_import_status(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Import job not found.")
    return job


# --- Whole-playlist download ---------------------------------------------------

class _ChunkSink:
    """A write-only file object that zipfile writes into while we stream the bytes out."""

    def __init__(self):
        self.chunks = []

    def write(self, data):
        self.chunks.append(bytes(data))
        return len(data)

    def flush(self):
        pass

    def drain(self):
        chunks, self.chunks = self.chunks, []
        return chunks


# Outside /api/ on purpose: the service worker caches /api/ responses, and a
# playlist .zip can be hundreds of megabytes.
@app.get("/download/playlist/{playlist_id}")
def download_playlist(playlist_id: int):
    with connect() as db:
        playlist = get_playlist_or_404(db, playlist_id)
        rows = db.execute("SELECT s.title, s.file_path FROM playlist_songs ps JOIN songs s ON s.id = ps.song_id "
                          "WHERE ps.playlist_id = ? ORDER BY ps.position", (playlist_id,)).fetchall()
    files = [(HERE / row["file_path"], row["title"]) for row in rows if (HERE / row["file_path"]).is_file()]
    if not files:
        raise HTTPException(status_code=404, detail="This playlist has no downloaded songs.")
    folder = safe_stem(playlist["title"])
    width = len(str(len(files)))

    def stream():
        sink = _ChunkSink()
        # MP3s don't compress, so store them as-is; numbering keeps the playlist order.
        with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
            for number, (path, title) in enumerate(files, 1):
                name = f"{folder}/{number:0{width}d} - {safe_stem(title)[:150]}{path.suffix}"
                with open(path, "rb") as source, archive.open(name, "w", force_zip64=True) as target:
                    while chunk := source.read(1024 * 1024):
                        target.write(chunk)
                        yield from sink.drain()
                yield from sink.drain()
        yield from sink.drain()

    ascii_name = folder.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
    disposition = f"attachment; filename=\"{ascii_name}.zip\"; filename*=UTF-8''{urllib.parse.quote(folder)}.zip"
    return StreamingResponse(stream(), media_type="application/zip", headers={"Content-Disposition": disposition})
