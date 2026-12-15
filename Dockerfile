FROM python:3.12-slim

# ffmpeg is required for merging video+audio and for MP3 conversion.
# Node.js (>= 22) is required by yt-dlp as a JavaScript runtime: without one
# yt-dlp drops the tv_samsung/web YouTube clients and server IPs then get
# "Sign in to confirm you're not a bot". Same major version as dev machine.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && curl -fsSL https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-x64.tar.gz \
       | tar -xz -C /usr/local --strip-components=1 \
    && node --version \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

# Render injects $PORT (default 10000). Single worker keeps the in-memory
# download-job registry shared across progress-poll requests; threads handle
# concurrency.
EXPOSE 10000
CMD gunicorn --bind 0.0.0.0:${PORT:-10000} --workers 1 --threads 8 --timeout 120 app:app
