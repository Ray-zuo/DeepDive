#!/usr/bin/env python3
"""DeepDive Download Portal & Analytics Server (Python 3 stdlib + SQLite).

Zero third-party dependencies required on the Linux host.
Features:
- Serves index.html, static assets, and tracked DeepDive.exe downloads (with HTTP Range resume).
- Records page visits, frontend events, and file downloads in a local SQLite database.
- Serves a password-protected /admin analytics dashboard (password via DEEPDIVE_ADMIN_PASSWORD).
"""

import csv
import hashlib
import hmac
import io
import json
import mimetypes
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DEEPDIVE_DATA_DIR", str(BASE_DIR / "data")))
DOWNLOAD_DIR = Path(os.environ.get("DEEPDIVE_DOWNLOAD_DIR", str(BASE_DIR / "downloads")))
DB_PATH = DATA_DIR / "analytics.db"
HOST = os.environ.get("DEEPDIVE_HOST", "127.0.0.1")
PORT = int(os.environ.get("DEEPDIVE_PORT", "8790"))
APP_VERSION = os.environ.get("DEEPDIVE_VERSION", "v0.2.0")
FALLBACK_DOWNLOAD_URL = os.environ.get(
    "DEEPDIVE_FALLBACK_URL",
    "https://github.com/Ray-zuo/DeepDive/releases/latest/download/DeepDive.exe",
)
ADMIN_PASSWORD = os.environ.get("DEEPDIVE_ADMIN_PASSWORD", "")
COOKIE_SECRET = os.environ.get("DEEPDIVE_COOKIE_SECRET") or secrets.token_hex(32)
IP_SALT = os.environ.get("DEEPDIVE_IP_SALT") or "deepdive-site-v1"
CST = timezone(timedelta(hours=8))

_DB_LOCK = threading.Lock()


def _init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS visits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    day TEXT NOT NULL,
                    ip_hash TEXT NOT NULL,
                    ip_masked TEXT NOT NULL,
                    path TEXT NOT NULL,
                    referer TEXT NOT NULL,
                    ua TEXT NOT NULL,
                    os_name TEXT NOT NULL,
                    is_bot INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    day TEXT NOT NULL,
                    ip_hash TEXT NOT NULL,
                    ip_masked TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    referer TEXT NOT NULL,
                    ua TEXT NOT NULL,
                    os_name TEXT NOT NULL,
                    bytes_sent INTEGER NOT NULL DEFAULT 0,
                    status INTEGER NOT NULL DEFAULT 200
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    day TEXT NOT NULL,
                    ip_hash TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_visits_day ON visits(day)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_downloads_day ON downloads(day)")
            conn.commit()
        finally:
            conn.close()


def _client_ip(headers, fallback: str) -> str:
    for key in ("CF-Connecting-IP", "X-Real-IP", "X-Forwarded-For"):
        val = headers.get(key)
        if val:
            return val.split(",")[0].strip()
    return fallback


def _mask_ip(ip: str) -> str:
    if ":" in ip:
        parts = ip.split(":")
        return ":".join(parts[:3]) + ":*"
    parts = ip.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.*.*"
    return "unknown"


def _hash_ip(ip: str) -> str:
    return hashlib.sha256(f"{IP_SALT}:{ip}".encode("utf-8")).hexdigest()[:16]


def _detect_os(ua: str) -> str:
    low = ua.lower()
    if any(b in low for b in ("bot", "spider", "crawler", "curl/", "wget/", "python-urllib", "headless")):
        return "Bot/CLI"
    if "windows nt 10" in low or "windows nt 11" in low or "win64" in low or "windows" in low:
        return "Windows"
    if "iphone" in low or "ipad" in low:
        return "iOS"
    if "android" in low:
        return "Android"
    if "mac os x" in low or "macintosh" in low:
        return "macOS"
    if "linux" in low:
        return "Linux"
    return "Other"


def _is_bot(ua: str) -> int:
    low = ua.lower()
    return 1 if any(b in low for b in ("bot", "spider", "crawler", "slurp", "bingpreview", "uptime")) else 0


def _today_str(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=CST)
    return dt.strftime("%Y-%m-%d")


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=CST).strftime("%Y-%m-%d %H:%M:%S")


def _record_visit(ip: str, path: str, referer: str, ua: str) -> None:
    now = time.time()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                "INSERT INTO visits (ts, day, ip_hash, ip_masked, path, referer, ua, os_name, is_bot) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now,
                    _today_str(now),
                    _hash_ip(ip),
                    _mask_ip(ip),
                    path[:120],
                    (referer or "direct")[:240],
                    ua[:240],
                    _detect_os(ua),
                    _is_bot(ua),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def _record_download(ip: str, filename: str, referer: str, ua: str, bytes_sent: int, status: int) -> None:
    now = time.time()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                "INSERT INTO downloads (ts, day, ip_hash, ip_masked, filename, referer, ua, os_name, bytes_sent, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now,
                    _today_str(now),
                    _hash_ip(ip),
                    _mask_ip(ip),
                    filename[:120],
                    (referer or "direct")[:240],
                    ua[:240],
                    _detect_os(ua),
                    int(bytes_sent),
                    int(status),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def _record_event(ip: str, kind: str, detail: str = "") -> None:
    now = time.time()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                "INSERT INTO events (ts, day, ip_hash, kind, detail) VALUES (?, ?, ?, ?, ?)",
                (now, _today_str(now), _hash_ip(ip), kind[:64], detail[:200]),
            )
            conn.commit()
        finally:
            conn.close()


def _exe_info() -> Tuple[Optional[Path], int]:
    exe = DOWNLOAD_DIR / "DeepDive.exe"
    if exe.is_file():
        return exe, exe.stat().st_size
    return None, 0


def _public_stats() -> dict:
    exe, size = _exe_info()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            visits = conn.execute("SELECT COUNT(*) FROM visits WHERE is_bot = 0").fetchone()[0]
            downloads = conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
        finally:
            conn.close()
    return {
        "version": APP_VERSION,
        "file_ready": exe is not None,
        "size_bytes": size,
        "size_mb": round(size / (1024 * 1024), 1) if size else 143.0,
        "total_visits": int(visits),
        "total_downloads": int(downloads),
    }


def _admin_stats() -> dict:
    today = _today_str()
    days = [
        (datetime.now(tz=CST) - timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(13, -1, -1)
    ]
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            total_pv = conn.execute("SELECT COUNT(*) FROM visits WHERE is_bot = 0").fetchone()[0]
            total_uv = conn.execute("SELECT COUNT(DISTINCT ip_hash) FROM visits WHERE is_bot = 0").fetchone()[0]
            today_pv = conn.execute("SELECT COUNT(*) FROM visits WHERE day = ? AND is_bot = 0", (today,)).fetchone()[0]
            today_uv = conn.execute("SELECT COUNT(DISTINCT ip_hash) FROM visits WHERE day = ? AND is_bot = 0", (today,)).fetchone()[0]
            bot_pv = conn.execute("SELECT COUNT(*) FROM visits WHERE is_bot = 1").fetchone()[0]

            total_dl = conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
            unique_dl = conn.execute("SELECT COUNT(DISTINCT ip_hash) FROM downloads").fetchone()[0]
            today_dl = conn.execute("SELECT COUNT(*) FROM downloads WHERE day = ?", (today,)).fetchone()[0]
            total_bytes = conn.execute("SELECT COALESCE(SUM(bytes_sent), 0) FROM downloads").fetchone()[0]

            v_by_day = dict(
                conn.execute(
                    "SELECT day, COUNT(*) FROM visits WHERE is_bot = 0 AND day >= ? GROUP BY day",
                    (days[0],),
                ).fetchall()
            )
            uv_by_day = dict(
                conn.execute(
                    "SELECT day, COUNT(DISTINCT ip_hash) FROM visits WHERE is_bot = 0 AND day >= ? GROUP BY day",
                    (days[0],),
                ).fetchall()
            )
            d_by_day = dict(
                conn.execute(
                    "SELECT day, COUNT(*) FROM downloads WHERE day >= ? GROUP BY day",
                    (days[0],),
                ).fetchall()
            )

            top_refs = [
                {"referer": r[0], "count": r[1]}
                for r in conn.execute(
                    "SELECT referer, COUNT(*) c FROM visits WHERE is_bot = 0 GROUP BY referer ORDER BY c DESC LIMIT 10"
                ).fetchall()
            ]
            os_dist = [
                {"os": r[0], "count": r[1]}
                for r in conn.execute(
                    "SELECT os_name, COUNT(*) c FROM visits WHERE is_bot = 0 GROUP BY os_name ORDER BY c DESC LIMIT 8"
                ).fetchall()
            ]
            event_counts = [
                {"kind": r[0], "count": r[1]}
                for r in conn.execute(
                    "SELECT kind, COUNT(*) c FROM events GROUP BY kind ORDER BY c DESC LIMIT 10"
                ).fetchall()
            ]
            recent_dl = [
                {
                    "id": r["id"],
                    "time": _fmt_ts(r["ts"]),
                    "ip": r["ip_masked"],
                    "filename": r["filename"],
                    "os": r["os_name"],
                    "referer": r["referer"],
                    "mb": round((r["bytes_sent"] or 0) / (1024 * 1024), 1),
                    "status": r["status"],
                }
                for r in conn.execute(
                    "SELECT * FROM downloads ORDER BY id DESC LIMIT 30"
                ).fetchall()
            ]
            recent_visits = [
                {
                    "id": r["id"],
                    "time": _fmt_ts(r["ts"]),
                    "ip": r["ip_masked"],
                    "path": r["path"],
                    "os": r["os_name"],
                    "referer": r["referer"],
                    "ua": r["ua"][:90],
                }
                for r in conn.execute(
                    "SELECT * FROM visits WHERE is_bot = 0 ORDER BY id DESC LIMIT 30"
                ).fetchall()
            ]
        finally:
            conn.close()

    exe, size = _exe_info()
    conv = round((total_dl / total_uv * 100.0), 1) if total_uv > 0 else 0.0
    return {
        "version": APP_VERSION,
        "server_time": _fmt_ts(time.time()),
        "exe_ready": exe is not None,
        "exe_mb": round(size / (1024 * 1024), 1) if size else 0.0,
        "summary": {
            "total_pv": total_pv,
            "total_uv": total_uv,
            "today_pv": today_pv,
            "today_uv": today_uv,
            "bot_pv": bot_pv,
            "total_downloads": total_dl,
            "unique_downloads": unique_dl,
            "today_downloads": today_dl,
            "conversion_pct": conv,
            "bandwidth_gb": round(total_bytes / (1024 * 1024 * 1024), 2),
        },
        "daily": [
            {
                "day": d,
                "pv": int(v_by_day.get(d, 0)),
                "uv": int(uv_by_day.get(d, 0)),
                "downloads": int(d_by_day.get(d, 0)),
            }
            for d in days
        ],
        "top_referers": top_refs,
        "os_distribution": os_dist,
        "events": event_counts,
        "recent_downloads": recent_dl,
        "recent_visits": recent_visits,
    }


def _make_session_token() -> str:
    exp = int(time.time()) + 86400 * 7
    payload = f"admin:{exp}"
    sig = hmac.new(COOKIE_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{payload}:{sig}"


def _verify_session_token(tok: str) -> bool:
    if not tok or not ADMIN_PASSWORD:
        return False
    parts = tok.split(":")
    if len(parts) != 3 or parts[0] != "admin":
        return False
    try:
        exp = int(parts[1])
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"admin:{exp}"
    expected = hmac.new(COOKIE_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(parts[2], expected)


class DeepDiveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        # Quiet structured log on stderr
        ts = _fmt_ts(time.time())
        print(f"[{ts}] {self.address_string()} {fmt % args}", flush=True)

    def _is_admin(self, parsed_query: Optional[Dict[str, List[str]]] = None) -> bool:
        if not ADMIN_PASSWORD:
            return False
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), ADMIN_PASSWORD):
            return True
        if parsed_query:
            q_tok = (parsed_query.get("token") or [""])[0]
            if q_tok and hmac.compare_digest(q_tok, ADMIN_PASSWORD):
                return True
        raw_cookie = self.headers.get("Cookie", "")
        if raw_cookie:
            jar = cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
                m = jar.get("dd_admin")
                if m is not None and _verify_session_token(m.value):
                    return True
            except Exception:
                pass
        return False

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        *,
        status: int = 200,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, obj: dict, *, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        hdrs = {"Cache-Control": "no-store"}
        if extra_headers:
            hdrs.update(extra_headers)
        self._send_bytes(raw, "application/json; charset=utf-8", status=status, extra_headers=hdrs)

    def _serve_file(self, path: Path, *, attachment_name: Optional[str] = None, track_download: bool = False) -> None:
        if not path.is_file():
            self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)
            return
        size = path.stat().st_size
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get("Range", "")
        is_range = False
        if rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            s_part, _, e_part = spec.partition("-")
            try:
                if s_part and e_part:
                    start, end = int(s_part), min(size - 1, int(e_part))
                elif s_part:
                    start = int(s_part)
                elif e_part:
                    start = max(0, size - int(e_part))
                if 0 <= start <= end < size:
                    status = 206
                    is_range = True
            except ValueError:
                start, end = 0, size - 1

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if is_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if attachment_name:
            self.send_header("Content-Disposition", f'attachment; filename="{attachment_name}"')
            self.send_header("Cache-Control", "public, max-age=300")
        else:
            self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()

        sent = 0
        if self.command != "HEAD":
            try:
                with path.open("rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(262144, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)
                        rem -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        # Record download once per download start (start == 0 and GET)
        if track_download and self.command == "GET" and start == 0:
            ip = _client_ip(self.headers, self.client_address[0])
            _record_download(
                ip,
                attachment_name or path.name,
                self.headers.get("Referer", ""),
                self.headers.get("User-Agent", ""),
                sent or length,
                status,
            )

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path or "/"
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            if self.command == "GET":
                ip = _client_ip(self.headers, self.client_address[0])
                _record_visit(ip, path, self.headers.get("Referer", ""), self.headers.get("User-Agent", ""))
            self._serve_file(BASE_DIR / "index.html")
            return

        if path in ("/download/DeepDive.exe", "/downloads/DeepDive.exe"):
            exe, _ = _exe_info()
            if exe is not None:
                self._serve_file(exe, attachment_name="DeepDive.exe", track_download=True)
                return
            # Fallback to GitHub Release if local exe isn't placed yet
            if self.command == "GET":
                ip = _client_ip(self.headers, self.client_address[0])
                _record_download(
                    ip,
                    "DeepDive.exe (github-redirect)",
                    self.headers.get("Referer", ""),
                    self.headers.get("User-Agent", ""),
                    0,
                    302,
                )
            self._send_bytes(
                b"Redirecting to release...",
                "text/plain; charset=utf-8",
                status=302,
                extra_headers={"Location": FALLBACK_DOWNLOAD_URL},
            )
            return

        if path.startswith("/assets/"):
            rel = path[len("/assets/") :].strip("/")
            if ".." not in rel and "/" not in rel:
                self._serve_file(BASE_DIR / "assets" / rel)
                return

        if path == "/favicon.ico":
            self._serve_file(BASE_DIR / "assets" / "deepdive.ico")
            return

        if path == "/api/stats/public":
            self._send_json(_public_stats())
            return

        if path in ("/admin", "/admin/"):
            self._serve_file(BASE_DIR / "admin.html")
            return

        if path == "/api/admin/stats":
            if not self._is_admin(qs):
                self._send_json({"ok": False, "error": "unauthorized"}, status=401)
                return
            self._send_json({"ok": True, **_admin_stats()})
            return

        if path == "/api/admin/export.csv":
            if not self._is_admin(qs):
                self._send_json({"ok": False, "error": "unauthorized"}, status=401)
                return
            kind = (qs.get("type") or ["downloads"])[0]
            buf = io.StringIO()
            w = csv.writer(buf)
            with _DB_LOCK:
                conn = sqlite3.connect(DB_PATH)
                try:
                    if kind == "visits":
                        w.writerow(["id", "time_cst", "ip_masked", "path", "os", "referer", "ua"])
                        for r in conn.execute("SELECT id, ts, ip_masked, path, os_name, referer, ua FROM visits WHERE is_bot=0 ORDER BY id DESC LIMIT 5000"):
                            w.writerow([r[0], _fmt_ts(r[1]), r[2], r[3], r[4], r[5], r[6]])
                    else:
                        w.writerow(["id", "time_cst", "ip_masked", "filename", "os", "referer", "bytes_sent", "status"])
                        for r in conn.execute("SELECT id, ts, ip_masked, filename, os_name, referer, bytes_sent, status FROM downloads ORDER BY id DESC LIMIT 5000"):
                            w.writerow([r[0], _fmt_ts(r[1]), r[2], r[3], r[4], r[5], r[6], r[7]])
                finally:
                    conn.close()
            raw = ("\ufeff" + buf.getvalue()).encode("utf-8")
            self._send_bytes(
                raw,
                "text/csv; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="deepdive-{kind}.csv"'},
            )
            return

        if path == "/healthz":
            self._send_json({"ok": True, "version": APP_VERSION})
            return

        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path or "/"
        length = min(65536, int(self.headers.get("Content-Length") or "0"))
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            data = {}

        if path == "/api/event":
            kind = str(data.get("kind") or "").strip()
            detail = str(data.get("detail") or "").strip()
            if kind:
                ip = _client_ip(self.headers, self.client_address[0])
                _record_event(ip, kind, detail)
            self._send_json({"ok": True})
            return

        if path == "/api/admin/login":
            pwd = str(data.get("password") or "")
            if ADMIN_PASSWORD and hmac.compare_digest(pwd, ADMIN_PASSWORD):
                tok = _make_session_token()
                self._send_json(
                    {"ok": True},
                    extra_headers={
                        "Set-Cookie": f"dd_admin={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={86400 * 7}"
                    },
                )
            else:
                self._send_json({"ok": False, "error": "密码错误"}, status=401)
            return

        if path == "/api/admin/logout":
            self._send_json(
                {"ok": True},
                extra_headers={"Set-Cookie": "dd_admin=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"},
            )
            return

        self._send_json({"ok": False, "error": "not_found"}, status=404)


def main() -> None:
    _init_db()
    server = ThreadingHTTPServer((HOST, PORT), DeepDiveHandler)
    print(f"[DeepDive Site] listening on http://{HOST}:{PORT} (data={DB_PATH}, downloads={DOWNLOAD_DIR})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
