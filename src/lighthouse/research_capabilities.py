from __future__ import annotations

from .models import Capability, ConfirmationMode, KernelMode, Risk


RESEARCH_CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        tool_name="research.web.search.v1",
        command="research web search",
        description=(
            "Search the public web for current information and return source links and snippets. "
            "Send only the public search terms needed for the user's request."
        ),
        kernel=KernelMode.SYSTEM,
        executor="research",
        operation="web_search",
        risk=Risk.LOW,
        confirmation=ConfirmationMode.DIRECT,
        writes=False,
        aliases=("web research", "search current designs", "研究成熟設計", "網頁研究"),
        arguments={
            "query": {"type": "string", "required": True},
            "max_results": {"type": "integer", "required": False},
        },
    ),
    Capability(
        tool_name="research.news.search.v1",
        command="research news search",
        description=(
            "Find public news published in the last 24 hours, with publisher, publication time, and source link. "
            "Omit query for top headlines, or provide public keywords for a specific topic. "
            "Choose an edition from en-US, en-AU, en-GB, zh-TW, zh-HK, or ja-JP."
        ),
        kernel=KernelMode.SYSTEM,
        executor="research",
        operation="news_search",
        risk=Risk.LOW,
        confirmation=ConfirmationMode.DIRECT,
        writes=False,
        aliases=("today's news", "latest headlines", "news search", "今天的新聞", "今日新聞", "最新新聞", "今天的新闻"),
        arguments={
            "query": {"type": "string", "required": False},
            "edition": {"type": "string", "required": False},
            "max_results": {"type": "integer", "required": False},
        },
    ),
    Capability(
        tool_name="research.web.open.v1",
        command="research web open",
        description=(
            "Read bounded text from a public HTTP or HTTPS page for evidence-backed research. "
            "Private, loopback and link-local destinations are rejected."
        ),
        kernel=KernelMode.SYSTEM,
        executor="research",
        operation="web_open",
        risk=Risk.LOW,
        confirmation=ConfirmationMode.DIRECT,
        writes=False,
        aliases=("open research source", "read webpage", "閱讀研究來源"),
        arguments={
            "url": {"type": "string", "required": True},
            "max_bytes": {"type": "integer", "required": False},
        },
    ),
)
