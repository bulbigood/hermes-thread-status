import json
import sqlite3
import unittest
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from thread_status import bind
from thread_status.core import State, Topic
from thread_status.state_store import compression_continues, pending_delegation


TOPIC = Topic('default', 'telegram', '123', '12')
SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, source TEXT,
                       end_reason TEXT, model_config TEXT);
CREATE TABLE async_delegations (delegation_id TEXT PRIMARY KEY, parent_session_id TEXT,
                                state TEXT, delivery_state TEXT);
CREATE TABLE session_admissions (request_id TEXT, principal_id TEXT,
                                 target_session_id TEXT, status TEXT);
"""


class Delegation(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='thread-status-')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.db = self.enterContext(closing(sqlite3.connect(self.home / 'state.db')))
        self.db.executescript(SCHEMA)
        self.hooks, self.seen = {}, []
        bind(SimpleNamespace(register_hook=self.hooks.__setitem__),
             route=lambda platform, session: TOPIC, reset_route=lambda platform, session: TOPIC,
             publish=lambda topic, state: self.seen.append(state),
             pending_work=partial(pending_delegation, self.home),
             continues=partial(compression_continues, self.home))

    def write(self, sql, *params):
        with self.db:
            self.db.execute(sql, params)

    def unit(self, uid, session='s', state='running', delivery='pending'):
        self.write('INSERT OR REPLACE INTO async_delegations VALUES (?, ?, ?, ?)',
                   uid, session, state, delivery)

    def admission(self, uid, status, *, session='s', producer='async_delegation', principal='automation:test'):
        self.write('INSERT INTO session_admissions VALUES (?, ?, ?, ?)',
                   f'["{producer}","{uid}",""]', principal, session, status)

    def fire(self, event, session='s', **kwargs):
        self.assertIsNone(self.hooks[event](platform='telegram', session_id=session, **kwargs))

    def start(self, turn, session='s'):
        self.fire('pre_llm_call', session, turn_id=turn)

    def end(self, turn, session='s', **flags):
        self.fire('on_session_end', session, turn_id=turn, completed=True, **flags)
        return self.seen[-1]

    def test_running_and_pending_results_hold_done_until_last_completion_turn(self):
        self.start('dispatch')
        self.unit('first')
        self.unit('last')
        self.assertEqual(self.end('dispatch'), State.WORKING)
        self.unit('first', state='completed', delivery='delivered')
        self.start('first-wake')
        self.assertEqual(self.end('first-wake'), State.WORKING)
        self.unit('last', state='completed')
        self.start('intervening-user-turn')
        self.assertEqual(self.end('intervening-user-turn'), State.WORKING)
        self.unit('last', state='completed', delivery='delivered')
        self.admission('last', 'queued')
        self.start('another-user-turn')
        self.assertEqual(self.end('another-user-turn'), State.WORKING)
        self.write("UPDATE session_admissions SET status = 'started'")
        self.start('last-wake')
        self.assertEqual(self.end('last-wake'), State.DONE)
        self.assertNotIn(State.DONE, self.seen[:-1])

    def test_reset_ignores_old_owner_and_late_hooks(self):
        self.start('dispatch')
        self.unit('first')
        self.assertEqual(self.end('dispatch'), State.WORKING)
        self.fire('on_session_reset', 'new', old_session_id='s')
        self.assertEqual(self.seen[-1], State.FRESH)
        self.unit('first', state='completed', delivery='delivered')
        self.admission('first', 'queued')
        self.start('late-wake')
        self.end('late-wake')
        self.assertEqual(self.seen[-1], State.FRESH)
        self.start('new-turn', 'new')
        self.assertEqual(self.end('new-turn', 'new'), State.DONE)

    def test_profile_and_session_scoping(self):
        self.unit('elsewhere', session='other')
        self.admission('elsewhere', 'queued', session='other')
        self.admission('watch', 'queued', producer='completion')
        self.admission('human', 'queued', principal='telegram:test')
        self.assertIs(pending_delegation(self.home, 's'), False)
        self.unit('owned')
        with TemporaryDirectory(prefix='thread-status-other-') as other:
            other = Path(other)
            with closing(sqlite3.connect(other / 'state.db')) as db:
                db.executescript(SCHEMA)
            self.assertIs(pending_delegation(other, 's'), False)
        self.assertIs(pending_delegation(self.home, 's'), True)

    def test_compression_keeps_ownership_but_forks_do_not(self):
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 's', None, 'telegram', 'compression', None)
        for child, source, model in [('tip', 'telegram', None), ('reset', 'telegram', '{"_reset_from":"s"}'),
                                     ('branch', 'telegram', '{"_branched_from":"s"}'),
                                     ('child', 'subagent', None)]:
            self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', child, 's', source, None, model)
        self.unit('owned')
        self.assertIs(pending_delegation(self.home, 'tip'), True)
        for fork in ('reset', 'branch', 'child'):
            with self.subTest(fork=fork):
                self.assertIs(pending_delegation(self.home, fork), False)
        self.unit('owned', state='completed', delivery='delivered')
        self.admission('owned', 'queued')
        self.assertIs(pending_delegation(self.home, 'tip'), True)
        self.assertIs(pending_delegation(self.home, 'reset'), False)

    def test_completion_turn_can_finish_after_a_verified_compression_rotation(self):
        self.start('dispatch')
        self.unit('unit')
        self.assertEqual(self.end('dispatch'), State.WORKING)
        self.unit('unit', state='completed', delivery='delivered')
        self.start('wake')
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 's', None, 'telegram', 'compression', None)
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 'tip', 's', 'telegram', None, None)
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 'fork', 's', 'telegram', None, '{"_reset_from":"s"}')
        self.assertEqual(self.end('different-turn', 'tip'), State.WORKING)
        self.assertEqual(self.end('wake', 'fork'), State.WORKING)
        self.assertEqual(self.end('wake', 'tip'), State.DONE)

    def test_reset_fences_late_end_from_the_compression_lineage(self):
        self.start('wake')
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 's', None, 'telegram', 'compression', None)
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 'tip', 's', 'telegram', None, None)
        self.fire('on_session_reset', 'new', old_session_id='tip')
        self.assertEqual(self.end('wake', 'tip'), State.FRESH)
        self.assertEqual(self.end('wake', 's'), State.FRESH)
        self.start('late-llm', 's')
        self.assertEqual(self.seen[-1], State.FRESH)

    def test_promised_retries_hold_done_through_claim_and_final_delivery(self):
        self.write('CREATE TABLE resumable_subagents (subagent_id TEXT PRIMARY KEY, state TEXT, record_json TEXT)')
        self.unit('unit', state='error', delivery='delivered')

        def resume(state, **details):
            self.write('INSERT OR REPLACE INTO resumable_subagents VALUES (?, ?, ?)',
                       'child', state, json.dumps(dict(unit_id='unit', **details)))

        resume('resumable')  # Manual only.
        self.assertFalse(pending_delegation(self.home, 's'))
        for state, details in [('resumable', {}), ('expired', {}), ('claimed', {'auto_claim': 's'})]:
            with self.subTest(state=state):
                resume(state, auto_promised=True, **details)
                self.start(state)
                self.assertEqual(self.end(state), State.WORKING)
                self.assertFalse(pending_delegation(self.home, 'unrelated'))
        resume('resumable', auto_promised=False)  # Parent cancels the promise.
        self.start('cancelled')
        self.assertEqual(self.end('cancelled'), State.DONE)
        resume('expired', auto_promised=True, auto_gave_up='retry limit')
        self.unit('report', state='error', delivery='pending')
        self.start('report-pending')
        self.assertEqual(self.end('report-pending'), State.WORKING)
        self.unit('report', state='error', delivery='delivered')
        self.admission('report', 'started')
        self.start('report-delivered')
        self.assertEqual(self.end('report-delivered'), State.DONE)

    def test_auto_claim_still_holds_working_when_original_unit_is_pruned(self):
        self.write('CREATE TABLE resumable_subagents (subagent_id TEXT PRIMARY KEY, state TEXT, record_json TEXT)')
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 's', None, 'telegram', 'compression', None)
        self.write('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', 'tip', 's', 'telegram', None, None)
        self.unit('original', state='error', delivery='delivered')
        claim = json.dumps(dict(unit_id='original', auto_claim='s', auto_promised=True))
        self.write('INSERT INTO resumable_subagents VALUES (?, ?, ?)', 'child', 'claimed', claim)
        self.write("DELETE FROM async_delegations WHERE delegation_id = 'original'")
        self.start('while-claimed', 'tip')
        self.assertEqual(self.end('while-claimed', 'tip'), State.WORKING)
        self.assertIs(pending_delegation(self.home, 'unrelated'), False)

        self.unit('retry', session='tip')
        self.write("UPDATE resumable_subagents SET state = 'running', record_json = json_remove(record_json, '$.auto_claim')")
        self.start('retry-dispatched', 'tip')
        self.assertEqual(self.end('retry-dispatched', 'tip'), State.WORKING)
        self.unit('retry', session='tip', state='completed', delivery='delivered')
        self.start('retry-handled', 'tip')
        self.assertEqual(self.end('retry-handled', 'tip'), State.DONE)

    def test_pruned_retry_waits_after_transient_dispatch_refusal(self):
        self.write('CREATE TABLE resumable_subagents (subagent_id TEXT PRIMARY KEY, state TEXT, record_json TEXT)')
        self.unit('original', state='error', delivery='delivered')
        claim = json.dumps(dict(unit_id='original', owners=['s'], auto_claim='s', auto_promised=True))
        self.write('INSERT INTO resumable_subagents VALUES (?, ?, ?)', 'child', 'claimed', claim)
        self.write("DELETE FROM async_delegations WHERE delegation_id = 'original'")
        self.write("UPDATE resumable_subagents SET state = 'resumable', record_json = json_remove(record_json, '$.auto_claim')")
        self.start('dispatch-refused')
        self.assertEqual(self.end('dispatch-refused'), State.WORKING)
        self.assertIs(pending_delegation(self.home, 'unrelated'), False)
        for release in ("json_set(record_json, '$.auto_gave_up', 'no route')",
                        "json_remove(record_json, '$.auto_promised')"):
            with self.subTest(release=release):
                self.write(f'UPDATE resumable_subagents SET record_json = {release}')
                self.assertIs(pending_delegation(self.home, 's'), False)
                self.write("UPDATE resumable_subagents SET record_json = json_remove(json_set(record_json, '$.auto_promised', 1), '$.auto_gave_up')")
                self.assertIs(pending_delegation(self.home, 's'), True)

    def test_stopped_and_failed_keep_priority(self):
        self.unit('running')
        self.start('interrupted')
        self.assertEqual(self.end('interrupted', interrupted=True), State.STOPPED)
        self.start('failed')
        self.assertEqual(self.end('failed', failed=True), State.FAILED)

    def test_dropped_result_does_not_block_a_later_success(self):
        self.unit('dropped', state='error', delivery='dropped')
        self.start('unrelated')
        self.assertEqual(self.end('unrelated'), State.DONE)

    def test_unavailable_ledger_never_creates_store_or_reports_done(self):
        missing = self.home / 'missing'
        self.start('turn')
        self.write('DROP TABLE async_delegations')
        with self.assertLogs('thread_status.state_store', level='WARNING'):
            self.assertEqual(self.end('turn'), State.UNKNOWN)
            self.assertIsNone(pending_delegation(missing, 's'))
        self.assertFalse(missing.exists())
