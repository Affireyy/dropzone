#!/usr/bin/env python3
"""
Dropzone - tiny private file hosting for low-power boards (Raspberry Pi 2 etc.)

One process, two sites:
  * PUBLIC  (default 127.0.0.1:8080) - read-only, download only. Point cloudflared here.
  * PRIVATE (default 0.0.0.0:8081)   - password protected, upload/download/delete.
                                       Reachable on LAN + Tailscale only (IP allowlist).

Usage:
  python3 dropzone.py --set-password   # first run: set the private-site password
  python3 dropzone.py                  # start both sites
"""
import argparse
import getpass
import hmac
import ipaddress
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import (Flask, Request, abort, flash, get_flashed_messages, redirect,
                   render_template, request, send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("DROPZONE_CONFIG", BASE_DIR / "dropzone.json"))

DEFAULTS = {
    "files_dir": str(BASE_DIR / "files"),   # the one folder that holds every file
    "public_host": "127.0.0.1",             # keep on loopback; cloudflared connects locally
    "public_port": 8080,
    "private_host": "0.0.0.0",              # LAN + Tailscale
    "private_port": 8081,
    "max_upload_mb": 10240,                 # per upload (10 GB)
    "min_free_mb": 200,                     # always keep this much disk free
    "threads": 4,                           # worker threads per site (Pi 2 has 4 cores)
    # private site only answers to these networks (LAN, loopback, Tailscale CGNAT/ULA)
    "allowed_networks": [
        "127.0.0.0/8", "::1/128",
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "100.64.0.0/10",       # Tailscale IPv4
        "fc00::/7",            # ULA, includes Tailscale IPv6
        "fe80::/10",
    ],
    "password_hash": "",
    "secret_key": "",
}

CFG = dict(DEFAULTS)
FILES_DIR = Path(DEFAULTS["files_dir"])
TMP_DIR = FILES_DIR / ".tmp"
MB = 1024 * 1024
CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "img-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


# --------------------------------------------------------------------------- config

def load_config():
    global CFG, FILES_DIR, TMP_DIR
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    changed = not CONFIG_PATH.exists()
    if not cfg["secret_key"]:
        cfg["secret_key"] = secrets.token_hex(32)
        changed = True
    CFG = cfg
    if changed:
        save_config()
    FILES_DIR = Path(cfg["files_dir"]).expanduser().resolve()
    TMP_DIR = FILES_DIR / ".tmp"
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    TMP_DIR.mkdir(exist_ok=True)
    # Keep upload spooling on the same disk as the files (/tmp is often RAM on small boards)
    tempfile.tempdir = str(TMP_DIR)


def save_config():
    CONFIG_PATH.write_text(json.dumps(CFG, indent=2))
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def set_password():
    pw = getpass.getpass("New Dropzone password (min 8 chars): ")
    if len(pw) < 8:
        sys.exit("Password too short.")
    if pw != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match.")
    try:  # light scrypt so logins stay snappy on a Pi 2
        h = generate_password_hash(pw, method="scrypt:16384:8:1")
    except Exception:
        h = generate_password_hash(pw, method="pbkdf2:sha256:200000")
    CFG["password_hash"] = h
    save_config()
    print(f"Password saved to {CONFIG_PATH}")


# --------------------------------------------------------------------------- helpers

def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def human_date(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def list_files():
    out = []
    with os.scandir(FILES_DIR) as it:
        for e in it:
            if e.name.startswith(".") or e.is_symlink() or not e.is_file():
                continue
            st = e.stat()
            out.append({"name": e.name, "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda f: f["mtime"], reverse=True)
    return out


def safe_file(name):
    """Return the Path for a file in the drop folder or 404. Flat folder, no traversal."""
    if name != os.path.basename(name) or name.startswith("."):
        abort(404)
    p = FILES_DIR / name
    if p.is_symlink() or not p.is_file():
        abort(404)
    return p


def download(name):
    safe_file(name)
    # as_attachment: never render uploaded HTML/SVG in the browser. conditional: Range/resume support.
    return send_from_directory(FILES_DIR, name, as_attachment=True, conditional=True, max_age=0)


def unique_path(name):
    p = FILES_DIR / name
    if not p.exists():
        return p
    stem, ext = os.path.splitext(name)
    i = 1
    while True:
        p = FILES_DIR / f"{stem} ({i}){ext}"
        if not p.exists():
            return p
        i += 1


def clean_tmp(max_age_s=6 * 3600):
    now = time.time()
    for p in TMP_DIR.glob("*"):
        try:
            if p.is_file() and now - p.stat().st_mtime > max_age_s:
                p.unlink()
        except OSError:
            pass


def disk_info():
    u = shutil.disk_usage(FILES_DIR)
    return {"total": u.total, "used": u.used, "free": u.free,
            "pct": round(u.used / u.total * 100) if u.total else 0}


def ip_allowed(addr):
    try:
        ip = ipaddress.ip_address(addr)
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return any(ip in ipaddress.ip_network(n) for n in CFG["allowed_networks"])
    except ValueError:
        return False


def asset(filename):
    """URL for a static file with its mtime as a cache-buster."""
    try:
        v = int((BASE_DIR / "static" / filename).stat().st_mtime)
    except OSError:
        v = 0
    return url_for("static", filename=filename, v=v)


def make_app(name):
    app = Flask(name, static_folder=str(BASE_DIR / "static"), static_url_path="/static",
                template_folder=str(BASE_DIR / "templates"))
    app.jinja_env.filters["size"] = human_size
    app.jinja_env.filters["date"] = human_date
    app.jinja_env.globals["asset"] = asset
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 3600

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    return app


# --------------------------------------------------------------------------- public site

def build_public():
    app = make_app("dropzone_public")

    @app.before_request
    def read_only():
        if request.method not in ("GET", "HEAD"):
            abort(405)

    @app.get("/")
    def index():
        return render_template("public.html", files=list_files())

    @app.get("/d/<name>")
    def get_file(name):
        return download(name)

    @app.errorhandler(404)
    def nf(_):
        return render_template("error.html", code=404, text="Not found"), 404

    @app.errorhandler(405)
    def na(_):
        return render_template("error.html", code=405, text="Read only"), 405

    @app.after_request
    def csp(resp):
        resp.headers["Content-Security-Policy"] = CSP
        return resp

    return app


# --------------------------------------------------------------------------- private site

class UploadRequest(Request):
    """Stream uploaded files straight into the drop folder's .tmp dir so finishing an
    upload is a rename, not a second copy. Saves SD-card writes and disk space."""

    def _get_file_stream(self, total_content_length, content_type, filename=None, content_length=None):
        return tempfile.NamedTemporaryFile(dir=TMP_DIR, prefix="up-", delete=False)


_fail = {}          # ip -> [count, first_ts]
_fail_lock = threading.Lock()
MAX_FAILS, LOCK_S = 5, 300


def build_private():
    app = make_app("dropzone_private")
    app.request_class = UploadRequest
    app.secret_key = CFG["secret_key"]
    app.config.update(
        MAX_CONTENT_LENGTH=int(CFG["max_upload_mb"]) * MB,
        SESSION_COOKIE_NAME="dropzone_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )

    def token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    def check_csrf():
        # token travels in the query string / header so we can verify it BEFORE
        # reading a (possibly huge) multipart body
        sent = request.args.get("csrf") or request.headers.get("X-CSRF-Token") or ""
        if not hmac.compare_digest(sent, session.get("csrf", "")):
            abort(400)

    app.jinja_env.globals["csrf"] = token

    @app.before_request
    def guard():
        if not ip_allowed(request.remote_addr):
            abort(403)
        if request.endpoint not in ("login", "static") and not session.get("auth"):
            return redirect(url_for("login"))

    @app.after_request
    def csp(resp):
        resp.headers["Content-Security-Policy"] = CSP
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/login", methods=["GET", "POST"])
    def login():
        ip = request.remote_addr
        if request.method == "POST":
            check_csrf()
            with _fail_lock:
                n, first = _fail.get(ip, [0, time.time()])
                if time.time() - first > LOCK_S:
                    n, first = 0, time.time()
                locked = n >= MAX_FAILS
            if locked:
                flash("Too many attempts. Try again in a few minutes.", "err")
            elif CFG["password_hash"] and check_password_hash(CFG["password_hash"], request.form.get("password", "")):
                with _fail_lock:
                    _fail.pop(ip, None)
                session.clear()
                session["auth"] = True
                session.permanent = True
                return redirect(url_for("index"))
            else:
                with _fail_lock:
                    _fail[ip] = [n + 1, first]
                time.sleep(1)
                flash("Wrong password.", "err")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        check_csrf()
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def index():
        return render_template("private.html", files=list_files(), disk=disk_info(),
                               max_mb=CFG["max_upload_mb"])

    @app.get("/d/<name>")
    def get_file(name):
        return download(name)

    def done(xhr):
        # XHR uploads reload the page themselves; flashes are shown after reload
        return ("", 204) if xhr else redirect(url_for("index"))

    @app.post("/upload")
    def upload():
        check_csrf()
        xhr = request.headers.get("X-Requested-With") == "xhr"
        need = (request.content_length or 0) * 2   # waitress spools the body to disk, then it is parsed into a second temp file
        if need > disk_info()["free"] - int(CFG["min_free_mb"]) * MB:
            flash("Not enough free disk space for that upload.", "err")
            return done(xhr)
        saved = 0
        files = request.files.getlist("files")
        try:
            for f in files:
                name = secure_filename(f.filename or "")
                tmp = getattr(f.stream, "name", None)
                if not name or not tmp:
                    continue
                f.stream.flush()
                f.stream.close()
                dest = unique_path(name)
                os.replace(tmp, dest)
                try:
                    os.chmod(dest, 0o644)
                except OSError:
                    pass
                saved += 1
        finally:
            for f in files:   # remove anything that wasn't moved
                tmp = getattr(f.stream, "name", None)
                if tmp and os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            clean_tmp()
        flash(f"Uploaded {saved} file{'s' if saved != 1 else ''}." if saved else "No files uploaded.",
              "ok" if saved else "err")
        return done(xhr)

    @app.post("/delete/<name>")
    def delete(name):
        check_csrf()
        safe_file(name).unlink()
        flash(f"Deleted {name}.", "ok")
        return redirect(url_for("index"))

    @app.errorhandler(413)
    def too_big(_):
        flash(f"Upload too large (limit {CFG['max_upload_mb']} MB per upload).", "err")
        return done(request.headers.get("X-Requested-With") == "xhr")

    @app.errorhandler(403)
    def forbidden(_):
        return render_template("error.html", code=403, text="Forbidden"), 403

    @app.errorhandler(404)
    def nf(_):
        return render_template("error.html", code=404, text="Not found"), 404

    return app


# --------------------------------------------------------------------------- run

def serve(app, host, port, max_body):
    from waitress.server import create_server
    srv = create_server(app, host=host, port=port, threads=int(CFG["threads"]),
                        max_request_body_size=max_body, ident="dropzone",
                        channel_timeout=300, clear_untrusted_proxy_headers=True)
    srv.run()


def main():
    ap = argparse.ArgumentParser(description="Dropzone file hosting")
    ap.add_argument("--set-password", action="store_true", help="set the private-site password and exit")
    args = ap.parse_args()

    load_config()
    if args.set_password:
        set_password()
        return
    if not CFG["password_hash"]:
        sys.exit("No password set. Run:  python3 dropzone.py --set-password")

    clean_tmp(max_age_s=0)   # drop leftovers from interrupted uploads
    public, private = build_public(), build_private()
    max_body = int(CFG["max_upload_mb"]) * MB + MB

    print(f"Files folder : {FILES_DIR}")
    print(f"Public  (read-only) : http://{CFG['public_host']}:{CFG['public_port']}")
    print(f"Private (login)     : http://{CFG['private_host']}:{CFG['private_port']}")
    sys.stdout.flush()

    t = threading.Thread(target=serve, daemon=True,
                         args=(private, CFG["private_host"], int(CFG["private_port"]), max_body))
    t.start()
    # public site: tiny request bodies only, it never accepts uploads
    serve(public, CFG["public_host"], int(CFG["public_port"]), 64 * 1024)


if __name__ == "__main__":
    main()
