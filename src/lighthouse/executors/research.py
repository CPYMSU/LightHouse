from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse
from xml.etree import ElementTree

import httpx

from .. import __version__
from ..models import Capability, ExecutionResult, Target


_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_WEB_SEARCH_URL = "https://html.duckduckgo.com/html/"
_NEWS_ORIGIN = "https://news.google.com"
NEWS_EDITIONS = {
    "en-US": "US:en",
    "en-AU": "AU:en",
    "en-GB": "GB:en",
    "zh-TW": "TW:zh-Hant",
    "zh-HK": "HK:zh-Hant",
    "ja-JP": "JP:ja",
}
_MAX_SEARCH_BYTES = 1_048_576
_MAX_SEARCH_URL = 2_048


def _plain(value: str) -> str:
    return _SPACE_RE.sub(" ", unescape(_TAG_RE.sub(" ", value or ""))).strip()


def _web_result_url(href: str) -> str | None:
    try:
        url = urljoin(_WEB_SEARCH_URL, unescape(href))
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if (host == "duckduckgo.com" or host.endswith(".duckduckgo.com")) and parsed.path.startswith("/l/"):
            url = parse_qs(parsed.query).get("uddg", [""])[0]
            parsed = urlparse(url)
            host = parsed.hostname or ""
        if (
            len(url) > _MAX_SEARCH_URL
            or parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
        ):
            return None
        if host == "localhost" or host.endswith((".local", ".localhost")):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return url
        return url if address.is_global and not address.is_multicast else None
    except ValueError:
        return None


def _news_items(feed: str, now: datetime, since: datetime, limit: int) -> list[dict[str, str]]:
    if "<!DOCTYPE" in feed or "<!ENTITY" in feed:
        raise ValueError("unexpected news feed declaration")
    channel = ElementTree.fromstring(feed).find("channel")
    if channel is None:
        raise ValueError("news feed has no RSS channel")
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in channel.findall("item"):
        try:
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
            link = item.findtext("link", "").strip()
            parsed_link = urlparse(link)
        except ValueError:
            continue
        if published.tzinfo is None or not since <= published <= now:
            continue
        if (
            parsed_link.scheme != "https"
            or parsed_link.netloc != "news.google.com"
            or not parsed_link.path.startswith("/rss/articles/")
            or len(link) > _MAX_SEARCH_URL
            or link in seen
        ):
            continue
        publisher = _plain(item.findtext("source", ""))[:200]
        title = _plain(item.findtext("title", "")).removesuffix(f" - {publisher}")[:500]
        if not title or not publisher:
            continue
        results.append({
            "title": title,
            "url": link,
            "publisher": publisher,
            "published_at": published.astimezone(timezone.utc).isoformat(),
        })
        seen.add(link)
        if len(results) == limit:
            break
    return results


def _public_url(value: str) -> str:
    raw = str(value or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("research URL must be public HTTP or HTTPS")
    host = parsed.hostname.strip("[]")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port)}
    except OSError as exc:
        raise ValueError(f"research host could not be resolved: {host}") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValueError("research tool cannot access private or local network addresses")
    return raw


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"}:
            self._ignored += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"} and self._ignored:
            self._ignored -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored:
            text = data.strip()
            if text:
                self.parts.append(text)

    def text(self) -> str:
        return _SPACE_RE.sub(" ", " ".join(self.parts)).strip()


class ResearchExecutor:
    """Read-only public-web research with bounded responses and redirect SSRF protection."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=False,
            headers={
                "User-Agent": f"Mozilla/5.0 (compatible; LightHouse-Research/{__version__})",
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
            },
        )

    def execute(
        self,
        capability: Capability,
        target: Target,
        arguments: dict[str, Any],
    ) -> ExecutionResult:
        if capability.operation == "web_search":
            return self.web_search(arguments)
        if capability.operation == "news_search":
            return self.news_search(arguments)
        if capability.operation == "web_open":
            return self._open(arguments)
        raise ValueError(f"unsupported research operation: {capability.operation}")

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        current = _public_url(url)
        for _ in range(6):
            response = self.client.request(method, current, **kwargs)
            if response.status_code not in {301, 302, 303, 307, 308}:
                _public_url(str(response.url))
                return response
            location = str(response.headers.get("location") or "").strip()
            if not location:
                return response
            current = _public_url(urljoin(current, location))
            if response.status_code == 303:
                method = "GET"
                kwargs.pop("data", None)
                kwargs.pop("json", None)
        raise RuntimeError("research request exceeded the redirect limit")

    def _search_response(self, method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        with self.client.stream(method, url, follow_redirects=False, **kwargs) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes(16_384):
                if len(body) + len(chunk) > _MAX_SEARCH_BYTES:
                    raise ValueError("search response exceeds the size limit")
                body.extend(chunk)
            return response.status_code, body.decode(response.encoding or "utf-8", errors="replace").lstrip("\ufeff")

    def web_search(self, arguments: dict[str, Any]) -> ExecutionResult:
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("research query is required")
        if len(query) > 300:
            raise ValueError("research query must contain at most 300 characters")
        limit = max(1, min(int(arguments.get("max_results") or 8), 20))
        try:
            status, html = self._search_response("POST", _WEB_SEARCH_URL, data={"q": query})
        except (httpx.HTTPError, ValueError):
            return ExecutionResult(
                ok=False,
                result={"status": "unavailable", "error": "The public web search service could not be reached."},
            )
        if status == 202 or "anomaly.js" in html:
            return ExecutionResult(
                ok=False,
                result={"status": "unavailable", "error": "The public web search service returned a challenge."},
            )
        links = re.findall(
            r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        snippets = re.findall(
            r'<(?:a|div)[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>',
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        results: list[dict[str, Any]] = []
        for index, (href, title_html) in enumerate(links):
            url = _web_result_url(href)
            title = _plain(title_html)[:500]
            if url is None or not title:
                continue
            results.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": _plain(snippets[index])[:800] if index < len(snippets) else "",
                    "rank": len(results) + 1,
                }
            )
            if len(results) == limit:
                break
        return ExecutionResult(
            ok=True,
            result={
                "query": query,
                "results": results,
                "count": len(results),
                "status": "ok" if results else "empty",
                "source": "DuckDuckGo HTML",
                "research_only": True,
            },
        )

    def news_search(self, arguments: dict[str, Any]) -> ExecutionResult:
        query = str(arguments.get("query") or "").strip()
        edition = str(arguments.get("edition") or "en-US").strip()
        if len(query) > 300:
            raise ValueError("news query must contain at most 300 characters")
        if edition not in NEWS_EDITIONS:
            raise ValueError("unsupported news edition")
        limit = max(1, min(int(arguments.get("max_results") or 8), 20))
        params = {"hl": edition, "gl": edition[-2:], "ceid": NEWS_EDITIONS[edition]}
        feed_url = f"{_NEWS_ORIGIN}/rss"
        if query:
            feed_url += "/search"
            params["q"] = f"{query} when:1d"

        now = datetime.now(timezone.utc)
        since = now - timedelta(days=1)
        result = {
            "query": query,
            "edition": edition,
            "since": since.isoformat(),
            "as_of": now.isoformat(),
            "results": [],
            "count": 0,
            "source": "Google News RSS",
            "research_only": True,
        }
        try:
            _, feed = self._search_response("GET", feed_url, params=params)
            items = _news_items(feed, now, since, limit)
        except (httpx.HTTPError, ElementTree.ParseError, ValueError):
            return ExecutionResult(
                ok=False,
                result={**result, "status": "unavailable", "error": "The public news feed could not be read."},
            )
        if not items:
            return ExecutionResult(
                ok=True,
                result={**result, "status": "empty", "message": "No matching items were published in the last 24 hours."},
            )
        return ExecutionResult(ok=True, result={**result, "status": "ok", "results": items, "count": len(items)})

    def _open(self, arguments: dict[str, Any]) -> ExecutionResult:
        url = _public_url(str(arguments.get("url") or ""))
        max_bytes = max(4_096, min(int(arguments.get("max_bytes") or 120_000), 500_000))
        response = self._request("GET", url)
        response.raise_for_status()
        content_type = str(response.headers.get("content-type") or "").lower()
        raw = response.content[:max_bytes]
        encoding = response.encoding or "utf-8"
        text = raw.decode(encoding, errors="replace")
        if "html" in content_type or "xml" in content_type:
            parser = _TextExtractor()
            parser.feed(text)
            text = parser.text()
        else:
            text = _SPACE_RE.sub(" ", text).strip()
        return ExecutionResult(
            ok=True,
            result={
                "url": str(response.url),
                "status_code": response.status_code,
                "content_type": content_type,
                "text": text[:200_000],
                "truncated": len(response.content) > max_bytes or len(text) > 200_000,
                "research_only": True,
            },
        )
