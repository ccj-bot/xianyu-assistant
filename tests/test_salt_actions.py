"""Exercise the fast destination/follow actions without live game writes."""
import copy
import time
import unittest
from unittest.mock import AsyncMock

from game_client import GameError
from salt import Field
from salt_actions import ActionFollower, destination, policy
from test_salt import snapshot


def field():
    body = snapshot()
    body['battlefield']['endTime'] = int(time.time()) + 3600
    return body


def bot(client=None, attack='none', mode='direct'):
    return ActionFollower(client, 'test', '100', '副团长',
        policy={'mode': mode, 'destination': '3,3', 'attackMode': attack})


class SaltActionsTest(unittest.IsolatedAsyncioTestCase):
    async def test_march_repeated_speedups_then_arrival_action_without_extra_reads(self):
        for attack, expected in [('building', 'war_startattackbuilding'), ('player', 'war_startbattle')]:
            client = type('Client', (), {'request': AsyncMock(return_value={})})()
            controller = bot(client, attack)
            body = field()
            body['battlefield']['buildingData']['3_3']['belongsLegionId'] = 20
            await controller.step(Field(body, '100'))
            body['battlefield']['roles']['1']['state'] = 'march'
            march = {'id': 9, 'codeId': 1, 'endTime': time.time()+100, 'to': {'x': 3, 'y': 3}}
            body['battlefield']['marches']['9'] = march
            for remaining in (100, 50, 20):
                march['endTime'] = time.time() + remaining
                controller.last_action = controller.last_speed = 0
                await controller.step(Field(body, '100'))
            body['battlefield']['roles']['1'].update(state='idle', position={'x': 3, 'y': 3})
            del body['battlefield']['marches']['9']
            body['battlefield']['roles']['3'] = {
                'codeIdV2': 3, 'legionID': 20, 'state': 'idle', 'position': {'x': 3, 'y': 3}}
            controller.last_action = 0
            await controller.step(Field(body, '100'))
            self.assertEqual([c.args[0] for c in client.request.call_args_list],
                ['war_startmarch', 'war_speedup', 'war_speedup', 'war_speedup', expected])
            self.assertNotIn('war_getbattlefieldinfo', [c.args[0] for c in client.request.call_args_list])

    async def test_unknown_action_stops_without_read_or_resend(self):
        client = type('Client', (), {'request': AsyncMock(side_effect=GameError('uncertain'))})()
        controller = bot(client)
        for _ in range(2):
            with self.assertRaises(GameError) as caught:
                await controller.step(Field(field(), '100'))
            self.assertEqual(caught.exception.kind, 'uncertain')
        self.assertEqual(client.request.await_count, 1)

    def test_player_selection_excludes_allies_other_tiles_and_busy_roles(self):
        body = field()
        roles = body['battlefield']['roles']
        roles['1'].update(position={'x': 3, 'y': 3}, group=1)
        for code, legion, group, state, position, power in [
            (3, 10, 2, 'idle', (3, 3), 1), (4, 20, 1, 'idle', (3, 3), 1),
            (5, 20, 2, 'idle', (2, 2), 1), (6, 20, 2, 'combat', (3, 3), 1),
            (7, 20, 2, 'idle', (3, 3), 100), (8, 20, 2, 'idle', (3, 3), 200)]:
            roles[str(code)] = {'codeIdV2': code, 'legionID': legion, 'group': group,
                'state': state, 'position': dict(zip(('x', 'y'), position)), 'power': power}
        controller = bot(attack='player')
        self.assertEqual(controller.decision(Field(body, '100'))[0],
            ('war_startbattle', {'battlefieldId': 'test', 'targetCodeId': 7}))
        del roles['7']; del roles['8']
        self.assertIsNone(controller.decision(Field(body, '100'))[0])

    def test_protected_own_and_destroyed_buildings_wait(self):
        for changes in ({'protectTime': time.time()+100}, {'belongsLegionId': 10}, {'hP': 0}):
            body = field()
            body['battlefield']['roles']['1']['position'] = {'x': 3, 'y': 3}
            body['battlefield']['buildingData']['3_3'].update(belongsLegionId=20)
            body['battlefield']['buildingData']['3_3'].update(changes)
            self.assertIsNone(bot(attack='building').decision(Field(body, '100'))[0])

    def test_follow_and_direct_share_destination_actions(self):
        body = field()
        self.assertEqual(bot().decision(Field(body, '100'))[0],
                         bot(mode='follow').decision(Field(body, '100'))[0])

    def test_auto_follow_chooses_building_then_player_and_resumes_following(self):
        body = field()
        body['battlefield']['roles']['1']['position'] = {'x': 3, 'y': 3}
        building = body['battlefield']['buildingData']['3_3']
        building['belongsLegionId'] = 20
        body['battlefield']['roles']['3'] = {
            'codeIdV2': 3, 'legionID': 20, 'state': 'idle', 'position': {'x': 3, 'y': 3}}
        controller = bot(attack='auto', mode='follow')
        self.assertEqual(controller.decision(Field(body, '100'))[0][0], 'war_startattackbuilding')
        building['belongsLegionId'] = 10
        self.assertEqual(controller.decision(Field(body, '100'))[0][0], 'war_startbattle')
        body['battlefield']['roles']['1']['state'] = 'combat'
        self.assertIsNone(controller.decision(Field(body, '100'))[0])
        body['battlefield']['roles']['1']['state'] = 'idle'
        body['battlefield']['marches']['8']['to'] = {'x': 4, 'y': 4}
        body['battlefield']['buildingData']['4_4'] = {'hP': 30, 'belongsLegionId': 20}
        self.assertEqual(controller.decision(Field(body, '100'))[0],
            ('war_startmarch', {'battlefieldId': 'test', 'target': {'x': 4, 'y': 4}}))
        self.assertEqual(policy({})['attackMode'], 'auto')

    def test_named_cities_require_verified_map_and_present_tile(self):
        body = field()
        body['battlefield']['buildingData']['34_10'] = {'hP': 30}
        with self.assertRaises(GameError): destination(Field(body, '100'), '高山12')
        body['battlefield'].update(mapId=8, legionWarMap=13)
        self.assertEqual(destination(Field(body, '100'), '高山12'), {'x': 34, 'y': 10})
        del body['battlefield']['buildingData']['34_10']
        with self.assertRaises(GameError): destination(Field(body, '100'), '高山12')
        self.assertEqual(policy({'mode': 'direct', 'destination': '034，10'})['destination'], '34,10')
        for value in ('高山', '9999,1', '-1,2', ''):
            with self.assertRaises(ValueError): policy({'mode': 'direct', 'destination': value})
