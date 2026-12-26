import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rules import extract_media, find_inline_callback, match_rule, media_item


def video_msg(file_id=101, size=10 * 1024 * 1024, duration=60, caption="hello world", file_name="a.mp4"):
    return {
        "id": 1001,
        "chat_id": -100123,
        "date": 1700000000,
        "can_be_saved": True,
        "content": {
            "@type": "messageVideo",
            "video": {
                "duration": duration,
                "width": 1920,
                "height": 1080,
                "file_name": file_name,
                "mime_type": "video/mp4",
                "video": {"id": file_id, "size": size, "local": {"is_downloading_completed": False, "path": ""}},
            },
            "caption": {"text": caption},
        },
    }


def doc_msg(file_id=202, size=5 * 1024 * 1024, mime="video/mp4", file_name="movie.mkv", caption="doc"):
    return {
        "id": 1002,
        "chat_id": -100123,
        "date": 1700000001,
        "can_be_saved": True,
        "content": {
            "@type": "messageDocument",
            "document": {
                "file_name": file_name,
                "mime_type": mime,
                "document": {"id": file_id, "size": size, "local": {}},
            },
            "caption": {"text": caption},
        },
    }


class RuleTest(unittest.TestCase):
    def test_extract_video(self):
        m = media_item(video_msg(), "频道A")
        self.assertEqual(m["kind"], "video")
        self.assertEqual(m["file_id"], 101)
        self.assertEqual(m["size"], 10 * 1024 * 1024)
        self.assertEqual(m["duration"], 60)
        self.assertEqual(m["caption"], "hello world")
        self.assertEqual(m["chat_title"], "频道A")

    def test_extract_document_video(self):
        m = media_item(doc_msg())
        self.assertIsNotNone(m)
        self.assertEqual(m["kind"], "document")
        self.assertEqual(m["file_id"], 202)

    def test_non_video_document_ignored(self):
        m = media_item(doc_msg(mime="application/pdf", file_name="a.pdf"))
        self.assertIsNone(m)

    def test_text_message_ignored(self):
        msg = {"id": 1, "content": {"@type": "messageText", "text": {"text": "hi"}}}
        self.assertIsNone(extract_media(msg))

    def test_keywords_any_match(self):
        m = media_item(video_msg(caption="这是一部预告片"))
        rule = {"keywords": "预告, 教程", "include_documents": 1}
        self.assertTrue(match_rule(rule, m))
        rule2 = {"keywords": "教程, 广告", "include_documents": 1}
        self.assertFalse(match_rule(rule2, m))

    def test_exclude(self):
        m = media_item(video_msg(caption="预告片 广告"))
        rule = {"keywords": "预告", "exclude_keywords": "广告", "include_documents": 1}
        self.assertFalse(match_rule(rule, m))

    def test_size_and_duration(self):
        m = media_item(video_msg(size=10 * 1024 * 1024, duration=60))
        self.assertTrue(match_rule({"min_size_mb": 5, "max_size_mb": 20, "min_duration": 30, "max_duration": 120}, m))
        self.assertFalse(match_rule({"min_size_mb": 15}, m))
        self.assertFalse(match_rule({"max_size_mb": 5}, m))
        self.assertFalse(match_rule({"min_duration": 61}, m))
        self.assertFalse(match_rule({"max_duration": 59}, m))

    def test_document_toggle(self):
        m = media_item(doc_msg())
        self.assertFalse(match_rule({"include_documents": 0}, m))
        self.assertTrue(match_rule({"include_documents": 1}, m))

    def test_inline_callback(self):
        data_b64 = base64.b64encode(b"btn:1").decode()
        msg = {
            "reply_markup": {
                "@type": "replyMarkupInlineKeyboard",
                "rows": [[
                    {"text": "获取视频", "type": {"@type": "inlineKeyboardButtonTypeCallback", "data": data_b64}},
                    {"text": "帮助", "type": {"@type": "inlineKeyboardButtonTypeCallback", "data": "x"}},
                ]],
            }
        }
        self.assertEqual(find_inline_callback(msg, "获取"), data_b64)
        self.assertIsNone(find_inline_callback(msg, "不存在"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
