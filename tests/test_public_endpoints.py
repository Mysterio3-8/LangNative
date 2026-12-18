"""Regression checks for server-side administration and public responses."""
import ast
import asyncio
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


admin = load("native_admin_test", "api/admin-auth.py")
reviews = load("native_reviews_test", "api/reviews.py")


def admin_reply(payload, extra=None):
    raw = json.dumps(payload).encode()

    class Handler(admin.handler):
        def __init__(self):
            self.headers = {"Content-Length": str(len(raw)), **(extra or {})}
            self.client_address = ("127.0.0.1", 1)
            self.rfile = io.BytesIO(raw)

        def _send_json(self, status, data):
            return status, data

    return Handler().do_POST()


class AdminTests(unittest.TestCase):
    def setUp(self):
        admin.FAILED_ATTEMPTS.clear()

    def test_missing_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(admin_reply({"password": "fixture"})[0], 503)
            self.assertFalse(admin.verify_session_token("not-a-token", "127.0.0.1"))

    def test_configured_format_and_session_binding(self):
        phrase = "test fixture for server credentials"
        salt = bytes(range(16))
        digest = hashlib.pbkdf2_hmac("sha256", phrase.encode(), salt, admin.PBKDF2_ROUNDS)
        settings = {"ADMIN_PASSWORD_VERIFIER": salt.hex() + "$" + digest.hex(),
                    "ADMIN_SESSION_SECRET": bytes(range(32)).hex()}
        with patch.dict(os.environ, settings, clear=True):
            rc, data = admin_reply({"password": phrase})
            self.assertEqual(rc, 200)
            self.assertEqual(set(data), {"authorized", "token", "expires_in"})
            self.assertTrue(admin.verify_session_token(data["token"], "127.0.0.1"))
            self.assertFalse(admin.verify_session_token(data["token"], "127.0.0.2"))
            self.assertEqual(admin_reply({"password": phrase}, {"Sec-Fetch-Site": "cross-site"})[0], 403)
            self.assertEqual(admin_reply({"password": "wrong"})[0], 401)


FIXTURE = [
    {"id": "approved", "status": "approved", "name": "Student", "contact": "private",
     "text": "Public review", "internal": "private", "rating": 5},
    {"id": "pending", "status": "pending", "name": "Pending", "contact": "private"},
]


class PublicReviewTests(unittest.TestCase):
    def test_serverless_returns_only_allowed_fields(self):
        class Handler(reviews.handler):
            def __init__(self):
                pass

            def _send_json(self, status, payload):
                return status, payload

        fixture_path = unittest.mock.Mock()
        fixture_path.exists.return_value = True
        with patch.object(reviews, "REVIEWS_FILE", fixture_path), patch(
            "builtins.open", unittest.mock.mock_open(read_data=json.dumps(FIXTURE))
        ):
            status, data = Handler().do_GET()
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in data], ["approved"])
        self.assertNotIn("contact", data[0])
        self.assertNotIn("internal", data[0])

    def test_fastapi_projection_even_if_legacy_flag_is_set(self):
        source = (ROOT / "create_payment.py").read_text(encoding="utf-8")
        module = ast.parse(source)
        fn = next(x for x in module.body if isinstance(x, ast.AsyncFunctionDef) and x.name == "get_reviews")
        fn.decorator_list = []
        mocked_path = unittest.mock.MagicMock()
        fixture_path = mocked_path.return_value.resolve.return_value.parent.__truediv__.return_value.__truediv__.return_value
        fixture_path.is_file.return_value = True
        fixture_path.read_text.return_value = json.dumps(FIXTURE)
        namespace = {"Path": mocked_path, "__file__": str(ROOT / "create_payment.py")}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "<review-function>", "exec"), namespace)
        data = asyncio.run(namespace["get_reviews"](all_status=True))
        self.assertEqual([r["id"] for r in data], ["approved"])
        self.assertNotIn("contact", data[0])
        self.assertNotIn("internal", data[0])
