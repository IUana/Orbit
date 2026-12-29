"""渠道：把外部消息变成 Inbound 投进 Gateway 的 inbox，把回复、主动消息和审批卡片发出去。

每个渠道有 name 和这几个方法：start(gateway) / stop() / reply(text) / send(text) / ask_approval(req) -> "once" | "task" | "deny"。
reply 是对用户消息的回答，send 是主动消息；CLI 流式打印过的回答，reply 时就不再重复打印。收到消息就调 gateway.submit(Inbound(name, text))。

可以没有的：
- send_card(card, text_fallback)：发带按钮的卡片（cards.py 的格式），用户点了就把按钮的 value 交给 gateway.on_card_action；没有就改发文字；
- remote = True：手机那边的，人不在电脑前也收得到。主动消息和编码子 agent 的审批优先走它，本机客户端同步一份；
- one_click_cards = True：一张卡只能点一次；
- reachable() -> bool：现在连得上吗（async）。补发之前先问一声，断网时不用把早报白写一遍；没有就直接试；
- keeps_cards = True：发出去的卡片一直留在对话里、随时能点（手机）。审批卡片过了等待时间就不用再发一遍。

submit 返回之前这句话已经存进数据库（D97）。会重复投递的渠道，等 submit 返回了再告诉对方“收到了”。

本机渠道是底座自带的（local.py）；别的渠道由自带扩展用 orbit.channel 登记（飞书在 extensions/feishu/）。
"""
from dataclasses import dataclass


@dataclass
class Inbound:
    channel: str
    text: str
    if_busy: str = "steer"      # 这条到的时候任务还在跑怎么办（D82）：steer 插进这一轮 / queue 排到下一轮 / interrupt 打断当前任务
    ref: str = ""               # 客户端给的编号：排队的消息真的开始处理时，按它告诉客户端是哪一条
    interrupted: bool = False   # 用户打断了上一个任务来说这句（网关自己标）：开始这一轮时告诉模型
    source_id: str = ""         # 渠道自己的消息编号：可能重复投递的渠道要给，重启之后也认得出是同一条（D97）
    id: int = 0                 # 在收件箱里的编号，submit 时由网关填（mailbox.py）
    again: bool = False         # 重启前收到、现在接着处理的：开始时先告诉用户是哪句
    approved: int = 0           # 不是用户说的话，是用户事后批准了等着的那一步（approval.py）
    resume: bool = False        # 同上：接着做重启前没做完的那一轮（unfinished.py）


class FakeChannel:
    """测试用：记录发出去的消息，按剧本回答审批。"""

    def __init__(self, name="fake", approvals=(), remote=False):
        self.name, self.remote = name, remote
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