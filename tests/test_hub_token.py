"""Hub 令牌方式：登录不再存令牌、取令牌走 Hub（带缓存）、409 提示重新登录、迁移清空旧令牌。"""
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 独立临时库，不碰仓库里的 chatlogger.db
temp_dir = tempfile.mkdtemp(prefix="chatlogger_hub_test_")
os.environ["DB_PATH"] = os.path.join(temp_dir, "test_chatlogger.db")
os.environ["LOCAL_CACHE_DIR"] = os.path.join(temp_dir, "test_cache")

from config import Config  # noqa: E402
Config.DB_PATH = os.environ["DB_PATH"]
Config.LOCAL_CACHE_DIR = os.environ["LOCAL_CACHE_DIR"]

import models  # noqa: E402
import feishu  # noqa: E402
from feishu import FeishuClient, ReloginRequired  # noqa: E402
import app as app_module  # noqa: E402


def _clear_token_cache():
    feishu._token_cache.clear()
    feishu._token_fetch_locks.clear()


class HubTokenMigrationTest(unittest.TestCase):
    def setUp(self):
        models.init_db()

    def test_init_db_clears_legacy_token_columns(self):
        """迁移：旧版写入的令牌列被清空，且重复执行幂等"""
        conn = models.get_db()
        conn.execute(
            "INSERT INTO users (open_id, name, access_token, refresh_token,"
            " token_expires_at, refresh_expires_at) VALUES (?,?,?,?,?,?)",
            ("ou_legacy_tok", "旧用户", "leak_access", "leak_refresh", 1.0, 2.0))
        conn.commit()
        conn.close()

        models.init_db()
        user = models.get_user(models.get_or_create_user("ou_legacy_tok", "旧用户")["id"])
        self.assertIsNone(user["access_token"])
        self.assertIsNone(user["refresh_token"])
        self.assertIsNone(user["token_expires_at"])
        self.assertIsNone(user["refresh_expires_at"])

        # 幂等：再跑一次不报错
        models.init_db()

    def test_login_flow_does_not_persist_tokens(self):
        """登录回调：Hub 换回身份后数据库四列为空，session 已建立"""
        token_data = {"open_id": "ou_login_new", "name": "新登录", "access_token": "tok-from-hub"}
        client = app_module.app.test_client()
        # 回调必须带发起登录时存进会话的随机 state
        with client.session_transaction() as sess:
            sess["oauth_state"] = "state-for-hub-token-test"
        with patch.object(FeishuClient, "exchange_code_for_token", return_value=token_data):
            resp = client.get("/auth/callback?auth_code=abc&state=state-for-hub-token-test")
        self.assertEqual(resp.status_code, 302)
        user = models.get_user(models.get_or_create_user("ou_login_new", "新登录")["id"])
        self.assertEqual(user["name"], "新登录")
        self.assertIsNone(user["access_token"])
        self.assertIsNone(user["refresh_token"])
        self.assertIsNone(user["token_expires_at"])
        self.assertIsNone(user["refresh_expires_at"])


class HubTokenFetchTest(unittest.TestCase):
    def setUp(self):
        _clear_token_cache()
        self.hub_calls = []

    def tearDown(self):
        _clear_token_cache()

    def _mock_hub(self, responses):
        def fake_post(url, json=None, timeout=None):
            class R:
                def __init__(self, status_code, payload):
                    self.status_code = status_code
                    self._payload = payload

                def json(self):
                    return self._payload
            self.hub_calls.append(json)
            status, payload = responses[len(self.hub_calls) - 1] if len(self.hub_calls) <= len(responses) else responses[-1]
            return R(status, payload)
        return fake_post

    def test_fetch_token_from_hub_and_process_cache(self):
        """同步时向 Hub 取令牌；短时间内第二次不再请求（缓存生效）"""
        with patch("feishu.requests.post",
                   side_effect=self._mock_hub([(200, {"access_token": "tok-A", "expires_in": 7200})])):
            self.assertEqual(feishu.get_user_access_token("ou_hub_cache"), "tok-A")
            self.assertEqual(feishu.get_user_access_token("ou_hub_cache"), "tok-A")
        self.assertEqual(len(self.hub_calls), 1)
        self.assertEqual(self.hub_calls[0]["open_id"], "ou_hub_cache")

    def test_expiry_margin_refetches(self):
        """缓存里的令牌快过期（300 秒内）时重新向 Hub 取"""
        with patch("feishu.requests.post",
                   side_effect=self._mock_hub([(200, {"access_token": "tok-A", "expires_in": 7200}),
                                                (200, {"access_token": "tok-B", "expires_in": 7200})])):
            feishu.get_user_access_token("ou_hub_margin")
            feishu._token_cache["ou_hub_margin"]["expires_at"] = time.time() + 100
            self.assertEqual(feishu.get_user_access_token("ou_hub_margin"), "tok-B")
        self.assertEqual(len(self.hub_calls), 2)

    def test_hub_409_raises_relogin_required(self):
        """Hub 返回 409 authorization_required 时抛 ReloginRequired"""
        with patch("feishu.requests.post",
                   side_effect=self._mock_hub([(409, {"detail": {"code": "authorization_required"}})])):
            with self.assertRaises(ReloginRequired) as ctx:
                feishu.get_user_access_token("ou_hub_409")
        self.assertIn("请重新登录", str(ctx.exception))

    def test_relogin_required_maps_to_friendly_sync_error(self):
        """同步线程取令牌遇 ReloginRequired 时，进度提示「请重新登录」"""
        chat_id = "oc_hub_relogin"
        models.init_db()
        user = models.get_or_create_user("ou_sync_relogin", "重登用户")
        models.add_chat(user["id"], chat_id, chat_name="重登测试群", local_cache=1)

        client = MagicMock()
        client.get_chat_info.return_value = {"name": "重登测试群"}
        client.list_all_messages.side_effect = ReloginRequired("飞书授权已失效，请重新登录")
        with patch.object(app_module, "build_feishu_client", return_value=client):
            app_module._run_sync(user["id"], chat_id)

        progress = app_module._get_progress(chat_id)
        self.assertEqual(progress["stage"], "error")
        self.assertIn("请重新登录", progress["error"])
        self.assertEqual(progress["error_type"], "auth_invalid")

    def test_client_constructs_by_open_id(self):
        """FeishuClient 按 open_id 构造，_headers 用模块级取令牌"""
        with patch("feishu.requests.post",
                   side_effect=self._mock_hub([(200, {"access_token": "tok-C", "expires_in": 7200})])):
            c = FeishuClient(open_id="ou_client_new")
            self.assertEqual(c._headers()["Authorization"], "Bearer tok-C")


if __name__ == "__main__":
    unittest.main()
