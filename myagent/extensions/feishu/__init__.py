"""飞书（手机入口，D83）：手机上和主会话说话、收早晚报和提醒、点卡片审批。

渠道本身在 channel.py，配对码在 pairing.py。填了 App ID 和 App Secret 才连；改设置、开关扩展都当场生效：
扩展重新加载一遍，旧连接断开、新的连上。
"""
import asyncio
import json
import logging
import urllib.request

from .channel import FeishuChannel
from .pairing import MAX_TRIES, Pairing

log = logging.getLogger("myagent.feishu")
TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"


def register(orbit):
    f = Feishu(orbit)
    if f.channel:
        orbit.channel(f.channel)
    orbit.request(["feishu_test"], f.test, slow=True)
    orbit.request(["feishu_pair"], f.pair)
    orbit.request(["feishu_status"], f.status)


class Feishu:
    def __init__(self, orbit):
        self.orbit, self.pairing, self.channel = orbit, Pairing(orbit.clock), None
        app_id, secret, owner = (orbit.setting(f"FEISHU_{k}") for k in ("APP_ID", "APP_SECRET", "OWNER_OPEN_ID"))
        make = orbit.opts.get("channel") or (FeishuChannel if orbit.online else None)      # 测试和评测里不连真的飞书
        if make and app_id and secret:
            self.channel = make(app_id, secret, owner or None, pairing=self.pairing, on_pair=self.bind)

    # ---------------- 设置页和首启向导 ----------------
    async def test(self, msg):
        return await check(str(msg.get("app_id") or ""), str(msg.get("app_secret") or ""))

    def pair(self, _msg):
        if self.channel is None:
            return {"running": False, "hint": "飞书还没连上：先填好 App ID 和 App Secret 并保存"}
        return {"running": True, **self.pairing.start()}

    def status(self, _msg):
        return {"running": self.channel is not None, "bound": bool(self.channel and self.channel.owner), "pairing": self.pairing.active()}

    def bind(self, sender: str, text: str):
        """配对期间收到 6 位数字（主循环里调用）。对了就绑定并立即生效；错了不回应发送者（可能是陌生人）。"""
        if not self.pairing.check(text):
            log.warning("飞书配对码不对（剩余 %s 次）", MAX_TRIES - self.pairing.tries if self.pairing.active() else 0)
            return
        try:
            self.orbit.save_setting("FEISHU_OWNER_OPEN_ID", sender)
        except ValueError:
            log.exception("飞书配对成功但写设置失败")
            return
        self.channel.owner = sender
        self.orbit.spawn(self.channel.send("绑定成功：以后在这里和我说话就行。"), name="pair-ok")


def _post(url: str, payload: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def check(app_id: str, app_secret: str, *, post=_post) -> dict:
    """用 App ID / Secret 换一次 tenant_access_token：换得到说明凭据对。token 本身不保存、不返回。"""
    if not app_id.strip() or not app_secret.strip():
        raise ValueError("要填 App ID 和 App Secret")
    try:
        data = await asyncio.to_thread(post, TOKEN_URL, {"app_id": app_id.strip(), "app_secret": app_secret.strip()})
    except Exception as e:
        return {"ok": False, "error": f"连不上飞书：{type(e).__name__}"}
    if data.get("code") == 0 and data.get("tenant_access_token"):
        return {"ok": True}
    return {"ok": False, "error": f"飞书返回 {data.get('code')}：{str(data.get('msg') or '')[:120]}"}
