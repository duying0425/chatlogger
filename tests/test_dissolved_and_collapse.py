import os
import sys
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import models
from app import app, _get_progress, _run_sync


class DissolvedAndCollapseTestSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        models.init_db()

    def setUp(self):
        self.client = app.test_client()
        self.user = models.get_or_create_user("ou_dissolved_user_001", "解散测试用户")
        models.update_user_tokens(
            self.user["id"],
            access_token="test_access_token",
            refresh_token="test_refresh_token",
            expires_in=7200,
            refresh_expires_in=2592000,
        )

    def test_01_models_chat_status_and_sync_completed(self):
        """测试 models 中 chat_status 与 sync_completed 字段的增删改查"""
        chat_id = "oc_test_status_01"
        models.add_chat(self.user["id"], chat_id, chat_name="状态测试群", chat_status="dissolved_save")
        chat = models.get_chat(self.user["id"], chat_id)
        self.assertIsNotNone(chat)
        self.assertEqual(chat.get("chat_status"), "dissolved_save")
        self.assertEqual(chat.get("sync_completed"), 0)

        models.update_chat_status(self.user["id"], chat_id, "normal")
        chat = models.get_chat(self.user["id"], chat_id)
        self.assertEqual(chat.get("chat_status"), "normal")

        models.update_chat_sync_completed(self.user["id"], chat_id, 1)
        chat = models.get_chat(self.user["id"], chat_id)
        self.assertEqual(chat.get("sync_completed"), 1)

    def test_02_save_user_chats_cache_cascades_status(self):
        """测试 save_user_chats_cache 刷新缓存时，能级联更新 chats 表中群聊的 chat_status"""
        chat_id = "oc_test_cascade_02"
        models.add_chat(self.user["id"], chat_id, chat_name="级联群", chat_status="normal")
        chat_before = models.get_chat(self.user["id"], chat_id)
        self.assertEqual(chat_before.get("chat_status"), "normal")

        # 飞书拉取下来的缓存带有 dissolved_save
        cache_data = [{
            "chat_id": chat_id,
            "name": "级联群已解散",
            "chat_status": "dissolved_save",
        }]
        models.save_user_chats_cache(self.user["id"], cache_data)

        chat_after = models.get_chat(self.user["id"], chat_id)
        self.assertEqual(chat_after.get("chat_status"), "dissolved_save")

    @patch("app.get_feishu_client")
    def test_03_api_chat_stats_skips_dissolved_archived(self, mock_get_client):
        """已解散且归档完毕的群聊，/api/chat_stats 默认免调用飞书 API 直接返回已存统计"""
        chat_id = "oc_test_skip_api_03"
        models.add_chat(self.user["id"], chat_id, chat_name="免调用已解散群", chat_status="dissolved_save")
        models.update_chat_sync_status(self.user["id"], chat_id, last_position=88, record_count=88)
        models.update_chat_sync_completed(self.user["id"], chat_id, 1)

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user["id"]

        resp = self.client.get(f"/api/chat_stats/{chat_id}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get("ok"))
        self.assertTrue(data.get("is_dissolved_archived"))
        self.assertEqual(data.get("badge_text"), "已解散·已归档")
        self.assertEqual(data.get("synced"), 88)
        self.assertEqual(data.get("pending"), 0)
        # 验证没有调用远程 get_chat_latest_meta
        mock_client.get_chat_latest_meta.assert_not_called()

    @patch("app.get_feishu_client")
    def test_04_api_chat_stats_force_fetches_meta(self, mock_get_client):
        """当使用 force=1 时，即使已解散且归档，依然调用飞书 API 检查"""
        chat_id = "oc_test_force_api_04"
        models.add_chat(self.user["id"], chat_id, chat_name="强制刷新群", chat_status="dissolved_save")
        models.update_chat_sync_status(self.user["id"], chat_id, last_position=60, record_count=60)
        models.update_chat_sync_completed(self.user["id"], chat_id, 1)

        mock_client = MagicMock()
        mock_client.get_chat_latest_meta.return_value = {"total": 60, "latest_create_time": 1700000000000}
        mock_get_client.return_value = mock_client

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user["id"]

        resp = self.client.get(f"/api/chat_stats/{chat_id}?force=1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get("ok"))
        mock_client.get_chat_latest_meta.assert_called_once_with(chat_id)

    @patch("threading.Thread")
    @patch("app.get_feishu_client")
    def test_05_api_sync_all_skips_dissolved_archived(self, mock_get_client, mock_thread):
        """全部同步时自动跳过已解散且归档完整的群聊"""
        user_sync_all = models.get_or_create_user("ou_sync_all_user_002", "全部同步测试用户")
        cid_normal = "oc_sync_normal_05"
        cid_dissolved = "oc_sync_dissolved_05"

        models.add_chat(user_sync_all["id"], cid_normal, chat_name="正常群", chat_status="normal")
        models.add_chat(user_sync_all["id"], cid_dissolved, chat_name="已解散归档群", chat_status="dissolved_save")
        models.update_chat_sync_status(user_sync_all["id"], cid_dissolved, last_position=30, record_count=30)
        models.update_chat_sync_completed(user_sync_all["id"], cid_dissolved, 1)

        mock_get_client.return_value = MagicMock()

        with self.client.session_transaction() as sess:
            sess["user_id"] = user_sync_all["id"]

        resp = self.client.post("/api/sync_all", json={})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get("ok"))
        self.assertIn(cid_normal, data.get("started", []))
        self.assertNotIn(cid_dissolved, data.get("started", []))

    @patch("app.FeishuClient")
    def test_06_run_sync_updates_sync_completed_and_status(self, mock_client_cls):
        """测试同步完成后成功标记 sync_completed=1，并更新群状态"""
        chat_id = "oc_run_sync_completed_06"
        models.add_chat(self.user["id"], chat_id, chat_name="完成同步测试群", chat_status="normal")

        mock_client = MagicMock()
        mock_client.get_chat_info.return_value = {"name": "完成同步测试群", "chat_status": "dissolved_save"}
        mock_client.list_all_messages.return_value = []
        mock_client_cls.return_value = mock_client

        _run_sync(self.user["id"], chat_id)

        chat = models.get_chat(self.user["id"], chat_id)
        self.assertEqual(chat.get("chat_status"), "dissolved_save")
        self.assertEqual(chat.get("sync_completed"), 1)

    def test_07_html_rendered_collapse_and_archived_elements(self):
        """测试首页 HTML 渲染包含全部折叠/展开、折叠按钮、跨年格式化函数及已归档标识"""
        chat_id = "oc_html_render_07"
        models.add_chat(self.user["id"], chat_id, chat_name="界面渲染群", chat_status="dissolved_save")
        models.update_chat_sync_status(self.user["id"], chat_id, last_position=20, record_count=20)
        models.update_chat_sync_completed(self.user["id"], chat_id, 1)

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user["id"]

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # 检查全部折叠/展开按钮
        self.assertIn("全部折叠", html)
        self.assertIn("全部展开", html)
        self.assertIn("btn-collapse-toggle", html)
        self.assertIn("setAllCollapse", html)

        # 检查单卡片折叠按钮与点击展开
        self.assertIn("btn-collapse", html)
        self.assertIn("toggleCardCollapse", html)
        self.assertIn("chatlogger_collapsed_chats", html)

        # 检查已解散已归档徽章与属性
        self.assertIn('data-dissolved-archived="true"', html)
        self.assertIn("已解散·已归档", html)

        # 检查跨年时间格式化支持
        self.assertIn("currentYear", html)
        self.assertIn("formatEpochToFull", html)


if __name__ == "__main__":
    unittest.main()
