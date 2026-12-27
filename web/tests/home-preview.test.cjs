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
const walking = {accepted:true, walk:'line-5879.onnx', stand:'stand.onnx'};
const defaultPose = [0.0782,0.0614,1.2164,0.6504,0.2347,-0.5123,-0.4924,0.0337,0.0874,0.0123,-0.043,-0.0092,-1.4021,-0.8237,-0.2945];
const order = [20,21,22,23,24,30,31,32,33,34,10,11,12,13,14];
const ankleNotice = '24 号左踝有跨圈风险。请保持断力，轻放到标定 HOME 附近，勿硬掰。';
const camera = element('camera-panel');
const inserted = [];
camera.append = node => inserted.push(node);
const query = ctx.document.querySelector.bind(ctx.document);
ctx.document.querySelector = selector => selector === '.camera-panel' ? camera : query(selector);
ctx.document.createElement = tag => element(tag);
const poll = intervals.find(timer => timer.ms === 250).f;
const preview = () => inserted.find(node => node.id === 'domi-home-preview');

function snapshot(joints = [...defaultPose]) {
    return {
        backend:'xgoduck control flow in robotd; QDuck RK3576 1910 hardware',
        enabled:false, feedback_age_ms:12, connection_error:'',
        imu_ok:false, this_page:false, models:{...walking}, ids:[...order], motors:[...order],
        control:{owner:null,ready:false}, state:{policy:'xgo_off',enabled:false,joints},
    };
}

function overHalfTurn() {
    const snap = snapshot();
    snap.state.joints[4] = 6.103710494450463;
    return snap;
}

async function receive(snapshot, streamAge) {
    statusFixture = snapshot;
    if (streamAge === undefined) {
        run('streamedStatus=null');
    } else {
        run('streamedStatus=' + JSON.stringify(snapshot) + ';streamedAt=' + (now - streamAge));
    }
    await poll();
}

test('real-world ID 24 preview is visible with the IMU unready and vanishes near HOME', async () => {
    await receive(overHalfTurn());
    assert.equal(preview()?.hidden, false);
    assert.equal(preview().textContent, ankleNotice);
    assert.equal(preview().style.pointerEvents, 'none');
    await receive(snapshot());
    assert.equal(preview().hidden, true);
    assert.equal(preview().textContent, '');
});

test('retains the protection message and sends no commands while displaying the preview', async () => {
    const count = requests.filter(req => req.url !== '/api/status').length;
    const snap = overHalfTurn();
    snap.state.move = {limited_by:['m2:fall']};
    await receive(snap);
    assert.equal(preview()?.textContent, ankleNotice);
    assert.equal($('torque-detail').textContent, '机身倾斜超过保护角度，请先断力并扶正机身。');
    assert.equal(requests.filter(req => req.url !== '/api/status').length, count);
});

test('exactly one half turn triggers a prediction and shorter offsets do not', async () => {
    const snap = snapshot();
    snap.state.joints[4] += Math.PI;
    await receive(snap);
    assert.equal(preview()?.textContent, ankleNotice);
    snap.state.joints[4] -= .001;
    await receive(snap);
    assert.equal(preview().hidden, true);
});

test('wrong models, wrong order, malformed values, or powered state do not display a preview', async () => {
    const alter = [
        snap => { snap.models.walk = 'original.onnx'; },
        snap => { snap.models.stand = '/elsewhere/stand.onnx'; },
        snap => { snap.models.accepted = false; },
        snap => { snap.backend = 'unknown'; },
        snap => { [snap.ids[3],snap.ids[4]] = [snap.ids[4],snap.ids[3]]; },
        snap => { snap.state.joints[0] = '0.0782'; },
        snap => { snap.state.joints.pop(); },
        snap => { snap.enabled = true; },
        snap => { delete snap.state.enabled; },
        snap => { snap.state.policy = 'xgo_hold'; },
    ];
    for (const change of alter) {
        const snap = overHalfTurn();
        change(snap);
        await receive(snap);
        assert.ok(!preview() || preview().hidden);
    }
});

test('stale feedback and old streamed feedback both hide the prediction', async () => {
    const snap = overHalfTurn();
    snap.feedback_age_ms = 350;
    await receive(snap);
    assert.ok(!preview() || preview().hidden);
    snap.feedback_age_ms = 40;
    await receive(snap, 310);
    assert.ok(!preview() || preview().hidden);
    await receive(snap, 309);
    assert.equal(preview()?.textContent, ankleNotice);
});

test('preview expires on its own timer without receiving another status', async () => {
    const current = now;
    const originalSetTimeout = ctx.setTimeout;
    const originalClearTimeout = ctx.clearTimeout;
    const scheduled = new Map();
    let next = 0;
    ctx.setTimeout = (run, delay) => {
        const id = ++next;
        scheduled.set(id, {run, end: now + delay});
        return id;
    };
    ctx.clearTimeout = id => scheduled.delete(id);
    const runTimers = () => {
        for (const [id, timer] of scheduled) {
            if (timer.end <= now) {
                scheduled.delete(id);
                timer.run();
            }
        }
    };

    try {
        await receive(overHalfTurn());
        assert.equal(preview().hidden, false);
        now = current + 337;
        runTimers();
        assert.equal(preview().hidden, false);
        now += 1;
        runTimers();
        assert.equal(preview().hidden, true);
    } finally {
        ctx.setTimeout = originalSetTimeout;
        ctx.clearTimeout = originalClearTimeout;
    }
});

test('a stuck status request does not keep the last prediction visible', async () => {
    await receive(overHalfTurn());
    assert.equal(preview().hidden, false);
    const originalFetch = ctx.fetch;
    let resolveStatus;
    ctx.fetch = () => new Promise(resolve => { resolveStatus = resolve; });
    now += 250;
    const pending = poll();
    try {
        now += 150;
        await poll();
        assert.equal(preview().hidden, true);
    } finally {
        resolveStatus({ok: true, json: async () => snapshot()});
        await pending;
        ctx.fetch = originalFetch;
    }
});
