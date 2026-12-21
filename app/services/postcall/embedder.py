"""Text to 384-dim vectors for conversation memory.

Summaries are written in English, so all-MiniLM-L6-v2 is enough. If a later model changes the
dimension, the column and every stored vector have to change with it; `embedding_model` records
which model made each vector so vectors from different models are never compared.
"""

import hashlib
import logging
import math
import re
import time
from functools import lru_cache
from typing import Protocol

from app.config import Settings
from app.models import EMBEDDING_DIM

log = logging.getLogger(__name__)
FASTEMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
RETRY_LOAD_AFTER = 300  # seconds


class Embedder(Protocol):
    name: str

    def embed(self, text: str) -> list[float]: ...


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


class FastEmbedEmbedder:
    """The real model, run locally on ONNX. The weights (about 90 MB) download on first use."""

    name = FASTEMBED_MODEL

    def __init__(self):
        self._model = None
        self._failed_at: float | None = None

    def _load(self):
        # A failed download costs about 15 seconds of retries inside fastembed. Without this, every call
        # scored while the model is unreachable would pay that, and a batch would stall for minutes.
        if self._failed_at is not None and time.monotonic() - self._failed_at < RETRY_LOAD_AFTER:
            raise RuntimeError("embedding model unavailable; will retry later")
        try:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(FASTEMBED_MODEL)
            self._failed_at = None
        except Exception:
            self._failed_at = time.monotonic()
            raise

    def embed(self, text: str) -> list[float]:
        if self._model is None:
            self._load()
        vector = [float(x) for x in next(iter(self._model.embed([text])))]
        if len(vector) != EMBEDDING_DIM:
            raise ValueError(f"model returned {len(vector)} dimensions, expected {EMBEDDING_DIM}")
        return _unit(vector)


class HashingEmbedder:
    """Deterministic bag-of-words hashing into 384 dimensions.

    For tests and offline development only. Texts that share words get nearby vectors, but it has
    no notion of meaning, so it must not be used for real retrieval.
    """

    name = "hashing-384"

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIM
        for word in re.findall(r"\w+", text.casefold()):
            digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
            slot = int.from_bytes(digest[:4], "big") % EMBEDDING_DIM
            vector[slot] += 1.0 if digest[4] % 2 else -1.0
        return _unit(vector)


@lru_cache
def _build(kind: str) -> Embedder | None:
    if kind == "fastembed":
        return FastEmbedEmbedder()
    if kind == "hashing":
        return HashingEmbedder()
    if kind == "none":
        return None
    raise ValueError("EMBEDDER must be fastembed, hashing or none")


def get_embedder(settings: Settings) -> Embedder | None:
    return _build(settings.embedder)
