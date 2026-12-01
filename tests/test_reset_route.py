"""Verify reset routing against a disposable launch-profile index."""
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from thread_status import reset_topic
from thread_status.core import Topic


class ResetRoute(unittest.TestCase):
    def test_index_is_in_launch_home_not_the_served_profile(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            served = root / 'profiles' / 'example'
            served.mkdir(parents=True)
            constants = SimpleNamespace(get_hermes_home=lambda: served,
                                        get_routing_process_hermes_home=lambda: root,
                                        profile_name_for_home=lambda path: 'default')
            with closing(sqlite3.connect(root / 'state.db')) as store:
                store.execute('''CREATE TABLE gateway_routing (
                    scope TEXT NOT NULL DEFAULT '', session_key TEXT NOT NULL,
                    entry_json TEXT NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY (scope, session_key))''')
                store.execute("INSERT INTO gateway_routing VALUES ('', 'bad', '{', 0)")
                origin = dict(platform='telegram', profile='example', chat_id='123', thread_id='12')

                def save(transport, suspended=False):
                    entry = dict(session_id='new', origin=origin, transport_profile=transport, suspended=suspended)
                    with store:
                        store.execute("INSERT OR REPLACE INTO gateway_routing VALUES ('example', 'lane', ?, 1)",
                                      (json.dumps(entry),))

                with patch.dict(sys.modules, {'hermes_constants': constants}):
                    save('example')
                    self.assertEqual(reset_topic('telegram', 'new'), Topic('example', 'telegram', '123', '12'))
                    self.assertIsNone(reset_topic('telegram', 'old'))
                    save('another')
                    self.assertIsNone(reset_topic('telegram', 'new'))
                    save('example', suspended=True)
                    self.assertIsNone(reset_topic('telegram', 'new'))
                    self.assertFalse((served / 'state.db').exists())
