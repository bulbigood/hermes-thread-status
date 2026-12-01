"""Read-only queries for the plugin's Hermes SQLite integration."""

import json
import logging
import sqlite3
from contextlib import closing

LOG = logging.getLogger(__name__)

# A compression rotation changes the transcript ID, not the conversation.
# A reset, branch, or delegate can also have a parent, but is a new owner.
_OWNERS = """
WITH RECURSIVE owners(id) AS (
    VALUES (?)
    UNION
    SELECT parent.id
    FROM owners
    JOIN sessions AS child ON child.id = owners.id
    JOIN sessions AS parent ON parent.id = child.parent_session_id
    WHERE parent.end_reason = 'compression'
      AND COALESCE(child.source, '') NOT IN ('subagent', 'tool')
      AND json_extract(child.model_config, '$._reset_from') IS NOT parent.id
      AND json_extract(child.model_config, '$._branched_from') IS NOT parent.id
      AND json_extract(child.model_config, '$._delegate_from') IS NOT parent.id
)
"""

# The durable delivery acknowledgement means admission, not that the parent
# ran the turn. All predicates run in the same SQLite snapshot.
_PENDING = _OWNERS + """
SELECT EXISTS (
    SELECT 1 FROM async_delegations
    WHERE parent_session_id IN (SELECT id FROM owners)
      AND (state = 'running' OR delivery_state = 'pending')
) OR EXISTS (
    SELECT 1 FROM session_admissions
    WHERE target_session_id IN (SELECT id FROM owners)
      AND status = 'queued'
      AND principal_id LIKE 'automation:%'
      AND instr(request_id, '["async_delegation",') = 1
)
"""

# Hermes can mark a unit delivered without offering a wake if it promises an
# automatic resume. An expired promise is still owed until Hermes reports
# giving up; a manual-only resume is not. A dispatched retry has a ledger row.
# An automatic claim names the parent directly: the old unit can be pruned
# after the claim and before the retry writes its own dispatch row.
# If dispatch is refused, Hermes drops the claim but retains the owner list.
_PROMISED = """
OR EXISTS (
    SELECT 1 FROM resumable_subagents AS child
    LEFT JOIN async_delegations AS unit ON unit.delegation_id = json_extract(child.record_json, '$.unit_id')
    WHERE json_extract(child.record_json, '$.auto_promised')
      AND json_extract(child.record_json, '$.auto_gave_up') IS NULL
      AND ((child.state IN ('resumable', 'expired') AND (
                unit.parent_session_id IN (SELECT id FROM owners)
                OR (unit.delegation_id IS NULL AND EXISTS (
                    SELECT 1 FROM json_each(child.record_json, '$.owners') AS owner
                    WHERE owner.value IN (SELECT id FROM owners)
                ))
           ))
           OR (child.state = 'claimed' AND json_extract(child.record_json, '$.auto_claim') IN (SELECT id FROM owners)))
)
"""


def _read(home, query):
    try:
        uri = (home / 'state.db').absolute().as_uri() + '?mode=ro'
        # Do not initialize the database or stall turn finalization on a lock.
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
            return query(db)
    except (OSError, sqlite3.Error) as exc:
        LOG.warning('thread-status could not read Hermes state: %s', type(exc).__name__)
        return None


def pending_delegation(home, session_id):
    """True while detached work or its wake is pending; None if not verifiable."""
    def query(db):
        # v0.22.5 predates auto-resume. Inspect the optional table and query
        # the data in a single transaction, not in two successive snapshots.
        db.execute('BEGIN')
        has_resume = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resumable_subagents'").fetchone()
        return bool(db.execute(_PENDING + (_PROMISED if has_resume else ''), (session_id,)).fetchone()[0])
    return _read(home, query)


def compression_continues(home, previous, current):
    """Match forward across persisted compression edges only."""
    sql = _OWNERS + 'SELECT EXISTS (SELECT 1 FROM owners WHERE id = ?)'
    return bool(_read(home, lambda db: db.execute(sql, (current, previous)).fetchone()[0]))


def routing_entry(home, session_id):
    """Find the current route for the replacement session in the launch store."""
    sql = """
        SELECT entry_json FROM gateway_routing
        WHERE json_extract(CASE WHEN json_valid(entry_json) THEN entry_json END, '$.session_id') = ?
        LIMIT 1
    """
    row = _read(home, lambda db: db.execute(sql, (session_id,)).fetchone())
    return json.loads(row[0]) if row is not None else None
