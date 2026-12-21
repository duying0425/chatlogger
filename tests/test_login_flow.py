"""登录入口经 Hub：state 校验、未登录首页跳 Hub、退出链路。"""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "login_flow_test.db"))

import models  # noqa: E402
from config import Config  # noqa: E402
from app import app  # noqa: E402

HUB_URL = "https://hub.test"
CLIENT_ID = "chatlogger-test"


class LoginFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        models.init_db()

    def setUp(self):
        self.client = app.test_client()

    @patch.object(Config, "HUB_URL", HUB_URL)
    @patch.object(Config, "HUB_CLIENT_ID", CLIENT_ID)
    def test_anonymous_index_redirects_to_hub_with_matching_state(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 302)
        loc = resp.headers["Location"]
        self.assertTrue(loc.startswith(HUB_URL + "/hub/authorize?"), loc)
        query = parse_qs(urlsplit(loc).query)
        self.assertEqual(query["client_id"], [CLIENT_ID])
        state = query["state"][0]
        self.assertTrue(state)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("oauth_state"), state)

    @patch.object(Config, "HUB_URL", HUB_URL)
    @patch.object(Config, "HUB_CLIENT_ID", CLIENT_ID)
    def test_callback_rejects_missing_or_wrong_state(self):
        with self.client.session_transaction() as sess:
            sess["oauth_state"] = "expected-state"
        for url in ("/auth/callback?auth_code=c",
                    "/auth/callback?auth_code=c&state=wrong",
                    "/auth/callback?auth_code=c&state="):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 400, url)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("oauth_state"), "expected-state")  # 拒绝时不消耗

    @patch.object(Config, "HUB_URL", HUB_URL)
    @patch.object(Config, "HUB_CLIENT_ID", CLIENT_ID)
    def test_callback_with_valid_state_logs_in_and_consumes_state(self):
        with self.client.session_transaction() as sess:
            sess["oauth_state"] = "valid-state"
        with patch("app.FeishuClient.exchange_code_for_token",
                   return_value={"access_token": "at", "open_id": "ou_login_flow",
                                 "name": "登录测试"}):
            resp = self.client.get("/auth/callback?auth_code=c&state=valid-state")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/")
        with self.client.session_transaction() as sess:
            self.assertIn("user_id", sess)
            self.assertIsNone(sess.get("oauth_state"))  # 用后即焚
        # 已登录：首页是应用页面，不再跳登录
        self.assertEqual(self.client.get("/").status_code, 200)

    @patch.object(Config, "HUB_URL", HUB_URL)
    @patch.object(Config, "HUB_CLIENT_ID", CLIENT_ID)
    def test_logout_clears_session_and_goes_to_hub_logout(self):
        user = models.get_or_create_user("ou_login_flow_out", "退出测试")
        with self.client.session_transaction() as sess:
            sess["user_id"] = user["id"]
        resp = self.client.get("/auth/logout")
        self.assertEqual(resp.status_code, 302)
        loc = resp.headers["Location"]
        self.assertTrue(loc.startswith(HUB_URL + "/hub/logout?"), loc)
        query = parse_qs(urlsplit(loc).query)
        self.assertEqual(query["client_id"], [CLIENT_ID])
        with self.client.session_transaction() as sess:
            self.assertIsNone(sess.get("user_id"))

    @patch.object(Config, "HUB_URL", HUB_URL)
    @patch.object(Config, "HUB_CLIENT_ID", CLIENT_ID)
    def test_index_after_logout_shows_login_page_without_auto_redirect(self):
        # 模拟 Hub 作废会话后跳回 logout_uri（/?out=1）：显示登录页，不自动跳 Hub
        resp = self.client.get("/?out=1")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Location", resp.headers)
        text = resp.get_data(as_text=True)
        self.assertIn("飞书登录", text)
        # 登录页上的按钮同样带一次性 state
        with self.client.session_transaction() as sess:
            self.assertTrue(sess.get("oauth_state"))


if __name__ == "__main__":
    unittest.main()
