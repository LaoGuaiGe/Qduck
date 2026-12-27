const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),path=require('node:path');
const html=fs.readFileSync(path.join(__dirname,'../assets/index.html'),'utf8');
assert(!/id="(?:jump|roulade)"/.test(html));
const elements=new Map();
function element(id){return {id,value:['head0','head3'].includes(id)?'0':id==='speed'?'50':'',disabled:false,dataset:{},textContent:'',tagName:'DIV',style:{transform:'',setProperty(){}},classList:{toggle(){},add(){},remove(){}},setAttribute(k,v){this[k]=v;},clientWidth:200,offsetWidth:60,firstElementChild:{offsetWidth:60,style:{}},hasPointerCapture(){return this.capture!=null;},setPointerCapture(p){this.capture=p;},releasePointerCapture(){this.capture=null;},getBoundingClientRect(){return {left:0,top:0,width:200,height:200};},querySelector(){return this.label||(this.label={textContent:'action'});}};}
for(const m of html.matchAll(/id="([^"]+)"/g))elements.set(m[1],element(m[1]));
elements.delete('control-language');
const $=id=>{if(id==='control-language')return null;assert(elements.has(id),'unknown element '+id);return elements.get(id);};
const k230d=process.argv.includes('--k230d');
const intervals=[],requests=[],events={},sockets=[],statusStreams=[];let now=0;
const drive=element('drive'),sitButton=element('sit'),pickButton=element('pick');sitButton.dataset={skill:'sit_toggle',model:'posture'};pickButton.dataset={skill:'ground_pick',model:'ground_pick'};let statusFixture={};
const ctx={document:{hidden:false,documentElement:{dataset:{}},getElementById:$,querySelector(s){if(s.includes('k230d-usb'))return k230d?{}:null;return s.startsWith('meta')?{content:'9527'}:drive;},querySelectorAll(s){return s==='#head-controls input'?[$('head0'),$('head3')]:s==='[data-skill]'?[sitButton,pickButton]:[];},addEventListener(n,f){events[n]=f;}},window:{addEventListener(n,f){events[n]=f;}},performance:{now:()=>now},setInterval(f,ms){intervals.push({f,ms});},setTimeout(){},clearTimeout(){},localStorage:{getItem(){return 'night';},setItem(){}},location:{protocol:'http:',host:'mock',href:'http://mock/'},URL,URLSearchParams,AbortController,EventSource:class{constructor(){statusStreams.push(this);}close(){this.closed=true;}},console,crypto:{randomUUID:()=> 'test'},WebSocket:class{constructor(){sockets.push(this);}close(){this.closed=true;}},fetch:async(url,args)=>{requests.push({url,body:args?.body&&JSON.parse(args.body)});return {ok:true,json:async()=>statusFixture};}};
Object.assign(ctx,{AbortController,clearTimeout,URLSearchParams});
ctx.window.k230dFeedback=()=>{};
if(k230d){
 // Emulate the HTTPS mobile entry on a browser without AbortSignal.timeout.
 ctx.location={protocol:'https:',host:'mock:9527',href:'https://mock:9527/'};
 ctx.AbortSignal=class {};
 ctx.DOMException=DOMException;
 ctx.WebSocket=class {constructor(url){this.url=url;} close(){}};
}
vm.createContext(ctx);vm.runInContext(fs.readFileSync(path.join(__dirname,'../assets/i18n.js'),'utf8'),ctx);vm.runInContext(fs.readFileSync(path.join(__dirname,'../assets/app.js'),'utf8'),ctx);
const run=code=>vm.runInContext(code,ctx);const event=(x,y)=>({clientX:x,clientY:y,pointerId:1,button:0,preventDefault(){}});
(async()=>{
 if(k230d){
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../../deploy/navigation-client.js'),'utf8'),ctx);
  const target='https://mock/navigate?target=calibration';
  assert.equal(await ctx.window.easyduckNavigation(target),target);
  assert.equal(typeof ctx.AbortSignal.timeout,'function');
  const poll=intervals.find(i=>i.ms===250).f;
  assert.equal(run('controlSocket'),null);
  statusFixture={feedback_age_ms:5,this_page:true,monitor:false,imu_ok:true,control:{owner:'web',ready:true,generation:1},state:{policy:'xgo_hold'},models:{walk:'walk'},motors:[]};
  await poll();
  await new Promise(setImmediate); // Settle the ownership-change neutral command.
  const socket=run('controlSocket');
  assert(socket&&run('webAllowed'));
  assert.equal(socket.url,'wss://mock:9527/api/connection?client=test');
  $('joy-left').onpointerdown(event(30,30));
  await new Promise(setImmediate);
  assert(requests.at(-1).body.twist[0]>0);
  ctx.document.hidden=true;
  events.visibilitychange();
  await new Promise(setImmediate);
  assert.deepEqual(requests.at(-1).body.twist,[0,0,0]);
  assert(!requests.some(r=>r.url==='/api/release'));
  assert(run('k230dOwner'));
  ctx.document.hidden=false;
  events.visibilitychange();await poll();
  assert.equal(socket,run('controlSocket'));
  assert.deepEqual(Array.from(run('motion')),[0,0,0]);
  // A slow reply admits one fresh sample, never an unbounded queue.
  const original=ctx.fetch, pending=[], tick=()=>intervals.filter(i=>i.ms===50).forEach(i=>i.f());
  ctx.fetch=(url,args)=>new Promise(resolve=>pending.push({
   url,signal:args.signal,seq:Number(args.headers['X-Control-Sequence']),
   body:JSON.parse(args.body),finish:()=>resolve({ok:true,json:async()=>({})})
  }));
  $('joy-left').onpointerdown(event(30,30));
  now+=50;tick();assert.equal(pending.length,1);
  now+=50;tick();now+=100;tick();assert.equal(pending.length,2);
  $('joy-left').onpointerup(event(30,30));
  assert(pending[0].signal.aborted&&pending[1].signal.aborted);
  assert.deepEqual(pending[2].body.twist,[0,0,0]);
  // A late completion cannot restore old input or supersede the mode change.
  pending[2].finish();pending[0].finish();pending[1].finish();
  await new Promise(setImmediate);
  const mode=run("setMode('hold')");
  now+=50;tick();assert.equal(pending.length,4);
  assert.equal(pending[3].url,'/api/mode');
  pending[3].finish();await mode;
  tick();assert.deepEqual(pending[4].body.twist,[0,0,0]);
  assert(pending.every((p,i)=>p.seq>0&&(!i||p.seq>pending[i-1].seq)));
  ctx.fetch=async()=>{throw Error('disconnected');};
  await poll();
  assert(pending[4].signal.aborted);
  assert(!run('k230dOwner'));
  now+=100;tick();assert.equal(pending.length,5);
  pending[4].finish();ctx.fetch=original;
  await poll();
  assert.deepEqual(Array.from(run('motion')),[0,0,0]);
  events.pagehide();
  assert.equal(requests.at(-1).url,'/api/release');
  console.log('PASS: K230D background, resume and close');
  return;
 }
 run('webAllowed=true');$('joy-left').onpointerdown(event(30,30));assert.equal(run('motion[1]'),0);assert(run('motion[0]')>0&&run('motion[2]')>0);
 $('joy-left').onpointerup(event(30,30));assert.deepEqual(Array.from(run('motion')),[0,0,0]);
 $('joy-right').onpointerdown(event(150,50));await new Promise(setImmediate);const cmd=requests.filter(r=>r.url==='/api/command').at(-1).body;
 assert.equal(cmd.twist[2],0);assert(cmd.head[1]<0&&cmd.head[2]<0);assert.equal(cmd.head[0],0);
 $('head0').value='.3';$('head3').value='-.2';$('head3').oninput();await new Promise(setImmediate);
 const adjusted=requests.filter(r=>r.url==='/api/command').at(-1).body;assert.equal(adjusted.head[0],.3);assert.equal(adjusted.head[3],-.2);
 $('head-zero').onclick();await new Promise(setImmediate);assert.deepEqual(requests.filter(r=>r.url==='/api/command').at(-1).body.head,[0,0,0,0]);
 $('call').onpointerdown(event(0,0));const tick=intervals.find(i=>i.ms===50).f;
 for(let i=0;i<3;i++){now+=50;tick();}assert(Math.abs(run('callLevel')-3/7)<1e-6);
 for(let i=0;i<5;i++){now+=50;tick();}assert.equal(run('callLevel'),1);
 $('call').onpointerup(event(0,0));await new Promise(setImmediate);const released=requests.filter(r=>r.url==='/api/command').at(-1).body;assert.equal(released.vocal,0);assert.equal(released.mouth,0);assert.equal(run('callLevel'),0);now+=50;tick();assert.equal(run('callLevel'),0);
 for(let i=0;i<3;i++){$('call').onpointerdown(event(0,0));now+=50;tick();assert(run('callLevel')>0);$('call').onpointerup(event(0,0));await new Promise(setImmediate);const tap=requests.filter(r=>r.url==='/api/command').at(-1).body;assert.equal(tap.mouth,0);assert.equal(tap.vocal,0);}
 for(let i=0;i<10;i++){now+=50;tick();}assert.equal(run('callLevel'),0);
 $('call').onpointerdown(event(0,0));now+=50;tick();events.blur();assert.equal(run('callLevel'),0);assert.equal(run('callHeld'),false);
 run('webAllowed=false');$('call').onpointerdown(event(0,0));assert.equal(run('callHeld'),false);
 const poll=intervals.find(i=>i.ms===250).f;
 for(const phase of ['xgo_walk','xgo_sit','xgo_rise','xgo_pick','xgo_getup','xgo_hold']){
  statusFixture={feedback_age_ms:5,this_page:true,enabled:true,control:{owner:'web',ready:true,generation:null},state:{policy:phase},models:{posture:'posture',ground_pick:'pick'},motors:[]};
  await poll();assert.equal(drive.disabled,true,phase+' must not offer to re-enable an enabled policy');
  assert.equal(drive.querySelector('b').textContent,'行走已开启');
  if(phase==='xgo_rise'){assert.equal(sitButton.disabled,false,'standing posture can sit again without enabling walking');assert.equal(pickButton.disabled,false,'standing posture can pick without first moving');}
  if(['xgo_sit','xgo_getup'].includes(phase))assert.equal(pickButton.disabled,true);
 }
 const start=requests.length;$('speed').value='80';$('speed').oninput();await new Promise(setImmediate);assert.equal(drive.disabled,true);assert(requests.slice(start).every(r=>r.url==='/api/command'));
 statusFixture={...statusFixture,enabled:undefined,state:{policy:'xgo_rise'}};await poll();assert.equal(drive.disabled,true,'old daemon posture is still active');
 statusFixture={...statusFixture,enabled:false,state:{policy:'xgo_off'}};await poll();assert.equal(drive.disabled,false);assert.equal(drive.querySelector('b').textContent,'开启行走');
 // A rejected action is historical feedback, not a broken telemetry connection.
 statusFixture={...statusFixture,last_error:'当前由手柄控制，或正在等待摇杆归零',connection_error:'',control:{owner:'web',ready:true,generation:null},this_page:true,feedback_age_ms:5};
 await poll();assert.equal(run('webAllowed'),true,'a previous handoff refusal must not permanently lock the recovered web controller');
 assert.equal(drive.disabled,false);
 statusFixture={...statusFixture,connection_error:'robot IPC disconnected'};await poll();assert.equal(run('webAllowed'),false,'an actual telemetry connection failure must still block actions');
 statusFixture={...statusFixture,connection_error:'',feedback_age_ms:2000};await poll();assert.equal(run('webAllowed'),false,'stale feedback must still block actions');
 run('webAllowed=true');$('joy-left').onpointerdown(event(30,30));$('joy-left').onpointercancel(event(30,30));
 await new Promise(setImmediate);assert.deepEqual(requests.filter(r=>r.url==='/api/command').at(-1).body.twist,[0,0,0]);
 const stream=statusStreams.at(-1), beforeStream=requests.length;
 statusFixture={...statusFixture,feedback_age_ms:5};
 stream.onmessage({data:JSON.stringify(statusFixture)});await poll();
 assert.equal(run('webAllowed'),true);
 assert(!requests.slice(beforeStream).some(r=>r.url==='/api/status'),'fresh streamed status replaces HTTP polling');
 events.pagehide();assert.equal(stream.closed,true);assert.equal(sockets.at(-1).closed,true);assert.equal(requests.at(-1).url,'/api/release');
 const afterRelease=requests.length;intervals.filter(i=>i.ms===50).at(-1).f();
 await new Promise(setImmediate);assert.equal(requests.length,afterRelease,'a backgrounded page must stop its command heartbeat');
 console.log('PASS: joystick cancellation, page release, motion, head axes and ownership; mocked network only');
})().catch(e=>{console.error(e);process.exitCode=1;});
