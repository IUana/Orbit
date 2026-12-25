"""真正的启动入口：cli.run_personal 把模型、记忆、渠道和网关接在一起。

别的测试都用 helpers.make_gateway 组装，入口自己传错参数它们看不出来：D83 第 3 步就漏改了这里，
637 个测试全过，网关却起不来（12-24 冒烟时才发现）。eval 脚本同理，平时不跑，只查能不能导入。
"""
import asyncio
import importlib
from pathlib import Path

import pytest

from myagent import cli
from myagent.personal import ext, settings
from myagent.personal.clock import Clock
from myagent.personal.gateway import Gateway
from myagent.personal.memory.store import MemoryStore

MODELS = {f"{p}_{k}": v for p in ("LLM", "BG_LLM", "EMB") for k, v in
          {"BASE_URL": "http://127.0.0.1:9/v1", "MODEL_ID": "fake", "API_KEY": "x"}.items()}


@pytest.mark.parametrize("models, old", [(MODELS, True), (MODELS, False), ({}, False)], ids=["老用户升级", "模型配好了", "首次启动"])
def test_the_real_entry_builds_a_gateway(tmp_path, monkeypatch, models, old):
    for f in settings.FIELDS:
        monkeypatch.setenv(f.key, "")          # 先占住再删：启动时写进环境的键，测试结束会还原
        monkeypatch.delenv(f.key)
    env = {**models, "PA_HOME": str(tmp_path / "home"), "PA_VAULT": str(tmp_path / "vault"), "PA_LOCAL_PORT": "0",
           "PA_WORKSPACES": str(tmp_path), "PA_DEV_ENV": "0"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cli, "setup_logging", lambda home: home / "logs")
    if old:                          # 用过旧版、没设置过功能模块：那时候是全开的
        (tmp_path / "home").mkdir()
        db = MemoryStore(tmp_path / "home" / "memory.db", Clock()).db
        db.execute("INSERT INTO llm_usage(ts, caller) VALUES (1, 'main')")
        db.commit()
        db.close()
    seen = {}

    async def instead(gw):          # 不真的跑起来：渠道不开、开机补发不做，所以不联网
        seen.update(gw=gw, help=await gw.command("/help"), home=await gw.request({"type": "home"}))
    monkeypatch.setattr(Gateway, "run_forever", instead)
    asyncio.run(cli.run_personal(foreground=False))
    gw = seen["gw"]
    assert set(gw.ext.loaded) == (set(ext.bundled()) if old else {"learning", "life"}) and not gw.ext.problems
    assert ("/判断" in seen["help"]) == old and "/测验" in seen["help"] and seen["home"]["type"] == "home"
    assert (tmp_path / "home" / ".env").is_file() == old          # 老用户的名单写下来，以后就是他自己的设置
    assert bool(gw.setup_missing) == (not models) and "local" in gw.channels
    assert (tmp_path / "vault" / "Spots").is_dir()
    gw.memory.store.db.close()


@pytest.mark.parametrize("name", sorted(p.stem for p in (Path(__file__).parents[1] / "eval").glob("*.py")))
def test_every_eval_script_still_imports(name):
    importlib.import_module(f"eval.{name}")
