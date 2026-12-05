'use strict';
window.createAccountStatusView = function ({api,onUpdated,toast,onLogin}) {
  let snapshot={accounts:[]},account=null,flight=null;
  const attempts=new Map(),get=id=>document.getElementById(id);
  const day=value=>new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date(value));
  const fresh=stamp=>stamp&&day(stamp*1000)===day(Date.now());
  const active=()=>account&&(snapshot.jobs||[]).some(j=>['queued','running','paused'].includes(j.state)&&(j.items||[]).some(i=>(i.account_id||i.accountId)===account.id));
  async function check(force=false){
    if(!account||flight||active())return;
    const id=account.id;attempts.set(id,Date.now());
    flight=(async()=>{
      try{
        const result=await api('/api/account-status',{accountId:id,force});
        snapshot.accountStatus={...snapshot.accountStatus,[id]:result.status};
        if(force)toast(result.status.note||'状态已更新');
        void onUpdated();
      }catch(error){
        snapshot.accountStatus={...snapshot.accountStatus,[id]:{state:'error',checkedAt:Math.floor(Date.now()/1000),note:error.message||'状态读取失败，点击重试',signin:{status:'read_failed'}}};
        if(force)toast(error.message||'状态读取失败，点击重试');
      }finally{flight=null;paint()}
    })();paint();await flight;
  }
  function paint(){
    if(!account)return;
    const status=snapshot.accountStatus?.[account.id],reward=snapshot.rewards?.[account.id],running=active();
    const login=get('accountLoginStatus'),signin=get('accountSigninStatus'),stamp=status?.checkedAt;
    const connected=status?.state==='connected'&&Date.now()/1000-stamp<90;
    login.textContent=flight?'正在核对连接…':running?'任务连接使用中':connected?'连接正常':status?.state==='needs_login'||account.state==='needs_login'?'登录已失效':status?.state==='error'?'连接读取失败':account.state==='verified'?'已保存账号 · 待核对连接':'账号待连接';
    login.className='badge '+(connected||running?'good':status?.state==='needs_login'||status?.state==='error'?'bad':'pending');
    const useReward=fresh(reward?.observedAt)&&(!stamp||reward.observedAt>=stamp);
    const current=useReward?reward.signin:fresh(stamp)?status?.signin:null;
    const names={claimed:'签到今日已领',confirmed:'签到今日已领',available:'今日未签到',unavailable:'今日暂无可领签到',unsupported:'此端签到待适配',read_failed:'签到读取失败',unknown:'签到状态未读全',blocked:'签到状态未读全'};
    signin.textContent=flight&&!current?'正在读取签到…':names[current?.status]||'今日签到待更新';
    signin.className='badge '+(['claimed','confirmed'].includes(current?.status)?'good':current?.status==='read_failed'?'bad':'pending');
    signin.title=current?.reason||'';
    get('accountLastCheck').textContent=stamp?'连接核对：'+new Date(stamp*1000).toLocaleString('zh-CN',{hour12:false})+(status?.state==='error'?' · '+status.note:''):running?'随当前任务同步状态':'进入账号后自动读取连接与签到';
    const refresh=get('refreshAccountStatus');refresh.textContent=flight?'正在核对…':'核对连接与签到';refresh.disabled=!!flight||running;refresh.onclick=()=>check(true);
    const probe=get('probe');probe.textContent=status?.state==='error'||status?.state==='needs_login'||account.state==='needs_login'?'重新连接':'检查连接';probe.disabled=!!flight||running;probe.onclick=()=>check(true);
    const relogin=get('accountRelogin');if(relogin){relogin.hidden=!(status?.state==='needs_login'||account.state==='needs_login');relogin.onclick=()=>onLogin(account)}
  }
  window.addEventListener('focus',()=>{if(account&&Date.now()-(attempts.get(account.id)||0)>60000)void check()});
  return {render(next,current){snapshot=next;account=current;paint();if(account&&!active()&&!flight&&Date.now()-(attempts.get(account.id)||0)>60000&&Date.now()/1000-(snapshot.accountStatus?.[account.id]?.checkedAt||0)>=60)queueMicrotask(()=>check());},check};
};
