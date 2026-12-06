# GreyMatter Music Library

A FastAPI app that downloads audio from YouTube videos and playlists into a local library, with the GreyMatter web player on top. It saves song metadata in SQLite, keeps each playlist in its own folder, and uses the video's uploader/channel as the artist.

## Run (Windows PowerShell)

```powershell
python -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
venv\Scripts\python -m uvicorn app:app --port 8001
```

Open http://127.0.0.1:8001. FFmpeg should be on PATH so downloads are saved as MP3; without it, yt-dlp keeps a compatible stream such as `.m4a`.

## What the page can do

- Import a YouTube video or playlist (Import tab). Imports run in the background with progress; songs already in the library are not downloaded again.
- Play, search and shuffle songs; create, rename and re-cover playlists; add and remove songs.
- **Update from YouTube** re-reads a playlist's YouTube link and adds new songs.
- **Download playlist** saves the whole playlist as one `.zip`, numbered in playlist order.
- **Make playlist available offline** stores songs in the browser through the service worker.

## Local data

- `library.sqlite3` holds artists, songs, playlists and playlist order. It is created on first launch.
- `library/<playlist name>/` holds a copy of every song in that playlist, named `Song title [video id].mp3`. Songs in no playlist live in `library/` as `<video id>.mp3`. Adding, removing or renaming in the app keeps these folders in step.
- `artwork/` holds playlist cover images you upload.

Back up `library.sqlite3`, `library/` and `artwork/` to preserve the library. Downloads remain subject to YouTube's terms and the rights applicable to the content.

## Files

- `app.py` – the server and API
- `index.html`, `css/`, `js/`, `assets/` – the GreyMatter page
- `service-worker.js`, `manifest.webmanifest` – offline support and install-as-app
