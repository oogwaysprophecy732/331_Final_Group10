# YouTube Music Library

A small FastAPI app that downloads audio from YouTube videos and playlists into a local library. It saves song metadata in SQLite, groups songs under their source playlist, records the video thumbnail, and uses the video's uploader/channel as the artist.

## Run (Windows PowerShell)

```powershell
python -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
venv\Scripts\python -m uvicorn app:app --port 8000
```

Open http://127.0.0.1:8000 and add a video or playlist URL. FFmpeg is recommended and should be on PATH for MP3 conversion. Without it, yt-dlp stores a compatible audio stream such as `.m4a`.

## Local data

- `library.sqlite3` contains artists, songs, playlists, and ordered playlist membership. It is created automatically on first launch.
- `library/` contains downloaded audio files. The browser library streams these files from the local app.
- Songs use the YouTube video ID as a stable unique key, so adding a song again updates its metadata rather than creating another song record.
- A playlist URL adds its videos to that playlist in the order returned by YouTube. A single video URL adds an ungrouped song.
- Thumbnail artwork is stored as the source thumbnail URL. Artist names come from the video's uploader/channel metadata. A playlist uses its first available song thumbnail as its cover.

Back up both `library.sqlite3` and `library/` to preserve the library. The audio downloads remain subject to YouTube's terms and the rights applicable to the content.
