"""Write an audit_log row for every ORM insert, update and delete.

Rows are written in the same transaction as the change. Bulk statements
(session.execute(update(...))) bypass this hook, so do not use them for state.
"""

from sqlalchemy import event, insert, inspect

from app.models import AuditLog, ConversationMemory, ConversationTurn

# Personal data and transcript content are recorded as changed, not copied.
_REDACTED = {"name", "phone", "text", "summary", "entities", "embedding", "registration_number", "reason"}


def _plain(key, value):
    if key in _REDACTED:
        return "[redacted]"
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _changes(obj, action):
    state = inspect(obj)
    out = {}
    for attr in state.mapper.column_attrs:
        history = state.attrs[attr.key].history
        if action == "update":
            if history.added and list(history.added) != list(history.deleted):
                old = history.deleted[0] if history.deleted else None
                out[attr.key] = [_plain(attr.key, old), _plain(attr.key, history.added[0])]
        elif attr.key in state.dict:
            out[attr.key] = _plain(attr.key, state.dict[attr.key])
    return out


def _after_flush(session, _context):
    rows = []
    for action, objects in (("insert", session.new), ("update", session.dirty), ("delete", session.deleted)):
        for obj in objects:
            if isinstance(obj, AuditLog):
                continue
            # Turns and memory are append-only content; only changes to them are notable.
            if action == "insert" and isinstance(obj, (ConversationTurn, ConversationMemory)):
                continue
            changes = _changes(obj, action)
            if not changes:
                continue
            rows.append(
                {
                    "actor": session.info.get("actor", "system"),
                    "action": action,
                    "entity": obj.__tablename__,
                    "entity_id": obj.id,
                    "changes": changes,
                }
            )
    if rows:
        session.connection().execute(insert(AuditLog), rows)


def register(session_factory):
    event.listen(session_factory, "after_flush", _after_flush)
