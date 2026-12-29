"""D83 ⑨：桌面端的页面跟着扩展走。壳（desktop/renderer）不认识任何具体功能，扩展的脚本只经 /js/ui.js 用壳的东西；
开关扩展之后，开着的客户端马上知道命令和页面变了。画得对不对靠真窗口冒烟，这里只查结构。"""
import asyncio
import re
from pathlib import Path

import pytest

from helpers import FakeChannel, make_gateway
from myagent.personal import names
from myagent.personal.manifest import BUNDLED_DIR, bundled

ROOT = Path(__file__).parent.parent
SHELL = [*(ROOT / "desktop" / "renderer" / "js").glob("*.js"), ROOT / "desktop" / "renderer" / "index.html"]
PAGES = [p for p in BUNDLED_DIR.glob("*/desktop/*.js")]
IMPORT = re.compile(r"import\s+(?:\{([^}]*)\}\s+from\s+)?'([^']+)'")


def read(p):
    return p.read_text(encoding="utf-8")


def test_shell_does_not_know_any_extension(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    ours = {k for x in gw.ext.loaded.values() for k in x.requests}
    ours |= {c for m in bundled().values() for c in m.commands} | {f for m in bundled().values() for f in m.files}
    ours |= {i for p in PAGES for i in re.findall(r"\bid: '(\w+)', title: '[^']+', icon:", read(p))}
    assert {"kb_overview", "/判断", "judgments"} <= ours
    for p in SHELL:
        words = set(re.findall(r"[/\w.\-]+", read(p)))
        assert not ours & words, f"{p.name} 里写死了扩展的东西"
        assert "飞书" not in read(p) and "feishu" not in read(p), f"{p.name}：渠道也是扩展，名字从网关给的表里取"


def test_extension_scripts_only_use_ui_js():
    exported = {n.split(" as ")[-1].strip() for block in re.findall(r"export \{([^}]*)\}", read(ROOT / "desktop/renderer/js/ui.js"))
                for n in block.split(",")}
    assert len(PAGES) > 8
    for p in PAGES:
        for wanted, src in IMPORT.findall(read(p)):
            if src.startswith("./"):
                assert (p.parent / src).is_file(), f"{p}: {src}"
            else:
                assert src == "/js/ui.js", f"{p}: 只能从 /js/ui.js 导入，不能用 {src}"
                missing = {n.split(" as ")[0].strip() for n in wanted.split(",")} - exported
                assert not missing, f"{p}: ui.js 里没有 {missing}"
    for name in {p.parent.parent.name for p in PAGES}:
        assert "export function register(ui)" in read(BUNDLED_DIR / name / "desktop" / "index.js")


def test_external_text_is_never_html():
    for p in [*SHELL, *PAGES]:
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", read(p)), p
    for p in PAGES:
        assert "href" not in read(p), f"{p}: 链接一律不可点"


def test_toggling_an_extension_tells_open_clients(tmp_path):
    class Local(FakeChannel):
        got = []

        async def catalog(self, info):
            self.got.append(info)

    local = Local("local")
    gw, *_ = make_gateway(tmp_path, [], channels={"local": local})
    first = gw.catalog()
    assert {"papers", "learning", "life", "judgment", "research"} <= set(first["extensions"]) and "coding" in first["extensions"] and "travel" not in first["extensions"]

    async def toggle(cmd):
        gw.ext.run_command(cmd)
        await asyncio.sleep(0)
    asyncio.run(toggle("disable papers"))
    assert "papers" not in local.got[-1]["extensions"] and all(c["cmd"] != "/papers" for c in local.got[-1]["commands"])
    asyncio.run(toggle("enable papers"))
    assert local.got[-1]["extensions"].count("papers") == 1 and any(c["cmd"] == "/papers" for c in local.got[-1]["commands"])


def test_every_builtin_name_has_a_chinese_label(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    table = names.table()
    prefixes = tuple(k[:-1] for k in table if k.endswith("*"))
    assert not [t for t in gw.tools if not t.startswith(prefixes)]
    assert not [j.name for j in gw.scheduler.jobs.values() if j.name not in table]
    assert not [c for x in gw.ext.loaded.values() for c in x.cards if c not in table and not c.startswith("vault_preview:")]
    assert names.title("judgment", "update:3") == "有新情况，重新判断" and names.title("judgment", "jp-1") == "判断一件事"
    assert names.title("goal", "g-1") == "跟踪科研目标 g-1" and names.title("cron", "没见过") == "没见过"


@pytest.mark.parametrize("name", sorted(m.name for m in bundled().values() if (m.path / "desktop").is_dir()))
def test_pages_start_from_an_index(name):
    assert (BUNDLED_DIR / name / "desktop" / "index.js").is_file(), "没有 index.js，桌面端不会加载这个目录"
