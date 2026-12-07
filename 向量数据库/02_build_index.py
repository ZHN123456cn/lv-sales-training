"""建 Qdrant 索引：哈希向量与 bge 向量各建一个 collection。

为什么用本地嵌入式而不是 Docker：本机 Docker daemon 没起，
而 Qdrant 的 local 模式跑的是同一套 Rust 内核（同一份 HNSW 实现），
对"索引参数怎么影响召回"的实验没有区别。真要压测多副本再上容器。
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from embed import BgeEncoder, HashEncoder

HERE = Path(__file__).parent
DATA = HERE / "data"
CHUNKS = DATA / "chunks.jsonl"
QDRANT_PATH = DATA / "qdrant"


def load_chunks() -> list[dict]:
    return [json.loads(line) for line in CHUNKS.read_text(encoding="utf-8").splitlines() if line]


def build(name: str, encoder, chunks: list[dict], client: QdrantClient,
          with_heading: bool) -> None:
    if client.collection_exists(name):
        client.delete_collection(name)
    client.create_collection(
        collection_name=name,
        # cosine：编码器已 L2 归一化，余弦与点积等价，但 cosine 让分数含义更直观
        vectors_config=VectorParams(size=encoder.dim, distance=Distance.COSINE),
    )
    # 文档侧编码什么文本，是一个独立变量：
    #   生产侧只编码 content（见 migrate_rag_chunks.py 的 embed_text(c["content"])），
    #   但产品名在 heading 里，拼上去理论上能救"Capucines 有什么特别"这类查询。
    # 不把它固定成两格分别跑，就说不清收益来自 embedding 还是来自多喂了标题。
    texts = [
        f"{c['heading']}\n{c['content']}" if with_heading else c["content"]
        for c in chunks
    ]
    vecs = encoder.encode(texts)
    client.upsert(
        collection_name=name,
        points=[
            PointStruct(
                id=i,
                vector=vecs[i].tolist(),
                payload={k: c[k] for k in ("chunk_id", "source", "heading", "category", "content")},
            )
            for i, c in enumerate(chunks)
        ],
    )
    info = client.get_collection(name)
    print(f"[{name}] dim={encoder.dim} points={info.points_count} status={info.status}")


def main() -> None:
    chunks = load_chunks()
    if QDRANT_PATH.exists():
        shutil.rmtree(QDRANT_PATH)  # 每次重建，避免旧向量混进新实验
    client = QdrantClient(path=str(QDRANT_PATH))

    # 四格：编码器 × 文档文本。前两格回答"换模型值不值"，
    # 后两格回答"要不要把标题拼进向量"。
    build("hash_content", HashEncoder(), chunks, client, with_heading=False)
    build("hash_head", HashEncoder(), chunks, client, with_heading=True)
    build("bge_content", BgeEncoder(), chunks, client, with_heading=False)
    build("bge_head", BgeEncoder(), chunks, client, with_heading=True)
    print(f"索引目录: {QDRANT_PATH}")


if __name__ == "__main__":
    main()
