"""Episodes 层：Generative Agents 的 memory stream，粒度是“一段对话发生了什么”。

会话重置时把旧会话整理成几条带日期的事件，回答“上周三我们聊了什么”“我上次卡在哪”。
facts 只收用户原话，所以“助手当时建议了什么”只能靠这一层记住（LongMemEval 的 single-session-assistant 题型）。
接触过外部内容之后的助手回复带 tainted 标记，这里直接跳过，外部内容不会经由摘要进入长期记忆。
"""
import logging

from ...llm import parse_json
from ..clock import fmt_time
from .scope import label_of
from .write_filter import log_blocked

log = logging.getLogger("myagent.memory.episodes")

EPISODE_PROMPT = """把下面这段对话整理成 1–4 条“事件记忆”，供以后回忆“那天我们聊了什么”。
对话时间：{start} 到 {end}。

- 每条 1–3 句，写清日期、主题、结论或产出、用户的反应和遇到的困难。
- 助手给出的关键建议、方案、推荐也要记下，写成“助手建议……”。
- 不要逐句复述，不要写寒暄。
- importance 1–10：1 是闲聊，10 是重要决定或里程碑。
- space：这件事属于哪边。study = 学习、科研、写代码、做项目（包括开发这个助理本身）、求职面试；
  life = 日常起居、花钱记账、出行、健康、家人朋友、娱乐、日常办事；两边都沾、分不开的写 global。
  同一段对话里学习的事和生活的事要分成不同的条目写，不要混在一条里。

只输出 JSON：{{"episodes": [{{"text": "...", "importance": 5, "space": "study"}}]}}"""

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


async def build_episodes(llm, store, embedder, *, transcript, source) -> list[int]:
    ready, ids = [], []           # 全部整理完再写：中途断网时一条都不写，下次重做才不会重复
    for part in chunks(transcript):
        text = "\n".join(f"[{fmt_time(m['ts'])}] {'用户' if m['role'] == 'user' else '助手'}: {m['text'][:1500]}"
                         for m in part)
        raw = await llm.complete([
            {"role": "system", "content": EPISODE_PROMPT.format(start=fmt_time(part[0]["ts"]), end=fmt_time(part[-1]["ts"]))},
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
                                 source={**source, "origin": "agent", "side": "auto"}, valid_from=part[0]["ts"], actor="archiver",
                                 space=label_of(e.get("space"))))
    return ids