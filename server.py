"""
yt-dlp Flask backend
--------------------
Run:  pip install flask yt-dlp
      python server.py

The server listens on http://localhost:5000 by default.
Set the PORT environment variable to change it.

Endpoints
---------
POST /download
    Body (JSON):
        url         string   required
        format      string   optional  yt-dlp -f value
        output      string   optional  yt-dlp -o template
        audioCodec  string   optional  e.g. "mp3"
        rateLimit   string   optional  e.g. "2M"
        flags       [string] optional  list of extra flags

    Returns: the downloaded file as a binary stream with the
             correct Content-Disposition header so the browser
             saves it directly.

GET /info?url=<url>
    Returns JSON with video title, thumbnail, duration, formats.

GET /health
    Returns {"status":"ok"}.
"""

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, jsonify, request, send_file, after_this_request
from flask import make_response

app = Flask(__name__)

# ── CORS helper (allow the HTML front-end served from any origin) ──────────────
@app.after_request
def add_cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


# ── /info ──────────────────────────────────────────────────────────────────────
@app.route("/info", methods=["GET", "OPTIONS"])
def info():
    if request.method == "OPTIONS":
        return make_response("", 204)

    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "url parameter required"}), 400

    try:
        result = subprocess.run(
            [
                "yt-dlp",
                "--dump-json",
                "--no-playlist",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            err = result.stderr.strip().splitlines()[-1] if result.stderr else "unknown error"
            return jsonify({"error": err}), 400

        import json
        data = json.loads(result.stdout)
        return jsonify(
            {
                "title": data.get("title"),
                "thumbnail": data.get("thumbnail"),
                "duration": data.get("duration"),
                "uploader": data.get("uploader"),
                "view_count": data.get("view_count"),
                "ext": data.get("ext"),
                "formats": [
                    {
                        "format_id": f.get("format_id"),
                        "ext": f.get("ext"),
                        "resolution": f.get("resolution") or f.get("format_note"),
                        "filesize": f.get("filesize"),
                    }
                    for f in data.get("formats", [])
                ],
            }
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "timed out fetching info"}), 504
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── /download ──────────────────────────────────────────────────────────────────
@app.route("/download", methods=["POST", "OPTIONS"])
def download():
    if request.method == "OPTIONS":
        return make_response("", 204)

    body = request.get_json(silent=True) or {}
    url = body.get("url", "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400

    fmt        = body.get("format", "").strip()
    tmpl       = body.get("output", "%(title)s.%(ext)s").strip() or "%(title)s.%(ext)s"
    audio_codec = body.get("audioCodec", "").strip()
    rate_limit  = body.get("rateLimit", "").strip()
    extra_flags = body.get("flags", [])

    # Sanitise output template — must not contain path separators
    safe_tmpl = re.sub(r"[/\\]", "_", tmpl)
    if not safe_tmpl:
        safe_tmpl = "%(title)s.%(ext)s"

    # Work inside a unique temp directory so parallel requests don't collide
    tmpdir = tempfile.mkdtemp(prefix="ytdlp_")
    out_tmpl = os.path.join(tmpdir, safe_tmpl)

    cmd = ["yt-dlp"]
    if fmt:
        cmd += ["-f", fmt]
    cmd += ["-o", out_tmpl]
    if audio_codec:
        cmd += ["-x", "--audio-format", audio_codec]
    if rate_limit:
        cmd += ["-r", rate_limit]

    # Whitelist of safe passthrough flags
    allowed_flags = {
        "--write-subs", "--embed-subs", "--embed-thumbnail",
        "--add-metadata", "--no-playlist", "--restrict-filenames",
        "--sponsorblock-remove", "--cookies-from-browser",
    }
    for flag in extra_flags:
        parts = flag.split()
        if parts and parts[0] in allowed_flags:
            cmd += parts

    cmd.append(url)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,   # 10 min ceiling
            cwd=tmpdir,
        )
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": "download timed out"}), 504
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": str(exc)}), 500

    if result.returncode != 0:
        err = result.stderr.strip().splitlines()[-1] if result.stderr else "yt-dlp failed"
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": err}), 400

    # Find the file yt-dlp actually wrote (may differ from template due to ext)
    files = [f for f in Path(tmpdir).iterdir() if f.is_file()]
    if not files:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": "no output file produced"}), 500

    # If multiple files, prefer the largest (video > subtitle, etc.)
    output_file = max(files, key=lambda f: f.stat().st_size)

    # Schedule temp-dir cleanup after the response is sent
    @after_this_request
    def cleanup(response):
        def _rm():
            time.sleep(5)
            shutil.rmtree(tmpdir, ignore_errors=True)
        threading.Thread(target=_rm, daemon=True).start()
        return response

    return send_file(
        str(output_file),
        as_attachment=True,
        download_name=output_file.name,
    )


# ── entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"[yt-dlp server] listening on http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
