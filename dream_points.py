"""Existing in-game points only: quote an available gift, order, bind delivery."""
import json
from urllib.parse import urlencode
import aiohttp
from feature_run import FeatureStop

BASE='http://202.189.8.250:29999'
PRICES={911001:6,941008:46,911007:18,911010:18,931003:288}

def select_gift(items,reason,balance,budget,reserve):
 priorities=(941008,911010,911001) if '金币不足' in reason else (911007,941008,911001)
 for goods in priorities:
  candidates=[x for x in items if x.get('goodsId')==goods]
  if len(candidates)!=1:continue
  item=candidates[0];price=item.get('price')
  if type(price) is not int or price!=PRICES[goods] or price>budget or balance-price<reserve:continue
  if item.get('soldOut') or item.get('disabled') or item.get('enabled') is False:continue
  if item.get('limitCount',0)>0 and item.get('leftBuyNum',0)<=0:continue
  if item.get('paymentMode')!='points' or type(item.get('rewards')) is not list:continue
  if not all(r.get('type') in (1,2,3) and type(r.get('value')) is int and r['value']>0 for r in item['rewards']):continue
  return item
 return None

def reward_key(rows):return sorted((r['type'],r.get('itemId',0),r['value']) for r in rows)
def mail_rewards(mail):return [{'type':int(r['type']),'itemId':int(r['id']),'value':int(r['num'])} for r in mail.get('attachments',[])]

class PointShop:
 def __init__(self,client):self.client=client;self.token=None
 async def http(self,path,payload=None):
  headers={'Content-Type':'application/json','Origin':BASE}
  if self.token:headers['X-XY-Pay-Token']=self.token
  async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
   async with s.request('POST' if payload is not None else 'GET',BASE+path,json=payload,headers=headers,allow_redirects=False) as r:
    if r.status!=200:raise FeatureStop('points_unavailable')
    chunks=[];size=0
    async for chunk in r.content.iter_chunked(65536):
     size+=len(chunk)
     if size>2000000:raise FeatureStop('points_unavailable')
     chunks.append(chunk)
    raw=b''.join(chunks)
    if len(raw)>2000000:raise FeatureStop('points_unavailable')
    body=json.loads(raw)
  if body.get('success') is not True:raise FeatureStop('points_unavailable')
  return body
 async def context(self):
  c=self.client.credentials;rid=c['expectedRoleId'];sid=c['serverId']
  if self.token is None:
   auth=await self.http('/xy-pay-center/api/authorize',{'roleId':int(rid),'roleToken':c['roleToken'],'serverId':sid});self.token=auth['token']
  query='?'+urlencode({'roleId':rid,'serverId':sid})
  return query,await self.http('/xy-pay-center/api/balance'+query)
 async def quote(self,reason,budget,reserve):
  query,balance=await self.context();shop=await self.http('/xy-pay-center/api/shop'+query)
  return select_gift(shop['items'],reason,balance['balance'],budget,reserve)
 async def order(self,params):
  query,before=await self.context();shop=await self.http('/xy-pay-center/api/shop'+query)
  found=[x for x in shop['items'] if x['id']==params['shopId'] and x['goodsId']==params['goodsId']]
  if len(found)!=1:raise FeatureStop('points_unavailable')
  item=found[0]
  if (params['price']!=item['price'] or item['price']!=PRICES.get(item['goodsId']) or before['balance']-item['price']<params['reserve']):raise FeatureStop('points_unavailable')
  old_ids={m['id'] for m in (await self.client.request('mail_getlist',{'lastId':0,'size':60,'category':[0,4,5]}))['list']}
  c=self.client.credentials;payload={k:item[k] for k in ('type','goodsId','price','name')}
  payload.update(roleId=int(c['expectedRoleId']),serverId=c['serverId'],token=self.token,shopId=item['id'],activityId=item.get('activityId',0),orderKey=params['orderKey'],paymentMode='points')
  receipt=await self.http('/xy-pay-center/api/buy',payload)
  after=await self.http('/xy-pay-center/api/balance'+query)
  deliveries=[m for m in (await self.client.request('mail_getlist',{'lastId':0,'size':60,'category':[0,4,5]}))['list'] if m['id'] not in old_ids and m.get('title')==item['name'] and reward_key(mail_rewards(m))==reward_key(item['rewards'])]
  if after['balance']!=before['balance']-item['price'] or len(deliveries)!=1:raise FeatureStop('points_delivery')
  return {'goodsId':item['goodsId'],'price':item['price'],'balanceBefore':before['balance'],'balanceAfter':after['balance'],'mailId':deliveries[0]['id'],'rewards':item['rewards']}
