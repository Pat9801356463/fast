from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import get_api_session, require_service_token
from app.models import Customer
from app.schemas import MemoryHit, MemoryOut, MemorySearchIn
from app.services.postcall import memory
from app.services.postcall.embedder import Embedder
from app.services.postcall.providers import get_embedding_model

router = APIRouter(prefix="/memory", tags=["memory"], dependencies=[Depends(require_service_token)])


@router.post("/search", response_model=list[MemoryHit])
def search(
    body: MemorySearchIn,
    session: Session = Depends(get_api_session),
    embedder: Embedder | None = Depends(get_embedding_model),
):
    """Semantic search over one customer's call summaries."""
    if session.get(Customer, body.customer_id) is None:
        raise HTTPException(404, "customer not found")
    if embedder is None:
        raise HTTPException(503, "EMBEDDER is none; semantic search is off")
    hits = memory.search(session, body.customer_id, body.query, embedder, body.k)
    return [MemoryHit(**MemoryOut.model_validate(m).model_dump(), distance=d) for m, d in hits]


@router.get("/{customer_id}", response_model=list[MemoryOut])
def recent(customer_id: int, limit: int = Query(5, ge=1, le=20), session: Session = Depends(get_api_session)):
    """A customer's latest call summaries, newest first."""
    if session.get(Customer, customer_id) is None:
        raise HTTPException(404, "customer not found")
    return memory.recent(session, customer_id, limit)
