"""
Vercel Serverless Function: Admin Authentication & Security Gate
Validates configured admin credentials using PBKDF2-SHA256
and cryptographically signed session tokens.
"""

from http.server import BaseHTTPRequestHandler
import json
import hashlib
import hmac
import time
import secrets
import os
import re

# Server-side parameters; missing/malformed configuration keeps the endpoint closed.
PBKDF2_ROUNDS = 600_000
FAILED_ATTEMPTS = {}


def configuration():
    verifier = os.getenv("ADMIN_PASSWORD_VERIFIER", "")
    signing = os.getenv("ADMIN_SESSION_SECRET", "")
    if not re.fullmatch(r"[a-f0-9]{32}\$[a-f0-9]{64}", verifier):
        return None
    if not re.fullmatch(r"[a-f0-9]{64}", signing) or len(set(signing)) < 8:
        return None
    salt, digest = verifier.split("$")
    return bytes.fromhex(salt), bytes.fromhex(digest), bytes.fromhex(signing)


def verify_password(pwd, config):
    if not isinstance(pwd, str) or not 16 <= len(pwd) <= 256:
        return False
    salt, expected, _ = config
    try:
        actual = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt, PBKDF2_ROUNDS)
    except UnicodeError:
        return False
    return hmac.compare_digest(expected, actual)


def generate_session_token(client_ip, signing_key):
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    message = f"native-admin-v2:{client_ip}:{timestamp}:{nonce}".encode("utf-8")
    signature = hmac.new(signing_key, message, hashlib.sha256).hexdigest()
    return f"{timestamp}.{nonce}.{signature}"


def verify_session_token(token, client_ip, max_age=3600):
    config = configuration()
    if config is None or not isinstance(token, str):
        return False
    if not re.fullmatch(r"[0-9]{1,12}\.[a-f0-9]{32}\.[a-f0-9]{64}", token):
        return False
    timestamp_str, nonce, signature = token.split(".")
    if not 0 <= time.time() - int(timestamp_str) < max_age:
        return False
    message = f"native-admin-v2:{client_ip}:{timestamp_str}:{nonce}".encode("utf-8")
    expected = hmac.new(config[2], message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_POST(self):
        configured = configuration()
        if configured is None:
            return self._send_json(503, {"authorized": False, "error": "Admin login unavailable"})
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
            return self._send_json(403, {"authorized": False})
        # Vercel sets its own trusted client IP; fall back to the socket peer.
        client_ip = self.headers.get("x-vercel-forwarded-for", self.client_address[0])[:80]
        now = time.time()
        for key in tuple(FAILED_ATTEMPTS):
            if FAILED_ATTEMPTS[key]["expires"] <= now:
                FAILED_ATTEMPTS.pop(key, None)
        if len(FAILED_ATTEMPTS) >= 128 and client_ip not in FAILED_ATTEMPTS:
            return self._send_json(429, {"authorized": False})

        # Check IP lockout (Brute-force protection)
        ip_state = FAILED_ATTEMPTS.get(client_ip, {"count": 0, "lockout_until": 0})
        if ip_state["lockout_until"] > now:
            wait_sec = int(ip_state["lockout_until"] - now)
            return self._send_json(429, {
                "error": "Too Many Requests",
                "message": f"Доступ временно заблокирован на {wait_sec} сек. из-за множества неверных попыток.",
                "retry_after": wait_sec
            })

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send_json(400, {"error": "Invalid request body"})
        if not 0 < content_length <= 4096:
            return self._send_json(400, {"error": "Invalid request body"})

        try:
            body = self.rfile.read(content_length)
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "JSON parse error"})

        password = payload.get("password") if isinstance(payload, dict) else None
        if not isinstance(password, str) or not password:
            return self._send_json(400, {"error": "Password required"})

        if verify_password(password, configured):
            # Reset failed attempts
            FAILED_ATTEMPTS.pop(client_ip, None)
            session_token = generate_session_token(client_ip, configured[2])
            return self._send_json(200, {
                "authorized": True,
                "token": session_token,
                "expires_in": 3600
            })
        else:
            # Record failed attempt with progressive delay
            count = ip_state["count"] + 1
            lockout_until = 0
            if count >= 5:
                lockout_until = now + 900  # 15 minutes lockout
            elif count >= 3:
                lockout_until = now + 30   # 30 seconds delay

            FAILED_ATTEMPTS[client_ip] = {
                "count": count,
                "lockout_until": lockout_until,
                "expires": now + 900
            }

            return self._send_json(401, {
                "authorized": False,
                "error": "Invalid password",
                "attempts_left": max(0, 5 - count)
            })
