import unittest,asyncio,json,tempfile
from unittest.mock import Mock,patch
from storage import Store,protect
from dream_farm_registration import create_batch,advance

class RegistrationResponseTests(unittest.IsolatedAsyncioTestCase):
 async def test_http_rejection_body_keeps_identity_and_backs_off_all_regions(self):
  temp=tempfile.TemporaryDirectory();store=Store(temp.name)
  response=Mock();response.content.read=__import__('unittest.mock',fromlist=['AsyncMock']).AsyncMock(return_value=json.dumps({'success':False,'message':'您注册账号过多，请稍后再试'}).encode())
  class Context:
   async def __aenter__(self):return response
   async def __aexit__(self,*args):pass
  class Session:
   async def __aenter__(self):return self
   async def __aexit__(self,*args):pass
   def post(self,*args,**kwargs):return Context()
  class Adapter:
   auth_base='http://offline.invalid'
   def _session(self):return Session()
   async def _request(self,*args,**kwargs):return {'imageData':'data:image/png;base64,AA==','captchaId':'offline'}
  runner=Mock();runner.store=store;runner.hub.dream_login=Adapter()
  batch=create_batch(runner,{'count':20,'regionId':26501,'group':'test','requestId':'f'*32})
  with patch('dream_farm_registration.read_digits',return_value='1234'):await advance(runner,batch['id'])
  result=store.setting('dreamFarmBatch:'+batch['id'])
  self.assertEqual(result['slots'][0]['phase'],'prepared');self.assertTrue(result['enabled'])
  self.assertGreater(store.setting('dreamFarmRegistrationCooldown'),0)
  self.assertIn('过多',result['lastRegistrationMessage'])
  store.db.close();temp.cleanup()
