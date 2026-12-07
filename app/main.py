#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞牛 fnOS 应用更新管理器：标准库 HTTP 服务。"""
import base64
import hashlib
import http.client
import json
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("UPDATE_MANAGER_DATA", os.environ.get("TRIM_PKGVAR", os.path.join(APP_ROOT, "data")))
DB_PATH = os.path.join(DATA_DIR, "manager.db")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "downloads")
STORAGE_DIR = os.path.join(DATA_DIR, "storage")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
UI_DIR = os.path.join(APP_ROOT, "ui")
PORT = int(os.environ.get("UPDATE_MANAGER_PORT", "18080"))
APP_VERSION = "2.0.2"
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
WEBDAV_TIMEOUT = 8

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(STORAGE_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)
DB_LOCK = threading.RLock()
EXECUTOR = ThreadPoolExecutor(max_workers=3)
TASKS = {}
TASK_LOCK = threading.RLock()
SESSIONS = {}
SESSION_LOCK = threading.RLock()
REMEMBER_DAYS = 30


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


VERSION_STORAGE_COLUMNS = (
    ("storage_type", "TEXT DEFAULT 'link'"),
    ("storage_path", "TEXT DEFAULT ''"),
    ("storage_url", "TEXT DEFAULT ''"),
    ("uploaded_at", "TEXT DEFAULT ''"),
)


def migrate_versions_columns(conn):
    """幂等迁移：versions 增加 v2 存储字段。先 PRAGMA 判断，重复执行不报错。"""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(versions)")}
    for name, ddl in VERSION_STORAGE_COLUMNS:
        if name not in existing:
            conn.execute("ALTER TABLE versions ADD COLUMN " + name + " " + ddl)
    conn.commit()


def migrate_software_columns(conn):
    """幂等迁移：software 增加「远端同步源」字段。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(software)")}
    if "update_source" not in cols:
        conn.execute("ALTER TABLE software ADD COLUMN update_source TEXT DEFAULT ''")
    if "github_repo" not in cols:
        conn.execute("ALTER TABLE software ADD COLUMN github_repo TEXT DEFAULT ''")
    conn.commit()


def ensure_sync_columns():
    """服务启动时补齐 software 的同步源字段（幂等）。"""
    with DB_LOCK, db() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(software)")}
        if "update_source" not in cols:
            conn.execute("ALTER TABLE software ADD COLUMN update_source TEXT DEFAULT ''")
        if "github_repo" not in cols:
            conn.execute("ALTER TABLE software ADD COLUMN github_repo TEXT DEFAULT ''")
        conn.commit()


def init_db():
    setup_dir = os.path.dirname(DB_PATH)
    setup_user_file = os.path.join(setup_dir, ".admin_username")
    setup_pass_file = os.path.join(setup_dir, ".admin_password")
    setup_username = os.environ.get("UPDATE_MANAGER_ADMIN_USERNAME") or os.environ.get("TRIM_ADMIN_USERNAME") or os.environ.get("ADMIN_USERNAME")
    setup_password = os.environ.get("UPDATE_MANAGER_ADMIN_PASSWORD") or os.environ.get("TRIM_ADMIN_PASSWORD") or os.environ.get("ADMIN_PASSWORD")
    if not setup_username and os.path.isfile(setup_user_file):
        with open(setup_user_file, "r", encoding="utf-8") as handle:
            setup_username = handle.read().strip()
    if not setup_password and os.path.isfile(setup_pass_file):
        with open(setup_pass_file, "r", encoding="utf-8") as handle:
            setup_password = handle.read().rstrip("\n")
    with DB_LOCK, db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS software (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_key TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                current_version TEXT DEFAULT '0.0.0',
                channel TEXT DEFAULT 'stable',
                enabled INTEGER DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                software_id INTEGER NOT NULL REFERENCES software(id) ON DELETE CASCADE,
                version TEXT NOT NULL,
                release_notes TEXT DEFAULT '',
                direct_url TEXT DEFAULT '',
                cloud_url TEXT DEFAULT '',
                file_name TEXT DEFAULT '',
                file_size INTEGER DEFAULT 0,
                sha256 TEXT DEFAULT '',
                update_mode TEXT DEFAULT 'optional',
                min_version TEXT DEFAULT '',
                channel TEXT DEFAULT 'stable',
                requires_restart INTEGER DEFAULT 0,
                is_latest INTEGER DEFAULT 0,
                published_at TEXT NOT NULL,
                UNIQUE(software_id, version, channel)
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT NOT NULL,
                action TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS remember_tokens (
                token_hash TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                expires_at REAL NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL UNIQUE,
                size INTEGER DEFAULT 0,
                parts TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )
        migrate_versions_columns(conn)
        defaults = {
            "popup_on_start": "1",
            "default_update_mode": "optional",
            "default_channel": "stable",
            "popup_title": "发现新版本",
            "popup_message": "检测到 {name} 有新版本 {version}，是否立即更新？",
            "download_dir": DOWNLOAD_DIR,
            "webdav_enabled": "0",
            "webdav_url": "",
            "webdav_username": "",
            "webdav_password": "",
            "webdav_base_path": "",
            "webdav_public_base": "",
        }
        for key, value in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", (key, value))
        conn.commit()
    if setup_username and setup_password and not admin_exists():
        configure_admin(setup_username, setup_password)
        for setup_file in (setup_user_file, setup_pass_file):
            try:
                os.remove(setup_file)
            except FileNotFoundError:
                pass


def row_dict(row):
    return dict(row) if row else None


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 240000).hex()
    return salt, digest


def configure_admin(username, password):
    username = str(username or "").strip()
    password = str(password or "")
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,64}", username):
        raise ValueError("管理员用户名需为 3-64 位字母、数字或 . _ @ -")
    if len(password) < 8:
        raise ValueError("管理员密码至少需要 8 位")
    salt, password_hash = hash_password(password)
    with DB_LOCK, db() as conn:
        timestamp = now()
        conn.execute("INSERT INTO admin(id,username,password_hash,password_salt,created_at,updated_at) VALUES (1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET username=excluded.username,password_hash=excluded.password_hash,password_salt=excluded.password_salt,updated_at=excluded.updated_at", (username, password_hash, salt, timestamp, timestamp))
        conn.commit()


def admin_exists():
    with DB_LOCK, db() as conn:
        return bool(conn.execute("SELECT 1 FROM admin WHERE id=1").fetchone())


def verify_admin(username, password):
    with DB_LOCK, db() as conn:
        row = conn.execute("SELECT * FROM admin WHERE id=1 AND username=?", (str(username or "").strip(),)).fetchone()
    if not row:
        return False
    _, digest = hash_password(str(password or ""), row["password_salt"])
    return secrets.compare_digest(digest, row["password_hash"])


def get_cookie(name, headers):
    raw = headers.get("Cookie", "")
    for item in raw.split(";"):
        key, sep, value = item.strip().partition("=")
        if sep and key == name:
            return value
    return ""


def session_from_token(token):
    if not token:
        return None
    with SESSION_LOCK:
        session = SESSIONS.get(token)
    if session:
        return session
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with DB_LOCK, db() as conn:
        row = conn.execute("SELECT username, expires_at FROM remember_tokens WHERE token_hash=?", (token_hash,)).fetchone()
        if not row:
            return None
        if row["expires_at"] <= time.time():
            conn.execute("DELETE FROM remember_tokens WHERE token_hash=?", (token_hash,))
            conn.commit()
            return None
    return {"username": row["username"], "created_at": time.time(), "persistent": True}


def get_session(handler):
    return session_from_token(get_cookie("fnos_update_session", handler.headers))


def issue_session(username, remember):
    token = secrets.token_urlsafe(32)
    max_age = REMEMBER_DAYS * 86400 if remember else 86400
    session = {"username": username, "created_at": time.time(), "persistent": bool(remember)}
    with SESSION_LOCK:
        SESSIONS[token] = session
    if remember:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with DB_LOCK, db() as conn:
            conn.execute("INSERT INTO remember_tokens(token_hash,username,expires_at,created_at) VALUES (?,?,?,?)", (token_hash, username, time.time() + max_age, now()))
            conn.commit()
    return token, max_age


def revoke_session(token):
    with SESSION_LOCK:
        SESSIONS.pop(token, None)
    if token:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with DB_LOCK, db() as conn:
            conn.execute("DELETE FROM remember_tokens WHERE token_hash=?", (token_hash,))
            conn.commit()


def is_public_path(path):
    if path in ("/", "/index.html", "/logo.png", "/logo-128.png", "/favicon.ico", "/about.html",
                "/api/auth/status", "/api/auth/login", "/api/auth/setup", "/api/auth/logout", "/api/check-update"):
        return True
    # 静态资源（关于页、截图、样式脚本、入口图标）不含业务数据，直接放行
    return path.startswith("/static/") or path.startswith("/files/") or path.startswith("/images/")


def require_auth(handler):
    if is_public_path(urllib.parse.urlparse(handler.path).path):
        return True
    if get_session(handler):
        return True
    handler.send_json({"error": "请先登录管理员账户", "code": "AUTH_REQUIRED"}, 401)
    return False


def get_settings():
    with DB_LOCK, db() as conn:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM settings")}


def log(action, message, level="info"):
    with DB_LOCK, db() as conn:
        conn.execute("INSERT INTO logs(level,action,message,created_at) VALUES (?,?,?,?)", (level, action, message, now()))
        conn.commit()


def software_with_versions(software_id=None):
    with DB_LOCK, db() as conn:
        if software_id:
            s = conn.execute("SELECT * FROM software WHERE id=?", (software_id,)).fetchone()
            if not s:
                return None
            versions = conn.execute("SELECT * FROM versions WHERE software_id=? ORDER BY published_at DESC, id DESC", (software_id,)).fetchall()
            item = row_dict(s)
            item["versions"] = [row_dict(v) for v in versions]
            return item
        softwares = conn.execute("SELECT * FROM software ORDER BY name COLLATE NOCASE").fetchall()
        result = []
        for s in softwares:
            item = row_dict(s)
            item["versions"] = [row_dict(v) for v in conn.execute("SELECT * FROM versions WHERE software_id=? ORDER BY published_at DESC, id DESC", (s["id"],)).fetchall()]
            result.append(item)
        return result


def parse_json(handler, limit=2_000_000):
    length = int(handler.headers.get("Content-Length", "0"))
    if length > limit:
        raise ValueError("请求内容过大")
    raw = handler.rfile.read(length) if length else b"{}"
    return json.loads(raw.decode("utf-8"))


def version_key(value):
    parts = re.findall(r"\d+", str(value))
    return tuple(int(p) for p in parts[:6]) + (0,) * (6 - len(parts))


def is_newer(current, target):
    return version_key(target) > version_key(current)


def safe_filename(value):
    value = os.path.basename(value or "update-package.fpk")
    return re.sub(r"[^\w.\-一-龥 ]", "_", value)[:180] or "update-package.fpk"


# ---------------------------------------------------------------------------
# v2：本地 / WebDAV 存储、备份导出、AI 接入提示词
# ---------------------------------------------------------------------------
BACKSLASH = chr(92)
DQ = chr(34)
SQ = chr(39)
STORAGE_TYPES = ("link", "local", "webdav")
EXPORT_PARTS = ("software", "versions", "settings", "logs")
SECRET_SETTING_KEYS = ("webdav_password",)
TRUE_VALUES = ("1", "true", "on", "yes")
APP_KEY_RE = re.compile("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STORAGE_NAME_ALLOWED = set("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ._-+()[] ")
CONTENT_TYPES = {
    ".fpk": "application/octet-stream",
    ".apk": "application/vnd.android.package-archive",
    ".zip": "application/zip",
    ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".gz": "application/gzip",
    ".tgz": "application/gzip",
    ".tar": "application/x-tar",
    ".7z": "application/x-7z-compressed",
    ".exe": "application/vnd.microsoft.portable-executable",
    ".deb": "application/vnd.debian.binary-package",
}


def truthy(value):
    return str(value).strip().lower() in TRUE_VALUES


def safe_app_key(value):
    key = str(value or "").strip()
    if not key or not APP_KEY_RE.match(key) or ".." in key:
        raise ValueError("app_key 只能包含字母、数字、点、下划线和短横线（1-64 位）")
    return key


def safe_storage_name(value):
    name = os.path.basename(str(value or "").replace(BACKSLASH, "/")).strip()
    cleaned = "".join(ch if (ch in STORAGE_NAME_ALLOWED or "一" <= ch <= "龥") else "_" for ch in name)
    cleaned = cleaned.strip(". ")[:180]
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("文件名不合法")
    return cleaned


def content_type_for(name):
    suffix = os.path.splitext(str(name or ""))[1].lower()
    return CONTENT_TYPES.get(suffix) or mimetypes.guess_type(str(name or ""))[0] or "application/octet-stream"


def attachment_header(file_name):
    name = str(file_name or "download")
    fallback = "".join(ch if (" " <= ch <= "~" and ch not in DQ + ";") else "_" for ch in name) or "download"
    return "attachment; filename=" + DQ + fallback + DQ + "; filename*=UTF-8" + SQ + SQ + urllib.parse.quote(name, safe="")


def storage_dir_for(app_key):
    return os.path.join(STORAGE_DIR, app_key)


def storage_relative(app_key, file_name):
    return "storage/" + app_key + "/" + file_name


def storage_abs(relative_path):
    relative = str(relative_path or "").replace(BACKSLASH, "/").strip().lstrip("/")
    if relative.startswith("storage/"):
        relative = relative[len("storage/"):]
    root = os.path.realpath(STORAGE_DIR)
    candidate = os.path.realpath(os.path.join(root, relative))
    if candidate != root and not candidate.startswith(root + os.sep):
        raise ValueError("存储路径越界")
    return candidate


def public_files_url(app_key, file_name):
    return "/files/" + urllib.parse.quote(app_key, safe="") + "/" + urllib.parse.quote(file_name, safe="")


def absolute_url(base_url, url):
    value = str(url or "").strip()
    if not value:
        return ""
    if value.startswith("http://") or value.startswith("https://"):
        return value
    base = str(base_url or "").rstrip("/")
    if not base:
        return value
    if not value.startswith("/"):
        value = "/" + value
    return base + value


def masked_settings(settings, include_secrets=False):
    result = dict(settings or {})
    if not include_secrets:
        for key in SECRET_SETTING_KEYS:
            if result.get(key):
                result[key] = "***"
    return result


def storage_overview():
    files = 0
    total = 0
    root = os.path.realpath(STORAGE_DIR)
    if os.path.isdir(root):
        for base, _dirs, names in os.walk(root):
            for name in names:
                path = os.path.join(base, name)
                if os.path.isfile(path):
                    files += 1
                    total += os.path.getsize(path)
    settings = get_settings()
    with DB_LOCK, db() as conn:
        counts = {"link": 0, "local": 0, "webdav": 0}
        for row in conn.execute("SELECT storage_type AS t, COUNT(*) AS c FROM versions GROUP BY storage_type"):
            counts[str(row["t"] or "link")] = counts.get(str(row["t"] or "link"), 0) + row["c"]
        backup_count = conn.execute("SELECT COUNT(*) FROM backups").fetchone()[0]
    webdav_url = str(settings.get("webdav_url") or "")
    return {
        "local": {"dir": root, "files": files, "bytes": total},
        "webdav": {"enabled": truthy(settings.get("webdav_enabled", "0")), "url": webdav_url, "configured": bool(webdav_url and settings.get("webdav_username")), "base_path": str(settings.get("webdav_base_path") or ""), "public_base": str(settings.get("webdav_public_base") or "")},
        "versions_by_type": counts,
        "backups": {"dir": os.path.realpath(BACKUP_DIR), "count": backup_count},
    }


def normalize_webdav_url(url):
    value = str(url or "").strip()
    if not value:
        raise ValueError("WebDAV 地址不能为空")
    if not re.match("^https?://", value, re.I):
        value = "http://" + value
    parsed = urllib.parse.urlparse(value)
    if not parsed.netloc:
        raise ValueError("WebDAV 地址格式不正确，示例：https://dav.example.com/dav/")
    return parsed.scheme.lower() + "://" + parsed.netloc + parsed.path.rstrip("/") + "/"


def webdav_join(base, *segments):
    pieces = []
    for segment in segments:
        for part in str(segment or "").replace(BACKSLASH, "/").split("/"):
            if part and part != ".":
                pieces.append(urllib.parse.quote(part, safe=""))
    return base.rstrip("/") + "/" + "/".join(pieces) if pieces else base.rstrip("/") + "/"


def webdav_opener():
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))


def webdav_request(opener, method, url, username="", password="", data=None, headers=None, timeout=WEBDAV_TIMEOUT):
    request = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    request.add_header("User-Agent", "fnOS-Update-Manager/" + APP_VERSION)
    if username or password:
        token = base64.b64encode((str(username) + ":" + str(password)).encode("utf-8")).decode("ascii")
        request.add_header("Authorization", "Basic " + token)
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(getattr(response, "status", 200) or 200), response.read(2048)
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(2048)
        except Exception:
            body = b""
        return int(exc.code or 0), body


def webdav_test_connection(payload):
    payload = payload or {}
    url = normalize_webdav_url(payload.get("url"))
    username = str(payload.get("username") or "")
    password = str(payload.get("password") or "")
    base_path = str(payload.get("base_path") or "").strip("/")
    opener = webdav_opener()
    steps = []
    started_all = time.time()

    def record(step, method, target, data=None, headers=None, ok_status=(200, 201, 204, 207)):
        started = time.time()
        status = 0
        detail = ""
        body = b""
        try:
            status, body = webdav_request(opener, method, target, username, password, data, headers)
            ok = status in ok_status
            if not ok:
                detail = "HTTP " + str(status) + (" " + body[:200].decode("utf-8", "replace") if body else "")
        except Exception as exc:
            ok = False
            detail = type(exc).__name__ + ": " + str(exc)
        steps.append({"step": step, "ok": bool(ok), "status": int(status or 0), "ms": int(round((time.time() - started) * 1000)), "detail": (detail or "")[:400], "url": target})
        return bool(ok)

    ok_options = record("OPTIONS", "OPTIONS", url)
    propfind_body = '<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>'.encode("utf-8")
    ok_propfind = record("PROPFIND", "PROPFIND", url, propfind_body, {"Depth": "0", "Content-Type": "application/xml; charset=utf-8"})
    probe_name = "fnos-update-manager-test-" + str(int(time.time())) + ".txt"
    probe_target = webdav_join(url, base_path, probe_name)
    ok_put = record("PUT", "PUT", probe_target, b"fnos update manager webdav probe", {"Content-Type": "text/plain; charset=utf-8"})
    if ok_put:
        ok_delete = record("DELETE", "DELETE", probe_target)
    else:
        steps.append({"step": "DELETE", "ok": False, "status": 0, "ms": 0, "detail": "跳过：探针文件未上传成功", "url": probe_target})
        ok_delete = False
    first_failed = next((step for step in steps if not step["ok"]), None)
    if ok_options and ok_propfind and ok_put and ok_delete:
        message = "连接正常，目录可写入"
    elif first_failed:
        message = "失败于 " + str(first_failed.get("step")) + "： " + str(first_failed.get("detail") or "未知错误")
    else:
        message = "连接失败"
    return {
        "ok": bool(ok_options and ok_propfind and ok_put and ok_delete),
        "writable": bool(ok_put and ok_delete),
        "ms": int(round((time.time() - started_all) * 1000)),
        "url": url,
        "base_path": base_path,
        "steps": steps,
        "message": message,
    }


def webdav_put(settings, local_path, remote_path, timeout=120):
    base = normalize_webdav_url(settings.get("webdav_url"))
    target = webdav_join(base, str(settings.get("webdav_base_path") or ""), remote_path)
    parsed = urllib.parse.urlparse(target)
    size = os.path.getsize(local_path)
    connection_class = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    kwargs = {"timeout": timeout}
    if parsed.scheme == "https":
        kwargs["context"] = ssl._create_unverified_context()
    connection = connection_class(parsed.netloc, **kwargs)
    request_path = parsed.path + (("?" + parsed.query) if parsed.query else "")
    username = str(settings.get("webdav_username") or "")
    password = str(settings.get("webdav_password") or "")
    status = 0
    body = b""
    try:
        connection.putrequest("PUT", request_path)
        connection.putheader("Content-Length", str(size))
        connection.putheader("Content-Type", content_type_for(local_path))
        connection.putheader("User-Agent", "fnOS-Update-Manager/" + APP_VERSION)
        if username or password:
            token = base64.b64encode((username + ":" + password).encode("utf-8")).decode("ascii")
            connection.putheader("Authorization", "Basic " + token)
        connection.endheaders()
        with open(local_path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 256)
                if not chunk:
                    break
                connection.send(chunk)
        response = connection.getresponse()
        status = int(response.status)
        body = response.read(2048)
    finally:
        connection.close()
    if status not in (200, 201, 202, 204):
        raise ValueError("WebDAV 上传失败：HTTP " + str(status) + " " + body[:200].decode("utf-8", "replace"))
    return {"ok": True, "status": status, "url": target, "remote_path": remote_path, "size": size}


def webdav_public_url(settings, remote_path):
    public_base = str(settings.get("webdav_public_base") or "").strip()
    if not public_base:
        public_base = normalize_webdav_url(settings.get("webdav_url")).rstrip("/")
    pieces = [urllib.parse.quote(part, safe="") for part in str(remote_path).replace(BACKSLASH, "/").split("/") if part and part != "."]
    return public_base.rstrip("/") + "/" + "/".join(pieces)


def resolve_version_storage(software, body, base_url=""):
    storage_type = str(body.get("storage_type") or "link").strip().lower()
    if storage_type not in STORAGE_TYPES:
        raise ValueError("资源存储方式只能是 link、local 或 webdav")
    file_name = str(body.get("file_name") or "").strip()
    if file_name:
        file_name = safe_storage_name(file_name)
    file_size = int(body.get("file_size") or 0)
    sha256 = str(body.get("sha256") or "").strip()
    storage_path = str(body.get("storage_path") or "").strip()
    storage_url = str(body.get("storage_url") or "").strip()
    direct_url = str(body.get("direct_url") or "").strip()
    uploaded_at = ""
    if storage_type == "local":
        if not storage_path and file_name:
            storage_path = storage_relative(software["app_key"], file_name)
        if storage_path:
            local_path = storage_abs(storage_path)
            if os.path.isfile(local_path):
                if not file_name:
                    file_name = os.path.basename(local_path)
                file_size = os.path.getsize(local_path)
                uploaded_at = str(body.get("uploaded_at") or now())
            if not storage_url and file_name:
                storage_url = public_files_url(software["app_key"], file_name)
        if not direct_url:
            direct_url = absolute_url(base_url, storage_url)
    elif storage_type == "webdav":
        settings = get_settings()
        if not truthy(settings.get("webdav_enabled", "0")):
            raise ValueError("WebDAV 存储未启用：请先在「更新策略 → WebDAV 存储」中开启并保存")
        if not str(settings.get("webdav_url") or "").strip():
            raise ValueError("WebDAV 存储未配置：请先填写 WebDAV 地址并保存")
        if not file_name:
            raise ValueError("WebDAV 存储需要提供文件名（file_name）")
        if not storage_path:
            raise ValueError("WebDAV 存储需要先上传文件，并把 /api/upload 返回的 storage_path 传进来")
        local_path = storage_abs(storage_path)
        if not os.path.isfile(local_path):
            raise ValueError("找不到待上传的本地文件：" + storage_path + "，请先通过上传接口把资源传入本地存储")
        remote_path = software["app_key"] + "/" + str(body.get("version") or "").strip() + "_" + file_name
        uploaded = webdav_put(settings, local_path, remote_path)
        storage_path = remote_path
        storage_url = webdav_public_url(settings, remote_path)
        uploaded_at = now()
        if not file_size:
            file_size = uploaded["size"]
        if not direct_url:
            direct_url = absolute_url(base_url, storage_url)
    else:
        storage_path = ""
        storage_url = ""
    return {
        "storage_type": storage_type,
        "storage_path": storage_path,
        "storage_url": storage_url,
        "direct_url": direct_url,
        "file_name": file_name,
        "file_size": file_size,
        "sha256": sha256,
        "uploaded_at": uploaded_at,
    }


def handle_upload(handler, query):
    app_key = safe_app_key(query.get("app_key", [""])[0])
    raw_name = query.get("filename", [""])[0] or handler.headers.get("X-File-Name", "")
    file_name = safe_storage_name(raw_name)
    directory = storage_dir_for(app_key)
    os.makedirs(directory, exist_ok=True)
    relative = storage_relative(app_key, file_name)
    final_path = os.path.join(directory, file_name)
    temp_path = final_path + ".part"
    length_header = (handler.headers.get("Content-Length") or "").strip()
    remaining = int(length_header) if length_header.isdigit() else None
    if remaining is not None and remaining > MAX_UPLOAD_BYTES:
        raise ValueError("单个文件不能超过 2GB")
    digest = hashlib.sha256()
    written = 0
    try:
        with open(temp_path, "wb") as output:
            while True:
                if remaining is not None and remaining <= 0:
                    break
                size = min(1024 * 512, remaining) if remaining is not None else 1024 * 512
                chunk = handler.rfile.read(size)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise ValueError("单个文件不能超过 2GB")
                digest.update(chunk)
                output.write(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
        if remaining:
            raise ValueError("上传数据不完整，请重试")
        os.replace(temp_path, final_path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise
    result = {
        "ok": True,
        "app_key": app_key,
        "file_name": file_name,
        "file_size": written,
        "sha256": digest.hexdigest(),
        "storage_path": relative,
        "storage_url": public_files_url(app_key, file_name),
        "content_type": content_type_for(file_name),
        "uploaded_at": now(),
    }
    log("upload_file", "上传文件：" + relative + "（" + str(written) + " 字节）")
    return result


def build_export(parts, include_files=False, include_secrets=False):
    selected = [part for part in parts if part in EXPORT_PARTS]
    payload = {"meta": {"version": APP_VERSION, "exported_at": now(), "parts": selected, "include_files": bool(include_files)}}
    settings = get_settings()
    with DB_LOCK, db() as conn:
        if "software" in selected:
            payload["software"] = [row_dict(row) for row in conn.execute("SELECT * FROM software ORDER BY id")]
        if "versions" in selected:
            payload["versions"] = [row_dict(row) for row in conn.execute("SELECT * FROM versions ORDER BY id")]
        if "logs" in selected:
            payload["logs"] = [row_dict(row) for row in conn.execute("SELECT * FROM logs ORDER BY id")]
    if "settings" in selected:
        payload["settings"] = masked_settings(settings, include_secrets)
    return payload


def backup_filename(fmt):
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-backup." + fmt


def write_backup_export(payload, fmt, include_files):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    filename = backup_filename(fmt)
    path = os.path.join(BACKUP_DIR, filename)
    if fmt == "zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("manifest.json", json.dumps(payload.get("meta", {}), ensure_ascii=False, indent=2))
            for part in EXPORT_PARTS:
                if part in payload:
                    bundle.writestr("data/" + part + ".json", json.dumps(payload[part], ensure_ascii=False, indent=2))
            if include_files:
                root = os.path.realpath(STORAGE_DIR)
                for base, _dirs, names in os.walk(root):
                    for name in names:
                        full = os.path.join(base, name)
                        if not os.path.realpath(full).startswith(root + os.sep):
                            continue
                        bundle.write(full, "files/storage/" + os.path.relpath(full, root).replace(os.sep, "/"))
    else:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    size = os.path.getsize(path)
    with DB_LOCK, db() as conn:
        conn.execute("INSERT INTO backups(filename,size,parts,created_at) VALUES (?,?,?,?) ON CONFLICT(filename) DO UPDATE SET size=excluded.size, parts=excluded.parts, created_at=excluded.created_at", (filename, size, ",".join(payload.get("meta", {}).get("parts", [])), now()))
        conn.commit()
    log("backup_export", "导出备份：" + filename)
    return filename, path, size


def list_backups():
    with DB_LOCK, db() as conn:
        rows = [row_dict(row) for row in conn.execute("SELECT * FROM backups ORDER BY id DESC")]
    root = os.path.realpath(BACKUP_DIR)
    for row in rows:
        target = os.path.join(root, row["filename"])
        row["exists"] = os.path.isfile(target)
        if row["exists"]:
            row["size"] = os.path.getsize(target)
        row["download_url"] = "/api/backups/" + urllib.parse.quote(row["filename"], safe="")
    return rows


def import_backup(payload, mode):
    if not isinstance(payload, dict):
        raise ValueError("备份内容格式不正确，需要 JSON 对象")
    mode = str(mode or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        raise ValueError("mode 只能是 merge 或 replace")
    softwares = payload.get("software") or []
    versions = payload.get("versions") or []
    settings = payload.get("settings") or {}
    logs = payload.get("logs") or []
    if not isinstance(softwares, list) or not isinstance(versions, list):
        raise ValueError("备份中的 software / versions 必须是数组")
    if mode == "replace" and not softwares:
        raise ValueError("替换导入要求备份里至少包含一条软件记录")
    stats = {"software": 0, "versions": 0, "settings": 0, "logs": 0}
    with DB_LOCK, db() as conn:
        if mode == "replace":
            conn.execute("DELETE FROM versions")
            conn.execute("DELETE FROM software")
            conn.execute("DELETE FROM logs")
        id_map = {}
        for item in softwares:
            if not isinstance(item, dict):
                continue
            app_key = str(item.get("app_key") or "").strip()
            if not app_key:
                continue
            timestamp = now()
            name = str(item.get("name") or app_key)
            description = str(item.get("description") or "")
            current_version = str(item.get("current_version") or "0.0.0")
            channel = str(item.get("channel") or "stable")
            enabled = int(bool(item.get("enabled", 1)))
            existing = conn.execute("SELECT id FROM software WHERE app_key=?", (app_key,)).fetchone()
            if existing:
                conn.execute("UPDATE software SET name=?, description=?, current_version=?, channel=?, enabled=?, updated_at=? WHERE id=?", (name, description, current_version, channel, enabled, timestamp, existing["id"]))
                software_id = existing["id"]
            else:
                cursor = conn.execute("INSERT INTO software(app_key,name,description,current_version,channel,enabled,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)", (app_key, name, description, current_version, channel, enabled, timestamp, timestamp))
                software_id = cursor.lastrowid
            id_map[item.get("id")] = software_id
            stats["software"] += 1
        for item in versions:
            if not isinstance(item, dict):
                continue
            software_id = id_map.get(item.get("software_id"), item.get("software_id"))
            if not software_id:
                continue
            if not conn.execute("SELECT id FROM software WHERE id=?", (software_id,)).fetchone():
                continue
            version = str(item.get("version") or "").strip()
            if not version:
                continue
            channel = str(item.get("channel") or "stable")
            values = (
                str(item.get("release_notes") or ""),
                str(item.get("direct_url") or ""),
                str(item.get("cloud_url") or ""),
                str(item.get("file_name") or ""),
                int(item.get("file_size") or 0),
                str(item.get("sha256") or ""),
                str(item.get("update_mode") or "optional"),
                str(item.get("min_version") or ""),
                int(bool(item.get("requires_restart"))),
                int(bool(item.get("is_latest"))),
                str(item.get("published_at") or now()),
                str(item.get("storage_type") or "link"),
                str(item.get("storage_path") or ""),
                str(item.get("storage_url") or ""),
                str(item.get("uploaded_at") or ""),
            )
            existing = conn.execute("SELECT id FROM versions WHERE software_id=? AND version=? AND channel=?", (software_id, version, channel)).fetchone()
            if existing:
                conn.execute("UPDATE versions SET release_notes=?, direct_url=?, cloud_url=?, file_name=?, file_size=?, sha256=?, update_mode=?, min_version=?, requires_restart=?, is_latest=?, published_at=?, storage_type=?, storage_path=?, storage_url=?, uploaded_at=? WHERE id=?", values + (existing["id"],))
            else:
                conn.execute("INSERT INTO versions(software_id,version,release_notes,direct_url,cloud_url,file_name,file_size,sha256,update_mode,min_version,channel,requires_restart,is_latest,published_at,storage_type,storage_path,storage_url,uploaded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (software_id, version) + values[:8] + (channel,) + values[8:11] + values[11:])
            stats["versions"] += 1
        if isinstance(settings, dict):
            for key, value in settings.items():
                if str(key) in SECRET_SETTING_KEYS and str(value) == "***":
                    continue
                conn.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(key), str(value)))
                stats["settings"] += 1
        if isinstance(logs, list):
            for item in logs:
                if not isinstance(item, dict):
                    continue
                conn.execute("INSERT INTO logs(level,action,message,created_at) VALUES (?,?,?,?)", (str(item.get("level") or "info"), str(item.get("action") or "import"), str(item.get("message") or ""), str(item.get("created_at") or now())))
                stats["logs"] += 1
        conn.commit()
    log("backup_import", "导入备份（" + mode + "）：" + str(stats))
    return stats


def ai_prompt_content(app_key, name, base_url, fmt="md"):
    app_key = str(app_key or "").strip() or "your-app-key"
    display = str(name or "").strip() or "我的应用"
    check_url = str(base_url or "").rstrip("/") + "/api/check-update"
    settings = get_settings()
    markdown = fmt in ("md", "skill")
    h1 = "# " if markdown else ""
    h2 = "## " if markdown else ""
    lines = []
    lines.append(h1 + "接入任务：把「" + display + "」接入 fnOS 应用更新管理器")
    lines.append("")
    lines.append("你是一位熟悉 fnOS（飞牛 OS）应用开发的工程师。请在我提供的工程里实现「检查更新 → 提示或强制更新 → 下载 → 校验 → 安装」的完整流程，并严格遵守下面的约定。")
    lines.append("")
    lines.append(h2 + "1. 基本信息")
    lines.append("")
    lines.append("- 软件名称：" + display)
    lines.append("- app_key（固定不变，请写成代码常量）：" + app_key)
    lines.append("- 目标平台：fnos（x86_64，安装包为 .fpk）")
    lines.append("- 更新检查地址：GET " + check_url)
    lines.append("- 完整示例：" + check_url + "?app_key=" + app_key + "&current_version=1.0.0&channel=stable")
    lines.append("- 协议：HTTP + JSON（UTF-8），该接口公开、无需鉴权")
    lines.append("")
    lines.append(h2 + "2. 请求参数（query string）")
    lines.append("")
    lines.append("- app_key：软件唯一标识，固定为 " + app_key)
    lines.append("- current_version：当前安装的版本号，语义化版本（例如 1.2.3）")
    lines.append("- channel：更新通道，稳定版 stable、测试版 beta，默认 stable")
    lines.append("")
    lines.append(h2 + "3. 响应字段")
    lines.append("")
    fields = [
        ("update_available", "布尔，是否有可用更新"),
        ("update_mode", "none / optional / forced"),
        ("version", "最新版本号"),
        ("version_id", "版本记录 ID"),
        ("release_notes", "更新说明，用于弹窗正文"),
        ("direct_url", "直链下载地址，服务端已做兜底，可直接下载"),
        ("storage_type", "资源存储方式：link / local / webdav"),
        ("storage_url", "更新管理器提供的下载地址"),
        ("cloud_url", "网盘兜底地址"),
        ("sha256", "安装包 SHA-256，用于下载后校验"),
        ("file_size", "安装包字节数"),
        ("requires_restart", "布尔，安装后是否需要重启软件"),
        ("min_version", "最低可运行版本"),
    ]
    for field, desc in fields:
        lines.append("- " + field + "：" + desc)
    lines.append("")
    lines.append(h2 + "4. 强制更新规则")
    lines.append("")
    lines.append("- update_mode=forced：必须阻止进入主界面或继续使用旧版本，只提供「立即更新」；更新失败时保持阻塞并给出错误。")
    lines.append("- update_mode=optional：弹窗提供「稍后」与「立即更新」，用户可跳过本次。")
    lines.append("- min_version 不为空且当前版本低于它：按强制更新处理，即使 update_available=false 也要升级。")
    lines.append("- update_available=false：静默结束，不打扰用户。")
    lines.append("- 用户选择「稍后」时记录已忽略的版本号，同一版本在本次运行期间不要反复弹窗。")
    lines.append("")
    lines.append(h2 + "5. 下载、校验与安装")
    lines.append("")
    lines.append("- 下载地址优先级：direct_url → storage_url → cloud_url。")
    lines.append("- direct_url 与 storage_url 为空、只有 cloud_url 时：不要后台下载，直接用系统默认浏览器打开 cloud_url，引导用户手动下载安装。")
    lines.append("- 下载完成后必须校验 sha256：不一致就删除临时文件、提示校验失败并允许重试，绝对不要安装未通过校验的包。")
    lines.append("- 下载要有超时（建议 60 秒）与重试（失败重试 1 次）；安装前确认文件大小与 file_size 一致。")
    lines.append("- requires_restart=true 时，更新完成后重启本软件进程；更新过程中不要删除旧版本文件，安装失败要能回退到旧版本。")
    lines.append("")
    lines.append(h2 + "6. 错误处理")
    lines.append("")
    lines.append("- 网络超时、DNS 失败、5xx：保留当前版本，提示「更新检查失败，请稍后重试」，不要崩溃，不要阻塞启动。")
    lines.append("- 响应不是合法 JSON 或缺少 update_available：按检查失败处理。")
    lines.append("- 404（app_key 不存在或软件已停用）：静默跳过，不提示用户。")
    lines.append("- 版本号格式异常：解析失败时按「无更新」处理。")
    lines.append("- 任何异常都要写日志（包含 URL、状态码、错误信息），方便排查。")
    lines.append("")
    lines.append(h2 + "7. 发布方约定（不需要你实现，但需要你知道）")
    lines.append("")
    lines.append("- 版本由管理员在更新管理器中发布，app_key 必须与代码里的常量完全一致。")
    lines.append("- 同一 channel 下只有一条 is_latest=1 的记录参与更新检查。")
    lines.append("- 资源可以放在本机存储、WebDAV 或外部直链；客户端只需要使用 direct_url。")
    lines.append("")
    lines.append(h2 + "8. Python 示例（标准库，可直接改）")
    lines.append("")
    python_sample = """import hashlib
import json
import urllib.parse
import urllib.request

CHECK_URL = "__CHECK_URL__"
APP_KEY = "__APP_KEY__"
CURRENT_VERSION = "1.0.0"


def check_update():
    query = urllib.parse.urlencode({"app_key": APP_KEY, "current_version": CURRENT_VERSION, "channel": "stable"})
    with urllib.request.urlopen(CHECK_URL + "?" + query, timeout=10) as response:
        data = json.loads(response.read().decode("utf-8"))
    if not data.get("update_available"):
        return None
    return data


def download_package(data, target_path):
    url = data.get("direct_url") or data.get("storage_url") or ""
    if not url:
        return data.get("cloud_url") or ""
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as response, open(target_path, "wb") as output:
        while True:
            chunk = response.read(262144)
            if not chunk:
                break
            digest.update(chunk)
            output.write(chunk)
    expected = (data.get("sha256") or "").lower()
    if expected and digest.hexdigest().lower() != expected:
        raise ValueError("SHA-256 校验失败")
    return target_path
"""
    lines.extend(python_sample.replace("__CHECK_URL__", check_url).replace("__APP_KEY__", app_key).splitlines())
    lines.append("")
    lines.append(h2 + "9. JavaScript 示例（Electron / WebView 可用）")
    lines.append("")
    js_sample = """const CHECK_URL = "__CHECK_URL__";
const APP_KEY = "__APP_KEY__";
const CURRENT_VERSION = "1.0.0";

async function checkUpdate() {
  const url = new URL(CHECK_URL);
  url.searchParams.set("app_key", APP_KEY);
  url.searchParams.set("current_version", CURRENT_VERSION);
  url.searchParams.set("channel", "stable");
  const response = await fetch(url.toString());
  if (!response.ok) return null;
  const data = await response.json();
  return data.update_available ? data : null;
}

async function downloadPackage(data) {
  const url = data.direct_url || data.storage_url || "";
  if (!url) return data.cloud_url || null;
  const response = await fetch(url);
  const buffer = await response.arrayBuffer();
  if (data.sha256) {
    const digest = await crypto.subtle.digest("SHA-256", buffer);
    const hex = Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
    if (hex !== data.sha256.toLowerCase()) throw new Error("SHA-256 校验失败");
  }
  return buffer;
}
"""
    lines.extend(js_sample.replace("__CHECK_URL__", check_url).replace("__APP_KEY__", app_key).splitlines())
    lines.append("")
    lines.append(h2 + "10. 输出要求")
    lines.append("")
    lines.append("- 给出改动后的完整代码或明确的补丁，不要只给片段。")
    lines.append("- 更新检查运行在后台线程/异步任务里，不要阻塞应用启动。")
    lines.append("- 弹窗文案使用下面的默认值，可被用户设置覆盖：")
    lines.append("  标题：" + str(settings.get("popup_title", "发现新版本")))
    lines.append("  内容：" + str(settings.get("popup_message", "检测到 {name} 有新版本 {version}，是否立即更新？")))
    body = chr(10).join(lines).rstrip() + chr(10)
    if fmt == "skill":
        header = "---" + chr(10) + "name: fnos-update-manager-integration" + chr(10) + "description: 把 App 接入 fnOS 应用更新管理器（" + display + "，app_key " + app_key + "）：更新检查、强制更新、SHA-256 校验、下载与网盘兜底。" + chr(10) + "---" + chr(10) + chr(10)
        return header + body
    return body


def start_download(version_id):
    with DB_LOCK, db() as conn:
        version = conn.execute("SELECT v.*, s.name FROM versions v JOIN software s ON s.id=v.software_id WHERE v.id=?", (version_id,)).fetchone()
    if not version:
        raise ValueError("版本不存在")
    if not version["direct_url"]:
        raise ValueError("该版本没有直链下载地址，请使用网盘链接跳转")
    direct_url = str(version["direct_url"])
    if direct_url.startswith("/"):
        direct_url = "http://127.0.0.1:" + str(PORT) + direct_url
    task_id = uuid.uuid4().hex
    filename = safe_filename(version["file_name"] or urllib.parse.urlparse(direct_url).path.split("/")[-1])
    destination = os.path.join(DOWNLOAD_DIR, f"{task_id[:8]}-{filename}")
    with TASK_LOCK:
        TASKS[task_id] = {"id": task_id, "version_id": version_id, "status": "queued", "progress": 0, "downloaded": 0, "total": version["file_size"] or 0, "file": destination, "error": ""}
    EXECUTOR.submit(download_worker, task_id, direct_url, destination, version["file_size"] or 0, version["sha256"] or "")
    log("download_start", f"开始下载 {version['name']} {version['version']}")
    return task_id


def download_worker(task_id, url, destination, expected_size, expected_sha256):
    import hashlib
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "fnOS-Update-Manager/1.0"})
        with urllib.request.urlopen(request, timeout=60) as response, open(destination, "wb") as output:
            total = int(response.headers.get("Content-Length") or expected_size or 0)
            downloaded = 0
            digest = hashlib.sha256()
            with TASK_LOCK:
                TASKS[task_id].update(status="downloading", total=total)
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
                downloaded += len(chunk)
                with TASK_LOCK:
                    task = TASKS[task_id]
                    task["downloaded"] = downloaded
                    task["progress"] = round(downloaded * 100 / total, 1) if total else 0
        if expected_sha256 and digest.hexdigest().lower() != expected_sha256.lower():
            os.remove(destination)
            raise ValueError("SHA-256 校验失败，已删除下载文件")
        with TASK_LOCK:
            TASKS[task_id].update(status="completed", progress=100, downloaded=downloaded)
        log("download_complete", f"下载完成：{destination}")
    except Exception as exc:
        with TASK_LOCK:
            if task_id in TASKS:
                TASKS[task_id].update(status="failed", error=str(exc))
        log("download_failed", str(exc), "error")


def tutorial_content(fmt):
    settings = get_settings()
    title = "# AI 软件接入 fnOS 更新管理器\n" if fmt in ("md", "skill") else "AI 软件接入 fnOS 更新管理器\n"
    body = f"""{title}
> 版本：1.0 · 平台：fnOS x86_64 · 协议：HTTP JSON

## 1. 接入流程

1. 为软件配置唯一的 `app_key`。
2. 在软件启动时读取本地当前版本。
3. 调用更新检查接口：`GET /api/check-update?app_key=你的标识&current_version=当前版本&channel=stable`。
4. 如果返回 `update_available=true`，按 `update_mode` 判断强制更新或可选更新。
5. `direct_url` 有值时可调用下载接口并轮询进度；只有 `cloud_url` 时打开浏览器跳转。
6. 更新完成后重新启动软件，并再次检查版本。

## 2. 更新检查响应

```json
{{
  "update_available": true,
  "update_mode": "optional",
  "version": "1.2.0",
  "release_notes": "修复启动问题",
  "direct_url": "https://example.com/app.fpk",
  "cloud_url": "https://pan.example.com/s/xxx",
  "sha256": "...",
  "requires_restart": true
}}
```

## 3. 强制更新规则

- `update_mode=forced` 时，软件应阻止进入主界面，直到更新成功或用户完成管理员指定的处理。
- `min_version` 表示最低可运行版本；当前版本低于它时，即使没有最新版本也应提示更新。
- 建议先校验 SHA-256，再替换旧文件。

## 4. 在线下载

调用 `POST /api/download`，请求体为 `{{"version_id": 版本ID}}`，得到 `task_id`；随后轮询 `GET /api/tasks/{{task_id}}` 获取 `progress`、`status` 和 `file`。

## 5. 网盘链接

当 `direct_url` 为空、`cloud_url` 不为空时，不要尝试后台下载，直接使用系统默认浏览器打开 `cloud_url`，引导用户手动下载或安装。

## 6. 错误处理

网络超时、版本格式错误、校验失败或权限不足时，应保留当前可用版本，不要删除旧版本，并给用户明确提示。

## 7. 默认弹窗文案

标题：{settings.get('popup_title', '发现新版本')}
内容：{settings.get('popup_message', '检测到 {name} 有新版本 {version}，是否立即更新？')}
"""
    if fmt == "skill":
        return "---\nname: fnos-update-manager-integration\ndescription: 为 AI 开发的 fnOS x86 软件接入统一更新检查、强制更新、下载进度和网盘跳转。\n---\n\n" + body
    return body


class Handler(BaseHTTPRequestHandler):
    server_version = "fnOSUpdateManager/2.0"

    def log_message(self, fmt, *args):
        return

    def send_json(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def send_error_json(self, message, status=400):
        self.send_json({"error": message}, status)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/" or path == "/index.html":
                return self.serve_file(os.path.join(UI_DIR, "index.html"), "text/html; charset=utf-8")
            if path == "/api/auth/status":
                session = get_session(self)
                return self.send_json({"configured": admin_exists(), "authenticated": bool(session), "username": session.get("username") if session else "", "app_version": APP_VERSION})
            if path == "/api/auth/logout":
                token = get_cookie("fnos_update_session", self.headers)
                revoke_session(token)
                self.send_response(204)
                self.send_header("Set-Cookie", "fnos_update_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax")
                self.end_headers()
                return
            if path in ("/logo.png", "/logo-128.png"):
                return self.serve_file(os.path.join(UI_DIR, os.path.basename(path)), None)
            if path.startswith("/static/"):
                return self.serve_file(os.path.join(UI_DIR, os.path.basename(path)), None)
            if path.startswith("/files/"):
                return self.serve_storage_file(path)
            if not require_auth(self):
                return
            if path == "/api/auth/me":
                session = get_session(self)
                return self.send_json({"username": session.get("username") if session else ""})
            if path == "/api/auth/login":
                return self.send_error_json("请使用 POST 登录", 405)
            if path == "/":
                return self.serve_file(os.path.join(UI_DIR, "index.html"), "text/html; charset=utf-8")
            if path.startswith("/static/"):
                return self.serve_file(os.path.join(UI_DIR, os.path.basename(path)), None)
            if path == "/api/summary":
                softwares = software_with_versions()
                latest = sum(1 for s in softwares for v in s["versions"] if v["is_latest"])
                return self.send_json({"softwares": softwares, "settings": get_settings(), "latest_count": latest})
            if path == "/api/logs":
                with DB_LOCK, db() as conn:
                    logs = [row_dict(r) for r in conn.execute("SELECT * FROM logs ORDER BY id DESC LIMIT 100")]
                return self.send_json(logs)
            if path == "/api/software":
                return self.send_json(software_with_versions())
            software_detail = re.match(r"/api/software/(\d+)$", path)
            if software_detail:
                item = software_with_versions(int(software_detail.group(1)))
                if not item:
                    return self.send_error_json("软件不存在", 404)
                return self.send_json(item)
            if path == "/api/storage":
                return self.send_json(storage_overview())
            if path == "/api/settings":
                return self.send_json(masked_settings(get_settings()))
            if path == "/api/backups":
                return self.send_json(list_backups())
            if path.startswith("/api/backups/"):
                name = os.path.basename(urllib.parse.unquote(path[len("/api/backups/"):]))
                root = os.path.realpath(BACKUP_DIR)
                target = os.path.realpath(os.path.join(root, name))
                if not target.startswith(root + os.sep) or not os.path.isfile(target):
                    return self.send_error_json("备份文件不存在", 404)
                return self.send_download_file(target, name)
            if path == "/api/export":
                parts = [part.strip() for part in (query.get("parts", ["software,versions,settings,logs"])[0] or "").split(",") if part.strip()]
                if not parts or any(part not in EXPORT_PARTS for part in parts):
                    return self.send_error_json("parts 只能是 software、versions、settings、logs 的组合")
                fmt = (query.get("format", ["json"])[0] or "json").strip().lower()
                if fmt not in ("json", "zip"):
                    return self.send_error_json("format 只能是 json 或 zip")
                include_files = truthy(query.get("include_files", ["0"])[0])
                include_secrets = truthy(query.get("include_secrets", ["0"])[0])
                payload = build_export(parts, include_files, include_secrets)
                filename, file_path, _size = write_backup_export(payload, fmt, include_files)
                return self.send_download_file(file_path, filename, "application/zip" if fmt == "zip" else "application/json; charset=utf-8")
            if path == "/api/ai-prompt":
                app_key = str(query.get("app_key", [""])[0]).strip()
                name = str(query.get("name", [""])[0]).strip()
                platform = str(query.get("platform", ["fnos"])[0]).strip() or "fnos"
                fmt = (query.get("format", ["md"])[0] or "md").strip().lower()
                if fmt not in ("md", "txt", "skill"):
                    return self.send_error_json("format 只能是 md、txt 或 skill")
                if app_key:
                    with DB_LOCK, db() as conn:
                        row = conn.execute("SELECT name FROM software WHERE app_key=?", (app_key,)).fetchone()
                    if row and not name:
                        name = row["name"]
                host = self.headers.get("Host") or ("127.0.0.1:" + str(PORT))
                base_url = "http://" + host
                content = ai_prompt_content(app_key, name, base_url, fmt)
                filename = "fnos-update-manager-" + (app_key or "integration") + (".skill" if fmt == "skill" else "." + fmt)
                if truthy(query.get("raw", ["0"])[0]) or truthy(query.get("download", ["0"])[0]):
                    raw = content.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Disposition", attachment_header(filename))
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                return self.send_json({"ok": True, "app_key": app_key, "name": name, "platform": platform, "format": fmt, "check_update_url": base_url + "/api/check-update", "filename": filename, "content": content, "length": len(content)})
            if path == "/api/check-update":
                app_key = query.get("app_key", [""])[0]
                current = query.get("current_version", ["0.0.0"])[0]
                channel = query.get("channel", ["stable"])[0]
                with DB_LOCK, db() as conn:
                    software = conn.execute("SELECT * FROM software WHERE app_key=? AND enabled=1", (app_key,)).fetchone()
                    if not software:
                        return self.send_error_json("软件不存在或已停用", 404)
                    candidate = conn.execute("SELECT * FROM versions WHERE software_id=? AND channel=? AND is_latest=1", (software["id"], channel)).fetchone()
                result = {"software": software["name"], "current_version": current, "update_available": bool(candidate and is_newer(current, candidate["version"])), "update_mode": "none", "update_source": software["update_source"] if "update_source" in software.keys() else "", "github_repo": software["github_repo"] if "github_repo" in software.keys() else ""}
                if candidate:
                    result.update({"version_id": candidate["id"], "version": candidate["version"], "release_notes": candidate["release_notes"], "direct_url": candidate["direct_url"], "cloud_url": candidate["cloud_url"], "sha256": candidate["sha256"], "requires_restart": bool(candidate["requires_restart"]), "min_version": candidate["min_version"], "update_mode": candidate["update_mode"]})
                    if not result["direct_url"] and candidate["storage_url"]:
                        result["direct_url"] = absolute_url("http://" + (self.headers.get("Host") or ("127.0.0.1:" + str(PORT))), candidate["storage_url"])
                    result.update({"storage_type": candidate["storage_type"], "storage_url": candidate["storage_url"], "storage_path": candidate["storage_path"], "file_name": candidate["file_name"], "file_size": candidate["file_size"]})
                    if candidate["min_version"] and not is_newer(current, candidate["min_version"]):
                        result["update_available"] = True
                return self.send_json(result)
            if path == "/api/tutorial":
                fmt = query.get("format", ["md"])[0]
                if fmt not in ("md", "txt", "skill"):
                    return self.send_error_json("不支持的教程格式")
                content = tutorial_content(fmt).encode("utf-8")
                filename = "fnos-update-manager.skill" if fmt == "skill" else f"fnos-update-manager.{fmt}"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            if path.startswith("/api/tasks/"):
                task_id = path.rsplit("/", 1)[-1]
                with TASK_LOCK:
                    task = dict(TASKS.get(task_id, {}))
                if not task:
                    return self.send_error_json("下载任务不存在", 404)
                return self.send_json(task)
            # 静态资源兜底：/about.html、/images/** 等 UI 目录下的真实文件
            if self.serve_ui_path():
                return
            return self.send_error_json("接口不存在", 404)
        except Exception as exc:
            return self.send_error_json(str(exc), 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/upload":
                if not require_auth(self):
                    return
                try:
                    result = handle_upload(self, query)
                except ValueError as exc:
                    return self.send_error_json(str(exc), 400)
                return self.send_json(result, 201)
            if path == "/api/import":
                if not require_auth(self):
                    return
                try:
                    payload = parse_json(self, 64_000_000)
                    mode = query.get("mode", ["merge"])[0]
                    stats = import_backup(payload, mode)
                except ValueError as exc:
                    return self.send_error_json(str(exc), 400)
                return self.send_json({"ok": True, "mode": mode or "merge", "software": stats["software"], "versions": stats["versions"], "settings": stats["settings"], "logs": stats["logs"]})
            body = parse_json(self)
            if path == "/api/auth/setup":
                if admin_exists():
                    return self.send_error_json("管理员账户已初始化", 409)
                configure_admin(body.get("username"), body.get("password"))
                token, max_age = issue_session(str(body.get("username")).strip(), bool(body.get("remember")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", f"fnos_update_session={token}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                log("admin_setup", "初始化管理员账户")
                return
            if path == "/api/auth/login":
                username = str(body.get("username") or "").strip()
                if not verify_admin(username, body.get("password")):
                    log("admin_login_failed", f"管理员登录失败：{username}", "error")
                    return self.send_error_json("用户名或密码错误", 401)
                token, max_age = issue_session(username, bool(body.get("remember")))
                raw = json.dumps({"username": username, "remembered": bool(body.get("remember"))}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", f"fnos_update_session={token}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                log("admin_login", f"管理员登录：{username}")
                return
            if not require_auth(self):
                return
            if path == "/api/software":
                required = ["app_key", "name"]
                if any(not str(body.get(k, "")).strip() for k in required):
                    return self.send_error_json("软件标识和名称不能为空")
                timestamp = now()
                with DB_LOCK, db() as conn:
                    cursor = conn.execute("INSERT INTO software(app_key,name,description,current_version,channel,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", (body["app_key"].strip(), body["name"].strip(), body.get("description", ""), body.get("current_version", "0.0.0"), body.get("channel", "stable"), timestamp, timestamp))
                    conn.commit()
                    item = software_with_versions(cursor.lastrowid)
                log("software_create", f"新增软件：{body['name']}")
                return self.send_json(item, 201)
            source_set = re.match(r"/api/software/(\d+)/source$", path)
            if source_set and self.command == "POST":
                sid = int(source_set.group(1))
                # body 已在 do_POST 顶部解析过一次，这里必须复用，否则拿到空 body
                source = str(body.get("update_source", "")).strip()
                repo = str(body.get("github_repo", "")).strip()
                if repo and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
                    return self.send_error_json("GitHub 仓库格式应为 owner/repo")
                if source and not re.match(r"^https?://", source):
                    return self.send_error_json("同步源地址需以 http:// 或 https:// 开头")
                with DB_LOCK, db() as conn:
                    if not conn.execute("SELECT id FROM software WHERE id=?", (sid,)).fetchone():
                        return self.send_error_json("软件不存在", 404)
                    conn.execute("UPDATE software SET update_source=?, github_repo=?, updated_at=? WHERE id=?", (source, repo, now(), sid))
                    conn.commit()
                log("software_source", "更新同步源：%s -> %s %s" % (sid, source, repo))
                return self.send_json(software_with_versions(sid))

            source_sync = re.match(r"/api/software/(\d+)/sync$", path)
            if source_sync and self.command == "POST":
                sid = int(source_sync.group(1))
                import json as _json
                with DB_LOCK, db() as conn:
                    sw = conn.execute("SELECT * FROM software WHERE id=?", (sid,)).fetchone()
                if not sw:
                    return self.send_error_json("软件不存在", 404)
                repo = (sw["github_repo"] or "").strip()
                source = (sw["update_source"] or "").strip()
                applied = None
                try:
                    # 优先用浏览器回传的 GitHub 结果（服务端出站被墙/慢时仍可用）
                    supplied = (body or {}).get("remote") if isinstance(body, dict) else None
                    if isinstance(supplied, dict) and supplied.get("version"):
                        applied = {"version": str(supplied.get("version")).lstrip("v"),
                                   "release_notes": str(supplied.get("release_notes") or "")[:2000],
                                   "direct_url": str(supplied.get("direct_url") or ""),
                                   "file_name": str(supplied.get("file_name") or ""),
                                   "file_size": int(supplied.get("file_size") or 0),
                                   "source": "client:" + str(supplied.get("repo") or repo)}
                    if repo:
                        api = "https://api.github.com/repos/" + repo + "/releases/latest"
                        rq = urllib.request.Request(api, headers={"Accept": "application/vnd.github+json", "User-Agent": "fnOS-Update-Manager/" + APP_VERSION})
                        with urllib.request.urlopen(rq, timeout=8) as resp:
                            rel = _json.loads(resp.read().decode("utf-8"))
                        tag = str(rel.get("tag_name") or "").lstrip("v")
                        assets = rel.get("assets") or []
                        asset = None
                        for a in assets:
                            if str(a.get("name", "")).lower().endswith((".fpk", ".apk")):
                                asset = a; break
                        if not asset and assets:
                            asset = assets[0]
                        if tag:
                            applied = {"version": tag, "release_notes": (rel.get("body") or "")[:2000],
                                       "direct_url": (asset or {}).get("browser_download_url", ""),
                                       "file_name": (asset or {}).get("name", ""), "file_size": int((asset or {}).get("size") or 0),
                                       "source": "github:" + repo}
                    elif source:
                        url = source.rstrip("/") + "/api/check-update?app_key=" + urllib.parse.quote(sw["app_key"]) + "&current_version=0.0.0&channel=" + urllib.parse.quote(sw["channel"] or "stable")
                        rq = urllib.request.Request(url, headers={"User-Agent": "fnOS-Update-Manager/" + APP_VERSION})
                        with urllib.request.urlopen(rq, timeout=8) as resp:
                            info = _json.loads(resp.read().decode("utf-8"))
                        if info.get("version"):
                            applied = {"version": info["version"], "release_notes": info.get("release_notes") or "",
                                       "direct_url": info.get("direct_url") or "", "cloud_url": info.get("cloud_url") or "",
                                       "sha256": info.get("sha256") or "", "file_name": info.get("file_name") or "",
                                       "file_size": int(info.get("file_size") or 0), "source": "manager:" + source}
                    else:
                        return self.send_error_json("该软件还没有配置同步源（update_source / github_repo）")
                except Exception as exc:
                    return self.send_error_json("同步失败：" + str(exc))
                if not applied:
                    return self.send_error_json("远端没有可用的版本信息")
                # 注意：get_settings() 自己要拿 DB_LOCK，必须在进入下面的锁之前算好，否则死锁
                default_mode = get_settings().get("default_update_mode", "optional")
                with DB_LOCK, db() as conn:
                    exists = conn.execute("SELECT id FROM versions WHERE software_id=? AND version=? AND channel=?", (sid, applied["version"], sw["channel"] or "stable")).fetchone()
                    if not exists:
                        conn.execute("UPDATE versions SET is_latest=0 WHERE software_id=? AND channel=?", (sid, sw["channel"] or "stable"))
                        conn.execute("INSERT INTO versions(software_id,version,release_notes,direct_url,cloud_url,file_name,file_size,sha256,update_mode,min_version,channel,requires_restart,is_latest,published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                     (sid, applied["version"], applied.get("release_notes", ""), applied.get("direct_url", ""), applied.get("cloud_url", ""),
                                      applied.get("file_name", ""), applied.get("file_size", 0), applied.get("sha256", ""),
                                      default_mode, "", sw["channel"] or "stable", 0, 1, now()))
                        conn.commit()
                return self.send_json({"ok": True, "imported": not bool(exists), "version": applied["version"], "source": applied["source"], "direct_url": applied.get("direct_url", "")})

            version_create = re.match(r"/api/software/(\d+)/versions$", path)
            if version_create:
                software_id = int(version_create.group(1))
                required = ["version"]
                if any(not str(body.get(k, "")).strip() for k in required):
                    return self.send_error_json("版本号不能为空")
                defaults = get_settings()
                channel = body.get("channel") or defaults.get("default_channel", "stable")
                update_mode = body.get("update_mode") or defaults.get("default_update_mode", "optional")
                with DB_LOCK, db() as conn:
                    software = conn.execute("SELECT * FROM software WHERE id=?", (software_id,)).fetchone()
                if not software:
                    return self.send_error_json("软件不存在", 404)
                try:
                    base_url = "http://" + (self.headers.get("Host") or ("127.0.0.1:" + str(PORT)))
                    storage = resolve_version_storage(software, body, base_url)
                except ValueError as exc:
                    return self.send_error_json(str(exc), 400)
                with DB_LOCK, db() as conn:
                    if body.get("is_latest"):
                        conn.execute("UPDATE versions SET is_latest=0 WHERE software_id=? AND channel=?", (software_id, channel))
                    cursor = conn.execute("INSERT INTO versions(software_id,version,release_notes,direct_url,cloud_url,file_name,file_size,sha256,update_mode,min_version,channel,requires_restart,is_latest,published_at,storage_type,storage_path,storage_url,uploaded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (software_id, body["version"].strip(), body.get("release_notes", ""), storage["direct_url"], body.get("cloud_url", "").strip(), storage["file_name"], storage["file_size"], storage["sha256"], update_mode, body.get("min_version", "").strip(), channel, int(bool(body.get("requires_restart"))), int(bool(body.get("is_latest"))), now(), storage["storage_type"], storage["storage_path"], storage["storage_url"], storage["uploaded_at"]))
                    conn.commit()
                log("version_publish", "发布版本：" + str(body.get("version")) + "（存储：" + storage["storage_type"] + "）")
                return self.send_json(software_with_versions(software_id), 201)
            if path == "/api/webdav/test":
                try:
                    result = webdav_test_connection(body)
                except ValueError as exc:
                    return self.send_error_json(str(exc), 400)
                log("webdav_test", "WebDAV 连接测试：" + ("成功" if result["ok"] else result["message"]), "info" if result["ok"] else "error")
                return self.send_json(result)
            if path == "/api/download":
                task_id = start_download(int(body.get("version_id", 0)))
                return self.send_json({"task_id": task_id}, 202)
            if path == "/api/settings":
                with DB_LOCK, db() as conn:
                    for key, value in body.items():
                        if key in SECRET_SETTING_KEYS and str(value) == "***":
                            continue
                        conn.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
                    conn.commit()
                log("settings_update", "更新全局更新策略")
                return self.send_json(get_settings())
            if path == "/api/logs/clear":
                with DB_LOCK, db() as conn:
                    conn.execute("DELETE FROM logs")
                    conn.commit()
                return self.send_json({"ok": True})
            return self.send_error_json("接口不存在", 404)
        except sqlite3.IntegrityError:
            return self.send_error_json("软件标识或版本号已存在")
        except Exception as exc:
            return self.send_error_json(str(exc), 500)

    def do_PUT(self):
        try:
            if not require_auth(self):
                return
            body = parse_json(self)
            match = re.match(r"/api/software/(\d+)$", self.path)
            version_match = re.match(r"/api/software/(\d+)/versions/(\d+)$", self.path)
            if match:
                software_id = int(match.group(1))
                fields = ["app_key", "name", "description", "current_version", "channel", "enabled"]
                updates = [(f, body[f]) for f in fields if f in body]
                if not updates:
                    return self.send_error_json("没有可更新的字段")
                with DB_LOCK, db() as conn:
                    conn.execute(f"UPDATE software SET {','.join(f+'=?' for f,_ in updates)}, updated_at=? WHERE id=?", [v for _, v in updates] + [now(), software_id])
                    conn.commit()
                return self.send_json(software_with_versions(software_id))
            if version_match:
                software_id, version_id = map(int, version_match.groups())
                fields = ["version", "release_notes", "direct_url", "cloud_url", "file_name", "file_size", "sha256", "update_mode", "min_version", "channel", "requires_restart"]
                fields = fields + ["storage_type", "storage_path", "storage_url", "uploaded_at"]
                updates = [(f, body[f]) for f in fields if f in body]
                with DB_LOCK, db() as conn:
                    if body.get("is_latest"):
                        conn.execute("UPDATE versions SET is_latest=0 WHERE software_id=? AND channel=?", (software_id, body.get("channel", "stable")))
                    updates.append(("is_latest", int(bool(body.get("is_latest", False)))))
                    conn.execute(f"UPDATE versions SET {','.join(f+'=?' for f,_ in updates)} WHERE id=? AND software_id=?", [v for _, v in updates] + [version_id, software_id])
                    conn.commit()
                return self.send_json(software_with_versions(software_id))
            return self.send_error_json("接口不存在", 404)
        except sqlite3.IntegrityError:
            return self.send_error_json("版本号或软件标识已存在")
        except Exception as exc:
            return self.send_error_json(str(exc), 500)

    def do_DELETE(self):
        try:
            if not require_auth(self):
                return
            backup_match = re.match(r"/api/backups/([^/]+)$", self.path)
            if backup_match:
                name = os.path.basename(urllib.parse.unquote(backup_match.group(1)))
                root = os.path.realpath(BACKUP_DIR)
                target = os.path.realpath(os.path.join(root, name))
                if not target.startswith(root + os.sep):
                    return self.send_error_json("备份文件不存在", 404)
                if os.path.isfile(target):
                    os.remove(target)
                with DB_LOCK, db() as conn:
                    conn.execute("DELETE FROM backups WHERE filename=?", (name,))
                    conn.commit()
                log("backup_delete", "删除备份：" + name)
                return self.send_json({"ok": True})
            match = re.match(r"/api/software/(\d+)(?:/versions/(\d+))?$", self.path)
            if not match:
                return self.send_error_json("接口不存在", 404)
            software_id = int(match.group(1))
            version_id = match.group(2)
            with DB_LOCK, db() as conn:
                if version_id:
                    conn.execute("DELETE FROM versions WHERE id=? AND software_id=?", (int(version_id), software_id))
                else:
                    conn.execute("DELETE FROM software WHERE id=?", (software_id,))
                conn.commit()
            return self.send_json({"ok": True})
        except Exception as exc:
            return self.send_error_json(str(exc), 500)

    def serve_ui_path(self):
        """静态资源兜底：把 UI_DIR 下的文件（/about.html、/images/** 等）按 MIME 输出。
        命中返回 True；未命中或越权路径返回 False，由调用方继续 404。"""
        try:
            raw = urllib.parse.unquote(self.path.split("?", 1)[0])
        except Exception:
            return False
        rel = raw.lstrip("/")
        if not rel or rel.startswith("api/") or rel.startswith("files/"):
            return False
        parts = rel.split("/")
        if any(seg in ("", ".", "..") for seg in parts):
            return False
        base = os.path.realpath(UI_DIR)
        target = os.path.realpath(os.path.join(base, rel))
        if not (target == base or target.startswith(base + os.sep)):
            return False
        if not os.path.isfile(target):
            return False
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        try:
            with open(target, "rb") as fh:
                data = fh.read()
        except Exception:
            return False
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            self.send_header("Cache-Control", "no-cache")
        else:
            self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)
        return True

    def serve_file(self, path, content_type):
        if not os.path.isfile(path):
            return self.send_error_json("页面文件不存在", 404)
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type or mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_range_error(self, size):
        self.send_response(416)
        self.send_header("Content-Range", "bytes */" + str(size))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_download_file(self, path, download_name, content_type=None):
        if not os.path.isfile(path):
            return self.send_error_json("文件不存在", 404)
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", content_type or content_type_for(download_name))
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", attachment_header(download_name))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 256)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def serve_storage_file(self, path):
        parts = [urllib.parse.unquote(part) for part in path.split("/") if part]
        if len(parts) != 3:
            return self.send_error_json("文件不存在", 404)
        try:
            app_key = safe_app_key(parts[1])
            file_name = safe_storage_name(parts[2])
        except ValueError:
            return self.send_error_json("文件不存在", 404)
        root = os.path.realpath(storage_dir_for(app_key))
        target = os.path.realpath(os.path.join(root, file_name))
        if not target.startswith(root + os.sep) or not os.path.isfile(target):
            return self.send_error_json("文件不存在", 404)
        size = os.path.getsize(target)
        start = 0
        end = size - 1
        partial = False
        range_header = (self.headers.get("Range") or "").strip()
        if range_header:
            match = re.match("bytes=(\\d*)-(\\d*)$", range_header)
            if not match or not (match.group(1) or match.group(2)):
                return self.send_range_error(size)
            first, last = match.group(1), match.group(2)
            if first:
                start = int(first)
                end = int(last) if last else size - 1
            else:
                start = max(size - int(last), 0)
                end = size - 1
            if start >= size or start > end:
                return self.send_range_error(size)
            end = min(end, size - 1)
            partial = True
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", content_type_for(file_name))
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", attachment_header(file_name))
        self.send_header("Cache-Control", "no-store")
        if partial:
            self.send_header("Content-Range", "bytes " + str(start) + "-" + str(end) + "/" + str(size))
        self.end_headers()
        with open(target, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


class DualStackHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except (AttributeError, OSError):
            pass
        super().server_bind()


def create_server():
    try:
        return DualStackHTTPServer(("::", PORT), Handler), "IPv6/IPv4"
    except OSError:
        return ThreadingHTTPServer(("0.0.0.0", PORT), Handler), "IPv4"


def main():
    init_db()
    ensure_sync_columns()
    server, bind_mode = create_server()
    print(f"fnOS 应用更新管理器已启动：{bind_mode} :{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        EXECUTOR.shutdown(wait=False)


if __name__ == "__main__":
    main()
