import requests
import time
import re
import io
import threading
from config import Config


class SizeExceededError(Exception):
    """附件超过大小限制"""
    pass


# 飞书 API 错误码：限流 / 服务过载（可重试）；99991400 为 docx 等接口的频控（HTTP 400 返回）
RETRYABLE_API_CODES = {99991663, 99991664, 99991400}
# HTTP 状态码：可重试（限流 + 服务端错误）
RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}

# 全局 token 刷新锁：飞书 refresh_token 一次性，
# 并发刷新会导致后续请求报 20073（refresh token has been used）
_token_refresh_lock = threading.Lock()


def _request_with_retry(request_fn, parse_json=True, max_retries=3):
    """执行 requests 调用并对瞬时错误做指数退避重试。

    可重试：网络错误、HTTP 429/5xx、飞书业务码 99991663/99991664
    不重试：业务错误、4xx（除 429）、其他业务码

    request_fn: 无参数 callable，返回 requests.Response
    parse_json: 是否解析响应为 json 并检查飞书业务码（stream 下载设为 False）
    """
    last_resp = None
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            resp = request_fn()
            last_resp = resp
            # HTTP 层判断
            if resp.status_code in RETRYABLE_HTTP_STATUS:
                last_exc = Exception(f"HTTP {resp.status_code}")
                if attempt < max_retries:
                    time.sleep(0.5 * (2 ** attempt))  # 0.5s, 1s, 2s
                    continue
                return resp  # 重试耗尽，返回错误响应
            # 业务层判断（仅 json 响应）
            if parse_json:
                ctype = resp.headers.get('content-type', '')
                if ctype.startswith('application/json'):
                    try:
                        data = resp.json()
                        code = data.get("code")
                        if code in RETRYABLE_API_CODES:
                            last_exc = Exception(f"飞书限流 code={code}")
                            if attempt < max_retries:
                                time.sleep(0.5 * (2 ** attempt))
                                continue
                    except ValueError:
                        pass  # 解析失败，交给调用方处理
            return resp
        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
            if attempt < max_retries:
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise
    # 重试耗尽
    if last_exc:
        raise last_exc
    return last_resp


class FeishuClient:
    """飞书 OpenAPI 客户端，使用 user_access_token 调用"""

    def __init__(self, access_token, refresh_token, token_expires_at, refresh_expires_at, user_id):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.token_expires_at = token_expires_at
        self.refresh_expires_at = refresh_expires_at
        self.user_id = user_id

    def _ensure_token(self):
        """检查 token 是否快过期，如果是则自动刷新"""
        if time.time() < self.token_expires_at - 300:
            return  # 还有5分钟以上，不需要刷新
        if not self.refresh_token or time.time() > self.refresh_expires_at:
            raise Exception("Token 已过期且无法刷新，请重新授权")
        self._refresh_access_token()

    def _refresh_access_token(self):
        """经认证跳板刷新 user_access_token。
        refresh_token 一次性，并发刷新会互相覆盖导致 20073 错误，
        用全局锁串行化。同一进程内多个线程同时触发刷新时，
        第一个完成后，后续线程检测 token 已更新就跳过。"""
        # 双重检查：拿到锁之前可能已有线程刷新成功
        if time.time() < self.token_expires_at - 300:
            return
        with _token_refresh_lock:
            # 再次检查：拿到锁后可能已被其他线程刷新
            if time.time() < self.token_expires_at - 300:
                return
            resp = requests.post(f"{Config.HUB_URL}/hub/api/refresh", json={
                "client_id": Config.HUB_CLIENT_ID,
                "client_secret": Config.HUB_CLIENT_SECRET,
                "refresh_token": self.refresh_token,
            }, timeout=15)
            data = resp.json()
            if resp.status_code != 200 or "access_token" not in data:
                # 错误体形如 {"detail":{"code":20073,"msg":"..."}}，
                # 保留 code 字符串使上层 "20073" 检测仍可触发重新登录提示
                raise Exception(f"刷新 token 失败: {data}")

            self.access_token = data["access_token"]
            self.refresh_token = data["refresh_token"]
            self.token_expires_at = time.time() + data["expires_in"]
            self.refresh_expires_at = time.time() + data["refresh_token_expires_in"]

            # 持久化新 token
            import models
            models.update_user_tokens(
                self.user_id,
                self.access_token,
                self.refresh_token,
                data["expires_in"],
                data["refresh_token_expires_in"],
            )

    def _headers(self):
        self._ensure_token()
        return {"Authorization": f"Bearer {self.access_token}"}

    def _api_get(self, path, params=None):
        url = f"{Config.API_BASE}{path}"
        resp = _request_with_retry(lambda: requests.get(url, headers=self._headers(), params=params))
        return resp.json()

    def _api_post(self, path, json=None):
        url = f"{Config.API_BASE}{path}"
        resp = _request_with_retry(lambda: requests.post(url, headers=self._headers(), json=json))
        return resp.json()

    # ===== OAuth 静态方法 =====

    @staticmethod
    def get_authorize_url(state=""):
        """构造认证跳板授权链接（scope 由 hub 按注册信息下发）"""
        from urllib.parse import urlencode
        params = {
            "client_id": Config.HUB_CLIENT_ID,
            "state": state,
        }
        return f"{Config.HUB_URL}/hub/authorize?{urlencode(params)}"

    @staticmethod
    def exchange_code_for_token(auth_code):
        """用跳板下发的一次性 auth_code 换取 user_access_token"""
        resp = requests.post(f"{Config.HUB_URL}/hub/api/token", json={
            "client_id": Config.HUB_CLIENT_ID,
            "client_secret": Config.HUB_CLIENT_SECRET,
            "auth_code": auth_code,
        }, timeout=15)
        return resp.json()

    @staticmethod
    def get_user_info(access_token):
        """获取当前登录用户信息"""
        resp = requests.get(
            f"{Config.API_BASE}/authen/v1/user_info",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        return resp.json()

    # ===== 群聊信息 =====

    def get_chat_info(self, chat_id):
        """获取群信息（群名称等）"""
        data = self._api_get(f"/im/v1/chats/{chat_id}")
        if data.get("code") != 0:
            raise Exception(f"获取群信息失败: {data}")
        return data["data"]

    def list_user_chats(self, page_size=100):
        """获取当前用户加入的所有群聊列表（自动分页遍历）。
        使用 user_access_token 调用，按照创建时间升序排列。
        """
        all_chats = []
        page_token = None
        while True:
            params = {
                "page_size": min(page_size, 100),
                "sort_type": "ByCreateTimeAsc",
                "user_id_type": "open_id",
            }
            if page_token:
                params["page_token"] = page_token
            data = self._api_get("/im/v1/chats", params=params)
            if data.get("code") != 0:
                raise Exception(f"获取群列表失败: {data}")
            data_body = data.get("data", {})
            items = data_body.get("items", []) or []
            for item in items:
                # 过滤已解散的群聊
                # 飞书群状态 chat_status 说明：
                # - 'normal': 正常使用中群聊
                # - 'dissolved_save': 群已解散，但飞书保留了历史消息，用户仍可查看和归档历史记录（予以保留并展示）
                # - 'dissolved': 群已彻底解散且不保留，飞书中已无法查看该群，拉取消息会报错（予以过滤）
                if item.get("chat_status") == "dissolved":
                    continue
                all_chats.append(item)
            if not data_body.get("has_more"):
                break
            page_token = data_body.get("page_token")
            if not page_token:
                break
        return all_chats

    def get_chat_members_safe(self, chat_id):
        """尝试获取群成员姓名映射表 {open_id: name}。
        如果应用未申请或未通过相关权限，安全静默降级并返回空字典，绝不阻断主流程。
        """
        result = {}
        try:
            params = {"member_id_type": "open_id", "page_size": 100}
            data = self._api_get(f"/im/v1/chats/{chat_id}/members", params=params)
            if data.get("code") == 0:
                for m in data.get("data", {}).get("items", []):
                    oid = m.get("member_id", "")
                    name = m.get("name", "")
                    if oid and name:
                        result[oid] = name
            page_token = None
            while True:
                params = {"member_id_type": "open_id", "page_size": 100}
                if page_token:
                    params["page_token"] = page_token
                data = self._api_get(f"/im/v1/chats/{chat_id}/members", params=params)
                if data.get("code") == 0:
                    data_body = data.get("data", {})
                    for m in data_body.get("items", []):
                        oid = m.get("member_id", "")
                        name = m.get("name", "")
                        if oid and name:
                            result[oid] = name
                    if not data_body.get("has_more"):
                        break
                    page_token = data_body.get("page_token")
                    if not page_token:
                        break
                else:
                    break
        except Exception:
            pass
        return result

    def get_users_batch(self, open_ids):
        """批量获取用户姓名映射表 {open_id: name}。
        调用飞书通讯录 OpenAPI: GET /contact/v3/users/batch?user_id_type=open_id&user_ids=...
        单次最多支持 50 个 ID，自动分批拉取。
        特别适用于已解散群聊（无法直接调用群成员接口）或已离职/已退群发言人的姓名解析。
        """
        if not open_ids:
            return {}

        unique_ids = list(set(oid for oid in open_ids if oid and oid.startswith("ou_")))
        if not unique_ids:
            return {}

        result = {}
        batch_size = 50
        for i in range(0, len(unique_ids), batch_size):
            chunk = unique_ids[i:i + batch_size]
            try:
                data = self._api_get("/contact/v3/users/batch", params={
                    "user_id_type": "open_id",
                    "user_ids": chunk
                })
                if data.get("code") == 0:
                    for u in data.get("data", {}).get("items", []):
                        oid = u.get("open_id")
                        name = u.get("name")
                        if oid and name:
                            result[oid] = name
            except Exception as e:
                print(f"[feishu] 批量获取用户信息失败 (batch {i}): {e}")
        return result

    # ===== 消息读取 =====

    def list_messages(self, chat_id, page_size=50, page_token=None, sort_type="ByCreateTimeAsc"):
        """获取群聊消息（一页）"""
        params = {
            "container_id": chat_id,
            "container_id_type": "chat",
            "page_size": page_size,
            "sort_type": sort_type,
        }
        if page_token:
            params["page_token"] = page_token
        data = self._api_get("/im/v1/messages", params)
        if data.get("code") != 0:
            raise Exception(f"获取消息失败: {data}")
        return data["data"]

    def get_chat_latest_meta(self, chat_id):
        """获取群最新消息元信息：包含消息总位置与最新一条消息发送时间戳（毫秒）"""
        data = self.list_messages(chat_id, page_size=1, sort_type="ByCreateTimeDesc")
        items = data.get("items", [])
        if not items:
            return {"total": 0, "latest_create_time": 0}
        item = items[0]
        return {
            "total": int(item.get("message_position") or 0),
            "latest_create_time": int(item.get("create_time") or 0),
        }

    def get_chat_message_count(self, chat_id):
        """获取群消息总数（取按时间倒序的第一条 message_position）"""
        return self.get_chat_latest_meta(chat_id)["total"]

    def list_all_messages(self, chat_id, start_position=0):
        """获取群聊全部消息（自动分页），从指定位置开始"""
        all_messages = []
        page_token = None
        while True:
            data = self.list_messages(chat_id, page_token=page_token)
            msgs = data.get("items", [])
            # 按消息位置过滤已同步的
            new_msgs = []
            for m in msgs:
                # 飞书返回字段是 message_position（字符串），缺失时用 0
                pos = int(m.get("message_position") or 0)
                if pos > start_position:
                    new_msgs.append(m)
            all_messages.extend(new_msgs)
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        all_messages.sort(key=lambda m: int(m.get("message_position") or 0))
        return all_messages

    # ===== 资源下载 =====

    def download_resource(self, message_id, file_key, resource_type="image", max_size_mb=None, original_filename=""):
        """下载消息中的图片或文件，返回字节流。
        超过 max_size_mb 则抛出 SizeExceededError（默认从 Config.MAX_ATTACHMENT_SIZE_MB 读取）。
        文件名优先级：original_filename > Content-Disposition > file_key + 扩展名"""
        if max_size_mb is None:
            max_size_mb = getattr(Config, "MAX_ATTACHMENT_SIZE_MB", 20)
        url = f"{Config.API_BASE}/im/v1/messages/{message_id}/resources/{file_key}"
        params = {"type": resource_type}
        # stream 下载：parse_json=False 让重试逻辑只判断 HTTP 状态码
        resp = _request_with_retry(
            lambda: requests.get(url, headers=self._headers(), params=params, stream=True),
            parse_json=False,
        )
        if resp.status_code != 200:
            raise Exception(f"下载资源失败: HTTP {resp.status_code}")
        content_length = int(resp.headers.get("Content-Length", 0))
        if content_length > max_size_mb * 1024 * 1024:
            raise SizeExceededError(f"附件 {content_length // 1024 // 1024}MB 超过最大允许 {max_size_mb}MB 限制")
        # 获取文件名：优先用原始文件名，其次从 Content-Disposition 解析
        filename = ""
        if original_filename:
            filename = original_filename
        else:
            content_disp = resp.headers.get("Content-Disposition", "")
            if content_disp:
                match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\n]+)"?', content_disp)
                if match:
                    filename = match.group(1)
        # 兜底：用 file_key 作文件名
        if not filename:
            filename = file_key
        # 图片类型必须补 .jpg 扩展名（飞书消息图片都是 jpeg）
        # 否则多维表格无法识别图片格式进行预览
        if resource_type == "image" and "." not in filename.rsplit("/", 1)[-1]:
            filename = filename + ".jpg"
        return resp.content, filename

    # ===== 云文档操作 =====

    def get_docx_document(self, doc_token):
        """获取新版文档元信息（标题等）。返回 document dict 或抛异常。"""
        data = self._api_get(f"/docx/v1/documents/{doc_token}")
        if data.get("code") != 0:
            raise Exception(f"获取文档信息失败: {data.get('msg', data)}")
        return data["data"]["document"]

    def get_docx_blocks(self, doc_token):
        """分页拉取新版文档全部 Block，返回 block 列表。"""
        blocks = []
        page_token = ""
        while True:
            params = {"page_size": 500, "document_revision_id": -1}
            if page_token:
                params["page_token"] = page_token
            data = self._api_get(f"/docx/v1/documents/{doc_token}/blocks", params=params)
            if data.get("code") != 0:
                raise Exception(f"获取文档内容失败: {data.get('msg', data)}")
            d = data["data"]
            blocks.extend(d.get("items", []))
            if not d.get("has_more"):
                break
            page_token = d.get("page_token", "")
            if not page_token:
                break
        return blocks

    def get_wiki_node(self, wiki_token):
        """解析 wiki 链接 token 对应的真实云文档节点。
        返回 node dict（含 obj_token / obj_type / title）或抛异常。"""
        data = self._api_get("/wiki/v2/spaces/get_node",
                             params={"token": wiki_token, "obj_type": "wiki"})
        if data.get("code") != 0:
            raise Exception(f"解析知识库节点失败: {data.get('msg', data)}")
        return data["data"]["node"]

    def download_drive_media(self, file_token, max_size_mb=None):
        """下载云文档内素材（如文档中的图片），返回 (bytes, ext)。"""
        if max_size_mb is None:
            max_size_mb = getattr(Config, "MAX_ATTACHMENT_SIZE_MB", 20)
        url = f"{Config.API_BASE}/drive/v1/medias/{file_token}/download"
        resp = _request_with_retry(
            lambda: requests.get(url, headers=self._headers(), stream=True),
            parse_json=False,
        )
        if resp.status_code != 200:
            # 错误响应是 JSON（无权限等），尽量提取业务信息
            try:
                err = resp.json()
                msg = err.get("msg") or err.get("error") or f"HTTP {resp.status_code}"
            except Exception:
                msg = f"HTTP {resp.status_code}"
            raise Exception(f"下载文档素材失败: {msg}")
        content_length = int(resp.headers.get("Content-Length", 0))
        if content_length > max_size_mb * 1024 * 1024:
            raise SizeExceededError(
                f"文档图片 {content_length // 1024 // 1024}MB 超过最大允许 {max_size_mb}MB 限制")
        # 扩展名优先从 Content-Type 推断
        ctype = resp.headers.get("Content-Type", "")
        ext = ""
        for e in ("png", "jpeg", "jpg", "gif", "webp", "bmp"):
            if e in ctype:
                ext = "jpg" if e in ("jpeg", "jpg") else e
                break
        return resp.content, ext or "png"

    # ===== 多维表格操作 =====

    def create_bitable(self, name, table_name="消息记录"):
        """创建多维表格，配置字段"""
        # 1. 创建 Base
        data = self._api_post("/bitable/v1/apps", json={
            "name": name,
        })
        if data.get("code") != 0:
            raise Exception(f"创建多维表格失败: {data}")
        app = data["data"]["app"]
        base_token = app["app_token"]
        base_url = app["url"]

        # 2. 获取默认表 ID
        tables_data = self._api_get(f"/bitable/v1/apps/{base_token}/tables")
        if tables_data.get("code") != 0:
            raise Exception(f"获取表格列表失败: {tables_data}")
        default_table_id = tables_data["data"]["items"][0]["table_id"]

        # 3. 更新默认表名称（飞书更新数据表用 PATCH）
        self._api_patch(f"/bitable/v1/apps/{base_token}/tables/{default_table_id}", json={
            "name": table_name,
        })

        # 4. 整理字段：首个默认字段（主键，不可删除）改名为「序号」（文本类型，存行号），
        #    其余默认字段删除后新建：发言人（人员）、时间、消息内容、附件
        #    注意：飞书主字段必须是文本类型，不能改成人员或自动编号
        fields_data = self._api_get(f"/bitable/v1/apps/{base_token}/tables/{default_table_id}/fields")
        if fields_data.get("code") == 0:
            items = fields_data["data"]["items"]
            # 主字段改名为「序号」
            if items:
                primary = items[0]
                self._api_put(
                    f"/bitable/v1/apps/{base_token}/tables/{default_table_id}/fields/{primary['field_id']}",
                    json={"field_name": "序号", "type": primary.get("type", 1)},
                )
            # 删除其余默认字段
            for field in items[1:]:
                self._api_delete(
                    f"/bitable/v1/apps/{base_token}/tables/{default_table_id}/fields/{field['field_id']}"
                )

        # 创建字段：发言人（人员，飞书自动解析 open_id 显示姓名+头像）、时间、消息内容、附件、消息ID、备注
        # 注意：人员字段 type=11 不能传 property，否则报 UserFieldPropertiesError
        field_defs = [
            {"field_name": "发言人", "type": 11},
            {"field_name": "时间", "type": 5, "property": {"date_formatter": "yyyy-MM-dd HH:mm"}},
            {"field_name": "消息内容", "type": 1},
            {"field_name": "附件", "type": 17},
            {"field_name": "消息ID", "type": 1},
            {"field_name": "备注", "type": 1},
        ]
        for fd in field_defs:
            self._api_post(
                f"/bitable/v1/apps/{base_token}/tables/{default_table_id}/fields",
                json=fd,
            )

        # 5. 删除飞书自动创建的默认空记录
        rec_data = self._api_get(f"/bitable/v1/apps/{base_token}/tables/{default_table_id}/records?page_size=500")
        if rec_data.get("code") == 0:
            default_record_ids = [r["record_id"] for r in rec_data["data"].get("items", []) if not r.get("fields")]
            if default_record_ids:
                self._api_post(
                    f"/bitable/v1/apps/{base_token}/tables/{default_table_id}/records/batch_delete",
                    json={"records": default_record_ids},
                )

        return base_token, default_table_id, base_url

    def _api_put(self, path, json=None):
        url = f"{Config.API_BASE}{path}"
        resp = _request_with_retry(lambda: requests.put(url, headers=self._headers(), json=json))
        return resp.json()

    def _api_patch(self, path, json=None):
        url = f"{Config.API_BASE}{path}"
        resp = _request_with_retry(lambda: requests.patch(url, headers=self._headers(), json=json))
        return resp.json()

    def _api_delete(self, path):
        url = f"{Config.API_BASE}{path}"
        resp = _request_with_retry(lambda: requests.delete(url, headers=self._headers()))
        return resp.json()

    def delete_bitable(self, base_token):
        """删除多维表格（走云文档接口，type=bitable）"""
        url = f"{Config.API_BASE}/drive/v1/files/{base_token}"
        resp = _request_with_retry(
            lambda: requests.delete(url, headers=self._headers(), params={"type": "bitable"})
        )
        data = resp.json()
        if data.get("code") != 0:
            raise Exception(f"删除多维表格失败: {data}")
        return True

    def update_bitable_name(self, base_token, table_id=None, app_name=None, table_name=None):
        """更新多维表格 App 标题及/或指定 Table 数据表名称。"""
        results = {}
        if app_name:
            try:
                # 飞书更新 Bitable 元信息（名称）：PUT /bitable/v1/apps/{app_token}
                r = self._api_put(f"/bitable/v1/apps/{base_token}", json={"name": app_name})
                results["app_name_ok"] = (r.get("code") == 0)
                if r.get("code") != 0:
                    results["app_name_err"] = r.get("msg") or str(r)
            except Exception as e:
                results["app_name_err"] = str(e)
        if table_id and table_name:
            try:
                # 飞书更新 Table 数据表名称：PATCH /bitable/v1/apps/{app_token}/tables/{table_id}
                r = self._api_patch(f"/bitable/v1/apps/{base_token}/tables/{table_id}", json={"name": table_name})
                results["table_name_ok"] = (r.get("code") == 0)
                if r.get("code") != 0:
                    results["table_name_err"] = r.get("msg") or str(r)
            except Exception as e:
                results["table_name_err"] = str(e)
        return results

    def batch_create_records(self, base_token, table_id, records, on_batch_done=None):
        """批量创建记录，每批最多 500 条。

        on_batch_done(batch_index, batch_records, record_ids):
            每批成功后的回调，用于即时保存进度到数据库，
            避免后续批次失败导致已写入的记录下次同步重复写入。
        """
        all_record_ids = []
        for i in range(0, len(records), 500):
            batch_idx = i // 500
            batch = records[i:i + 500]
            data = self._api_post(
                f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/batch_create",
                json={"records": [{"fields": r} for r in batch]},
            )
            if data.get("code") != 0:
                raise Exception(f"批量创建记录失败（第 {batch_idx + 1} 批，{len(batch)} 条）: {data}")
            batch_ids = [rec["record_id"] for rec in data["data"]["records"]]
            all_record_ids.extend(batch_ids)
            # 即时保存进度，避免后续失败导致重复写入
            if on_batch_done:
                on_batch_done(batch_idx, batch, batch_ids)
        return all_record_ids

    def upload_file(self, base_token, file_content, filename):
        """上传文件到云空间，返回 file_token"""
        url = f"{Config.API_BASE}/drive/v1/medias/upload_all"
        # 需要用 multipart 上传
        files = {
            "file_name": (None, filename),
            "parent_type": (None, "bitable_file"),
            "parent_node": (None, base_token),
            "size": (None, str(len(file_content))),
            "file": (filename, file_content),
        }
        resp = _request_with_retry(lambda: requests.post(url, headers=self._headers(), files=files))
        data = resp.json()
        if data.get("code") != 0:
            raise Exception(f"上传文件失败: {data}")
        return data["data"]["file_token"]

    def upload_attachment_to_record(self, base_token, table_id, record_id, field_name, file_token):
        """将已上传的 file_token 追加到记录的附件字段。
        注意：飞书记录 fields 用 field_name 作 key（非 field_id）；
        单条更新记录用 PUT（会覆盖所有字段，需先读全部字段再合并附件）。"""
        # 读取当前记录的全部字段
        data = self._api_get(
            f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/{record_id}"
        )
        if data.get("code") != 0:
            return False
        all_fields = data["data"]["record"]["fields"]

        # 追加新附件到指定字段
        existing = all_fields.get(field_name, []) or []
        existing.append({"file_token": file_token})
        all_fields[field_name] = existing

        # PUT 更新记录（会覆盖所有字段，所以传全部字段）
        update_data = self._api_put(
            f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/{record_id}",
            json={"fields": all_fields},
        )
        return update_data.get("code") == 0

    def update_record_field(self, base_token, table_id, record_id, field_name, value):
        """更新单条记录的指定字段（不影响其他字段）。
        飞书 PUT 会覆盖所有字段，所以需先读全部字段再合并目标字段值。"""
        data = self._api_get(
            f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/{record_id}"
        )
        if data.get("code") != 0:
            return False
        all_fields = data["data"]["record"]["fields"]
        all_fields[field_name] = value
        update_data = self._api_put(
            f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/{record_id}",
            json={"fields": all_fields},
        )
        return update_data.get("code") == 0

    def get_field_id(self, base_token, table_id, field_name):
        """获取指定字段名的 field_id"""
        data = self._api_get(f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields")
        if data.get("code") != 0:
            raise Exception(f"获取字段列表失败: {data}")
        for field in data["data"]["items"]:
            if field["field_name"] == field_name:
                return field["field_id"]
        return None

    def ensure_fields(self, base_token, table_id, field_specs):
        """检查并补建缺失的字段。
        field_specs: [{"name": "发言人", "type": 11, "property": {...}}, ...]
        返回新增的字段数。"""
        data = self._api_get(f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields")
        if data.get("code") != 0:
            raise Exception(f"获取字段列表失败: {data}")
        existing = {f["field_name"] for f in data["data"]["items"]}
        created = 0
        for spec in field_specs:
            name = spec["name"]
            if name in existing:
                continue
            payload = {"field_name": name, "type": spec["type"]}
            if "property" in spec:
                payload["property"] = spec["property"]
            r = self._api_post(
                f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields",
                json=payload,
            )
            if r.get("code") == 0:
                created += 1
                existing.add(name)
            else:
                print(f"[ensure_fields] 创建字段 {name} 失败: {r}")
        return created

    def record_fields_to_ids(self, base_token, table_id, record):
        """把 record.fields 的 key 从 field_name 转成 field_id（飞书 API 要求 field_id）。
        返回转换后的 fields dict，找不到的 field_name 会被跳过。"""
        field_map = {}  # field_name -> field_id
        data = self._api_get(f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields")
        if data.get("code") != 0:
            return record
        for f in data["data"]["items"]:
            field_map[f["field_name"]] = f["field_id"]
        result = {}
        for name, val in record.items():
            fid = field_map.get(name)
            if fid:
                result[fid] = val
            else:
                print(f"[record_fields_to_ids] 字段 {name} 不存在，跳过")
        return result


def _parse_content(content_str):
    """解析消息 content 字段。
    飞书 API 返回的 body.content 通常是 JSON 字符串，
    但部分场景下可能是 dict / None / 空。统一返回 dict 或 None。
    """
    import json
    if not content_str:
        return None
    if isinstance(content_str, dict):
        return content_str
    if isinstance(content_str, str):
        try:
            return json.loads(content_str)
        except (json.JSONDecodeError, TypeError):
            return None
    return None


def _resolve_mentions(content_str, msg):
    """把飞书消息 content 中的 @_user_N 占位符替换为真实用户名。
    飞书 @人信息保存在消息顶层的 mentions 数组中，结构：
      [{"key":"@_user_1","id":{"open_id":"ou_xxx","user_id":"u_xxx"},"name":"张三"}, ...]
    content 中以 @_user_N 占位符形式出现（text / post 均可能出现）。
    """
    mentions = msg.get("mentions") or []
    if not mentions:
        return content_str
    for m in mentions:
        key = m.get("key") if isinstance(m, dict) else None
        if not key:
            continue
        # 名称优先级：name > id.user_id > id.open_id
        name = m.get("name") or ""
        if not name and isinstance(m.get("id"), dict):
            name = m["id"].get("user_id") or m["id"].get("open_id") or ""
        if name:
            content_str = content_str.replace(key, f"@{name}")
    return content_str


def process_message_content(msg):
    """处理消息内容，返回适合写入多维表格的文本"""
    msg_type = msg.get("msg_type", "")
    body = msg.get("body", {})
    content_str = body.get("content", "")
    # 统一替换 @人 占位符（text / post 都可能出现 @_user_N）
    content_str = _resolve_mentions(content_str, msg)

    if msg_type == "text":
        try:
            import json
            c = json.loads(content_str)
            return c.get("text", content_str)
        except (json.JSONDecodeError, TypeError):
            return content_str
    elif msg_type == "image":
        return "[图片]"
    elif msg_type == "post":
        # 飞书富文本（post）消息：body.content 是 JSON 字符串
        # 结构: {"zh_cn":{"title":"...","content":[[{"tag":"text","text":"..."},{"tag":"img","image_key":"..."}]]}}
        c = _parse_content(content_str)
        if c is None:
            return content_str or "[富文本消息]"
        # 兼容 locale 在不同层级的情况
        locale = c.get("zh_cn") or c.get("en_us") or c
        # title 是富文本标题（可选）
        title = locale.get("title") if isinstance(locale, dict) else None
        text_parts = []
        blocks = locale.get("content", []) if isinstance(locale, dict) else []
        for block in blocks:
            if not isinstance(block, list):
                continue
            line_parts = []
            for elem in block:
                if not isinstance(elem, dict):
                    continue
                tag = elem.get("tag")
                if tag == "text":
                    t = elem.get("text", "")
                    if t:
                        line_parts.append(t)
                elif tag == "a":
                    t = elem.get("text") or elem.get("href") or ""
                    if t:
                        line_parts.append(t)
                elif tag == "at":
                    # @人：显示用户名，没有则显示 user_id
                    t = elem.get("user_name") or elem.get("user_id") or ""
                    if t:
                        line_parts.append(f"@{t}")
                elif tag == "img":
                    line_parts.append("[图片]")
                elif tag == "media":
                    line_parts.append("[视频]" if elem.get("file_key", "").endswith("mp4")
                                     else "[文件]")
                elif tag == "emoji":
                    # 表情：飞书用 :text: 表示
                    t = elem.get("text") or elem.get("name") or ""
                    if t:
                        line_parts.append(f":{t}:" if not t.startswith(":") else t)
                elif tag == "code_block":
                    t = elem.get("text", "")
                    if t:
                        line_parts.append(t)
                else:
                    # 兜底：尝试取 text 字段，没有就跳过
                    t = elem.get("text", "")
                    if t:
                        line_parts.append(t)
            if line_parts:
                text_parts.append("".join(line_parts))
        # 标题作为第一行
        if title and title not in text_parts:
            text_parts.insert(0, title)
        return "\n".join(text_parts) if text_parts else "[富文本消息]"
    elif msg_type == "file":
        try:
            import json
            c = json.loads(content_str)
            return f"[文件] {c.get('file_name', '未知文件')}"
        except (json.JSONDecodeError, TypeError):
            return "[文件]"
    elif msg_type == "video_chat":
        return "[视频通话]"
    elif msg_type == "system":
        # 系统消息 content 形如 {"template":"{from_user} invited {to_chatters}...","from_user":["张三"],...}
        try:
            import json
            c = json.loads(content_str)
            template = c.get("template", "")
            # 替换 {from_user}/{to_chatters}/{to_user} 等占位符为实际值
            for key in ("from_user", "to_chatters", "to_user"):
                val = c.get(key)
                if val and isinstance(val, list):
                    template = template.replace("{" + key + "}", "、".join(val))
            return template if template else content_str
        except (json.JSONDecodeError, TypeError):
            return content_str
    else:
        return content_str if content_str else f"[{msg_type}]"


def extract_resource_keys(msg):
    """从消息中提取需要下载的资源 key 列表"""
    msg_type = msg.get("msg_type", "")
    body = msg.get("body", {})
    content_str = body.get("content", "")
    message_id = msg.get("message_id", "")
    resources = []

    import json

    if msg_type == "image":
        try:
            c = json.loads(content_str)
            key = c.get("image_key")
            if key:
                # 飞书图片下载接口不返回文件名，用 image_key + .jpg
                resources.append({"message_id": message_id, "file_key": key, "type": "image",
                                  "file_name": f"{key}.jpg"})
        except (json.JSONDecodeError, TypeError):
            pass

    elif msg_type == "file":
        try:
            c = json.loads(content_str)
            key = c.get("file_key")
            name = c.get("file_name") or key or "file"
            if key:
                resources.append({"message_id": message_id, "file_key": key, "type": "file",
                                  "file_name": name})
        except (json.JSONDecodeError, TypeError):
            pass

    elif msg_type == "post":
        c = _parse_content(content_str)
        if isinstance(c, dict):
            locale = c.get("zh_cn") or c.get("en_us") or c
            if isinstance(locale, dict):
                for block in locale.get("content", []):
                    if not isinstance(block, list):
                        continue
                    for elem in block:
                        if not isinstance(elem, dict):
                            continue
                        tag = elem.get("tag")
                        if tag == "img":
                            key = elem.get("image_key")
                            if key:
                                resources.append({"message_id": message_id, "file_key": key, "type": "image",
                                                  "file_name": f"{key}.jpg"})
                        elif tag == "media":
                            key = elem.get("file_key")
                            name = elem.get("file_name") or "media"
                            if key:
                                resources.append({"message_id": message_id, "file_key": key, "type": "file",
                                                  "file_name": name})

    return resources


def check_feishu_chat_error(err):
    """
    检查异常是否由于当前授权用户不在群内、群聊已解散或群不存在引起。
    返回结构化字典或 None：
    {
        "type": "not_in_chat" | "dissolved" | "not_found",
        "badge_text": "已退出群聊" | "群已解散" | "群不存在",
        "friendly_msg": "...",
    }
    """
    if not err:
        return None
    err_str = str(err).lower()

    # 用户不在群聊中（主动退群、被移出、非群成员）
    # 飞书 API 常见特征：code 230002 ("The user is not in the chat"), 230020 ("Bot or user is not in the chat")
    not_in_chat_indicators = [
        "230002", "230020",
        "not in the chat", "not in chat",
        "不在群中", "不在群聊中", "不在该群", "用户不在群",
        "user is not in", "not a member"
    ]
    if any(k in err_str for k in not_in_chat_indicators):
        return {
            "type": "not_in_chat",
            "badge_text": "已退出群聊",
            "friendly_msg": "当前账号已不在该群聊中（已退出或被移出）",
        }

    # 群已被解散
    # 飞书 API 常见特征：code 230005 ("The chat has been dissolved")
    dissolved_indicators = [
        "230005", "dissolved", "群已被解散", "群已解散", "chat has been dissolved"
    ]
    if any(k in err_str for k in dissolved_indicators):
        return {
            "type": "dissolved",
            "badge_text": "群已解散",
            "friendly_msg": "该群聊已被解散",
        }

    # 群不存在或会话已被彻底删除
    # 飞书 API 常见特征：code 230001 ("Chat not found")
    not_found_indicators = [
        "230001", "chat not found", "会话不存在", "群不存在", "chat is not found"
    ]
    if any(k in err_str for k in not_found_indicators):
        return {
            "type": "not_found",
            "badge_text": "群不存在",
            "friendly_msg": "该群聊不存在或已被删除",
        }

    return None
