"""Server-owned native Dream combat. Never constructs battle settlements."""
import asyncio,io,os,time,re,xml.etree.ElementTree as ET
from pathlib import Path
from game_client import role_summary,GameError
from dream_session import DreamClient,role_params
from dream_farm import load_login
from storage import verified_identity

PACKAGE='com.xianyu.game.xy210.skin11809'

def region_position(xml,name):
    root=ET.fromstring(xml[xml.index('<hierarchy'):])
    choices=[]
    for node in root.iter('node'):
        if node.get('class')!='android.widget.CheckedTextView' or node.get('text','').split('·')[-1].strip()!=name:continue
        bounds=re.fullmatch(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]',node.get('bounds',''))
        if bounds:
            x1,y1,x2,y2=map(int,bounds.groups())
            if 0<=x1<x2<=540 and 0<=y1<y2<=960:choices.append(((x1+x2)//2,(y1+y2)//2))
    return choices[0] if len(choices)==1 else None

def native_available(store):
    cfg=store.setting('dreamNativeConfig',{})
    return cfg.get('enabled') is True and all(isinstance(cfg.get(k),str) and cfg[k] for k in ('adb','serial'))

def classify_screen(raw):
    from PIL import Image
    im=Image.open(io.BytesIO(raw)).convert('RGB')
    if im.size!=(540,960):raise ValueError('native_resolution')
    pixels=list(im.crop((90,330,450,640)).getdata())
    login=sum(sum(p)>645 for p in pixels)>len(pixels)*.5
    title=list(im.crop((160,125,390,180)).getdata())
    bar=list(im.crop((80,45,330,85)).getdata())
    battle=sum(r>170 and g>130 and b<130 for r,g,b in title)>400 and sum(r>180 and g<120 for r,g,b in bar)>400
    # Power-saving has the large yellow stage label and a black centre.
    middle=list(im.crop((100,300,440,650)).getdata())
    stage=list(im.crop((180,680,370,750)).getdata())
    sleeping=sum(sum(p) for p in middle)/len(middle)<120 and sum(r>170 and g>130 and b<130 for r,g,b in stage)>160
    return {'login':login,'battle':battle,'sleeping':sleeping}

async def run_native(runner,job_id,aid):
    store=runner.store;cfg=store.setting('dreamNativeConfig',{});account=store.account(aid)
    if account['game']!='梦想':raise GameError('unsupported')
    login=load_login(store,aid);summary=account['summary']
    record={'provider':'dream','roleId':summary['roleId'],'serverId':summary['serverId'],'jobId':job_id,
            'state':'running','phase':'connecting','currentLevelId':None}
    def publish(**changes):
        record.update(changes,observedAt=int(time.time()));store.set_setting('dreamNative:'+aid,record)
        runner.item(job_id,aid,record['state'],'服务器原生推关',record.get('note',''))
    async def command(*args,timeout=35):
        process=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,
                       creationflags=0x08000000 if os.name=='nt' else 0)
        try:out,err=await asyncio.wait_for(process.communicate(),timeout)
        except BaseException:
            process.kill();await process.wait();raise
        if process.returncode:raise RuntimeError('native_command_failed')
        return out
    async def adb(*args):return await command(cfg['adb'],'-s',cfg['serial'],*args)
    async def wait(seconds):
        end=time.monotonic()+seconds
        while time.monotonic()<end:
            await runner.checkpoint(job_id,aid);await asyncio.sleep(min(1,max(.01,end-time.monotonic())))
    async def fresh():
        creds=await runner.hub.dream_login.login(login['username'],login['password'],login['regionId'],server_id=summary['serverId'],role_id=summary['roleId'])
        async with DreamClient(creds) as client:body=await client.request('role_getroleinfo',role_params(creds))
        observed=role_summary(body,creds)
        if not runner._same_identity(verified_identity(account['game'],account['credentials'],summary),verified_identity(account['game'],creds,observed)):raise GameError('role_shape')
        store.update_session(aid,creds);store.mark_account(aid,'verified',observed)
        return body['role']
    started=False
    try:
        role=await fresh();publish(currentLevelId=role['levelId'],power=role['power'])
        if role['levelId']>=8001:
            publish(state='done',phase='finished',note='已确认通关8000关');return
        if role['lord']['level']<6000:raise ValueError('native_lord_not_ready')
        if not native_available(store):
            publish(state='waiting',note='等待服务器推关设备配置');return
        try:await adb('get-state')
        except RuntimeError:
            if cfg.get('launchTask'):await command('schtasks.exe','/Run','/TN',cfg['launchTask'])
            elif cfg.get('ldconsole'):await command(cfg['ldconsole'],'launch','--index',str(cfg['index']))
            for _ in range(45):
                await wait(2)
                try:
                    if (await adb('get-state')).strip()==b'device':break
                except RuntimeError:pass
            else:
                publish(state='waiting',note='服务器模拟器尚未就绪，将自动重查');return
        await adb('shell','am','force-stop',PACKAGE);started=True
        await adb('shell','am','start','-n',PACKAGE+'/org.cocos2dx.javascript.AppActivity')
        for _ in range(40):
            await wait(2)
            if classify_screen(await adb('exec-out','screencap','-p'))['login']:break
        else:raise RuntimeError('native_login_screen_not_ready')
        regions=(await runner.hub.dream_login.discover())['regions']
        names=[r['serverName'] for r in regions if r['regionId']==login['regionId']]
        if len(names)!=1:raise RuntimeError('native_region_not_found')
        await adb('shell','input','tap','430','495');await wait(1)
        for _ in range(4):
            await adb('shell','uiautomator','dump','/sdcard/xianyu-region.xml')
            pos=region_position((await adb('shell','cat','/sdcard/xianyu-region.xml')).decode('utf8'),names[0])
            if pos:
                await adb('shell','input','tap',str(pos[0]),str(pos[1]));await wait(1);break
            await adb('shell','input','swipe','270','800','270','230','400');await wait(1)
        else:raise RuntimeError('native_region_not_visible')
        for field,y in (('username',380),('password',438)):
            value=login[field]
            if not value.isascii() or not value.isalnum():raise ValueError('native_login_characters')
            await adb('shell','input','tap','250',str(y));await wait(1)
            await adb('shell','input','keyevent','123');await adb('shell','input','keyevent',*(['67']*128))
            await adb('shell','input','text',value);await wait(1)
        await adb('shell','input','keyevent','4');await wait(1);await adb('shell','input','tap','265','625');await wait(12)
        for _ in range(30):
            screen=classify_screen(await adb('exec-out','screencap','-p'))
            if screen['battle'] or screen['sleeping']:break
            if screen['login']:raise RuntimeError('native_login_failed')
            await adb('shell','input','tap','510','917');await wait(3)
        else:raise RuntimeError('native_battle_not_ready')
        deadline=time.monotonic()+min(1200,max(30,int(cfg.get('battleSeconds',660))))
        while time.monotonic()<deadline:
            publish(phase='fighting',remainingSeconds=int(deadline-time.monotonic()),note='游戏原生战斗中')
            screen=classify_screen(await adb('exec-out','screencap','-p'))
            if screen['login']:raise RuntimeError('native_disconnected')
            if not screen['battle'] and not screen['sleeping']:await adb('shell','input','tap','510','917')
            await wait(min(15,max(1,deadline-time.monotonic())))
        await adb('shell','am','force-stop',PACKAGE);started=False
        role=await fresh()
        publish(state='done' if role['levelId']>=8001 else 'partial',phase='finished',currentLevelId=role['levelId'],power=role['power'],
                note='已真实通关8000关' if role['levelId']>=8001 else '本轮未过8000关，将按流程补强或重试')
    except asyncio.CancelledError:
        publish(state='interrupted',note='服务重启，恢复后读取真实进度');raise
    except Exception as exc:
        publish(state='waiting',phase='finished',note='原生客户端暂未就绪，等待接续',errorType=type(exc).__name__)
    finally:
        if started:
            try:await adb('shell','am','force-stop',PACKAGE)
            except Exception:pass
