"""上下文压缩：接近窗口上限时，把旧消息总结成结构化摘要，保留最近的消息原文。"""
import json

SUMMARY_PROMPT = """把上面的对话总结成一份“工作交接单”，另一个模型会凭它继续工作。严格使用以下格式：

## Goal
## Constraints & Preferences
## Progress
### Done
### In Progress
## Key Decisions
## Next Steps
## Critical Context

保留准确的文件路径、函数名和报错原文。"""


def estimate_tokens(messages: list[dict]) -> int:
    # 粗估：英文约 4 字符/token，中文约 1~1.5 字符/token，这里取保守值 2
    return len(json.dumps(messages, ensure_ascii=False)) // 2


def find_cut(messages: list[dict], keep_tokens: int) -> int:
    """从后往前累积，找到保留区的起点。只能切在 user 消息上，
    否则会把 assistant 的 tool_calls 和对应的 tool 结果拆开，provider 会直接报 400。"""
    total = 0
    for i in range(len(messages) - 1, -1, -1):
        total += estimate_tokens([messages[i]])
        if total >= keep_tokens:
            for j in range(i, len(messages)):
                if messages[j]["role"] == "user":
                    return j
            return len(messages)  # 找不到安全切点：全部总结
    return 0  # 总量还不到 keep_tokens，不需要压缩


async def compact(llm, session, keep_tokens: int = 20_000) -> bool:
    messages = session.messages()
    cut = find_cut(messages, keep_tokens)
    if cut == 0:
        return False
    old = messages[:cut]
    summary = await llm.complete(old + [{"role": "user", "content": SUMMARY_PROMPT}])
    session.append("compaction", summary=summary, kept=len(messages) - cut)
    return True