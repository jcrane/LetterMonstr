"""Tests for the efficiency changes: article text sent once to Claude, lazy
redirect resolution, header-only IMAP pre-checks, dedup before crawling, and
concurrent batch summaries."""

import threading
from unittest.mock import MagicMock, patch

import pytest

FIREBASE_MOCKS = {
    "firebase_admin": MagicMock(),
    "firebase_admin.auth": MagicMock(),
    "firebase_admin.firestore": MagicMock(),
    "firebase_functions": MagicMock(),
    "firebase_functions.https_fn": MagicMock(),
    "firebase_functions.options": MagicMock(),
    "google.cloud.secretmanager": MagicMock(),
    "google.cloud": MagicMock(),
}


@pytest.fixture(autouse=True)
def _patch_firebase(monkeypatch):
    for mod_name, mock in FIREBASE_MOCKS.items():
        monkeypatch.setitem(__import__("sys").modules, mod_name, mock)


@pytest.fixture()
def generator():
    from src.summarize.generator import SummaryGenerator
    return SummaryGenerator({
        "anthropic_api_key": "",
        "model": "claude-test",
        "max_tokens": 1000,
        "temperature": 0.0,
    })


@pytest.fixture()
def processor():
    from src.summarize.processor import ContentProcessor
    return ContentProcessor({"ad_keywords": []})


BODY = "Newsletter body paragraph about a product launch. " * 8
ARTICLE_A = "Article A text explaining the new model release in detail. " * 10
ARTICLE_B = "Article B text covering the research benchmark results. " * 10
SHORT_ARTICLE = "Brief teaser line from a short crawled page."


def _processed(processor, articles):
    item = {"source": "Daily AI", "content": BODY, "date": "2026-12-01",
            "articles": articles}
    return processor.process_and_deduplicate([item])


class TestArticleTextSentOnce:
    def test_processor_keeps_body_separate(self, processor):
        [item] = _processed(processor, [
            {"title": "A", "url": "https://example.com/news/a-story", "content": ARTICLE_A},
        ])
        # content still carries article text for dedup/fingerprints/batching
        assert ARTICLE_A.strip()[:40] in item["content"]
        assert ARTICLE_A.strip()[:40] not in item["summary_body"]
        assert item["summary_body"].startswith("Newsletter body")

    def test_each_article_appears_once_in_prompt(self, processor, generator):
        items = _processed(processor, [
            {"title": "A", "url": "https://example.com/news/a-story", "content": ARTICLE_A},
            {"title": "B", "url": "https://example.com/news/b-story", "content": ARTICLE_B},
        ])
        text, registry = generator._prepare_content_for_summary(items)
        assert text.count("Article A text") == ARTICLE_A.count("Article A text")
        assert text.count("Article B text") == ARTICLE_B.count("Article B text")
        assert "--- Articles ---" not in text
        assert "Newsletter body" in text
        assert "[[S1]]" in text and "[[S2]]" in text
        assert len(registry) == 2

    def test_short_article_text_is_kept(self, processor, generator):
        items = _processed(processor, [
            {"title": "A", "url": "https://example.com/news/a-story", "content": ARTICLE_A},
            {"title": "S", "url": "https://example.com/news/short", "content": SHORT_ARTICLE},
        ])
        text, _ = generator._prepare_content_for_summary(items)
        assert text.count(SHORT_ARTICLE) == 1

    def test_body_only_item_unchanged(self, processor, generator):
        items = _processed(processor, [])
        text, _ = generator._prepare_content_for_summary(items)
        assert "Newsletter body" in text

    def test_unprocessed_item_falls_back_to_content(self, generator):
        item = {"source": "Raw", "content": BODY, "date": "2026-12-01", "articles": []}
        text, _ = generator._prepare_content_for_summary([item])
        assert "Newsletter body" in text

    def test_articles_only_item_still_summarized(self, processor, generator):
        item = {"source": "Links only", "content": "", "date": "2026-12-01",
                "articles": [{"title": "A", "url": "https://example.com/news/a-story",
                              "content": ARTICLE_A}]}
        items = processor.process_and_deduplicate([item])
        text, registry = generator._prepare_content_for_summary(items)
        assert text.count("Article A text") == ARTICLE_A.count("Article A text")
        assert len(registry) == 1


class TestLazyRedirectResolution:
    def test_stops_resolving_at_limit(self, mock_content_config):
        from src.crawl.crawler import WebCrawler
        crawler = WebCrawler(mock_content_config)
        links = [{"url": f"https://example.com/story/{i}", "title": str(i)}
                 for i in range(40)]
        with patch.object(crawler, "resolve_redirect", side_effect=lambda u: u) as rr:
            result = crawler.get_content_urls(links, limit=5)
        assert [r["url"] for r in result] == [f"https://example.com/story/{i}" for i in range(5)]
        assert rr.call_count == 5

    def test_unresolvable_links_do_not_count(self, mock_content_config):
        from src.crawl.crawler import WebCrawler
        crawler = WebCrawler(mock_content_config)
        links = [{"url": f"https://example.com/story/{i}", "title": str(i)}
                 for i in range(10)]

        def resolve(url):
            return None if url.endswith(("/0", "/2")) else url

        with patch.object(crawler, "resolve_redirect", side_effect=resolve):
            limited = crawler.get_content_urls(links, limit=3)
            unlimited = crawler.get_content_urls(links)
        assert limited == unlimited[:3]


class TestImapPreCheck:
    def _fetcher(self):
        from src.mail_handling.fetcher import EmailFetcher
        return EmailFetcher({
            "fetch_email": "x@example.com", "password": "p",
            "imap_server": "imap.example.com", "imap_port": 993,
            "folders": ["INBOX"], "initial_lookback_days": 7,
        })

    def _mail(self):
        raw = {
            b"1": b"Message-ID: <old@example.com>\r\nSubject: Old\r\n\r\nOld body",
            b"2": b"Message-ID: <new@example.com>\r\nSubject: New\r\n\r\nNew body",
        }
        mail = MagicMock()
        mail.search.return_value = ("OK", [b"1 2"])

        def fetch(e_id, spec):
            if "PEEK" in spec:
                header = raw[e_id].split(b"\r\n")[0] + b"\r\n\r\n"
                return "OK", [(b"N (BODY[HEADER.FIELDS (MESSAGE-ID)] {40}", header), b")"]
            return "OK", [(b"N (RFC822 {60}", raw[e_id]), b")"]

        mail.fetch.side_effect = fetch
        return mail

    def test_processed_email_not_downloaded(self):
        fetcher = self._fetcher()
        mail = self._mail()
        with patch.object(fetcher, "connect", return_value=mail):
            emails = fetcher.fetch_new_emails(
                is_processed=lambda mid: mid == "<old@example.com>")
        assert [e["message_id"] for e in emails] == ["<new@example.com>"]
        full_fetches = [c.args[0] for c in mail.fetch.call_args_list
                        if c.args[1] == "(RFC822)"]
        assert full_fetches == [b"2"]

    def test_without_callback_fetches_everything(self):
        fetcher = self._fetcher()
        mail = self._mail()
        with patch.object(fetcher, "connect", return_value=mail):
            emails = fetcher.fetch_new_emails()
        assert sorted(e["message_id"] for e in emails) == [
            "<new@example.com>", "<old@example.com>"]
        assert all("PEEK" not in c.args[1] for c in mail.fetch.call_args_list)

    def test_precheck_failure_falls_back_to_full_fetch(self):
        fetcher = self._fetcher()
        mail = self._mail()

        def boom(_mid):
            raise RuntimeError("firestore down")

        with patch.object(fetcher, "connect", return_value=mail):
            emails = fetcher.fetch_new_emails(is_processed=boom)
        assert len(emails) == 2


class TestPipeline:
    def test_duplicate_content_is_not_crawled(self, monkeypatch):
        import main
        fs = MagicMock()
        fs.is_email_processed.return_value = False
        fs.content_hash_exists.return_value = True
        monkeypatch.setattr(main, "firestore_db", fs)
        parser = MagicMock()
        parser.parse.return_value = {
            "content": "body " * 50, "content_type": "text",
            "links": [{"url": "https://example.com/story/1"}]}
        crawler = MagicMock()

        email = {"message_id": "<a@example.com>", "subject": "S", "date": "2026-12-01"}
        assert main._process_email(email, parser, crawler) is False

        crawler.crawl.assert_not_called()
        fs.store_links.assert_not_called()
        fs.store_email_content.assert_not_called()
        fs.store_processed_content.assert_not_called()
        fs.store_processed_email.assert_called_once()

    def test_new_content_is_crawled_and_stored(self, monkeypatch):
        import main
        fs = MagicMock()
        fs.is_email_processed.return_value = False
        fs.content_hash_exists.return_value = False
        fs.store_email_content.return_value = "content-doc"
        monkeypatch.setattr(main, "firestore_db", fs)
        links = [{"url": "https://example.com/story/1", "title": "t"}]
        parser = MagicMock()
        parser.parse.return_value = {
            "content": "body " * 50, "content_type": "text", "links": links}
        crawler = MagicMock()
        crawler.crawl.return_value = [
            {"title": "T", "url": "https://example.com/story/1", "content": "x"}]

        email = {"message_id": "<a@example.com>", "subject": "S", "date": "2026-12-01"}
        assert main._process_email(email, parser, crawler) is True

        fs.store_links.assert_called_once_with("content-doc", links)
        crawler.crawl.assert_called_once_with(links)
        fs.store_processed_content.assert_called_once()

    def test_batches_run_concurrently_and_keep_order(self, monkeypatch):
        import main
        fs = MagicMock()
        fs.get_unsummarized_content.return_value = [
            {"id": f"d{i}", "processed_content": {"source": f"S{i}", "content": "c"}}
            for i in range(3)]
        fs.get_recent_summarized_history.return_value = []
        fs.get_recent_summaries.return_value = []
        fs.create_summary.return_value = "sum1"
        monkeypatch.setattr(main, "firestore_db", fs)

        processor = MagicMock()
        processor.process_and_deduplicate.side_effect = lambda items: items
        processor._extract_content_title.return_value = "t"
        processor._extract_meaningful_fingerprint.return_value = "f"
        processor._generate_content_hash.return_value = "h"
        monkeypatch.setattr(main, "ContentProcessor", lambda cfg: processor)
        monkeypatch.setattr(main, "_split_into_batches",
                            lambda items, max_tokens: [[it] for it in items])

        barrier = threading.Barrier(3, timeout=5)

        class FakeGenerator:
            def __init__(self, cfg):
                pass

            def generate_summary(self, batch, **kwargs):
                barrier.wait()  # only passes if all three batches run at once
                return {"summary": f"summary-{batch[0]['source']}",
                        "source_urls": []}

            def combine_summaries(self, summaries):
                return "|".join(summaries)

            def _strip_unvalidated_anchors(self, html, urls):
                return html

        monkeypatch.setattr(main, "SummaryGenerator", FakeGenerator)
        sender = MagicMock()
        sender.send_summary.return_value = True
        monkeypatch.setattr(main, "EmailSender", lambda cfg, pw: sender)

        config = {"content": {}, "llm": {}, "summary": {"frequency": "daily"},
                  "email": {"password": "p"}}
        result = main._do_generate_and_send(config)

        assert result["status"] == "success"
        sender.send_summary.assert_called_once_with(
            "summary-S0|summary-S1|summary-S2")



class TestStoreLinks:
    def test_links_written_in_one_batch(self, monkeypatch):
        from src import firestore_db
        db = MagicMock()
        monkeypatch.setattr(firestore_db, "get_db", lambda: db)
        links = [{"url": f"https://example.com/{i}", "title": str(i)} for i in range(3)]
        links.append({"url": "", "title": "no url"})

        assert firestore_db.store_links("doc1", links) == 3
        batch = db.batch.return_value
        assert batch.set.call_count == 3
        batch.commit.assert_called_once()

    def test_large_link_lists_are_chunked(self, monkeypatch):
        from src import firestore_db
        db = MagicMock()
        monkeypatch.setattr(firestore_db, "get_db", lambda: db)
        links = [{"url": f"https://example.com/{i}"} for i in range(1201)]

        assert firestore_db.store_links("doc1", links) == 1201
        assert db.batch.call_count == 3

    def test_no_links_no_writes(self, monkeypatch):
        from src import firestore_db
        db = MagicMock()
        monkeypatch.setattr(firestore_db, "get_db", lambda: db)
        assert firestore_db.store_links("doc1", []) == 0
        db.batch.assert_not_called()
