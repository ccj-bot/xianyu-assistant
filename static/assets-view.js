'use strict';

window.createAssetsView = function ({api, run, onSaved, toast}) {
  const lineupView = createLineupView({api, onSaved, toast});
  const petView = createPetView();
  const get=id=>document.getElementById(id);
  const node=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n};
  const quality={0:'空',1:'白',2:'绿',3:'蓝',4:'紫',5:'橙',6:'红'};
  const unknown=value=>value===null||value===undefined?'未知':String(value);
  const amount=value=>unknown(value).replace(/\B(?=(\d{3})+(?!\d))/g,',');
  let snapshot={accounts:[],assets:{},refineRules:{}}, selected=new Set(), signature='', limit=80;
  let editing=null,saving=false;
  const reasonNames={current_cost_rules_unverified:'当前材料与锁定费用尚未核实',equipment_binding_changed:'角色或装备已变化，请重新设置',snapshot_stale:'状态已过期，请重新读取',equipment_missing:'未找到对应装备',equipment_not_found:'未找到对应装备',locked_capacity_insufficient:'已锁词条占用目标所需位置',preserved_locks_prevent_targets:'保留的锁定词条占用了目标所需位置',ratio_scale_unverified:'此端词条数值比例尚未核实',target_slot_count_exceeds_available:'目标条数超过已开启的词条槽位'};
  const reason=code=>reasonNames[code]||'该项状态或当前消耗规则尚未核实';

  get('assetsRead').onclick=()=>run('assets_read');
  get('assets').addEventListener('toggle',()=>{
    setTimeout(()=>{
      const id=window.providerView?.accountId;
      if(get('assets').open&&id&&!snapshot.assets?.[id]&&selected.has(id)&&
        snapshot.accounts.some(a=>a.id===id&&a.state==='verified')&&snapshot.tasks?.some(t=>t.action==='assets_read'))void run('assets_read');
    },0);
  });
  for(const id of ['assetAccount','assetKind'])get(id).onchange=()=>{limit=80;renderBody()};
  get('assetSearch').oninput=()=>{limit=80;renderBody()};
  get('assetsMore').onclick=()=>{limit+=80;renderBody()};
  get('closeRefineRule').onclick=()=>get('refineRuleDialog').close();
  get('refineRuleDialog').addEventListener('cancel',event=>{if(saving)event.preventDefault()});
  get('addRefineTarget').onclick=()=>addTarget();

  function table(headers,rows,renderRow) {
    const t=node('table',undefined,'asset-table'),head=node('thead'),tr=node('tr');
    for(const text of headers)tr.append(node('th',text));head.append(tr);t.append(head);
    const body=node('tbody');for(const row of rows.slice(0,limit)){const r=node('tr');renderRow(r,row);body.append(r)}
    t.append(body);get('assetRows').append(t);get('assetsMore').hidden=rows.length<=limit;
    get('assetsMore').textContent='再显示 80 条（当前 '+Math.min(rows.length,limit)+' / '+rows.length+'）';
    if(!rows.length)get('assetRows').append(node('p','当前返回数据中没有此类记录。','muted'));
  }
  function matches(value){return JSON.stringify(value).toLowerCase().includes(get('assetSearch').value.trim().toLowerCase())}
  function line(parent,title,text){const td=node('td');td.append(node('b',title),node('small',text));parent.append(td)}
  function chosen(){return snapshot.assets?.[get('assetAccount').value]}
  function matchesAccount(asset,account){
    const observed=asset.role,current=account?.summary;
    const provider=({创世:'cs',无双:'wushuang',梦想:'dream',巅峰:'dianfeng'})[account?.game];
    return Boolean(observed&&current&&provider&&asset.provider===provider&&
      (observed.sessionProvider??asset.provider)===provider&&current.roleId!=null&&
      String(observed.roleId)===String(current.roleId)&&observed.serverId!=null&&
      current.serverId!=null&&String(observed.serverId)===String(current.serverId));
  }
  function renderBody(){
    const id=get('assetAccount').value,asset=chosen(),kind=get('assetKind').value;
    const account=snapshot.accounts.find(value=>value.id===id);
    const identity=[account?.game,account?.summary?.roleId,account?.summary?.serverId];
    const key=JSON.stringify([id,identity,asset,kind,get('assetSearch').value,limit,snapshot.refineRules?.[id],snapshot.lineups?.[id]]);
    if(key===signature)return;
    signature=key;
    get('assetsMore').hidden=true;
    if(asset&&!matchesAccount(asset,account)){
      get('assetRows').replaceChildren();
      get('assetStatus').textContent='资产快照与当前角色或区服不一致，请重新读取。';
      return;
    }
    if(kind==='lineup' && asset){
      const stamp=new Date(asset.observedAt*1000).toLocaleString('zh-CN',{hour12:false});
      get('assetStatus').textContent=`当前阵容 · ${stamp}。预览保存在托管台，不改变游戏内阵容。`;
      lineupView.render(get('assetRows'),id,asset.lineup,snapshot.lineups?.[id]);
      return;
    }
    get('assetRows').replaceChildren();
    if(!asset){get('assetStatus').textContent='在上方勾选账号，再点击“读取所选账号”。读取完成后可在这里切换账号。';return}
    const stamp=new Date(asset.observedAt*1000).toLocaleString('zh-CN',{hour12:false});
    if(kind==='pets'){
      const result=petView.render(get('assetRows'),asset.pets,{search:get('assetSearch').value,limit});
      const count=result.count!==null?'宠物 '+result.count+' 只':result.observedCount===null?
        '宠物数量未知':'已读取 '+result.observedCount+' 条，完整数量未知';
      get('assetStatus').textContent=`${count} · ${stamp}。品质需当前同端配置核实；词条保留原始字段和值。`;
      get('assetsMore').hidden=!result.hasMore;
      if(result.hasMore)get('assetsMore').textContent='再显示 80 条（当前 '+Math.min(limit,result.filteredCount)+' / '+result.filteredCount+'）';
    }else if(kind==='items'){
      const data=asset.items;
      const count=source=>data.sources?.[source]?.state==='ok'?unknown(data.sources[source].entryCount):'未知';
      get('assetStatus').textContent=`普通物品 ${count('items')} 种 · 限时物品 ${count('expireItems')} 个实例 · ${stamp}；名称仅为同端客户端参考。礼包抽奖历史不计入库存。`;
      const rows=[...(data.items||[]),...(data.expiringItems||[])].filter(matches);
      table(['物品','数量','来源'],rows,(tr,item)=>{
        line(tr,item.displayName||'物品 '+unknown(item.itemId),'ID '+unknown(item.itemId));
        tr.append(node('td',item.quantityState==='known'?amount(item.quantity):'未知'));
        const expiry=item.expireAt?new Date(Number(item.expireAt)*1000).toLocaleString('zh-CN',{hour12:false}):'到期时间未知';
        line(tr,item.source==='expireItems'?'限时实例':'普通背包',item.source==='expireItems'?expiry:'');
      });
      const pack=data.pack||[];
      if(pack.length){const detail=node('details');detail.append(node('summary','礼包 / 抽奖历史 '+pack.length+' 条（不作为可用库存）'));for(const entry of pack.slice(0,80))detail.append(node('p','礼包 '+unknown(entry.packId)+' · 条目 '+unknown(entry.entryId)+' · 记录 '+amount(entry.count),'muted'));get('assetRows').append(detail)}
    }else if(kind==='fish'){
      const data=asset.fish,gear=data.equipment||[],equipped=gear.filter(row=>row.has_fish===true);
      get('assetStatus').textContent=`鱼灵图鉴 ${data.books===null?'未知':(data.books||[]).length} 条 · 已装备 ${data.equipment===null?'未知':equipped.length} 位武将 · 珍珠 ${data.pearls===null?'未知':(data.pearls||[]).length} 个 · ${stamp}。仅列出角色明确关联的鱼灵，不代表完整鱼灵背包；星级尚未核实。`;
      const rows=(data.inventory||[]).filter(matches);
      table(['关联鱼灵 / 物品','背包数量','关联来源'],rows,(tr,item)=>{
        line(tr,item.displayName||'物品 '+unknown(item.item_id),'ID '+unknown(item.item_id));
        tr.append(node('td',amount(item.quantity)),node('td',(item.referenced_by||[]).map(value=>({books:'图鉴',equipment:'装备',pearls:'珍珠'})[value]||value).join(' / ')));
      });
      if(equipped.length){const detail=node('details');detail.open=true;detail.append(node('summary','武将装备关系'));for(const row of equipped)detail.append(node('p',(row.heroDisplayName||'武将 '+row.hero_id)+' · '+(row.displayName||'鱼灵 '+row.artifact_item_id)+' · 珍珠 '+unknown(row.pearl_id),'muted'));get('assetRows').append(detail)}
      const pearlState=asset.pearlRefining,pearlRows=pearlState?.pearls?.filter(matches);
      const detail=node('details');detail.append(node('summary','鱼珠固定与临时词条（'+(pearlRows===undefined?'未知':pearlRows.length)+'）'));
      detail.append(node('p','固定词条与临时词条分别展示，临时词条尚未生效。属性数值按角色原始值显示。','muted'));
      const pearlWord=attr=>attr===null?'未知':attr.attrId===0?'空':'属性 '+unknown(attr.attrId)+' · 品质 '+unknown(attr.colorId)+' · 原始值 '+unknown(attr.attrNum);
      if(pearlRows===undefined)detail.append(node('p','此快照没有返回鱼珠属性，请重新读取。','muted'));
      else if(!pearlRows.length)detail.append(node('p','当前筛选下没有鱼珠记录。','muted'));
      else for(const pearl of pearlRows.slice(0,limit)){
        const article=node('article',undefined,'pearl-state');article.append(node('b',(pearl.displayName||'鱼灵 '+unknown(pearl.artifactId))+' · 鱼珠 '+unknown(pearl.pearlId)));
        const fixed=pearl.slotMap===null?'未知':pearl.slotMap.map(attr=>'槽'+attr.slot+' '+pearlWord(attr)).join('；')||(pearl.slotMapStatus==='ok'?'空':'未知');
        article.append(node('p','固定：'+fixed+(pearl.slotMapStatus!=='ok'&&pearl.slotMap?.length?'（字段不完整）':''),'muted'));
        article.append(node('p','临时：'+(pearl.hasTemporaryAttribute===false?'无':pearlWord(pearl.tmpSlot))+'（未生效）','muted'));
        const heroes=pearl.equippedHeroIds||[];
        article.append(node('p','装备关联：'+(heroes.length?heroes.join('、')+(pearl.equippedHeroIdsComplete?'':'（尚未核全）'):pearl.equippedHeroIdsComplete?'未装备':'未知')+' · 鱼珠锁定：'+(pearl.locked===true?'是':pearl.locked===false?'否':'未知')+(pearl.relationshipStatus==='conflict'?' · 关联冲突，请核对':''),'muted'));detail.append(article);
      }
      if(pearlRows?.length>limit){get('assetsMore').hidden=false;get('assetsMore').textContent='再显示80条关联记录'}
      get('assetRows').append(detail);
    }else{
      const data=asset.refining,rows=(data.rows||[]).filter(matches);
      get('assetStatus').textContent=`读取到 ${(data.rows||[]).length} 件装备 · ${stamp}。可按装备保存追属性目标和预算；当前只预览，不自动洗练。翻面属性不代表待替换的新结果。`;
      if(asset.provider==='dianfeng')get('assetStatus').textContent=`读取到 ${(data.rows||[]).length} 件装备 · ${stamp}。显示当前装备与词条。`;
      const words=(value,status)=>value===null||status==='unknown'?'未知':value.map(attr=>{
        const numeric=['cs','wushuang'].includes(asset.provider)&&attr.attrNum!==null&&attr.allAttrNum!==null?'数值比例 '+unknown(attr.allAttrNum>0?attr.allAttrNum/1000:attr.attrNum)+'%':'原始值 '+unknown(attr.attrNum);
        return (quality[attr.colorId]||'未知品质')+' · '+(asset.attributeReference?.[attr.attrId]||'属性 '+unknown(attr.attrId))+' · '+numeric+(attr.isLocked===true?'（锁定）':attr.isLocked===null?'（锁定未知）':'');
      }).join('\n')||'空';
      table(['武将 / 部位','装备属性面','翻面属性','次数 / 目标'],rows,(tr,row)=>{
        line(tr,(row.heroDisplayName||'武将 '+row.heroId)+' · '+row.partName,'装备 ID '+unknown(row.equipId));
        tr.append(node('td',words(row.quenches,row.quenchesStatus),'asset-attributes'),node('td',words(row.quenches2,row.quenches2Status),'asset-attributes'));
        const cell=node('td'),ruleKey=row.heroId+':'+row.part,saved=snapshot.refineRules?.[id]?.rules?.[ruleKey],preview=snapshot.refineRules?.[id]?.previews?.[ruleKey];
        cell.append(node('small','普通 '+unknown(row.quenchTimes)+' / 翻面 '+unknown(row.quenchTimes2)));
        if(asset.provider!=='dianfeng'){const button=node('button',saved?'编辑目标':'设置目标');button.type='button';button.onclick=()=>openRule(id,row,asset,saved?.policy);cell.append(button);}
        if(saved)cell.append(node('small','上限 '+saved.policy.maxAttempts+' 次 · 材料预算 '+amount(saved.policy.materialBudget)));
        if(saved&&saved.policy.lockMaterialBudget!==undefined)cell.append(node('small','锁定材料预算 '+amount(saved.policy.lockMaterialBudget)+' · '+(saved.policy.autoLock?'命中后自动锁定':'保留已有锁定')));
        if(saved)for(const target of saved.policy.targets)cell.append(node('small',(asset.attributeReference?.[target.attrId]||'属性 '+target.attrId)+' · '+(target.minColor===0?'不限品质':quality[target.minColor]+'及以上')+(target.minRatio===undefined?'':' · 比例≥'+target.minRatio+'%')+' · '+target.count+'条'));
        if(preview)cell.append(node('small',preview.goalSatisfied===true?'当前已达到目标':(preview.blocked||[]).map(reason).filter((v,i,a)=>a.indexOf(v)===i).join('；')||'已保存，仅预览'));
        if(preview?.lockPreview?.candidateSlots?.length)cell.append(node('small','命中槽位预览：'+preview.lockPreview.candidateSlots.join('、')+'；当前未执行锁定'));
        tr.append(cell);
      });
    }
  }

  function addTarget(value={}){
    const list=get('refineTargets');if(list.children.length>=5){toast('最多设置 5 组目标');return}
    const row=node('div',undefined,'refine-target'),attrs=node('select'),colors=node('select'),count=node('input'),ratio=node('input');
    attrs.setAttribute('aria-label','目标属性');attrs.required=true;const p=node('option','选择目标属性');p.value='';attrs.append(p);
    const names={...(editing?.asset.attributeReference||{})};
    for(const eq of editing?.asset.refining.rows||[])for(const attr of [...(eq.quenches||[]),...(eq.quenches2||[])])if(attr.attrId&&!names[attr.attrId])names[attr.attrId]='属性 '+attr.attrId;
    if(value.attrId&&!names[value.attrId])names[value.attrId]='属性 '+value.attrId;
    for(const [id,name] of Object.entries(names)){const option=node('option',name+' · '+id);option.value=id;attrs.append(option)}
    attrs.value=String(value.attrId||'');colors.setAttribute('aria-label','最低词条品质');colors.required=true;
    const none=node('option','最低品质');none.value='';colors.append(none);
    const any=node('option','不限品质');any.value='0';colors.append(any);
    for(let i=1;i<=6;i++){const option=node('option',quality[i]+'及以上');option.value=String(i);colors.append(option)}colors.value=value.minColor===undefined?'':String(value.minColor);
    count.type='number';count.min='1';count.max='5';count.value=String(value.count||1);count.required=true;count.setAttribute('aria-label','目标词条条数');
    ratio.type='number';ratio.min='1';ratio.max='100';ratio.step='0.1';ratio.value=value.minRatio===undefined?'':String(value.minRatio);ratio.placeholder='最低数值比例 %（可选）';ratio.setAttribute('aria-label','最低词条数值比例');ratio.className='refine-ratio';
    const remove=node('button','删除');remove.type='button';remove.onclick=()=>row.remove();row.append(attrs,colors,count,remove,ratio);list.append(row);
  }

  function openRule(accountId,row,asset,policy){
    editing={accountId,row,asset};const account=snapshot.accounts.find(a=>a.id===accountId);
    get('refineRuleIdentity').textContent=account.label+' · '+(row.heroDisplayName||'武将 '+row.heroId)+' · '+row.partName;
    get('refineTargets').replaceChildren();for(const target of policy?.targets||[{}])addTarget(target);
    get('refineMaxAttempts').value=policy?.maxAttempts||'';get('refineMaterialBudget').value=policy?.materialBudget||'';
    get('refineLockMaterialBudget').value=policy?.lockMaterialBudget??'';get('refineAutoLock').checked=policy?.autoLock===true;get('refineDelayMs').value=policy?.delayMs??1000;
    get('refineRuleStatus').textContent='保存目标后可预览当前是否满足；当前消耗规则尚未核实，自动洗练未开启。';get('refineRuleDialog').showModal();
  }

  get('refineRuleForm').onsubmit=async event=>{
    event.preventDefault();if(saving||!editing)return;
    const targets=[...get('refineTargets').children].map(row=>{const target={attrId:Number(row.children[0].value),minColor:Number(row.children[1].value),count:Number(row.children[2].value)};if(row.children[4].value!=='')target.minRatio=Number(row.children[4].value);return target});
    if(!targets.length){get('refineRuleStatus').textContent='请至少添加一个目标属性';return}
    if(targets.some(target=>target.minColor===0&&target.minRatio===undefined)){get('refineRuleStatus').textContent='选择不限品质时，请填写最低数值比例';return}
    saving=true;get('saveRefineRule').disabled=true;get('closeRefineRule').disabled=true;
    try{await api('/api/refine/rules',{accountId:editing.accountId,policy:{heroId:String(editing.row.heroId),part:editing.row.part,targets,maxAttempts:Number(get('refineMaxAttempts').value),materialBudget:Number(get('refineMaterialBudget').value),lockMaterialBudget:Number(get('refineLockMaterialBudget').value),autoLock:get('refineAutoLock').checked,delayMs:Number(get('refineDelayMs').value)}});get('refineRuleDialog').close();toast('洗练目标与上限已保存，当前仅预览');await onSaved()}
    catch(error){get('refineRuleStatus').textContent=error.message}
    finally{saving=false;get('saveRefineRule').disabled=false;get('closeRefineRule').disabled=false}
  };

  return {render(next,selection,list){
    snapshot=next;selected=selection;const previous=get('assetAccount').value;
    const optionsKey=JSON.stringify(list.map(a=>[a.id,a.label,a.game]));
    if(get('assetAccount').dataset.options!==optionsKey){
      get('assetAccount').replaceChildren();
      for(const account of list){const option=node('option',account.label+' · '+account.game);option.value=account.id;get('assetAccount').append(option)}
      get('assetAccount').dataset.options=optionsKey;
    }
    if(list.some(a=>a.id===previous))get('assetAccount').value=previous;
    else{const first=list.find(a=>selected.has(a.id)&&snapshot.assets?.[a.id])||list.find(a=>snapshot.assets?.[a.id]);if(first)get('assetAccount').value=first.id}
    const spec=(snapshot.tasks||[]).find(task=>task.action==='assets_read'),chosen=snapshot.accounts.filter(a=>selected.has(a.id));
    get('assetsRead').disabled=!spec||!chosen.length||chosen.some(a=>a.state!=='verified'||!spec.providers.includes(({创世:'cs',无双:'wushuang',梦想:'dream',巅峰:'dianfeng'})[a.game]));renderBody();
  }};
};
