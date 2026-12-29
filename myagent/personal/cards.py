"""带按钮的卡片。用飞书的格式，本机渠道收到后转成自己的样子；各处只说标题、正文和按钮。

按钮的 value 原样回到 gateway.on_card_action：kind 决定交给谁处理，action 是用户点了哪个。
卡片上可以多带一个 local（{自己起的名字: 值}）：只送到本机的客户端，扩展在桌面端用它往卡片里多画一点东西（插槽 card）；飞书那边去掉。
"""


def md(text: str) -> dict:
    return {"tag": "markdown", "content": text}


def button(label: str, style: str = "default", **value) -> dict:
    """style：primary 主按钮 / default / danger。"""
    return {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": style, "value": value}


def row(*buttons) -> dict:
    return {"tag": "action", "actions": list(buttons)}


def card(title: str | None, body, *buttons, template: str | None = None) -> dict:
    """body：一段 Markdown，或者现成的几个元素。template：标题栏颜色。"""
    header = {"title": {"tag": "plain_text", "content": title}, **({"template": template} if template else {})}
    return {"config": {"wide_screen_mode": True}, **({"header": header} if title else {}),
            "elements": [*([md(body)] if isinstance(body, str) else body), *([row(*buttons)] if buttons else [])]}


def preview(title: str, body: str, kind: str, preview_id: str, yes: str, no: str = "丢弃") -> dict:
    """确认卡：点了 yes 才算数。"""
    value = {"kind": kind, "preview_id": preview_id}
    return card(title, body, button(yes, "primary", **value, action="accept"), button(no, **value, action="discard"))
