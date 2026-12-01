"""Read-only queries for the plugin's Hermes SQLite integration."""

import json
import logging
import sqlite3
from contextlib import closing

LOG = logging.getLogger(__name__)

# A compression rotation changes the transcript ID, not the conversation.
# A reset, branch, or delegate can also have a parent, but is a new owner.
# Read the dispatch and FIFO predicates in one SQLite snapshot: the durable
# delivery acknowledgement means admission, not that the parent ran the turn.
_PENDING = """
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


def _read(home, statement, session_id):
    try:
        uri = (home / 'state.db').absolute().as_uri() + '?mode=ro'
        # Do not initialize the database or stall turn finalization on a lock.
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
            return db.execute(statement, (session_id,)).fetchone()
    except (OSError, sqlite3.Error) as exc:
        LOG.warning('thread-status could not read Hermes state: %s', type(exc).__name__)
        return None


def pending_delegation(home, session_id):
    """True while detached work or its wake is pending; None if not verifiable."""
    row = _read(home, _PENDING, session_id)
    return bool(row[0]) if row is not None else None


def routing_entry(home, session_id):
    """Find the current route for the replacement session in the launch store."""
    row = _read(home, """
        SELECT entry_json FROM gateway_routing
        WHERE json_extract(CASE WHEN json_valid(entry_json) THEN entry_json END, '$.session_id') = ?
        LIMIT 1
    """, session_id)
    return json.loads(row[0]) if row is not None else None
