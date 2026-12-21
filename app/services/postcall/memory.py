"""Conversation memory: one English summary per call, with a vector for semantic search.

Before a call, recent memory is read in time order (a customer's latest unresolved issue matters
more than an old conversation that merely sounds similar). Semantic search is the second tool.
"""

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Call, ConversationMemory
from app.services.postcall.embedder import Embedder

log = logging.getLogger(__name__)


def embed_or_none(embedder: Embedder | None, text: str) -> tuple[list[float] | None, str | None]:
    """A failed embedding must never lose the memory itself, so it only costs the vector."""
    if embedder is None:
        return None, None
    try:
        vector = embedder.embed(text)
        # An all-zero vector has no direction, so its cosine distance is undefined (NaN in pgvector).
        return (vector, embedder.name) if any(vector) else (None, None)
    except Exception as exc:  # model download, ONNX runtime, anything: the summary is still worth keeping
        log.warning("embedding failed (%s); saving memory without a vector", type(exc).__name__)
        return None, None


def upsert_memory(
    session: Session, call: Call, summary: str, entities: dict, embedder: Embedder | None
) -> ConversationMemory:
    """One row per call, so reprocessing a call replaces its memory instead of duplicating it."""
    vector, model = embed_or_none(embedder, summary)
    row = session.scalar(select(ConversationMemory).where(ConversationMemory.call_id == call.id))
    if row is None:
        row = ConversationMemory(customer_id=call.customer_id, call_id=call.id, summary=summary)
        session.add(row)
    row.summary, row.entities, row.embedding, row.embedding_model = summary, entities, vector, model
    return row


def recent(session: Session, customer_id: int, limit: int = 5) -> list[ConversationMemory]:
    return list(
        session.scalars(
            select(ConversationMemory)
            .where(ConversationMemory.customer_id == customer_id)
            .order_by(ConversationMemory.created_at.desc(), ConversationMemory.id.desc())
            .limit(limit)
        )
    )


def search(
    session: Session, customer_id: int, query: str, embedder: Embedder | None, k: int = 3
) -> list[tuple[ConversationMemory, float]]:
    """Nearest memories for one customer by cosine distance. An exact scan: a customer has a handful
    of rows, so an index would add nothing. Only vectors from the same model are comparable."""
    if embedder is None:
        return []
    vector = embedder.embed(query)
    if not any(vector):
        return []
    distance = ConversationMemory.embedding.cosine_distance(vector)
    rows = session.execute(
        select(ConversationMemory, distance)
        .where(
            ConversationMemory.customer_id == customer_id,
            ConversationMemory.embedding.is_not(None),
            ConversationMemory.embedding_model == embedder.name,
        )
        .order_by(distance)
        .limit(k)
    ).all()
    return [(memory, float(d)) for memory, d in rows]
