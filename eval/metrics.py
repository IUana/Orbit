"""运营指标命令行（D46）：只读打开 memory.db，算一段时间的指标，打印摘要或写 JSON。

    python -m eval.metrics --db %USERPROFILE%\\.myagent-personal\\memory.db --days 7
    python -m eval.metrics --db ...\\memory.db --days 30 --json out.json
    python -m eval.metrics --snapshots ...\\metrics      # 汇总每周快照，报告里画趋势用

计算逻辑在 myagent/personal/metrics.py（/inspect 和每周快照用同一份），这里只负责只读打开和输出。
"""
import argparse
import json
import sqlite3
import time
from pathlib import Path

from myagent.personal.metrics import compute_metrics, format_metrics, load_snapshots


def open_readonly(path: Path) -> sqlite3.Connection:
    # mode=ro：真实库也能放心跑，不会建表、不会写入
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="MyAgent Personal 运营指标")
    ap.add_argument("--db", type=Path, help="memory.db 路径")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--json", type=Path, help="把完整指标写到这个 JSON 文件")
    ap.add_argument("--snapshots", type=Path, help="PA_HOME/metrics 目录：打印每周趋势")
    args = ap.parse_args(argv)
    if args.snapshots:
        for s in load_snapshots(args.snapshots, limit=52):
            f = s["funnel"]
            p5 = s["paper_precision_at_5"]
            neg = s["negative_feedback_rate"]
            print(f"{s['week']}  p@5={'—' if p5 is None else f'{p5:.2f}'}  neg={'—' if neg is None else f'{neg:.2f}'}"
                  f"  funnel={f['pushed']}/{f['to_read']}/{f['deep_read']}/{f['spot']}")
        return
    if not args.db:
        ap.error("需要 --db 或 --snapshots")
    db = open_readonly(args.db)
    now = time.time()
    m = compute_metrics(db, since=now - args.days * 86400, until=now + 1)
    if args.json:
        args.json.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    print(format_metrics(m))


if __name__ == "__main__":
    main()
