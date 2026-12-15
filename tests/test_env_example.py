""".env.example 要跟 settings.FIELDS 同步，而且不能带值。

为什么：仓库要公开，别人只能照 .env.example 配；字段表加了新键却忘了改示例，就只能去翻代码猜。
示例里的键必须全部注释掉——空值也算“已设置”，复制成仓库 .env 后会挡住向导写进 PA_HOME/.env 的值。
"""
import re
from pathlib import Path

from myagent.personal.settings import FIELDS

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def test_env_example_lists_every_field_commented_out():
    text = EXAMPLE.read_text(encoding="utf-8")
    keys = set(re.findall(r"^# ([A-Z][A-Z0-9_]+)=", text, re.M))
    missing = [f.key for f in FIELDS if f.key not in keys]
    assert not missing, f".env.example 缺这些键：{missing}"
    live = [line for line in text.splitlines() if re.match(r"^\s*[A-Z][A-Z0-9_]+\s*=", line)]
    assert not live, f".env.example 里不能有没注释的赋值：{live}"


def test_env_example_has_no_secret_values():
    text = EXAMPLE.read_text(encoding="utf-8")
    for f in FIELDS:
        if f.kind == "secret":
            assert re.search(rf"^# {f.key}=$", text, re.M), f"{f.key} 在示例里必须留空"
