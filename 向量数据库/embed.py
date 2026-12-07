"""向量编码器：bge-small-zh-v1.5 + 项目原有哈希向量。

为什么要两个都留着：这个实验的唯一变量必须是 embedding，
其余（Qdrant、top_k、命中判定、题目）全部共用。否则测出来的差异
说不清是模型带来的还是流程带来的。
"""
from __future__ import annotations

import os
from pathlib import Path

# 模型已下到本地缓存；置为离线避免每次联网校验（本机 hf 直连超时）
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import numpy as np
import torch
from transformers import AutoModel, AutoTokenizer

MODEL_NAME = "BAAI/bge-small-zh-v1.5"
# bge 中文版的检索指令前缀。v1.5 官方说可省略，但实测加前缀对短问句更稳，
# 这里只加在 query 上，文档侧不加（加了反而两边不对称）。
QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："


class BgeEncoder:
    """CLS pooling + L2 归一化。bge 系列不能用 mean pooling。"""

    def __init__(self, name: str = MODEL_NAME) -> None:
        self._tok = AutoTokenizer.from_pretrained(name)
        self._model = AutoModel.from_pretrained(name)
        self._model.eval()
        self.dim = int(self._model.config.hidden_size)

    @torch.no_grad()
    def encode(self, texts: list[str], batch_size: int = 16) -> np.ndarray:
        out: list[np.ndarray] = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            enc = self._tok(
                batch, padding=True, truncation=True, max_length=512, return_tensors="pt"
            )
            hidden = self._model(**enc).last_hidden_state[:, 0]  # CLS
            vec = torch.nn.functional.normalize(hidden, p=2, dim=1)
            out.append(vec.cpu().numpy().astype(np.float32))
        return np.vstack(out) if out else np.zeros((0, self.dim), dtype=np.float32)

    def encode_query(self, query: str) -> np.ndarray:
        return self.encode([QUERY_INSTRUCTION + query])[0]


class HashEncoder:
    """项目现有实现：字符 n-gram MD5 → 1024 维。直接复用生产代码，
    不复制一份，避免"实验里的哈希"和"线上哈希"不是同一个东西。"""

    def __init__(self) -> None:
        import sys

        root = Path(__file__).resolve().parents[1]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from backend.embedding import VECTOR_DIM, embed_text

        self._embed = embed_text
        self.dim = VECTOR_DIM

    def encode(self, texts: list[str]) -> np.ndarray:
        return np.vstack([np.asarray(self._embed(t), dtype=np.float32) for t in texts])

    def encode_query(self, query: str) -> np.ndarray:
        return np.asarray(self._embed(query), dtype=np.float32)
