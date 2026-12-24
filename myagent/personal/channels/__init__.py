"""渠道：把外部消息变成 Inbound 投进 Gateway 的 inbox，把回复、主动消息和审批卡片发出去。

每个渠道实现四个方法：start(gateway) / reply(text) / send(text) / ask_approval(req) -> "once" | "task" | "deny"。
reply 是对用户消息的回答，send 是主动消息；CLI 流式打印过的回答，reply 时就不再重复打印。
"""
from dataclasses import dataclass


@dataclass
class Inbound:
    channel: str
    text: str
    if_busy: str = "steer"      # 这条到的时候任务还在跑怎么办（D82）：steer 插进这一轮 / queue 排到下一轮 / interrupt 打断当前任务
    ref: str = ""               # 客户端给的编号：排队的消息真的开始处理时，按它告诉客户端是哪一条
    interrupted: bool = False   # 用户打断了上一个任务来说这句（网关自己标）：开始这一轮时告诉模型


class FakeChannel:
    """测试用：记录发出去的消息，按剧本回答审批。"""

    def __init__(self, name="fake", approvals=()):
        self.name = name
        self.approvals = list(approvals)
        self.replies, self.sent, self.asked, self.cards = [], [], [], []

    async def start(self, gateway):
        self.gateway = gateway

    async def reply(self, text):
        self.replies.append(text)

    async def send(self, text):
        self.sent.append(text)

    async def send_card(self, card: dict, text_fallback: str = ""):
        self.cards.append(card)
        self.sent.append(text_fallback or str(card))

    async def ask_approval(self, req):
        self.asked.append(req)
        return self.approvals.pop(0) if self.approvals else "deny"

    async def stop(self):
        pass