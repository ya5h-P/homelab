import os
import json
import secrets
import hmac
import hashlib
import time
import threading
from pathlib import Path
from urllib.parse import urlsplit
from collections import defaultdict, deque
from flask import Flask, request, redirect, make_response, render_template_string, jsonify
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)

COOKIE_NAME = "fh_session"
CSRF_COOKIE_NAME = "fh_csrf"
REMEMBER_SESSION_TTL = 60 * 60 * 24 * 7  # 7 days
SHORT_SESSION_TTL = 60 * 60 * 24         # 24 hours (browser session cookie)
MAX_ACTIVE_SESSIONS = 50
FORCE_SECURE_COOKIE = os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes")

# Persistent data volume (/data) holds admin.json and sessions.json with 0600 perms.
DATA_DIR = Path(os.environ.get("AUTH_DATA_DIR", "/data"))
ADMIN_FILE = DATA_DIR / "admin.json"
SESSIONS_FILE = DATA_DIR / "sessions.json"
_data_lock = threading.Lock()

# Precomputed dummy hash so invalid usernames take the same verification time.
_DUMMY_HASH = generate_password_hash("timing-pad-not-a-real-password")

# Per-IP rate limiting (in-memory; single gunicorn worker keeps state consistent).
LOGIN_ATTEMPT_WINDOW = 15 * 60  # 15 minutes
LOGIN_MAX_ATTEMPTS = 5
MAX_TRACKED_IPS = 1000

_login_attempts = defaultdict(deque)
_login_attempts_lock = threading.Lock()


def _atomic_write_json(path: Path, data: dict):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json(path: Path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _is_configured() -> bool:
    return ADMIN_FILE.exists()


def _load_admin():
    data = _read_json(ADMIN_FILE, None)
    if isinstance(data, dict) and "username" in data and "password_hash" in data:
        return data
    return None


def _save_admin(username: str, password_hash: str):
    _atomic_write_json(ADMIN_FILE, {"username": username, "password_hash": password_hash})


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _prune_sessions(sessions: dict, now: float) -> dict:
    active = {k: v for k, v in sessions.items() if isinstance(v, dict) and v.get("exp", 0) > now}
    if len(active) > MAX_ACTIVE_SESSIONS:
        ordered = sorted(active.items(), key=lambda kv: kv[1].get("exp", 0), reverse=True)
        active = dict(ordered[:MAX_ACTIVE_SESSIONS])
    return active


def _create_session(username: str, ttl: int) -> str:
    token = secrets.token_urlsafe(32)
    token_hash = _hash_token(token)
    now = time.time()
    with _data_lock:
        sessions = _prune_sessions(_read_json(SESSIONS_FILE, {}), now)
        sessions[token_hash] = {"username": username, "exp": int(now) + ttl}
        _atomic_write_json(SESSIONS_FILE, sessions)
    return token


def _verify_session(token: str) -> bool:
    if not token or len(token) < 20:
        return False
    token_hash = _hash_token(token)
    now = time.time()
    with _data_lock:
        sessions = _read_json(SESSIONS_FILE, {})
        entry = sessions.get(token_hash)
        if not isinstance(entry, dict) or entry.get("exp", 0) <= now:
            if token_hash in sessions:
                sessions = _prune_sessions(sessions, now)
                _atomic_write_json(SESSIONS_FILE, sessions)
            return False
        return True


def _revoke_session(token: str):
    if not token:
        return
    token_hash = _hash_token(token)
    now = time.time()
    with _data_lock:
        sessions = _read_json(SESSIONS_FILE, {})
        if token_hash in sessions:
            sessions.pop(token_hash, None)
            sessions = _prune_sessions(sessions, now)
            _atomic_write_json(SESSIONS_FILE, sessions)


# One-time setup token printed only to container logs so only someone with
# server/Docker access can claim first-run admin setup.
_setup_token = None
if not _is_configured():
    _setup_token = secrets.token_urlsafe(18)
    print("=" * 60, flush=True)
    print("f-hserver: no admin account configured yet.", flush=True)
    print("Open the dashboard (/setup) and enter this one-time token:", flush=True)
    print(f"  {_setup_token}", flush=True)
    print("=" * 60, flush=True)


def _client_ip() -> str:
    # auth-service sits on an internal Docker network behind the trusted Nginx
    # reverse proxy, which overwrites X-Real-IP with $remote_addr.
    return request.headers.get("X-Real-IP") or request.remote_addr or "unknown"


def _is_secure_request() -> bool:
    if FORCE_SECURE_COOKIE:
        return True
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    return request.is_secure or proto == "https"


def _rate_limited(ip: str) -> bool:
    now = time.time()
    with _login_attempts_lock:
        if len(_login_attempts) > MAX_TRACKED_IPS:
            stale = [
                k for k, dq in _login_attempts.items()
                if not dq or now - dq[-1] > LOGIN_ATTEMPT_WINDOW
            ]
            for k in stale:
                _login_attempts.pop(k, None)
        attempts = _login_attempts[ip]
        while attempts and now - attempts[0] > LOGIN_ATTEMPT_WINDOW:
            attempts.popleft()
        return len(attempts) >= LOGIN_MAX_ATTEMPTS


def _record_failed_attempt(ip: str):
    with _login_attempts_lock:
        _login_attempts[ip].append(time.time())


def _clear_attempts(ip: str):
    with _login_attempts_lock:
        _login_attempts.pop(ip, None)


def _safe_next_url(raw: str) -> str:
    """Allow only local relative paths on this origin (blocks open redirects)."""
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00", "\\")):
        return "/"
    parsed = urlsplit(raw)
    if parsed.scheme or parsed.netloc:
        return "/"
    if not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return "/"
    if parsed.path in ("/login", "/setup", "/logout", "/verify"):
        return "/"
    return f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path


def _ensure_csrf_token() -> str:
    token = request.cookies.get(CSRF_COOKIE_NAME, "")
    if len(token) >= 24:
        return token
    return secrets.token_urlsafe(24)


def _valid_csrf() -> bool:
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
    submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
    if not cookie_token or not submitted:
        return False
    return hmac.compare_digest(cookie_token, submitted)


def _set_csrf_cookie(resp, token: str):
    # Readable by same-origin dashboard JS so POST /logout can send X-CSRF-Token.
    resp.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        max_age=REMEMBER_SESSION_TTL,
        httponly=False,
        samesite="Lax",
        secure=_is_secure_request(),
        path="/",
    )


def _set_session_cookie(resp, token: str, remember: bool):
    kwargs = {
        "httponly": True,
        "samesite": "Lax",
        "secure": _is_secure_request(),
        "path": "/",
    }
    if remember:
        kwargs["max_age"] = REMEMBER_SESSION_TTL
    resp.set_cookie(COOKIE_NAME, token, **kwargs)


@app.after_request
def _security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )
    return resp


PAGE_STYLE = """
  :root{
    --bg:#171320; --surface:#1f1a2c; --line:#3a3150;
    --accent:#8c5dd9; --accent-dim:#6b46a8;
    --text:#e8e3f5; --muted:#8a82a3; --down:#ff6b6b;
    --mono: ui-monospace, "JetBrains Mono", "Fira Code", "SFMono-Regular", Consolas, monospace;
  }
  *{box-sizing:border-box; margin:0; padding:0;}
  body{
    background:
      radial-gradient(circle at 15% 0%, rgba(140,93,217,0.10), transparent 45%),
      var(--bg);
    color:var(--text); font-family:var(--mono);
    min-height:100vh; display:flex; align-items:center; justify-content:center;
    padding:20px;
  }
  .box{
    width:100%; max-width:340px; border:1px solid var(--line); background:var(--surface);
    padding:28px 24px;
  }
  .eyebrow{
    font-size:11px; letter-spacing:.12em; text-transform:uppercase;
    color:var(--accent); margin-bottom:4px;
  }
  h1{font-size:18px; font-weight:600; margin-bottom:10px;}
  p.hint{font-size:12px; color:var(--muted); margin-bottom:20px; line-height:1.6;}
  label.field{
    display:block; font-size:11px; color:var(--muted);
    margin-bottom:5px; letter-spacing:.06em; text-transform:uppercase;
  }
  input[type="text"], input[type="password"]{
    width:100%; background:var(--bg); border:1px solid var(--line); color:var(--text);
    font-family:var(--mono); font-size:13px; padding:9px 10px; margin-bottom:15px;
  }
  input[type="text"]:focus, input[type="password"]:focus{
    outline:none; border-color:var(--accent);
  }
  label.remember{
    display:flex; align-items:center; gap:8px; cursor:pointer;
    font-size:12px; color:var(--muted); margin-bottom:18px; user-select:none;
  }
  label.remember input{accent-color:var(--accent); width:14px; height:14px;}
  button{
    width:100%; background:var(--accent-dim); border:1px solid var(--accent);
    color:var(--text); font-family:var(--mono); font-size:13px; font-weight:600;
    padding:10px; cursor:pointer; letter-spacing:.04em;
  }
  button:hover{background:var(--accent);}
  .error{
    color:var(--down); font-size:12px; margin-bottom:14px; line-height:1.4;
  }
  code{color:var(--accent); background:var(--bg); padding:1px 5px; border:1px solid var(--line);}
"""

LOGIN_PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>f-hserver // sign in</title>
<style>""" + PAGE_STYLE + """</style>
</head>
<body>
  <form class="box" method="POST" action="/login">
    <div class="eyebrow">homelab // auth</div>
    <h1>f-hserver</h1>
    {% if error %}<div class="error">{{ error }}</div>{% endif %}
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <input type="hidden" name="next" value="{{ next }}">
    <label class="field" for="username">username</label>
    <input id="username" type="text" name="username" required autofocus autocomplete="username">
    <label class="field" for="password">password</label>
    <input id="password" type="password" name="password" required autocomplete="current-password">
    <label class="remember">
      <input type="checkbox" name="remember" value="1" checked>
      remember me (7 days)
    </label>
    <button type="submit">sign in</button>
  </form>
</body>
</html>
"""

SETUP_PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>f-hserver // setup</title>
<style>""" + PAGE_STYLE + """</style>
</head>
<body>
  <form class="box" method="POST" action="/setup">
    <div class="eyebrow">homelab // first run</div>
    <h1>create admin account</h1>
    <p class="hint">
      run <code>docker compose logs auth-service</code> on the server to get the one-time setup token.
    </p>
    {% if error %}<div class="error">{{ error }}</div>{% endif %}
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <label class="field" for="token">setup token</label>
    <input id="token" type="password" name="token" required autofocus autocomplete="off">
    <label class="field" for="username">username</label>
    <input id="username" type="text" name="username" required autocomplete="username">
    <label class="field" for="password">password</label>
    <input id="password" type="password" name="password" required minlength="8" autocomplete="new-password">
    <label class="field" for="confirm">confirm password</label>
    <input id="confirm" type="password" name="confirm" required minlength="8" autocomplete="new-password">
    <button type="submit">create account</button>
  </form>
</body>
</html>
"""


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if _is_configured():
        return redirect("/login")

    csrf_token = _ensure_csrf_token()
    error = None
    status = 200

    if request.method == "POST":
        ip = _client_ip()
        if not _valid_csrf():
            error = "invalid session state — please reload and try again"
            status = 403
        elif _rate_limited(ip):
            error = "too many attempts — try again later"
            status = 429
        else:
            token = request.form.get("token", "").strip()
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            confirm = request.form.get("confirm", "")

            if not _setup_token or not hmac.compare_digest(token, _setup_token):
                _record_failed_attempt(ip)
                error = "invalid setup token"
                status = 403
            elif not username or not password:
                error = "username and password are required"
                status = 400
            elif len(password) < 8:
                error = "password must be at least 8 characters"
                status = 400
            elif password != confirm:
                error = "passwords don't match"
                status = 400
            else:
                with _data_lock:
                    if _is_configured():
                        return redirect("/login")
                    _save_admin(username, generate_password_hash(password))
                _clear_attempts(ip)
                session_token = _create_session(username, REMEMBER_SESSION_TTL)
                resp = make_response(redirect("/"))
                _set_session_cookie(resp, session_token, remember=True)
                _set_csrf_cookie(resp, secrets.token_urlsafe(24))
                return resp

    resp = make_response(render_template_string(SETUP_PAGE, error=error, csrf_token=csrf_token), status)
    _set_csrf_cookie(resp, csrf_token)
    return resp


@app.route("/login", methods=["GET", "POST"])
def login():
    admin = _load_admin()
    if admin is None:
        return redirect("/setup")

    next_url = _safe_next_url(request.values.get("next", "/"))

    # Already signed in? Go straight to the dashboard.
    if request.method == "GET" and _verify_session(request.cookies.get(COOKIE_NAME, "")):
        return redirect(next_url)

    csrf_token = _ensure_csrf_token()
    error = None
    status = 200

    if request.method == "POST":
        ip = _client_ip()
        if not _valid_csrf():
            error = "invalid session state — please reload and try again"
            status = 403
        elif _rate_limited(ip):
            error = "too many attempts — try again later"
            status = 429
        else:
            u = request.form.get("username", "")
            p = request.form.get("password", "")
            remember = request.form.get("remember") == "1"

            # Always run password hash check to avoid timing-based username enumeration.
            user_ok = hmac.compare_digest(u, admin["username"])
            pw_hash = admin["password_hash"] if user_ok else _DUMMY_HASH
            pw_ok = check_password_hash(pw_hash, p)

            if user_ok and pw_ok:
                _clear_attempts(ip)
                ttl = REMEMBER_SESSION_TTL if remember else SHORT_SESSION_TTL
                session_token = _create_session(admin["username"], ttl)
                resp = make_response(redirect(next_url))
                _set_session_cookie(resp, session_token, remember=remember)
                _set_csrf_cookie(resp, secrets.token_urlsafe(24))
                return resp

            _record_failed_attempt(ip)
            error = "invalid username or password"
            status = 401

    resp = make_response(
        render_template_string(LOGIN_PAGE, error=error, next=next_url, csrf_token=csrf_token),
        status,
    )
    _set_csrf_cookie(resp, csrf_token)
    return resp


@app.route("/verify")
def verify():
    if not _is_configured():
        return "", 401
    token = request.cookies.get(COOKIE_NAME, "")
    if _verify_session(token):
        return "", 200
    return "", 401


@app.route("/logout", methods=["POST"])
def logout():
    if not _valid_csrf():
        return jsonify({"error": "invalid csrf token"}), 403
    _revoke_session(request.cookies.get(COOKIE_NAME, ""))
    if "application/json" in request.headers.get("Accept", ""):
        resp = make_response(jsonify({"ok": True}))
    else:
        resp = make_response(redirect("/login"))
    resp.delete_cookie(COOKIE_NAME, path="/")
    resp.delete_cookie(CSRF_COOKIE_NAME, path="/")
    return resp


@app.route("/health")
def health():
    return {"ok": True}


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
