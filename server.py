
import argparse
from collections import deque
from datetime import datetime, timezone
from hashlib import sha256
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import grp
import gzip
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import parse_qs, urlsplit
import zipfile

from collector import Collector, NODES, partition_nodes
from pam_auth import MAX_PASSWORD_BYTES

WEB = Path(__file__).resolve().parent / "web"
COOKIE = "__Host-gpu_ledger"
SESSION_IDLE = 24 * 60 * 60
MAX_CONNECTIONS = 24
AUTH_WINDOW = 60
AUTH_ATTEMPTS = 8
AUTH_IP_ATTEMPTS = 20
AUTH_USER_ATTEMPTS = 20
ADMIN_GROUP = "gpu-ledger-admin"
ADMIN_USER = os.environ.get("GPU_LEDGER_ADMIN_USER", "").strip()
LOG = logging.getLogger(__name__)


def session_cookie(token):
    expiry = "" if token else "; Max-Age=0"
    return f"{COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict{expiry}"


def authorized_admin_view(session, scope):
    if scope not in {"admin", "personal"}:
        raise ValueError("未知台账视图")
    return bool(session["admin"] and scope == "admin")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, endpoint, tls, auth_socket, collector, ca_der, crl_der, apple_profile,
                 tls_expires):
        self.origin = f"https://{endpoint[0]}:{endpoint[1]}"
        self.authority = self.origin.removeprefix("https://")
        self.tls = tls
        ca_der_pem = ssl.DER_cert_to_PEM_cert(ca_der).encode()
        issuer = sha256(ca_der).hexdigest()[:16]
        fingerprint = ":".join(sha256(ca_der).hexdigest().upper()[index:index + 2]
                                for index in range(0, 64, 2))
        apk_path = WEB / "gpu-ledger-app.apk"
        apk_bytes = apk_path.read_bytes() if apk_path.is_file() else None
        apk_sha256 = sha256(apk_bytes).hexdigest() if apk_bytes else "not-built"
        trust_page = ((WEB / "trust.html").read_text()
                      .replace("{{FINGERPRINT}}", fingerprint)
                      .replace("{{APK_SHA256}}", apk_sha256)
                      .replace("{{APK_HIDDEN}}", "" if apk_bytes else "hidden").encode())
        windows_bundle = BytesIO()
        with zipfile.ZipFile(windows_bundle, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("gpu-ledger-ca-windows.cer", ca_der)
            archive.writestr("安装说明.txt",
                             ("双击 gpu-ledger-ca-windows.cer，选择“安装证书”，"
                              "将证书放入“受信任的根证书颁发机构”。\r\n").encode("utf-8-sig"))
        self.public_assets = {
            f"/gpu-ledger-{issuer}.crl": (crl_der, "application/pkix-crl"),
            f"/gpu-ledger-ca-{issuer}.cer": (ca_der, "application/x-x509-ca-cert"),
            f"/gpu-ledger-ca-{issuer}.mobileconfig": (apple_profile, "application/x-apple-aspen-config"),
            "/gpu-ledger-ca.cer": (ca_der, "application/x-x509-ca-cert", "gpu-ledger-ca.cer"),
            "/gpu-ledger-ca.mobileconfig": (apple_profile, "application/x-apple-aspen-config"),
            "/gpu-ledger-ca-windows.cer": (ca_der, "application/x-x509-ca-cert",
                                             "gpu-ledger-ca-windows.cer"),
            "/gpu-ledger-ca-windows.zip": (windows_bundle.getvalue(), "application/zip",
                                             "gpu-ledger-ca-windows.zip"),
            "/gpu-ledger-ca-apple.mobileconfig": (apple_profile, "application/x-apple-aspen-config"),
            "/gpu-ledger-ca-linux.crt": (ca_der_pem, "application/x-x509-ca-cert",
                                           "gpu-ledger-ca-linux.crt"),
            "/gpu-ledger-ca-android.crt": (ca_der, "application/x-x509-ca-cert",
                                             "gpu-ledger-ca-android.crt"),
            "/trust": (trust_page, "text/html; charset=utf-8"),
            "/trust.css": ((WEB / "trust.css").read_bytes(), "text/css; charset=utf-8"),
        }
        if apk_bytes:
            self.public_assets["/gpu-ledger-app.apk"] = (
                apk_bytes, "application/vnd.android.package-archive", "GPU-Ledger-Android.apk")
        self.auth_socket = auth_socket
        self.sessions = {}
        self.session_lock = threading.Lock()
        self.auth_lock = threading.Lock()
        self.auth_attempts = {}
        self.collector = collector
        self.tls_expires = tls_expires
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.assets = {route: ((WEB / path).read_bytes(), content_type, cache)
                       for route, path, content_type, cache in (
                           ("/", "index.html", "text/html; charset=utf-8", "no-cache"),
                           ("/styles.css", "styles.css", "text/css; charset=utf-8",
                            "no-cache"),
                           ("/theme.js", "theme.js", "text/javascript; charset=utf-8",
                            "no-cache"),
                           ("/app.js", "app.js", "text/javascript; charset=utf-8",
                            "no-cache"),
                           ("/sw.js", "sw.js", "text/javascript; charset=utf-8", "no-cache"),
                           ("/manifest.webmanifest", "manifest.webmanifest", "application/manifest+json",
                            "no-cache"),
                           ("/icon-192.png", "icon-192.png", "image/png", "public, max-age=86400"),
                           ("/icon-512.png", "icon-512.png", "image/png", "public, max-age=86400"),
                           ("/apple-touch-icon.png", "apple-touch-icon.png", "image/png",
                            "public, max-age=86400"),
                       )}
        super().__init__(endpoint, Handler)

    def health_report(self):
        report = self.collector.health()
        report["apiVersion"] = 1
        remaining = max(0, int((self.tls_expires - datetime.now(timezone.utc)).total_seconds()))
        report["tls"] = {
            "expiresAt": self.tls_expires.isoformat(timespec="seconds"),
            "daysRemaining": remaining // 86400,
        }
        if remaining < 30 * 86400 and report["status"] == "ok":
            report["status"] = "degraded"
        return report

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            request.settimeout(6)
            try:

                if request.recv(1, socket.MSG_PEEK) == b"\x16":
                    request = self.tls.wrap_socket(request, server_side=True)
            except OSError:
                self.shutdown_request(request)
                return
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def allow_auth_attempt(self, address, username):
        now = time.monotonic()
        keys = (("pair", address, username), ("ip", address), ("user", username))
        limits = (AUTH_ATTEMPTS, AUTH_IP_ATTEMPTS, AUTH_USER_ATTEMPTS)
        with self.auth_lock:
            histories = []
            for key, limit in zip(keys, limits):
                attempts = self.auth_attempts.setdefault(key, deque())
                while attempts and attempts[0] <= now - AUTH_WINDOW:
                    attempts.popleft()
                if len(attempts) >= limit:
                    return False
                histories.append(attempts)
            for attempts in histories:
                attempts.append(now)
            if len(self.auth_attempts) > 512:
                for old_key, old_attempts in list(self.auth_attempts.items()):
                    while old_attempts and old_attempts[0] <= now - AUTH_WINDOW:
                        old_attempts.popleft()
                    if not old_attempts and old_key not in keys:
                        self.auth_attempts.pop(old_key, None)
        return True

    def verify_password(self, username, password):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(9)
            conn.connect(str(self.auth_socket))
            conn.sendall(username.encode() + b"\0" + password)
            conn.shutdown(socket.SHUT_WR)
            result = conn.recv(1)
        if result not in {b"Y", b"N"}:
            raise OSError("PAM 未能验证账户")
        return result == b"Y"

    def is_admin(self, username):
        if ADMIN_USER and username == ADMIN_USER:
            return True
        try:
            entry = pwd.getpwnam(username)
            groups = {grp.getgrgid(gid).gr_name
                      for gid in os.getgrouplist(username, entry.pw_gid)}
        except (KeyError, OSError):
            return False
        return ADMIN_GROUP in groups

    def start_session(self, username, admin=None):
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        if admin is None:
            admin = self.is_admin(username)
        with self.session_lock:
            self.sessions = {key: session for key, session in self.sessions.items()
                             if session["expires"] > now}
            self.sessions[token] = {"expires": now + SESSION_IDLE, "username": username,
                                    "admin": bool(admin)}
        return token

    def get_session(self, token):
        now = time.monotonic()
        with self.session_lock:
            session = self.sessions.get(token)
            return session if session and session["expires"] > now else None

    def touch_session(self, token):
        now = time.monotonic()
        with self.session_lock:
            session = self.sessions.get(token)
            if not session or session["expires"] <= now:
                return False
            session["expires"] = now + SESSION_IDLE
            return True

    def end_session(self, token):
        with self.session_lock:
            self.sessions.pop(token, None)


class Handler(BaseHTTPRequestHandler):
    server_version = "GPU-Ledger"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, _format, *args):
        pass

    def respond(self, status, content=b"", content_type="text/plain; charset=utf-8", cookie=None,
                location=None, cache="no-store", download_name=None):
        etag = f'"{sha256(content).hexdigest()[:32]}"' if cache != "no-store" else None
        if cache != "no-store" and self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                             "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            return
        compressed = False
        compressible = (content_type.startswith(("text/", "application/json", "application/javascript",
                                                  "application/manifest+json", "image/svg+xml")))
        if (len(content) > 1024 and compressible
                and "gzip" in self.headers.get("Accept-Encoding", "")):
            content = gzip.compress(content, compresslevel=4)
            compressed = True
        self.send_response(status)
        if compressed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        if etag:
            self.send_header("ETag", etag)
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                         "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if location:
            self.send_header("Location", location)
        self.end_headers()
        if self.command != "HEAD" and content:
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLError):
                return

    def valid_host(self):
        return self.headers.get("Host") == self.server.authority

    def session_token(self):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        return jar[COOKIE].value if COOKIE in jar else None

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        public_asset = (self.server.public_assets["/trust"]
                        if path == "/" and not isinstance(self.request, ssl.SSLSocket)
                        else self.server.public_assets.get(path))
        if public_asset:
            content, content_type, *metadata = public_asset
            filename = metadata[0] if metadata else None
            self.respond(HTTPStatus.OK, content, content_type, cache="no-cache",
                         download_name=filename)
            return
        if not self.valid_host():
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(self.request, ssl.SSLSocket):
            self.respond(HTTPStatus.NOT_FOUND)
            return
        if path in self.server.assets:
            content, content_type, cache = self.server.assets[path]
            self.respond(HTTPStatus.OK, content, content_type, cache=cache)
        elif path == "/healthz":
            health = self.server.health_report()
            status = HTTPStatus.OK if health["ready"] else HTTPStatus.SERVICE_UNAVAILABLE
            self.respond(status, ("ok\n" if health["status"] == "ok" else "degraded\n").encode())
        elif path == "/api/v1/health":
            health = self.server.health_report()
            status = HTTPStatus.OK if health["ready"] else HTTPStatus.SERVICE_UNAVAILABLE
            self.respond(status, json.dumps(health, separators=(",", ":")).encode(),
                         "application/json; charset=utf-8", cache="no-store")
        elif path == "/api/v1/history":
            session = self.server.get_session(self.session_token())
            if not session:
                self.respond(HTTPStatus.UNAUTHORIZED)
                return
            current_query = parse_qs(url.query, keep_blank_values=True)
            try:
                hours = int(current_query.get("hours", ["24"])[0])
                scope = current_query.get("scope", ["admin"])[0]
                admin_view = authorized_admin_view(session, scope)
            except ValueError:
                self.respond(HTTPStatus.BAD_REQUEST)
                return
            if not 3 <= hours <= 120:
                self.respond(HTTPStatus.BAD_REQUEST)
                return
            try:
                allowed = set(NODES) if admin_view else set(partition_nodes(session["username"]))
            except (KeyError, OSError):
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE)
                return
            requested = current_query.get("node", ["my-resources"])[0]
            if requested == "my-resources":
                selected = set(allowed)
            elif requested in allowed:
                selected = {requested}
            else:
                self.respond(HTTPStatus.FORBIDDEN)
                return
            try:
                bucket_seconds, series = self.server.collector.history_range(hours, selected)
            except (OSError, ValueError) as exc:
                LOG.warning("读取历史归档失败：%s", exc)
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE)
                return
            if requested == "my-resources":
                merged = {}
                for points in series.values():
                    for point in points:
                        bucket = point["at"]
                        current = merged.setdefault(bucket, {"at": bucket, "cpu": [], "memory": [], "gpu": []})
                        for source, target in (("cpuPct", "cpu"), ("memoryPct", "memory"), ("gpuPct", "gpu")):
                            if point[source] is not None:
                                current[target].append(point[source])
                points = [
                    {"at": point["at"],
                     "cpuPct": round(sum(point["cpu"]) / len(point["cpu"]), 1) if point["cpu"] else None,
                     "memoryPct": round(sum(point["memory"]) / len(point["memory"]), 1)
                     if point["memory"] else None,
                     "gpuPct": round(sum(point["gpu"]) / len(point["gpu"]), 1) if point["gpu"] else None}
                    for point in (merged[key] for key in sorted(merged))
                ]
            else:
                points = series.get(requested, [])
            payload = {"apiVersion": 1, "hours": hours, "bucketSeconds": bucket_seconds, "points": points}
            self.respond(HTTPStatus.OK, json.dumps(payload, separators=(",", ":")).encode(),
                         "application/json; charset=utf-8", cache="no-store")
        elif path == "/api/v1/ledger":
            session = self.server.get_session(self.session_token())
            if not session:
                self.respond(HTTPStatus.UNAUTHORIZED)
                return
            if self.command == "HEAD":
                self.respond(HTTPStatus.OK, content_type="application/json")
                return
            current_query = parse_qs(url.query, keep_blank_values=True)
            history = current_query.get("history", [None])[0]
            scope = current_query.get("scope", ["admin"])[0]
            try:
                admin_view = authorized_admin_view(session, scope)
            except ValueError:
                self.respond(HTTPStatus.BAD_REQUEST)
                return
            if history == "all":
                history_filter = {}
            elif history is not None:
                self.respond(HTTPStatus.BAD_REQUEST)
                return
            else:
                history_filter = {}
                for key, values in current_query.items():
                    if not key.startswith("history_"):
                        continue
                    node = key.removeprefix("history_")
                    value = values[0]
                    if not re.fullmatch(r"[a-z0-9_-]{1,32}", node):
                        self.respond(HTTPStatus.BAD_REQUEST)
                        return
                    if value == "all":
                        history_filter[node] = ""
                    elif value is not None and re.fullmatch(r"[0-9T:+.\-]{10,35}", value):
                        history_filter[node] = value
                    elif value is not None:
                        self.respond(HTTPStatus.BAD_REQUEST)
                        return
                if not history_filter:
                    history_filter = None
            report = self.server.collector.view(
                history_filter, username=session["username"], admin=admin_view)
            report["viewer"]["canAdmin"] = bool(session["admin"])
            report["viewer"]["scope"] = "admin" if admin_view else "personal"
            health = self.server.health_report()
            report["health"] = {
                "status": health["status"],
                "ready": health["ready"],
                "queue": health["queue"],
                "slurm": health["slurm"],
                "storagePressure": health["storagePressure"],
                "tls": health["tls"],
                "warningCount": sum(len(item["warnings"]) for item in health["nodes"].values()),
            }
            payload = json.dumps(report, separators=(",", ":"), ensure_ascii=False).encode()
            self.respond(HTTPStatus.OK, payload, "application/json; charset=utf-8")
        else:
            self.respond(HTTPStatus.NOT_FOUND)

    do_HEAD = do_GET

    def do_POST(self):
        origin = self.headers.get("Origin")
        if not isinstance(self.request, ssl.SSLSocket) or not self.valid_host() or (origin and origin != self.server.origin):
            self.respond(HTTPStatus.FORBIDDEN)
            return
        if self.path == "/api/v1/logout":
            token = self.session_token()
            session = self.server.get_session(token)
            if session:
                LOG.info("用户 %s 已退出台账（来源 %s）", session["username"], self.client_address[0])
            self.server.end_session(token)
            self.respond(HTTPStatus.NO_CONTENT, cookie=session_cookie(""))
            return
        if self.path == "/api/v1/activity":
            if not self.server.touch_session(self.session_token()):
                self.respond(HTTPStatus.UNAUTHORIZED)
                return
            self.respond(HTTPStatus.NO_CONTENT)
            return
        if self.path != "/login":
            self.respond(HTTPStatus.NOT_FOUND)
            return
        length = self.headers.get("Content-Length", "")
        if (not length.isascii() or not length.isdecimal() or len(length) > 4
                or not 0 < int(length) <= 4096
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        try:
            data = parse_qs(self.rfile.read(int(length)).decode("ascii"), errors="strict", max_num_fields=2)
            username = data.get("username", [""])[0]
            password = data.get("password", [""])[0].encode()
        except (ValueError, OSError):
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", username)
                or not 0 < len(password) <= MAX_PASSWORD_BYTES or b"\0" in password):
            self.respond(HTTPStatus.SEE_OTHER, location="/?login=invalid")
            return
        if not self.server.allow_auth_attempt(self.client_address[0], username):
            LOG.warning("登录尝试过于频繁：%s（来源 %s）", username, self.client_address[0])
            self.respond(HTTPStatus.SEE_OTHER, location="/?login=limited")
            return
        try:
            if not self.server.verify_password(username, password):
                LOG.warning("登录失败：%s（来源 %s）", username, self.client_address[0])
                self.respond(HTTPStatus.SEE_OTHER, location="/?login=invalid")
                return
        except OSError as exc:
            LOG.warning("台账登录服务暂不可用：%s（用户 %s，来源 %s）",
                        exc, username, self.client_address[0])
            self.respond(HTTPStatus.SEE_OTHER, location="/?login=unavailable")
            return
        self.server.end_session(self.session_token())
        is_admin = self.server.is_admin(username)
        cookie = session_cookie(self.server.start_session(username, is_admin))
        role = "管理员" if is_admin else "用户"
        LOG.info("%s %s 已登录台账（来源 %s）", role, username, self.client_address[0])
        self.respond(HTTPStatus.SEE_OTHER, location="/", cookie=cookie)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--auth-socket", required=True, type=Path)
    args = parser.parse_args()
    socket.inet_aton(args.bind)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    os.umask(0o077)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(args.config / "tls.crt", args.config / "tls.key")
    tls_not_after = ssl._ssl._test_decode_cert(str(args.config / "tls.crt"))["notAfter"]
    tls_expires = datetime.strptime(tls_not_after, "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=timezone.utc)
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    collector = Collector(args.state)
    ca_der = (args.config / "gpu-ledger-ca.cer").read_bytes()
    apple_profile = (args.config / "gpu-ledger-ca.mobileconfig").read_bytes()
    crl_der = (args.config / "tls.crl").read_bytes()
    with Server((args.bind, args.port), tls, args.auth_socket, collector, ca_der, crl_der,
                apple_profile, tls_expires) as server:
        threading.Thread(target=collector.run, name="ledger-sampler", daemon=True).start()
        LOG.info("台账入口 %s", server.origin)
        server.serve_forever()


if __name__ == "__main__":
    main()
