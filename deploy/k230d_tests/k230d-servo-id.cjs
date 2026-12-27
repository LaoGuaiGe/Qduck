// Run with Node. Tests use a simulated state feed and never open a network connection.
const fs=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const assert=require('node:assert/strict');
const read=name=>fs.readFileSync(path.join(__dirname,'..',name),'utf8');
const k230d=read('k230d.js'), idPage=read('../calibration/static/servo-id.js');
const app=read('../calibration/static/app.js');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
function element(){
 const classes=new Set();
 return {children:[],style:{},dataset:{},hidden:false,disabled:false,
  classList:{contains:c=>classes.has(c),remove:c=>classes.delete(c),
   add:c=>classes.add(c),toggle:(c,v)=>v?classes.add(c):classes.delete(c)},
  setAttribute(k,v){this[k]=v;},append(...a){this.children.push(...a);},
  replaceChildren(){this.children=[];},before(a){this.notice=a;},
  addEventListener(_,fn){this.listener=fn;},showModal(){this.open=true;},
  close(r){this.open=false;this.returnValue=r;this.onclose();},remove(){this.removed=true;}};
}
function setupLink(onboarding,signedIn,target){
 const links={};
 const code=k230d.slice(k230d.indexOf("for (const [id,target,zh,eng]"),k230d.indexOf("if (onboarding) {",k230d.indexOf("for (const [id,target,zh,eng]")));
 const origin=onboarding?'https://192.168.7.1':'https://easyduck.local';
 vm.runInNewContext(code,{onboarding,signedIn,byId:id=>links[id]??=element(),
  tr:s=>s,location:new URL(origin),setupLocale:{url:p=>new URL(p,origin).href}});
 assert.equal(links[target].hidden,false);
 return links[target].href;
}
function fixture(hash='',board=true){
 const nodes={},calls=[],nav=[],listeners={};
 const $=id=>nodes[id]??=element();
 const document={body:element(),hidden:false,getElementById:id=>id==='wifi-card'?null:$(id),
  createElement:element,querySelector:s=>s.includes('k230d-usb')?board:element(),
  querySelectorAll:()=>[],addEventListener:(n,fn)=>listeners[n]=fn};
 const env={document,location:{hash,pathname:'/',search:'?lang=en',assign:url=>nav.push(url)},
  history:{replaceState:(_s,_t,url)=>nav.push(url)},window:{},confirm:()=>false};
 const state={active:false,owned:false,busy:false,checked:0,scanning:false,found:[],selected:null};
 const feed=env.window.calibrationFeed={age:1,busy:false,
  subscribe(fn){this.emit=()=>fn({id_setup:{...state}});},onError(fn){this.fail=fn;},
  async read(){this.emit();},async command(body){
   calls.push({...body});
   if(feed.problem)throw Error(feed.problem);
   if(body.op==='id_enter')state.active=state.owned=true;
   if(body.op==='id_exit')state.active=state.owned=false;
   return {message:'ok'};
  }};
 $('servo-id-panel').hidden=true;$('id-joint').value='34';
 if(board)vm.runInNewContext(k230d,env);
 vm.runInNewContext(idPage,env);
 return {$,calls,nav,env,feed,state,document,ops:()=>calls.map(c=>c.op),
  update(part){Object.assign(state,part);feed.emit();}};
}
async function main(){
 assert.equal(setupLink(true,false,'open-servo-id'),'https://192.168.7.1/login?target=servo_setup');
 assert.equal(setupLink(true,true,'open-servo-id'),'https://192.168.7.1/navigate?target=servo_setup');
 assert.equal(setupLink(false,true,'open-servo-id'),'https://easyduck.local/navigate?target=servo_setup');
 assert.equal(setupLink(true,true,'open-calibration'),'https://192.168.7.1:8766/');
 assert.equal(setupLink(true,true,'current-control'),'https://192.168.7.1:9527/');
 const base=fixture();base.feed.emit();
 assert.equal(base.$('tab-servo-id').disabled,false);
 assert.equal(base.$('centerServo').inert,true);
 assert.deepEqual(base.ops(),[]);
 base.feed.problem='请先在控制页断力';
 await base.$('tab-servo-id').onclick();
 assert.equal(base.$('servo-id-panel').notice.hidden,false);
 assert.match(base.$('servo-id-panel').notice.textContent,/断力/);
 base.feed.problem='';
 await base.$('tab-servo-id').onclick();
 assert.equal(base.$('servo-id-panel').notice.hidden,true);
 await base.$('tab-calibration').onclick();
 assert.deepEqual(base.ops(),['id_enter','id_enter','id_exit']);
 assert.equal(base.$('servo-id-panel').hidden,true);
 const t=fixture('#servo-id'),{$,document,feed}=t;
 document.body.classList.add('imu-mode');
 document.hidden=true;feed.emit();assert.deepEqual(t.ops(),[]);
 document.hidden=false;feed.emit();await tick();feed.emit();
 assert.deepEqual(t.nav,['/?lang=en']);assert.deepEqual(t.ops(),['id_enter']);
 assert.equal(document.body.classList.contains('imu-mode'),false);
 assert.equal(document.body.classList.contains('id-mode'),true);
 assert.equal($('id-scan').disabled,false);
 $('id-scan').onclick();await tick();
 t.update({found:[1],scanning:true});
 assert.equal($('id-found').children[0].disabled,true);
 t.update({scanning:false});$('id-found').children[0].onclick();await tick();
 t.update({selected:{id:1,torque:false}});
 assert.equal($('id-change').disabled,true);
 assert.deepEqual(t.ops(),['id_enter','id_scan','id_select']);
 const pending=$('id-hold').onclick();feed.emit();
 assert.equal(document.body.children.at(-1).open,true);
 document.body.children.at(-1).close();await pending;
 assert.equal(t.calls.length,3);
 $('id-single').checked=true;$('id-single').onchange();assert.equal($('id-change').disabled,false);
 t.update({scan_uncertain:[34,45]});
 assert.match($('id-status').textContent,/2 个地址回复异常.*目标 ID 34/);
 assert.equal($('id-change').disabled,true);assert.equal($('id-hold').disabled,false);
 $('id-joint').value='32';$('id-joint').onchange();assert.equal($('id-change').disabled,false);
 t.update({scan_uncertain:[45]});$('id-joint').value='34';$('id-joint').onchange();
 assert.equal($('id-change').disabled,false);
 const changing=$('id-change').onclick();feed.fail();
 assert.equal(document.body.children.at(-1).open,false);await changing;feed.emit();
 assert.equal(t.calls.length,3);assert.equal($('id-single').checked,false);
 assert.equal($('id-hold').disabled,true);assert.equal($('id-relax').disabled,false);
 $('id-found').children[0].onclick();await tick();assert.equal($('id-hold').disabled,false);
 const confirmHold=$('id-hold').onclick();document.body.children.at(-1).close('ok');await confirmHold;
 t.update({selected:{id:1,torque:true}});
 assert.equal($('id-change').disabled,true);assert.equal($('id-relax').disabled,false);
 await $('id-relax').onclick();t.update({selected:{id:1,torque:false}});
 $('id-single').checked=true;$('id-single').onchange();
 const confirmID=$('id-change').onclick();document.body.children.at(-1).close('ok');await confirmID;
 assert.deepEqual(t.calls.at(-1),{op:'id_change',id:1,new_id:34,single_confirmed:true});
 assert.equal($('id-single').checked,false);
 const expected=['id_enter','id_scan','id_select','id_select','id_hold','id_relax','id_change'];
 assert.deepEqual(t.ops(),expected);
 feed.fail();feed.emit();assert.deepEqual(t.ops(),expected);
 const busy=fixture('#servo-id');
 busy.update({active:true,busy:true,owned:false,found:[1],selected:{id:1,torque:false}});
 for(const id of ['id-scan','id-stop','id-hold','id-relax','id-change','id-single'])assert.equal(busy.$(id).disabled,true,id);
 assert.equal(busy.$('id-found').children[0].disabled,true);
 assert.match(busy.$('id-status').textContent,/另一标定页/);assert.deepEqual(busy.ops(),[]);
 const other=fixture('#servo-id',false);other.update({active:true});
 assert.equal(other.$('id-scan').disabled,false);assert.deepEqual(other.ops(),[]);
 const go=app.slice(app.indexOf('async function navigateTo('),app.indexOf("for(const [id,target] of [['nav-settings'"));
 const runNav=async claimed=>{
  const actions=[];const ctx={formDirty:false,busy:false,state:{usb_monitor:true,id_setup:{active:true,owned:true},claimed},
   toast:()=>actions.push('blocked'),run:async d=>actions.push(d.op),window:{easyduckNavigation:x=>x},
   navigationURL:x=>x,location:{assign:x=>actions.push(x)}};
  vm.runInNewContext(go,ctx);await ctx.navigateTo('control');return actions;
 };
 assert.deepEqual(await runNav(true),['blocked']);assert.deepEqual(await runNav(false),['id_exit','control']);
 console.log('PASS K230D ID links, mode, confirmation, navigation and reconnect');
}
main().catch(e=>{console.error(e);process.exitCode=1;});
