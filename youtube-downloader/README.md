# YouTube Downloader

A bare-bones version of GreyMatter: paste a YouTube video URL and the audio is saved to your computer's Downloads folder. No library, playlists, player or imports.

## Run (Windows PowerShell)

```powershell
python -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
venv\Scripts\python -m uvicorn app:app --port 8000
```

Open http://127.0.0.1:8000, paste a URL and click **Download**.

If FFmpeg is installed and on your PATH, files are converted to MP3. Without it, the audio is saved as `.m4a` (or `.webm`) as YouTube serves it.
