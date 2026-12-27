"""测试夹具：部分测试用 `from tests.helpers import ...`，需要仓库根目录在 sys.path 上；每条测试跑完还原环境变量。"""
import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


_connect = sqlite3.connect


def _connect_without_fsync(*args, **kwargs):
    """测试库都在临时目录里，不用等落盘。建一次网关 0.7 秒，几乎全花在这上面；只影响断电时丢不丢数据，读写结果一样。"""
    db = _connect(*args, **kwargs)
    db.execute("PRAGMA synchronous = OFF")
    return db


sqlite3.connect = _connect_without_fsync


@pytest.fixture(autouse=True)
def _restore_environ():
    """网关改设置时会同步写 os.environ。留到下一条测试，就会被当成“用户在环境变量里另有设置”，结果跟着执行顺序变。"""
    before = dict(os.environ)
    yield
    for k in set(os.environ) - set(before):
        del os.environ[k]
    os.environ.update({k: v for k, v in before.items() if os.environ.get(k) != v})
