# -*- coding: utf-8 -*-
"""本地 BGE-M3 向量模型。"""

import logging
import os
import sys
from typing import List

from app.config import BASE_DIR

QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："
DEFAULT_MODEL = "BAAI/bge-m3"

log = logging.getLogger("local_embeddings")


def _local_snapshot_dirs(model_name: str) -> List[str]:
    """这个模型的本地目录（新到旧），认不出来返回 []。

    顺序 = 优先级：
    1. **项目自带的 `models/`**（2026-12-12 站主要求）：开机自启时 nano 代理
       还没开，网络一定不通，靠用户缓存目录总归是运气；把权重拷进仓库旁边的
       `models/<模型名>`（`models/` 本来就在 .gitignore 里），开机就一定能用。
    2. 再退到 `~/.cache/modelscope` / `~/.cache/huggingface` 的快照。

    2026-12-12 站主报「重启后跑图台第一张卡好几分钟，生图队列里还看不见任务」：
    `snapshot_download` 联网失败就把异常吞了，把裸的 `BAAI/bge-small-zh-v1.5`
    交给 sentence-transformers → 它去 huggingface.co 一个文件一个文件查元数据
    → 这条路走到黑，那张图在「拼工作流」里钉住几分钟，压根没进队列。
    """
    if not model_name:
        return []
    name = str(model_name).replace("/", "--")
    short = str(model_name).split("/")[-1]
    found = []

    def _usable(p):
        return (os.path.isdir(p)
                and os.path.isfile(os.path.join(p, "config.json")))

    proj = os.path.join(BASE_DIR, "models")
    if os.path.isdir(proj):
        for d in os.listdir(proj):
            p = os.path.join(proj, d)
            if not _usable(p):
                continue
            if d in (str(model_name), name, short):
                found.append(p)          # 项目自带：最高优先，顺序按 listdir 无妨

    home = os.path.expanduser("~")
    roots = []
    for env in ("MODELSCOPE_CACHE",):
        v = os.environ.get(env)
        if v:
            roots += [v, os.path.join(v, "models")]
    roots.append(os.path.join(home, ".cache", "modelscope", "models"))
    hf_home = os.environ.get("HF_HOME") or os.path.join(
        home, ".cache", "huggingface")
    roots += [os.path.join(hf_home, "hub"), hf_home]
    cached = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        # modelscope 叫 BAAI--xxx，huggingface 叫 models--BAAI--xxx
        for base in (name, "models--" + name):
            snaps = os.path.join(root, base, "snapshots")
            if not os.path.isdir(snaps):
                continue
            for d in os.listdir(snaps):
                p = os.path.join(snaps, d)
                if _usable(p):
                    cached.append(p)
    cached.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return found + cached


def _resolve_model_path(model_name: str) -> str:
    if os.path.isdir(model_name):
        return model_name
    local = _local_snapshot_dirs(model_name)
    if local:
        log.info("[LocalEmbeddings] %s 用本机缓存，不联网：%s",
                 model_name, local[0])
        return local[0]
    try:
        from modelscope import snapshot_download
        path = snapshot_download(model_name)
        if path and os.path.isdir(path):
            return path
    except Exception:
        pass
    return model_name


class LocalEmbeddings:
    def __init__(self, model_name: str = DEFAULT_MODEL, device: str | None = None,
                 batch_size: int = 16):
        from sentence_transformers import SentenceTransformer
        import torch

        if device is None:
            device = "cuda" if torch.cuda.is_available() else "cpu"
        self.device = device
        self.batch_size = batch_size

        model_path = _resolve_model_path(model_name)
        self.model = SentenceTransformer(model_path, device=device)
        print(
            f"[LocalEmbeddings] {model_name} ready on {device}, "
            f"dim={self.model.get_sentence_embedding_dimension()}",
            file=sys.stderr,
            flush=True,
        )

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        vectors = self.model.encode(
            texts,
            batch_size=self.batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=len(texts) > 8,
        )
        return vectors.astype("float32").tolist()

    def embed_query(self, text: str) -> List[float]:
        # 用**列表**形式编码（2026-11-06）：某些模型/版本下 `encode(str)` 会抛
        # `TextEncodeInput must be Union[...]`，而 `encode([str])` 一直正常
        # （embed_documents 就是这么调的）。取第 0 条即可，语义完全一样。
        try:
            vector = self.model.encode(
                [QUERY_INSTRUCTION + str(text)],
                normalize_embeddings=True,
                convert_to_numpy=True,
            )[0]
        except Exception:
            vector = self.model.encode(
                QUERY_INSTRUCTION + str(text),
                normalize_embeddings=True,
                convert_to_numpy=True,
            )
        return vector.astype("float32").tolist()
