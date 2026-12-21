import math

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.config import Settings
from app.db import engine
from app.models import EMBEDDING_DIM, Call, ConversationMemory, FollowUp
from app.services.postcall import memory
from app.services.postcall.embedder import FASTEMBED_MODEL, FastEmbedEmbedder, HashingEmbedder, get_embedder
from tests.postcall_helpers import finished_call, talk

H = HashingEmbedder()


def distance(a, b):
    return 1 - sum(x * y for x, y in zip(a, b, strict=True))


def test_hashing_vectors_have_the_right_shape():
    v = H.embed("customer raised a price concern")
    assert len(v) == EMBEDDING_DIM == 384
    assert math.isclose(sum(x * x for x in v), 1.0, rel_tol=1e-9)
    assert v == H.embed("customer raised a price concern")


def test_hashing_puts_shared_words_closer_together():
    price = H.embed("customer raised a price concern")
    similar = H.embed("price concern raised by customer")
    different = H.embed("asked for a callback tomorrow afternoon")
    assert distance(price, similar) < distance(price, different)


def test_hashing_is_labelled_as_not_the_real_model():
    assert H.name == "hashing-384" and H.name != FASTEMBED_MODEL


def test_embedder_selection():
    assert isinstance(get_embedder(Settings(service_token="t", embedder="hashing")), HashingEmbedder)
    assert isinstance(get_embedder(Settings(service_token="t", embedder="fastembed")), FastEmbedEmbedder)
    assert get_embedder(Settings(service_token="t", embedder="none")) is None
    with pytest.raises(ValueError):
        get_embedder(Settings(service_token="t", embedder="bert"))


def test_fastembed_does_not_load_the_model_until_used():
    assert FastEmbedEmbedder()._model is None


def test_fastembed_output_is_normalised_and_dimension_checked():
    class Fake:
        def __init__(self, n):
            self.n = n

        def embed(self, texts):
            yield [2.0] * self.n

    good = FastEmbedEmbedder()
    good._model = Fake(EMBEDDING_DIM)
    assert math.isclose(sum(x * x for x in good.embed("x")), 1.0, rel_tol=1e-9)
    bad = FastEmbedEmbedder()
    bad._model = Fake(768)
    with pytest.raises(ValueError, match="768"):
        bad.embed("x")


def test_an_unreachable_model_is_not_retried_on_every_call(monkeypatch):
    import sys
    import types

    attempts = []

    def failing(name):
        attempts.append(name)
        raise ValueError("could not download")

    monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=failing))
    embedder = FastEmbedEmbedder()
    for _ in range(3):
        with pytest.raises(Exception, match="download|unavailable"):
            embedder.embed("x")
    assert len(attempts) == 1  # the later two failed fast
    embedder._failed_at -= 301  # time passes
    with pytest.raises(ValueError):
        embedder.embed("x")
    assert len(attempts) == 2


def test_the_real_model_matches_the_column_width():
    """No download: fastembed ships a static table of its models."""
    fastembed = pytest.importorskip("fastembed")
    models = {m["model"]: m["dim"] for m in fastembed.TextEmbedding.list_supported_models()}
    assert models[FASTEMBED_MODEL] == EMBEDDING_DIM


def test_a_text_with_no_words_stores_no_vector_and_finds_nothing(session):
    assert memory.embed_or_none(H, "!!! ???") == (None, None)
    call = finished_call(session, talk("haan renew karna hai"))
    assert memory.search(session, call.customer_id, "!!!", H) == []


def test_memory_is_replaced_not_duplicated_for_the_same_call(session):
    call = finished_call(session, talk("haan"))
    memory.upsert_memory(session, call, "first summary", {"a": 1}, H)
    memory.upsert_memory(session, call, "second summary", {"a": 2}, H)
    session.commit()
    rows = session.scalars(select(ConversationMemory).where(ConversationMemory.call_id == call.id)).all()
    assert [r.summary for r in rows] == ["second summary"] and rows[0].entities == {"a": 2}


def test_search_without_an_embedder_returns_nothing(session):
    call = finished_call(session, talk("haan"))
    assert memory.search(session, call.customer_id, "anything", None) == []


# ---- migration 0003


def test_the_migration_round_trips(session):
    call = finished_call(session, talk("haan"))
    session.add(FollowUp(call_id=call.id, kind="manual_review", reason="r"))
    session.add(FollowUp(call_id=call.id, kind="escalation", reason="r"))
    call.verdict = "interested"
    session.commit()
    session.close()

    config = Config("alembic.ini")
    command.downgrade(config, "0002")
    try:
        with engine.connect() as conn:
            kinds = [r[0] for r in conn.exec_driver_sql("SELECT kind FROM follow_ups")]
        assert kinds == ["escalation"]  # the new kind cannot exist under the old constraint
    finally:
        command.upgrade(config, "head")
    assert session.scalar(select(Call.id).where(Call.id == call.id)) == call.id
