from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import socket

import httpx
import pytest

from lighthouse.capabilities import CapabilityRegistry
from lighthouse.executors.research import ResearchExecutor, _public_url
from lighthouse.models import Target, TargetKind
from lighthouse.research_capabilities import RESEARCH_CAPABILITIES


def _target():
    return Target(
        id="system-target",
        name="system",
        kind=TargetKind.SYSTEM,
        config={"default_cwd": "/tmp", "allowed_roots": ["/tmp"]},
    )


def test_private_research_destination_is_rejected(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))],
    )
    with pytest.raises(ValueError, match="private or local"):
        _public_url("http://example.test/private")


def test_redirect_to_private_destination_is_rejected_before_following(monkeypatch):
    def resolve(host, port):
        address = "127.0.0.1" if host == "internal.test" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 443))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            302,
            request=request,
            headers={"location": "http://internal.test/secret"},
        )

    executor = ResearchExecutor(httpx.Client(transport=httpx.MockTransport(handler)))
    capability = CapabilityRegistry(RESEARCH_CAPABILITIES).get("research.web.open.v1")
    with pytest.raises(ValueError, match="private or local"):
        executor.execute(capability, _target(), {"url": "https://public.test/page"})
    assert calls == ["https://public.test/page"]


def test_public_page_text_is_bounded_and_scripts_are_removed(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<html><style>hidden</style><script>bad()</script><body><h1>Swiss Grid</h1><p>Evidence.</p></body></html>",
        )

    executor = ResearchExecutor(httpx.Client(transport=httpx.MockTransport(handler)))
    capability = CapabilityRegistry(RESEARCH_CAPABILITIES).get("research.web.open.v1")
    result = executor.execute(capability, _target(), {"url": "https://public.test/page"})
    assert result.ok is True
    assert "Swiss Grid" in result.result["text"]
    assert "bad()" not in result.result["text"]
    assert result.result["research_only"] is True


def test_news_search_returns_recent_edition_results_without_fetching_article_urls():
    published = (datetime.now(timezone.utc) - timedelta(minutes=20)).replace(microsecond=0)
    older = published - timedelta(days=1)
    rss = f"""<rss><channel>
      <item><title>較舊消息</title><link>https://news.google.com/rss/articles/old</link>
        <source>舊報</source><pubDate>{format_datetime(older)}</pubDate></item>
      <item><title>無效連結</title><link>http://localhost:8080/internal</link>
        <source>假連結</source><pubDate>{format_datetime(published)}</pubDate></item>
      <item><title>最新科技新聞 - 新聞媒體</title><link>https://news.google.com/rss/articles/current</link>
        <source>新聞媒體</source><pubDate>{format_datetime(published)}</pubDate></item>
      <item><title>重複標題</title><link>https://news.google.com/rss/articles/current</link>
        <source>新聞媒體</source><pubDate>{format_datetime(published)}</pubDate></item>
    </channel></rss>"""
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, text=rss)

    executor = ResearchExecutor(httpx.Client(transport=httpx.MockTransport(handler)))
    capability = CapabilityRegistry(RESEARCH_CAPABILITIES).get("research.news.search.v1")
    result = executor.execute(capability, _target(), {"query": "科技", "edition": "zh-TW"})

    assert len(calls) == 1
    assert calls[0].method == "GET"
    assert calls[0].url.host == "news.google.com"
    assert calls[0].url.path == "/rss/search"
    assert dict(calls[0].url.params) == {"q": "科技 when:1d", "hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant"}
    assert result.ok
    assert result.result["status"] == "ok"
    assert result.result["count"] == 1
    assert result.result["results"] == [{
        "title": "最新科技新聞",
        "url": "https://news.google.com/rss/articles/current",
        "publisher": "新聞媒體",
        "published_at": published.isoformat(),
    }]


def test_empty_headlines_are_distinct_from_an_unavailable_news_feed():
    def handler(request):
        assert request.url.path == "/rss"
        assert "q" not in request.url.params
        if request.url.params["hl"] == "en-AU":
            return httpx.Response(303, headers={"Location": "http://127.0.0.1/api"})
        return httpx.Response(200, text="<rss><channel/></rss>")

    executor = ResearchExecutor(httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))
    empty = executor.news_search({})
    unavailable = executor.news_search({"edition": "en-AU"})

    assert empty.ok and empty.result["status"] == "empty"
    assert empty.result["results"] == []
    assert not unavailable.ok and unavailable.result["status"] == "unavailable"


def test_search_provider_challenge_reports_unavailability():
    def handler(request):
        assert request.url.host == "html.duckduckgo.com"
        return httpx.Response(202, text="<form action='anomaly.js'></form>")

    executor = ResearchExecutor(httpx.Client(transport=httpx.MockTransport(handler)))
    result = executor.web_search({"query": "latest public reports"})
    assert not result.ok
    assert result.result["status"] == "unavailable"


def test_web_search_extracts_source_urls_as_metadata_without_resolving_them(monkeypatch):
    def unexpected_dns(*args):
        pytest.fail("search results are metadata and should not trigger DNS lookups")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_dns)

    def handler(request):
        assert str(request.url) == "https://html.duckduckgo.com/html/"
        assert request.method == "POST"
        return httpx.Response(200, text="""
          <a class="result__a" href="http://127.0.0.1/private">Local</a>
          <div class="result__snippet">Local address</div>
          <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fevidence.example%2Fdoc%3Fterm%3Da%252Fb">Evidence</a>
          <div class="result__snippet">Search result</div>
        """)

    executor = ResearchExecutor(httpx.Client(transport=httpx.MockTransport(handler)))
    result = executor.web_search({"query": "latest reports"})
    assert result.ok
    assert result.result["results"] == [{
        "title": "Evidence",
        "url": "https://evidence.example/doc?term=a%2Fb",
        "snippet": "Search result",
        "rank": 1,
    }]
