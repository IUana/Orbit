"""R4 空间隔离探针：离线跑一遍，泄漏必须为 0；关掉空间过滤的阴性对照必须测出泄漏。"""
import asyncio

from eval.space_probe import load_probes, run_probes
from myagent.personal.memory.scope import SPACES
from myagent.personal.memory.embed import HashEmbedder


def test_no_leak_with_isolation(tmp_path):
    res = asyncio.run(run_probes(HashEmbedder(), load_probes(), tmp_path))
    assert res["probes"] >= 15 and res["leaks"] == 0 and res["foreign_hits"] == 0
    assert res["control_recall"] == 1.0


def test_probe_detects_leaks_without_isolation(tmp_path):
    res = asyncio.run(run_probes(HashEmbedder(), load_probes(), tmp_path, filtered=False))
    assert res["leaks"] > 0


class _FlakyEmbedder:
    """第 n 次 embed 调用失败一次（模拟网关偶发 400），其余交给 HashEmbedder。"""
    def __init__(self, fail_at, always=False):
        from myagent.personal.memory.embed import HashEmbedder
        self.inner, self.calls, self.fail_at, self.always = HashEmbedder(), 0, fail_at, always
        self.dim = self.inner.dim

    async def embed(self, texts):
        self.calls += 1
        if self.calls == self.fail_at or (self.always and self.calls >= self.fail_at):
            raise ValueError("Error code: 400")
        return await self.inner.embed(texts)


def test_swallowed_recall_failure_is_retried_not_counted_as_miss(tmp_path):
    from eval.robust import Robust
    res = asyncio.run(run_probes(Robust(_FlakyEmbedder(5)), load_probes(), tmp_path, filtered=False))
    assert res["errors"] == 0 and res["leaks"] == res["cross_space_checks"]


def test_persistent_recall_failure_is_reported_separately(tmp_path):
    from eval.robust import Robust
    probes = load_probes()[:2]
    # 不分空间：每次召回都要 embed 查询（分空间时空空间会直接短路、不调 embedding）
    res = asyncio.run(run_probes(Robust(_FlakyEmbedder(2, always=True)), probes, tmp_path, filtered=False))
    assert res["errors"] == 2 * len(SPACES) and res["cross_space_checks"] == 0 and res["leaks"] == 0
