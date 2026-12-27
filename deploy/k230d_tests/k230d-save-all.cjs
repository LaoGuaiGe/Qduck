const fs=require("fs"),vm=require("vm"),assert=require("assert/strict");
const src=fs.readFileSync(require("path").join(__dirname,"../../calibration/static/app.js"),"utf8");
function part(a,b){const i=src.indexOf(a),j=src.indexOf(b,i);assert(i>=0&&j>i,a);return src.slice(i,j);}
const body=part("async function run(","function renderImuHardware")+part("$('offAll').onclick","$('captureHomeAll').onclick")+part("$('discard').onclick","$('flipDirection').onclick")+part("$('saveAll').onclick","$('applyExit').onclick");
function make(opts={}){
 let consumed=0;const nodes={},calls=[],pop=[],msgs=[];
 const ctx={setTimeout,clearTimeout,performance,ranges:false,selected:33,jointStep:0,directionStep:1,formDirty:false,busy:false,feed:{age:50,busy:false},renderMotion(){},toast:(...args)=>msgs.push(args),$:id=>nodes[id]??={},confirm:msg=>{pop.push(msg);return !opts.cancel;},state:{
  usb_monitor:true,revision:4,home_review_ids:opts.pending?[33]:[],dirty:!!opts.dirty,motion:{active:false},controlled:false,claimed:false,profile_saved:true,
  rows:[20,21,22,23,24,30,31,32,33,34,10,11,12,13,14].map(id=>({id,torque:false,count:2048,error:null,voltage:7.5,age_ms:40}))},
  async command(d){calls.push(d);assert.equal(d.revision,ctx.state.revision);if(d.op===opts.fail)throw Error('fail');if(d.op==='confirm_saved_home')assert.equal(d.confirmed,true);return {message:'ok'};},
  async refresh(){if(opts.refreshFail)throw Error('refresh');if(consumed===calls.length)return ctx.state;consumed=calls.length;const op=calls.at(-1).op;ctx.state={...ctx.state,dirty:false,revision:ctx.state.revision+1,home_review_ids:op==='confirm_saved_home'||opts.noReview?[]:[33]};return ctx.state;}
 };
 vm.runInNewContext(body,ctx);
 return {ctx,nodes,pop,msgs,calls,ops:()=>calls.map(d=>d.op)};
}
async function main(){
 for(const [opts,expected,n] of [
 [{dirty:true},['save','confirm_saved_home'],1],[{pending:true},['confirm_saved_home'],1],[{},[],0],
 [{dirty:true,noReview:true},['save'],0],[{dirty:true,fail:'save'},['save'],0],[{dirty:true,refreshFail:true},['save'],0],
 [{dirty:true,fail:'confirm_saved_home'},['save','confirm_saved_home'],1]]){
 const t=make(opts);await t.nodes.saveAll.onclick();assert.deepEqual(t.ops(),expected,JSON.stringify([opts,t.msgs]));assert.equal(t.pop.length,n);if(n)assert.match(t.pop[0],/33/);assert(!t.ctx.busy);
 }
 const opts={dirty:true,cancel:true};let t=make(opts);await t.nodes.saveAll.onclick();assert.deepEqual(t.ops(),['save']);opts.cancel=false;await t.nodes.saveAll.onclick();assert.deepEqual(t.ops(),['save','confirm_saved_home']);assert.equal(t.pop.length,2);
 t=make({dirty:true});await t.nodes.save.onclick();assert.deepEqual(t.ops(),['save_one']);assert.equal(t.pop.length,0);
 for(const guard of [s=>s.claimed=true,s=>s.controlled=true,s=>s.rows[0].torque=true,s=>s.rows[0].count=null,s=>s.rows[0].voltage=6.1,s=>s.rows[0].age_ms=251,s=>s.rows[0].error='bad',s=>s.motion.active=true,(s,c)=>c.feed.age=2000]){
 t=make({pending:true});guard(t.ctx.state,t.ctx);await t.nodes.saveAll.onclick();assert.deepEqual(t.ops(),[],guard.toString());
 }
 for(const mode of ['revision','torque','persistent','restored']){
  const t=make({dirty:true}),ctx=t.ctx;let reads=0;
  ctx.confirm=msg=>{ctx.feed.age=4100;return true};
  const original=ctx.refresh;
  ctx.refresh=async()=>{
   await original();
   if(++reads===2){
    if(mode==='revision')ctx.state.revision++;
    if(mode==='torque')ctx.state.rows[0].torque=true;
    if(mode==='persistent'||mode==='restored')Object.assign(ctx.state.rows[0],{age_ms:4010,count:null,torque:null,error:'反馈已过期'});
   }
   if(reads>=3&&mode==='restored')Object.assign(ctx.state.rows[0],{age_ms:23,count:2015,torque:false,error:null});
   ctx.feed.age=5;return ctx.state;
  };
  await t.nodes.saveAll.onclick();
  assert.deepEqual(t.ops(),mode==='restored'?['save','confirm_saved_home']:['save'],JSON.stringify([mode,t.msgs,reads]));
 }
 console.log("PASS save-all");
}
main().catch(e=>{console.error(e);process.exitCode=1});
