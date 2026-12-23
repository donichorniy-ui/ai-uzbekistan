import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import automation_v2 as news
import vip_digest


def valid_news():
    return dict(title_uz="UZ", title_ru="RU", text_uz="Text UZ",
                text_ru="Text RU", image_prompt="Illustration")


class NewsTests(unittest.TestCase):
    def test_retries_provider_json_error(self):
        with patch.object(news, "ask_llm", side_effect=[news.JSONGenerationError(), json.dumps(valid_news())]) as ask:
            self.assertEqual(news.adapt_news("Title", "Text"), valid_news())
        self.assertEqual(ask.call_count, 2)

    def test_retries_invalid_response_and_stops(self):
        with patch.object(news, "ask_llm", side_effect=["{", "{}"]):
            self.assertIsNone(news.adapt_news("Title", "Text"))

    def test_provider_json_error_is_distinct_from_outage(self):
        error = Exception("Failed to generate JSON")
        error.status_code = 400
        client = Mock()
        client.chat.completions.create.side_effect = error
        with patch.object(news, "get_client", return_value=client):
            with self.assertRaises(news.JSONGenerationError):
                news.ask_llm("prompt")

    def test_caption_fits_and_keeps_entities_complete(self):
        content = {key: "<&😀" * 1000 for key in valid_news()}
        caption = news.build_caption(content, "https://example.com/?a=1&b=2")
        self.assertLessEqual(news.visible_len(caption), news.CAPTION_LIMIT)
        self.assertIn("&lt;&amp;", caption)


class VipGuideTests(unittest.TestCase):
    def test_retries_invalid_guide(self):
        guide = dict(title_uz="UZ", title_ru="RU", body_uz="Steps", body_ru="Шаги")
        client = Mock()
        client.chat.completions.create.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=value))])
            for value in ("{}", json.dumps(guide))
        ]
        self.assertEqual(vip_digest.generate_guide(client), guide)
        self.assertEqual(client.chat.completions.create.call_count, 2)

    def test_rejects_oversized_guide(self):
        guide = dict(title_uz="UZ", title_ru="RU", body_uz="😀" * 1000, body_ru="Шаги")
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(guide)))]
        )
        with self.assertRaises(ValueError):
            vip_digest.generate_guide(client)


if __name__ == "__main__":
    unittest.main()
