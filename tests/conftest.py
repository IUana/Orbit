"""测试夹具：部分测试用 `from tests.helpers import ...`，需要仓库根目录在 sys.path 上；每条测试跑完还原环境变量。"""
import os
import sqlite3
import sys
import weakref
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


_connect, _dbs = sqlite3.connect, weakref.WeakSet()


def _connect_without_fsync(*args, **kwargs):
    """测试库都在临时目录里，不用等落盘。建一次网关 0.7 秒，几乎全花在这上面；只影响断电时丢不丢数据，读写结果一样。"""
    db = _connect(*args, **kwargs)
    db.execute("PRAGMA synchronous = OFF")
    if hasattr(db, "holding"):
        _dbs.add(db)
    return db


def _no_files_inside_a_step(event, args):
    """没标 outside 的写工具只能写数据库：动了别的文件，被强行结束后会当成“一点没做”再做一遍（D97）。
    日志、编码和行程自己的进度文件不算：那些本来就是接着用的。"""
    if event == "open" and isinstance(args[0], str) and args[1] and set(args[1]) & set("wax+") and any(d.holding for d in list(_dbs)) and not helpers.FREEZING:
        path = Path(args[0])
        if path.suffix != ".log" and not {"trips", "sessions", "subagents", "traces", "logs"} & set(path.parts):
            helpers.SLY.append(path.name)
            raise RuntimeError(f"写了文件 {path.name}，要标 outside=True")




sqlite3.connect = _connect_without_fsync

import helpers                          # noqa: E402
from myagent.session import Session     # noqa: E402

sys.addaudithook(_no_files_inside_a_step)

Session.fsync = False                   # 会话日志同理（D97）


@pytest.fixture(autouse=True)
def _restore_environ():
    """网关改设置时会同步写 os.environ。留到下一条测试，就会被当成“用户在环境变量里另有设置”，结果跟着执行顺序变。"""
    before = dict(os.environ)
    yield
    for k in set(os.environ) - set(before):
        del os.environ[k]
    os.environ.update({k: v for k, v in before.items() if os.environ.get(k) != v})


@pytest.fixture(autouse=True)
def _tools_say_when_they_touch_files():
    helpers.SLY.clear()
    yield
    assert not helpers.SLY, "写工具动了文件，登记时要标 outside=True"
