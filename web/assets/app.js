const $=id=>document.getElementById(id);
const usbMonitor=!!document.querySelector('meta[name="k230d-usb"]');
const timelyControl=usbMonitor||document.querySelector('meta[name="m2-control-timing"]')?.content==='1';
const {t,error:translateError}=controlLocale;
// Theme state is shared with connection setup; it never sends control requests.
function setTheme(theme){
 const selected=theme==='day'?'day':'night';
 document.documentElement.dataset.theme=selected;
 renderTheme();
 try{localStorage.setItem('easyduck-theme',selected);}catch(_){}
}
function renderTheme(){
 const day=document.documentElement.dataset.theme==='day';
 $('theme-button').textContent=day?t('☾ 暗色'):t('☼ 亮色');
 $('theme-button').setAttribute('aria-pressed',String(day));
}
controlLocale.init($('control-language'),()=>{
 renderTheme();
 renderCall();
 renderNotice();
 renderTorqueNotice();
});
const appearanceParams = new URLSearchParams(location.search);
const requestedTheme = appearanceParams.get('theme');
if(['day','night'].includes(requestedTheme))setTheme(requestedTheme);
else try{setTheme(localStorage.getItem('easyduck-theme'));}catch(_){setTheme('night');}
document.addEventListener('easyduck-appearance',()=>{
 if(appearanceParams.get('nativeUi')!=='1')return;
 const appearance=new URLSearchParams({lang:controlLocale.language,theme:document.documentElement.dataset.theme});
 location.href='easyduck-ui://appearance?'+appearance;
});
$('theme-button').onclick=()=>{
 setTheme(document.documentElement.dataset.theme==='day'?'night':'day');
 document.dispatchEvent(new Event('easyduck-appearance'));
};
let statusBusy=false, commandRequest=null, commandPending=false, commandSequence=0;
const controlId=globalThis.crypto?.randomUUID?.()||`${Date.now()}-${Math.random().toString(16).slice(2)}`;
let controlGeneration=null, webAllowed=false, k230dOwner=false, k230dStopping=false;
function resetInput(){keys.clear();cancelCall();for(const i of [0,3])$('head'+i).value=0;zero();}
$('use-web').onclick=async()=>{try{resetInput();if(!usbMonitor)await postCommand({twist:[0,0,0],head:[0,0,0,0],mouth:0});await post('control',{preference:'web'});}catch(e){showError(e);}};
$('use-pad').onclick=async()=>{try{resetInput();await post('control',{preference:'auto'});}catch(e){showError(e);}};
function releasePage(){if(timelyControl)cancelPosts();if(usbMonitor&&!k230dOwner)return Promise.resolve();k230dOwner=false;return fetch('/api/release',{method:'POST',keepalive:true,headers:{'Content-Type':'application/json','X-Control-Id':controlId},body:'{}'}).catch(()=>{});}
async function post(path, body, {signal, sequence}={}){const headers={'Content-Type':'application/json','X-Control-Id':controlId};if(timelyControl&&sequence==null)sequence=++commandSequence;if(sequence!=null)headers['X-Control-Sequence']=String(sequence);const r=await fetch('/api/'+path,{method:'POST',headers,body:JSON.stringify(body),signal});const x=await r.json();if(!r.ok)throw new Error(x.detail||'请求未完成，请重试');return x;}
let noticeUntil=0,skillBusy=false,currentNotice=null;
function renderNotice(){
 if(Date.now()>noticeUntil||!currentNotice)return;
 const {message,error,values}=currentNotice;
 $('message').textContent=error?translateError(message):t(message,values?.action?{action:t(values.action)}:values);
 $('message').classList.toggle('error',error);
 $('message').title=error?message:'';
}
function notice(message,error=false,values){noticeUntil=Date.now()+4000;currentNotice={message,error,values};renderNotice();}
function showError(e){notice(e.message,true);}
async function setMode(mode){if(mode!=='off'&&!webAllowed)return;
 // The mode POST shares the command sequence. Avoid overtaking it with
 // the next periodic tick, without waiting through a transport outage.
 const windowEnd=timelyControl&&mode!=='off'
   ? {at:Math.min(performance.now()+55,lastAckStart+100)} : null;
 if(timelyControl){modeWindow=windowEnd;cancelPosts();keys.clear();resetSticks[0]();updateMotion();}
 if(usbMonitor&&mode==='off'){k230dStopping=true;k230dOwner=false;webAllowed=false;commandPending=false;commandRequest?.abort();resetInput();}
 try{await post('mode',{mode});notice(mode==='off'?'已发送断力请求':mode==='hold'?'已发送默认站姿请求':'已发送开启行走请求');}catch(e){showError(e);}
 finally{if(modeWindow===windowEnd)modeWindow=null;}}
document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>setMode(b.dataset.mode));
document.querySelectorAll('[data-skill]').forEach(button=>button.onclick=async()=>{
 if(!webAllowed||skillBusy||button.disabled)return;
 skillBusy=true;
 const label=button.dataset.skill==='sit_toggle'?'坐下 / 起立':'捡物';button.disabled=true;
 try{zero();await post('skill',{skill:button.dataset.skill});notice('已发送{action}请求',false,{action:label});}catch(e){showError(e);}finally{skillBusy=false;}
});
$('head-zero').onclick=()=>{resetSticks[1]();for(const i of [0,3])$('head'+i).value=0;sendCommand();};
for(const input of document.querySelectorAll('#head-controls input'))input.oninput=()=>sendCommand();
$('speed').oninput=()=>{$('speed-value').textContent=$('speed').value+'%';updateMotion();sendCommand();};
$('stop').onclick=()=>{if(!usbMonitor)zero();setMode('off')};
const keys=new Set(), sticks={left:{x:0,y:0},right:{x:0,y:0}}, resetSticks=[];
let motion=[0,0,0];
const deadzone=v=>Math.abs(v)<.1?0:v;
function updateMotion(){
  const key=(a,b)=>keys.has(a)-keys.has(b);
  motion=[keys.has('w')||keys.has('s')?key('w','s')*.2:deadzone(sticks.left.y)*.4,
    0, keys.has('a')||keys.has('d')?key('a','d')*.5:deadzone(-sticks.left.x)];
  motion=motion.map(value=>value*Number($('speed').value)/100);
}
async function postCommand(body, request=new AbortController()){
  const timer=setTimeout(()=>request.abort(),500);
  try{return await post('command',body,{signal:request.signal,sequence:++commandSequence});}
  finally{clearTimeout(timer);}
}
// Leave room for one fresh command while an earlier response
// is delayed. Never enqueue joystick samples or retry a previous body.
const controlPosts=new Set();
let modeWindow=null,lastAckStart=-Infinity;
function cancelPosts(){
  for(const p of controlPosts)p.request.abort();
  controlPosts.clear();
}
async function sendCurrent(priority){
  const now=performance.now();
  if(!priority&&modeWindow&&now<modeWindow.at)return;
  if(controlPosts.size>=2)return;
  for(const p of controlPosts)if(now-p.start<90)return;
  const p={request:new AbortController(),start:now,seq:commandSequence+1};
  controlPosts.add(p);
  try{
    await postCommand(commandBody(),p.request);
    if(!controlPosts.has(p))return;
    lastAckStart=p.start;
    // The board has accepted this sequence. Older POSTs cannot supersede
    // it, even if aborting a request cannot recall bytes already sent.
    for(const old of controlPosts)if(old.seq<p.seq){
      controlPosts.delete(old);
      old.request.abort();
    }
  }catch(e){
    if(controlPosts.has(p)&&e.name!=='AbortError'&&
       !(e.message==='已忽略过期指令'&&p.seq<commandSequence))showError(e);
  }finally{controlPosts.delete(p);}
}
function commandBody(){
  // The gateway squares vocal. Give the sound an audible start while the mouth ramps.
  const vocal=Math.sqrt(callVolume());
  return {twist:[...motion],head:[+$('head0').value,-deadzone(sticks.right.y),-deadzone(sticks.right.x),+$('head3').value],mouth:callLevel*30,vocal};
}
async function sendCommand(priority=false){
  if(timelyControl&&priority)cancelPosts();
  if(pageClosing||(usbMonitor&&!k230dOwner))return;
  if(timelyControl&&document.hidden&&(!priority||motion.some(v=>v!==0)))return;
  if(timelyControl)return sendCurrent(priority);
  if(commandRequest&&!priority){commandPending=true;return;}
  const previous=commandRequest;
  const request=new AbortController();
  commandRequest=request;commandPending=false;
  previous?.abort();
  try{await postCommand(commandBody(),request);}
  catch(e){if(commandRequest===request&&e.name!=='AbortError')showError(e);}
  finally{
    if(commandRequest===request){
      commandRequest=null;
      if(commandPending)sendCommand();
    }
  }
}
function joystick(id,side){
  const zone=$(id),knob=zone.firstElementChild;
  let pointer=null;
  function reset(){
    const old=pointer;pointer=null;
    sticks[side]={x:0,y:0};knob.style.transform='translate(0px,0px)';
    if(old!==null&&zone.hasPointerCapture(old))zone.releasePointerCapture(old);
  }
  resetSticks.push(reset);
  function move(e){
    if(!webAllowed)return;
    const b=zone.getBoundingClientRect(),radius=(zone.clientWidth-knob.offsetWidth)/2;
    let dx=e.clientX-b.left-b.width/2,dy=e.clientY-b.top-b.height/2;
    const distance=Math.hypot(dx,dy);
    if(distance>radius){dx*=radius/distance;dy*=radius/distance;}
    knob.style.transform=`translate(${dx}px,${dy}px)`;
    sticks[side]={x:dx/radius,y:-dy/radius};updateMotion();
  }
  zone.onpointerdown=e=>{if(!webAllowed||pointer!==null||e.button!==0)return;e.preventDefault();pointer=e.pointerId;zone.setPointerCapture(pointer);move(e);sendCommand();};
  zone.onpointermove=e=>{if(e.pointerId===pointer)move(e);};
  const release=e=>{if(e.pointerId!==pointer)return;reset();updateMotion();sendCommand(true);};
  zone.onpointerup=zone.onpointercancel=zone.onlostpointercapture=release;
}
joystick('joy-left','left');joystick('joy-right','right');
function zero(){cancelCall();keys.clear();resetSticks.forEach(reset=>reset());updateMotion();sendCommand(true);}
const callStartVolume=timelyControl ? .2 : .8;
function callVolume(){return callHeld?callStartVolume+(1-callStartVolume)*callLevel:0;}
let callPointer=null,callHeld=false,callLevel=0,callTick=performance.now();
function renderCall(){
 $('call').setAttribute('aria-pressed',String(callHeld));
 const level=timelyControl?callVolume():callLevel;
 $('call').style.setProperty('--call-level',`${Math.round(level*100)}%`);
 $('call-level').textContent=level>0?`${callHeld?t('鸣叫'):t('回落中')} ${Math.round(level*100)}%`:t('按得越久，叫声越响');
}
function startCall(){
 callHeld=true;callTick=performance.now();
 renderCall();sendCommand(true);
}
function releaseCall(){
 const id=callPointer;callPointer=null;callHeld=false;callLevel=0;
 if(id!==null&&$('call').hasPointerCapture(id))$('call').releasePointerCapture(id);
 renderCall();sendCommand(true);
}
function cancelCall(){callHeld=false;callLevel=0;const id=callPointer;callPointer=null;
 if(id!==null&&$('call').hasPointerCapture(id))$('call').releasePointerCapture(id);renderCall();}
$('call').onpointerdown=e=>{if(!webAllowed||callPointer!==null||e.button!==0)return;e.preventDefault();callPointer=e.pointerId;$('call').setPointerCapture(e.pointerId);startCall();};
$('call').onpointerup=$('call').onpointercancel=$('call').onlostpointercapture=e=>{if(e.pointerId===callPointer)releaseCall();};
$('call').onkeydown=e=>{if((e.key==='Enter'||e.key===' ')&&webAllowed&&!e.repeat){e.preventDefault();startCall();}};
$('call').onkeyup=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();releaseCall();}};
$('call').onblur=()=>{if(callHeld)releaseCall();};
setInterval(()=>{const now=performance.now(),dt=Math.min((now-callTick)/1000,.1);callTick=now;
 if(!webAllowed){if(callLevel||callHeld)cancelCall();return;}
 const next=callHeld?Math.min(1,callLevel+dt/.35):Math.max(0,callLevel-dt/.45);
 if(next!==callLevel){callLevel=next;renderCall();sendCommand();}
},50);
function keyCommand(){updateMotion();sendCommand();}
window.addEventListener('keydown',e=>{if(['INPUT','TEXTAREA','SELECT','BUTTON'].includes(e.target.tagName)||e.target.isContentEditable)return;if(e.code==='Space'){e.preventDefault();$('stop').click();return;}const k=e.key.toLowerCase();if(webAllowed&&'wasd'.includes(k)&&k.length===1){e.preventDefault();keys.add(k);keyCommand();}});
window.addEventListener('keyup',e=>{const k=e.key.toLowerCase();if(keys.delete(k)){updateMotion();sendCommand(true);}});
window.addEventListener('blur',()=>{keys.clear();zero();});
document.addEventListener('visibilitychange',()=>{
  if(document.hidden){zero();closeStatusStream();}
  else openStatusStream();
});
let controlSocket=null,pageClosing=false;
function connectControl(){
  if(pageClosing||(usbMonitor&&(!k230dOwner||controlSocket)))return;
  const scheme=location.protocol==='https:'?'wss:':'ws:';
  const socket=new WebSocket(`${scheme}//${location.host}/api/connection?client=${encodeURIComponent(controlId)}`);
  controlSocket=socket;
  socket.onclose=()=>{
    if(controlSocket!==socket)return;
    controlSocket=null;
    if(!pageClosing)setTimeout(connectControl,500);
  };
}
window.addEventListener('pagehide',()=>{pageClosing=true;closeStatusStream();releasePage();controlSocket?.close();});
window.addEventListener('pageshow',()=>{if(pageClosing){pageClosing=false;connectControl();openStatusStream();}});
connectControl();
setInterval(()=>{if(!pageClosing&&!document.hidden&&!commandRequest)sendCommand();},50);
let statusStream=null, streamedStatus=null, streamedAt=-Infinity;
function openStatusStream(){
  if(usbMonitor||pageClosing||document.hidden||statusStream||typeof EventSource!=='function')return;
  const source=new EventSource(`/api/status-stream?client=${encodeURIComponent(controlId)}`);
  statusStream=source;
  source.onmessage=event=>{
    if(source!==statusStream)return;
    streamedStatus=JSON.parse(event.data);
    streamedAt=performance.now();
  };
}
function closeStatusStream(){
  statusStream?.close();
  statusStream=null;streamedStatus=null;streamedAt=-Infinity;
}
openStatusStream();
const torqueReasons = {
  imu: '姿态传感器（IMU）反馈丢失或超时。',
  feedback: '主控未收到完整的舵机反馈。',
  command: '主控等待控制指令超时。',
  deadline: '主控没有按时完成这一轮控制。',
  arm: '主控未能确认舵机上力。',
  output: '主控发送舵机指令失败。',
  inference: '动作计算异常。',
  low_battery: '低电量触发了保护。',
  manual: '主控收到手动断力指令。',
  park: '机器人停止后按流程松开了舵机。',
  link_lost: '控制端连接曾断开，触发了保护。'
};
const torqueOffPhases = new Set(['xgo_off', 'limp', 'low_battery_locked']);
const torqueHeldPhases = new Set(['xgo_hold', 'held', 'stand', 'homing', 'limp_fall', 'limp_pose', 'low_battery_sitting']);
let torqueNotice = null;
let lastTorqueReason = null;
let poweredHealthReason = null;

function readTorqueReason(value) {
  if (typeof value !== 'string') return null;
  const match = /^(?:m2|k230d):([a-z_]+)(?=:|$)/.exec(value);
  return match ? {raw:value, code:match[1]} : null;
}

function updateTorqueNotice(status) {
  const health = readTorqueReason(status?.health?.torque_off_reason);
  const usableHealth = health?.raw === poweredHealthReason ? null : health;
  const age = status?.feedback_age_ms;
  if (status?.connection_error || !Number.isFinite(age) || age < 0 || age >= 500) {
    torqueNotice = {kind:'unknown', reason:usableHealth || lastTorqueReason};
  } else {
    const phase = status.state?.policy;
    const powered = status.enabled === true || status.state?.enabled === true || torqueHeldPhases.has(phase);
    if (powered) {
      // Health and state are polled separately. A lingering health reason may
      // describe the previous release even though torque has since resumed.
      poweredHealthReason = health?.raw || lastTorqueReason?.raw || poweredHealthReason;
      lastTorqueReason = torqueNotice = null;
    } else if (torqueOffPhases.has(phase)) {
      const limits = status.state?.move?.limited_by;
      const fromState = Array.isArray(limits) && limits.map(readTorqueReason).find(Boolean);
      // Feedback frames are newer than the periodic health snapshot.
      lastTorqueReason = fromState || usableHealth;
      torqueNotice = lastTorqueReason ? {kind:'off', reason:lastTorqueReason} : null;
    } else {
      torqueNotice = {kind:'unconfirmed', reason:usableHealth || lastTorqueReason};
    }
  }
  renderTorqueNotice();
}

function describeTorqueReason(reason) {
  if (!reason) return null;
  if (reason.raw === 'm2:fall') return t('机身倾斜超过保护角度，请先断力并扶正机身。');

  const home = /^m2:arm:(?:(?:bus transaction failed|bus): )*M2 HOME refused for ID ([1-9]\d{0,2}): current -?\d+, target -?\d+, distance \d+ counts \(at least half a turn\)(?:; [^\r\n]+)?$/.exec(reason.raw);
  if (home) return t('舵机 ID {id} 的回零行程达到半圈保护阈值，本次回零未执行。请保持断力。', {id: home[1]});

  const turn = /^m2:feedback:(?:(?:bus transaction failed|bus): )*M2 turn changed with torque on for ID ([1-9]\d{0,2}): current -?\d+, offset -?\d+ -> -?\d+ counts(?:; [^\r\n]+)?$/.exec(reason.raw);
  if (turn) return t('舵机 ID {id} 检测到跨圈，已触发保护。请保持断力。', {id: turn[1]});

  return t(Object.hasOwn(torqueReasons, reason.code)
    ? torqueReasons[reason.code] : '主控报告了保护事件，具体原因未识别。');
}

function renderTorqueNotice() {
  const banner = $('torque-notice');
  if (!torqueNotice) {
    banner.hidden = true;
    return;
  }
  const {kind, reason} = torqueNotice;
  const detail = describeTorqueReason(reason);
  const unknown = kind !== 'off';
  const title = kind === 'unknown' ? t('反馈暂不可用，当前是否断力未确认') :
    kind === 'unconfirmed' ? t('当前是否断力未确认') :
    reason?.code === 'arm' ? t('上力未确认') : t('主控报告断力');
  const description = unknown ?
    (detail ? t('最近一次主控报告：{reason}', {reason: detail}) : t('等待机器人反馈更新。')) : detail;
  if ($('torque-title').textContent !== title) $('torque-title').textContent = title;
  if ($('torque-detail').textContent !== description) $('torque-detail').textContent = description;
  banner.dataset.kind = kind;
  banner.hidden = false;
}

// JOINT_IDS and DEFAULT_POSITION from the M2 robotd, in feedback order (radians).
const domiHomeJoints = [
  [20, '左髋偏航', 0.0782], [21, '左髋侧摆', 0.0614], [22, '左髋俯仰', 1.2164],
  [23, '左膝', 0.6504], [24, '左踝', 0.2347], [30, '颈部俯仰', -0.5123],
  [31, '头部俯仰', -0.4924], [32, '头部偏航', 0.0337], [33, '头部侧摆', 0.0874],
  [34, '嘴部', 0.0123], [10, '右髋偏航', -0.0430], [11, '右髋侧摆', -0.0092],
  [12, '右髋俯仰', -1.4021], [13, '右膝', -0.8237], [14, '右踝', -0.2945]
];
const domiHomeMaxAge = 350;
let domiHomePreview = null;
let domiHomePreviewDeadline = null;
let domiHomePreviewTimer = null;

function domiHomeWarnings(status, transportAge) {
  const age = status?.feedback_age_ms;
  const state = status?.state;
  const models = status?.models;
  if (!Number.isFinite(age) || age < 0 || !Number.isFinite(transportAge) || transportAge < 0
      || age + transportAge >= domiHomeMaxAge || status.connection_error !== ''
      || status.backend !== 'xgoduck control flow in robotd; QDuck RK3576 1910 hardware'
      || status.enabled !== false || state?.enabled !== false || state.policy !== 'xgo_off'
      || models?.accepted !== true || models.walk !== 'line-5879.onnx' || models.stand !== 'stand.onnx') return [];
  const ids = status.ids;
  const joints = state.joints;
  if (!Array.isArray(ids) || !Array.isArray(joints)
      || ids.length !== domiHomeJoints.length || joints.length !== domiHomeJoints.length
      || !domiHomeJoints.every(([id], i) => ids[i] === id && Number.isFinite(joints[i]))) return [];
  return domiHomeJoints.filter(([, , home], i) => Math.abs(joints[i] - home) >= Math.PI);
}

function hideDomiHomePreview() {
  if (domiHomePreviewTimer !== null) clearTimeout(domiHomePreviewTimer);
  domiHomePreviewTimer = domiHomePreviewDeadline = null;
  if (domiHomePreview) {
    domiHomePreview.hidden = true;
    domiHomePreview.textContent = '';
  }
}

function expireDomiHomePreview() {
  if (domiHomePreviewDeadline !== null && performance.now() >= domiHomePreviewDeadline) {
    hideDomiHomePreview();
  }
}

function updateDomiHomePreview(status, transportAge = 0) {
  const warnings = domiHomeWarnings(status, transportAge);
  if (!warnings.length) {
    hideDomiHomePreview();
    return;
  }
  if (!domiHomePreview) {
    const cameraPanel = document.querySelector('.camera-panel');
    if (!cameraPanel) return;
    domiHomePreview = document.createElement('div');
    domiHomePreview.id = 'domi-home-preview';
    domiHomePreview.setAttribute('role', 'status');
    domiHomePreview.setAttribute('aria-atomic', 'true');
    Object.assign(domiHomePreview.style, {
      pointerEvents: 'none', color: 'var(--danger)', background: 'var(--panel)',
      border: '1px solid var(--danger)', borderRadius: '8px', margin: '4px 6px',
      padding: '4px 8px', fontSize: '13px', lineHeight: '1.35', overflowWrap: 'anywhere'
    });
    cameraPanel.append(domiHomePreview);
  }
  const [id, name] = warnings[0];
  const joints = warnings.length === 1 ? id + ' 号' + name :
    warnings.length + ' 个关节（ID ' + warnings.map(([joint]) => joint).join('、') + '）';
  const text = joints + '有跨圈风险。请保持断力，轻放到标定 HOME 附近，勿硬掰。';
  if (domiHomePreview.textContent !== text) domiHomePreview.textContent = text;
  domiHomePreview.hidden = false;

  const remaining = domiHomeMaxAge - status.feedback_age_ms - transportAge;
  const deadline = performance.now() + remaining;
  if (domiHomePreviewTimer !== null) clearTimeout(domiHomePreviewTimer);
  domiHomePreviewDeadline = deadline;
  domiHomePreviewTimer = setTimeout(() => {
    if (domiHomePreviewDeadline === deadline) hideDomiHomePreview();
  }, Math.ceil(remaining));
}

// Display only telemetry fields provided by robotd.
// Missing counters or per-servo torque remain unknown.
setInterval(async()=>{expireDomiHomePreview();if(statusBusy||document.hidden)return;statusBusy=true;
const statusAbort=new AbortController(),statusTimer=setTimeout(()=>statusAbort.abort(),2500);
let statusReceived=false;
try{
const previewStart=performance.now();
let s=streamedStatus;
let previewDelay=s ? previewStart-streamedAt : 0;
if(!s||performance.now()-streamedAt>1000){
  const r=await fetch('/api/status',{headers:{'X-Control-Id':controlId},signal:statusAbort.signal});
  if(!r.ok)throw new Error('机器人状态读取失败，请检查连接');
  s=await r.json();
  previewDelay=performance.now()-previewStart;
}
statusReceived=true;
updateTorqueNotice(s);
updateDomiHomePreview(s,previewDelay);
const fresh=s.feedback_age_ms!=null&&s.feedback_age_ms<1500&&!s.connection_error;
const control=s.control||{};
if(usbMonitor){
 if(s.monitor)k230dStopping=false;
  const previousOwner=k230dOwner;
  k230dOwner=!!s.this_page&&!s.monitor&&!k230dStopping;
  if(previousOwner&&!k230dOwner)resetInput();
 if(k230dOwner)connectControl();
}
if(controlGeneration!==control.generation){resetInput();controlGeneration=control.generation;}
webAllowed=fresh&&control.owner==='web'&&control.ready&&s.this_page&&(!usbMonitor||(!k230dStopping&&s.imu_ok&&!!s.models?.walk));
$('control-owner').textContent=control.owner==='pad'?t('手柄'):control.owner==='web'?t('网页'):t('等待连接');
$('pad-connection').textContent=control.pad_connected?t('已连接'):t('未连接');
$('control-rule').textContent=(control.preference==='web'?t('已指定网页'):t('手柄优先'))+(control.ready?'':t(' · 等待控制归零'));
for(const b of document.querySelectorAll('[data-mode]'))if(b.dataset.mode!=='shadow')b.disabled=!webAllowed;
for(const input of document.querySelectorAll('#head-controls input'))input.disabled=!webAllowed;
const fmt=(n,d=1)=>typeof n==='number'?n.toFixed(d):'—';
const modeLabel={off:t('最近请求：断力'),hold:t('最近请求：默认站姿'),policy:t('最近请求：行走'),robotd:t('正在查看主控状态')};
$('rx').textContent=fmt(s.feedback_hz)+' Hz';$('rl').textContent=fmt(s.loop_hz)+' Hz';
$('imu').textContent=s.imu_ok==null?t('未知'):s.imu_ok?t('就绪'):t('未就绪');
$('mode').textContent=modeLabel[s.mode]||s.mode;
$('online-dot').classList.toggle('online',fresh);$('connection-label').textContent=fresh?t('机器人在线'):t('状态未就绪');
const phase=s.state?.policy;
// A running posture/pick/recovery is still an enabled policy. Older daemons
// lack the gate field; only infer enabled from phases that actually run a model.
const policyEnabled=typeof s.enabled==='boolean'?s.enabled:['xgo_walk','xgo_sit','xgo_rise','xgo_pick','xgo_getup','xgo_default_pose'].includes(phase);
const driveButton=document.querySelector('[data-mode=policy]');driveButton.querySelector('b').textContent=policyEnabled?t('行走已开启'):t('开启行走');driveButton.disabled=!webAllowed||policyEnabled;
const phases={xgo_off:t('策略已关闭'),xgo_hold:t('保持姿态'),held:t('保持姿态'),stand:t('站姿'),xgo_walk:t('行走模式'),xgo_getup:t('倒地恢复中'),xgo_default_pose:t('准备起身'),xgo_sit:t('坐姿'),xgo_rise:t('起立／站姿保持'),xgo_pick:t('捡物中'),xgo_roulade:t('滚翻中'),xgo_jump:t('跳跃中'),limp:t('已断力')};
$('robot-phase').textContent=phases[phase]||(phase?t('其他状态'):t('等待读取状态'));
const voltage=s.health?.battery?.volts;
const percent=s.health?.battery?.percent;
$('battery').textContent=typeof percent==='number'?Math.round(percent)+'%':typeof voltage==='number'?voltage.toFixed(2)+' V':'—';$('battery').title=typeof voltage==='number'?voltage.toFixed(2)+' V':'';
$('control-guide').textContent=webAllowed?t('网页已接管，可以操作'):control.owner==='pad'?t('手柄正在控制'):t('点击「用网页控制」开始');
$('use-web').disabled=webAllowed;$('use-pad').disabled=control.preference==='auto';
for(const zone of document.querySelectorAll('.joy'))zone.setAttribute('aria-disabled',String(!webAllowed));
$('call').disabled=!webAllowed;$('speed').disabled=!webAllowed;$('head-zero').disabled=!webAllowed;
if(Date.now()>noticeUntil){$('message').textContent=(s.last_error?translateError(s.last_error):'')||(webAllowed?t('摇杆松手停止移动；动作按钮按一次执行一次。'):t('网页未接管，摇杆与动作按钮暂不可用。'));$('message').title=s.last_error||'';$('message').classList.toggle('error',!!s.last_error);}
for(const button of document.querySelectorAll('[data-skill]')){button.hidden=!s.models?.[button.dataset.model];button.disabled=skillBusy||!webAllowed||!policyEnabled||phase!=='xgo_walk'&&!(button.dataset.skill==='sit_toggle'&&['xgo_sit','xgo_rise'].includes(phase))&&!(button.dataset.skill==='ground_pick'&&phase==='xgo_rise');}


const state=s.state||{},recovery=s.recovery||{};
$('recovery-phase').textContent=state.policy||'—';$('active-model').textContent=s.active_model||'—';
$('tilt-angle').textContent=recovery.angle_deg==null?'—':fmt(recovery.angle_deg)+'°';
$('recovery-timer').textContent=state.policy==='xgo_default_pose'?t('原版默认姿态保持 1 秒'):state.policy==='xgo_getup'?t('原版倒地恢复'):state.policy==='xgo_pick'?t('原版 4 秒捡物周期'):'—';
for(const [id,values]of [['gyro-values',s.gyro],['gravity-values',s.gravity]])$(id).textContent=values?values.map(x=>x.toFixed(3)).join(' / '):'—';
$('command-health').textContent=t('请求 {requested} · 应用 {applied} · 限制 {limits}',{
 requested:(state.move?.requested||[]).map(x=>fmt(x,3)).join(' / '),
 applied:(state.move?.applied||[]).map(x=>fmt(x,3)).join(' / '),
 limits:(state.move?.limited_by||[]).join(', ')||t('无')
});
if(s.angles)$('joints').innerHTML=s.motors.map((id,i)=>`<tr><td>${id}</td><td>${fmt(s.angles[i])}</td><td>${fmt(s.targets[i])}</td></tr>`).join('');
$('runtime-log').textContent=s.recent_log||t('暂无日志');
const cal=s.calibration||{},calTime=t=>t==null?'—':new Date(t*1000).toLocaleString(controlLocale.language,{hour12:false});
const calLabel={applied:t('已生效（推断）'),pending_restart:t('已保存，待重启robotd生效'),unsupported:t('当前robotd不读网页标定'),unknown:t('未知')}[cal.state]||t('未知');
$('calibration-status').textContent=t('标定状态：{status} · 文件 {file} · 保存于 {saved}（修改 {modified}） · robotd {daemon} 启动于 {started}{error}。robotd不记录已加载哪份标定，“已生效”按文件修改时间早于robotd启动时间推断。',{
 status:calLabel,file:cal.file_sha256||'—',saved:cal.saved_at||'—',modified:calTime(cal.file_mtime),
 daemon:(cal.robotd_sha256||'—').slice(0,8),started:calTime(cal.robotd_started),
 error:cal.error?' · '+translateError(cal.error):''
});
$('calibration-status').className=cal.state==='applied'?'hint':'warn';
if(usbMonitor)window.k230dFeedback(s);
}catch(e){if(!statusReceived){updateTorqueNotice(null);updateDomiHomePreview(null);}webAllowed=false;k230dOwner=false;resetInput();$('online-dot').classList.remove('online');$('connection-label').textContent=t('连接中断');$('control-guide').textContent=t('等待机器人重新连接');for(const b of document.querySelectorAll('[data-mode],[data-skill],#call'))b.disabled=true;showError(e.name==='AbortError'?new Error('机器人状态读取超时，请检查连接'):e);}finally{clearTimeout(statusTimer);statusBusy=false;}},250);

function navigationURL(target){
 const url=new URL('/navigate',location.href);url.port=location.protocol==='https:'?'':document.querySelector('meta[name="setup-port"]').content;url.searchParams.set('target',target);url.searchParams.set('source','control');url.searchParams.set('lang',controlLocale.language);return url.href;
}
for(const [id,target] of [['nav-settings','setup'],['nav-calibration','calibration']]){
 const link=$(id);link.href=navigationURL(target);
 link.onclick=async event=>{event.preventDefault();if(pageClosing)return;let destination;try{destination=await window.easyduckNavigation(link.href);}catch(error){showError(error);return;}pageClosing=true;cancelCall();keys.clear();resetSticks.forEach(reset=>reset());updateMotion();await releasePage();controlSocket?.close();location.assign(destination);};
}
