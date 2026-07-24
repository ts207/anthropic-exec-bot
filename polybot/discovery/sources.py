from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .registry import GENERAL_FAST_FEEDS, WIRE_DOMAINS, bing_news_rss, direct_feeds, google_news_rss, official_domains
from .types import MarketContext, SourcePlan


def build_source_plan(context: MarketContext) -> SourcePlan:
    """Derive a per-market source plan FROM the context package.

    The system watches these sources because this market requires them: the
    parties and mediators whose behavior decides the market, wire services,
    the market's stated resolution source, and Google News discovery queries
    built from the decisive-event vocabulary. Requires a rule analysis --
    'no authoritative source plan -> no autonomous entry' is enforced by
    refusing to build a plan for an unanalyzed market.
    """
    analysis = context.rule_analysis
    if analysis is None:
        raise ValueError(f"market {context.market_id} has no rule analysis; refusing to build a source plan")

    rationale: dict[str, list[str]] = {}
    actors = sorted(set(analysis.parties) | set(analysis.mediators))
    actor_domains = official_domains(actors)
    for domain in actor_domains:
        rationale.setdefault(domain, []).append("official domain of a deciding party/mediator")
    for domain in WIRE_DOMAINS:
        rationale.setdefault(domain, []).append("wire service; decisive events are wire-reported")

    resolution_domain = _domain_from_source(context.resolution_source)
    if resolution_domain:
        rationale.setdefault(resolution_domain, []).append("resolution source named by the market")

    # Discovery feeds: one Google News query per (actors x event vocabulary)
    # theme, plus one wire-scoped query. Stable public RSS does not exist for
    # most wires, so Google News RSS is the discovery layer (same approach as
    # the hand-built Iran/Qatar configs).
    actor_terms = [actor.replace("_", " ") for actor in (analysis.parties or actors)][:4]
    keyword_terms = analysis.keywords[:6]
    # Ordered by MEASURED latency, not authority. These markets resolve on "a
    # consensus of credible reporting", and probing (scripts/probe_feeds.sh)
    # found credible outlets publishing 0-30 minutes after an event while the
    # official government feeds ran 2.7-5.6 DAYS behind. So the fast credible
    # feeds lead, official feeds follow (authoritative confirmation, not
    # speed), and aggregators trail (5-15 min indexing lag on top of source).
    official_feeds = direct_feeds(actors)
    fast_feeds = GENERAL_FAST_FEEDS + official_feeds
    for url in GENERAL_FAST_FEEDS:
        rationale.setdefault(url, []).append("credible-reporting feed; measured minutes-fresh, leads the poll order")
    for url in official_feeds:
        rationale.setdefault(url, []).append("official source; authoritative confirmation but measured days behind")
    queries: list[str] = []
    if actor_terms and keyword_terms:
        queries.append(" ".join(actor_terms[:2] + keyword_terms[:2]))
        queries.append(" ".join(actor_terms[:2] + keyword_terms[2:4]) if len(keyword_terms) > 2 else "")
    elif actor_terms:
        queries.append(" ".join(actor_terms[:3]))
    for wire in ("reuters", "AP"):
        if actor_terms:
            queries.append(f"{wire} " + " ".join(actor_terms[:2] + keyword_terms[:1]))
    # Every query runs on BOTH aggregators: they sit on separate
    # infrastructure (Google vs Microsoft), so one outage or degraded route
    # cannot blind the market's discovery layer.
    aggregator_feeds: list[str] = []
    for q in queries:
        text = q.strip()
        if not text:
            continue
        aggregator_feeds.append(google_news_rss(text))
        aggregator_feeds.append(bing_news_rss(text))
    for url in aggregator_feeds:
        label = "google news" if "news.google.com" in url else "bing news"
        rationale.setdefault(url, []).append(f"{label} discovery query from parties + decisive-event vocabulary")
    feed_urls = fast_feeds + aggregator_feeds

    auto_trade = sorted(set(WIRE_DOMAINS) | set(actor_domains) | ({resolution_domain} if resolution_domain else set()))
    escalate_terms = sorted(set(term.lower() for term in keyword_terms + actor_terms if term))

    return SourcePlan(
        market_id=context.market_id,
        rule_text_sha256=context.rule_text_sha256,
        feed_urls=feed_urls,
        poll_urls=[],
        auto_trade_domains=auto_trade,
        alert_only_domains=["x.com", "twitter.com", "t.me"],
        escalate_terms=escalate_terms,
        rationale=rationale,
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def _domain_from_source(resolution_source: str) -> str | None:
    text = resolution_source.strip().lower()
    if not text:
        return None
    for token in text.replace(",", " ").split():
        cleaned = token.strip(".,;:()[]\"'")
        if "." in cleaned and not cleaned.startswith("http"):
            parts = cleaned.split(".")
            if len(parts) >= 2 and all(parts):
                return cleaned.removeprefix("www.")
        if cleaned.startswith("http"):
            from urllib.parse import urlparse

            netloc = urlparse(cleaned).netloc
            if netloc:
                return netloc.removeprefix("www.")
    return None


def source_plan_sha256(plan: SourcePlan) -> str:
    execution_fields = {
        "market_id": plan.market_id,
        "rule_text_sha256": plan.rule_text_sha256,
        "feed_urls": plan.feed_urls,
        "poll_urls": plan.poll_urls,
        "auto_trade_domains": plan.auto_trade_domains,
        "alert_only_domains": plan.alert_only_domains,
        "escalate_terms": plan.escalate_terms,
    }
    encoded = json.dumps(
        execution_fields,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
