"""数据库连接。平时和 sqlite3 自带的一样；写工具运行时，能把它要写的东西攒成一次提交（D97，用法见 personal/steps.py）。"""
import sqlite3
from contextlib import contextmanager


class Db(sqlite3.Connection):
    holding = False      # 正在攒：里面的 with db 不单独提交，出错时也只退回它自己那一块
    _parts = 0
    _start = _aside = 0

    def __enter__(self):
        if not self.holding:
            return super().__enter__()
        self.execute("SAVEPOINT part")
        self._parts += 1
        return self

    def __exit__(self, kind, value, tb):
        if not self._parts:
            return super().__exit__(kind, value, tb)
        self._parts -= 1
        if self.in_transaction:          # 磁盘满了之类，SQLite 可能已经自己整个退回了
            if kind is not None:
                self.execute("ROLLBACK TO part")
            self.execute("RELEASE part")
        return False

    def hold(self):
        """从这里开始攒。中间不能停下来等别的东西，不然别的任务写的也会算进来。"""
        if self.in_transaction:          # 前面有没提交的，别混在一起
            self.commit()
        self.execute("BEGIN")
        self.holding, self._parts, self._start, self._aside = True, 0, self.total_changes, 0

    def release(self, keep: bool = True):
        """一次提交攒下的全部；keep=False 是全部退回。"""
        self.holding, self._parts = False, 0
        try:
            self.commit() if keep else self.rollback()
        except sqlite3.Error:
            self.rollback()
            raise

    @property
    def touched(self) -> bool:
        """攒的这一段里动过数据没有。"""
        return self.total_changes - self._start - self._aside > 0

    @contextmanager
    def aside(self):
        """顺手记的账（模型用量、向量缓存、召回日志）：多记一次也没关系，不算这一步动过数据。"""
        before = self.total_changes
        with self:
            yield self
        self._aside += self.total_changes - before
