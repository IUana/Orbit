"""给用户看的那些话（D98）：开工前说清带什么进去，做完说清改了什么、测了什么。全由代码拼，不用模型的说法。"""
import json
import re

from ...personal import cards
from ...personal.clock import fmt_time
from .merge import Change

DIFF_ON_CARD, DIFF_IN_CHAT = 3500, 30_000
_TESTS = re.compile(r"(?i)\b(pytest|unittest|tox|nox|jest|vitest|mocha|ctest|rspec|phpunit)\b|\b(npm|pnpm|yarn|bun)\s+(run\s+)?test|\b(cargo|go|mvn|gradlew?|make|dotnet|node|manage\.py)\s+(--)?test\b")
_SUMMARY = re.compile(r"(?i)\b\d+ (passed|failed|passing|failing|errors?|tests?)\b|^(ok|FAILED)\b|test result:")
_EXIT = re.compile(r"\[exit code (-?\d+)\]\s*$")


def size(n: float) -> str:
    return f"{n:.0f} 字节" if n < 1024 else f"{n / 1024:.0f} KB" if n < 2**20 else f"{n / 2**20:.1f} MB"


def plain(text: str) -> str:
    """放进代码块里的外部文字：不许把代码块提前关掉，不然后面的内容会被当成排版、链接。"""
    return text.replace("```", "`\u200b`\u200b`")


def name(path: str) -> str:
    return "`" + path.replace("`", "'") + "`"


def listed(names, limit: int = 8) -> str:
    names = list(names)
    return "、".join(names[:limit]) + (f" 等 {len(names)} 个" if len(names) > limit else "")


def tokens(n: int) -> str:
    """接在中文后面用，数字前面自己带空格。"""
    return f" {n / 10_000:.0f} 万" if n >= 10_000 else "不到 1 万"


def ago(seconds: float) -> str:
    m = int(seconds // 60)
    return "不到 1 分钟" if m < 1 else f"{m} 分钟" if m < 60 else f"{m // 60} 小时 {m % 60} 分钟"


def words(text: str, limit: int) -> str:
    """编码子 agent 自己写的汇报：里面可能混着项目文件里的话，只当普通文字显示。网址隐去，也凑不成链接、@人和代码块。"""
    text = re.sub(r"(?i)(?:\b[a-z]+://|\bwww\.)[^\s，。；、）)\]>\"']+", "（网址略）", text).replace("](", "] (").replace("<", "＜")
    return plain(text.strip()[:limit] + ("……" if len(text.strip()) > limit else ""))


def quoted(text: str) -> str:
    return "\n".join(f"> {ln}" for ln in text.splitlines())


def doing(tool: str, args: dict) -> str:
    """正在做的这一步，给人看的一句。"""
    if tool == "shell":
        return f"正在跑命令 {' '.join(str(args.get('command')).split())[:60]}"
    if tool == "open_site":
        return f"等你决定要不要放行 {str(args.get('host'))[:60]}"
    if tool == "use_key":
        return f"等你决定能不能用 {str(args.get('name'))[:60]}"
    return f"正在{'改' if tool in ('write_file', 'edit_file') else '看'} {str(args.get('path') or '项目里的文件')[:60]}"


def left_out(left: dict[str, str]) -> str:
    """没带进去的文件，按原因归拢。"""
    why = {}
    for path, reason in left.items():
        why.setdefault(re.sub(r"^\d+ MB，", "", reason), []).append(path)
    return "；".join(f"{listed(paths)}（{reason}）" for reason, paths in why.items())


def opening(task: str, ws, picked, sites, keys, limit: int, cloud: bool = False) -> str:
    """开工前那张审批卡：在哪做、带什么进去、能连哪里、最多花多少。keys：这个项目以后都能用的密钥 {名字: 网站}。"""
    task, files = " ".join(task.split())[:80], f"{len(picked.files)} 个文件（{size(picked.size)}）"
    if cloud:
        lines = [f"在 E2B 的云端虚拟机里改一份副本，看过再合进原项目：{task}", f"项目：{ws}", f"把 {files}传到 E2B 的服务器上：那是别人的电脑，不能外传的项目不要这样做",
                 "按开着的时间扣你的 E2B 额度，没在跑的时候会暂停；合完、不要了就删"]
    else:
        lines = [f"在沙箱里改一份副本，看过再合进原项目：{task}", f"项目：{ws}", f"复制 {files}进去"]
    if picked.left:
        lines.append(f"不带：{left_out(picked.left)}")
    lines.append("能连的网站：软件包站和 GitHub，只能下载" + (f"，还有你放行过的 {listed(sorted(sites))}" if sites else ""))
    if keys and not cloud:
        lines.append(f"你同意过它用的密钥：{listed(f'{k}（只发给 {host}）' for k, host in keys.items())}")
    lines.append(f"在后台做，最多用{tokens(limit)}输入 token，到了停下来问你。里面跑命令不再逐条问；连别的网站、合回原项目时会再问。")
    return "\n".join(lines)


def again(job: dict, task: str, limit: int) -> str:
    """在还没合的结果上接着做。副本已经在沙箱里，不再复制。"""
    return (f"在编号 {job['id']} 的那份副本上接着做：{' '.join(task.split())[:80]}\n项目：{job['ws']}（没有动过）\n"
            f"已经用了{tokens(job['spent'])}输入 token，这次最多再用{tokens(limit)}，到了停下来问你。")


def test_runs(events: list[dict]) -> dict:
    """测试跑没跑、结果怎样：从命令的真实记录里取。{runs: [{command, code, last}], stale: 最后一次测试之后又改过文件, other: 跑过几条认不出是测试的命令}"""
    calls, runs, stale, other = {}, [], False, 0
    for e in events:
        m = e.get("message") or {}
        calls.update({c["id"]: c["function"] for c in m.get("tool_calls") or []})          # 边走边认：有的模型服务每轮的编号会重复
        if m.get("role") != "tool" or (fn := calls.get(m.get("tool_call_id"))) is None:
            continue
        try:
            args = json.loads(fn["arguments"] or "{}")
        except ValueError:
            continue
        text, command = str(m.get("content") or ""), str(args.get("command") or "")
        if fn["name"] in ("write_file", "edit_file") and not text.startswith("[ERROR]"):
            stale = bool(runs)
        elif fn["name"] == "shell" and not _TESTS.search(command):
            other += 1
        elif fn["name"] == "shell" and (end := _EXIT.search(text)):
            body = [ln.strip(" =") for ln in text[:end.start()].splitlines() if ln.strip(" =")]
            last = next((ln for ln in reversed(body) if _SUMMARY.search(ln)), body[-1] if body else "")
            runs, stale = [*runs, {"command": " ".join(command.split())[:120], "code": int(end[1]), "last": last[:160]}], False
    return {"runs": runs[-3:], "stale": stale, "other": other}


def tests_line(tests: dict) -> str:
    if not tests.get("runs"):
        return "**测试**：没有看到跑测试的命令" + (f"（跑过别的命令 {tests['other']} 条）" if tests.get("other") else "")
    rows = [f"- {name(r['command'])} → 退出码 {r['code']}" + (f"，{plain(r['last']).replace('`', chr(39))}" if r["last"] else "") for r in tests["runs"]]
    return "**测试**（取自命令的真实记录）\n" + "\n".join(rows) + ("\n- 最后一次测试之后又改过文件，改完没有再测" if tests["stale"] else "")


def tests_short(tests: dict) -> str:
    """给主模型看的：只有次数和退出码，不带命令的输出。"""
    if not (runs := tests.get("runs")):
        return "没有看到跑测试"
    return f"最后一次测试退出码 {runs[-1]['code']}{'（通过）' if runs[-1]['code'] == 0 else '（没通过）'}" + ("，之后又改过文件、没有再测" if tests["stale"] else "")


def summary(changes: list[Change], skipped: dict[str, str], events: list[dict]) -> dict:
    """存进账本的那份。"""
    files = []
    for c in changes:
        n = c.lines()
        files.append({"path": c.path, "kind": c.kind, "plus": n and n[0], "minus": n and n[1], "runs": c.runs})
    return {"files": files, "skipped": skipped, "tests": test_runs(events)}


def file_line(f: dict) -> str:
    return f"- {f['kind']} {name(f['path'])}" + (f" +{f['plus']} −{f['minus']}" if f["plus"] is not None else "（不是文本）")


def diffs(changes: list[Change], limit: int) -> tuple[str, int]:
    """几个文件的改动接在一起，放不下就停。返回 (文本, 剩几个没放)。"""
    out, used = [], 0
    for i, c in enumerate(changes):
        text = c.diff()
        body = f"{c.kind} {c.path}（不是文本，{size(len(c.new or b''))}）" if text is None else text or f"{c.path}（只改了换行）"
        if out and used + len(body) > limit:
            return "\n\n".join(out), len(changes) - i
        out.append(body if len(body) <= limit else body[:limit] + "\n……后面还有")
        used += len(body)
    return "\n\n".join(out), 0


def about(job: dict) -> str:
    """编号、项目、任务。"""
    return f"{job['id']} · {job['ws'].name}{' · 云端' if job['cloud'] else ''} · {' '.join(job['task'].split())[:60]}"


def number(job: dict) -> str:
    return f"编号 {job['id']}{'，云端' if job['cloud'] else ''}"


def result_card(job: dict, changes: list[Change], days: int) -> tuple[dict, str]:
    """做完以后的那张卡。原项目这时还没有动。"""
    r = job["result"]
    files = r["files"]
    total = f"（+{sum(f['plus'] or 0 for f in files)} −{sum(f['minus'] or 0 for f in files)}）"
    parts = [f"**任务**：{' '.join(job['task'].split())[:200]}\n**项目**：{name(str(job['ws']))}，还没有动过",
             f"**改了 {len(files)} 个文件**{total}\n" + "\n".join(file_line(f) for f in files[:15]) + (f"\n- ……共 {len(files)} 个" if len(files) > 15 else ""),
             tests_line(r["tests"])]
    if r.get("unfinished"):
        parts.insert(0, "⚠ **还没做完**，这是它停下时的样子" + (f"（{r['why']}）" if r.get("why") else ""))
    if r.get("report"):
        parts.append(f"**它自己的说明**（没有核对过）\n{quoted(r['report'])}")
    if runs := [f["path"] for f in files if f["runs"]]:
        parts.append(f"⚠ **合进来以后会自己运行、或者会被别的工具照着做的，看清楚再合**：{listed(map(name, runs))}")
    if r["skipped"]:
        parts.append(f"**没带回来**：{left_out({name(k): v for k, v in r['skipped'].items()})}")
    if used := [f"{name(k)} 连 {v['host']}，{v['used']} 次" for k, v in job["keys"].items() if v.get("used")]:
        parts.append(f"**用了你的密钥**：{'；'.join(used)}")
    if job["left"]:
        parts.append(f"**沙箱里没有这些，结果可能不一样**：{left_out({name(k): v for k, v in job['left'].items()})}")
    text, more = diffs(changes, DIFF_ON_CARD)
    parts.append(f"```diff\n{plain(text)}\n```" + (f"\n还有 {more} 个文件的改动没放下，点“看全部改动”。" if more else ""))
    parts.append(f"{days} 天内没合就删掉。")
    go = [_button(job, "接着做", "go", main=True)] if r.get("unfinished") else []
    card = cards.card(f"编码结果（{number(job)}）", "\n\n".join(parts), *go, _button(job, "合进来", "merge", main=not go),
                      _button(job, "看全部改动", "look"), _button(job, "不要了", "drop"))
    n = job["id"]
    return card, "\n\n".join(parts) + f"\n\n发 /编码 {n} 合 写进原项目，/编码 {n} 看全部改动，/编码 {n} 不要 丢掉。"


def _button(job: dict, label: str, action: str, *, main: bool = False):
    return cards.button(label, *(["primary"] if main else []), kind="coding_job", id=job["id"], rev=job["rev"], action=action)


def halted_card(job: dict, limit: int) -> tuple[dict, str]:
    """停在半路，要用户拿主意的那张卡。"""
    n = job["id"]
    text = (f"**任务**：{' '.join(job['task'].split())[:200]}\n**项目**：{name(str(job['ws']))}，还没有动过\n\n"
            f"**停下的原因**：{words(job['result'].get('why') or '', 600)}\n\n一共用了{tokens(job['spent'])}输入 token。"
            f"副本还在，接着做会从停下的地方往下走，最多再用{tokens(limit)}，到了再问你。")
    card = cards.card(f"编码任务停下来了（{number(job)}）", text, _button(job, "接着做", "go", main=True), _button(job, "先看看改了什么", "look"),
                      _button(job, "不要了", "drop"), template="orange")
    return card, f"{text}\n\n发 /编码 {n} 接着做，/编码 {n} 看现在改了什么，/编码 {n} 不要 丢掉。"


def nothing_card(job: dict) -> tuple[dict, str]:
    text = f"**任务**：{' '.join(job['task'].split())[:200]}\n\n没有改动任何文件，原项目也没有动。"
    if skipped := job["result"]["skipped"]:
        text += f"\n\n**没带回来**：{left_out({name(k): v for k, v in skipped.items()})}"
    if job["result"].get("report"):
        text += f"\n\n**它自己的说明**（没有核对过）\n{quoted(job['result']['report'])}"
    return cards.card(f"编码结果（{number(job)}）", text), text


def row(job: dict, states: dict, progress: str, halfway: bool, days: int) -> dict:
    """任务页上的一行。能做什么由网关说了算，页面只管画。"""
    r, state = job["result"], job["state"]
    files = r.get("files") or [] if state in ("ready", "merged") else []
    note = progress or (r.get("why", "") if halfway else "")
    acts = {"queued": ["say", "stop"], "running": ["say", "stop"], "paused": ["go", "diff", "drop"], "stopped": ["go", "diff", "drop"], "merged": ["diff", "undo"]}
    return {"id": job["id"], "rev": job["rev"], "project": job["ws"].name + (" · 云端" if job["cloud"] else ""), "workspace": str(job["ws"]), "days": days, "task": job["task"], "state": state, "label": states[state], "note": note,
            "files": [{k: f[k] for k in ("path", "kind", "plus", "minus")} for f in files[:20]], "count": len(files), "runs": [f["path"] for f in files if f["runs"]][:20], "tests": tests_short(r["tests"]) if files else "",
            "until": job["touched_at"] + days * 86400 if state in ("ready", "paused", "stopped", "merged") else None,
            "actions": acts.get(state) or ["merge", *(["go"] if halfway else []), "diff", "drop"]}


def overview(jobs: list[dict], states: dict, sites: dict, keys: dict, days: int, progress) -> str:
    if not jobs and not sites and not keys:
        return "还没有在沙箱里做过编码任务。直接说要改什么、在哪个项目就行。"
    lines = ["编码任务："] if jobs else []
    for j in jobs:
        if j["state"] in ("queued", "running"):
            lines.append(f"- {about(j)} — {progress(j)}")
            continue
        n = len(j["result"].get("files", ()))
        until = "" if j["state"] == "merged" else f"，留到 {fmt_time(j['touched_at'] + days * 86400, with_time=False)}"
        lines.append(f"- {about(j)} — {states[j['state']]}" + (f"（{n} 个文件{until}）" if n else until))
    if sites:
        lines.append("以后都放行的网站：")
        lines += [f"- {ws}：{'、'.join(hosts)}" for ws, hosts in sites.items()]
    if keys:
        lines.append(f"以后都能用的密钥（值留在项目的 .env 里，一件任务最多 50 次）：")
        lines += [f"- {ws}：{'、'.join(f'{k} → {host}' for k, host in mine.items())}" for ws, mine in keys.items()]
    return "\n".join(lines + ["用法：/编码 <编号> 看 · 合 · 撤销 · 不要 · 停 · 接着做 · 说 <补一句> · <文件名> 只看一个文件的改动 · /编码 网站 删 <域名> · /编码 密钥 删 <名字>"])
