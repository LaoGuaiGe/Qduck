(() => {
 const $=id=>document.getElementById(id);
 const joints=[[10,'右髋转向'],[11,'右髋侧摆'],[12,'右髋前后'],[13,'右膝'],[14,'右踝'],[20,'左髋转向'],[21,'左髋侧摆'],[22,'左髋前后'],[23,'左膝'],[24,'左踝'],[30,'颈俯仰'],[31,'头俯仰'],[32,'头转向'],[33,'头侧摆'],[34,'嘴部']];
 for(const [id,label] of joints){const o=document.createElement('option');o.value=id;o.textContent=`${label} · ID ${id}`;$('id-joint').append(o);}
 let state=null,pending=false,disconnected=false;
 const k230d=!!document.querySelector('meta[name="k230d-usb"]');
 let requested=k230d&&location.hash==='#servo-id',reselect=false,confirmation=null;
 const panel=$('servo-id-panel');
 const warning=k230d?document.createElement('p'):null;
 if(warning){
  warning.hidden=true;warning.setAttribute('role','alert');warning.style.color='var(--bad)';
  panel.before(warning);
 }
 const feed=window.calibrationFeed;
 const command=body=>feed.command(body);
 function show(message,error=false){
  $('id-result').textContent=message;$('id-result').style.color=error?'#ffb9a9':'var(--accent)';
  if(warning){warning.hidden=!error||!panel.hidden;warning.textContent=warning.hidden?'':message;}
 }
 // A blocking confirm would pause the K230D owner's heartbeat.
 function ask(message,label){
  if(!k230d)return confirm(message);
  const dialog=document.createElement('dialog');
  if(!dialog.showModal)return confirm(message);
  const text=document.createElement('p'),buttons=document.createElement('div');
  const cancel=document.createElement('button'),ok=document.createElement('button');
  text.textContent=message;buttons.className='actions';cancel.textContent='取消';ok.textContent=label;
  ok.className='primary';cancel.autofocus=true;
  dialog.style.cssText='max-width:min(26rem,90vw);border:1px solid #829d9b;border-radius:14px;padding:1.25rem;color:inherit;background:var(--panel,#152428)';
  buttons.append(cancel,ok);dialog.append(text,buttons);document.body.append(dialog);
  return new Promise(resolve=>{
   cancel.onclick=()=>dialog.close();ok.onclick=()=>dialog.close('ok');
   confirmation=dialog;
   dialog.onclose=()=>{confirmation=null;dialog.remove();resolve(dialog.returnValue==='ok');};
   dialog.showModal();
  });
 }
 function unavailable(){return feed.age>1500||feed.busy||(k230d&&(disconnected||!state?.owned||!state.active));}
 function render(){
  if(!state)return;
  const active=state.active;document.body.classList.toggle('id-mode',active);$('servo-id-panel').hidden=!active;
  if(k230d&&active){
   warning.hidden=true;
   document.body.classList.remove('imu-mode');$('tab-imu').setAttribute('aria-selected','false');
  }
  $('tab-calibration').setAttribute('aria-selected',String(!active&&!document.body.classList.contains('imu-mode')));$('tab-servo-id').setAttribute('aria-selected',String(active));
  $('id-progress').value=state.checked;
  $('id-status').textContent=state.error?`扫描已停止：${state.error}`:`${state.scanning?'正在扫描':state.complete?'扫描完成':'扫描未完成或已停止'} · ${state.checked}/254 · 找到 ${state.found.length} 个 ID`;
  const old=$('id-found').dataset.ids,ids=state.found.join(',')+';'+(state.selected?.id??'');
  if(old!==ids){$('id-found').dataset.ids=ids;$('id-found').replaceChildren();for(const id of state.found){const b=document.createElement('button');b.textContent=`ID ${id}`;b.setAttribute('aria-pressed',String(state.selected?.id===id));b.onclick=()=>{$('id-single').checked=false;run({op:'id_select',id});};$('id-found').append(b);}}
  const stale=unavailable();
  const uncertain=k230d&&Array.isArray(state.scan_uncertain)?state.scan_uncertain:[];
  const target=Number($('id-joint').value),targetUnknown=uncertain.includes(target);
  for(const b of $('id-found').children)b.disabled=pending||state.scanning||(k230d&&stale);
  const selected=state.selected;$('id-selected').textContent=selected?`选中 ID ${selected.id} · ${selected.torque==null?'状态未知 · '+(selected.error||'等待读取'):selected.torque?'已上力 · 请轻轻试扭确认实物':'已断力'} · 原始位置 ${selected.position_raw??'—'}`:'尚未选中舵机';
  if(k230d){
   if(state.busy)$('id-status').textContent='另一标定页正在分配 ID。请在原页面继续，或等它退出后再进入。';
   else if(uncertain.length){
    $('id-status').textContent+=' · '+uncertain.length+' 个地址回复异常（ID '+uncertain.slice(0,8).join('、')+(uncertain.length>8?'…':'')+'）。';
    if(targetUnknown)$('id-status').textContent+='目标 ID '+target+' 无法确认空闲，请检查接线并重新扫描。';
   }
   $('id-joint').disabled=pending||state.scanning||stale;
   $('id-single').disabled=$('id-joint').disabled||reselect||selected?.torque!==false;
  }
  $('id-scan').disabled=pending||state.scanning||stale;$('id-stop').disabled=pending||!state.scanning||stale;
  $('id-hold').disabled=pending||state.scanning||!selected||selected.torque!==false||!state.found.includes(selected.id)||Boolean(state.error)||stale||reselect;
  $('id-relax').disabled=pending||state.scanning||!selected||stale;
  $('id-change').disabled=$('id-hold').disabled||!$('id-single').checked||targetUnknown;
 }
 async function refresh(){return feed.read();}
 async function run(body){
  if(pending)return;
  pending=true;render();
  try{
   const r=await command(body);show(r.message);
   if(['id_enter','id_scan','id_select'].includes(body.op))reselect=false;
   if(body.op==='id_change')$('id-single').checked=false;
   try{await refresh();}catch(e){show(r.message+'。状态刷新失败，请核对反馈后再操作。',true);}
  }catch(e){show(e.message,true);}
  finally{pending=false;render();}
 }
 $('tab-servo-id').onclick=()=>{if(!k230d||!state?.active)return run({op:'id_enter'});};
 $('tab-calibration').onclick=()=>{if(state?.active)return run({op:'id_exit'});else render();};
 $('id-scan').onclick=()=>{$('id-single').checked=false;run({op:'id_scan'});};$('id-stop').onclick=()=>run({op:'id_stop'});
 $('id-hold').onclick=async()=>{
  const id=state?.selected?.id;
  if(!await ask(`将 ID ${id} 上力并保持当前位置。请承托好机器人，轻轻试扭确认是哪只舵机，勿强行拧动。`,'确认上力'))return;
  if(k230d&&(unavailable()||$('id-hold').disabled||id!==state.selected?.id))return show('状态已变化，请重新确认所选舵机。',true);
  return run({op:'id_hold',id});
 };
 $('id-relax').onclick=()=>run({op:'id_relax',id:state?.selected?.id});$('id-single').onchange=render;
 if(k230d)$('id-joint').onchange=render;
 $('id-change').onclick=async()=>{
  const sid=state?.selected?.id,new_id=Number($('id-joint').value);
  if(!await ask(`确认只有一只舵机使用 ID ${sid}？同号舵机无法区分，一次只能接一只同号舵机。将 ID ${sid} 改为 ${new_id}（永久保存）。`,'确认写入'))return;
  if(k230d&&(unavailable()||$('id-change').disabled||sid!==state.selected?.id||new_id!==Number($('id-joint').value)||!$('id-single').checked))return show('状态已变化，未写入。请重新确认。',true);
  return run({op:'id_change',id:sid,new_id,single_confirmed:$('id-single').checked});
 };
 // New-machine settings stay reachable while calibration retains the serial port.
 if(!k230d)$('nav-settings').addEventListener('click',event=>{if(!state?.active)return;event.stopImmediatePropagation();event.preventDefault();const u=new URL('/navigate',location.href);u.port=document.querySelector('meta[name="setup-port"]').content;u.search='?target=setup&source=calibration';location.assign(u.href);},true);
 feed.subscribe(next=>{
  const previous=state;state=next.id_setup;
  if(k230d&&(!state?.owned||previous?.selected?.id!==state.selected?.id||state.selected?.torque!==false)){
   $('id-single').checked=false;
   if(confirmation?.open)confirmation.close();
  }
  if(disconnected){
   show(reselect?'连接已恢复，请重新点选舵机核对反馈。':'连接已恢复，请重新扫描后再写入');
   disconnected=false;
  }
  render();
  if(requested&&!document.hidden){
   requested=false;
   history.replaceState(history.state,'',location.pathname+location.search);
   if(!state?.active)run({op:'id_enter'});
  }
 });
 feed.onError(()=>{
  disconnected=true;
  if(k230d){
   $('id-single').checked=false;
   if(confirmation?.open)confirmation.close();
   reselect=!!state?.selected;
  }
  if(!k230d||requested||state?.active)show('连接暂不可用，写入已禁用；正在自动重试',true);
  render();
 });
 document.addEventListener('calibration-command-state',render);
})();
