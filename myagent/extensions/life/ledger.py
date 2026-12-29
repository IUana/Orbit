"""记账（D39）：手动记录 + 代码规则分类 + 月度汇总 + 预算提醒。

记账的价值在于分类一致、预算提醒准时，这两件事用代码做比模型稳：
- `/记账 35 午饭` 走确定性解析；自然语言（“午饭 35”）由主 agent 调 ledger_add，参数同样由代码校验和分类。
- 分类按 PA_HOME/ledger_rules.toml 的关键词规则，最长关键词优先，未命中归“其他”。
- 备注过 write_filter（拦卡号、证件号这类高敏信息）；账目不是记忆，不进 facts 抽取（不变量 11）。
- 系统没有支付能力（不变量 12）：这里只记用户自己告诉它的花销。
"""
import logging
import re
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

from ...tools import ToolError, params
from ...personal.actions import Action, empty, sub
from ...personal.cards import button, card
from ...personal.memory.write_filter import describe_reason
from ...personal.settings import atomic_write

log = logging.getLogger("myagent.ledger")

OTHER = "其他"
DEFAULT_RULES: dict[str, list[str]] = {
    "餐饮": ["早饭", "早餐", "午饭", "午餐", "晚饭", "晚餐", "夜宵", "外卖", "食堂", "咖啡", "奶茶", "饮料", "水果", "零食", "聚餐", "饭"],
    "交通": ["地铁", "公交", "打车", "滴滴", "出租", "高铁", "火车", "机票", "飞机", "加油", "停车", "共享单车", "车票"],
    "住宿": ["酒店", "住宿", "民宿", "房租", "租金"],
    "学习": ["书", "课程", "教材", "打印", "论文", "会议注册", "订阅", "文具"],
    "购物": ["衣服", "鞋", "超市", "淘宝", "京东", "网购", "日用"],
    "通讯": ["话费", "流量", "宽带", "会员"],
    "医疗": ["药", "医院", "挂号", "体检"],
    "娱乐": ["电影", "游戏", "演唱会", "门票", "旅游"],
}
CURRENCIES = {"$": "USD", "美元": "USD", "usd": "USD", "€": "EUR", "欧元": "EUR", "eur": "EUR",
              "日元": "JPY", "jpy": "JPY", "港币": "HKD", "hkd": "HKD", "¥": "CNY", "￥": "CNY", "元": "CNY",
              "块": "CNY", "rmb": "CNY", "cny": "CNY"}
MAX_AMOUNT = 1_000_000
# 账本只记支出。负数可能是写错、退款或收入，猜哪一种都可能记错，所以既不替用户改成正数也不记，回去问
# （12-12 防呆测试 b03 / c01：`/记账 -50` 被正则当成 50，自然语言的 -30 被模型自己改成 30，都没问一句）
NEGATIVE_HINT = "金额不能是负数：账本只记支出。记错的那笔可以撤销；退款 / 收入目前不记账。"
_NEG_RE = re.compile(r"(?:^|(?<=[\s:：，,、（(]))(?:[-－−]|负)\s*(\d+(?:\.\d{1,2})?)")
BUDGET_ALERT = 0.8

_DATE_WORDS = {"今天": 0, "昨天": 1, "前天": 2}
_DATE_RE = re.compile(r"(?<!\d)(?:(\d{4})-)?(\d{1,2})[-/月](\d{1,2})日?(?!\d)")
_AMOUNT_RE = re.compile(r"([$€¥￥])?\s*(\d+(?:\.\d{1,2})?)\s*(美元|欧元|日元|港币|usd|eur|jpy|hkd|rmb|cny|元|块)?",
                        re.IGNORECASE)


def load_rules(path: Path | None) -> dict[str, list[str]]:
    """[categories] 下 "餐饮" = ["午饭", ...]（TOML 的中文键要加引号）。文件不存在或写错时用内置规则，不让记账因为配置坏掉。"""
    if not path or not Path(path).is_file():
        return DEFAULT_RULES
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        log.warning("ledger_rules.toml 解析失败，改用内置规则：%s", e)
        return DEFAULT_RULES
    cats = data.get("categories")
    if not isinstance(cats, dict):
        return DEFAULT_RULES
    rules = {str(k): [str(w) for w in v if str(w).strip()] for k, v in cats.items() if isinstance(v, list)}
    return rules or DEFAULT_RULES


def dump_rules(rules: dict[str, list[str]]) -> str:
    """规则 → ledger_rules.toml 文本。中文键必须加引号（D39 踩过的坑），这里统一用 JSON 字符串写，TOML 兼容。"""
    import json
    lines = ["# 记账分类规则：备注里出现关键词就归到这一类，多个类别都命中时取最长的关键词", "[categories]"]
    for cat, words in rules.items():
        lines.append(f"{json.dumps(cat, ensure_ascii=False)} = [" + ", ".join(json.dumps(w, ensure_ascii=False)
                                                                      for w in words) + "]")
    text = "\n".join(lines) + "\n"
    tomllib.loads(text)          # 写之前自检：写坏了 load_rules 会静默回退内置规则，用户会以为改了没生效
    return text


def add_rule(rules: dict[str, list[str]], category: str, keyword: str) -> dict[str, list[str]]:
    """把关键词归到 category：从别的类别里挪走（同一个词只能属于一类），类别不存在就新建。"""
    out = {c: [w for w in ws if w.lower() != keyword.lower()] for c, ws in rules.items()}
    out.setdefault(category, []).append(keyword)
    return {c: ws for c, ws in out.items() if ws}


def classify(note: str, rules: dict[str, list[str]]) -> str:
    best, best_len = OTHER, 0
    low = note.lower()
    for cat, words in rules.items():
        for w in words:
            if w.lower() in low and len(w) > best_len:
                best, best_len = cat, len(w)
    return best


def parse_when(text: str, now: datetime) -> tuple[datetime | None, str]:
    """从文本里取出日期（今天 / 昨天 / 前天 / 12-05 / 12月5日 / 2026-12-05），返回 (时间, 去掉日期后的文本)。"""
    for word, back in _DATE_WORDS.items():
        if word in text:
            day = now - timedelta(days=back)
            return (now if back == 0 else day.replace(hour=12, minute=0, second=0, microsecond=0)), text.replace(word, " ", 1)
    m = _DATE_RE.search(text)
    if m:
        year = int(m.group(1)) if m.group(1) else now.year
        try:
            day = now.replace(year=year, month=int(m.group(2)), day=int(m.group(3)), hour=12, minute=0, second=0,
                              microsecond=0)
        except ValueError:
            raise ValueError(f"日期不对：{m.group(0)}")
        if not m.group(1) and day.date() > now.date():   # “12-30” 在 1 月说，指的是去年
            day = day.replace(year=year - 1)
        return day, text[:m.start()] + " " + text[m.end():]
    return None, text


def negative_amounts(text: str) -> list[float]:
    """文本里带负号的金额（-30、－30、负 30）。日期里的连字符（12-05）前面是数字，不算。"""
    return [float(m.group(1)) for m in _NEG_RE.finditer(text or "")]


def is_entry(text: str) -> bool:
    """只是在记一笔账：“记账 20 中饭”“记账 11.5 中饭，18.2 晚饭”。带着问题或别的事的不算，那些可能用得上记忆（D88）。"""
    t = (text or "").strip()
    return bool(len(t) <= 60 and re.match(r"记一?笔?[账帐]", t) and _AMOUNT_RE.search(t)
                and not re.search(r"[?？\n]|哪|什么|多少|几|吗|怎么|提醒|以后|规则|归", t))


def parse_entry(text: str, now: datetime) -> dict:
    """`/记账` 后面的文本 → {amount, currency, note, when}。金额必须恰好一个，解析不了就报错让用户改写。"""
    when, rest = parse_when(text, now)
    if negative_amounts(rest):
        raise ValueError(NEGATIVE_HINT)
    amounts = [m for m in _AMOUNT_RE.finditer(rest) if m.group(2)]
    if not amounts:
        raise ValueError("没找到金额。用法：/记账 35 午饭（可加 昨天 / 12-05）")
    if len(amounts) > 1:
        raise ValueError("一次只记一笔：文本里出现了多个数字，请分开记，或把备注里的数字换成文字。")
    m = amounts[0]
    currency = CURRENCIES.get((m.group(1) or m.group(3) or "").lower(), "CNY")
    note = (rest[:m.start()] + " " + rest[m.end():]).strip()
    return {"amount": float(m.group(2)), "currency": currency, "note": " ".join(note.split()), "when": when or now}


def add_entry(store, clock, *, amount: float, note: str, rules: dict, currency: str = "CNY",
              when: datetime | None = None, space: str = "life", trip_id: str | None = None,
              trip_for=None) -> dict:
    """trip_for(ts) -> trip_id | None：消费日期落在某次行程里，就关联这次行程（D38）。分类固定是生活（D79）。"""
    if amount < 0:
        raise ValueError(NEGATIVE_HINT)
    if not 0 < amount <= MAX_AMOUNT:
        raise ValueError(f"金额要在 0–{MAX_AMOUNT} 之间")
    note = (note or "").strip()[:80]
    blocked = store.check_write(note) if note else ""
    if blocked:
        # 不记录、不回显原文：备注里像是卡号 / 证件号 / 密钥
        store.log_blocked("BLOCKED", note, blocked, actor="ledger")
        raise ValueError(f"备注被安全策略拦截（{describe_reason(blocked)}），这笔没有记。去掉敏感信息后重记。")
    category = classify(note, rules)
    ts = (when or clock.now()).timestamp()
    if trip_id is None and trip_for is not None:
        trip_id = trip_for(ts)
    with store.db:
        cur = store.db.execute(
            "INSERT INTO ledger(ts, amount, currency, category, note, space, trip_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ts, round(float(amount), 2), currency, category, note, space, trip_id, clock.time()))
    return dict(store.db.execute("SELECT * FROM ledger WHERE id = ?", (cur.lastrowid,)).fetchone())


def undo_last(store) -> dict | None:
    """撤销最近录入的一笔（按录入顺序，不按消费日期）。"""
    r = store.db.execute("SELECT * FROM ledger ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return None
    with store.db:
        store.db.execute("DELETE FROM ledger WHERE id = ?", (r["id"],))
    return dict(r)


def _month_range(month: str, tz) -> tuple[float, float]:
    start = datetime.strptime(month + "-01", "%Y-%m-%d").replace(tzinfo=tz)
    end = (start + timedelta(days=32)).replace(day=1)
    return start.timestamp(), end.timestamp()


def set_budget(store, category: str, cap: float, month: str = "*"):
    if cap <= 0:
        with store.db:
            store.db.execute("DELETE FROM budgets WHERE month = ? AND category = ?", (month, category))
        return
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO budgets(month, category, cap) VALUES (?, ?, ?)", (month, category, cap))


def budgets_for(store, month: str) -> dict[str, float]:
    """month 专属预算覆盖 '*'（每月默认）。"""
    out: dict[str, float] = {}
    for r in store.db.execute("SELECT * FROM budgets WHERE month IN ('*', ?) ORDER BY month = '*' DESC", (month,)):
        out[r["category"]] = r["cap"]
    return out


def month_summary(store, month: str, tz) -> dict:
    lo, hi = _month_range(month, tz)
    by_cur: dict[str, dict[str, float]] = {}
    count = 0
    for r in store.db.execute("SELECT currency, category, SUM(amount) AS s, COUNT(*) AS n FROM ledger"
                              " WHERE ts >= ? AND ts < ? GROUP BY currency, category", (lo, hi)):
        by_cur.setdefault(r["currency"], {})[r["category"]] = round(r["s"], 2)
        count += r["n"]
    cny = by_cur.get("CNY", {})
    budgets = []
    for cat, cap in budgets_for(store, month).items():
        spent = round(sum(cny.values()) if cat == "总" else cny.get(cat, 0.0), 2)
        budgets.append({"category": cat, "cap": cap, "spent": spent, "ratio": round(spent / cap, 3)})
    return {"month": month, "count": count, "by_currency": by_cur,
            "totals": {c: round(sum(v.values()), 2) for c, v in by_cur.items()}, "budgets": budgets}


def format_summary(s: dict) -> str:
    if not s["count"]:
        lines = [f"{s['month']} 还没有记账。"]
    else:
        lines = [f"{s['month']} 共 {s['count']} 笔：" + "，".join(f"{v:.2f} {c}" for c, v in s["totals"].items())]
        for cur, cats in s["by_currency"].items():
            for cat, v in sorted(cats.items(), key=lambda x: -x[1]):
                lines.append(f"- {cat} {v:.2f} {cur}")
    for b in s["budgets"]:
        flag = " ⚠️" if b["ratio"] >= BUDGET_ALERT else ""
        lines.append(f"- 预算 {b['category']}：{b['spent']:.2f} / {b['cap']:.0f}（{b['ratio'] * 100:.0f}%）{flag}")
    return "\n".join(lines)


def brief_lines(store, clock) -> list[str]:
    """早报里的一行提醒（确定性）：预算用到 80% 以上的类别；每月 1 号附上月总额。"""
    now = clock.now()
    month = now.strftime("%Y-%m")
    lines = [f"- {b['category']} 预算已用 {b['ratio'] * 100:.0f}%（{b['spent']:.0f} / {b['cap']:.0f} 元）"
             for b in month_summary(store, month, now.tzinfo)["budgets"] if b["ratio"] >= BUDGET_ALERT]
    if now.day == 1:
        prev = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        s = month_summary(store, prev, now.tzinfo)
        if s["count"]:
            lines.append(f"- 上月（{prev}）共 {s['count']} 笔，" + "，".join(f"{v:.0f} {c}" for c, v in s["totals"].items()))
    return lines


def format_entry(e: dict, tz) -> str:
    day = datetime.fromtimestamp(e["ts"], tz).strftime("%m-%d")
    trip = f"（关联行程 {e['trip_id']}）" if e.get("trip_id") else ""
    return f"#{e['id']} {day} {e['note'] or '（无备注）'} {e['amount']:.2f} {e['currency']} → {e['category']}{trip}"


def _budget_hint(store, clock, e: dict) -> str:
    if e["currency"] != "CNY":
        return ""
    now = clock.now()
    for b in month_summary(store, now.strftime("%Y-%m"), now.tzinfo)["budgets"]:
        if b["category"] in (e["category"], "总") and b["ratio"] >= BUDGET_ALERT:
            return f"\n⚠️ 本月「{b['category']}」预算已用 {b['ratio'] * 100:.0f}%（{b['spent']:.0f} / {b['cap']:.0f}）"
    return ""


def undo_entry(store, entry_id: int) -> dict | None:
    r = store.db.execute("SELECT * FROM ledger WHERE id = ?", (entry_id,)).fetchone()
    if not r:
        return None
    with store.db:
        store.db.execute("DELETE FROM ledger WHERE id = ?", (entry_id,))
    return dict(r)


def recent_entries(store, *, limit: int = 10, month: str = "", tz=None) -> list[dict]:
    sql, args = "SELECT * FROM ledger", []
    if month:
        lo, hi = _month_range(month, tz)
        sql += " WHERE ts >= ? AND ts < ?"
        args += [lo, hi]
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    return [dict(r) for r in store.db.execute(sql, args + [limit])]


USAGE = "用法：/记账 35 午饭 [昨天|12-05] · undo [#id] · 汇总 [YYYY-MM] · 列表 [条数] · 预算 [类别 金额] · 规则"


def _month_arg(month: str, clock) -> str:
    month = (month or "").strip() or clock.now().strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ToolError("月份格式是 YYYY-MM")
    return month


def _int(text: str, what: str) -> int:
    try:
        return int(text.lstrip("#"))
    except ValueError:
        raise ToolError(f"{what}要是整数")


def _budget_parse(rest: list[str]) -> dict:
    if not rest:
        return {}
    if len(rest) != 2:
        raise ToolError("用法：/记账 预算 <类别> <每月金额>（“总”表示总预算，金额 0 表示删除）")
    try:
        return {"category": rest[0], "amount": float(rest[1])}
    except ValueError:
        raise ToolError("预算金额要是数字")


def category_of(rules: dict[str, list[str]], keyword: str) -> str | None:
    """规则里明写着这个词归哪类；没写就是 None（classify 会按最长的词去猜，这里不要）。"""
    return next((c for c, ws in rules.items() if any(w.lower() == keyword.lower() for w in ws)), None)


def undo_rule(rules_path: Path, value: dict) -> dict:
    """“记住了”卡片上的“不用记”：放回原来的样子。之后又改过就不动。"""
    category, keyword, old = (str(value.get(k) or "") for k in ("category", "keyword", "old"))
    rules = load_rules(rules_path)
    if category_of(rules, keyword) != category:
        return {"text": f"「{keyword}」的规则之后又改过了，没有动。", "tell": True}
    left = {c: [w for w in ws if w.lower() != keyword.lower()] for c, ws in rules.items()}
    atomic_write(Path(rules_path), dump_rules(add_rule(rules, old, keyword) if old else {c: ws for c, ws in left.items() if ws}))
    return {"text": f"好，不记了：「{keyword}」" + (f"还归「{old}」。" if old else "不再单独归类。")}


def make_ledger_actions(store, clock, rules_path: Path | None, trip_for=None, said=None, turns=None, show_card=None):
    """记账的全部操作（D57）：斜杠命令 /记账 和模型工具共用。账目不是记忆：撤销是物理删除，所以要确认。
    said() -> 用户最近一句原话（raw）：模型调用 ledger_add 时拿来核对，用户写的是负数就不让模型悄悄改成正数。
    turns() -> 用户最近几句原话，核对归类规则；show_card(card, 文字版)：跟在回复后面的“记住了”卡片（D89）。"""
    def ledger_add(amount: float, note: str = "", date: str = "", currency: str = "CNY") -> str:
        now = clock.now()
        when = None
        if str(date).strip():
            try:
                when, _ = parse_when(date, now)
            except ValueError as e:
                raise ToolError(str(e))
            if when is None:
                raise ToolError("date 只认 今天 / 昨天 / 前天 / MM-DD / YYYY-MM-DD")
        try:
            e = add_entry(store, clock, amount=float(amount), note=note, currency=(currency or "CNY").upper(),
                          when=when, rules=load_rules(rules_path), trip_for=trip_for)
        except (TypeError, ValueError) as err:
            raise ToolError(str(err))
        return "已记账：" + format_entry(e, now.tzinfo) + _budget_hint(store, clock, e) + "（记错了可以撤销）"

    def add_guard(amount=None, **_):
        if said is None or amount is None:
            return
        try:
            value = abs(float(amount))
        except (TypeError, ValueError):
            return
        if any(abs(n - value) < 0.005 for n in negative_amounts(said())):
            raise ToolError(f"用户原话里这笔是负数（-{value:g}）。{NEGATIVE_HINT}不要替用户改成正数，"
                            "先问清楚是写错了、还是想撤销某笔或记退款。")

    def parse_add(arg: str) -> dict:
        try:
            p = parse_entry(arg, clock.now())
        except ValueError as err:
            raise ToolError(str(err))
        return {"amount": p["amount"], "note": p["note"], "currency": p["currency"],
                "date": p["when"].strftime("%Y-%m-%d") if p["when"] else ""}

    def ledger_summary(month: str = "") -> str:
        return format_summary(month_summary(store, _month_arg(month, clock), clock.now().tzinfo))

    def ledger_list(limit: int = 10, month: str = "") -> str:
        tz = clock.now().tzinfo
        limit = min(max(int(limit or 10), 1), 50)
        month = _month_arg(month, clock) if month else ""
        rows = recent_entries(store, limit=limit, month=month, tz=tz)
        if not rows:
            return f"{month or '目前'}还没有记账。"
        total = store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        head = f"{month} 最近 {len(rows)} 笔" if month else f"最近 {len(rows)} 笔（总共 {total} 笔）"
        return head + "：\n" + "\n".join("- " + format_entry(r, tz) for r in rows)

    def ledger_undo(entry_id: int = 0) -> str:
        tz = clock.now().tzinfo
        e = undo_entry(store, int(entry_id)) if entry_id else undo_last(store)
        if e is None:
            return f"没有编号为 #{entry_id} 的账目。" if entry_id else "没有可撤销的账目。"
        return f"已撤销：{format_entry(e, tz)}"

    def ledger_budget(category: str = "", amount: float | None = None) -> str:
        month = clock.now().strftime("%Y-%m")
        if not category:
            caps = budgets_for(store, month)
            return ("当前预算：" + "，".join(f"{c} {v:.0f}" for c, v in caps.items())) if caps else \
                "还没有预算。用法：/记账 预算 餐饮 1500（“总”表示总预算，金额 0 表示删除）"
        if amount is None:
            cap = budgets_for(store, month).get(category)
            return f"{category} 每月预算 {cap:.0f} 元" if cap else f"{category} 还没有预算。"
        set_budget(store, category, float(amount))
        return f"已设置每月预算：{category} {float(amount):.0f} 元" if float(amount) > 0 else f"已删除预算：{category}"

    def ledger_rules() -> str:
        rules = load_rules(rules_path)
        src = rules_path if rules_path and Path(rules_path).is_file() else "内置规则"
        return f"分类规则（{src}）：\n" + "\n".join(f"- {c}：{'、'.join(ws)}" for c, ws in rules.items())

    def _rule_args(category, keyword):
        category, keyword = str(category or "").strip(), str(keyword or "").strip()
        if not category or not keyword or len(category) > 20 or len(keyword) > 30 or "\n" in category + keyword:
            raise ToolError("category 和 keyword 都要填，类别 20 字以内、关键词 30 字以内。")
        return category, keyword

    def rule_guard(category="", keyword="", **_):
        """D89：直接记、不用审批，所以要核对是用户说的。类别可以是已有的（“奶茶算吃的”→ 餐饮），关键词必须是他说的词。"""
        category, keyword = _rule_args(category, keyword)
        lines = [t.lower() for t in turns()[-3:]] if turns else []
        if not any(keyword.lower() in t for t in lines):
            raise ToolError(f"用户最近没提到「{keyword}」：keyword 用他原话里的词，不要替他扩大范围。")
        if category not in load_rules(rules_path) and not any(category.lower() in t for t in lines):
            raise ToolError(f"没有「{category}」这一类，用户也没说要新建。先看 ledger_rules，或者问他归到哪类。")

    async def ledger_rule_add(category: str, keyword: str) -> str:
        # D70 ⑥：“奶茶归餐饮”这类话由对话改规则文件；改完下一笔就生效（load_rules 每次现读）
        if rules_path is None:
            raise ToolError("没有配置规则文件路径，改不了。")
        category, keyword = _rule_args(category, keyword)
        now = load_rules(rules_path)
        old = category_of(now, keyword)
        if old == category:
            return f"「{keyword}」本来就归「{category}」，没有改动。"
        atomic_write(Path(rules_path), dump_rules(add_rule(now, category, keyword)))
        text = f"备注里有「{keyword}」的归到「{category}」" + (f"（原来归「{old}」）" if old else "")
        if show_card:
            await show_card(card("记住了", f"**{text}**\n适用：记账", button("不用记", kind="ledger_rule", action="off", category=category, keyword=keyword,
                                                                       old=old or "")), f"记住了：{text}。")
        return f"已记下：{text}，下一笔就按这个分。"

    def describe_rule(args: dict) -> str:
        category, keyword = _rule_args(args.get("category"), args.get("keyword"))
        old = classify(keyword, load_rules(rules_path))
        moved = f"（原来归「{old}」）" if old not in (OTHER, category) else ""
        return f"记账规则：备注含「{keyword}」的归到「{category}」{moved}；会重写 ledger_rules.toml（旧文件留 .bak）"

    cmd = "/记账"
    return [
        Action("ledger_undo", "撤销一笔账（物理删除）。不给 entry_id 就撤销最近录入的一笔；编号见 ledger_list。", ledger_undo,
               params([], entry_id="integer"), cmd, sub("undo", "撤销", build=lambda r: {"entry_id": _int(r[0], "账目编号")} if r else {})),
        Action("ledger_summary", "某月的记账汇总：总笔数、各类别金额、预算使用情况。month 为 YYYY-MM，默认本月。",
               ledger_summary, params([], month="string"), cmd,
               lambda arg: empty(arg) if not arg.strip() else sub("汇总", "summary", build=lambda r: {"month": r[0] if r else ""})(arg),
               read_only=True),
        Action("ledger_list", "列出最近的账目明细（含编号，撤销时用）。month 可选 YYYY-MM。用户问“记了几笔、记了什么”用它。",
               ledger_list, params([], limit="integer", month="string"), cmd,
               sub("列表", "明细", "list", build=lambda r: {"limit": _int(r[0], "条数")} if r else {}), read_only=True),
        Action("ledger_budget", "查看或设置每月预算：不给 category 列出全部；给 category 和 amount 就设置（“总”是总预算，0 删除）。"
               "category 直接用用户说的类别名（餐饮、交通、购物……），不用先查分类规则。",
               ledger_budget, params([], category="string", amount="number"), cmd,
               sub("预算", "budget", build=_budget_parse), auto=True),
        Action("ledger_rules", "查看记账的分类规则。", ledger_rules, params([]), cmd, sub("规则", "rules"), read_only=True),
        Action("ledger_rule_add", "用户说“某样东西归某类”时用，直接记、用户能一键撤销，比如“奶茶归餐饮”：category=餐饮，keyword=奶茶。"
               "只改分类规则，不改已经记过的账。", ledger_rule_add, params(["category", "keyword"], category="string",
                                                                       keyword="string"), describe=describe_rule, auto=True, outside=True, tool_guard=rule_guard),
        Action("ledger_add", "记一笔用户自己说出的花销（只记录，不付款）。分类由系统规则决定，不要自己猜类别；"
               "用户没说金额时先问，不要编；用户写的是负数时也先问，不要自己改成正数。", ledger_add,
               params(["amount"], amount="number", note="string", date="string", currency="string"), cmd, parse_add,
               auto=True, tool_guard=add_guard),
    ], {cmd: USAGE}
