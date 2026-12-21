"""FastAPI dependencies for the analysis LLM and the embedder, so tests can swap them."""

from functools import lru_cache

from app.config import get_settings
from app.services.postcall.embedder import Embedder, get_embedder
from app.services.postcall.llm import LLMClient, build_llm


@lru_cache
def _llm() -> LLMClient | None:
    return build_llm(get_settings())


def get_llm() -> LLMClient | None:
    return _llm()


def get_embedding_model() -> Embedder | None:
    return get_embedder(get_settings())
