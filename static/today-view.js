'use strict';
window.createTodayView=function({api,refresh,toast}){
  const get=id=>document.getElementById(id),node=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n};
  const root=get('todayWorkspace');if(!root)return{render(){}};
  let snapshot={accounts:[],jobs:[],todaySummary:{}},chosen=new Set(),game='',group='',busy=false;
  const rowNodes=new Map(),names={done:'已完成',pending:'待执行',unknown:'待更新',failed:'失败待重试',partial:'部分完成',unconfigured:'未配置',running:'执行中',queued:'排队中',paused:'已暂停',stopped:'已停止',interrupted:'已中断',uncertain:'待核对',skipped:'暂无待领',unsupported:'待适配'};
  const all=()=>snapshot.accounts||[],key=a=>JSON.stringify([a.game,a.group_name]),accounts=()=>all().filter(a=>(!game||a.game===game)&&(!group||key(a)===group));
  const info=id=>snapshot.todaySummary?.[id]||{};
  const hasJob=(id,action)=>(snapshot.jobs||[]).some(j=>j.action===action&&['queued','running','paused'].includes(j.state)&&(j.items||[]).some(i=>(i.account_id||i.accountId)===id));
  const supported=(a,action)=>(snapshot.tasks||[]).some(t=>t.action===action&&t.providers.includes(providerView.games[a.game]));
  const fill=(select,values,current)=>{const signature=JSON.stringify(values);if(select.dataset.options!==signature){select.replaceChildren(...values.map(([v,t])=>{const o=node('option',t);o.value=v;return o}));select.dataset.options=signature}select.value=current};
  function update(){
    const visible=accounts(),selected=visible.filter(a=>chosen.has(a.id));
    get('todayStatus').textContent='当前 '+visible.length+' 个号 · 签到已完成 '+visible.filter(a=>info(a.id).signin==='done').length+' · 基础领奖已完成 '+visible.filter(a=>info(a.id).daily==='done').length+(selected.length?' · 已选 '+selected.length+' 个':'');
    for(const id of ['todayRunMissing','todayRetry','todayRunWorkflow'])get(id).disabled=busy||!selected.length;
    get('todaySelectAll').disabled=busy;
    for(const check of get('todayRows').querySelectorAll('input'))check.disabled=busy;
  }
  function render(){
    const games=[...new Set(all().map(a=>a.game))];fill(get('todayGame'),[['','全部端'],...games.map(g=>[g,g])],game);
    const groups=new Map(all().filter(a=>!game||a.game===game).map(a=>[key(a),a.game+' · '+a.group_name]));
    if(group&&!groups.has(group)){group='';chosen.clear()}
    fill(get('todayGroup'),[['','全部分组'],...groups],group);
    const rows=get('todayRows'),visible=accounts(),ids=new Set(visible.map(a=>a.id));
    for(const [id,row]of rowNodes)if(!ids.has(id)){row.remove();rowNodes.delete(id);chosen.delete(id)}
    let index=0;
    for(const a of visible){
      let row=rowNodes.get(a.id);
      if(!row){row=node('article',undefined,'today-row');row.dataset.accountId=a.id;const check=node('input');check.type='checkbox';check.setAttribute('aria-label','选择今日任务 '+a.label);check.onchange=()=>{check.checked?chosen.add(a.id):chosen.delete(a.id);update()};const link=node('a',a.label);link.href=providerView.accountHref(providerView.games[a.game],a.id);const identity=node('div',undefined,'today-identity');identity.append(link,node('small'));row.append(check,identity);for(const field of ['signin','daily','workflow']){const badge=node('span',undefined,'badge');badge.dataset.field=field;row.append(badge)}row.append(node('small',undefined,'today-task'));rowNodes.set(a.id,row)}
      row.querySelector('input').checked=chosen.has(a.id);row.querySelector('a').textContent=a.label;row.querySelector('.today-identity small').textContent=a.game+' · '+a.group_name;
      const data=info(a.id);for(const [field,title]of [['signin','签到'],['daily','基础领奖'],['workflow','清单']]){const badge=row.querySelector('[data-field="'+field+'"]'),state=data[field]||'unknown';badge.textContent=title+' '+(names[state]||state);badge.className='badge '+(state==='done'?'good':['failed','partial','uncertain'].includes(state)?'bad':'pending')}
      row.querySelector('.today-task').textContent=(data.tasks||[]).map(t=>(names[t.state]||t.state)+' · '+(snapshot.tasks.find(s=>s.action===t.action)?.title||t.action)).join(' / ');
      if(rows.children[index]!==row)rows.insertBefore(row,rows.children[index]||null);index++;
    }
    update();
  }
  async function run(mode){
    if(busy)return;const selected=accounts().filter(a=>chosen.has(a.id));if(!selected.length)return;
    busy=true;update();const requests=[];
    for(const a of selected){const data=info(a.id);
      if(mode==='workflow'){if(data.workflow!=='unconfigured'&&supported(a,'daily_workflow')&&!hasJob(a.id,'daily_workflow'))requests.push({a,action:'daily_workflow',options:{}});continue}
      if(supported(a,'daily')&&!hasJob(a.id,'daily')&&(mode==='retry'?['failed','partial','interrupted'].includes(data.daily):data.daily!=='done'))requests.push({a,action:'daily',options:{onlyFailed:true}});
      if(supported(a,'daily_rewards')&&!hasJob(a.id,'daily_rewards')&&(mode==='retry'?data.signin==='failed':!['done','skipped','unsupported'].includes(data.signin)))requests.push({a,action:'daily_rewards',options:{}});
    }
    try{
      const grouped=new Map();for(const request of requests){if(!grouped.has(request.a.id))grouped.set(request.a.id,[]);grouped.get(request.a.id).push(request)}
      let success=0;const failures=[];
      await Promise.allSettled([...grouped.values()].map(async list=>{for(const r of list){try{await api('/api/jobs',{action:r.action,accounts:[r.a.id],options:r.options});success++}catch(error){failures.push(r.a.label+'：'+error.message)}}}));
      toast(requests.length?(success+' 项已加入队列'+(failures.length?'；'+failures.join('；'):'')):'当前选择没有需要执行的项目');refresh();
    }finally{busy=false;update()}
  }
  get('todayGame').onchange=()=>{game=get('todayGame').value;group='';chosen.clear();render()};get('todayGroup').onchange=()=>{group=get('todayGroup').value;chosen.clear();render()};
  get('todaySelectAll').onclick=()=>{chosen=new Set(accounts().map(a=>a.id));render()};
  get('todayRunMissing').onclick=()=>run('missing');get('todayRetry').onclick=()=>run('retry');get('todayRunWorkflow').onclick=()=>run('workflow');
  return{render(next){snapshot=next;if(providerView.accountId)chosen=new Set([providerView.accountId]);render()}};
};
