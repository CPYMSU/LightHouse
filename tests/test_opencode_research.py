from __future__ import annotations

from io import BytesIO
import json
from unittest.mock import Mock

from lighthouse.models import ExecutionResult
from lighthouse.opencode_research import serve


def test_private_mcp_pipe_lists_only_public_search_and_rejects_arbitrary_network_arguments():
    executor = Mock()
    executor.news_search.return_value = ExecutionResult(
        ok=True,
        result={"results": [{"title": "頭條", "url": "https://example.com/news", "published_at": "2026-12-10"}]},
    )
    executor.web_search.return_value = ExecutionResult(ok=True, result={"results": []})
    calls = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "news_search", "arguments": {"edition": "zh-TW"}}},
        {"id": 4, "method": "tools/call", "params": {"name": "web_search", "arguments": {
            "query": "public news", "url": "http://127.0.0.1/",
        }}},
        {"id": 5, "method": "tools/call", "params": {"name": "web_open", "arguments": {}}},
        {"id": 6, "method": "tools/call", "params": {"name": "web_search", "arguments": {"query": "public news"}}},
    ]
    stdin = BytesIO(b"".join((json.dumps({"jsonrpc": "2.0", **call}) + "\n").encode() for call in calls))
    stdout = BytesIO()
    serve(stdin, stdout, executor)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2, 3, 4, 5, 6]
    assert replies[0]["result"]["protocolVersion"] == "2025-11-25"
    assert [tool["name"] for tool in replies[1]["result"]["tools"]] == ["news_search", "web_search"]
    story = json.loads(replies[2]["result"]["content"][0]["text"])["results"][0]
    assert story["title"] == "頭條"
    assert all(reply["result"]["isError"] for reply in replies[3:5])
    assert replies[5]["result"]["isError"] is False
    executor.news_search.assert_called_once_with({"edition": "zh-TW"})
    executor.web_search.assert_called_once_with({"query": "public news"})
