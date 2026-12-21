"""网页登录：登录后 Cookie 带过期时间、每次访问顺延。"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "session_cookie_test.db"))

import models  # noqa: E402
from config import Config  # noqa: E402
from app import app  # noqa: E402

DAY = 86400


def _session_cookie(resp):
    for header in resp.headers.getlist("Set-Cookie"):
        if header.startswith(app.config["SESSION_COOKIE_NAME"] + "="):
            return header
    return None


def _expires(header):
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name.lower() == "expires":
            return parsedate_to_datetime(value)
    return None


class SessionCookieTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        models.init_db()

    def setUp(self):
        self.client = app.test_client()

    def _login(self, open_id, expires_in=7200, refresh_expires_in=7 * DAY):
        user = models.get_or_create_user(open_id, "Cookie 测试")
        models.update_user_tokens(user["id"], "test_access", "test_refresh", expires_in, refresh_expires_in)
        with self.client.session_transaction() as sess:
            sess["user_id"] = user["id"]
        return user

    def test_logged_in_session_gets_expiry(self):
        self._login("ou_cookie_test_expiry")
        resp = self.client.get("/api/chats")
        self.assertEqual(resp.status_code, 200)
        expires = _expires(_session_cookie(resp))
        self.assertIsNotNone(expires, "会话 Cookie 应带过期时间，关掉浏览器才不会掉线")
        left = expires - datetime.now(timezone.utc)
        self.assertGreater(left, timedelta(days=Config.SESSION_DAYS) - timedelta(minutes=5))
        self.assertLessEqual(left, timedelta(days=Config.SESSION_DAYS) + timedelta(minutes=1))

    def test_each_visit_extends_expiry(self):
        self._login("ou_cookie_test_extend")
        first = _expires(_session_cookie(self.client.get("/api/chats")))
        second = _session_cookie(self.client.get("/api/chats"))
        self.assertIsNotNone(second, "持久会话每次访问都要重新下发，有效期才会顺延")
        self.assertGreaterEqual(_expires(second), first)

    def test_anonymous_visit_sets_no_cookie(self):
        resp = self.client.get("/api/chats")
        self.assertEqual(resp.status_code, 401)
        self.assertIsNone(_session_cookie(resp))

    def test_logout_clears_cookie(self):
        self._login("ou_cookie_test_logout")
        self.client.get("/api/chats")
        header = _session_cookie(self.client.get("/auth/logout"))
        self.assertIsNotNone(header)
        self.assertLess(_expires(header), datetime.now(timezone.utc), "退出登录要让浏览器删掉 Cookie")


if __name__ == "__main__":
    unittest.main()
