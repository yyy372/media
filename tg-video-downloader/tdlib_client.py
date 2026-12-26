"""TDLib JSON 接口的 Python 封装（ctypes 直接调 libtdjson.so）"""

import ctypes
import json
import os
import queue
import threading
import time
import uuid

from rules import media_item


class TdlibError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(f"TDLib error {code}: {message}")


class TdlibClient:
    def __init__(self, lib_path, data_dir, api_id=None, api_hash=None):
        self.lib_path = lib_path
        self.data_dir = data_dir
        self.config = {"api_id": api_id, "api_hash": api_hash}
        self.lock = threading.RLock()
        self._extra_lock = threading.Lock()
        self.pending = {}
        self.update_queue = queue.Queue()
        self.chats = {}
        self.chats_loaded = False
        self.chats_loading = False
        self.chats_error = ""
        self.me = None
        self.auth_state = ""
        self.auth_info = {}
        self.connection_state = ""
        self.user_cache = {}
        self.message_callback = None
        self.file_callback = None
        self.on_ready = None
        self.on_auth_change = None
        self.stopped = False
        self.client_id = None
        self.lib = None
        self._params_sent = False

    # ---------- lifecycle ----------
    def start(self):
        self.lib = ctypes.CDLL(self.lib_path)
        self.lib.td_execute.argtypes = [ctypes.c_char_p]
        self.lib.td_execute.restype = ctypes.c_char_p
        self.lib.td_create_client_id.restype = ctypes.c_int
        self.lib.td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]
        self.lib.td_send.restype = None
        self.lib.td_receive.argtypes = [ctypes.c_double]
        self.lib.td_receive.restype = ctypes.c_char_p

        try:
            self.lib.td_execute(json.dumps({
                "@type": "setLogVerbosityLevel", "new_verbosity_level": 1
            }).encode())
        except Exception:
            pass

        self.client_id = self.lib.td_create_client_id()
        threading.Thread(target=self._recv_loop, daemon=True, name="tdlib-recv").start()
        threading.Thread(target=self._dispatch_loop, daemon=True, name="tdlib-dispatch").start()
        # 主动问一次授权状态（TDLib 通常也会主动推送 updateAuthorizationState）
        self._send_raw({"@type": "getAuthorizationState"})

    def stop(self):
        self.stopped = True
        try:
            self._send_raw({"@type": "close"})
        except Exception:
            pass

    def _send_raw(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.lib.td_send(self.client_id, data)

    def _recv_loop(self):
        while not self.stopped:
            try:
                raw = self.lib.td_receive(0.1)
            except Exception:
                time.sleep(0.2)
                continue
            if not raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            extra = obj.get("@extra")
            if extra:
                with self._extra_lock:
                    p = self.pending.pop(extra, None)
                if p:
                    ev, box = p
                    box["result"] = obj
                    ev.set()
                continue
            self.update_queue.put(obj)

    def _dispatch_loop(self):
        while not self.stopped:
            try:
                obj = self.update_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._handle_object(obj)
            except Exception as e:
                print(f"[dispatch] error: {e}", flush=True)

    def _handle_object(self, obj):
        t = obj.get("@type") or ""
        if t == "updateAuthorizationState":
            self._set_auth_state(obj.get("authorization_state") or {})
        elif t == "updateConnectionState":
            self.connection_state = (obj.get("state") or {}).get("@type", "")
        elif t == "updateNewMessage":
            msg = obj.get("message")
            if msg and self.message_callback:
                self.message_callback(msg)
        elif t == "updateFile":
            f = obj.get("file")
            if f and self.file_callback:
                self.file_callback(f)
        elif t.startswith("authorizationState"):
            self._set_auth_state(obj)

    def _set_auth_state(self, st):
        state_type = st.get("@type") or ""
        info = {k: v for k, v in st.items() if k != "@type"}
        with self.lock:
            self.auth_state = state_type
            self.auth_info = info
        if state_type == "authorizationStateWaitTdlibParameters":
            if self.config.get("api_id") and self.config.get("api_hash"):
                threading.Thread(target=self._send_tdlib_params, daemon=True).start()
        elif state_type == "authorizationStateReady":
            threading.Thread(target=self._post_ready, daemon=True).start()
        elif state_type in ("authorizationStateWaitPhoneNumber",):
            with self.lock:
                self.me = None
        if self.on_auth_change:
            try:
                self.on_auth_change(state_type)
            except Exception:
                pass

    def _post_ready(self):
        try:
            me = self.request({"@type": "getMe"}, timeout=30)
            with self.lock:
                self.me = self._summarize_user(me)
        except Exception as e:
            print(f"[post_ready] getMe failed: {e}", flush=True)
        self.load_chats_async()
        if self.on_ready:
            try:
                self.on_ready()
            except Exception:
                pass

    def _send_tdlib_params(self):
        with self.lock:
            if self._params_sent:
                return
            api_id = self.config.get("api_id")
            api_hash = self.config.get("api_hash")
            if not api_id or not api_hash:
                return
            self._params_sent = True
        db_dir = os.path.join(self.data_dir, "tdlib", "db")
        files_dir = os.path.join(self.data_dir, "tdlib", "files")
        os.makedirs(db_dir, exist_ok=True)
        os.makedirs(files_dir, exist_ok=True)
        req = {
            "@type": "setTdlibParameters",
            "use_test_dc": False,
            "database_directory": db_dir,
            "files_directory": files_dir,
            "database_encryption_key": "",
            "use_file_database": True,
            "use_chat_info_database": True,
            "use_message_database": True,
            "use_secret_chats": False,
            "api_id": int(api_id),
            "api_hash": str(api_hash),
            "system_language_code": "zh-hans",
            "device_model": "Instabox TG Console",
            "system_version": "Debian 13 Linux",
            "application_version": "1.0",
        }
        try:
            self.request(req, timeout=30)
        except Exception as e:
            print(f"[tdlib] setTdlibParameters failed: {e}", flush=True)
            with self.lock:
                self._params_sent = False

    # ---------- request ----------
    def request(self, payload, timeout=30):
        if self.lib is None:
            raise TdlibError(-1, "TDLib 尚未启动")
        extra = uuid.uuid4().hex
        obj = dict(payload)
        obj["@extra"] = extra
        ev = threading.Event()
        box = {}
        with self._extra_lock:
            self.pending[extra] = (ev, box)
        self._send_raw(obj)
        if not ev.wait(timeout):
            with self._extra_lock:
                self.pending.pop(extra, None)
            raise TdlibError(-2, f"请求超时: {payload.get('@type')}")
        res = box.get("result") or {}
        if res.get("@type") == "error":
            raise TdlibError(res.get("code", -1), res.get("message", "unknown error"))
        return res

    def execute(self, payload):
        raw = self.lib.td_execute(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    # ---------- auth ----------
    def set_credentials(self, api_id, api_hash):
        with self.lock:
            self.config = {"api_id": int(api_id), "api_hash": str(api_hash)}
            state = self.auth_state
        if state == "authorizationStateWaitTdlibParameters":
            threading.Thread(target=self._send_tdlib_params, daemon=True).start()

    def send_phone(self, phone_number):
        settings = {
            "@type": "phoneNumberAuthenticationSettings",
            "allow_flash_call": False,
            "allow_missed_call": False,
            "is_current_phone_number": False,
            "has_unknown_phone_number": False,
            "allow_sms_retriever_api": False,
            "firebase_authentication_settings": None,
            "authentication_tokens": [],
        }
        return self.request({
            "@type": "setAuthenticationPhoneNumber",
            "phone_number": phone_number,
            "settings": settings,
        }, timeout=30)

    def send_code(self, code):
        return self.request({"@type": "checkAuthenticationCode", "code": code}, timeout=30)

    def send_password(self, password):
        return self.request({"@type": "checkAuthenticationPassword", "password": password}, timeout=30)

    def request_qr(self):
        return self.request({"@type": "requestQrCodeAuthentication", "other_user_ids": []}, timeout=30)

    def logout(self):
        res = self.request({"@type": "logOut"}, timeout=30)
        with self.lock:
            self.me = None
            self.chats = {}
            self.chats_loaded = False
            self.user_cache = {}
        return res

    # ---------- users / chats ----------
    def _summarize_user(self, user):
        u = user or {}
        unames = u.get("usernames") or {}
        active = unames.get("active_usernames") or []
        username = active[0] if active else (u.get("username") or "")
        utype = (u.get("type") or {}).get("@type")
        return {
            "id": u.get("id"),
            "first_name": u.get("first_name") or "",
            "last_name": u.get("last_name") or "",
            "username": username,
            "is_bot": utype == "userTypeBot",
            "phone_number": u.get("phone_number") or "",
        }

    def _get_user(self, user_id):
        key = str(user_id)
        with self.lock:
            if key in self.user_cache:
                return self.user_cache[key]
        try:
            user = self.request({"@type": "getUser", "user_id": user_id}, timeout=20)
            info = self._summarize_user(user)
        except Exception:
            info = None
        with self.lock:
            self.user_cache[key] = info
        return info

    def _chat_summary(self, chat):
        ctype = chat.get("type") or {}
        t = ctype.get("@type")
        kind = "private"
        is_channel = False
        is_bot = False
        username = ""
        if t == "chatTypeSupergroup":
            is_channel = bool(ctype.get("is_channel"))
            kind = "channel" if is_channel else "group"
        elif t == "chatTypeBasicGroup":
            kind = "group"
        elif t == "chatTypePrivate":
            user = self._get_user(ctype.get("user_id"))
            if user:
                is_bot = bool(user.get("is_bot"))
                username = user.get("username") or ""
                kind = "bot" if is_bot else "private"
        last = chat.get("last_message") or {}
        return {
            "id": chat.get("id"),
            "title": chat.get("title") or "",
            "kind": kind,
            "is_channel": is_channel,
            "is_bot": is_bot,
            "username": username,
            "protected": bool(chat.get("has_protected_content")),
            "unread": chat.get("unread_count") or 0,
            "last_date": last.get("date") or 0,
        }

    def load_chats_async(self):
        with self.lock:
            if self.chats_loading:
                return
            self.chats_loading = True
            self.chats_error = ""
        threading.Thread(target=self._load_chats, daemon=True, name="tdlib-chats").start()

    def _load_chats(self):
        try:
            try:
                self.request({
                    "@type": "loadChats",
                    "chat_list": {"@type": "chatListMain"},
                    "limit": 200,
                }, timeout=30)
            except TdlibError as e:
                if e.code != 404:
                    print(f"[chats] loadChats: {e}", flush=True)
            resp = self.request({
                "@type": "getChats",
                "chat_list": {"@type": "chatListMain"},
                "limit": 200,
            }, timeout=30)
            ids = resp.get("chat_ids") or []
            chats = {}
            for cid in ids:
                try:
                    chat = self.request({"@type": "getChat", "chat_id": cid}, timeout=20)
                    chats[str(cid)] = self._chat_summary(chat)
                except Exception as e:
                    print(f"[chats] getChat {cid}: {e}", flush=True)
            with self.lock:
                self.chats = chats
                self.chats_loaded = True
        except Exception as e:
            with self.lock:
                self.chats_error = str(e)
            print(f"[chats] failed: {e}", flush=True)
        finally:
            with self.lock:
                self.chats_loading = False

    def list_chats(self):
        with self.lock:
            chats = list(self.chats.values())
        chats.sort(key=lambda c: (-(c.get("last_date") or 0), c.get("title") or ""))
        return chats

    def get_chat_cached(self, chat_id):
        with self.lock:
            c = self.chats.get(str(chat_id))
            if c:
                return dict(c)
        return None

    def ensure_chat(self, chat_id):
        c = self.get_chat_cached(chat_id)
        if c:
            return c
        try:
            chat = self.request({"@type": "getChat", "chat_id": int(chat_id)}, timeout=20)
            info = self._chat_summary(chat)
            with self.lock:
                self.chats[str(chat_id)] = info
            return info
        except Exception:
            return {"id": int(chat_id), "title": f"chat_{chat_id}", "kind": "unknown",
                    "is_channel": False, "is_bot": False, "username": "", "protected": False,
                    "unread": 0, "last_date": 0}

    # ---------- messages ----------
    def get_chat_videos(self, chat_id, before_id=0, include_documents=True, max_pages=2):
        res = self.search_chat_videos(chat_id, "", before_id=before_id, include_documents=include_documents, limit=30)
        return {
            "chat": res["chat"],
            "items": res["items"],
            "next_from_id": res["next_from_id"],
            "has_more": res["has_more"],
        }

    def search_chat_videos(self, chat_id, query, before_id=0, include_documents=True, limit=30):
        chat = self.ensure_chat(chat_id)
        title = chat.get("title") or ""
        cursor = int(before_id or 0)
        filters = [{"@type": "searchMessagesFilterVideo"}]
        if include_documents:
            filters.append({"@type": "searchMessagesFilterDocument"})
        found = {}
        for f in filters:
            resp = self.request({
                "@type": "searchChatMessages",
                "chat_id": int(chat_id),
                "topic_id": None,
                "query": query,
                "sender_id": None,
                "from_message_id": cursor,
                "offset": 0,
                "limit": min(int(limit) + 1, 100),
                "filter": f,
            }, timeout=30)
            for m in resp.get("messages") or []:
                mid = m.get("id") or 0
                if cursor and mid >= cursor:
                    continue
                it = media_item(m, title)
                if not it:
                    continue
                if it.get("kind") == "document" and not include_documents:
                    continue
                found[mid] = it
        items = sorted(found.values(), key=lambda x: -(x.get("message_id") or 0))
        has_more = len(items) > limit
        items = items[:limit]
        next_from = min((it.get("message_id") or 0 for it in items), default=0) if has_more else 0
        return {
            "chat": chat,
            "query": query,
            "items": items,
            "next_from_id": next_from,
            "has_more": bool(has_more and next_from),
        }

    def get_recent_messages(self, chat_id, limit=50):
        resp = self.request({
            "@type": "getChatHistory",
            "chat_id": int(chat_id),
            "from_message_id": 0,
            "offset": 0,
            "limit": min(int(limit), 100),
            "only_local": False,
        }, timeout=30)
        return resp.get("messages") or []

    def get_chat_messages_page(self, chat_id, before_id=0, limit=30):
        """获取聊天历史（升序：旧→新）。before_id>0 时取比该 ID 更早的 limit 条消息。"""
        lim = max(1, min(int(limit or 30), 100))
        if before_id and int(before_id) > 0:
            resp = self.request({
                "@type": "getChatHistory",
                "chat_id": int(chat_id),
                "from_message_id": int(before_id),
                "offset": -1,
                "limit": lim,
                "only_local": False,
            }, timeout=30)
        else:
            resp = self.request({
                "@type": "getChatHistory",
                "chat_id": int(chat_id),
                "from_message_id": 0,
                "offset": 0,
                "limit": lim,
                "only_local": False,
            }, timeout=30)
        msgs = [m for m in (resp.get("messages") or []) if m and m.get("id")]
        msgs.sort(key=lambda m: m["id"])
        return msgs

    def send_message(self, chat_id, text):
        return self.request({
            "@type": "sendMessage",
            "chat_id": int(chat_id),
            "topic_id": None,
            "reply_to": None,
            "options": None,
            "reply_markup": None,
            "input_message_content": {
                "@type": "inputMessageText",
                "text": {"@type": "formattedText", "text": text, "entities": []},
                "link_preview_options": None,
                "clear_draft": False,
            },
        }, timeout=30)

    def click_callback(self, chat_id, message_id, data_b64):
        return self.request({
            "@type": "getCallbackQueryAnswer",
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "payload": {"@type": "callbackQueryPayloadData", "data": data_b64},
        }, timeout=30)

    # ---------- files ----------
    def download_file(self, file_id):
        return self.request({
            "@type": "downloadFile",
            "file_id": int(file_id),
            "priority": 32,
            "offset": 0,
            "limit": 0,
            "synchronous": False,
        }, timeout=60)

    def delete_file(self, file_id):
        return self.request({"@type": "deleteFile", "file_id": int(file_id)}, timeout=20)

    def get_version(self):
        try:
            r = self.execute({"@type": "getOption", "name": "version"})
            return (r or {}).get("value") or ""
        except Exception:
            return ""
