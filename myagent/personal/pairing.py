"""飞书配对码（D70 ④）：用户不用再去日志里找自己的 open_id。

流程：桌面端（本机渠道，持有 token 的才是用户本人）请求一个 6 位码 → 用户在飞书里把这个码单聊发给机器人
→ 网关核对通过，把发送者的 open_id 写进 FEISHU_OWNER_OPEN_ID 并立即生效。

为什么这样是安全的：只有看得到桌面端的人才知道码；码 10 分钟过期、错 5 次作废、用一次就失效，
6 位随机数在这个窗口内猜不中。配对没开的时候，飞书里任何 6 位数字都当普通消息（主人）或直接忽略（陌生人）。
"""
import re
import secrets

TTL_SECONDS = 600
MAX_TRIES = 5
CODE_RE = re.compile(r"^[0-9]{6}$")    # 不用 \d：它也匹配全角数字，compare_digest 遇到非 ASCII 会抛异常


class Pairing:
    def __init__(self, clock):
        self.clock = clock
        self.code: str | None = None
        self.expires = 0.0
        self.tries = 0

    def start(self) -> dict:
        """生成新码（旧码作废）。"""
        self.code = f"{secrets.randbelow(10 ** 6):06d}"
        self.expires = self.clock.time() + TTL_SECONDS
        self.tries = 0
        return {"code": self.code, "expires_at": self.expires, "ttl": TTL_SECONDS}

    def active(self) -> bool:
        if self.code and self.clock.time() > self.expires:
            self.cancel()
        return self.code is not None

    def cancel(self):
        self.code, self.tries = None, 0

    def looks_like_code(self, text: str) -> bool:
        return self.active() and bool(CODE_RE.match(text.strip()))

    def check(self, text: str) -> bool:
        """对了就作废这个码并返回 True；错了累计次数，错满 MAX_TRIES 次作废。"""
        if not self.active():
            return False
        text = str(text or "").strip()
        if CODE_RE.match(text) and secrets.compare_digest(text, self.code):
            self.cancel()
            return True
        self.tries += 1
        if self.tries >= MAX_TRIES:
            self.cancel()
        return False
