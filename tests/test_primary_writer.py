import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


def client(body, stop="end_turn", exc=None):
    api = Mock()
    api.with_options.return_value.messages.create = AsyncMock(
        side_effect=exc, return_value=SimpleNamespace(
            stop_reason=stop, content=[SimpleNamespace(type="text", text=body)]))
    return api


@pytest.mark.parametrize("failure", ["ok", "empty", "timeout", "cut", "invalid"])
def test_writer_routing(monkeypatch, failure):
    import llm
    from composer import Post, Verdict
    body = '{"headline":"Title","body":"primary"}'
    primary = client({"empty": '{"headline":"T","body":" "}', "invalid": "oops"}.get(failure, body),
                     stop="max_tokens" if failure == "cut" else "end_turn",
                     exc=asyncio.TimeoutError if failure == "timeout" else None)
    backup = client(body.replace("primary", "backup"))
    reviewer = client('{"ok":true}')
    monkeypatch.setattr(llm, "_WRITER_CLIENT", primary)
    monkeypatch.setattr(llm, "_EDITORIAL_RETRY_AT", {})
    monkeypatch.setattr(llm, "_CLIENTS", [(backup, {"compose_model":"claude-sonnet-5"}),
                                         (reviewer, {"compose_model":"claude-opus-5-5"})])
    reply = asyncio.run(llm.parse_json("s", "u", Post, editorial_role="write"))
    assert reply.body == ("primary" if failure == "ok" else "backup")
    assert backup.with_options.call_count == int(failure != "ok")
    verdict = asyncio.run(llm.parse_json("s", "u", Verdict, editorial_role="review"))
    assert verdict.ok and reviewer.with_options.call_count == 1
    assert primary.with_options.call_count == 1

def test_optional_key_initializes_sdk(monkeypatch):
    import llm
    monkeypatch.delenv("KLD_AIKEYS_WRITER_KEY", raising=False)
    assert llm._writer_client() is None
    monkeypatch.setenv("KLD_AIKEYS_WRITER_KEY", "test-only")
    writer = llm._writer_client()
    assert writer.base_url.host == "api.aikeysforyou.com"
    asyncio.run(writer.close())
