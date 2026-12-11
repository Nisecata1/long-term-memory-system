"""Embedding model loading, fingerprinting, and CUDA-OOM-resilient text encoding."""

from __future__ import annotations

import hashlib
import sys
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from embedding_utils import (
    l2_normalize,
    load_embedding_tokenizer,
    load_sentence_embedder,
    release_cuda_cache,
)

EMBED_MAX_BATCH_SIZE = 32
EMBED_MAX_BATCH_CHARS = 16000


def _facade_attr(name: str) -> Any:
    facade = sys.modules.get("server_utils")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    raise RuntimeError(f"Runtime attribute '{name}' is unavailable; call configure_runtime() first.")


def _release_cuda_cache() -> None:
    facade = sys.modules.get("server_utils")
    hook = getattr(facade, "release_cuda_cache", None) if facade is not None else None
    if callable(hook):
        hook()
        return
    release_cuda_cache()


def resolve_embed_model_path() -> str:
    """Resolve and verify the configured local embedding model directory."""
    candidate_path: Path = _facade_attr("EMBED_MODEL_PATH")
    if not candidate_path.is_dir():
        raise RuntimeError(
            "Embedding model directory configured in settings.yaml does not exist. "
            f"Checked path: {candidate_path}."
        )
    return str(candidate_path)


def resolve_embed_device() -> str:
    """Return the configured embedding execution device (e.g. ``cuda`` or ``cpu``)."""
    return str(_facade_attr("EMBED_DEVICE"))


def build_embedding_model_fingerprint(model_path: str) -> str:
    """Build a location-independent content SHA-256 fingerprint for a local model."""
    normalized_model_path = str(model_path or "").strip()
    if not normalized_model_path:
        raise RuntimeError(
            "Embedding model path must not be empty when building embedding_model_fingerprint."
        )

    model_dir = Path(normalized_model_path)
    if not model_dir.is_dir():
        raise RuntimeError(f"Embedding model directory does not exist: {model_dir}")

    small_hash_targets = (
        "config.json",
        "config_sentence_transformers.json",
        "modules.json",
        "sentence_bert_config.json",
        "special_tokens_map.json",
        "tokenizer_config.json",
        "README.md",
        "1_Pooling/config.json",
    )
    large_hash_targets = (
        "pytorch_model.bin",
        "model.safetensors",
        "sentencepiece.bpe.model",
        "tokenizer.json",
        "colbert_linear.pt",
        "sparse_linear.pt",
    )
    sample_size = 64 * 1024
    digest = hashlib.sha256()
    hashed_any = False

    for relative_name in small_hash_targets:
        target_path = model_dir / relative_name
        if not target_path.is_file():
            continue
        hashed_any = True
        digest.update(f"small:{relative_name}:".encode())
        with target_path.open("rb") as handle:
            digest.update(handle.read())

    for relative_name in large_hash_targets:
        target_path = model_dir / relative_name
        if not target_path.is_file():
            continue
        hashed_any = True
        target_size = target_path.stat().st_size
        digest.update(f"large:{relative_name}:{target_size}:".encode())
        with target_path.open("rb") as handle:
            digest.update(handle.read(sample_size))
            if target_size > sample_size:
                tail_offset = max(target_size - sample_size, 0)
                handle.seek(tail_offset)
                digest.update(handle.read(sample_size))

    if not hashed_any:
        fallback_files = sorted(path for path in model_dir.rglob("*") if path.is_file())
        if not fallback_files:
            digest.update(b"empty-model-dir")
        else:
            for file_path in fallback_files:
                relative_posix = file_path.relative_to(model_dir).as_posix()
                digest.update(f"file:{relative_posix}:{file_path.stat().st_size}:".encode())

    return digest.hexdigest()


def _is_cuda_oom_error(error: BaseException) -> bool:
    return isinstance(error, RuntimeError) and "out of memory" in str(error).lower()


def _inference_context() -> Any:
    torch_module = sys.modules.get("torch")
    inference_mode = getattr(torch_module, "inference_mode", None)
    return inference_mode() if callable(inference_mode) else nullcontext()


def _coerce_embedding_rows(raw_embeddings: Any) -> np.ndarray:
    embeddings = np.asarray(raw_embeddings, dtype="float32")
    if embeddings.ndim == 1:
        embeddings = embeddings.reshape(1, -1)
    return embeddings


def _iter_length_balanced_batches(
    texts: list[str],
    max_batch_size: int = EMBED_MAX_BATCH_SIZE,
    max_batch_chars: int = EMBED_MAX_BATCH_CHARS,
) -> list[tuple[list[int], list[str]]]:
    indexed_texts = sorted(enumerate(texts), key=lambda item: len(item[1]))
    batches: list[tuple[list[int], list[str]]] = []
    batch_indices: list[int] = []
    batch_texts: list[str] = []
    batch_max_len = 0

    for index, text in indexed_texts:
        text_len = len(text)
        candidate_max_len = max(batch_max_len, text_len)
        padded_chars = (len(batch_indices) + 1) * candidate_max_len
        if batch_indices and (len(batch_indices) >= max_batch_size or padded_chars > max_batch_chars):
            batches.append((batch_indices, batch_texts))
            batch_indices = []
            batch_texts = []
            batch_max_len = 0
            candidate_max_len = text_len
        batch_indices.append(index)
        batch_texts.append(text)
        batch_max_len = candidate_max_len

    if batch_indices:
        batches.append((batch_indices, batch_texts))
    return batches


def _encode_chunk_with_oom_backoff(
    chunk_texts: list[str],
    embedder: Any,
    *,
    retried_single: bool = False,
) -> np.ndarray:
    try:
        with _inference_context():
            raw_embeddings = embedder.encode(
                chunk_texts,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        return _coerce_embedding_rows(raw_embeddings)
    except RuntimeError as error:
        if not _is_cuda_oom_error(error):
            raise
        _release_cuda_cache()
        if len(chunk_texts) > 1:
            midpoint = len(chunk_texts) // 2
            left = _encode_chunk_with_oom_backoff(chunk_texts[:midpoint], embedder)
            right = _encode_chunk_with_oom_backoff(chunk_texts[midpoint:], embedder)
            return np.vstack([left, right]).astype("float32")
        if not retried_single:
            return _encode_chunk_with_oom_backoff(
                chunk_texts,
                embedder,
                retried_single=True,
            )
        raise


@lru_cache(maxsize=2)
def get_embedder(model_path: str, device: str) -> Any:
    """Load and cache the sentence-transformers embedding model."""
    return load_sentence_embedder(model_path, device=device)


@lru_cache(maxsize=2)
def get_embedding_tokenizer(model_path: str) -> Any:
    """Load and cache the Hugging Face tokenizer associated with ``model_path``."""
    return load_embedding_tokenizer(model_path)


def encode_texts(texts: list[str], embedder: Any) -> np.ndarray:
    """Batch-encode strings into L2-normalized float32 embeddings."""
    text_list = list(texts)
    if not text_list:
        return _coerce_embedding_rows(
            embedder.encode(
                text_list,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        )

    if len(text_list) == 1:
        embeddings = _encode_chunk_with_oom_backoff(text_list, embedder)
        return l2_normalize(embeddings).astype("float32")

    assembled: np.ndarray | None = None
    for batch_indices, batch_texts in _iter_length_balanced_batches(text_list):
        batch_embeddings = _encode_chunk_with_oom_backoff(batch_texts, embedder)
        if assembled is None:
            assembled = np.empty(
                (len(text_list), batch_embeddings.shape[1]),
                dtype="float32",
            )
        assembled[batch_indices] = batch_embeddings

    assert assembled is not None
    return l2_normalize(assembled).astype("float32")
