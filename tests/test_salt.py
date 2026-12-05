import copy
import asyncio
import unittest
from game_client import GameError
from protocol import encode,decode
from salt import Field,Follower,formation,salt_credentials,SALT_WRITE,SaltClient


def snapshot():
    return {'battlefieldId':'test','roleCodeId':1,'roleMap':{
        '100':{'cId':1,'n':'小号'},'200':{'cId':2,'n':'副团长'}},
        'battlefield':{'id':'test','state':'started','endTime':2000,
        'roles':{'1':{'codeIdV2':1,'name':'a','legionID':10,'state':'idle','position':{'x':1,'y':1}},
                 '2':{'codeIdV2':2,'name':'b','legionID':10,'state':'march','position':{'x':2,'y':2}}},
        'marches':{'8':{'id':8,'codeId':2,'to':{'x':3,'y':3},'endTime':1050}},
        'buildingData':{'3_3':{'hP':30,'belongsLegionId':10}},
        'constant':{'MoveTimeLowerLimit':10}}}


class SaltTest(unittest.TestCase):
    def test_follows_destination_and_validates_same_club(self):
        body=snapshot();field=Field(body,'100');bot=Follower(None,'test','100','副团长')
        action,note=bot.decision(field,1000)
        self.assertEqual(action,('war_startmarch',{'battlefieldId':'test','target':{'x':3,'y':3}}))
        body['battlefield']['roles']['2']['legionID']=11
        with self.assertRaises(GameError):bot.decision(Field(body,'100'),1000)

    def test_no_commands_in_combat_death_or_finished_field(self):
        bot=Follower(None,'test','100','副团长')
        for state in ('combat','die','over','resurrect','watching'):
            body=snapshot();body['battlefield']['roles']['1']['state']=state
            self.assertIsNone(bot.decision(Field(body,'100'),1000)[0])
        body=snapshot();body['battlefield']['endTime']=999
        self.assertIsNone(bot.decision(Field(body,'100'),1000)[0])
        self.assertNotIn('war_resurrect',SALT_WRITE)

    def test_speed_only_actual_own_march_above_minimum(self):
        body=snapshot();body['battlefield']['roles']['1']['state']='march'
        body['battlefield']['marches']['9']={'id':9,'codeId':1,'endTime':1020,'to':{'x':3,'y':3}}
        bot=Follower(None,'test','100','副团长')
        self.assertEqual(bot.decision(Field(body,'100'),1000)[0][1]['marchId'],9)
        self.assertIsNone(bot.decision(Field(body,'100'),1011)[0])

    def test_formation_serializes_with_target_codec(self):
        team=formation({'role':{'battleTeam':{'0':{'heroId':101},'1':None}}})
        self.assertEqual(decode(encode(team))['battleTeam'],{'0':101})

    def test_endpoint_never_forwards_secret_in_destination_query(self):
        with self.assertRaises(GameError):salt_credentials({'extras':{}},{'battlefieldId':'x','domainName':'ws://example.com/agent?evil=1'})
        cred=salt_credentials({'extras':{'lang':'chinese'}},{'battlefieldId':'x','sid':'war:x','domainName':'ws://example.com:6557/agent'})
        self.assertEqual(cred['extras']['sid2'],'war:x')


class SaltBroadcastTest(unittest.IsolatedAsyncioTestCase):
    async def test_other_actor_or_explicit_wrong_sequence_cannot_acknowledge(self):
        client=SaltClient({})
        client.self_code=1
        future=asyncio.get_running_loop().create_future()
        client.pending[7]=future
        client.broadcast_pending[7]=('war_startmarch','test')
        body={'roleCodeId':2,'battlefieldId':'test'}
        client.on_message('war_startmarchresp',body,{'seq':50,'code':0})
        self.assertFalse(future.done())
        body['roleCodeId']=1
        client.on_message('war_startmarchresp',body,{'seq':51,'resp':99,'code':0})
        self.assertFalse(future.done())
        body['battlefieldId']='other'
        client.on_message('war_startmarchresp',body,{'seq':52,'code':0})
        self.assertFalse(future.done())
        body['battlefieldId']='test'
        client.on_message('war_startmarchresp',body,{'seq':53,'code':0})
        self.assertEqual((await future)['code'],0)
