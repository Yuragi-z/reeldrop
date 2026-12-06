# Reeldrop

Paste a link. Save the clip.

Reels, videos and audio from YouTube, Instagram and Pinterest — pick the
format and quality, and the file lands in your library. Built with Flask and
yt-dlp.

- **Phone** → app UI (paste → choose format → save)
- **Computer / tablet** → website UI with the full library

## Run locally

```
pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:5000>.

ffmpeg must be installed and on PATH (used for merging video+audio and MP3).

## Deploy

See [DEPLOY.md](DEPLOY.md) — free hosting on Render in about 10 minutes.

## Use it right

Only save clips you own, have permission to use, or that are licensed for
reuse. Platforms have their own rules and creators own their work.
Not affiliated with YouTube, Instagram or Pinterest.
