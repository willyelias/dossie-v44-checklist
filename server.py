#!/usr/bin/env python3
"""
Servidor local com banco de dados relacional SQLite (estudos.db) e espelhamento JSON
para o Dossiê Operacional (ABDI + TJPB + TJRN) — Hardened (Cloudflare Security Standard).
"""
import hmac
import http.server
import json
import os
import posixpath
import re
import secrets
import sqlite3
from datetime import datetime
from urllib.parse import unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_local_env():
    env_path = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_local_env()

try:
    _env_port = int(os.environ.get("DOSSIE_PORT", "8080"))
    PORT = _env_port if 1024 <= _env_port <= 65535 else 8080
except ValueError:
    PORT = 8080

DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "estudos.db")
JSON_PATH = os.path.join(DATA_DIR, "progress_db.json")

MAX_BODY_BYTES = 512 * 1024  # 512 KB limit against DoS
ALLOWED_COLLECTIONS = ("anexoA", "admin", "sprints", "nucleos", "grades")
ALLOWED_STATIC_PATHS = {"/", "/index.html", "/data/progress_db.json"}
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
ITEM_ID_RE = re.compile(r"^[a-z]{2,4}-\d{1,3}$")
SAFE_NUMERIC_RE = re.compile(r"^\d{0,4}$")

# Token efêmero por execução ou via variável de ambiente DOSSIE_LOCAL_TOKEN
LOCAL_CSRF_TOKEN = os.environ.get("DOSSIE_LOCAL_TOKEN") or secrets.token_urlsafe(32)

os.makedirs(DATA_DIR, exist_ok=True)


def init_db():
    with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS state_snapshots (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER,
                updated_at TEXT,
                payload_json TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS checklist_items (
                item_id TEXT PRIMARY KEY,
                collection TEXT NOT NULL,
                title TEXT,
                date_str TEXT,
                done INTEGER DEFAULT 0,
                acertos TEXT,
                target_q INTEGER,
                notes TEXT,
                updated_at TEXT
            )
        """)
        conn.commit()


def validate_and_sanitize_state(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Payload must be a JSON object.")
    version = data.get("version")
    if type(version) is not int or not (1 <= version <= 100):
        raise ValueError("Invalid version number.")

    for col in ALLOWED_COLLECTIONS:
        items = data.get(col, [])
        if not isinstance(items, list) or len(items) > 200:
            raise ValueError(f"Invalid collection structure: {col}")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Collection item must be an object.")
            item_id = str(item.get("id", ""))
            if not ITEM_ID_RE.match(item_id):
                raise ValueError("Invalid item ID format.")
            item["done"] = bool(item.get("done", False))
            if "notes" in item:
                item["notes"] = str(item.get("notes", ""))[:500]
            if "targetQ" in item:
                raw_tq = item.get("targetQ", 0)
                if isinstance(raw_tq, bool):
                    raise ValueError("Invalid targetQ value.")
                try:
                    tq = int(raw_tq or 0)
                except (ValueError, TypeError):
                    raise ValueError("Invalid targetQ value.")
                if not (0 <= tq <= 1000):
                    raise ValueError("targetQ out of range.")
                item["targetQ"] = tq
            if col == "anexoA" and "acertos" in item:
                ac = str(item.get("acertos", "")).strip()
                item["acertos"] = ac if SAFE_NUMERIC_RE.match(ac) else ""
            if col == "sprints" and "qDone" in item:
                qd = str(item.get("qDone", "")).strip()
                item["qDone"] = qd if SAFE_NUMERIC_RE.match(qd) else ""
    return data


def save_state_to_sqlite(data: dict):
    data = validate_and_sanitize_state(data)
    now = datetime.now().isoformat()
    with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO state_snapshots (id, version, updated_at, payload_json)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                version = excluded.version,
                updated_at = excluded.updated_at,
                payload_json = excluded.payload_json
        """, (data.get("version", 46), now, json.dumps(data, ensure_ascii=False)))

        for col in ALLOWED_COLLECTIONS:
            for item in data.get(col, []):
                cur.execute("""
                    INSERT INTO checklist_items (item_id, collection, title, date_str, done, acertos, target_q, notes, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_id) DO UPDATE SET
                        done = excluded.done,
                        acertos = excluded.acertos,
                        notes = excluded.notes,
                        updated_at = excluded.updated_at
                """, (
                    item.get("id"),
                    col,
                    str(item.get("title", ""))[:300],
                    str(item.get("date") or item.get("period") or item.get("dia") or "")[:60],
                    1 if item.get("done") else 0,
                    str(item.get("acertos", item.get("qDone", "")))[:10],
                    int(item.get("targetQ", 0) or 0),
                    str(item.get("notes", ""))[:500],
                    now
                ))
        conn.commit()

    tmp_json_path = JSON_PATH + ".tmp"
    with open(tmp_json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_json_path, JSON_PATH)


def load_state_from_sqlite():
    with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
        cur = conn.cursor()
        cur.execute("SELECT payload_json FROM state_snapshots WHERE id = 1")
        row = cur.fetchone()
    if row and row[0]:
        return json.loads(row[0])
    if os.path.exists(JSON_PATH):
        with open(JSON_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


class ChecklistRequestHandler(http.server.SimpleHTTPRequestHandler):
    server_version = "DossieHardenedHTTP/1.0"
    sys_version = ""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; connect-src 'self' https://api.github.com https://ntfy.sh; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self';"
        )
        super().end_headers()

    def _send_json(self, status_code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _is_valid_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in ALLOWED_HOSTS

    def _normalized_path(self) -> str:
        raw_path = unquote(urlparse(self.path).path)
        if "\x00" in raw_path or "\\" in raw_path:
            return ""
        norm = posixpath.normpath(raw_path)
        return "/" if raw_path == "/" else norm

    def _verify_same_origin(self) -> bool:
        if not self._is_valid_host():
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in ALLOWED_ORIGINS:
            return False
        sec_site = self.headers.get("Sec-Fetch-Site")
        if sec_site and sec_site not in ("same-origin", "none"):
            return False
        return True

    def _verify_same_origin_and_csrf(self) -> bool:
        if not self._verify_same_origin():
            return False
        client_token = self.headers.get("X-CSRF-Token", "")
        if not client_token or not hmac.compare_digest(client_token, LOCAL_CSRF_TOKEN):
            return False
        return True

    def do_HEAD(self):
        if not self._is_valid_host():
            self._send_json(403, {"error": "Invalid Host header."})
            return
        parsed_path = self._normalized_path()
        if parsed_path not in ALLOWED_STATIC_PATHS:
            self._send_json(403, {"error": "Forbidden route."})
            return
        super().do_HEAD()

    def do_GET(self):
        if not self._is_valid_host():
            self._send_json(403, {"error": "Invalid Host header."})
            return
        parsed_path = self._normalized_path()
        if parsed_path == "/api/state":
            if not self._verify_same_origin():
                self._send_json(403, {"error": "Cross-Origin access denied."})
                return
            try:
                data = load_state_from_sqlite() or {}
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-CSRF-Token", LOCAL_CSRF_TOKEN)
                self.end_headers()
                self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            except Exception:
                self._send_json(500, {"error": "Internal database read error."})
            return

        if parsed_path not in ALLOWED_STATIC_PATHS:
            self._send_json(403, {"error": "Forbidden route."})
            return

        super().do_GET()

    def do_POST(self):
        if not self._is_valid_host():
            self._send_json(403, {"error": "Invalid Host header."})
            return
        parsed_path = self._normalized_path()
        if parsed_path != "/api/state":
            self._send_json(404, {"error": "Not found."})
            return

        if not self._verify_same_origin_and_csrf():
            self._send_json(403, {"error": "CSRF or Cross-Origin validation failed."})
            return

        content_type = self.headers.get("Content-Type", "")
        if not content_type.startswith("application/json"):
            self._send_json(415, {"error": "Unsupported Media Type."})
            return

        try:
            length = int(self.headers.get("Content-Length", -1))
        except ValueError:
            length = -1

        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "Payload size invalid or exceeds limit."})
            return

        try:
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw)
            save_state_to_sqlite(data)
            self._send_json(200, {"status": "ok"})
        except ValueError as ve:
            self._send_json(400, {"error": str(ve)})
        except Exception:
            self._send_json(500, {"error": "Internal server error."})


if __name__ == "__main__":
    init_db()
    print("============================================================")
    print(" Dossiê Server + SQLite Ativo (Hardened Mode)")
    print(f" Acesse no navegador: http://127.0.0.1:{PORT}")
    print("============================================================")
    with http.server.ThreadingHTTPServer(("127.0.0.1", PORT), ChecklistRequestHandler) as httpd:
        httpd.serve_forever()
