"""影子流量：同一个 complete() 请求再发给影子服务并记日志，主调用的结果和异常都不受影响。"""
import asyncio
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from myagent import shadow
from myagent.llm import OpenAICompatLLM
from myagent.personal.memory.facts import EXTRACT_PROMPT, UPDATE_PROMPT


@pytest.fixture
def fake_server():
    """本机假的 OpenAI 兼容服务：记下收到的请求，固定回一个带 timings 的 JSON 答复。"""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"path": self.path, "priority": self.headers.get("X-Priority"), "body": body})
            out = json.dumps({"choices": [{"message": {"role": "assistant", "content": '{"facts": []}'},
                                           "finish_reason": "stop"}],
                              "usage": {"prompt_tokens": 10, "completion_tokens": 3,
                                        "prompt_tokens_details": {"cached_tokens": 4}},
                              "timings": {"ttft_ms": 12.5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1", seen
    srv.shutdown()
    srv.server_close()


def _llm(monkeypatch, tmp_path, spec, create=None):
    monkeypatch.setenv("BG_LLM_SHADOW", spec)
    monkeypatch.setenv("SHADOW_LOG", str(tmp_path / "shadow.jsonl"))
    llm = OpenAICompatLLM(model="cloud-model", api_key="k", base_url="http://cloud.invalid/v1", prefix="BG_LLM")

    async def ok(**kw):
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
                               choices=[SimpleNamespace(message=SimpleNamespace(content='{"facts": [{"text": "x"}]}'))])
    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create or ok)))
    return llm


def _records(tmp_path):
    assert shadow.wait_idle(10)
    path = tmp_path / "shadow.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


_STAMP_FIRST_PROMPT = '你是个人助理的记忆抽取器。今天是 2026-12-19 10:30。\n\n<new_messages> 示例。\n只输出 JSON：{"facts": []}。'
MESSAGES = [{"role": "system", "content": _STAMP_FIRST_PROMPT},
            {"role": "user", "content": "<new_messages>\n我下周三要交开题报告\n</new_messages>"}]


def test_parse_targets():
    assert shadow.parse_targets("orig=http://a/v1/, stamp_last = http://b/v1") == {
        "orig": "http://a/v1", "stamp_last": "http://b/v1"}
    assert shadow.parse_targets("") == {} and shadow.parse_targets(None) == {}
    assert shadow.parse_targets("http://no-name/v1,=http://x") == {}


def test_stamp_last_moves_timestamp_like_the_prompt_patch():
    out = shadow.stamp_last(MESSAGES)
    assert out[0]["content"].startswith("你是个人助理的记忆抽取器。\n\n<new_messages>")
    assert out[0]["content"].endswith('{"facts": []}。\n\n今天是 2026-12-19 10:30。')
    assert out[1] == MESSAGES[1]
    assert MESSAGES[0]["content"].startswith("你是个人助理的记忆抽取器。今天是 2026-12-19 10:30。")  # 不改调用方的
    plain = [{"role": "user", "content": "没有时间戳"}]
    assert shadow.stamp_last(plain) == plain


def test_memory_prompts_keep_timestamp_at_end_for_prefix_cache():
    for prompt in (EXTRACT_PROMPT, UPDATE_PROMPT):
        rendered = prompt.format(today="2026-12-19 10:30")
        assert rendered.endswith("今天是 2026-12-19 10:30。")
        assert "2026-12-19 10:30" not in rendered.splitlines()[0]


def test_off_without_env(monkeypatch):
    monkeypatch.delenv("BG_LLM_SHADOW", raising=False)
    assert OpenAICompatLLM(model="m", api_key="k", base_url="http://x/v1", prefix="BG_LLM").shadow is None


def test_records_primary_and_every_shadow_target(monkeypatch, tmp_path, fake_server):
    url, seen = fake_server
    llm = _llm(monkeypatch, tmp_path, f"orig={url},stamp_last={url}")

    async def extract():
        return await llm.complete(MESSAGES, json_mode=True)
    assert asyncio.run(extract()) == '{"facts": [{"text": "x"}]}'     # 主调用的结果原样返回

    [rec] = _records(tmp_path)
    assert rec["prefix"] == "BG_LLM" and rec["caller"].endswith(".extract") and rec["messages"] == MESSAGES
    assert rec["primary"]["model"] == "cloud-model" and rec["primary"]["usage"]["prompt_tokens"] == 120
    assert rec["primary"]["json_ok"] is True
    for name in ("orig", "stamp_last"):
        r = rec["shadow"][name]
        assert r["status"] == 200 and r["finish_reason"] == "stop" and r["json_ok"] is True
        assert r["usage"]["prompt_tokens_details"]["cached_tokens"] == 4 and r["timings"]["ttft_ms"] == 12.5
    assert len(seen) == 2 and all(s["path"] == "/v1/chat/completions" and s["priority"] == "background" for s in seen)
    assert all(s["body"]["max_tokens"] == 1024 and s["body"]["response_format"] == {"type": "json_object"}
               for s in seen)
    firsts = sorted(s["body"]["messages"][0]["content"] for s in seen)
    assert MESSAGES[0]["content"] in firsts                              # orig 原样转发
    assert any(c.endswith("今天是 2026-12-19 10:30。") for c in firsts)  # stamp_last 挪了时间戳


def test_primary_unaffected_when_shadow_is_down(monkeypatch, tmp_path):
    with socket.socket() as s:      # 拿一个当前没人监听的端口
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    llm = _llm(monkeypatch, tmp_path, f"orig=http://127.0.0.1:{port}/v1")
    assert asyncio.run(llm.complete(MESSAGES)) == '{"facts": [{"text": "x"}]}'
    [rec] = _records(tmp_path)
    assert rec["shadow"]["orig"]["error"] and "status" not in rec["shadow"]["orig"]
    assert "json_ok" not in rec["primary"]                                # 非 json_mode 不判 JSON


def test_effort_is_sent_once_and_dropped_where_unsupported(monkeypatch, tmp_path):
    """读长文时少想一点（D94）：带上 reasoning_effort；哪家不认（400），去掉重发，以后也不带；别的错照样抛。"""
    sent, picky = [], False

    async def create(**kw):
        sent.append(kw.get("reasoning_effort"))
        if picky and "reasoning_effort" in kw:
            raise type("BadRequest", (Exception,), {"status_code": 400})("unknown field")
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))])
    llm = _llm(monkeypatch, tmp_path, "", create=create)
    ask = lambda **kw: asyncio.run(llm.complete(MESSAGES, **kw))
    ask(), ask(effort="low")
    assert sent == [None, "low"]                       # 没说就不带，别的调用和以前一样
    picky = True
    assert ask(effort="low") == "{}" and ask(effort="low") == "{}"
    assert sent[2:] == ["low", None, None]

    async def down(**kw):
        raise type("Busy", (Exception,), {"status_code": 429})("slow down")
    with pytest.raises(Exception, match="slow down"):
        asyncio.run(_llm(monkeypatch, tmp_path, "", create=down).complete(MESSAGES, effort="low"))


def test_primary_error_is_raised_and_recorded(monkeypatch, tmp_path, fake_server):
    url, _ = fake_server

    async def boom(**kw):
        raise RuntimeError("cloud down")
    llm = _llm(monkeypatch, tmp_path, f"orig={url}", create=boom)
    with pytest.raises(RuntimeError, match="cloud down"):
        asyncio.run(llm.complete(MESSAGES, json_mode=True))
    [rec] = _records(tmp_path)
    assert "cloud down" in rec["primary"]["error"] and rec["primary"]["json_ok"] is None
    assert rec["shadow"]["orig"]["status"] == 200


def test_backlog_skips_shadow_but_not_the_call(monkeypatch, tmp_path, fake_server):
    url, seen = fake_server
    monkeypatch.setattr(shadow, "MAX_PENDING", 0)
    llm = _llm(monkeypatch, tmp_path, f"orig={url}")
    assert asyncio.run(llm.complete(MESSAGES)) == '{"facts": [{"text": "x"}]}'
    assert _records(tmp_path) == [] and seen == []
