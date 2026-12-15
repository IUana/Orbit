"""测试夹具的路径修正：部分测试用 `from tests.helpers import ...`，需要仓库根目录在 sys.path 上。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
