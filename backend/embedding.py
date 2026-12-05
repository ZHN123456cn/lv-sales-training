"""离线 Embedding 降级方案：字符 n-gram 哈希向量。

背景：
- 项目原向量由 Ollama qwen3-embedding:0.6b 生成（1024 维语义向量）
- 本机未装 Ollama，Chroma 默认 ONNX embedding 需从 HuggingFace 下载（网络受限）
- 为保证知识检索 API 离线可用，提供确定性哈希 embedding（1024 维）

局限：
- 非语义向量，基于字符 n-gram 重合度，检索质量低于神经网络 embedding
- 与原 qwen3 向量不兼容，不能混用；切换需整库重建

将来切换到真语义 embedding（如装了 Ollama 或换 embedding API）：
- 修改 embed_text() 实现，保持 1024 维
- 运行 backend/scripts/migrate_rag_chunks.py --rebuild 重算 rag_chunks.vector
- 注意：阈值 MIN_SCORE / EVAL_MIN_SCORE 是按哈希向量标定的，
  换模型后分数尺度完全不同，必须重跑 eval_retrieval.py 重新标定
"""
from __future__ import annotations

import hashlib
import math
import re

VECTOR_DIM = 1024


def _tokens(text: str) -> list[str]:
    """中文按字+bigram，英文按词，混合切分。"""
    text = text.lower().strip()
    tokens: list[str] = []
    # 中文字符 unigram + bigram
    cn_chars = re.findall(r"[\u4e00-\u9fff]", text)
    tokens.extend(cn_chars)
    tokens.extend("".join(pair) for pair in zip(cn_chars, cn_chars[1:]))
    # 英文/数字词
    tokens.extend(re.findall(r"[a-z0-9]+", text))
    return tokens or [text]


def tokenize(text: str) -> list[str]:
    """公开的切分入口。词法召回（BM25）与向量 embedding 共用同一套切分，
    保证两条通道看到的"词"是一致的。"""
    return _tokens(text)


def embed_text(text: str, dim: int = VECTOR_DIM) -> list[float]:
    """生成确定性的 1024 维 L2 归一化哈希向量。"""
    vec = [0.0] * dim
    for tok in _tokens(text):
        digest = hashlib.md5(tok.encode("utf-8")).digest()
        # 用 4 字节做主索引，另外 4 字节做符号位（减少碰撞偏差）
        idx = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def embed_batch(texts: list[str], dim: int = VECTOR_DIM) -> list[list[float]]:
    return [embed_text(t, dim) for t in texts]
