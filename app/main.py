#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞牛 fnOS 应用更新管理器：标准库 HTTP 服务。"""
import hashlib
import json
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("UPDATE_MANAGER_DATA", os.environ.get("TRIM_PKGVAR", os.path.join(APP_ROOT, "data")))
DB_PATH = os.path.join(DATA_DIR, "manager.db")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "downloads")
UI_DIR = os.path.join(APP_ROOT, "ui")
PORT = int(os.environ.get("UPDATE_MANAGER_PORT", "18080"))

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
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
            """
        )
        defaults = {
            "popup_on_start": "1",
            "default_update_mode": "optional",
            "default_channel": "stable",
            "popup_title": "发现新版本",
            "popup_message": "检测到 {name} 有新版本 {version}，是否立即更新？",
            "download_dir": DOWNLOAD_DIR,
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
    return path in ("/", "/index.html", "/logo.png", "/logo-128.png", "/api/auth/status", "/api/auth/login", "/api/auth/setup", "/api/auth/logout", "/api/check-update") or path.startswith("/static/") or path == "/favicon.ico"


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


def parse_json(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if length > 2_000_000:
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


def start_download(version_id):
    with DB_LOCK, db() as conn:
        version = conn.execute("SELECT v.*, s.name FROM versions v JOIN software s ON s.id=v.software_id WHERE v.id=?", (version_id,)).fetchone()
    if not version:
        raise ValueError("版本不存在")
    if not version["direct_url"]:
        raise ValueError("该版本没有直链下载地址，请使用网盘链接跳转")
    task_id = uuid.uuid4().hex
    filename = safe_filename(version["file_name"] or urllib.parse.urlparse(version["direct_url"]).path.split("/")[-1])
    destination = os.path.join(DOWNLOAD_DIR, f"{task_id[:8]}-{filename}")
    with TASK_LOCK:
        TASKS[task_id] = {"id": task_id, "version_id": version_id, "status": "queued", "progress": 0, "downloaded": 0, "total": version["file_size"] or 0, "file": destination, "error": ""}
    EXECUTOR.submit(download_worker, task_id, version["direct_url"], destination, version["file_size"] or 0, version["sha256"] or "")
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
    server_version = "fnOSUpdateManager/1.0"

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
                return self.send_json({"configured": admin_exists(), "authenticated": bool(session), "username": session.get("username") if session else ""})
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
            if path == "/api/check-update":
                app_key = query.get("app_key", [""])[0]
                current = query.get("current_version", ["0.0.0"])[0]
                channel = query.get("channel", ["stable"])[0]
                with DB_LOCK, db() as conn:
                    software = conn.execute("SELECT * FROM software WHERE app_key=? AND enabled=1", (app_key,)).fetchone()
                    if not software:
                        return self.send_error_json("软件不存在或已停用", 404)
                    candidate = conn.execute("SELECT * FROM versions WHERE software_id=? AND channel=? AND is_latest=1", (software["id"], channel)).fetchone()
                result = {"software": software["name"], "current_version": current, "update_available": bool(candidate and is_newer(current, candidate["version"])), "update_mode": "none"}
                if candidate:
                    result.update({"version_id": candidate["id"], "version": candidate["version"], "release_notes": candidate["release_notes"], "direct_url": candidate["direct_url"], "cloud_url": candidate["cloud_url"], "sha256": candidate["sha256"], "requires_restart": bool(candidate["requires_restart"]), "min_version": candidate["min_version"], "update_mode": candidate["update_mode"]})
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
            return self.send_error_json("接口不存在", 404)
        except Exception as exc:
            return self.send_error_json(str(exc), 500)

    def do_POST(self):
        try:
            body = parse_json(self)
            if self.path == "/api/auth/setup":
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
            if self.path == "/api/auth/login":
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
            if self.path == "/api/software": 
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
            version_create = re.match(r"/api/software/(\d+)/versions$", self.path)
            if version_create:
                software_id = int(version_create.group(1))
                required = ["version"]
                if any(not str(body.get(k, "")).strip() for k in required):
                    return self.send_error_json("版本号不能为空")
                defaults = get_settings()
                channel = body.get("channel") or defaults.get("default_channel", "stable")
                update_mode = body.get("update_mode") or defaults.get("default_update_mode", "optional")
                with DB_LOCK, db() as conn:
                    exists = conn.execute("SELECT id FROM software WHERE id=?", (software_id,)).fetchone()
                    if not exists:
                        return self.send_error_json("软件不存在", 404)
                    if body.get("is_latest"):
                        conn.execute("UPDATE versions SET is_latest=0 WHERE software_id=? AND channel=?", (software_id, channel))
                    cursor = conn.execute("INSERT INTO versions(software_id,version,release_notes,direct_url,cloud_url,file_name,file_size,sha256,update_mode,min_version,channel,requires_restart,is_latest,published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (software_id, body["version"].strip(), body.get("release_notes", ""), body.get("direct_url", "").strip(), body.get("cloud_url", "").strip(), body.get("file_name", "").strip(), int(body.get("file_size") or 0), body.get("sha256", "").strip(), update_mode, body.get("min_version", "").strip(), channel, int(bool(body.get("requires_restart"))), int(bool(body.get("is_latest"))), now()))
                    conn.commit()
                log("version_publish", f"发布版本：{body['version']}")
                return self.send_json(software_with_versions(software_id), 201)
            if self.path == "/api/download":
                task_id = start_download(int(body.get("version_id", 0)))
                return self.send_json({"task_id": task_id}, 202)
            if self.path == "/api/settings":
                with DB_LOCK, db() as conn:
                    for key, value in body.items():
                        conn.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
                    conn.commit()
                log("settings_update", "更新全局更新策略")
                return self.send_json(get_settings())
            if self.path == "/api/logs/clear":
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
