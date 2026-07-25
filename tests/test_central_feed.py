from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from polybot.core.central_feed import (
    CentralFeedReader,
    CentralFeedPromotionCache,
    CentralFeedService,
    CentralFeedStore,
    CentralFeedUnavailable,
)
from polybot.core.types import Article


def _article(name: str, text: str) -> Article:
    return Article(
        url=f"https://example.com/{name}",
        domain="example.com",
        title=text,
        published_at="2026-07-24T00:00:00+00:00",
        fetched_at="2026-07-24T00:00:01+00:00",
        raw_text=text,
        hash=name,
        source_kind="feed",
    )


def test_service_fetches_union_once_and_deduplicates_restart_rows(tmp_path) -> None:
    calls: list[str] = []

    def fetcher(url, user_agent, **kwargs):
        calls.append(url)
        return [_article("iran", "Iran talks begin")]

    store = CentralFeedStore(tmp_path / "central.sqlite3")
    service = CentralFeedService(
        store=store,
        feed_urls_provider=lambda: ["https://feed.example/rss", "https://feed.example/rss"],
        poll_seconds=2,
        max_workers=4,
        max_entries_per_feed=20,
        retention_hours=72,
        fetcher=fetcher,
    )

    assert service.poll_once(force=True) == {
        "feeds": 1,
        "polled": 1,
        "inserted": 1,
        "errors": 0,
        "pruned": 0,
    }
    assert service.poll_once(force=True) == {
        "feeds": 1,
        "polled": 1,
        "inserted": 0,
        "errors": 0,
        "pruned": 0,
    }
    assert calls == ["https://feed.example/rss", "https://feed.example/rss"]
    status = store.status()
    assert status["active_feeds"] == 1
    assert status["known_feeds"] == 1
    assert status["stored_rows"] == 1
    assert status["inserted_total"] == 1


def test_readers_fan_out_with_independent_filters_and_per_feed_cursors(tmp_path) -> None:
    store = CentralFeedStore(tmp_path / "central.sqlite3")
    store.touch_heartbeat()
    feed_a = "https://feed.example/a"
    feed_b = "https://feed.example/b"
    store.record_success(
        feed_a,
        [
            _article("iran", "Iran negotiations scheduled"),
            _article("sport", "World Cup result"),
        ],
    )
    store.record_success(feed_b, [_article("israel", "Israel ceasefire update")])

    iran_reader = CentralFeedReader(
        store.path,
        tmp_path / "iran-cursor.json",
        stale_after_seconds=60,
    )
    first = iran_reader.read(
        [feed_a],
        include_terms=["iran"],
        exclude_terms=["world cup"],
        limit_per_feed=20,
    )
    assert [article.hash for article in first.articles] == ["iran"]
    iran_reader.ack_pending()
    assert iran_reader.read(
        [feed_a],
        include_terms=["iran"],
        exclude_terms=[],
        limit_per_feed=20,
    ).articles == []

    # Adding a feed later starts that feed at cursor zero. A single global
    # cursor would incorrectly skip this already-ingested row.
    added = iran_reader.read(
        [feed_a, feed_b],
        include_terms=["israel"],
        exclude_terms=[],
        limit_per_feed=20,
    )
    assert [article.hash for article in added.articles] == ["israel"]

    israel_reader = CentralFeedReader(
        store.path,
        tmp_path / "israel-cursor.json",
        stale_after_seconds=60,
    )
    independent = israel_reader.read(
        [feed_b],
        include_terms=["ceasefire"],
        exclude_terms=[],
        limit_per_feed=20,
    )
    assert [article.hash for article in independent.articles] == ["israel"]


def test_reader_fails_closed_on_stale_producer_without_advancing_cursor(tmp_path) -> None:
    store = CentralFeedStore(tmp_path / "central.sqlite3")
    store.record_success("https://feed.example/rss", [_article("x", "Iran update")])
    stale = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE metadata SET value=? WHERE key='service_heartbeat'",
            (stale,),
        )

    cursor = tmp_path / "cursor.json"
    reader = CentralFeedReader(store.path, cursor, stale_after_seconds=30)
    with pytest.raises(CentralFeedUnavailable, match="heartbeat stale"):
        reader.read(
            ["https://feed.example/rss"],
            include_terms=["iran"],
            exclude_terms=[],
            limit_per_feed=20,
        )
    assert not cursor.exists()


def test_service_serializes_requests_per_domain(tmp_path) -> None:
    active: dict[str, int] = {}
    peak: dict[str, int] = {}
    lock = threading.Lock()

    def fetcher(url, user_agent, **kwargs):
        domain = url.split("/", 3)[2]
        with lock:
            active[domain] = active.get(domain, 0) + 1
            peak[domain] = max(peak.get(domain, 0), active[domain])
        time.sleep(0.02)
        with lock:
            active[domain] -= 1
        return []

    service = CentralFeedService(
        store=CentralFeedStore(tmp_path / "central.sqlite3"),
        feed_urls_provider=lambda: [
            "https://aggregator.example/query-a",
            "https://aggregator.example/query-b",
            "https://publisher.example/world",
        ],
        poll_seconds=2,
        max_workers=8,
        max_entries_per_feed=20,
        retention_hours=72,
        fetcher=fetcher,
    )
    assert service.poll_once(force=True)["errors"] == 0
    assert peak["aggregator.example"] == 1


def test_service_rotates_bounded_aggregator_queries_across_cycles(tmp_path) -> None:
    calls: list[str] = []
    urls = [f"https://news.google.com/rss/search?q=query-{index}" for index in range(7)]

    def fetcher(url, user_agent, **kwargs):
        calls.append(url)
        return []

    service = CentralFeedService(
        store=CentralFeedStore(tmp_path / "central.sqlite3"),
        feed_urls_provider=lambda: urls,
        poll_seconds=2,
        aggregator_poll_seconds=30,
        max_urls_per_domain_per_cycle=3,
        max_workers=8,
        max_entries_per_feed=20,
        retention_hours=72,
        fetcher=fetcher,
    )
    assert service.poll_once(force=True)["polled"] == 3
    assert service.poll_once(force=True)["polled"] == 3
    assert service.poll_once(force=True)["polled"] == 3
    assert set(calls[:7]) == set(urls)


def test_publisher_promotion_is_single_flight_across_market_caches(tmp_path) -> None:
    db_path = tmp_path / "central.sqlite3"
    CentralFeedStore(db_path)
    caches = [
        CentralFeedPromotionCache(db_path),
        CentralFeedPromotionCache(db_path),
    ]
    feed_article = _article("shared-story", "Iran talks scheduled")
    barrier = threading.Barrier(2)
    calls = 0
    lock = threading.Lock()

    def promoter(article: Article, user_agent: str) -> Article:
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.1)
        return Article(
            url=article.url,
            domain=article.domain,
            title=article.title,
            published_at=article.published_at,
            fetched_at=article.fetched_at,
            raw_text="full publisher text",
            hash="promoted-shared-story",
            source_kind="article",
        )

    def run(cache: CentralFeedPromotionCache) -> Article | None:
        barrier.wait()
        return cache.promote(feed_article, "ua", promoter=promoter)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, caches))

    assert calls == 1
    assert [result.hash if result else None for result in results] == [
        "promoted-shared-story",
        "promoted-shared-story",
    ]
    status = CentralFeedStore(db_path).status()
    assert status["promotion_cached_rows"] == 1
    assert status["promotion_cache_hits"] == 1


def test_publisher_promotion_failure_is_briefly_shared(tmp_path) -> None:
    db_path = tmp_path / "central.sqlite3"
    CentralFeedStore(db_path)
    cache = CentralFeedPromotionCache(db_path, failure_ttl_seconds=60)
    calls = 0

    def promoter(article: Article, user_agent: str) -> None:
        nonlocal calls
        calls += 1
        return None

    article = _article("blocked-story", "Iran talks update")
    assert cache.promote(article, "ua", promoter=promoter) is None
    assert cache.promote(article, "ua", promoter=promoter) is None
    assert calls == 1
