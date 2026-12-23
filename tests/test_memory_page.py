"""D74 M3：桌面端记忆页的数据（四栏、筛选、原话、最近被参考）和按钮（等同 /memory、/dream、/决定）。全部离线。"""
import asyncio
import json
import tempfile

from helpers import make_gateway
from myagent.personal import memory_view
from myagent.personal.memory import decisions as dec

SESSION = "main-20261216-100000.jsonl"


def _seed(memory, clock):
    store = memory.store

    async def add(kind, text, **kw):
        vec = (await memory.embedder.embed([text]))[0]
        return store.add(kind, text, vec=vec, **kw)
    fid = asyncio.run(add("fact", "用户用 conda 管理 Python 环境", importance=6,
                          source={"origin": "owner", "session": SESSION, "qv": 1, "quote": "我平时用 conda"}))
    old = asyncio.run(add("fact", "用户住在上海", source={"origin": "owner", "session": "evil/../x.jsonl"}, space="life"))
    eid = asyncio.run(add("episode", "用户 12-15 跑通了科研跟踪的第一轮", source={"origin": "agent", "session": SESSION}))
    rid = asyncio.run(add("reflection", "用户倾向先用离线假数据验证管线", evidence=[fid, eid],
                          source={"origin": "agent", "via": "reflection"}))
    d = dec.propose(store, clock, conclusion="先不做 PII 基准数据集", conclusion_quote="",
                    reasons=[{"text": "标注太贵", "quote": ""}], premises=[{"text": "没有公开数据集", "quote": ""}])
    dec.commit(store, clock, d["preview_id"])
    with store.db:
        store.db.execute("INSERT INTO recalls(ts, query, results, space, session, turn, via) VALUES (?, 'q', ?, '*', ?, 3, 'recall')",
                         (clock.time(), json.dumps([{"id": fid}, {"id": rid}]), SESSION))
        store.db.execute("INSERT INTO recalls(ts, query, results, space) VALUES (?, 'q', ?, '*')",
                         (clock.time() - 10, json.dumps([{"id": fid}])))
    store.kv_set("dream_proposal:drm-1", {"id": "drm-1", "status": "pending", "date": "2026-12-16", "max_mem_id": rid,
                                          "ops": [{"block": "user_profile", "op": "add", "text": "偏好离线测试",
                                                   "reason": "多次提到", "evidence": [fid]}]})
    store.kv_set("dream_pending_id", "drm-1")
    return fid, old, eid, rid


def test_overview_tabs_quote_and_last_used(tmp_path):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, memory, clock, _ = make_gateway(tmp, [])
        fid, old, eid, rid = _seed(memory, clock)
        store = memory.store
        v = memory_view.overview(store, tab="facts")
        assert v["counts"] == {"me": 1, "facts": 2, "episodes": 1, "decisions": 1}
        f = next(x for x in v["items"] if x["id"] == fid)
        assert f["quote"] == "我平时用 conda" and f["session"] == SESSION and f["space_label"] == "学习"
        assert f["used"]["count"] == 2 and f["used"]["last"]["session"] == SESSION and f["used"]["last"]["turn"] == 3
        o = next(x for x in v["items"] if x["id"] == old)
        assert o["session"] is None and o["used"] == {"count": 0, "last": None}      # 不是主会话文件名的一律不给
        assert [x["id"] for x in memory_view.overview(store, tab="facts", q="CONDA")["items"]] == [fid]
        assert [x["id"] for x in memory_view.overview(store, tab="facts", q="我平时")["items"]] == [fid]   # 原话也能搜
        assert [x["id"] for x in memory_view.overview(store, tab="facts", space="life")["items"]] == [old]
        me = memory_view.overview(store, tab="me")
        assert [x["id"] for x in me["items"]] == [rid] and {e["id"] for e in me["items"][0]["evidence"]} == {fid, eid}
        assert me["dream"]["ops"][0]["text"] == "偏好离线测试" and me["denials"] == []
        assert {b["label"] for b in me["blocks"]} <= set(memory_view.BLOCK_LABELS)
        dv = memory_view.overview(store, tab="decisions")
        assert dv["items"][0]["conclusion"] == "先不做 PII 基准数据集" and dv["items"][0]["status_label"] == "生效"
        assert memory_view.overview(store, tab="episodes")["items"][0]["id"] == eid


def test_buttons_equal_memory_commands():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, memory, clock, _ = make_gateway(tmp, [])
        fid, old, eid, rid = _seed(memory, clock)
        store = memory.store

        def act(action, mid=None, arg=None, **view):
            msg = {"type": "memory_action", "action": action, "id": mid, "req": 7, **view}
            if arg is not None:
                msg["arg"] = arg
            return asyncio.run(gw.memory_request(msg))
        res = act("disable", fid, tab="facts")
        assert res["req"] == 7 and "已停用" in res["text"] and fid not in [x["id"] for x in res["items"]]
        res = act("enable", fid, tab="facts", show="disabled")
        assert "已恢复" in res["text"] and res["items"] == []
        res = act("edit", fid, "用户用 conda 和 uv 管理环境", tab="facts")
        edited = next(x for x in res["items"] if x["text"] == "用户用 conda 和 uv 管理环境")
        assert edited["edited"] and edited["quote"] is None and "current_session" in res
        res = act("space", old, "差旅", tab="facts", space="life")      # 老叫法“差旅”= 生活（D78）
        assert [x["id"] for x in res["items"]] == [old]
        res = act("deny", rid, tab="me")
        assert "已否认" in res["text"] and res["items"] == [] and res["denials"][0]["memory_id"] == rid
        assert "只有推断" in act("deny", eid, tab="me")["text"]
        res = act("forget", eid, tab="episodes")
        assert res["items"] == [] and store.get(eid)["text"] == "[已遗忘]"
        res = act("dream_discard", tab="me")
        assert "已忽略" in res["text"] and res["dream"] is None
        did = dec.list_decisions(store)[0]["id"]
        res = act("decision_retract", did, tab="decisions")
        assert "已撤回" in res["text"] and res["items"] == []
        assert act("decision_retract", did, tab="decisions")["type"] == "error"          # 撤回过的不能再撤
        view = asyncio.run(gw.memory_request({"type": "memory_overview", "tab": "decisions", "show": "disabled"}))
        assert view["items"][0]["status"] == "retracted"
        assert act("edit", fid, tab="facts")["type"] == "error"
        assert act("disable", None, tab="facts")["type"] == "error"
        assert act("rm", fid)["type"] == "error"
        assert asyncio.run(gw.memory_request({"type": "memory_overview", "tab": "nope"}))["type"] == "error"


def test_graph_shows_four_layers_and_only_recorded_evidence(tmp_path):
    """D78 轨道图：四层都在；归纳连到依据，改写过的依据连到新版本；核心画像只有 /dream 采纳的行有依据。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, memory, clock, _ = make_gateway(tmp, [])
        fid, old, eid, rid = _seed(memory, clock)
        store = memory.store
        new = store.supersede(fid, "用户用 conda 和 uv", importance=6, vec=None, source={"origin": "owner", "session": SESSION})
        from myagent.personal.memory.dream import apply_dream_proposal
        apply_dream_proposal(store, clock)
        store.disable(old)
        before = store.db.total_changes
        g = asyncio.run(gw.memory_request({"type": "memory_graph", "req": 3}))
        assert store.db.total_changes == before and g["req"] == 3                        # 只读
        assert [x["id"] for x in g["layers"]] == ["core", "reflection", "fact", "episode"]
        nodes = {n["id"]: n for n in g["nodes"]}
        assert f"m:{fid}" not in nodes and f"m:{old}" not in nodes                       # 被取代、停用的不画
        links = {tuple(x) for x in g["links"]}
        assert {(f"m:{rid}", f"m:{new}"), (f"m:{rid}", f"m:{eid}")} <= links
        core = next(n for n in g["nodes"] if n["layer"] == "core" and "偏好离线测试" in n["text"])
        assert (core["id"], f"m:{new}") in links and core["space"] == "global"
        assert all(a in nodes and b in nodes for a, b in links)
        assert nodes[f"m:{new}"]["talk"] == nodes[f"m:{eid}"]["talk"] is not None        # 同一次对话
        assert SESSION not in json.dumps(g, ensure_ascii=False)
