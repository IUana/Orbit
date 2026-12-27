"""挑哪几条写成动态：打分、判重、每批的搭配，全由代码定（不调对话模型）。"""
from dataclasses import dataclass, field

import numpy as np

from ...personal.daily.interests import match_topic, token_set
from .sources import Item, canonical

PER_BATCH = 4
FLOOR = 1.5               # 低于这个分宁可不写
FRESH = 48 * 3600         # 只看两天内的
MAX_TWEETS = 2            # 每批最多几条推文
BIG_NEWS = 2.2            # 不在关注话题里，但来源自己给分很高的“大事”（AI HOT 74 分以上，正好是它精选的一半）；涨星快的项目不算大事
LESS = 1.5
# 标题加摘要的向量余弦。12-25 用 AI HOT 归好的 10 个热点（68 对同一事件）和 60 条精选（1770 对）量的：
# 0.78 以上的“不同”条目几乎都是同一件事的另一篇报道，合成一条正合适；换向量模型要重量
SAME = 0.78


@dataclass(frozen=True)
class Topic:
    name: str
    terms: tuple[str, ...] = ()        # 英文说法：对英文标题，也拿去 Hacker News 搜
    goal: str = ""                     # 来自哪个目标


@dataclass
class Taste:
    focus: list[Topic] = field(default_factory=list)        # 想看的：主旨里的话题和目标
    mute: list[Topic] = field(default_factory=list)         # 不想看的：完全不出现
    less_topics: list[str] = field(default_factory=list)    # 在动态里点过“少看”的
    less_authors: list[str] = field(default_factory=list)
    liked_authors: dict[str, int] = field(default_factory=dict)
    liked_topics: dict[str, int] = field(default_factory=dict)


@dataclass
class Candidate:
    item: Item
    score: float
    hits: list[Topic]             # 命中的关注话题
    why: str
    vec: np.ndarray | None = None
    more: list[Item] = field(default_factory=list)          # 同一件事的其他来源


def rate(it: Item, taste: Taste, now: float) -> Candidate | None:
    """总分 = 来源底分 + 命中话题 + 喜欢过的 − 少看的 − 放久了的。命中屏蔽主题返回 None。"""
    text = f"{it.title}\n{it.body[:1500]}"
    low, toks = text.lower(), token_set(text)
    hit = lambda words: [w for w in words if match_topic(w, text, low, toks)]
    about = lambda topics: [t for t in topics if hit((t.name, *t.terms))]
    if about(taste.mute):
        return None
    focus, liked = about(taste.focus), hit(taste.liked_topics)
    author = taste.liked_authors.get(it.author, 0)
    score = it.quality + min(2, len(focus)) + 0.3 * min(3, author) + 0.3 * min(3, sum(taste.liked_topics[t] for t in liked))
    score -= 0.5 * max(0.0, now - it.published) / 86400
    if it.author in taste.less_authors or hit(taste.less_topics):
        score -= LESS
    reason = ((f"和你的目标“{focus[0].goal[:24]}”有关" if focus[0].goal else f"和你关注的“{focus[0].name}”有关") if focus else f"你喜欢过 {it.author} 的内容" if author
              else f"你喜欢过“{liked[0]}”的内容" if liked else "")
    return Candidate(it, round(score, 3), focus, "；".join(filter(None, [reason, it.note])))


def same_event(a: Candidate, url: str, vec) -> bool:
    return bool(url and url == canonical(a.item.url)) or (a.vec is not None and vec is not None and len(a.vec) == len(vec) and float(a.vec @ vec) >= SAME)


def pick(cands: list[Candidate], n: int = PER_BATCH, first: Candidate | None = None) -> list[Candidate]:
    """按分数从高到低挑 n 条，first 是已经定下的一条（热议）。同一件事合成一条，同一个作者一批只出一条；
    全是关注话题时留最后一条给话题之外的大事，免得越看越窄。"""
    chosen = [first] if first else []
    ranked = sorted((c for c in cands if c.score >= FLOOR), key=lambda c: (-c.score, -c.item.published))

    def fits(c, among):
        return all(c.item.author != x.item.author for x in among) and (
            c.item.source != "x" or sum(x.item.source == "x" for x in among) < MAX_TWEETS)
    left = []
    for c in ranked:
        twin = next((x for x in chosen if same_event(x, canonical(c.item.url), c.vec)), None)
        if twin:
            twin.more.append(c.item)
        elif len(chosen) < n and fits(c, chosen):
            chosen.append(c)
        else:
            left.append(c)
    if len(chosen) == n and all(c.hits for c in chosen):
        big = max((c for c in left if not c.hits and c.item.quality >= BIG_NEWS and c.item.kind != "repo" and fits(c, chosen[:-1])), key=lambda c: c.score, default=None)
        if big:
            big.why = f"不在你关注的话题里，但是件大事；{big.item.note}"
            chosen[-1] = big
    return chosen
