'use strict';

window.createGrowthView = function ({api, onQueued, toast}) {
  const get = id => document.getElementById(id), panel = get('growth');
  const modules = {equipment:'装备洗练', pets:'宠物养成', toys:'玩具', heroes:'武将星级',
    fish:'鱼灵', fishRefine:'鱼灵属性洗练', petRefine:'宠物洗练'};
  const operations = {equipment:{roll:'按目标洗练',lock:'锁定词条',unlock:'解除锁定'},
    pets:{feed:'喂养',star:'升星',equip:'设为出战'}, toys:{active:'升级主动技能',passive:'升级被动技能'},
    heroes:{star:'提升星级'}, fish:{star:'提升鱼灵星级',equip:'装备到武将',unequip:'卸下鱼灵'},
    fishRefine:{roll:'洗出候选属性',apply:'应用当前候选'}, petRefine:{roll:'按目标洗练',lock:'锁定词条',unlock:'解除锁定'}};
  const colors = {0:'未生成',1:'白',2:'绿',3:'蓝',4:'紫',5:'橙',6:'红',7:'金'};
  const states = {queued:'排队中',running:'执行中',paused:'已暂停',done:'完成',partial:'已结束',rejected:'本次未执行',
    uncertain:'结果待核实',failed:'执行失败',interrupted:'已中断',stopped:'已停止'};
  const active = new Set(['queued','running','paused']);
  let snapshot = {}, selection = new Set(), busy = false, receipt = null, notice = '';
  let accountKey = '', targetKey = '', operationKey = '', attrKey = '', renderedState = '';
  const drafts = new Map(), attemptedReads = new Set();
  const el = (tag,text,cls) => {const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
  const text = (id,value) => {const n=get(id);if(n.textContent!==value)n.textContent=value;};
  const setOptions = (input, rows, previous=input.value) => {
    input.replaceChildren(...rows.map(([value,label]) => {const n=el('option',label);n.value=String(value);return n;}));
    if([...input.options].some(o=>o.value===previous))input.value=previous;
  };
  const account = () => snapshot.accounts?.find(a=>a.id===get('growthAccount').value);
  const bound = record => record && account() && record.provider===window.providerView?.games[account().game] &&
    String(record.roleId)===String(account().summary?.roleId) && String(record.serverId)===String(account().summary?.serverId);
  const state = () => {const s=snapshot.growthStates?.[account()?.id];return bound(s)?s:null;};
  const run = () => {const s=snapshot.growthRuns?.[account()?.id];return bound(s)?s:null;};
  const module = () => get('growthModule').value;
  const rows = () => state()?.modules?.[module()] || [];
  const target = () => rows().find(r=>r.target===get('growthTarget').value);
  const refining = () => ['equipment','petRefine','fishRefine'].includes(module());
  const integer = (id,min,max) => /^\d+$/.test(get(id).value) && Number.isSafeInteger(Number(get(id).value)) &&
    Number(get(id).value)>=min && Number(get(id).value)<=max ? Number(get(id).value) : null;
  const fields = ['growthTarget','growthOperation','growthSteps','growthAttr','growthMinColor','growthMinValue',
    'growthTargetCount','growthAutoLock','growthOverwriteHigh','growthSlot','growthHero','growthSkill'];
  const draftKey = () => (account()?.id || '')+':'+module();
  let lastDraftKey = '';
  const saveDraft = () => {
    if(!lastDraftKey)return;
    drafts.set(lastDraftKey,Object.fromEntries(fields.map(id=>[id,get(id).type==='checkbox'?get(id).checked:get(id).value])));
  };
  const restoreDraft = () => {
    const d=drafts.get(draftKey());
    if(d)for(const [id,value] of Object.entries(d)) {
      const n=get(id);if(n.type==='checkbox')n.checked=value;
      else if(n.tagName!=='SELECT'||[...n.options].some(o=>o.value===value))n.value=value;
    }
    lastDraftKey=draftKey();
  };
  const attrName = id => module()==='equipment' ? state()?.attributeNames?.[id] || '属性 '+id :
    ['pets','petRefine'].includes(module())?state()?.petAttributeNames?.[id]||'属性 '+id:'属性 '+id;
  const attrText = attrs => (attrs || []).map(a=>{
    let value=a.newAttrNum??((a.allAttrNum||0)>0?Number(a.allAttrNum)/1000:a.attrNum)??'—';
    if(['pets','petRefine'].includes(module())&&typeof value==='number'&&!state()?.absolutePetAttributes?.includes(a.attrId))value=Number((value/1000).toFixed(3))+'%';
    return attrName(a.attrId)+' '+String(value);
  }).join(' / ');
  const options = () => {
    const op=get('growthOperation').value;
    const opts={module:module(),operation:op,target:get('growthTarget').value,
      maxSteps:['roll','feed','star','active','passive'].includes(op)?integer('growthSteps',1,10000):1};
    if(!opts.maxSteps)return null;
    if(refining() && op==='roll') {
      const attr=get('growthAttr').value;
      const value=Number(get('growthMinValue').value);
      const count=integer('growthTargetCount',1,5);
      if(!Number.isFinite(value)||value<0||!count)return null;
      Object.assign(opts,{targetAttrs:attr?[Number(attr)]:[],targetCount:count,
        minColor:Number(get('growthMinColor').value),minValue:module()==='petRefine'&&attr&&!state()?.absolutePetAttributes?.includes(Number(attr))?value*1000:value,
        autoLock:module()!=='fishRefine'&&get('growthAutoLock').checked,
        overwriteHigh:get('growthOverwriteHigh').checked});
      if(opts.autoLock&&!attr)return null;
    }
    if(['lock','unlock'].includes(op))opts.slot=Number(get('growthSlot').value);
    if(module()==='fish'&&op==='equip')opts.heroId=Number(get('growthHero').value);
    if(module()==='toys'&&op==='passive')opts.skillId=Number(get('growthSkill').value);
    return opts;
  };
  const reason = () => {
    if(busy)return '正在提交…';
    if(!account())return '选择一个账号，进入对应养成模块。';
    if(!(snapshot.tasks||[]).some(t=>t.action==='growth_run'))return '此端暂未接入战斗养成。';
    if(account().state!=='verified')return '请先验证本号连接。';
    if(receipt?.accountId===account().id)return '任务已提交，正在同步进度。';
    if(!state())return '正在读取本号养成状态。';
    if(!target())return '本号当前没有可操作目标。';
    if(!options())return '请填写有效次数和目标；自动锁定需要先选择属性。';
    const o=options(),r=target();
    if(['lock','unlock'].includes(o.operation)&&!get('growthSlot').options.length)return '当前没有可操作词条。';
    if(o.operation==='passive'&&!get('growthSkill').options.length)return '当前没有已解锁的被动技能。';
    if(module()==='fishRefine'&&o.operation==='apply'&&!r.candidate?.attrId)return '当前没有候选属性，先洗出候选。';
    if(module()==='fishRefine'&&o.operation==='apply'&&r.candidate?.colorId===7)return '当前为技能候选，此模块只应用属性。';
    if(module()==='fish'&&o.operation==='unequip'&&r.heroId<0)return '该鱼灵当前在背包中。';
    if(module()==='pets'&&o.operation==='equip'&&r.equipped)return '该宠物已出战。';
    if(run()?.state==='uncertain')return '上次操作结果待核实，请先刷新并核对游戏中的结果。';
    return '';
  };
  const renderControls = () => {
    const accounts=(snapshot.accounts||[]).filter(a=>a.state==='verified'&&['创世','无双','巅峰'].includes(a.game));
    const chosen=accounts.filter(a=>selection.has(a.id));
    const list=chosen.length?chosen:accounts;
    const ak=JSON.stringify(list.map(a=>[a.id,a.label]));
    if(ak!==accountKey){saveDraft();setOptions(get('growthAccount'),list.map(a=>[a.id,a.label]));accountKey=ak;targetKey='';}
    const tk=JSON.stringify([account()?.id,module(),rows().map(r=>[r.target,r.label])]);
    const switched=lastDraftKey!==draftKey();
    if(tk!==targetKey){setOptions(get('growthTarget'),rows().map(r=>[r.target,r.label]));targetKey=tk;}
    if(operationKey!==module()){
      setOptions(get('growthOperation'),Object.entries(operations[module()]));operationKey=module();
      get('growthSteps').value='1';get('growthAutoLock').checked=false;get('growthOverwriteHigh').checked=false;
    }
    const relevant=module()==='equipment'?Object.keys(state()?.attributeNames||{}).map(Number):
      ['pets','petRefine'].includes(module())?Object.keys(state()?.petAttributeNames||{}).map(Number):
      [...new Set(rows().flatMap(r=>(r.attributes||[]).flatMap(s=>(s.attributes||[]).map(a=>a.attrId))).filter(Boolean))];
    if(module()==='fishRefine')for(const r of rows())if(r.candidate?.attrId)relevant.push(r.candidate.attrId);
    const unique=[...new Set(relevant)].sort((a,b)=>a-b);
    const signature=JSON.stringify([account()?.id,module(),unique]);
    if(signature!==attrKey){setOptions(get('growthAttr'),[['','不指定属性，按次数洗练'],...unique.map(id=>[id,attrName(id)])]);attrKey=signature;}
    if(switched)restoreDraft();
    const r=target();
    const slots=(r?.attributes||[]).map(row=>[row.slot,'槽 '+row.slot+' · '+(colors[row.color]||row.color)+(row.locked?' · 已锁':'')]);
    const slotSignature=JSON.stringify(slots);
    if(get('growthSlot').dataset.options!==slotSignature){setOptions(get('growthSlot'),slots);get('growthSlot').dataset.options=slotSignature;}
    const heroRows=(state()?.modules?.heroes||[]).map(r=>[r.target,r.label]);
    const heroSignature=JSON.stringify(heroRows);
    if(get('growthHero').dataset.options!==heroSignature){setOptions(get('growthHero'),heroRows);get('growthHero').dataset.options=heroSignature;}
    const skillRows=(r?.skills||[]).map(s=>[s.skillId,'技能 '+s.skillId+' · Lv.'+s.level]);
    const sk=JSON.stringify(skillRows);
    if(get('growthSkill').dataset.options!==sk){setOptions(get('growthSkill'),skillRows);get('growthSkill').dataset.options=sk;}
    const op=get('growthOperation').value;
    get('growthRefineSettings').hidden=!refining()||op!=='roll';
    get('growthAutoLockLabel').hidden=module()==='fishRefine';
    get('growthCountLabel').hidden=module()==='fishRefine';
    get('growthSlotLabel').hidden=!['lock','unlock'].includes(op);
    get('growthHeroLabel').hidden=module()!=='fish'||op!=='equip';
    get('growthSkillLabel').hidden=module()!=='toys'||op!=='passive';
    get('growthStepsLabel').hidden=!['roll','feed','star','active','passive'].includes(op);
    text('growthRun',operations[module()][op]||'执行');
    const message=reason();get('growthRun').disabled=Boolean(message);get('growthRun').title=message;
    get('growthRead').disabled=busy||!account()||Boolean(receipt);
    const queued=(snapshot.jobs||[]).some(j=>active.has(j.state)&&j.items?.some(i=>i.account_id===account()?.id));
    text('growthStatus',notice||message||(queued?'本号已有任务；新操作会排队接续。':
      '按次数执行，材料不足或达到目标时停止；任务进度中可暂停、停止。'));
    const notes={equipment:'保留已有锁定项。属性数值按客户端显示的比例填写；只洗当前属性面。',
      pets:'每次喂养使用一份经验道具；升级和升星分别执行。',toys:'主动与被动技能分别升级，按所选技能执行。',
      heroes:'按所选武将逐星提升，不使用万能碎片礼包。',fish:'选择背包或已装备鱼灵，可升星、换鱼或卸下。',
      fishRefine:'生成候选后查看属性，再点“应用当前候选”生效。已有候选不自动应用。',
      petRefine:'保留已有锁定组。数值使用宠物词条当前显示值；每次洗练会处理所有未锁定组。'};
    text('growthHint',notes[module()]);
    get('growthReview').hidden=run()?.state!=='uncertain';get('growthReview').disabled=busy||Boolean(receipt);
    if(panel.open&&account()&&!state()&&!busy&&!receipt&&!attemptedReads.has(account().id)){
      attemptedReads.add(account().id);queueMicrotask(()=>queue(false));
    }
  };
  const renderState = () => {
    const r=target(),record=run(),signature=JSON.stringify([account()?.id,module(),r,record]);
    if(signature===renderedState)return;renderedState=signature;
    const parent=get('growthCurrent');parent.replaceChildren();
    if(!r){parent.append(el('p',state()?'当前没有目标；可切换其他模块。':'打开后自动读取状态。','muted'));return;}
    parent.append(el('b',r.label));
    const summary=[];if(r.star!=null)summary.push('星级 '+r.star);if(r.starId!=null&&r.starId>0)summary.push('星级档位 '+r.starId);
    if(r.level!=null)summary.push('等级 '+r.level);if(r.face!=null)summary.push(r.face?'备用面':'主属性面');
    if(r.times!=null)summary.push('累计洗练 '+r.times+' 次');if(r.quantity!=null)summary.push('库存 '+r.quantity);
    if(summary.length)parent.append(el('p',summary.join(' · '),'muted'));
    for(const row of r.attributes||[])parent.append(el('p','槽 '+row.slot+' · '+(colors[row.color]||row.color)+' · '+attrText(row.attributes)+(row.locked?' · 已锁定':''),'growth-attribute'));
    if(r.candidate?.attrId)parent.append(el('p','候选：'+(r.candidate.colorId===7?'技能候选':colors[r.candidate.colorId]||r.candidate.colorId)+' · '+
      attrName(r.candidate.attrId)+' '+r.candidate.attrNum+'（尚未应用）','growth-candidate'));
    if(record){
      parent.append(el('p','最近操作 · '+(modules[record.module]||'养成')+' · '+(states[record.state]||record.state)+' · 已执行 '+record.steps+' / '+record.maxSteps+' 次','growth-progress'));
      if(record.note)parent.append(el('p',record.note,'muted'));
      const spent=Object.entries(record.spent||{});
      if(spent.length)parent.append(el('p','本次消耗：'+spent.map(([key,value])=>(key==='gold'?'金币':key==='diamond'?'金砖':state()?.itemNames?.[key]||'物品 '+key)+' × '+value).join('、')));
    }
  };
  const queue = async (execute,reviewed=false) => {
    if(execute&&reason())return;
    if(!account()||busy||receipt)return;
    const accountId=account().id;const opts=execute?options():reviewed?{reviewed:true}:{};
    saveDraft();busy=true;notice='';renderControls();
    try{
      const result=await api('/api/jobs',{action:execute?'growth_run':'growth_read',accounts:[accountId],options:opts});
      receipt={id:result.id,accountId};notice=execute?'已排队，进度会自动更新。':'正在更新养成状态…';
    }catch(error){notice=error.message||'提交未确认，请查看任务进度。';toast(notice);}
    finally{busy=false;renderControls();void onQueued();}
  };
  get('growthRead').onclick=()=>queue(false);get('growthRun').onclick=()=>queue(true);
  get('growthReview').onclick=()=>queue(false,true);
  for(const id of fields)get(id).addEventListener('change',()=>{notice='';saveDraft();renderControls();renderState();});
  for(const id of ['growthAccount','growthModule'])get(id).addEventListener('change',()=>{
    saveDraft();notice='';targetKey='';attrKey='';renderControls();renderState();
  });
  for(const id of ['growthSteps','growthMinValue','growthTargetCount'])get(id).addEventListener('input',()=>{notice='';renderControls();});
  panel.addEventListener('toggle',()=>{if(panel.open){renderControls();renderState();void onQueued();}});
  return {render(next,selected){
    snapshot=next||{};selection=new Set(selected||[]);
    if(receipt){const j=snapshot.jobs?.find(j=>j.id===receipt.id);if(j&&!active.has(j.state)){receipt=null;notice='';}}
    if(panel.open){renderControls();renderState();}
  }};
};
