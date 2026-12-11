from __future__ import annotations

import gc
import os
from pathlib import Path
from typing import Any

import numpy as np

SentenceTransformer: Any
AutoTokenizer: Any

try:
    from sentence_transformers import SentenceTransformer
except Exception:
    SentenceTransformer = None

try:
    from transformers import AutoTokenizer
except Exception:
    AutoTokenizer = None


# Detect whether CUDA is available so the embedder can choose a sane default device.
def torch_cuda_available() -> bool:
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:
        return False


# Release unused CUDA allocator cache blocks back to the OS driver.
def release_cuda_cache() -> None:
    if not torch_cuda_available():
        return
    try:
        import torch

        gc.collect()
        torch.cuda.empty_cache()
    except Exception:
        pass


# Normalize embedding vectors so FAISS inner-product search behaves like cosine similarity.
def l2_normalize(x: np.ndarray) -> np.ndarray:
    arr = np.asarray(x, dtype="float32")
    eps = 1e-12
    norms = np.sqrt((arr * arr).sum(axis=1, keepdims=True))
    norms = np.maximum(norms, eps)
    return arr / norms


# Load a local sentence-transformers model directory for embedding generation.
def load_sentence_embedder(model_path: str, device: str | None = None) -> Any:
    if SentenceTransformer is None:
        raise RuntimeError("sentence-transformers is not installed in the current environment.")

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    resolved_path = Path(str(model_path or "").strip())
    if not resolved_path.is_dir():
        raise FileNotFoundError(f"Embedding model directory does not exist: {resolved_path}")

    resolved_device = device or ("cuda" if torch_cuda_available() else "cpu")
    device_kind = str(resolved_device).split(":", 1)[0].strip().lower()
    if device_kind == "cuda":
        try:
            import torch

            return SentenceTransformer(
                str(resolved_path),
                device=resolved_device,
                model_kwargs={"torch_dtype": torch.float16},
            )
        except TypeError:
            pass
    return SentenceTransformer(str(resolved_path), device=resolved_device)


# 只加载当前 embedding 模型的 tokenizer，供对话切片使用，避免为切片提前加载完整权重。
def load_embedding_tokenizer(model_path: str) -> Any:
    if AutoTokenizer is None:
        raise RuntimeError("transformers is not installed in the current environment.")

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    resolved_path = Path(str(model_path or "").strip())
    if not resolved_path.is_dir():
        raise FileNotFoundError(f"Embedding model directory does not exist: {resolved_path}")
    return AutoTokenizer.from_pretrained(str(resolved_path), local_files_only=True)
