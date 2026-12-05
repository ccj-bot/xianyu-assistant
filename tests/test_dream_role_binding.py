import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from game_client import GameError
from session_hub import account_session
from dream_points import PointShop
from feature_run import execute_feature


class RoleBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_role_can_query_point_shop_without_relogin(self):
        credentials = {'sessionProvider': 'dream', 'serverId': 27001, 'roleToken': 'offline'}
        bound = account_session(credentials, {'roleId': '22', 'serverId': 27001})
        self.assertEqual(bound['expectedRoleId'], 22)
        self.assertNotIn('expectedRoleId', credentials)
        shop = PointShop(SimpleNamespace(credentials=bound))
        shop.http = AsyncMock(side_effect=[{'token': 'fixture'}, {'balance': 800}])
        query, balance = await shop.context()
        self.assertEqual(balance['balance'], 800)
        self.assertIn('roleId=22', query)
        self.assertEqual(shop.http.call_args_list[0].args[1]['roleId'], 22)

    async def test_conflicting_role_or_region_never_rebinds(self):
        for extra in ({'serverId': 26501}, {'expectedRoleId': 23}, {'expectedRoleId': True}):
            with self.subTest(extra=extra), self.assertRaises(GameError):
                account_session({'sessionProvider': 'dream', 'serverId': 27001, **extra},
                                {'serverId': 27001, 'roleId': '22'})

    async def test_program_bug_before_dispatch_is_not_unknown_game_write(self):
        run = Mock()
        run.held.return_value = False
        await execute_feature(run, AsyncMock(side_effect=KeyError('expectedRoleId')))
        self.assertEqual(run.finish.call_args.args[0], 'failed')
        self.assertEqual(run.finish.call_args.args[2], 'internal_error')
        run.publish.assert_called_once_with(errorType='KeyError')

    async def test_error_after_dispatch_still_requires_receipt_reconciliation(self):
        run = Mock()
        run.held.return_value = True
        await execute_feature(run, AsyncMock(side_effect=ValueError('private response details')))
        self.assertEqual(run.finish.call_args.args[0], 'uncertain')
        self.assertEqual(run.finish.call_args.args[2], 'uncertain')
        self.assertNotIn('private response', str(run.mock_calls))
