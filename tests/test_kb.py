"""D70 ⑤：内置知识库。默认路径、首启建库（已有 Vault 不碰原内容）、桌面端的只读查询。"""
import asyncio

from helpers import make_gateway
from myagent.personal.config import Config
from myagent.personal.settings import BY_KEY, default_kb_root
from myagent.extensions.learning import kb
from myagent.personal.vault import AGENT_DIRS, ensure_knowledge_base


def test_ensure_creates_agent_dirs_and_leaves_existing_vault_alone(tmp_path):
    fresh = tmp_path / "新知识库"
    res = ensure_knowledge_base(fresh)
    assert res["created"] and set(res["added"]) == set(AGENT_DIRS)
    assert sorted(p.name for p in fresh.iterdir()) == sorted(AGENT_DIRS)       # 不写欢迎页、不建 .obsidian
    old = tmp_path / "Obsidian Vault"
    (old / "日记").mkdir(parents=True)
    (old / "日记" / "1.md").write_text("我的笔记", encoding="utf-8")
    (old / "Spots").mkdir()
    res = ensure_knowledge_base(old)
    assert not res["created"] and "Spots" not in res["added"] and "MOC" in res["added"]
    assert (old / "日记" / "1.md").read_text(encoding="utf-8") == "我的笔记"


def test_config_defaults_to_builtin_kb_and_reads_it(monkeypatch, tmp_path):
    """默认目录一直有，但只有学习助理开着、在真的网关里才会去建它：不用学习助理的人，文档里不多一个空文件夹。"""
    for k in ("PA_VAULT", "PA_NOTES_ROOTS", "PA_MODULES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PA_HOME", str(tmp_path))
    cfg = Config.from_env()
    assert cfg.vault == default_kb_root() and cfg.notes_roots == [cfg.vault]
    assert BY_KEY["PA_VAULT"].default == str(default_kb_root())
    from types import SimpleNamespace
    from myagent.extensions import learning
    root = tmp_path / "kb"
    for online in (False, True):
        assert not root.exists()
        learning.make_folders(SimpleNamespace(online=online, cfg=SimpleNamespace(vault=root)))
    assert sorted(p.name for p in root.iterdir()) == sorted(AGENT_DIRS)
    monkeypatch.setenv("PA_VAULT", str(tmp_path / "v"))
    monkeypatch.setenv("PA_NOTES_ROOTS", str(tmp_path / "notes"))
    cfg = Config.from_env()
    assert cfg.vault == tmp_path / "v" and cfg.notes_roots == [tmp_path / "notes"]


def _seed(store, now):
    db = store.db
    with db:
        db.execute("INSERT INTO notes(path, note_id, kind, title, owner) VALUES ('Spots/RAG.md','s1','spot','RAG','agent')")
        db.execute("INSERT INTO notes(path, note_id, kind, title, owner) VALUES ('Spots/向量检索.md','s2','spot','向量检索','human')")
        db.execute("INSERT INTO spots(id, title, path, level, half_life_days, last_review, due) VALUES"
                   " ('s1','RAG','Spots/RAG.md',2,4.0,?,?)", (now - 86400, now - 10))
        db.execute("INSERT INTO spots(id, title, path, level) VALUES ('s2','向量检索','Spots/向量检索.md',0)")
        db.execute("INSERT INTO links(src_id, dst_title, dst_id) VALUES ('s1','向量检索','s2'), ('s1','向量检索','s2')")
        db.execute("INSERT INTO prereqs(src_id, dst_id, dst_title, source, status, created_at)"
                   " VALUES ('s1','s2','向量检索','curated','active',?)", (now,))
        db.execute("INSERT INTO prereqs(src_id, dst_id, dst_title, source, status, created_at)"
                   " VALUES ('s2','s1','RAG','model_inferred','proposed',?)", (now,))
        db.execute("INSERT INTO misconceptions(id, spot_id, text, status, source, created_at, touched_at)"
                   " VALUES ('m1','s1','以为 RAG 不需要检索','active','quiz',?,?)", (now, now))
        db.execute("INSERT INTO mastery_events(ts, spot_id, kind, grade, level_evidence, quote, source)"
                   " VALUES (?, 's1', 'review', 'good', 2, '原话', 'quiz')", (now,))


def test_overview_spot_and_graph(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], vault=tmp_path / "kb")
    ensure_knowledge_base(tmp_path / "kb")
    (tmp_path / "kb" / "Spots" / "RAG.md").write_text("# RAG\n检索增强生成", encoding="utf-8")
    _seed(memory.store, clock.time())
    ov = kb.overview(memory.store, clock, tmp_path / "kb")
    s1 = next(s for s in ov["spots"] if s["id"] == "s1")
    assert ov["exists"] and ov["counts"]["spot"] == 2
    assert s1["level"] == 2 and 0 < s1["retention"] < 1 and s1["overdue"] and s1["misconceptions"] == 1
    assert next(s for s in ov["spots"] if s["id"] == "s2")["owner"] == "human"
    d = kb.spot_detail(memory.store, clock, tmp_path / "kb", "RAG")
    assert "检索增强生成" in d["text"] and d["events"][0]["grade"] == "good"
    g = kb.graph(memory.store)
    assert {e["type"] for e in g["edges"]} == {"related", "requires"} and len(g["edges"]) == 2   # 重复链接去重、提议的先修不算
    assert {"from": "s2", "to": "s1", "type": "requires"} in g["edges"]

    out = asyncio.run(gw.request({"type": "kb_spot", "id": "不存在", "req": 3}))
    assert out["type"] == "error" and out["req"] == 3
    assert asyncio.run(gw.request({"type": "kb_graph"}))["type"] == "kb_graph"


def test_spot_detail_never_reads_outside_kb(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    (tmp_path / "secret.md").write_text("不该读到", encoding="utf-8")
    with memory.store.db:
        memory.store.db.execute("INSERT INTO spots(id, title, path) VALUES ('x','X','../secret.md')")
    ensure_knowledge_base(tmp_path / "kb")
    assert kb.spot_detail(memory.store, clock, tmp_path / "kb", "x")["text"] == ""
