# Reeldrop — Cloud deploy (Render, free)

This folder contains everything needed to run Reeldrop in the cloud.
Total time: about 10 minutes. No credit card needed.

## Files in this folder

| File | Purpose |
|---|---|
| `app.py` | The whole app (Flask backend + all three UIs) |
| `requirements.txt` | Python dependencies (flask, yt-dlp, gunicorn) |
| `Dockerfile` | Tells Render how to build the server (includes ffmpeg) |
| `README.md` | Shown on the GitHub repo page |
| `DEPLOY.md` | This guide |

## Steps

### 1. Put the files on GitHub (5 min)

1. Go to <https://github.com> and sign in (or create a free account).
2. Click the **+** icon (top right) → **New repository**.
3. Name it `reeldrop`, keep it **Public**, click **Create repository**.
4. On the empty repo page, click **Add file** → **Upload files**.
5. Drag **all five files** from this folder into the page
   (`app.py`, `requirements.txt`, `Dockerfile`, `README.md`, `DEPLOY.md`).
6. Scroll down, click **Commit changes**.

### 2. Deploy on Render (3 min)

1. Go to <https://render.com> and sign up **with GitHub**.
2. Click **New +** → **Web Service**.
3. Connect your GitHub account if asked, then select the `reeldrop` repo.
4. Fill in the form:
   - **Name**: `reeldrop`
   - **Region**: default (closest to you)
   - **Branch**: `main`
   - **Runtime**: **Docker** (it will detect the Dockerfile)
   - **Instance Type / Plan**: **Free**
5. Click **Create Web Service** (or **Deploy**).
6. Wait ~3–5 minutes for the build. Watch the logs — when you see
   `Booting worker`, it is live.

### 3. Use it

Your app is at `https://reeldrop-xxxx.onrender.com` (Render shows the exact
URL). Open it — phones get the app UI, computers get the website.

## Things to know

- **Sleep**: after 15 minutes with no visitors, the service sleeps. The next
  visitor wakes it in about 1 minute (Render shows a loading page). To avoid
  the wait during a demo, open the link once yourself beforehand.
- **Library resets**: the free plan has no permanent disk. Files your friends
  download live in the library until the service sleeps or redeploys, then the
  library starts empty. The files themselves still save to each visitor's own
  device.
- **Bandwidth**: 5 GB outbound per month on the free plan — roughly 30–50
  video downloads. Fine for a demo.
- **YouTube bot checks / Pinterest login walls**: datacenter IPs get
  "Sign in to confirm you're not a bot" (YouTube) or bounced to
  `/login` (Pinterest). The app retries by itself for about a minute
  across seven player clients, but the reliable fix is a cookies.txt:
  1. In your browser, log in to YouTube (and Pinterest), then export
     cookies for those sites with an extension such as **Get cookies.txt
     LOCALLY** (Netscape format). One file can hold both sites.
  2. On Render: **Environment** → add `COOKIES_TXT` → paste the file's
     contents → Save (Render restarts the service).
  3. Locally: put `cookies.txt` next to app.py and set
     `COOKIES_FILE=cookies.txt`.
  Check **Settings** on the site: "JS runtime" must show a node/deno
  version and "Status" must show `set (env)` — if JS runtime is missing,
  the Dockerfile (Node install) did not deploy.
- **Cookies are credentials**: never commit a cookies.txt to GitHub
  (the .gitignore already blocks it) — anyone with the file can use
  your logged-in sessions.
- **Carousels/mixed posts**: Instagram carousels and Pinterest slides download
  every slide as its own file (videos and images in one run). The completion
  dialog offers "Save all files (ZIP)".
- **Updating**: upload the changed files to GitHub (`app.py`,
  `requirements.txt`, `Dockerfile`), then on Render use **Manual Deploy** →
  **Clear build cache & deploy**.

## Local development (unchanged)

```
venv\Scripts\python.exe app.py
```

then open <http://127.0.0.1:5000>.
