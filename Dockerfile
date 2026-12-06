FROM python:3.12-slim

# ffmpeg is required for merging video+audio and for MP3 conversion
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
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
