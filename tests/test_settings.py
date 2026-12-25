"""D70 ⑥：设置模块。字段表是默认值的唯一来源；PA_HOME/.env 原地改、整体校验；密钥只露末四位；TOML 写前校验。"""
import asyncio
import os

import pytest
from dotenv import dotenv_values

from helpers import make_gateway
from myagent.personal import settings as st
from myagent.personal.config import Config
from myagent.personal.modules import MODULES
from myagent.personal.settings import BY_KEY, MASK, Settings, SettingsError


def _settings(tmp_path, environ=None, external=None):
    environ = {} if environ is None else environ
    return Settings(tmp_path, environ=environ, external=set() if external is None else external), environ


def _field(view, key):
    return next(f for g in (*view["groups"].values(), *view["extensions"]) for f in g["fields"] if f["key"] == key)


def test_view_defaults_sources_masking_and_missing(tmp_path):
    (tmp_path / ".env").write_text("LLM_API_KEY=sk-abcdefgh12345678\nPA_MORNING_BRIEF_AT=08:15\n", encoding="utf-8")
    s, _ = _settings(tmp_path, {"PA_EVENING_CHECKIN_AT": "22:00"}, {"PA_EVENING_CHECKIN_AT"})
    v = s.view()
    key = _field(v, "LLM_API_KEY")
    assert key["value"] == MASK + "5678" and key["source"] == "file" and "sk-abc" not in str(v)
    assert _field(v, "PA_MORNING_BRIEF_AT")["value"] == "08:15"
    assert _field(v, "PA_EVENING_CHECKIN_AT")["source"] == "env"            # 被环境变量覆盖：设置页要标出来
    assert _field(v, "PA_FACTS_MODE")["source"] == "default"
    assert "LLM_BASE_URL" in v["missing"] and "LLM_API_KEY" not in v["missing"] and "EMB_API_KEY" in v["missing"]


def test_update_writes_env_in_place_and_roundtrips(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# 我的配置\nUNKNOWN_KEY=keep\nPA_HOME_CITY=北京\nLLM_API_KEY=sk-old-key-0000\n", encoding="utf-8")
    s, environ = _settings(tmp_path)
    win = r"C:\Users\me\Documents\Obsidian Vault"
    out = s.update({"PA_VAULT": win, "PA_HOME_CITY": "", "PA_MORNING_BRIEF_AT": "08:00",
                    "LLM_API_KEY": MASK + "0000", "LLM_BASE_URL": "https://api.example.com/v1"})
    assert set(out["changed"]) == {"PA_VAULT", "PA_HOME_CITY", "PA_MORNING_BRIEF_AT", "LLM_BASE_URL"}
    assert out["restart"] and out["overridden"] == []
    text = env.read_text(encoding="utf-8")
    assert text.startswith("# 我的配置\nUNKNOWN_KEY=keep\n") and "PA_HOME_CITY" not in text     # 清空 = 删掉那一行
    vals = dotenv_values(env)
    assert vals["PA_VAULT"] == win and vals["LLM_API_KEY"] == "sk-old-key-0000"             # 反斜杠原样；掩码 = 没改
    assert environ["PA_VAULT"] == win and (tmp_path / ".env.bak").is_file()


def test_update_validates_everything_before_writing(tmp_path):
    s, _ = _settings(tmp_path)
    for bad in ({"PA_MORNING_BRIEF_AT": "25:00"}, {"PA_FACTS_MODE": "magic"}, {"LLM_BASE_URL": "api.example.com"},
                {"PA_NOTES_ROOTS": "relative/dir"}, {"PA_LOCAL_PORT": "99999"}, {"NOT_A_SETTING": "x"},
                {"PA_HOME_CITY": "北京\nLLM_API_KEY=evil"}):
        with pytest.raises(SettingsError):
            s.update({"PA_HOME_CITY": "上海", **bad})
    assert not (tmp_path / ".env").exists()                                    # 一项不合法，一项都不写


def test_external_env_wins_and_is_reported(tmp_path):
    s, environ = _settings(tmp_path, {"PA_HOME_CITY": "广州"}, {"PA_HOME_CITY"})
    out = s.update({"PA_HOME_CITY": "上海"})
    assert out["overridden"] == ["PA_HOME_CITY"] and environ["PA_HOME_CITY"] == "广州"
    assert _field(s.view(), "PA_HOME_CITY")["value"] == "广州"


def test_load_env_reads_home_env_without_overriding(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("PA_HOME_CITY=杭州\nPA_EVENING_CHECKIN_AT=22:30\n", encoding="utf-8")
    monkeypatch.setenv("PA_EVENING_CHECKIN_AT", "21:00")
    monkeypatch.delenv("PA_HOME_CITY", raising=False)
    monkeypatch.setattr(st, "_external", None)
    st.load_env(tmp_path, dev_env=False)
    try:
        assert os.environ["PA_HOME_CITY"] == "杭州" and os.environ["PA_EVENING_CHECKIN_AT"] == "21:00"
        assert st._external is not None and "PA_EVENING_CHECKIN_AT" in st._external and "PA_HOME_CITY" not in st._external
    finally:
        os.environ.pop("PA_HOME_CITY", None)


def test_pa_dev_env_0_skips_repo_env(tmp_path, monkeypatch):
    """桌面壳冒烟 / 演示首启用 PA_DEV_ENV=0：只读 PA_HOME/.env，不碰仓库 .env（里面有真实密钥和飞书凭证）。"""
    import dotenv
    calls = []
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(st, "_external", None)
    (tmp_path / ".env").write_text("PA_HOME_CITY=杭州\n", encoding="utf-8")
    monkeypatch.setenv("PA_DEV_ENV", "0")
    st.load_env(tmp_path)
    assert calls == [(tmp_path / ".env",)]          # 没有无参数的那次（仓库 .env）
    calls.clear()
    monkeypatch.setenv("PA_DEV_ENV", "1")
    st.load_env(tmp_path)
    assert calls[0] == () and len(calls) == 2


def test_child_env_drops_keys_loaded_from_home_env(tmp_path, monkeypatch):
    """pa start 拉起网关时不能把 PA_HOME/.env 的值当环境变量传下去：否则网关把向导写的值当成“外部覆盖”，
    设置页误标、改了也不生效（12-13 桌面壳冒烟发现）。"""
    (tmp_path / ".env").write_text("PA_HOME_CITY=杭州\n", encoding="utf-8")
    monkeypatch.delenv("PA_HOME_CITY", raising=False)
    monkeypatch.setenv("PA_EVENING_CHECKIN_AT", "21:00")
    monkeypatch.setattr(st, "_external", None)
    st.load_env(tmp_path, dev_env=False)
    try:
        env = st.child_env()
        assert "PA_HOME_CITY" not in env and env["PA_EVENING_CHECKIN_AT"] == "21:00"
        st.load_env(tmp_path, dev_env=False)        # 无控制台的网关会调两次：第二次不能把它当外部变量
        assert "PA_HOME_CITY" not in st._external and "PA_EVENING_CHECKIN_AT" in st._external
    finally:
        os.environ.pop("PA_HOME_CITY", None)
        monkeypatch.setattr(st, "_from_home", set())


def test_config_defaults_come_from_field_table(monkeypatch, tmp_path):
    for k in ("PA_MORNING_BRIEF_AT", "PA_EVENING_CHECKIN_AT", "PA_FACTS_MODE", "PA_LOCAL_PORT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PA_HOME", str(tmp_path))
    cfg = Config.from_env()
    assert cfg.morning_brief_at == BY_KEY["PA_MORNING_BRIEF_AT"].default
    assert cfg.evening_checkin_at == BY_KEY["PA_EVENING_CHECKIN_AT"].default
    assert cfg.facts_mode == BY_KEY["PA_FACTS_MODE"].default and cfg.local_port == 0


def test_config_files_validated_and_whitelisted(tmp_path):
    s, _ = _settings(tmp_path)
    with pytest.raises(SettingsError, match="不是合法的 TOML"):
        s.write_file("ledger_rules.toml", '[categories]\n餐饮 = ["奶茶"]\n')            # 中文键没加引号
    assert not (tmp_path / "ledger_rules.toml").exists()
    s.write_file("ledger_rules.toml", '[categories]\n"餐饮" = ["奶茶"]')
    assert s.read_file("ledger_rules.toml")["text"] == '[categories]\n"餐饮" = ["奶茶"]\n'
    for name in ("../evil.toml", ".env", "memory.db"):
        with pytest.raises(SettingsError, match="不认识"):
            s.write_file(name, "")
    assert {f["name"] for f in s.files()} == {"autonomy.toml", "ledger_rules.toml"}            # 没开的扩展，它的配置文件不列
    s.update({"PA_MODULES": ",".join(MODULES)})
    assert {f["name"] for f in s.files()} == set(st.CONFIG_FILES)


def test_gateway_settings_requests(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    gw.settings.environ, gw.settings.external = {}, set()
    out = asyncio.run(gw.request({"type": "settings_set", "req": 7, "changes": {"FEISHU_APP_SECRET": "secret-value-9876"}}))
    assert out["type"] == "settings_result" and out["req"] == 7 and out["changed"] == ["FEISHU_APP_SECRET"]
    got = asyncio.run(gw.request({"type": "settings_get"}))
    assert got["type"] == "settings" and "secret-value" not in str(got) and {x["name"] for x in got["extensions"]} == set(MODULES)
    err = asyncio.run(gw.request({"type": "settings_set", "changes": {"PA_MORNING_BRIEF_AT": "7点"}}))
    assert err["type"] == "error" and "HH:MM" in err["text"]
    res = asyncio.run(gw.request({"type": "config_file_set", "name": "autonomy.toml", "text": '[tools]\nmemory_search = "confirm"\n'}))
    assert res["type"] == "config_file_result"
    assert gw.autonomy.overrides.get("memory_search") == "confirm"


def test_gateway_starts_in_setup_mode_without_model_keys(tmp_path):
    """以前缺 LLM_* / EMB_* 时网关启动就抛 KeyError，向导连不上它。现在以设置模式启动：
    对话回“先完成向导”，不用模型的命令照常，要模型的命令也回提示，定时任务和开机补发都不跑。"""
    from myagent.personal.channels import Inbound
    from myagent.personal.gateway import STOP
    from myagent.personal.settings import NotConfigured, Unconfigured, setup_hint
    missing = ["LLM_API_KEY", "EMB_API_KEY"]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [])
    gw.setup_missing, gw.llm = missing, Unconfigured(missing)
    started = []
    gw.jobs.startup = lambda: started.append("catch-up")
    gw.scheduler.run_forever = lambda: started.append("ticker")

    async def scenario():
        task = asyncio.create_task(gw.run_forever())
        for text in ("你好", "/记账 35 午饭"):
            gw.inbox.put_nowait(Inbound("fake", text))
        await asyncio.sleep(0.05)

        async def needs_model(text, channel=None):
            raise NotConfigured(setup_hint(missing))
        gw.command = needs_model
        gw.inbox.put_nowait(Inbound("fake", "/brief"))
        gw.inbox.put_nowait(STOP)
        await asyncio.wait_for(task, 2)
    asyncio.run(scenario())
    replies = chans["fake"].replies
    assert "首启向导" in replies[0] and "对话模型 · API Key" in replies[0]
    assert "已记账" in replies[1] and "首启向导" in replies[2]
    assert started == [] and llm.seen == []
    with pytest.raises(NotConfigured):
        asyncio.run(Unconfigured(missing).embed(["x"]))
