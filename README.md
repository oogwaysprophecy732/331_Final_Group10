<h1>GreyMatter</h1>

Run these commands in the Terminal to start the local server.

1. cd /331_Final_Group10/youtube-downloader
  on your local machine

3. python -m venv venv

4. venv\Scripts\python -m pip install -r requirements.txt

5. venv\Scripts\python -m unicorn app:app --port 8001

6. winget install Gyan.FFmpeg

7. Then open http://127.0.0.1:8001 in your browser. Press Ctrl + C in the terminal to stop the server.
   
The library database is created (library.sqlite3) automatically the first time you run the app.
