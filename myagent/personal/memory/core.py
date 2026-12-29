"""Core memory：Letta 的 memory blocks。常驻 system prompt，agent 通过工具自己改。

和 Letta 一样，每个块有 label、description 和字符上限，渲染进 prompt 时带上当前长度，模型能看到还剩多少空间。
和 Letta 不同的是改动生效的时机：这里在下一个 run 才重建 system prompt（letta-code 也是这样，
“本轮编辑不改变本轮行为”），这样一个 run 里的 prompt 前缀不变，provider 的前缀缓存能命中。

user_profile 按 OpenClaw USER.md 的约定写成“偏好 / 总是 / 从不”式的指令，过时就原地改掉，
不追加互相矛盾的新条目：模型面对新旧两条时容易照着旧的答（OpenClaw 文档引用的 PrefEval 结论）。
"""
import logging

from ...tools import Tool, ToolError, params
from .write_filter import describe_reason, log_blocked

log = logging.getLogger("myagent.memory.core")

DEFAULT_BLOCKS = [
    ("user_profile", "", 2000,
     "关于用户的稳定信息：背景、偏好、习惯、沟通方式。每条写成指令句（偏好…… / 总是…… / 从不……），"
     "带观察日期；信息变了就用 core_memory_replace 原地改，不要追加互相矛盾的条目。"
     "严禁写入密钥/Token/密码、临时调试状态或公司内部信息。"),
    ("current_focus", "", 1000,
     "用户的重点清单：主线、同时在做、先放着，各带日期。先放着的，用户没提就不要主动推。"
     "由代码生成，要改用 focus_set，不能用 core_memory_* 直接写。"),
    ("proactive_prefs", "", 800,
     "主动推送与推荐偏好（如关注主题、屏蔽主题、早报风格、打扰节奏）。建议按“键：值”分行写，"
     "例如：关注主题：... / 屏蔽主题：... / 早报偏好：... / 打扰节奏：...。"
     "硬安全边界由代码控制，不在此覆盖；严禁写入密钥/Token/密码或公司内部信息。"),
    ("study_profile", "", 800,
     "只在学习、科研、写代码、求职时用得上的稳定信息：水平、目标、怎么讲他听得进去。"
     "两边都用得上的写进 user_profile。严禁写入密钥/Token/密码或公司内部信息。"),
    ("life_profile", "", 800,
     "只在日常办事时用得上的稳定信息：作息、饮食、花钱和出行习惯、家人的重要日子。"
     "两边都用得上的写进 user_profile。严禁写入密钥/Token/密码或公司内部信息。"),
]
# 画像分三部分（D79）：通用的常驻 system prompt；学习、生活两块跟着每句话的主次放进 <context>（system prompt 不随轮次变，不变量 2）
SIDE_BLOCKS = {"study": "study_profile", "life": "life_profile"}


def render_side_profile(store, lead: str | None) -> str:
    """这句话以哪边为主，就带哪边的画像块；两边都相关就都带，判断不出来就都不带。空块不占地方。"""
    out = []
    for side, label in SIDE_BLOCKS.items():
        value = (store.block(label) or {}).get("value", "").strip()
        if value and lead in (side, "both"):
            out.append(f'<block label="{label}">\n{value}\n</block>')
    return "\n".join(out)


def render_core(blocks: list[dict]) -> str:
    parts = ["<core_memory>\n下面是你对用户的核心记忆，每次对话都可见。"]
    for b in blocks:
        if b["label"] in SIDE_BLOCKS.values():       # 内容在 <context> 里按需出现，这里只说明有这一块、写什么
            parts.append(f'<block label="{b["label"]}" limit="{b["limit_chars"]}">\n<description>{b["description"]}'
                         f'内容只在相关的消息里随 context 出现。</description>\n</block>')
            continue
        parts.append(f'<block label="{b["label"]}" chars="{len(b["value"])}/{b["limit_chars"]}">\n'
                     f'<description>{b["description"]}</description>\n<value>\n{b["value"] or "（空）"}\n</value>\n</block>')
    parts.append("</core_memory>")
    return "\n".join(parts)


def make_core_tools(store) -> list[Tool]:
    def check(label, value):
        if label == "current_focus":
            raise ToolError("近期重心现在是一份清单（主线 / 同时在做 / 先放着），用 focus_set 改。")
        block = store.block(label)
        if block is None:
            raise ToolError(f"没有名为 {label} 的记忆块。可用: {', '.join(b['label'] for b in store.blocks())}")
        if len(value) > block["limit_chars"]:
            raise ToolError(f"超出上限：{len(value)}/{block['limit_chars']} 字符。先删掉过时内容或合并条目再写")
        return block

    def core_memory_append(label: str, text: str) -> str:
        blocked = store.check_write(text)
        if blocked:
            store.log_blocked("CORE_BLOCKED", text, blocked, actor="agent", label=label)
            log_blocked(text, reason=blocked, where=f"core_memory_append:{label}", logger=log)
            raise ToolError(f"写入被安全策略拦截（{blocked}：{describe_reason(blocked)}），禁止写入核心记忆。")
        block = store.block(label)
        check(label, value := (block["value"] + "\n" + text).strip() if block else text)
        store.set_block(label, value, actor="agent", op="CORE_APPEND")
        return f"已写入 {label}（{len(value)} 字符）。下一轮对话起生效。"

    def core_memory_replace(label: str, old_text: str, new_text: str) -> str:
        block = check(label, "")
        if new_text.strip():
            blocked = store.check_write(new_text)
            if blocked:
                store.log_blocked("CORE_BLOCKED", new_text, blocked, actor="agent", label=label)
                log_blocked(new_text, reason=blocked, where=f"core_memory_replace:{label}", logger=log)
                raise ToolError(f"写入被安全策略拦截（{blocked}：{describe_reason(blocked)}），禁止写入核心记忆。")
        count = block["value"].count(old_text) if old_text else 0
        if count == 0:
            raise ToolError("old_text 在记忆块里找不到，必须逐字一致")
        if count > 1:
            raise ToolError(f"old_text 出现了 {count} 次，请多带一些上下文让它唯一")
        value = block["value"].replace(old_text, new_text, 1).strip()
        check(label, value)
        store.set_block(label, value, actor="agent", op="CORE_REPLACE")
        return f"已更新 {label}（{len(value)} 字符）。下一轮对话起生效。new_text 为空表示删除。"

    return [
        Tool("core_memory_append", "往核心记忆块末尾追加一条。只写长期稳定、以后每次对话都用得上的信息；用户要求以后怎么做的，用 rule_add。",
             params(["label", "text"], label="string", text="string"), core_memory_append),
        Tool("core_memory_replace", "精确替换核心记忆块里的一段文字；new_text 为空字符串表示删除这段。",
             params(["label", "old_text", "new_text"], label="string", old_text="string", new_text="string"),
             core_memory_replace),
    ]