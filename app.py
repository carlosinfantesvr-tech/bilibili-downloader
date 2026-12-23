"""Private Bilibili downloader: sign in, paste a link, save the video."""
import hashlib
import hmac
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp
from flask import (Flask, abort, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

USERNAME = os.environ.get("APP_USERNAME", "")
PASSWORD = os.environ.get("APP_PASSWORD", "")
CONFIGURED = bool(USERNAME and PASSWORD)

MAX_BYTES = 2 * 1024**3   # per stream
MAX_ACTIVE = 2            # downloads running at once
KEEP_SECONDS = 3600       # finished files are deleted after this
JOB_ROOT = Path(tempfile.mkdtemp(prefix="downloads-"))

app = Flask(__name__)
# Derived from the password, so changing it signs everyone out.
app.secret_key = (hashlib.sha256(f"session:{USERNAME}:{PASSWORD}".encode()).digest()
                  if CONFIGURED else secrets.token_bytes(32))
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="None",   # lets sign-in work inside an embedded preview
    SESSION_COOKIE_PARTITIONED=True,
    PERMANENT_SESSION_LIFETIME=7 * 24 * 3600,
)

jobs = {}
jobs_lock = threading.Lock()
failed_logins = []


@app.before_request
def same_origin_only():
    """Reject cross-site form posts (the cookie is SameSite=None)."""
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            abort(403)


def signed_in():
    return CONFIGURED and session.get("user") == USERNAME


@app.get("/health")
def health():
    return "ok"


@app.get("/")
def index():
    return render_template("index.html", configured=CONFIGURED, signed_in=signed_in())


@app.post("/login")
def login():
    now = time.time()
    failed_logins[:] = [t for t in failed_logins if now - t < 300]
    if len(failed_logins) >= 10:
        error = "Too many attempts. Wait a few minutes."
    else:
        user_ok = hmac.compare_digest(request.form.get("username", "").encode(), USERNAME.encode())
        pass_ok = hmac.compare_digest(request.form.get("password", "").encode(), PASSWORD.encode())
        if CONFIGURED and user_ok and pass_ok:
            session.permanent = True
            session["user"] = USERNAME
            return redirect(url_for("index"), 303)
        failed_logins.append(now)
        error = "Wrong username or password."
    return render_template("index.html", configured=CONFIGURED, signed_in=False, error=error), 401


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"), 303)


def is_host(url, *domains):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme in ("http", "https") and any(
        host == d or host.endswith("." + d) for d in domains)


def normalize_link(url):
    """Drop what yt-dlp can't match: /es/-style language prefixes and the m. host."""
    parts = urlsplit(url)
    if parts.hostname not in ("bilibili.com", "www.bilibili.com", "m.bilibili.com"):
        return url
    path = re.sub(r"^/[a-z]{2}(-[A-Za-z]+)?(?=/(video|bangumi)/)", "", parts.path)
    return parts._replace(scheme="https", netloc="www.bilibili.com", path=path).geturl()


def resolve_link(url):
    """Return a bilibili.com URL, expanding b23.tv short links, or None."""
    if is_host(url, "b23.tv"):
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                url = response.geturl()
        except urllib.error.HTTPError as error:
            url = error.url
        except OSError:
            return None
    return normalize_link(url) if is_host(url, "bilibili.com") else None


def download(job, url):
    def progress(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d["status"] == "downloading" and total:
            job["percent"] = int(100 * d.get("downloaded_bytes", 0) / total)

    options = {
        # H.264 + AAC plays everywhere; fall back to whatever exists.
        "format": "bv*[vcodec^=avc1]+ba[ext=m4a]/bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": str(job["dir"] / "%(title).80B [%(id)s].%(ext)s"),
        "noplaylist": True,
        "playlist_items": "1",
        "max_filesize": MAX_BYTES,
        "allowed_extractors": ["(?i)bili.*"],
        "progress_hooks": [progress],
        "quiet": True,
        "noprogress": True,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])
        files = [p for p in job["dir"].iterdir() if p.suffix == ".mp4"]
        if not files:
            raise RuntimeError("No video was saved. It may be larger than 2 GB.")
        job.update(file=max(files, key=lambda p: p.stat().st_size), state="done")
    except Exception as error:  # shown to the signed-in user
        app.logger.warning("download failed: %s", error)
        job.update(error=str(error).removeprefix("ERROR: "), state="failed")
    finally:
        job["finished"] = time.time()


def cleanup():
    now = time.time()
    for job_id, job in list(jobs.items()):
        if job["finished"] and now - job["finished"] > KEEP_SECONDS:
            shutil.rmtree(job["dir"], ignore_errors=True)
            jobs.pop(job_id, None)


@app.post("/jobs")
def create_job():
    if not signed_in():
        abort(401)
    url = resolve_link(request.form.get("url", "").strip())
    if not url:
        return jsonify(error="Paste a bilibili.com or b23.tv link."), 400
    with jobs_lock:
        cleanup()
        if sum(j["state"] == "working" for j in jobs.values()) >= MAX_ACTIVE:
            return jsonify(error="Two downloads are already running. Try again soon."), 429
        job_id = secrets.token_urlsafe(16)
        job = {"state": "working", "percent": 0, "finished": None,
               "dir": Path(tempfile.mkdtemp(dir=JOB_ROOT))}
        jobs[job_id] = job
    threading.Thread(target=download, args=(job, url), daemon=True).start()
    return jsonify(id=job_id), 202


@app.get("/jobs/<job_id>")
def job_status(job_id):
    if not signed_in():
        abort(401)
    job = jobs.get(job_id) or abort(404)
    return jsonify(state=job["state"], percent=job["percent"], error=job.get("error"),
                   name=job["file"].name if job["state"] == "done" else None)


@app.get("/jobs/<job_id>/file")
def job_file(job_id):
    if not signed_in():
        abort(401)
    job = jobs.get(job_id)
    if not job or job["state"] != "done":
        abort(404)
    return send_file(job["file"], as_attachment=True, download_name=job["file"].name)
