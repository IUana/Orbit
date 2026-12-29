"""Embedding。DeepSeek API 不提供 embedding，所以单独配一组 EMB_* 环境变量，接任何 OpenAI 兼容的 /embeddings 接口
（硅基流动的 bge-m3、阿里云百炼的 text-embedding-v3、本地 Ollama 都行）。向量按“模型名 + 文本”的哈希缓存在 SQLite 里。"""
import hashlib
import os

import numpy as np

from .text import tokens


def _normalize(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return (m / np.where(norms == 0, 1, norms)).astype(np.float32)


class OpenAICompatEmbedder:
    def __init__(self, model=None, api_key=None, base_url=None, *, cache=None, batch=32):
        from openai import AsyncOpenAI
        self.model = model or os.environ["EMB_MODEL_ID"]
        self.client = AsyncOpenAI(api_key=api_key or os.environ["EMB_API_KEY"],
                                  base_url=base_url or os.environ["EMB_BASE_URL"])
        self.cache, self.batch = cache, batch

    def _key(self, text):
        return hashlib.sha1(f"{self.model}\n{text}".encode("utf-8")).hexdigest()

    async def embed(self, texts: list[str], *, keep: bool = True) -> np.ndarray:
        """keep=False：只用一次的长文（一篇论文切成的几十段）不进缓存。缓存从不清理，存它们只会让记忆库越来越大。"""
        out: list = [None] * len(texts)
        missing = []
        for i, t in enumerate(texts):
            hit = self.cache.cache_get(self._key(t)) if self.cache else None
            if hit is None:
                missing.append(i)
            else:
                out[i] = hit
        for start in range(0, len(missing), self.batch):
            idx = missing[start:start + self.batch]
            resp = await self.client.embeddings.create(model=self.model, input=[texts[i] or " " for i in idx])
            for i, item in zip(idx, sorted(resp.data, key=lambda d: d.index)):
                vec = _normalize(np.asarray([item.embedding], dtype=np.float32))[0]
                out[i] = vec
                if self.cache and keep:
                    self.cache.cache_put(self._key(texts[i]), vec)
        return np.vstack(out) if out else np.zeros((0, 1), dtype=np.float32)


class HashEmbedder:
    """测试用：把词哈希进固定维度的计数向量。词重叠越多余弦越高，结果确定、不联网。"""

    def __init__(self, dim=256):
        self.dim = dim

    async def embed(self, texts: list[str], *, keep: bool = True) -> np.ndarray:
        m = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            for tok in tokens(t):
                m[i, int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16) % self.dim] += 1
        return _normalize(m)