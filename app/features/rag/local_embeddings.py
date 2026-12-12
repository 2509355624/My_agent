# -*- coding: utf-8 -*-
"""本地 BGE-M3 向量模型。"""

import logging
import os
import sys
from typing import List

QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："
DEFAULT_MODEL = "BAAI/bge-m3"

log = logging.getLogger("local_embeddings")


def _local_snapshot_dirs(model_name: str) -> List[str]:
    """本机缓存里这个模型落在哪些目录（新到旧），认不出来返回 []。

    2026-12-12 站主报「重启后跑图台第一张卡好几分钟，生图队列里还看不见任务」：
    `snapshot_download` 联网失败就把异常吞了，把裸的 `BAAI/bge-small-zh-v1.5`
    交给 sentence-transformers → 它去 huggingface.co 一个文件一个文件查元数据
    → 这台机器连不上，每个文件退避重试 5 次 → 那张图在「拼工作流」里钉住几分钟，
    压根没进队列。**两份缓存（modelscope / huggingface）其实都是全的**，
    所以先在盘上认目录：认得到就绝不碰网络。
    """
    name = str(model_name or "").replace("/", "--")
    if not name:
        return []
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
    found = []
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
                # 有 config.json 才算一份能直接喂给 sentence-transformers 的快照
                if os.path.isdir(p) and os.path.isfile(
                        os.path.join(p, "config.json")):
                    found.append(p)
    found.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return found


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
