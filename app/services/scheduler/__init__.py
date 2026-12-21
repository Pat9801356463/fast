"""Phase 4: decide who to call and when, hand calls to the voice worker, and clean up after them.

The voice worker's own claim step stays the last line of defence: it re-checks every gate under a row
lock and moves a call from queued to dialing exactly once. Everything here only decides what to offer it.
"""
