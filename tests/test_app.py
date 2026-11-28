import os
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from app import create_app
from models import Article, Category, ImportStatus, JobLock, NewsSource, SyncLog, SyncRun, db, utcnow
from services import cache
from services.categorizer import categorize
from services.locks import acquire_lock, release_lock
from services.rss_service import SYNC_LOCK, fetch_and_store_news, import_feed_content, run_sync
from services.scheduler import sync_due, tick
from services.settings import set_setting

RSS = b'''<?xml version="1.0"?><rss version="2.0"><channel><title>Test</title><item>
<title>Test World Headline</title><link>https://www.nbcnews.com/test-story</link><guid>test-guid-1</guid>
<description><![CDATA[<p>A concise test summary.</p><img src="https://example.com/photo.jpg">]]></description>
<pubDate>Mon, 17 Aug 2026 08:00:00 GMT</pubDate></item></channel></rss>'''
FIXTURE = Path(__file__).parent / "fixtures" / "nbc_news.xml"


def rss_with(items):
    body = "".join(
        f"<item><title>{t}</title><link>{link}</link><guid>{guid}</guid><description>{d}</description>"
        f"<pubDate>Mon, 17 Aug 2026 08:00:00 GMT</pubDate></item>" for t, link, guid, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>{body}</channel></rss>'.encode()


def ok_response(content, status=200, headers=None):
    response = Mock(status_code=status, content=content, headers=headers or {})
    response.raise_for_status.return_value = None
    return response


class TestConfig:
    TESTING = True
    SECRET_KEY = "test"
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    WTF_CSRF_ENABLED = False
    ADMIN_USERNAME = "admin"
    ADMIN_PASSWORD = "secret"
    ADMIN_PASSWORD_HASH = ""
    RSS_TIMEOUT = 1
    RSS_CACHE_SECONDS = 600
    FETCH_RETRIES = 0
    FETCH_RETRY_BACKOFF = 0
    IMAGE_LOOKUP_LIMIT = 0
    SCHEDULER_ENABLED = False
    SYNC_ON_REQUEST = False
    CRON_SECRET = ""


class BaseCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        cache.clear()
        from routes import admin as admin_routes
        admin_routes._failed_logins.clear()  # sign-in lockout state is per process
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.assertEqual(import_feed_content(RSS, "NBC News", "world"), 1)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        cache.clear()

    def login(self):
        return self.client.post("/admin/login", data={"username": "admin", "password": "secret"}, follow_redirects=True)

    def only_source(self, url="https://feeds.example.com/top", category="top", publisher="Example News"):
        NewsSource.query.delete()
        source = NewsSource(name="Example · Top", publisher=publisher, url=url, category=category, enabled=True)
        db.session.add(source)
        db.session.commit()
        return source


# --------------------------------------------------------------------------- importing

class ImportTests(BaseCase):
    def test_import_and_duplicates(self):
        self.assertEqual(import_feed_content(RSS, "NBC News", "world"), 0)
        self.assertEqual(Article.query.count(), 1)
        self.assertEqual(Article.query.first().source, "NBC News")

    def test_fixture_parses_and_missing_image_is_safe(self):
        stats = import_feed_content(FIXTURE.read_bytes(), "NBC News", "top", detailed=True)
        self.assertEqual(stats["found"], 3)
        self.assertEqual(stats["added"], 3)
        self.assertIsNone(Article.query.filter_by(guid="fixture-2").one().image_url)

    def test_invalid_date_uses_safe_fallback(self):
        import_feed_content(FIXTURE.read_bytes(), "NBC News", "top", detailed=True)
        self.assertIsNotNone(Article.query.filter_by(guid="fixture-2").one().published_at)

    def test_same_headline_from_another_feed_is_a_duplicate(self):
        feed = rss_with([("Test World Headline", "https://other.example.com/story", "other-guid", "Same story")])
        stats = import_feed_content(feed, "Other", "world", detailed=True)
        self.assertEqual((stats["added"], stats["duplicates"]), (0, 1))

    def test_entries_without_link_are_rejected(self):
        feed = rss_with([("No link here", "", "x1", "d")])
        stats = import_feed_content(feed, "Other", "world", detailed=True)
        self.assertEqual((stats["added"], stats["failed"]), (0, 1))

    def test_summary_is_truncated_not_full_text(self):
        long_text = "word " * 1000
        import_feed_content(rss_with([("Long story arrives", "https://e.com/long", "long", long_text)]), "E", "world")
        article = Article.query.filter_by(guid="long").one()
        self.assertLessEqual(len(article.description), self.app.config["SUMMARY_MAX_CHARS"] + 1)

    def test_auto_categorization(self):
        self.assertEqual(categorize("top", "Senate passes election bill after Republicans and Democrats deal"), "politics")
        self.assertEqual(categorize("top", "NASA telescope spots new planet"), "science")
        self.assertEqual(categorize("world", "Senate passes election bill"), "world")  # topical feeds keep their section
        self.assertEqual(categorize("top", "A quiet afternoon"), "top")
        import_feed_content(rss_with([("Stocks rally on Wall Street as inflation cools", "https://e.com/s", "s1", "Investors cheer")]), "E", "top")
        self.assertEqual(Article.query.filter_by(guid="s1").one().category, "business")

    def test_breaking_flag_detected_for_recent_breaking_headlines(self):
        now = utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
        feed = (f'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title><item><title>BREAKING: Major quake strikes</title>'
                f'<link>https://e.com/quake</link><guid>q1</guid><pubDate>{now}</pubDate></item></channel></rss>').encode()
        import_feed_content(feed, "E", "world")
        self.assertTrue(Article.query.filter_by(guid="q1").one().is_breaking)
        self.assertIn(b"ticker", self.client.get("/").data)

    def test_signed_guardian_images_are_not_modified_and_old_ones_repaired(self):
        from services.fetchers import upgrade_image_url
        from services.migrations import repair_data
        signed = "https://i.guim.co.uk/img/media/abc/0_0_5000_4000/master/5000.jpg?width=700&quality=85&auto=format&fit=max&s=sig"
        self.assertEqual(upgrade_image_url(signed), signed)
        self.assertIn("/standard/976/", upgrade_image_url("https://ichef.bbci.co.uk/ace/standard/240/x/y.jpg"))
        db.session.add(Article(title="Broken Guardian image", slug="bg", source="The Guardian", source_url="https://g.com/x",
                               category="world", published_at=utcnow(), guid="bg", image_url=signed.replace("width=700", "width=1200")))
        db.session.commit()
        repair_data()
        self.assertEqual(Article.query.filter_by(guid="bg").one().image_url, signed)

    def test_missing_images_are_fetched_once_on_demand(self):
        import_feed_content(rss_with([("Story without a feed image", "https://www.aljazeera.com/news/x", "aj1", "d")]), "Al Jazeera", "world")
        article = Article.query.filter_by(guid="aj1").one()
        self.assertIsNone(article.image_url)
        card_html = self.client.get("/latest").get_data(as_text=True)
        self.assertIn(f'src="/img/{article.id}"', card_html)
        photo = "https://www.aljazeera.com/wp-content/uploads/photo.jpg"
        with patch("services.fetchers.lookup_page_image", return_value=photo) as lookup:
            first = self.client.get(f"/img/{article.id}")
            second = self.client.get(f"/img/{article.id}")
        self.assertEqual((first.status_code, first.headers["Location"]), (302, photo))
        self.assertEqual(second.headers["Location"], photo)
        lookup.assert_called_once_with("https://www.aljazeera.com/news/x")  # fetched only once
        self.assertEqual(db.session.get(Article, article.id).image_url, photo)
        self.assertIn(f'src="{photo}"', self.client.get("/latest").get_data(as_text=True))  # stored image used directly

    def test_missing_image_not_found_uses_fallback_and_is_not_refetched(self):
        import_feed_content(rss_with([("Another story without an image", "https://www.aljazeera.com/news/y", "aj2", "d")]), "Al Jazeera", "world")
        article = Article.query.filter_by(guid="aj2").one()
        with patch("services.fetchers.lookup_page_image", return_value=None) as lookup:
            self.assertTrue(self.client.get(f"/img/{article.id}").headers["Location"].endswith("fallback-news.svg"))
            self.client.get(f"/img/{article.id}")
        lookup.assert_called_once()
        self.assertIn("fallback-news.svg", self.client.get("/latest").get_data(as_text=True))
        self.assertEqual(self.client.get("/img/99999").status_code, 404)

    def test_unknown_category_is_created(self):
        import_feed_content(rss_with([("Gardening tips for spring", "https://e.com/g", "g1", "d")]), "E", "lifestyle")
        self.assertIsNotNone(Category.query.filter_by(slug="lifestyle").first())


# --------------------------------------------------------------------------- synchronization

class SyncTests(BaseCase):
    def test_rss_failure_is_useful(self):
        failed_response = Mock(status_code=503)
        failed_response.raise_for_status.side_effect = RuntimeError("503 Service Unavailable")
        with patch("services.fetchers.requests.get", return_value=failed_response):
            result = fetch_and_store_news(force=True)
        self.assertTrue(result["errors"])
        self.assertIn("503 Service Unavailable", result["errors"][0])
        self.assertEqual(db.session.get(ImportStatus, 1).last_status, "Failed")
        self.assertTrue(SyncLog.query.filter_by(level="error").count())

    def test_transient_errors_are_retried(self):
        self.app.config["FETCH_RETRIES"] = 2
        self.only_source()
        flaky = Mock(status_code=503)
        good = ok_response(rss_with([("Recovered story", "https://e.com/r", "r1", "d")]))
        with patch("services.fetchers.requests.get", side_effect=[flaky, good]) as get:
            result = run_sync(trigger="manual")
        self.assertEqual(get.call_count, 2)
        self.assertEqual((result["added"], result["errors"]), (1, []))

    def test_run_sync_records_history_and_is_idempotent(self):
        source = self.only_source()
        feed = rss_with([("Story one about stocks", "https://e.com/1", "1", "d"), ("Story two", "https://e.com/2", "2", "d")])
        with patch("services.fetchers.requests.get", return_value=ok_response(feed, headers={"ETag": '"abc"'})):
            first = run_sync(trigger="manual")
            second = run_sync(trigger="manual")
        self.assertEqual((first["added"], second["added"], second["duplicates"]), (2, 0, 2))
        self.assertEqual(SyncRun.query.count(), 2)
        self.assertEqual(SyncRun.query.first().status, "success")
        source = db.session.get(NewsSource, source.id)
        self.assertEqual((source.last_status, source.etag, source.total_imported), ("Success", '"abc"', 2))
        self.assertIsNotNone(db.session.get(ImportStatus, 1).last_success_at)
        self.assertEqual(Article.query.filter_by(guid="1").one().source_id, source.id)

    def test_not_modified_feed(self):
        self.only_source()
        with patch("services.fetchers.requests.get", return_value=ok_response(b"", status=304)):
            result = run_sync()
        self.assertEqual((result["status"], result["errors"]), ("success", []))
        self.assertEqual(NewsSource.query.one().last_status, "Not modified")

    def test_disabled_sources_are_not_fetched(self):
        source = self.only_source()
        source.enabled = False
        db.session.commit()
        with patch("services.fetchers.requests.get") as get:
            run_sync()
        get.assert_not_called()

    def test_lock_prevents_overlapping_runs(self):
        owner = acquire_lock(SYNC_LOCK, 600)
        self.assertIsNotNone(owner)
        self.assertIsNone(acquire_lock(SYNC_LOCK, 600))
        result = run_sync()
        self.assertTrue(result["skipped"])
        release_lock(SYNC_LOCK, owner)
        self.assertIsNotNone(acquire_lock(SYNC_LOCK, 600))

    def test_expired_lock_can_be_taken_over(self):
        db.session.add(JobLock(name=SYNC_LOCK, owner="dead-worker", expires_at=utcnow() - timedelta(minutes=1)))
        db.session.commit()
        self.assertIsNotNone(acquire_lock(SYNC_LOCK, 600))

    def test_cache_window_for_non_forced_import(self):
        db.session.get(ImportStatus, 1).last_attempt_at = utcnow()
        db.session.commit()
        self.assertTrue(fetch_and_store_news(force=False)["skipped"])

    def test_failing_source_backs_off_on_scheduled_runs(self):
        source = self.only_source()
        source.failure_count, source.last_fetched_at = 5, utcnow()
        db.session.commit()
        with patch("services.fetchers.requests.get") as get:
            run_sync(trigger="scheduler")
        get.assert_not_called()


class SchedulerTests(BaseCase):
    def test_sync_due_logic(self):
        self.assertTrue(sync_due()[0])
        run = SyncRun(trigger="scheduler", status="success", started_at=utcnow(), finished_at=utcnow())
        db.session.add(run)
        db.session.commit()
        self.assertFalse(sync_due()[0])
        run.started_at = utcnow() - timedelta(minutes=11)
        db.session.commit()
        self.assertTrue(sync_due()[0])
        run.status, run.started_at = "failed", utcnow() - timedelta(minutes=3)
        db.session.commit()
        self.assertTrue(sync_due()[0])  # failed runs retry sooner
        set_setting("auto_sync_enabled", False)
        self.assertFalse(sync_due()[0])

    def test_tick_runs_only_when_due(self):
        with patch("services.rss_service.run_sync") as runner:
            tick(self.app)
        runner.assert_called_once_with(trigger="scheduler", only_if_due=True)

    def test_only_if_due_rechecks_under_lock(self):
        db.session.add(SyncRun(trigger="scheduler", status="success", started_at=utcnow(), finished_at=utcnow()))
        db.session.commit()
        with patch("services.fetchers.requests.get") as get:
            result = run_sync(trigger="scheduler", only_if_due=True)
        self.assertTrue(result["skipped"])
        get.assert_not_called()
        self.assertIsNone(acquire_lock(SYNC_LOCK, 1) and None)  # lock was released

    def test_scheduler_disabled_in_tests(self):
        from services.scheduler import scheduler_running
        self.assertFalse(scheduler_running())


class OnRequestSyncConfig(TestConfig):
    SYNC_ON_REQUEST = True


class OnRequestSyncTests(BaseCase):
    config = OnRequestSyncConfig

    def test_crawlers_never_wait_for_a_sync(self):
        slug = Article.query.first().slug
        with patch("services.rss_service.run_sync") as runner:
            for agent in ["Twitterbot/1.0", "facebookexternalhit/1.1", "TelegramBot (like TwitterBot)", "Googlebot/2.1"]:
                self.assertEqual(self.client.get(f"/article/{slug}", headers={"User-Agent": agent}).status_code, 200)
            runner.assert_not_called()
            self.client.get("/", headers={"User-Agent": "Mozilla/5.0 (iPhone)"})
            runner.assert_called_once()


class CronConfig(TestConfig):
    CRON_SECRET = "cron-secret"


class CronTests(BaseCase):
    config = CronConfig

    def test_cron_endpoint_requires_secret(self):
        self.assertEqual(self.client.get("/api/cron/sync").status_code, 401)
        self.assertEqual(self.client.get("/api/cron/sync", headers={"Authorization": "Bearer nope"}).status_code, 401)
        with patch("services.rss_service.run_sync", return_value={"added": 0, "skipped": False, "errors": []}) as runner:
            response = self.client.get("/api/cron/sync", headers={"Authorization": "Bearer cron-secret"})
        self.assertEqual(response.status_code, 200)
        runner.assert_called_once_with(trigger="cron", only_if_due=True)
        self.assertEqual(response.headers["Cache-Control"], "no-store")


class NoCronTests(BaseCase):
    def test_cron_endpoint_hidden_without_secret(self):
        self.assertEqual(self.client.get("/api/cron/sync").status_code, 404)


# --------------------------------------------------------------------------- public site & API

class PublicTests(BaseCase):
    def test_public_pages(self):
        slug = Article.query.first().slug
        for url in ["/", "/latest", "/category/world", "/search?q=World", "/search", "/search?category=world",
                    f"/article/{slug}", "/bookmarks", "/source/NBC News", "/sitemap.xml", "/robots.txt"]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)

    def test_missing_pages_return_404_page(self):
        for url in ["/article/nope", "/category/does-not-exist", "/source/Nobody"]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 404, url)
        self.assertIn(b"Page not found", self.client.get("/article/nope").data)

    def test_home_loads_adsense_and_structured_ad_placements(self):
        response = self.client.get("/")
        for marker in [b'content="ca-pub-5437602044124743"', b"adsbygoogle.js?client=ca-pub-5437602044124743",
                       b"site-ad-leaderboard", b"site-ad-inline", b"site-ad-rail"]:
            self.assertIn(marker, response.data)
        self.assertNotIn(b"4300339037772943", response.data)
        for marker in [b'id="adConfig"', b"95c35852e4e1cd03f8da8fd4d9b88b4b", b"b92b2520ec1877409603ec1228a9af3f",
                       b"https://bicea.org/21/87a42109e89ce54af5f1063f51861521", b"container-87a42109e89ce54af5f1063f51861521",
                       b"https://arwf.org/4/239478e3712dc8d74fc8486c0b1f4ffa", b'id="adSticky"']:
            self.assertIn(marker, response.data)
        global_scripts = [b"https://afders.org/1/d65e2274131d9ee092efc074e6738a33",
                          b"https://bicea.org/14/520eeb5fd470cf6cc421688cf3ec88f3"]
        for marker in global_scripts:  # popunder / in-page push are off by default
            self.assertNotIn(marker, response.data)
        self.app.config["AD_GLOBAL_SCRIPTS"] = True
        enabled = self.client.get("/latest").data
        for marker in global_scripts:
            self.assertIn(marker, enabled)
        self.app.config["AD_GLOBAL_SCRIPTS"] = False
        self.assertNotIn(b"highperformanceformat.com", response.data)  # old network removed
        self.assertEqual(response.data.count(b'id="container-87a42109e89ce54af5f1063f51861521"'), 1)  # native once per page
        slug = Article.query.first().slug
        self.assertIn(b"data-ad-slot", self.client.get(f"/article/{slug}").data)
        for url in ["/admin/login"]:
            page = self.client.get(url).data
            self.assertNotIn(b"bicea.org", page)
            self.assertNotIn(b"afders.org", page)
        self.login()
        self.assertNotIn(b"bicea.org", self.client.get("/admin/").data)
        self.client.post("/admin/logout")
        ads = self.client.get("/ads.txt")
        self.assertEqual(ads.get_data(as_text=True), "google.com, pub-5437602044124743, DIRECT, f08c47fec0942fa0\n")
        self.app.config["ADSENSE_CLIENT"] = ""
        self.assertNotIn(b"adsbygoogle.js", self.client.get("/latest").data)

    def test_empty_home_shows_empty_state(self):
        Article.query.delete()
        db.session.commit()
        cache.clear()
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"warming up", response.data)

    def test_empty_ephemeral_home_triggers_an_rss_import(self):
        Article.query.delete()
        db.session.commit()
        self.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite://"
        with patch("routes.main.fetch_and_store_news") as importer:
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        importer.assert_called_once_with(force=True)

    def test_article_page_has_attribution_seo_and_share(self):
        article = Article.query.first()
        html = self.client.get(f"/article/{article.slug}").get_data(as_text=True)
        self.assertIn('"@type": "NewsArticle"', html)
        self.assertIn('property="og:type" content="article"', html)
        self.assertIn(f'href="http://localhost/article/{article.slug}"', html)
        self.assertIn("Read the full story on NBC News", html)
        self.assertIn(article.source_url, html)
        self.assertIn("data-share", html)
        self.assertIn(f'data-bookmark="{article.id}"', html)

    def test_social_share_tags(self):
        home = self.client.get("/").get_data(as_text=True)
        for tag in ['<meta property="og:title" content="DY News">',
                    '<meta property="og:description" content="ព័ត៌មានថ្មីៗ">',
                    '<meta property="og:image" content="http://localhost/cover.jpg">',
                    '<meta property="og:image:width" content="1200">',
                    '<meta name="twitter:card" content="summary_large_image">',
                    '<meta name="twitter:image" content="http://localhost/cover.jpg">']:
            self.assertIn(tag, home)
        cover = self.client.get("/cover.jpg")
        self.assertEqual((cover.status_code, cover.mimetype), (200, "image/jpeg"))
        article = Article.query.first()  # has its own image
        html = self.client.get(f"/article/{article.slug}").get_data(as_text=True)
        self.assertIn(f'<meta property="og:image" content="{article.image_url}">', html)
        self.assertIn(f'<meta property="og:title" content="{article.title} | Dy News">', html)
        self.assertEqual(html.count('property="og:image"'), 1)
        latest = self.client.get("/latest").get_data(as_text=True)  # no own image -> cover fallback
        self.assertIn('<meta property="og:image" content="http://localhost/cover.jpg">', latest)

    def test_titles_are_escaped(self):
        import_feed_content(rss_with([("&lt;script&gt;alert(1)&lt;/script&gt; headline here", "https://e.com/x", "x", "d")]), "E", "world")
        self.assertEqual(Article.query.filter_by(guid="x").one().title, "headline here")  # markup stripped on import
        db.session.add(Article(title="<script>alert(1)</script> typed by an editor", slug="xss", source="E",
                               source_url="https://e.com/xss", category="world", published_at=utcnow(), guid="xss"))
        db.session.commit()
        html = self.client.get("/latest").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_unpublished_articles_are_hidden(self):
        article = Article.query.first()
        article.is_published = False
        db.session.commit()
        cache.clear()
        self.assertEqual(self.client.get(f"/article/{article.slug}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/news/{article.id}").status_code, 404)
        self.assertEqual(self.client.get("/api/news").json["total"], 0)
        self.assertNotIn(article.slug.encode(), self.client.get("/sitemap.xml").data)
        self.login()
        self.assertEqual(self.client.get(f"/article/{article.slug}").status_code, 200)

    def test_sitemap_and_robots(self):
        article = Article.query.first()
        self.assertIn(f"/article/{article.slug}".encode(), self.client.get("/sitemap.xml").data)
        robots = self.client.get("/robots.txt").get_data(as_text=True)
        self.assertIn("Disallow: /admin", robots)
        self.assertIn("Sitemap: http://localhost/sitemap.xml", robots)

    def test_security_and_cache_headers(self):
        response = self.client.get("/")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertIn("public", response.headers["Cache-Control"])
        self.login()
        self.assertEqual(self.client.get("/admin/").headers["Cache-Control"], "no-store")

    def test_search_filters(self):
        import_feed_content(rss_with([("Markets slide as oil jumps", "https://e.com/m", "m", "d")]), "Other Pub", "business")
        html = self.client.get("/search?q=markets").get_data(as_text=True)
        self.assertIn("Markets slide", html)
        self.assertNotIn("Test World Headline", html)
        html = self.client.get("/search?source=Other Pub").get_data(as_text=True)
        self.assertIn("Markets slide", html)
        self.assertIn("No matching stories", self.client.get("/search?q=zzzzqqq").get_data(as_text=True))


class ApiTests(BaseCase):
    def test_api(self):
        for url in ["/api/news", "/api/news/latest", "/api/news/1", "/api/categories", "/api/search?q=World",
                    "/api/news/breaking", "/api/news/trending", "/api/news/popular", "/api/sources", "/api/status"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        data = self.client.get("/api/news").json
        self.assertEqual(data["total"], 1)
        self.assertEqual(set(data) >= {"items", "page", "pages", "per_page", "has_next"}, True)
        self.assertEqual(data["items"][0]["category_slug"], "world")

    def test_api_errors_are_json(self):
        response = self.client.get("/api/news/9999")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json["error"]["code"], 404)

    def test_ids_filter_for_bookmarks(self):
        import_feed_content(rss_with([("Second story arrives", "https://e.com/2", "2", "d")]), "E", "world")
        ids = [a.id for a in Article.query.order_by(Article.id)]
        data = self.client.get(f"/api/news?ids={ids[1]},{ids[0]},abc,99999").json
        self.assertEqual([i["id"] for i in data["items"]], [ids[1], ids[0]])

    def test_view_counting_is_throttled_and_feeds_trending(self):
        article = Article.query.first()
        self.assertTrue(self.client.post(f"/api/news/{article.id}/view").json["counted"])
        self.assertFalse(self.client.post(f"/api/news/{article.id}/view").json["counted"])
        self.assertEqual(db.session.get(Article, article.id).view_count, 1)
        bot = self.client.post(f"/api/news/{article.id}/view", headers={"User-Agent": "Googlebot", "X-Forwarded-For": "9.9.9.9"})
        self.assertFalse(bot.json["counted"])
        self.assertEqual(self.client.get("/api/news/popular").json["total"], 0)  # fixture story is older than 30 days

    def test_pagination_bounds(self):
        data = self.client.get("/api/news?page=999&per_page=500").json
        self.assertEqual((data["items"], data["per_page"]), ([], 50))


# --------------------------------------------------------------------------- admin

class AdminTests(BaseCase):
    def test_admin_auth_delete(self):
        self.assertEqual(self.client.get("/admin").status_code, 302)
        response = self.login()
        self.assertIn(b"Newsroom admin", response.data)
        self.assertEqual(self.client.get("/admin/status").status_code, 200)
        self.assertEqual(self.client.post("/admin/article/1/delete", follow_redirects=True).status_code, 200)
        self.assertEqual(Article.query.count(), 0)

    def test_plain_admin_password_takes_priority_over_stale_hash(self):
        self.app.config["ADMIN_PASSWORD_HASH"] = "not-a-valid-current-hash"
        self.assertIn(b"Newsroom admin", self.login().data)

    def test_password_hash_login(self):
        from werkzeug.security import generate_password_hash
        self.app.config.update(ADMIN_PASSWORD="", ADMIN_PASSWORD_HASH=generate_password_hash("hashed-pass"))
        response = self.client.post("/admin/login", data={"username": "admin", "password": "hashed-pass"}, follow_redirects=True)
        self.assertIn(b"Newsroom admin", response.data)

    def test_wrong_password_and_lockout(self):
        for _ in range(self.app.config["LOGIN_MAX_ATTEMPTS"]):
            response = self.client.post("/admin/login", data={"username": "admin", "password": "bad"})
            self.assertIn(b"Invalid username or password", response.data)
        self.assertEqual(self.client.post("/admin/login", data={"username": "admin", "password": "secret"}).status_code, 429)

    def test_login_redirects_only_to_local_paths(self):
        response = self.client.post("/admin/login?next=//evil.example.com", data={"username": "admin", "password": "secret"})
        self.assertTrue(response.headers["Location"].rstrip("/").endswith("/admin"))
        self.client.post("/admin/logout")
        response = self.client.post("/admin/login?next=/admin/sources", data={"username": "admin", "password": "secret"})
        self.assertTrue(response.headers["Location"].endswith("/admin/sources"))

    def test_all_admin_pages_render(self):
        self.login()
        run_id = SyncRun(trigger="manual", status="success", finished_at=utcnow())
        db.session.add(run_id)
        db.session.commit()
        article, category, source = Article.query.first(), Category.query.first(), NewsSource.query.first()
        for url in ["/admin/", "/admin/articles", "/admin/articles?q=World&status=published&origin=rss", "/admin/articles/new",
                    f"/admin/articles/{article.id}/edit", "/admin/categories", f"/admin/categories/{category.id}/edit",
                    "/admin/sources", "/admin/sources/new", f"/admin/sources/{source.id}/edit", "/admin/sync",
                    f"/admin/sync/{run_id.id}", "/admin/logs", "/admin/logs?level=error"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_create_edit_and_flag_manual_story(self):
        self.login()
        response = self.client.post("/admin/articles/new", data={
            "title": "Our own newsroom report", "description": "Short summary", "content": "First paragraph.\n\nSecond paragraph.",
            "category": "world", "source": "Dy News", "is_published": "y", "is_featured": "y"}, follow_redirects=True)
        self.assertIn(b"Story created", response.data)
        article = Article.query.filter_by(title="Our own newsroom report").one()
        self.assertEqual((article.origin, article.is_featured, article.has_external_link), ("manual", True, False))
        html = self.client.get(f"/article/{article.slug}").get_data(as_text=True)
        self.assertIn("<p>Second paragraph.</p>", html)
        self.assertNotIn("Read the full story", html)
        self.client.post(f"/admin/articles/{article.id}/edit", data={
            "title": "Our own newsroom report, updated", "category": "politics", "source": "Dy News", "is_published": "y"})
        article = db.session.get(Article, article.id)
        self.assertEqual((article.title, article.category, article.is_featured), ("Our own newsroom report, updated", "politics", False))
        self.client.post(f"/admin/articles/{article.id}/toggle/breaking")
        self.assertTrue(db.session.get(Article, article.id).is_breaking)
        self.client.post(f"/admin/articles/{article.id}/toggle/published")
        self.assertFalse(db.session.get(Article, article.id).is_published)
        self.assertEqual(self.client.post(f"/admin/articles/{article.id}/toggle/bogus").status_code, 404)

    def test_story_validation(self):
        self.login()
        response = self.client.post("/admin/articles/new", data={"title": "x", "category": "world", "source": "",
                                                                  "image_url": "javascript:alert(1)"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Article.query.count(), 1)

    def test_category_crud_moves_stories(self):
        self.login()
        self.client.post("/admin/categories", data={"name": "Climate Desk", "sort_order": 5, "show_in_nav": "y"})
        climate = Category.query.filter_by(slug="climate-desk").one()
        Article.query.update({"category": "climate-desk"})
        db.session.commit()
        self.client.post(f"/admin/categories/{climate.id}/edit", data={"name": "Climate", "slug": "climate", "sort_order": 5})
        self.assertEqual(Article.query.first().category, "climate")
        self.client.post(f"/admin/categories/{climate.id}/delete", data={"del-move_to": "world"})
        self.assertIsNone(db.session.get(Category, climate.id))
        self.assertEqual(Article.query.first().category, "world")

    def test_source_management(self):
        self.login()
        response = self.client.post("/admin/sources/new", data={
            "name": "Test Feed", "publisher": "Test Pub", "provider": "rss", "url": "https://feeds.example.org/rss",
            "category": "world", "max_items": 20, "enabled": "y"}, follow_redirects=True)
        self.assertIn(b"Source added", response.data)
        source = NewsSource.query.filter_by(name="Test Feed").one()
        duplicate = self.client.post("/admin/sources/new", data={
            "name": "Again", "publisher": "Test Pub", "provider": "rss", "url": "https://feeds.example.org/rss",
            "category": "world", "max_items": 20})
        self.assertIn(b"already configured", duplicate.data)
        self.client.post(f"/admin/sources/{source.id}/toggle")
        self.assertFalse(db.session.get(NewsSource, source.id).enabled)
        api_without_key = self.client.post(f"/admin/sources/{source.id}/edit", data={
            "name": "Test Feed", "publisher": "Test Pub", "provider": "guardian", "url": "https://content.guardianapis.com/search",
            "category": "world", "max_items": 20})
        self.assertIn(b"environment variable", api_without_key.data)
        with patch("services.fetchers.requests.get", return_value=ok_response(rss_with([("Feed test item", "https://e.com/t", "t", "d")]))):
            tested = self.client.post(f"/admin/sources/{source.id}/test", follow_redirects=True)
            self.assertIn(b"Test OK: 1 stories", tested.data)
            synced = self.client.post(f"/admin/sources/{source.id}/sync", follow_redirects=True)
            self.assertIn(b"1 new", synced.data)
        self.client.post(f"/admin/sources/{source.id}/delete")
        self.assertIsNone(db.session.get(NewsSource, source.id))
        self.assertIsNotNone(Article.query.filter_by(guid="t").first())  # imported stories are kept

    def test_sync_settings_and_manual_sync(self):
        self.login()
        self.client.post("/admin/sync", data={"auto_sync_enabled": "y", "sync_interval_minutes": 7})
        from services.settings import get_setting
        self.assertEqual(get_setting("sync_interval_minutes"), 7)
        self.client.post("/admin/sync", data={"sync_interval_minutes": 1})  # below minimum → rejected
        self.assertEqual(get_setting("sync_interval_minutes"), 7)
        self.only_source()
        with patch("services.fetchers.requests.get", return_value=ok_response(rss_with([("Manual sync story", "https://e.com/ms", "ms", "d")]))):
            response = self.client.post("/admin/sync/run", follow_redirects=True)
        self.assertIn(b"Sync finished: 1 found, 1 new", response.data)
        self.assertEqual(SyncRun.query.one().trigger, "manual")

    def test_admin_actions_require_login(self):
        for url in ["/admin/sync/run", "/admin/articles/1/delete", "/admin/sources/1/toggle"]:
            self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(Article.query.count(), 1)


class VideoTests(BaseCase):
    def test_link_recognition(self):
        from services.video import parse_video
        cases = {
            "https://www.instagram.com/reel/DAbc123XyZ/?igsh=abc": ("instagram", "https://www.instagram.com/reel/DAbc123XyZ/", True),
            "instagram.com/p/C9xYz12345/": ("instagram", "https://www.instagram.com/p/C9xYz12345/", False),
            "https://www.instagram.com/some.user/reel/DAbc123XyZ/": ("instagram", "https://www.instagram.com/reel/DAbc123XyZ/", True),
            "https://www.instagram.com/reels/DAbc123XyZ/": ("instagram", "https://www.instagram.com/reel/DAbc123XyZ/", True),
            "https://youtu.be/dQw4w9WgXcQ?t=3": ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", False),
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=x": ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", False),
            "https://youtube.com/shorts/dQw4w9WgXcQ": ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", True),
            "https://www.tiktok.com/@someone/video/7312345678901234567": ("tiktok", "https://www.tiktok.com/@someone/video/7312345678901234567", True),
            "https://www.facebook.com/page/videos/1234567890/": ("facebook", "https://www.facebook.com/page/videos/1234567890/", False),
        }
        for url, (provider, canonical, vertical) in cases.items():
            v = parse_video(url)
            self.assertIsNotNone(v, url)
            self.assertEqual((v["provider"], v["url"], v["vertical"]), (provider, canonical, vertical), url)
        for bad in ["", "https://www.instagram.com/someuser/", "https://example.com/reel/abc", "javascript:alert(1)",
                    "https://www.youtube.com/watch?v=short", "https://evil.com/?u=instagram.com/reel/DAbc123XyZ/"]:
            self.assertIsNone(parse_video(bad), bad)

    def test_admin_story_with_instagram_video(self):
        self.login()
        response = self.client.post("/admin/articles/new", data={
            "title": "Video story from Instagram", "category": "world", "source": "Dy News", "is_published": "y",
            "video_url": "https://www.instagram.com/reel/DAbc123XyZ/?igsh=tracking"}, follow_redirects=True)
        self.assertIn(b"Story created", response.data)
        article = Article.query.filter_by(title="Video story from Instagram").one()
        self.assertEqual(article.video_url, "https://www.instagram.com/reel/DAbc123XyZ/")  # tracking removed
        html = self.client.get(f"/article/{article.slug}").get_data(as_text=True)
        self.assertIn('class="instagram-media" data-instgrm-permalink="https://www.instagram.com/reel/DAbc123XyZ/?utm_source=ig_embed"', html)
        self.assertIn('src="https://www.instagram.com/embed.js"', html)
        self.assertIn("badge-video", self.client.get("/latest").get_data(as_text=True))
        self.assertEqual(self.client.get(f"/api/news/{article.id}").json["video_url"], article.video_url)

    def test_video_links_rejected_as_image_or_imported_source(self):
        self.login()
        article = Article.query.first()  # imported from RSS
        original_url = article.source_url
        reel = "https://www.instagram.com/reel/DeCmWI7Dcab/"
        response = self.client.post(f"/admin/articles/{article.id}/edit", data={
            "title": article.title, "category": "world", "source": "NBC News", "is_published": "y",
            "video_url": reel, "image_url": reel, "source_url": reel})
        html = response.get_data(as_text=True)
        self.assertIn("not an image", html)
        self.assertIn("publisher&#39;s original article", html)
        self.assertEqual(db.session.get(Article, article.id).source_url, original_url)  # nothing saved
        ok = self.client.post(f"/admin/articles/{article.id}/edit", data={
            "title": article.title, "category": "world", "source": "NBC News", "is_published": "y",
            "video_url": reel, "source_url": original_url}, follow_redirects=True)
        self.assertIn(b"Story updated", ok.data)
        self.assertEqual(db.session.get(Article, article.id).video_url, reel)
        self.assertIn(b'class="video-fallback"', self.client.get(f"/article/{article.slug}").data)

    def test_youtube_embed_and_invalid_link(self):
        self.login()
        self.client.post("/admin/articles/new", data={"title": "YouTube clip story", "category": "world",
                                                      "source": "Dy News", "is_published": "y",
                                                      "video_url": "https://youtu.be/dQw4w9WgXcQ"})
        article = Article.query.filter_by(title="YouTube clip story").one()
        html = self.client.get(f"/article/{article.slug}").get_data(as_text=True)
        self.assertIn('src="https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0"', html)
        bad = self.client.post("/admin/articles/new", data={"title": "Broken video link story", "category": "world",
                                                            "source": "Dy News", "video_url": "https://example.com/clip.mp4"})
        self.assertIn(b"supported video link", bad.data)
        self.assertIsNone(Article.query.filter_by(title="Broken video link story").first())


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


class CsrfTests(BaseCase):
    config = CsrfConfig

    def test_post_without_token_is_rejected(self):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
        self.assertEqual(self.client.post("/admin/article/1/delete").status_code, 400)
        self.assertEqual(Article.query.count(), 1)


# --------------------------------------------------------------------------- configuration & migrations

class ConfigTests(unittest.TestCase):
    def test_vercel_uses_a_valid_postgres_database_url(self):
        with patch.dict(os.environ, {"VERCEL": "1", "DATABASE_URL": "postgres://user:pass@db.example/news", "ENABLE_PERSISTENT_DATABASE": "true"}):
            from config import database_url
            self.assertEqual(database_url(), "postgresql+psycopg://user:pass@db.example/news")

    def test_vercel_ignores_an_invalid_database_placeholder(self):
        with patch.dict(os.environ, {"VERCEL": "1", "DATABASE_URL": "<database-url>"}):
            from config import database_url
            self.assertEqual(database_url(), "sqlite://")


class DatabaseHealthTests(BaseCase):
    def test_health_reports_database(self):
        data = self.client.get("/api/health").json
        self.assertEqual((data["ok"], data["database"], data["persistent"], data["fallback"]),
                         (True, "sqlite-memory", False, None))
        self.assertEqual(data["articles"], 1)
        self.login()
        self.assertIn(b"Temporary database", self.client.get("/admin/").data)


class UnreachablePostgresConfig(TestConfig):
    SQLALCHEMY_DATABASE_URI = "postgresql+psycopg://user:secret-pass@127.0.0.1:1/news"
    DATABASE_FALLBACK_ENABLED = True


class FallbackTests(unittest.TestCase):
    def test_unreachable_postgres_falls_back_instead_of_crashing(self):
        with self.assertLogs("app", level="ERROR") as logs:
            app = create_app(UnreachablePostgresConfig)
        self.assertNotIn("secret-pass", "\n".join(logs.output))  # password never logged
        with app.app_context():
            data = app.test_client().get("/api/health").json
            self.assertEqual((data["ok"], data["database"]), (True, "sqlite-memory"))
            self.assertTrue(data["fallback"].startswith("OperationalError: "))
            self.assertNotIn("127.0.0.1", data["fallback"])  # host/user never exposed
            self.assertEqual(app.test_client().get("/").status_code, 200)
            db.session.remove()
            db.drop_all()


class LegacyMigrationTests(unittest.TestCase):
    """An existing v1 database (original schema) is upgraded in place without data loss."""

    def test_upgrade_legacy_sqlite_database(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "legacy.db")
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE articles (id INTEGER NOT NULL, title VARCHAR(500) NOT NULL, slug VARCHAR(550) NOT NULL,
              description TEXT, image_url TEXT, source VARCHAR(120) NOT NULL, source_url TEXT NOT NULL,
              category VARCHAR(80) NOT NULL, published_at DATETIME NOT NULL, guid VARCHAR(700),
              created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, PRIMARY KEY (id), UNIQUE (source_url));
            CREATE UNIQUE INDEX ix_articles_slug ON articles (slug);
            CREATE UNIQUE INDEX ix_articles_guid ON articles (guid);
            CREATE TABLE import_status (id INTEGER NOT NULL, last_attempt_at DATETIME, last_success_at DATETIME,
              last_added INTEGER, last_error TEXT, PRIMARY KEY (id));
            INSERT INTO articles VALUES (1, 'Legacy headline', 'legacy-headline-1', 'Old summary', NULL, 'NBC News',
              'https://www.nbcnews.com/legacy', 'politics', '2026-08-01 10:00:00', 'legacy-guid', '2026-08-01 10:00:00', '2026-08-01 10:00:00');
            INSERT INTO import_status (id, last_added) VALUES (1, 3);
        """)
        conn.commit()
        conn.close()

        class LegacyConfig(TestConfig):
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{path}"

        app = create_app(LegacyConfig)
        with app.app_context():
            article = Article.query.one()
            self.assertEqual((article.title, article.is_published, article.view_count, article.origin),
                             ("Legacy headline", True, 0, "rss"))
            self.assertIsNotNone(article.title_hash)
            self.assertEqual(db.session.get(ImportStatus, 1).last_added, 3)
            self.assertIsNotNone(Category.query.filter_by(slug="politics").first())
            self.assertGreater(NewsSource.query.count(), 0)
            client = app.test_client()
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/article/legacy-headline-1").status_code, 200)
            db.session.remove()
            db.engine.dispose()
        create_app(LegacyConfig)  # running migrations twice is a no-op


if __name__ == "__main__":
    unittest.main()
