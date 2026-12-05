"""Selection metadata must survive normalization and remain authoritative."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client import GameError, role_summary
from session_hub import SessionHub


class SelectedIdentityTest(unittest.TestCase):
    def setUp(self):
        self.hub = SessionHub()
        self.credentials = {
            'url': 'ws://202.189.8.250:28080/agent', 'roleToken': 'fixture-token',
            'sessionProvider': 'dream', 'serverId': 1027001, 'expectedRoleId': 42,
            'authDefaultServerId': 27001, 'regionId': 27001,
            'baseUrl': 'http://202.189.8.250:28080', 'signing': True,
            'auth': {'account': 'fixture-user', 'authTicket': 'fixture-ticket', 'serverId': 27001},
        }

    def test_complete_slot_and_original_auth_default_survive(self):
        normalized, _ = self.hub.prepare_session(self.credentials, 'dream')
        self.assertEqual(normalized['serverId'], 1027001)
        self.assertEqual(normalized['authDefaultServerId'], 27001)
        self.assertEqual(normalized['expectedRoleId'], 42)
        self.assertEqual(normalized['auth']['serverId'], 27001)

    def test_bad_metadata_rejected_before_connection(self):
        for update in ({'expectedRoleId': True}, {'expectedRoleId': 'x'},
                       {'serverId': 0}, {'authDefaultServerId': 27002},
                       {'expectedRoleId': None}, {'auth': None}):
            with self.subTest(update=update), self.assertRaises((ValueError, GameError)):
                self.hub.prepare_session({**deepcopy(self.credentials), **update}, 'dream')

    def test_role_probe_checks_expected_role_even_without_returned_server(self):
        summary = role_summary({'role': {'roleId': 42, 'name': 'fixture'}}, self.credentials)
        self.assertEqual(summary['roleId'], '42')
        self.assertEqual(summary['serverId'], 1027001)
        for role in ({'roleId': 43}, {'roleId': 42, 'serverId': 27001}):
            with self.subTest(role=role), self.assertRaises(GameError):
                role_summary({'role': role}, self.credentials)


if __name__ == '__main__':
    unittest.main()
