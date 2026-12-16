"""早报编排与数据摄取（W2–W3 · D12 / D13 / D16 / D19）。

- 版面、条目数、排序、学习计划挑选全由代码确定性计算；
- 外部原文只进 quarantine_item（无工具 LLM），邮件截止日只写入 reminders 候选池，绝不进 facts；
- LLM 仅用于：① 前 5 篇重点论文的一句话亮点；② 前 5 条动态的中文标题与概述；③ 今日学习计划的简短串联文字。
"""
import logging
from datetime import datetime, timedelta

from ...llm import parse_json
from ..memory.dream import format_dream_proposal, get_pending_dream
from ..profile import parse_proactive_prefs
from ..reminders import blocks_deadline
from .planner import select_daily_plan
from .quarantine import quarantine_item
from .rank import rank_news, rank_papers_async
from .sources import load_sources_config
from .sources.arxiv import fetch_arxiv
from .sources.builders import fetch_builders
from .sources.calendar import compute_free_blocks, fetch_calendars
from .sources.mail import fetch_unread_mails
from .sources.rss import fetch_rss_feeds

log = logging.getLogger("myagent.daily.brief")
_PLATFORM_LABELS = {"x": "X", "podcast": "播客", "blog": "博客", "rss": "安全RSS"}


def _platform_label(item: dict) -> str:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    return str(extra.get("platform") or _PLATFORM_LABELS.get(item.get("source"), item.get("source", "资讯")))


MAIL_WINDOW_HOURS = 24      # 早报只提过去 24 小时内收到的邮件（每天一封早报，正好接上）


def _parse_due_ts(due_str: str | None, now: datetime) -> float | None:
    """邮件里明确写了截止时间才算截止日；没写或解析不了返回 None。
    以前没写就按“现在 + 24 小时”编一个，结果每封要处理的旧邮件都变成“明天截止”，天天进紧急提醒。"""
    if due_str:
        s = due_str.strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s[:len(fmt) + 2], fmt)
                if fmt == "%Y-%m-%d":
                    dt = dt.replace(hour=18, minute=0)
                return dt.replace(tzinfo=now.tzinfo).timestamp()
            except ValueError:
                continue
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now.tzinfo)
            return dt.timestamp()
        except ValueError:
            pass
    return None


def ignore_undated_mail_reminders(store, now_dt: datetime) -> int:
    """清掉旧版本按“现在 + 24 小时”编出来的邮件截止日（分读结果里其实没有 due_date）。幂等。"""
    n = 0
    for r in store.list_reminders(status="open"):
        origin = str(r.get("origin") or "")
        if not origin.startswith("mail:") or not origin[5:].isdigit():
            continue
        item = store.get_item(int(origin[5:]))
        q = (item or {}).get("quarantined_json") or {}
        # 分读器偶尔给出解析不了的 due_date（实测有 "1"）：和入库时同一个判断，解析不了就不算截止日
        if not isinstance(q, dict) or _parse_due_ts(q.get("due_date"), now_dt) is None:
            store.update_reminder_status(r["id"], "ignored")
            n += 1
    return n


def mail_to_brief(store, mail_items: list[dict], since: float) -> list[dict]:
    """早报里的邮件：过去 24 小时收到、而且以前的早报没提过的。提过就记下，之后不再重复。"""
    out = []
    for m in mail_items:
        published = float(m.get("published") or 0)
        key = f"mail_briefed:{m['id']}"
        if (published and published < since) or store.kv_get(key):
            continue
        store.kv_set(key, True)
        out.append(m)
    return out


async def ingest_daily_sources(store, quarantine_llm, clock, *, raw_items: list[dict]) -> list[dict]:
    """按 (source, ext_id) 去重入库，并让未分读的外部条目过隔离分读器；邮件截止日只进 reminders。"""
    now_dt = clock.now()
    ingested: list[dict] = []
    for raw in raw_items:
        source = str(raw["source"])
        ext_id = str(raw["ext_id"])
        item_id = store.upsert_item(
            source=source,
            ext_id=ext_id,
            url=str(raw.get("url") or ""),
            title=str(raw.get("title") or ext_id),
            published=float(raw.get("published") or clock.time()),
            fetched_at=clock.time(),
        )
        stored = store.get_item(item_id)
        if stored["quarantined_json"] is None:
            q = await quarantine_item(
                quarantine_llm,
                source=source,
                title=stored["title"],
                raw_body=str(raw.get("body") or stored["title"]),
            )
            store.upsert_item(
                source=source,
                ext_id=ext_id,
                url=stored["url"],
                title=stored["title"],
                published=stored["published"],
                quarantined_json=q,
                fetched_at=clock.time(),
            )
            stored = store.get_item(item_id)
            promo = blocks_deadline(stored["title"], q.get("category") or "")      # 推销 / 钓鱼（D62）
            due_ts = _parse_due_ts(q.get("due_date"), now_dt) if source == "mail" else None
            if due_ts is not None and due_ts > now_dt.timestamp() and not promo:   # 已经过了的截止日也不进
                reminder_text = q.get("summary") or stored["title"]
                store.add_reminder(
                    id=f"mail:{item_id}",
                    text=reminder_text[:220],
                    due_at=due_ts,
                    origin=f"mail:{item_id}",
                )
        if raw.get("extra"):
            stored["extra"] = raw["extra"]
        ingested.append(stored)
    return ingested


async def _write_paper_highlights(
    llm,
    top_papers: list[dict],
    *,
    proactive_prefs: dict[str, list[str]] | None = None,
) -> list[str]:
    """只为前 5 篇论文生成一句话中文亮点；失败时回退到隔离摘要。"""
    if not top_papers:
        return []
    fallbacks = [
        ((p.get("quarantined_json") or {}).get("summary") or p["title"])[:140]
        for p in top_papers
    ]
    lines = []
    for idx, p in enumerate(top_papers):
        q = p.get("quarantined_json") or {}
        summary = q.get("summary") or p["title"]
        lines.append(f"{idx}. 标题: {p['title']}\n   摘要: {summary}")
    prefs = proactive_prefs or {}
    topics = "、".join(prefs.get("focus_topics") or []) or "PII Extraction、Model Memorization、Eval、RSI"
    style_hint = f"风格要求：{'；'.join(prefs['brief_style'])}。" if prefs.get("brief_style") else ""
    prompt = (
        f"你是早报论文亮点生成器（聚焦 {topics} 方向）。{style_hint}"
        "请根据下面几篇论文的客观标题和摘要，为每篇写一句精炼的中文推荐亮点（不超过 60 字）。\n"
        '严格输出 JSON：{"highlights": ["第0篇亮点", "第1篇亮点", ...]}\n\n'
        + "\n".join(lines)
    )
    try:
        raw = await llm.complete([{"role": "user", "content": prompt}], json_mode=True)
        data = parse_json(raw)
        hl = data.get("highlights")
        if isinstance(hl, list) and hl:
            return [str(hl[i]) if i < len(hl) and str(hl[i]).strip() else fallbacks[i]
                    for i in range(len(top_papers))]
    except Exception as e:
        log.warning("paper highlight generation failed, using fallback: %r", e)
    return fallbacks


async def _write_news_digests(llm, top_news: list[dict]) -> list[dict]:
    """只基于隔离后的标题、作者/平台与摘要，为前 5 条动态生成中文“谁在哪说了什么 + 一小段中文概述”。"""
    if not top_news:
        return []
    fallbacks: list[dict] = []
    lines: list[str] = []
    for idx, n in enumerate(top_news):
        q = n.get("quarantined_json") or {}
        extra = n.get("extra") if isinstance(n.get("extra"), dict) else {}
        plat = _platform_label(n)
        who = str(extra.get("author") or extra.get("feed") or "").strip()
        summary = str(q.get("summary") or n["title"]).strip()
        fb_head = f"{who} 在 {plat} 分享：{n['title'][:60]}" if who else f"[{plat}] {n['title'][:70]}"
        fallbacks.append({"headline": fb_head, "overview": summary[:160]})
        lines.append(
            f"{idx}. 平台: {plat} | 作者/来源: {who or '未知'}\n"
            f"   原标题: {n['title'][:140]}\n"
            f"   隔离摘要: {summary[:220]}"
        )
    prompt = (
        "你是早报 Builder 与安全动态中文整理助手。请只根据下面经过隔离的条目信息，把每条整理成通俗易懂的中文：\n"
        "- headline：一句话标明「谁在哪个平台说了什么或做了什么」（不超过 45 字，人名与关键技术名词可保留英文）\n"
        "- overview：一小段中文概述（2–3 句，约 60–120 字，讲清楚核心观点、发布内容或结论）\n"
        '严格输出 JSON：{"digests": [{"headline": "...", "overview": "..."}]}\n\n'
        + "\n".join(lines)
    )
    try:
        raw = await llm.complete([{"role": "user", "content": prompt}], json_mode=True)
        data = parse_json(raw)
        dg = data.get("digests")
        if isinstance(dg, list) and dg:
            out: list[dict] = []
            for i in range(len(top_news)):
                item = dg[i] if i < len(dg) and isinstance(dg[i], dict) else {}
                head = str(item.get("headline") or "").strip() or fallbacks[i]["headline"]
                over = str(item.get("overview") or "").strip() or fallbacks[i]["overview"]
                out.append({"headline": head, "overview": over})
            return out
    except Exception as e:
        log.warning("news digest generation failed, using fallback: %r", e)
    return fallbacks


async def _write_plan_prose(llm, plan_items: list[dict], cal_info: dict) -> str:
    """把代码挑出的 1–3 件今日学习计划润色成一句简短导语；失败时返回空字符串由列表兜底。"""
    if not plan_items:
        return "今天暂无特定待办，可按当前重心自由推进。"
    items_desc = "\n".join(f"- [{p['kind']}] {p['title']}（{p['detail']}）" for p in plan_items)
    free_h = cal_info.get("free_hours", "未知")
    prompt = (
        "你是个人学习助理，正在写早报末尾的「今日学习计划」导语（仅 1-2 句温和具体的中文建议，不要增删任务）。\n"
        f"今日可用空闲时间约 {free_h} 小时，系统选定的任务如下：\n{items_desc}"
    )
    try:
        text = (await llm.complete([{"role": "user", "content": prompt}])).strip()
        if text and not text.startswith("{"):
            return text
    except Exception as e:
        log.warning("plan prose generation failed, using fallback: %r", e)
    return ""


SLOT_LABELS = {"new": "新", "explore": "探索"}


def paper_tag(p: dict) -> str:
    """顶会论文的前缀：[NeurIPS 2025 · 新]；arXiv 论文没有前缀。"""
    extra = p.get("extra") or {}
    if p.get("source") != "venue" or not extra.get("venue"):
        return ""
    parts = [f"{extra['venue']} {extra.get('year', '')}".strip()]
    if extra.get("track") == "datasets_benchmarks":
        parts[0] += " D&B"
    if SLOT_LABELS.get(extra.get("slot")):
        parts.append(SLOT_LABELS[extra["slot"]])
    return "[" + " · ".join(parts) + "] "


def _build_feishu_card(
    today_str: str,
    md_sections: list[str],
    top_papers: list[dict],
    top_news: list[dict],
    news_digests: list[dict] | None = None,
    dream_proposal: dict | None = None,
) -> dict:
    elements: list[dict] = [{"tag": "markdown", "content": "\n\n".join(md_sections)}]
    if top_papers:
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": f"**论文快速反馈（{len(top_papers)} 篇）**"})
        for i, p in enumerate(top_papers, 1):
            elements.append({"tag": "markdown", "content": f"{i}. {paper_tag(p)}**{p['title']}**"})
            elements.append({
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "不感兴趣"},
                        "type": "default",
                        "value": {"kind": "brief_feedback", "item_id": p["id"], "action": "not_interested"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "加入待读"},
                        "type": "primary",
                        "value": {"kind": "brief_feedback", "item_id": p["id"], "action": "to_read"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "深读"},
                        "type": "default",
                        "value": {"kind": "brief_feedback", "item_id": p["id"], "action": "deep_read"},
                    },
                ],
            })
    if top_news:
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "**资讯来源反馈（Top-5）**"})
        for idx, n in enumerate(top_news[:5]):
            plat = _platform_label(n)
            label = (news_digests[idx]["headline"] if news_digests and idx < len(news_digests) else n["title"])[:80]
            elements.append({"tag": "markdown", "content": f"- [{plat}] {label}"})
            elements.append({
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "有用"},
                        "type": "primary",
                        "value": {"kind": "brief_feedback", "item_id": n["id"], "action": "useful"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "无用"},
                        "type": "default",
                        "value": {"kind": "brief_feedback", "item_id": n["id"], "action": "useless"},
                    },
                ],
            })
    if dream_proposal:
        pid = dream_proposal["id"]
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": format_dream_proposal(dream_proposal, compact=True)})
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "采纳画像更新"},
                    "type": "primary",
                    "value": {"kind": "dream_proposal", "proposal_id": pid, "action": "accept"},
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "暂不更新"},
                    "type": "default",
                    "value": {"kind": "dream_proposal", "proposal_id": pid, "action": "discard"},
                },
            ],
        })
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"AI Security 早报 · {today_str}"}, "template": "blue"},
        "elements": elements,
    }


async def compose_morning_brief(
    store,
    llm,
    clock,
    *,
    papers: list[dict],
    news: list[dict],
    mail_items: list[dict],
    cal_info: dict,
    plan_items: list[dict],
    venues_enabled: bool = False,
    goal_alerts: list[str] = (),
    goal_digests: list[str] = (),
) -> dict:
    """代码固定拼版面：重点论文（顶会池每天 3 篇 / arXiv 最多 5 篇，配亮点与按钮）+ 最多 5 条中文动态概述 + 今日学习计划。"""
    today_str = clock.now().strftime("%Y-%m-%d")
    top_papers = papers[:5]
    top_news = news[:5]
    pref_block = store.block("proactive_prefs")
    prefs = parse_proactive_prefs(pref_block["value"] if pref_block else "")

    highlights = await _write_paper_highlights(llm, top_papers, proactive_prefs=prefs)
    news_digests = await _write_news_digests(llm, top_news)
    plan_prose = await _write_plan_prose(llm, plan_items, cal_info)

    sections: list[str] = [f"### 🌅 AI Security 早报 · {today_str}"]
    # D73 ⑧：没抢到第 3 条配额的目标告警置顶（文本由代码按隔离分读器的结构化结果拼好）
    if goal_alerts:
        sections.append("**⚠️ 目标告警**\n\n" + "\n\n".join(goal_alerts))

    # 1. 日程与邮件待办
    sched_lines = ["**📅 今日日程与待办**"]
    events = cal_info.get("events") or []
    if events:
        for ev in events:
            t_range = "全天" if ev.get("all_day") else f"{ev['start'][11:16]}–{ev['end'][11:16]}"
            sched_lines.append(f"- `{t_range}` {ev['title']}")
    else:
        sched_lines.append("- 今日暂无日历日程。")
    sched_lines.append(
        f"- 可用学习空闲：约 {cal_info.get('free_hours', 14.0)}h（最长连续 {cal_info.get('max_block_hours', 14.0)}h）"
    )
    for m in mail_items:
        q = m.get("quarantined_json") or {}
        if q.get("action_needed") or q.get("due_date"):
            due = f"（截止 {q['due_date']}）" if q.get("due_date") else ""
            sched_lines.append(f"- [邮件待办] {m['title']}{due}：{q.get('summary', '')}")
    sections.append("\n".join(sched_lines))

    # 2. 论文亮点：顶会论文池（D63，默认）或 arXiv（显式开启时）
    venue_mode = any(p.get("source") == "venue" for p in top_papers) or venues_enabled
    paper_lines = [f"**🏛️ 顶会论文（{len(top_papers)} 篇）**" if venue_mode else "**🛡️ arXiv 重点论文（Top-5）**"]
    if top_papers:
        for i, (p, hl) in enumerate(zip(top_papers, highlights), 1):
            link = p.get("url") or ""
            title_md = f"[{p['title']}]({link})" if link else p["title"]
            score = "" if (p.get("extra") or {}).get("slot") == "explore" else f"（总分 {p.get('total_score', 0):.1f}）"
            paper_lines.append(f"{i}. {paper_tag(p)}{title_md}{score}\n   亮点：{hl}")
    elif venue_mode:
        paper_lines.append("- 今天没有可推的顶会论文（论文池第一次建立要几分钟到半小时，可以用 /papers 查看进度）。")
    else:
        paper_lines.append("- 今日暂无命中聚焦方向（PII Extraction / Model Memorization / Eval / RSI）的新论文。")
    sections.append("\n".join(paper_lines))

    # D73 ⑨：科研目标的周报（周日夜里那一轮，周一早报带上）
    sections.extend(goal_digests)

    # 3. Builder 与安全动态（Top-5 中文概述）
    news_lines = ["**📡 Builder 与安全动态（Top-5）**"]
    if top_news:
        for i, (n, dg) in enumerate(zip(top_news, news_digests), 1):
            plat = _platform_label(n)
            link = n.get("url") or ""
            head_md = f"[{dg['headline']}]({link})" if link else dg["headline"]
            news_lines.append(f"{i}. **{head_md}**（{plat}）\n   概述：{dg['overview']}")
    else:
        news_lines.append("- 今日暂无新增动态。")
    sections.append("\n".join(news_lines))

    # 4. 今日学习计划
    plan_lines = [f"**🎯 今日学习计划（{len(plan_items)} 项）**"]
    if plan_prose:
        plan_lines.append(plan_prose)
    for idx, item in enumerate(plan_items, 1):
        plan_lines.append(f"{idx}. {item['title']} — {item['detail']}")
    sections.append("\n".join(plan_lines))

    # 5. 预算提醒（D39，代码算；每月 1 号附上月总额）
    try:
        from ..life.ledger import brief_lines
        money = brief_lines(store, clock)
    except Exception as e:   # 记账出问题不能拖垮早报
        log.warning("ledger brief lines failed: %r", e)
        money = []
    if money:
        sections.append("**💰 记账提醒**\n" + "\n".join(money))

    # 出行提醒（D38）：今天 / 明天出发的行程
    try:
        from ..life.trips import brief_lines as trip_lines
        trips = trip_lines(store, clock)
    except Exception as e:
        log.warning("trip brief lines failed: %r", e)
        trips = []
    if trips:
        sections.append("**🧳 出行**\n" + "\n".join(trips))

    # 6. 搭便车展示夜间 /dream 画像提议（不占额外主动消息配额）
    pending_dream = get_pending_dream(store)
    if pending_dream:
        sections.append(format_dream_proposal(pending_dream, compact=True))

    md_text = "\n\n".join(sections)
    card = _build_feishu_card(today_str, sections, top_papers, top_news, news_digests, dream_proposal=pending_dream)
    recorded_items = [
        {
            "id": p["id"],
            "source": p.get("source") or "arxiv",
            "title": p["title"],
            "venue": (p.get("extra") or {}).get("venue"),
            "slot": (p.get("extra") or {}).get("slot"),
            "keyword_score": p.get("keyword_score", 0.0),
            "lexical_score": p.get("lexical_score", 0.0),
            "pref_score": p.get("pref_score", 0.0),
            "vector_score": p.get("vector_score", 0.0),
            "total_score": p.get("total_score", 0.0),
        }
        for p in top_papers
    ] + [
        {"id": n["id"], "source": n["source"], "title": n["title"], "total_score": n.get("total_score", 0.0)}
        for n in top_news
    ]
    return {
        "date": today_str,
        "text": md_text,
        "card": card,
        "items": recorded_items,
        "plan": plan_items,
    }


async def build_morning_brief(
    cfg,
    store,
    llm,
    quarantine_llm,
    clock,
    *,
    raw_items: list[dict] | None = None,
    cal_info: dict | None = None,
    embedder=None,
    goal_alerts: list[str] = (),
    goal_digests: list[str] = (),
) -> dict:
    """端到端构建当日早报（支持注入离线 raw_items 与 cal_info）。"""
    src_cfg = load_sources_config(cfg.home, getattr(cfg, "modules", None))
    today = clock.now().date()
    mail_since = clock.time() - MAIL_WINDOW_HOURS * 3600

    if raw_items is None:
        collected_papers: list[dict] = []
        collected_news: list[dict] = []
        collected_mail: list[dict] = []
        if src_cfg["arxiv_enabled"]:      # D63：默认关闭，论文改从顶会论文池选
            try:
                collected_papers.extend(await fetch_arxiv(src_cfg["keywords"],
                                                          max_results=src_cfg["arxiv_max_results"]))
            except Exception as e:
                log.warning("arxiv fetch failed: %r", e)
        for coro in (
            fetch_builders(src_cfg["builders_enabled"]),
            fetch_rss_feeds(src_cfg["rss_feeds"]),
        ):
            try:
                collected_news.extend(await coro)
            except Exception as e:
                log.warning("news source fetch failed: %r", e)
        if cfg.mail_imap_host and cfg.mail_user and cfg.mail_pass:
            try:
                collected_mail.extend(await fetch_unread_mails(cfg.mail_imap_host, cfg.mail_user, cfg.mail_pass,
                                                               since=mail_since))
            except Exception as e:
                log.warning("mail fetch failed: %r", e)
        # 资讯源较多时只取最新 20 条进隔离分读器，避免消耗过多串行调用
        collected_news.sort(key=lambda x: float(x.get("published") or 0.0), reverse=True)
        raw_items = collected_papers + collected_news[:20] + collected_mail

    if cal_info is None:
        if cfg.cal_ics_urls:
            try:
                cal_info = await fetch_calendars(cfg.cal_ics_urls, today, tz=clock.now().tzinfo)
            except Exception as e:
                log.warning("calendar fetch failed: %r", e)
                cal_info = compute_free_blocks([], today, tz=clock.now().tzinfo)
        else:
            cal_info = compute_free_blocks([], today, tz=clock.now().tzinfo)

    ingested = await ingest_daily_sources(store, quarantine_llm, clock, raw_items=raw_items)
    papers_raw = [it for it in ingested if it["source"] == "arxiv"]
    news_raw = [it for it in ingested if it["source"] in ("x", "podcast", "blog", "rss")]
    ignore_undated_mail_reminders(store, clock.now())
    mail_items = mail_to_brief(store, [it for it in ingested if it["source"] == "mail"], mail_since)

    papers = await _venue_papers(store, quarantine_llm, clock, src_cfg, embedder) if src_cfg["venues_enabled"] else []
    if not papers and papers_raw:      # 论文池还没建好 / 没开时，才用 arXiv（只有显式开启或注入时才有）
        papers = await rank_papers_async(
            papers_raw, store=store, embedder=embedder, security_keywords=src_cfg["keywords"]
        )
    news = rank_news(news_raw, store=store)
    plan_items = select_daily_plan(store, clock, free_info=cal_info)
    return await compose_morning_brief(
        store, llm, clock,
        papers=papers, news=news, mail_items=mail_items, cal_info=cal_info, plan_items=plan_items,
        venues_enabled=src_cfg["venues_enabled"] and not papers_raw, goal_alerts=goal_alerts, goal_digests=goal_digests,
    )


async def _venue_papers(store, quarantine_llm, clock, src_cfg, embedder) -> list[dict]:
    """D63：从顶会论文池选今天的几篇，只让这几篇进 items、过隔离分读器。出错只记日志，早报照常出。"""
    from .venue_pool import VenuePool
    try:
        pool = VenuePool(store, clock)
        picks = await pool.select_today(
            keywords=src_cfg["keywords"], embedder=embedder, per_day=src_cfg["venues_per_day"],
            new_slots=src_cfg["venues_new_slots"], explore_every=src_cfg["venues_explore_every"],
            mode=src_cfg["venues_rank_mode"])
        if not picks:
            return []
        ingested = await ingest_daily_sources(store, quarantine_llm, clock, raw_items=picks)
    except Exception as e:
        log.warning("venue paper selection failed: %r", e)
        return []
    out = []
    for raw, it in zip(picks, ingested):
        pool.mark_item(raw["ext_id"], it["id"])
        out.append({**it, **raw["scores"], "extra": raw["extra"]})
    return out
