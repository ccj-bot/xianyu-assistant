"""Pure inventory fixtures: no accounts, filesystem assets, network or writes."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import item_state
from item_state import inspect_items, plan_item_use


def snapshot():
    return {'role': {'roleId': 42, 'items': {'123': {'itemId': 123, 'quantity': 9}},
                     'expireItems': {}, 'pack': {}}}


class InventoryTest(unittest.TestCase):
    def test_independent_providers_and_full_role_wrapper(self):
        for provider in ('cs', 'wushuang', 'dream'):
            body = snapshot()
            wrapped = inspect_items(body, provider=provider)
            self.assertEqual(wrapped, inspect_items(body['role'], provider=provider))
            self.assertEqual((wrapped['provider'], wrapped['roleId'], wrapped['status']),
                             (provider, '42', 'ok'))
            self.assertTrue(wrapped['readOnly'])
            self.assertEqual(wrapped['items'][0]['quantity'], 9)
        for provider in ('unknown', '', None, True):
            with self.assertRaises(ValueError):
                inspect_items(snapshot(), provider=provider)

    def test_missing_maps_are_unknown_and_present_empty_maps_are_known(self):
        missing = inspect_items({'roleId': 42}, provider='cs')
        self.assertEqual(missing['status'], 'unavailable')
        for source in ('items', 'expireItems', 'pack'):
            self.assertEqual(missing['sources'][source], {'state': 'missing', 'entryCount': None})
        empty = snapshot()
        empty['role']['items'] = {}
        empty = inspect_items(empty, provider='cs')
        self.assertEqual(empty['status'], 'ok')
        for source in ('items', 'expireItems', 'pack'):
            self.assertEqual(empty['sources'][source]['state'], 'ok')
            self.assertEqual(empty['sources'][source]['entryCount'], 0)
        for invalid in (None, [], True, 'secret'):
            body = {'roleId': 42, 'items': invalid}
            result = inspect_items(body, provider='dream')
            self.assertEqual(result['status'], 'unavailable')
            self.assertEqual(result['sources']['items']['state'], 'invalid')
            self.assertNotIn('secret', json.dumps(result))

    def test_missing_quantity_is_not_zero_and_zero_is_explicit(self):
        body = snapshot()
        del body['role']['items']['123']['quantity']
        row = inspect_items(body, provider='cs')['items'][0]
        self.assertIsNone(row['quantity'])
        self.assertEqual((row['quantityState'], row['status']), ('missing', 'partial'))
        body['role']['items']['123']['quantity'] = 0
        row = inspect_items(body, provider='cs')['items'][0]
        self.assertEqual((row['quantity'], row['quantityState']), (0, 'known'))
        for quantity in (None, False, True, -1, 2.0, '2', [], {}, 2 ** 256):
            body['role']['items']['123']['quantity'] = quantity
            row = inspect_items(body, provider='cs')['items'][0]
            self.assertIsNone(row['quantity'])
            self.assertEqual(row['quantityState'], 'invalid')

    def test_large_private_server_quantities_remain_exact_in_python(self):
        big = 9007199254740993
        body = snapshot()
        body['role']['items']['123']['quantity'] = big
        body['role']['pack'] = {'123': {'7': big}}
        result = inspect_items(body, provider='cs')
        self.assertEqual(result['items'][0]['quantity'], big)
        self.assertEqual(result['items'][0]['quantityState'], 'known')
        self.assertEqual(result['pack'][0]['count'], big)
        self.assertEqual(result['pack'][0]['countState'], 'known')
        self.assertEqual(plan_item_use(body, provider='cs', item_id=123,
                                     quantity=big)['availableQuantity'], big)
        # Only counts widen: IDs and timestamps remain safe integers.
        body['role']['items'] = {str(big): {'quantity': 1}}
        self.assertEqual(inspect_items(body, provider='cs')['items'], [])

    def test_identity_ambiguity_is_not_silently_selected(self):
        body = snapshot()
        body['role']['items'] = {123: {'quantity': 9}, '123': {'quantity': 10}}
        result = inspect_items(body, provider='wushuang')
        self.assertEqual(result['items'], [])
        self.assertEqual(result['status'], 'partial')
        for key in ('0123', ' 123', '-1', '1.0', 0, True, 'secret', 2 ** 53):
            body['role']['items'] = {key: {'quantity': 9}}
            self.assertEqual(inspect_items(body, provider='cs')['items'], [])
        body['role']['items'] = {'123': {'itemId': 124, 'quantity': 9}}
        row = inspect_items(body, provider='cs')['items'][0]
        self.assertIsNone(row['itemId'])
        self.assertEqual(row['status'], 'partial')
        body['role']['items'] = {'123': {'quantity': 9}}
        self.assertEqual(inspect_items(body, provider='cs')['items'][0]['itemId'], 123)

    def test_expiring_instances_are_separate_and_never_merged_into_stock(self):
        body = snapshot()
        body['role']['expireItems'] = {
            '456': {'id': 456, 'itemId': 123, 'quantity': 3, 'expire': 1790000000},
            '457': {'itemId': 123, 'quantity': 5, 'expire': 1},
        }
        result = inspect_items(body, provider='dream')
        self.assertEqual(result['items'][0]['quantity'], 9)
        self.assertEqual([row['quantity'] for row in result['expiringItems']], [3, 5])
        self.assertEqual([row['instanceId'] for row in result['expiringItems']], [456, 457])
        self.assertEqual(result['expiringItems'][1]['expireAt'], 1)
        # No host-clock interpretation: these are raw observations, not usable totals.
        self.assertEqual(result['expiringItems'][1]['status'], 'ok')
        body['role']['expireItems'] = {'456': {'id': 999, 'quantity': 1}}
        row = inspect_items(body, provider='dream')['expiringItems'][0]
        self.assertIsNone(row['instanceId'])
        self.assertIsNone(row['itemId'])
        self.assertIsNone(row['expireAt'])
        self.assertEqual(row['status'], 'partial')

    def test_pack_is_draw_history_not_item_inventory(self):
        body = snapshot()
        body['role']['pack'] = {'123': {'0': 2, '7': 0, '8': False}}
        result = inspect_items(body, provider='wushuang')
        self.assertEqual(result['sources']['pack']['kind'], 'draw_history')
        self.assertEqual(result['pack'][0], {'source': 'pack', 'packId': 123,
            'entryId': 0, 'count': 2, 'countState': 'known', 'status': 'ok'})
        self.assertEqual(result['pack'][1]['count'], 0)
        self.assertIsNone(result['pack'][2]['count'])
        self.assertEqual(result['pack'][2]['countState'], 'invalid')
        for row in result['pack']:
            self.assertNotIn('itemId', row)
            self.assertNotIn('quantity', row)
        body['role']['pack'] = {'123': {'7': 1, 7: 2}, '124': 'secret'}
        result = inspect_items(body, provider='cs')
        self.assertEqual(result['pack'], [])
        self.assertNotIn('secret', json.dumps(result))

    def test_secret_suppression_json_and_input_isolation(self):
        body = snapshot()
        body['password'] = 'credential-marker'
        body['role']['session'] = 'credential-marker'
        body['role']['items']['123'].update(ext={'expireTime': 1, 'secret': 'credential-marker'},
                                           name='credential-marker', token='credential-marker')
        before = deepcopy(body)
        result = inspect_items(body, provider='cs')
        encoded = json.dumps(result, allow_nan=False)
        self.assertNotIn('credential-marker', encoded)
        self.assertNotIn('ext', encoded)
        self.assertEqual(body, before)
        result['items'][0]['quantity'] = 999
        self.assertEqual(body, before)
        self.assertEqual(inspect_items(None, provider='cs')['status'], 'unavailable')

    def test_bounded_outputs_and_explicit_truncation(self):
        body = snapshot()
        body['role']['items'] = {i: {'quantity': 1} for i in range(1, 10)}
        body['role']['pack'] = {'123': {i: i for i in range(10)}}
        with patch.object(item_state, 'MAX_ROWS', 3), patch.object(item_state, 'MAX_ISSUES', 2):
            result = inspect_items(body, provider='cs')
        self.assertEqual(len(result['items']), 3)
        self.assertEqual(len(result['pack']), 3)
        self.assertEqual(result['sources']['items']['state'], 'truncated')
        self.assertEqual(result['sources']['pack']['state'], 'truncated')
        self.assertLessEqual(len(result['issues']), 2)


class PreviewTest(unittest.TestCase):
    def test_even_sufficient_stock_never_generates_a_consumption_command(self):
        body = snapshot()
        for provider in ('cs', 'wushuang', 'dream'):
            result = plan_item_use(body, provider=provider, item_id=123, quantity=4)
            self.assertEqual(result['availableQuantity'], 9)
            self.assertEqual(result['blocked'], ['configuration_and_use_route_unverified'])
            self.assertEqual(result['actions'], [])
            self.assertFalse(result['executable'])
            self.assertTrue(result['readOnly'])
            self.assertTrue(result['previewOnly'])

    def test_invalid_unknown_and_insufficient_stock_are_distinct(self):
        cases = [(123, 10, 'quantity_insufficient'),
                 (999, 1, 'item_not_observed'),
                 (True, 1, 'request_invalid'),
                 (123, 0, 'request_invalid'),
                 ('123', 1, 'request_invalid')]
        for item_id, count, reason in cases:
            result = plan_item_use(snapshot(), provider='cs', item_id=item_id, quantity=count)
            self.assertIn(reason, result['blocked'])
            self.assertEqual(result['actions'], [])
        body = snapshot()
        del body['role']['items']['123']['quantity']
        result = plan_item_use(body, provider='cs', item_id=123)
        self.assertIn('quantity_unverified', result['blocked'])
        self.assertIsNone(result['availableQuantity'])


if __name__ == '__main__':
    unittest.main()
