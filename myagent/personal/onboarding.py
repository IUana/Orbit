"""首启向导的后端（D70 ②④⑦）：厂商预设、测通、保存模型配置、模块勾选、画像问题、完成标记。

全部做成网关的本机渠道接口（`wizard_*` 消息），Tauri 壳、TUI 或别的前端只负责画界面。
向导的顺序：模型（必填，保存后要重启网关）→ 功能 → 画像（可跳过，开着的扩展可以多问一句）→ 完成（开着的扩展可以在这页放自己的设置步骤）。

几条取舍：
- 厂商预设只写接口地址和向量模型名；对话模型从厂商的 /models 列表里让用户选，不写死模型名（各家改名很快）。
- 没有 embedding 接口的厂商（DeepSeek、Kimi、星辰）要再选一个向量厂商、多填一个 key（D70 用户定的“按厂商分流”）。
- 测通只在用户点“测试”时发请求，用的是用户刚填的 key，结果不落盘；保存走 settings.update（整体校验、写 PA_HOME/.env）。
- 画像只拼用户原话（profile.draft_from_answers，不调模型，不变量 3）。
"""
import asyncio
import re
from dataclasses import dataclass

from .modules import MODULES, dump
from .profile import ONBOARDING_QUESTIONS, draft_from_answers
from .settings import FIELDS, Settings, SettingsError

TEST_TIMEOUT = 20.0
_DONE_KEY = "onboarding_done"
_GREETED_KEY = "onboarding_greeted"
_MODULES_KEY = "modules_default_checked"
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


def save_models(settings: Settings, chat: dict, embedding: dict | None = None) -> dict:
    """chat = {provider, api_key, model, base_url?}；embedding 不给就沿用对话厂商（它得有向量模型）。
    另配的模型（后台、隔离分读、扩展自己的）都清空，回退到对话模型（llm.py 的回退规则），向导里不让用户操心这些。"""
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
        **{f.key: "" for f in FIELDS if re.search(r"_LLM_(BASE_URL|MODEL_ID|API_KEY)$", f.key)},
        "LLM_BASE_URL": url, "LLM_MODEL_ID": str(chat["model"]).strip(), "LLM_API_KEY": str(chat.get("api_key") or ""),
        "EMB_BASE_URL": _endpoint(emb.get("provider") or "custom", emb.get("base_url")), "EMB_MODEL_ID": emb_model,
        "EMB_API_KEY": str(emb.get("api_key") or ""),
    }
    for key in ("LLM_API_KEY", "EMB_API_KEY"):
        if not changes[key].strip():
            raise SettingsError("API Key 不能为空")
    return settings.update(changes)


def set_modules(settings: Settings, modules: list[str]) -> dict:
    return settings.update({"PA_MODULES": ",".join(modules) or ","})       # 一个都没勾也要传：空值是“恢复默认”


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


def state(settings: Settings, store) -> dict:
    """向导该停在哪一步。前端每次打开都先问这个；done 之后不再自动弹向导。"""
    missing = settings.missing()
    view = settings.view()

    def value(group, key):
        return next((f for f in view["groups"][group]["fields"] if f["key"] == key), {})
    profile_done = any((store.block(b) or {}).get("value") for b in ("user_profile", "current_focus"))
    done = bool(store.kv_get(_DONE_KEY))
    if missing:
        step = "models"
    elif done:
        step = "done"
    elif value("modules", "PA_MODULES").get("source") == "default":      # 还没勾过要哪些功能
        step = "modules"
    elif not profile_done:
        step = "profile"                                 # 可以跳过：前端直接调 wizard_finish
    else:
        step = "finish"
    return {"step": step, "done": done, "missing": missing, "providers": provider_list(),
            "extensions": [{k: v for k, v in x.items() if k != "fields"} for x in view["extensions"]],
            "profile_done": profile_done, "questions": profile_questions()}


def finish(store, clock):
    store.kv_set(_DONE_KEY, {"at": clock.time()})


def keep_old_modules(settings: Settings, store, clock) -> bool:
    """D83 ⑥：没设置过功能模块时，以前是全开，现在只开官方的。用过旧版的人保持全开：把名单写下来。返回写了没有。
    只在升级后第一次启动时判断一次。以后库里总会有用过的痕迹，就分不出是老用户还是默认开着用起来的新用户了。"""
    if store.kv_get(_MODULES_KEY):
        return False
    used = store.kv_get(_DONE_KEY) or store.db.execute("SELECT 1 FROM llm_usage LIMIT 1").fetchone()
    old = bool(used) and not settings.environ.get("PA_MODULES")
    if old:
        settings.update({"PA_MODULES": dump(MODULES)})
    store.kv_set(_MODULES_KEY, {"at": clock.time(), "kept_all": old})
    return old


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
