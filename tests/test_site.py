from html.parser import HTMLParser
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.links = []
        self.lesson_cards = 0
        self.prompts = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "article" and "lesson" in attrs.get("class", "").split():
            self.lesson_cards += 1
        if attrs.get("data-prompt"):
            self.prompts += 1


class SiteTests(unittest.TestCase):
    def test_main_page_has_academy_and_news_sections(self):
        parser = PageParser()
        parser.feed((ROOT / "index.html").read_text(encoding="utf-8"))
        self.assertIn("news", parser.ids)
        self.assertTrue(any(link == "academy.html" for link in parser.links))

    def test_academy_contains_practical_lessons_and_copy_prompts(self):
        parser = PageParser()
        parser.feed((ROOT / "academy.html").read_text(encoding="utf-8"))
        self.assertGreaterEqual(parser.lesson_cards, 6)
        self.assertGreaterEqual(parser.prompts, 6)
        self.assertIn("lesson-list", parser.ids)

    def test_internal_page_links_exist(self):
        for page in ("index.html", "academy.html"):
            parser = PageParser()
            parser.feed((ROOT / page).read_text(encoding="utf-8"))
            for link in parser.links:
                if link.startswith(("http://", "https://", "mailto:", "tel:", "#")):
                    continue
                self.assertTrue((ROOT / link.split("#", 1)[0]).exists(), f"{page}: missing {link}")


if __name__ == "__main__":
    unittest.main()
