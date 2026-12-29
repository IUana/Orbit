"""桌面端“我的画像”页（D76）：重点清单（D100，能改，走 pages.focus_action）、核心画像、谁能看到；学习状态和生活信息由各扩展交（事件 page，D83）。

只读 memory.db：不建表、不写库、不调模型。页面按钮只做跳转，或把一句话填进输入框由用户自己发。
核心画像的每一行截出开头一句当短语（gist），原文在前端点开看；不让模型润色，免得画像里出现用户没说过的话。
学习、生活两边都给：这是用户看自己的数据，不是召回（同记忆页）。
"""
import re

from .follow import focus_view
from .memory.core import SIDE_BLOCKS
from .memory.scope import GLOBAL, LABEL, SPACES, quota
from .profile import PROFILE_BLOCKS, split_lines

GIST_MAX = 30

_BULLET = re.compile(r"^(?:[-*+•]\s+|\d+[.)、]\s+)")
_TAIL_DATE = re.compile(r"\s*[（(]\s*(\d{4}-\d{2}-\d{2})\s*[)）]\s*$")
_NOTE = re.compile(r"[（(][^（()）]*\d{4}-\d{2}(?:-\d{2})?[^（()）]*[)）]")    # “（2026-11-02 告知）”这类记录说明
_HEAD_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*(?:起|[:：])?\s*")
_SUBJECT = re.compile(r"^用户(?:的|(?!体验|画像|名|数据|界面|态|量|端))\s*")   # “用户体验”这类词不拆
_SAID = re.compile(r"^(?:自述|提出|决定|告知|反馈|明确)[:：]\s*")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# 环境路径、变量名：是给 agent 干活用的配置，不是“你是谁”，排到最后
_SETUP = re.compile(r"[A-Za-z]:\\|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")


def gist(line: str) -> dict:
    """核心画像的一行 → {text: 开头一句, date, setup}。只截取、不改写。"""
    s = re.sub(r"\*\*|`", "", _BULLET.sub("", line)).strip()
    dates = _DATE.findall(s)
    s = _TAIL_DATE.sub("", s)
    s = _HEAD_DATE.sub("", s)
    s = _NOTE.sub("", s)
    s = _SAID.sub("", _SUBJECT.sub("", s)).strip()
    cut = next((m.start() for m in re.finditer(r"[，。；;！？（(\n]|,\s", s) if m.start() >= 3), len(s))
    head = s[:cut].rstrip(" ：:、")
    if len(head) > GIST_MAX:
        head = head[:GIST_MAX].rstrip() + "…"
    return {"text": head or line.strip()[:GIST_MAX], "date": max(dates) if dates else None, "setup": bool(_SETUP.search(line))}


def core_lines(store) -> dict[str, list[dict]]:
    """三个核心块的短语。当前关注按日期从新到旧；其余保持原顺序，配置条目排最后。"""
    out = {}
    for label in PROFILE_BLOCKS:
        rows = [{"id": f"{label}:{i}", "block": label, "full": ln, **gist(ln)}
                for i, ln in enumerate(split_lines((store.block(label) or {}).get("value", "")))]
        if label == "current_focus":
            rows.sort(key=lambda r: r["date"] or "", reverse=True)
        rows.sort(key=lambda r: r["setup"])            # sort 是稳定的
        out[label] = rows
    return out


def _visibility(store, core: dict, k: int = 8) -> dict:
    """自动召回的真实规则（D79）。列是“这句话在说学习 / 在说生活”，格子是：
    always 每次都带；main 主边，按相关度挑；few 次要的一边，最多带几条；none 不带。
    名额直接取 scope.quota，和召回用的是同一份，不会写一套做一套。"""
    counts = {s: 0 for s in (*SPACES, GLOBAL)}
    for m in store.select():
        counts[m.get("space") or SPACES[0]] = counts.get(m.get("space") or SPACES[0], 0) + 1
    side = {v: k for k, v in SIDE_BLOCKS.items()}
    rows = [{"name": "通用画像", "count": sum(len(v) for k, v in core.items() if k not in side),
             "how": dict.fromkeys(SPACES, "always")}]
    rows += [{"name": f"{LABEL[s]}画像", "count": len(core[b]), "how": {x: "always" if x == s else "none" for x in SPACES}}
             for s, b in SIDE_BLOCKS.items()]
    rows.append({"name": "通用记忆", "count": counts[GLOBAL], "how": dict.fromkeys(SPACES, "main")})
    rows += [{"name": f"{LABEL[s]}记忆", "count": counts[s], "how": {x: "main" if x == s else "few" for x in SPACES}} for s in SPACES]
    q = quota("study", k)
    return {"spaces": {s: LABEL[s] for s in SPACES}, "rows": rows, "quota": {"main": q["main"], "few": q["life"]}}


def overview(store, clock, pages=(), *, quiet=("23:00", "08:00")) -> dict:
    """pages：各扩展交的部分（study / life / calendar……）；其中 visibility 是“谁能看到”里它自己的那几行。"""
    now = clock.now()
    core = core_lines(store)
    vis = _visibility(store, core)
    vis["rows"] += [row for p in pages for row in p.get("visibility", ())]
    return {"now": int(now.timestamp()), "today": now.date().isoformat(), "hour": now.hour + now.minute / 60 + now.second / 3600,
            "quiet": list(quiet), "core": core, "study": None, "life": None, "calendar": False,
            "focus": focus_view(store, clock),
            **{k: v for p in pages for k, v in p.items() if k != "visibility"}, "visibility": vis}
