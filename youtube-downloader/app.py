import shutil
import tempfile
import urllib.parse
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

HERE = Path(__file__).resolve().parent
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}

app = FastAPI()


class DownloadRequest(BaseModel):
    url: str


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")


@app.post("/api/download")
def download(data: DownloadRequest):
    url = data.url.strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in YOUTUBE_HOSTS:
        raise HTTPException(status_code=400, detail="Please enter a YouTube video URL.")

    workdir = Path(tempfile.mkdtemp())
    options = {"quiet": True, "noplaylist": True, "outtmpl": str(workdir / "%(title)s.%(ext)s")}
    if shutil.which("ffmpeg"):
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    else:
        # Without FFmpeg, take an audio stream that needs no conversion.
        options["format"] = "bestaudio[ext=m4a]/bestaudio"

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])
    except yt_dlp.utils.DownloadError as error:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=f"Could not download this video: {error}")

    files = [path for path in workdir.iterdir() if path.is_file()]
    if not files:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=500, detail="Download produced no file.")
    file = files[0]
    return FileResponse(file, filename=file.name, background=BackgroundTask(shutil.rmtree, workdir, True))
