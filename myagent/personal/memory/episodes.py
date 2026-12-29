"""Episodes 层：Generative Agents 的 memory stream，粒度是“一段对话发生了什么”。

会话重置时把旧会话整理成几条带日期的事件，回答“上周三我们聊了什么”“我上次卡在哪”。
facts 只收用户原话，所以“助手当时建议了什么”只能靠这一层记住（LongMemEval 的 single-session-assistant 题型）。
读外部内容那一轮的助手回复带 tainted 标记，这里只看得到占位，外部内容不会经由摘要进入长期记忆。
之后几轮的回复可能又讲到它：照常整理，但用到这些回复的那几条也标上 tainted（D92）——想起来时带着
“可能参考过外部资料”，从它归纳出来的也算，/dream 不拿它们改画像。
每条还记着出自哪几句（source.at，D101）：行首带编号，模型写出用到了哪几行，代码核对后换成日志里的位置，之后能直接翻回去。
"""
import logging

from ...llm import parse_json
from ...session import OUTSIDE
from ..clock import fmt_time
from .scope import label_of
from .write_filter import log_blocked

log = logging.getLogger("myagent.memory.episodes")

EPISODE_PROMPT = """把下面这段对话整理成 1–4 条“事件记忆”，供以后回忆“那天我们聊了什么”。
对话时间：{start} 到 {end}。

- 每条 1–3 句，写清日期、主题、结论或产出、用户的反应和遇到的困难。
- 助手给出的关键建议、方案、推荐也要记下，写成“助手建议……”。
- 不要逐句复述，不要写寒暄。{note}
- importance 1–10：1 是闲聊，10 是重要决定或里程碑。
- space：这件事属于哪边。study = 学习、科研、写代码、做项目（包括开发这个助理本身）、求职面试；
  life = 日常起居、花钱记账、出行、健康、家人朋友、娱乐、日常办事；两边都沾、分不开的写 global。
  同一段对话里学习的事和生活的事要分成不同的条目写，不要混在一条里。
- lines：这条事件是从哪几行写出来的，填行首的编号，用到的都要填。编号只写在这里，不要写进正文。

只输出 JSON：{{"episodes": [{{"text": "...", "importance": 5, "space": "study", "lines": [1, 2]}}]}}"""
# 只在这段里真有这种回复时才加，平时的提示词和以前一样
NOTE = f"""
- 标着“{OUTSIDE}”的助手回复，里面的说法没有核实过：写成“助手说……”“助手建议……”，不要写成事实；标注本身不用抄进正文。"""

CHUNK_CHARS = 6000


def chunks(transcript: list[dict]) -> list[list[dict]]:
    out, cur, size = [], [], 0
    for m in transcript:
        if cur and size + len(m["text"]) > CHUNK_CHARS:
            out.append(cur)
            cur, size = [], 0
        cur.append(m)
        size += len(m["text"])
    return out + ([cur] if cur else [])


def _outside(part: list[dict], cited) -> bool:
    """这条经历有没有用到可能参考过外部资料的回复。模型只说出自哪几行，算不算由代码定：按一问一答看，
    引了用户那句，后面的回复也算用到了；没说、说得不对，都当作有。"""
    if not any(m.get("after_external") for m in part):
        return False
    if not isinstance(cited, list) or not cited or not all(type(n) is int and 1 <= n <= len(part) for n in cited):
        return True
    for n in cited:
        rest = part[n - 1:]
        end = next((k for k, m in enumerate(rest) if k and m["role"] == "user"), len(rest)) if rest[0]["role"] == "user" else 1
        if any(m.get("after_external") for m in rest[:end]):
            return True
    return False


def _spots(part: list[dict], cited) -> dict:
    """用到的那几行在日志里是第几个事件。没说、说得不对的不记，留给 /memory 补出处。"""
    at = {part[n - 1].get("at") for n in cited if type(n) is int and 1 <= n <= len(part)} - {None} if isinstance(cited, list) else set()
    return {"at": sorted(at)} if at else {}


async def build_episodes(llm, store, embedder, *, transcript, source) -> list[int]:
    ready, ids = [], []           # 全部整理完再写：中途断网时一条都不写，下次重做才不会重复
    for part in chunks(transcript):
        near = any(m.get("after_external") for m in part)
        text = "\n".join(f"{i}. [{fmt_time(m['ts'])}] {'用户' if m['role'] == 'user' else '助手'}: {m['text'][:1500]}"
                         for i, m in enumerate(part, 1))
        raw = await llm.complete([
            {"role": "system", "content": EPISODE_PROMPT.format(start=fmt_time(part[0]["ts"]), end=fmt_time(part[-1]["ts"]),
                                                                note=NOTE if near else "")},
            {"role": "user", "content": text},
        ], json_mode=True)
        eps = [e for e in parse_json(raw).get("episodes", []) if str(e.get("text", "")).strip()]
        if not eps:
            continue
        ready.append((part, eps, await embedder.embed([e["text"] for e in eps])))
    for part, eps, vecs in ready:
        for e, v in zip(eps, vecs):
            blocked = store.check_write(e["text"])
            if blocked:
                store.log_blocked("BLOCKED", e["text"], blocked, actor="archiver")
                log_blocked(e["text"], reason=blocked, where="episodes.build", logger=log)
                continue
            ids.append(store.add("episode", e["text"], importance=e.get("importance", 5), vec=v,
                                 source={**source, "origin": "agent", "side": "auto", **_spots(part, e.get("lines")), **({"tainted": True} if _outside(part, e.get("lines")) else {})},
                                 valid_from=part[0]["ts"], actor="archiver",
                                 space=label_of(e.get("space"))))
    return ids