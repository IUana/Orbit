"""首启向导的后端（D70 ②④⑦）：厂商预设、测通、保存模型配置、模块勾选、画像问题、完成标记。

全部做成网关的本机渠道接口（`wizard_*` 消息），Tauri 壳、TUI 或别的前端只负责画界面。
向导的顺序：模型（必填，保存后要重启网关）→ 模块 → 画像（可跳过）→ 飞书（可选，P1b 配对码）→ 完成。

几条取舍：
- 厂商预设只写接口地址和向量模型名；对话模型从厂商的 /models 列表里让用户选，不写死模型名（各家改名很快）。
- 没有 embedding 接口的厂商（DeepSeek、Kimi、星辰）要再选一个向量厂商、多填一个 key（D70 用户定的“按厂商分流”）。
- 测通只在用户点“测试”时发请求，用的是用户刚填的 key，结果不落盘；保存走 settings.update（整体校验、写 PA_HOME/.env）。
- 画像只拼用户原话（profile.draft_from_answers，不调模型，不变量 3）；论文关键词直接写进 sources.toml，
  只在文件还不存在时写（已有的配置交给设置页编辑，向导不覆盖）。
"""
import asyncio
import json
import re
from dataclasses import dataclass

from .modules import MODULES
from .modules import parse as parse_modules
from .profile import ONBOARDING_QUESTIONS, draft_from_answers
from .settings import Settings, SettingsError

TEST_TIMEOUT = 20.0
_DONE_KEY = "onboarding_done"
_GREETED_KEY = "onboarding_greeted"
# 首次见面的开场白（D72，对标 Duet 的对话式开场；向导本身仍是弹窗，D71 ②）
GREETING = ("你好，我是 Orbit。把需要长期跟进的研究或生活事务交给我，我会在授权范围内安静运转、沉淀脉络，"
            "只在真正需要你做取舍的时候提醒你。今天，想先从哪一件事开始？")


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    base_url: str
    embedding_model: str | None = None    # None = 这家没有 embedding 接口，要另选向量厂商
    note: str = ""


# 接口地址和向量模型名以各家官方 OpenAI 兼容文档为准；模型名会变，测通失败时用户可以在表单里改
PROVIDERS: tuple[Provider, ...] = (
    Provider("deepseek", "DeepSeek", "https://api.deepseek.com/v1", note="没有向量模型，需要另配一个"),
    Provider("qwen", "通义千问（阿里云百炼）", "https://dashscope.aliyuncs.com/compatible-mode/v1", "text-embedding-v3"),
    Provider("zhipu", "智谱 GLM", "https://open.bigmodel.cn/api/paas/v4", "embedding-3"),
    Provider("siliconflow", "硅基流动", "https://api.siliconflow.cn/v1", "BAAI/bge-m3"),
    Provider("moonshot", "Kimi（月之暗面）", "https://api.moonshot.cn/v1", note="没有向量模型，需要另配一个"),
    Provider("teleai", "星辰（中国电信）", "https://api-maas.teleai.com.cn/v1", note="没有向量模型，需要另配一个"),
    Provider("custom", "其他 OpenAI 兼容接口", "", note="自己填接口地址和模型名"),
)
BY_ID = {p.id: p for p in PROVIDERS}


def provider_list() -> list[dict]:
    return [{"id": p.id, "name": p.name, "base_url": p.base_url, "has_embedding": p.embedding_model is not None,
             "embedding_model": p.embedding_model or "", "note": p.note} for p in PROVIDERS]


def _endpoint(provider: str, base_url: str | None) -> str:
    p = BY_ID.get(provider or "custom")
    if p is None:
        raise SettingsError(f"不认识的厂商：{provider}")
    url = (base_url or p.base_url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise SettingsError("要填接口地址（http:// 或 https:// 开头）")
    return url


def _client(base_url: str, api_key: str):
    from openai import AsyncOpenAI
    if not str(api_key or "").strip():
        raise SettingsError("要先填 API Key")
    return AsyncOpenAI(api_key=api_key.strip(), base_url=base_url, timeout=TEST_TIMEOUT, max_retries=0)


def brief_error(e: Exception, timeout: float | None = TEST_TIMEOUT) -> str:
    """把 SDK 的异常翻成一句人话；不回显 key（异常文本里一般没有，保险起见也不拼进去）。
    向导测通和对话出错（gateway）共用：用户看到的是“Key 不对”而不是 APIConnectionError。"""
    status = getattr(e, "status_code", None)
    if status == 401:
        return "Key 不对或已失效（401）"
    if status == 403:
        return "这个 Key 没有权限调用该模型（403）"
    if status == 404:
        return "接口地址或模型名不对（404）"
    if status == 429:
        return "被限流或余额不足（429）"
    if isinstance(e, asyncio.TimeoutError) or "timeout" in type(e).__name__.lower():
        return f"{int(timeout)} 秒内没有响应：检查网络和接口地址" if timeout else "模型接口没有及时响应：检查网络和接口地址"
    if type(e).__name__ == "APIConnectionError":
        return "连不上模型接口：检查网络，或到设置页核对接口地址"
    return f"{type(e).__name__}: {str(e)[:160]}"


async def test_chat(provider: str, api_key: str, model: str = "", base_url: str | None = None, *, client=None) -> dict:
    """列出可用模型；给了 model 就再发一条最短的对话确认真能调通。"""
    url = _endpoint(provider, base_url)
    client = client or _client(url, api_key)
    models: list[str] = []
    try:
        page = await client.models.list()
        models = sorted(m.id for m in getattr(page, "data", []) or [])
    except Exception:          # 有的厂商不开放 /models：不算失败，让用户手填模型名
        models = []
    if not model:
        if models:
            return {"ok": True, "models": models, "checked": "models"}
        return {"ok": False, "models": [], "error": "拿不到模型列表：请直接填模型名再测"}
    try:
        await client.chat.completions.create(model=model, messages=[{"role": "user", "content": "ping"}],
                                             max_tokens=1)
    except Exception as e:
        return {"ok": False, "models": models, "error": brief_error(e)}
    return {"ok": True, "models": models, "checked": "chat"}


async def test_embedding(provider: str, api_key: str, model: str = "", base_url: str | None = None, *,
                         client=None) -> dict:
    url = _endpoint(provider, base_url)
    model = (model or (BY_ID[provider].embedding_model if provider in BY_ID else "") or "").strip()
    if not model:
        raise SettingsError("这家没有预设的向量模型：请选一个有向量模型的厂商，或手填模型名")
    client = client or _client(url, api_key)
    try:
        res = await client.embeddings.create(model=model, input=["测试"])
    except Exception as e:
        return {"ok": False, "error": brief_error(e)}
    return {"ok": True, "dim": len(res.data[0].embedding), "model": model}


FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"


def _post_json(url: str, payload: dict) -> dict:
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=TEST_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def test_feishu(app_id: str, app_secret: str, *, post=None) -> dict:
    """用 App ID / Secret 换一次 tenant_access_token：换得到说明凭据对。token 本身不保存、不返回。"""
    if not app_id.strip() or not app_secret.strip():
        raise SettingsError("要填 App ID 和 App Secret")
    try:
        data = await asyncio.to_thread(post or _post_json, FEISHU_TOKEN_URL,
                                       {"app_id": app_id.strip(), "app_secret": app_secret.strip()})
    except Exception as e:
        return {"ok": False, "error": brief_error(e)}
    if data.get("code") == 0 and data.get("tenant_access_token"):
        return {"ok": True}
    return {"ok": False, "error": f"飞书返回 {data.get('code')}：{str(data.get('msg') or '')[:120]}"}


def save_models(settings: Settings, chat: dict, embedding: dict | None = None) -> dict:
    """chat = {provider, api_key, model, base_url?}；embedding 不给就沿用对话厂商（它得有向量模型）。
    后台 / 隔离分读模型清空，回退到对话模型（llm.py 的回退规则），向导里不让用户操心这两组。"""
    url = _endpoint(chat.get("provider", ""), chat.get("base_url"))
    if not str(chat.get("model") or "").strip():
        raise SettingsError("要选一个对话模型")
    emb = embedding or {"provider": chat.get("provider"), "api_key": chat.get("api_key"), "base_url": chat.get("base_url")}
    emb_provider = BY_ID.get(emb.get("provider") or "custom")
    emb_model = str(emb.get("model") or (emb_provider.embedding_model if emb_provider else "") or "").strip()
    if not emb_model:
        raise SettingsError(f"{BY_ID[chat['provider']].name if chat.get('provider') in BY_ID else '这家'}没有向量模型："
                            "再选一个向量厂商（比如硅基流动或通义）并填它的 Key")
    changes = {
        "LLM_BASE_URL": url, "LLM_MODEL_ID": str(chat["model"]).strip(), "LLM_API_KEY": str(chat.get("api_key") or ""),
        "EMB_BASE_URL": _endpoint(emb.get("provider") or "custom", emb.get("base_url")), "EMB_MODEL_ID": emb_model,
        "EMB_API_KEY": str(emb.get("api_key") or ""),
        "BG_LLM_BASE_URL": "", "BG_LLM_MODEL_ID": "", "BG_LLM_API_KEY": "",
        "QUARANTINE_LLM_BASE_URL": "", "QUARANTINE_LLM_MODEL_ID": "", "QUARANTINE_LLM_API_KEY": "",
        "REVIEW_LLM_BASE_URL": "", "REVIEW_LLM_MODEL_ID": "", "REVIEW_LLM_API_KEY": "",
    }
    for key in ("LLM_API_KEY", "EMB_API_KEY"):
        if not changes[key].strip():
            raise SettingsError("API Key 不能为空")
    return settings.update(changes)


def set_modules(settings: Settings, modules: list[str]) -> dict:
    return settings.update({"PA_MODULES": ",".join(modules) or ","})


def _form_prompt(prompt: str) -> tuple[str, str]:
    """聊天冷启动的问法带“【冷启动 n/4 · …】”和“回复跳过略过”，表单里用不上：去掉，例子单独返回给输入框占位。"""
    question, _, rest = prompt.partition("\n")
    question = re.sub(r"^【[^】]*】", "", question).strip()
    example = re.sub(r"[；;]?\s*回复“跳过”或“-”略过", "", rest).strip("（）() \n")
    return question, example.removeprefix("例：")


def profile_questions() -> list[dict]:
    out = []
    for k, _blk, title, prompt in ONBOARDING_QUESTIONS:
        question, example = _form_prompt(prompt)
        out.append({"key": k, "title": title, "prompt": question, "example": example})
    return out


def profile_submit(store, clock, answers: dict, *, confirm: bool) -> dict:
    """向导里的画像表单：confirm=False 只给预览，True 才写核心块。命中敏感词的回答整条拒绝（write_filter）。"""
    answers = {k: str(v or "").strip() for k, v in (answers or {}).items()}
    for key, text in answers.items():
        reason = store.check_write(text) if text else ""
        if reason:
            from .memory.write_filter import describe_reason
            raise SettingsError(f"「{key}」这题的回答里有不能写进画像的内容（{describe_reason(reason)}），改一下再提交")
    draft = draft_from_answers(store, clock, answers, reset=False)
    if draft is None:
        return {"committed": False, "draft": {}, "message": "都跳过了，画像没有改。以后可以在对话里说 /profile init。"}
    if not confirm:
        return {"committed": False, "draft": draft}
    for label, value in draft.items():
        store.set_block(label, value, actor="user", op="PROFILE_WIZARD")
    return {"committed": True, "draft": draft}


def write_paper_keywords(settings: Settings, keywords: list[str]) -> dict:
    """论文早报的关键词：只在 sources.toml 还不存在时写，已有的交给设置页编辑。"""
    kws = [k.strip() for k in keywords if str(k).strip()]
    if not kws:
        return {"written": False}
    if (settings.home / "sources.toml").is_file():
        return {"written": False, "reason": "已有 sources.toml，请在设置页里编辑关键词"}
    text = "[arxiv]\nkeywords = [" + ", ".join(json.dumps(k, ensure_ascii=False) for k in kws) + "]\n"
    settings.write_file("sources.toml", text)
    return {"written": True, "keywords": kws}


def state(settings: Settings, store) -> dict:
    """向导该停在哪一步。前端每次打开都先问这个；done 之后不再自动弹向导。"""
    missing = settings.missing()
    env = settings.view()["groups"]

    def value(group, key):
        return next((f for f in env[group]["fields"] if f["key"] == key), {})
    modules_field = value("modules", "PA_MODULES")
    feishu = value("feishu", "FEISHU_APP_ID").get("set") and value("feishu", "FEISHU_APP_SECRET").get("set")
    profile_done = any((store.block(b) or {}).get("value") for b in ("user_profile", "current_focus"))
    done = bool(store.kv_get(_DONE_KEY))
    if missing:
        step = "models"
    elif done:
        step = "done"
    elif modules_field.get("source") == "default":      # 还没勾过模块（全开是默认值，不等于用户选了全开）
        step = "modules"
    elif not profile_done:
        step = "profile"                                 # 可以跳过：前端直接调 wizard_finish
    else:
        step = "finish"
    return {"step": step, "done": done, "missing": missing, "providers": provider_list(),
            "modules": {"available": MODULES, "enabled": sorted(parse_modules(modules_field.get("value")))},
            "feishu_configured": bool(feishu), "profile_done": profile_done, "questions": profile_questions()}


def finish(store, clock) -> dict:
    store.kv_set(_DONE_KEY, {"at": clock.time()})
    return {"done": True}


def greet_once(store, clock, session) -> bool:
    """向导完成后第一次正常启动时，把开场白作为助手消息写进主会话，只写一次。

    为什么写进会话而不是只在界面上显示：用户接着回“先从论文开始”时，模型得知道自己刚问过什么（不变量 2）。
    主会话里已经有对话（老用户升级、或者向导之前就聊过）就不再打招呼，只记一笔“已经见过”。
    设置模式（没配模型）不调用它：那时候没法接话。
    """
    if not store.kv_get(_DONE_KEY) or store.kv_get(_GREETED_KEY):
        return False
    store.kv_set(_GREETED_KEY, {"at": clock.time()})
    if any(e.get("type") == "message" for e in session.events):
        return False
    session.add_message({"role": "assistant", "content": GREETING})
    return True
