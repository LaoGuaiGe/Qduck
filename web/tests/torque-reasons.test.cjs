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

const test = require('node:test');
const fallMessage = '机身倾斜超过保护角度，请先断力并扶正机身。';
const homeMessage = '舵机 ID 23 的回零行程达到半圈保护阈值，本次回零未执行。请保持断力。';
const turnMessage = '舵机 ID 13 检测到跨圈，已触发保护。请保持断力。';
const home = 'm2:arm:bus transaction failed: M2 HOME refused for ID 23: current 99, target 3644, distance 3545 counts (at least half a turn)';
const turn = 'm2:feedback:bus transaction failed: M2 turn changed with torque on for ID 13: current 4096, offset 0 -> 4096 counts';
const genericArm = run('torqueReasons.arm');
const genericFeedback = run('torqueReasons.feedback');
const genericUnknown = '主控报告了保护事件，具体原因未识别。';

function show(reason, { phase = 'xgo_off', age = 5, fromHealth = false } = {}) {
    run('lastTorqueReason = torqueNotice = poweredHealthReason = null');
    const status = {
        enabled: false,
        feedback_age_ms: age,
        health: fromHealth ? {torque_off_reason: reason} : {},
        state: {policy: phase, move: {limited_by: fromHealth ? [] : [reason]}},
    };
    run('updateTorqueNotice(' + JSON.stringify(status) + ')');
    return $('torque-detail').textContent;
}

test('reports the exact M2 fall reason from fresh feedback', () => {
    assert.equal(show('m2:fall'), fallMessage);
    assert.equal($('torque-title').textContent, '主控报告断力');
});

test('reports the affected servo when the HOME request is refused', () => {
    assert.equal(show(home, {fromHealth: true}), homeMessage);
    assert.equal($('torque-title').textContent, '上力未确认');
});

test('reports running turn changes, including the recorded verification suffix', () => {
    assert.equal(show(turn + '; bus transaction failed: torque-off verification failed'), turnMessage);
    assert.equal($('torque-title').textContent, '主控报告断力');
});

test('limits new diagnoses to their M2 code and diagnostic form', () => {
    assert.equal(show('k230d:fall'), genericUnknown);
    assert.equal(show('m2:fall:unexpected'), genericUnknown);
    assert.equal(show('m2:arm:ID 23 requires attention'), genericArm);
    assert.equal(show(home.replace('m2:arm:', 'k230d:arm:')), genericArm);
    assert.equal(show(home.replace('m2:arm:', 'm2:feedback:')), genericFeedback);
    assert.equal(show(home.replace('counts (at least half a turn)', 'counts from an unrelated source')), genericArm);
    assert.equal(show(turn.replace('offset 0 -> 4096 counts', 'offset unknown')), genericFeedback);
});

test('stale feedback keeps the previous reason separate from current torque state', () => {
    assert.equal(show('m2:fall', {age: 600, fromHealth: true}), '最近一次主控报告：' + fallMessage);
    assert.equal($('torque-title').textContent, '反馈暂不可用，当前是否断力未确认');
});

test('a powered state hides an old torque reason and the display makes no requests', () => {
    const requestCount = requests.length;
    show('m2:fall', {phase: 'xgo_hold', fromHealth: true});
    assert.equal($('torque-notice').hidden, true);
    show(home);
    show(turn);
    assert.equal(requests.length, requestCount);
});
