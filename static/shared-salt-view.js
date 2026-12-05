'use strict';
window.createSharedSaltView = function ({api, refresh, toast}) {
  const games = new Set(['创世','梦想','巅峰']);
  const root = () => document.getElementById('globalSaltWorkspace');
  let snapshot = {accounts:[],jobs:[],salt:{},saltConnections:{}};
  let selected = new Set(), busy = false;
  const node = (tag,text,cls) => {const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n};
  const active = new Set(['queued','running','paused']);
  let gameFilter='',groupFilter='',editingGroup='';const rowNodes=new Map(),groupDrafts=new Map();let groupBusy=false;
  const allAccounts = () => snapshot.accounts.filter(a => games.has(a.game));
  const groupKey=a=>JSON.stringify([a.game,a.group_name||'默认分组']);
  const accounts = () => allAccounts().filter(a=>(!gameFilter||a.game===gameFilter)&&(!groupFilter||groupKey(a)===groupFilter));
  const jobsFor = id => snapshot.jobs.filter(j => ['salt_probe','salt_follow'].includes(j.action) && active.has(j.state) && (j.items||[]).some(i => String(i.account_id||i.accountId)===String(id)));
  const saltState = a => snapshot.salt?.[a.id];
  const connection = a => snapshot.saltConnections?.[a.id];
  const statusText = a => {
    const jobs=jobsFor(a.id), salt=saltState(a), conn=connection(a);
    if(jobs.length&&conn?.state==='reconnecting')return '掉线重连中 · 第 '+conn.attempt+' 次';
    if(a.state!=='verified')return '账号'+(a.state==='needs_login'?'需重新登录':'不可用');
    if(jobs.length)return jobs.map(j=>(j.action==='salt_probe'?'读取':snapshot.follows?.[a.id]?.mode==='avoid'?'避战刨地':snapshot.follows?.[a.id]?.mode==='random'?'随机刨地':'行动')+' · '+({queued:'排队中',running:'执行中',paused:'已暂停'}[j.state]||j.state)).join(' / ');
    if(String(salt?.note||'').includes('掉线'))return '已掉线，可重连读取';
    if(conn?.state==='disconnected')return '已掉线，可重连读取';
    if(salt?.fieldState==='ended')return '本场已结束';
    return snapshot.follows?.[a.id] ? '已配置 · '+(({idle:'待命',march:'行军',combat:'战斗',watching:'等待布阵',die:'复活冷却'})[salt?.self?.state]||'尚未进场') : '待配置盐场';
  };
  const rowState = a => jobsFor(a.id).length ? 'busy' : a.state==='verified' ? 'ready' : 'blocked';
  function render(){
    const r=root();if(!r)return;filters();const rows=document.getElementById('globalSaltRows');
    const visible=accounts(),ids=new Set(visible.map(a=>a.id));
    for(const [id,row] of rowNodes)if(!ids.has(id)){row.remove();rowNodes.delete(id)}
    rows.querySelectorAll(':scope>p').forEach(n=>n.remove());
    let index=0;
    for(const a of accounts()){
      if(rowNodes.has(a.id)){
        const row=rowNodes.get(a.id);row.className='global-salt-row '+rowState(a);
        const check=row.querySelector('input');check.checked=selected.has(a.id);check.disabled=a.state!=='verified'&&!jobsFor(a.id).length;
        row.querySelector('b').textContent=a.label;row.querySelector('small').textContent=[a.game,a.group_name,a.summary?.name].filter(Boolean).join(' · ');
        const state=row.querySelector('.badge');state.textContent=statusText(a);state.className='badge '+(rowState(a)==='ready'?'good':rowState(a)==='busy'?'pending':'bad');
        row.querySelector('.global-salt-position').textContent=saltState(a)?.self?.position?`位置 ${saltState(a).self.position.x},${saltState(a).self.position.y}`:'';
        if(rows.children[index]!==row)rows.insertBefore(row,rows.children[index]||null);index++;continue;
      }
      const article=node('article',undefined,'global-salt-row '+rowState(a));article.dataset.accountId=a.id;
      const check=node('input');check.type='checkbox';check.setAttribute('aria-label','选择盐场账号 '+a.label);check.checked=selected.has(a.id);check.disabled=a.state!=='verified'&&!jobsFor(a.id).length;check.onchange=()=>{check.checked?selected.add(a.id):selected.delete(a.id);update()};
      const identity=node('div',undefined,'global-salt-identity');identity.append(node('b',a.label),node('small',[a.game,a.group_name,a.summary?.name].filter(Boolean).join(' · ')));
      const state=node('span',statusText(a),'badge '+(rowState(a)==='ready'?'good':rowState(a)==='busy'?'pending':'bad'));
      const detail=node('span',undefined,'global-salt-detail');detail.append(node('span',saltState(a)?.self?.position?`位置 ${saltState(a).self.position.x},${saltState(a).self.position.y}`:'','global-salt-position'));
      const link=node('a','配置 / 查看');link.href=providerView.accountHref(providerView.games[a.game],a.id)+'#salt';detail.append(' ',link);article.append(check,identity,state,detail);rows.insertBefore(article,rows.children[index]||null);rowNodes.set(a.id,article);index++;
    }
    if(!rows.children.length)rows.append(node('p','这个分组暂无盐场账号，请先在端页移入账号。','muted'));
    groupEditor();update();
  }
  function groupEditor(){
    const panel=document.getElementById('globalSaltGroupConfig');if(!panel)return;panel.hidden=!groupFilter;
    const get=id=>document.getElementById('saltGroup'+id);
    if(editingGroup!==groupFilter){
      if(editingGroup)groupDrafts.set(editingGroup,{mode:get('Mode').value,leader:get('Leader').value,destination:get('Destination').value,attack:get('Attack').value,speed:get('Speed').checked});
      editingGroup=groupFilter;
      const policies=accounts().map(a=>snapshot.follows?.[a.id]).filter(Boolean),first=policies[0];
      const same=first&&policies.every(p=>p.mode===first.mode&&(p.mode!=='follow'||p.leaderRoleId===first.leaderRoleId)&&(p.mode!=='direct'||p.destination===first.destination)&&p.attackMode===first.attackMode&&p.speed===first.speed);
      const draft=groupDrafts.get(groupFilter)||(same?{mode:first.mode||'follow',leader:String(first.leaderRoleId||''),destination:first.destination||'',attack:first.attackMode||'auto',speed:!!first.speed}:{mode:'follow',leader:'',destination:'',attack:'auto',speed:false});
      get('Mode').value=draft.mode;get('Leader').dataset.desired=draft.leader;get('Destination').value=draft.destination;get('Attack').value=draft.attack;get('Speed').checked=draft.speed;
    }
    const members=new Map();for(const a of accounts())for(const member of snapshot.clubs?.[a.id]?.members||[])members.set(String(member.roleId),member);
    const select=get('Leader'),previous=select.value||select.dataset.desired||'',values=[['','请选择跟随成员'],...[...members].map(([id,m])=>[id,m.name+' · '+id])];
    if(select.dataset.options!==JSON.stringify(values)){select.replaceChildren(...values.map(([id,name])=>{const o=node('option',name);o.value=id;return o}));select.dataset.options=JSON.stringify(values)}
    select.value=previous;delete select.dataset.desired;
    const direct=get('Mode').value==='direct',random=['random','avoid'].includes(get('Mode').value);get('LeaderField').hidden=direct||random;get('DestinationField').hidden=!direct;get('Attack').closest('label').hidden=random;get('Read').hidden=random;
    for(const control of panel.querySelectorAll('button,input,select'))control.disabled=groupBusy;
    get('Mode').onchange=groupEditor;
    get('Read').onclick=()=>saveGroup(true);get('Save').onclick=()=>saveGroup(false);
  }
  async function saveGroup(refreshOnly){
    if(!groupFilter||groupBusy)return;const [game,group]=JSON.parse(groupFilter),provider=providerView.games[game],get=id=>document.getElementById('saltGroup'+id);
    const data={group,refreshOnly,...(refreshOnly?{}:{mode:get('Mode').value,leaderRoleId:get('Leader').value,destination:get('Destination').value,attackMode:get('Attack').value,speed:get('Speed').checked})};
    groupBusy=true;groupEditor();get('Note').textContent=refreshOnly?'正在读取本组名单…':'正在保存本组配置…';
    try{
      const result=await api('/api/salt/group-settings?provider='+provider,data);
      snapshot.clubs={...snapshot.clubs,...result.clubs};snapshot.follows={...snapshot.follows,...result.follows};
      const issues=[...(result.failed||[]),...(result.skipped||[])];
      get('Note').textContent=(refreshOnly?'名单已更新':'已保存 '+result.savedAccountIds.length+' 个号，下次启动生效')+(issues.length?'；'+issues.map(i=>i.label+'：'+i.note).join('；'):'');
      toast(get('Note').textContent);refresh();render();
    }catch(error){get('Note').textContent=error.message;toast(error.message)}finally{groupBusy=false;groupEditor()}
  }
  function filters(){
    const provider=document.getElementById('globalSaltProvider'),group=document.getElementById('globalSaltGroup');if(!provider||!group)return;
    const fill=(select,options,current)=>{if(select.dataset.options!==JSON.stringify(options)){select.replaceChildren(...options.map(([value,label])=>{const o=node('option',label);o.value=value;return o}));select.dataset.options=JSON.stringify(options)}select.value=current};
    fill(provider,[['','全部端'],...[...games].map(g=>[g,g])],gameFilter);
    const counts=new Map();for(const a of allAccounts().filter(a=>!gameFilter||a.game===gameFilter)){const key=groupKey(a);counts.set(key,{game:a.game,name:a.group_name||'默认分组',count:(counts.get(key)?.count||0)+1})}
    if(groupFilter&&!counts.has(groupFilter)){groupFilter='';selected.clear()}
    fill(group,[['','全部分组'],...[...counts].map(([key,g])=>[key,g.game+' · '+g.name+'（'+g.count+' 个号）'])],groupFilter);
    document.getElementById('globalSaltSelectAll').textContent=groupFilter?'全选本组可用号':'全选可用号';
    provider.onchange=()=>{gameFilter=provider.value;groupFilter='';selected.clear();render()};group.onchange=()=>{groupFilter=group.value;selected.clear();render()};
  }
  function update(){
    const chosen=[...selected].filter(id=>accounts().some(a=>a.id===id));
    document.getElementById('globalSaltStatus').textContent='当前 '+accounts().length+' 个号'+(chosen.length?'，已选择 '+chosen.length+' 个。':'；按俱乐部分组选择后启动。');
    for(const [id,disabled] of [['globalSaltStart',busy||!chosen.length||chosen.some(id=>jobsFor(id).length)||chosen.some(id=>!snapshot.follows?.[id])],['globalSaltStop',busy||!chosen.some(id=>jobsFor(id).length)],['globalSaltReconnect',busy||!accounts().some(a=>(a.state==='needs_login'||String(saltState(a)?.note||'').includes('掉线')||connection(a)?.state==='disconnected')&&!jobsFor(a.id).length)]]){const b=document.getElementById(id);if(b)b.disabled=disabled}
  }
  function load(){refresh();}
  async function submit(kind,ids){
    if(busy||!ids.length)return;busy=true;update();
    try{
      const results=await Promise.allSettled(ids.map(id=>api('/api/tasks',{kind,accountIds:[id]})));
      const failed=results.flatMap((r,i)=>r.status==='rejected'?[{id:ids[i],error:r.reason?.message||'提交失败'}]:[]);
      selected=new Set(failed.map(r=>r.id));
      toast(failed.length ? (ids.length-failed.length)+' 个已启动；'+failed.map(r=>(accounts().find(a=>a.id===r.id)?.label||r.id)+'：'+r.error).join('；') : ids.length+' 个账号已并行启动');
      load();
    }finally{busy=false;update()}
  }
  async function stop(){const ids=[...selected];const jobs=[...new Map(ids.flatMap(id=>jobsFor(id).map(j=>[j.id,j]))).values()];if(!jobs.length)return;busy=true;update();try{for(const j of jobs)await api('/api/jobs/'+encodeURIComponent(j.id)+'/control',{control:'stop'});load()}catch(error){toast(error.message||'停止请求未完成')}finally{busy=false;update()}}
  function setup(){if(!root()||window.providerView.provider)return;document.getElementById('globalSaltRefresh').onclick=load;document.getElementById('globalSaltSelectAll').onclick=()=>{selected=new Set(accounts().filter(a=>a.state==='verified'&&!jobsFor(a.id).length&&snapshot.follows?.[a.id]).map(a=>a.id));render()};document.getElementById('globalSaltSelectRunning').onclick=()=>{selected=new Set(accounts().filter(a=>jobsFor(a.id).length).map(a=>a.id));render()};document.getElementById('globalSaltStart').onclick=()=>submit('salt_follow',[...selected]);document.getElementById('globalSaltStop').onclick=stop;document.getElementById('globalSaltReconnect').onclick=()=>submit('salt_probe',accounts().filter(a=>(a.state==='needs_login'||String(saltState(a)?.note||'').includes('掉线')||connection(a)?.state==='disconnected')&&!jobsFor(a.id).length).map(a=>a.id));}
  setup();
  return {render(next){if(window.providerView.provider)return;snapshot=next;for(const id of [...selected])if(!accounts().some(a=>a.id===id))selected.delete(id);render();}};
};
