import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chat_view import format_chat_message


class ChatViewTest(unittest.TestCase):
    def test_text_message_with_buttons(self):
        data_b64 = base64.b64encode(b"page:2").decode()
        msg = {
            "id": 123, "chat_id": 7487350635, "date": 1798100000, "is_outgoing": False,
            "content": {"@type": "messageText", "text": {"text": "找到以下结果，请点击选择："}},
            "reply_markup": {
                "@type": "replyMarkupInlineKeyboard",
                "rows": [
                    [{"text": "下一页", "type": {"@type": "inlineKeyboardButtonTypeCallback", "data": data_b64}},
                     {"text": "官网", "type": {"@type": "inlineKeyboardButtonTypeUrl", "url": "https://example.com"}}],
                ],
            },
        }
        m = format_chat_message(msg, "优影臻享")
        self.assertEqual(m["message_id"], 123)
        self.assertFalse(m["outgoing"])
        self.assertEqual(m["text"], "找到以下结果，请点击选择：")
        self.assertIsNone(m["media"])
        self.assertEqual(len(m["buttons"]), 1)
        self.assertEqual(m["buttons"][0][0]["kind"], "callback")
        self.assertEqual(m["buttons"][0][0]["data"], data_b64)
        self.assertEqual(m["buttons"][0][1]["kind"], "url")

    def test_video_message_with_caption_and_media(self):
        msg = {
            "id": 124, "chat_id": 99, "date": 1798100010, "is_outgoing": False,
            "content": {
                "@type": "messageVideo",
                "caption": {"text": "第1集 4K画质"},
                "video": {"duration": 120, "file_name": "ep1.mp4", "mime_type": "video/mp4",
                          "video": {"id": 555, "size": 1024000, "local": {"is_downloading_completed": False}}},
            },
        }
        m = format_chat_message(msg, "测试频道")
        self.assertEqual(m["text"], "第1集 4K画质")
        self.assertIsNotNone(m["media"])
        self.assertEqual(m["media"]["file_id"], 555)
        self.assertEqual(m["media"]["chat_title"], "测试频道")

    def test_outgoing_and_nonvideo_fallback(self):
        out = format_chat_message({
            "id": 125, "chat_id": 99, "date": 1, "is_outgoing": True,
            "content": {"@type": "messageText", "text": {"text": "爱情公寓第三季"}},
        })
        self.assertTrue(out["outgoing"])
        self.assertEqual(out["text"], "爱情公寓第三季")
        self.assertEqual(out["buttons"], [])

        doc = format_chat_message({
            "id": 126, "chat_id": 99, "date": 2, "is_outgoing": False,
            "content": {"@type": "messageDocument", "document": {"file_name": "资源列表.txt"}},
        })
        self.assertIsNone(doc["media"])
        self.assertIn("资源列表.txt", doc["text"])


    def test_links_segments_with_emoji_and_xss_guard(self):
        # 构造含 emoji 与中文的文本，offset 按 UTF-16 code unit 计算
        prefix = "🎬 点这里看剧，或者访问 "
        link_text = "点这里看剧"
        start_u16 = len(prefix[:prefix.index(link_text)].encode("utf-16-le")) // 2
        len_u16 = len(link_text.encode("utf-16-le")) // 2
        url_part = "https://example.com/a?x=1&y=2"
        tail_u16_start = start_u16 + len_u16 + len("，或者访问 ".encode("utf-16-le")) // 2
        full_text = prefix + url_part + " 结尾"

        msg = {
            "id": 200, "chat_id": 1, "date": 1, "is_outgoing": False,
            "content": {"@type": "messageText", "text": {
                "text": full_text,
                "entities": [
                    {"offset": start_u16, "length": len_u16, "type": {"@type": "textEntityTypeTextUrl", "url": "https://t.me/test_channel"}},
                    {"offset": tail_u16_start, "length": len(url_part), "type": {"@type": "textEntityTypeUrl"}},
                ],
            }},
        }
        m = format_chat_message(msg)
        links = [s for s in m["segments"] if s["type"] == "link"]
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0]["text"], link_text)
        self.assertEqual(links[0]["url"], "https://t.me/test_channel")
        self.assertEqual(links[1]["text"], url_part)
        self.assertEqual(links[1]["url"], url_part)
        # 拼接所有片段必须 100% 还原原文本（emoji 偏移不错位）
        self.assertEqual("".join(s["text"] for s in m["segments"]), full_text)

        # javascript: 恶意链接不生成 link 片段
        bad = format_chat_message({
            "id": 201, "chat_id": 1, "date": 1,
            "content": {"@type": "messageText", "text": {
                "text": "点我", "entities": [{"offset": 0, "length": 2, "type": {"@type": "textEntityTypeTextUrl", "url": "javascript:alert(1)"}}],
            }},
        })
        self.assertFalse(any(s["type"] == "link" for s in bad["segments"]))


if __name__ == "__main__":
    unittest.main()
