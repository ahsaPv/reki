/* Dependency-free controller test. Uses a minimal DOM double and delayed HTTP
   replies; the opt-in Playwright test exercises the actual page. */
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const elements = new Map(), storage = new Map(), requests = [], timers = new Map();
let timerId = 0, queueCalls = [];
class Element {
  constructor() {this.value="";this.checked=false;this.children=[];this.classList={add(){},remove(){}};this.style={};}
  replaceChildren(...children){this.children=children;this.textContent="";}
  append(...children){this.children.push(...children);}
  querySelector(){return new Element();}
  querySelectorAll(){return [];}
  show(){this.open=true;}
}
function element(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id);}
function response(value){return Promise.resolve({ok:true,json:async()=>value});}
const defaults={clap_mean:25,clap_segments:15,valence:15,arousal:12,style:15,bpm:8,energy:7,key:3};
const features={total:40,groups:Object.fromEntries(["clap","acoustic","style","mood"].map(k=>[k,{count:40,ready:true,version:"v"}]))};
const context=vm.createContext({
  console, AbortController, Math, JSON, Set, Map, Number, Object, String, Error,
  document:{getElementById:id=>id==="r-close"&&!elements.has(id)?null:element(id),createElement:()=>new Element(),body:{append:()=>element("r-close")}},
  localStorage:{getItem:k=>storage.get(k)||null,setItem:(k,v)=>storage.set(k,v)},
  fetch:(url,opts={})=>{
    if(url==="/me")return response({username:"alice"});
    if(url.endsWith("/presets"))return response({balance:defaults,mood:{valence:15,arousal:12},legacy:{clap_mean:1}});
    if(url.endsWith("/capabilities"))return response({owner:true,full:true});
    if(url.includes("/features"))return response(features);
    if(url.endsWith("/jobs/current"))return response(null);
    const body=JSON.parse(opts.body);
    return new Promise(resolve=>requests.push({url,body,signal:opts.signal,reply:data=>resolve({ok:true,json:async()=>data})}));
  },
  setTimeout:(f)=>{timers.set(++timerId,f);return timerId;},clearTimeout:id=>timers.delete(id),
  playbackQueue:[{id:30,title:"Manual"}],currentTrack:{id:0,title:"Seed"},radioMode:false,audio:{paused:false,ended:false},
  updateQueueUI(){queueCalls.push(1);},playTrack(){throw Error("Preview must not start audio");},playNextInQueue(){},
});
for(const [k,v] of Object.entries({windows:"5","job-windows":"5",combination:"common",strictness:"80",diversity:"30",familiarity:"any",preset:"balance"}))element("r-"+k).value=v;
vm.runInContext(fs.readFileSync(path.join(__dirname,"../static/radio.js"),"utf8")+"\nglobalThis.radio=Radio",context);
const radio=context.radio;
const tick=async()=>{for(let i=0;i<15;i++)await Promise.resolve();};
const runTimers=()=>{const work=[...timers.values()];timers.clear();work.forEach(f=>f());};
const previewReply=(label)=>({items:[{id:1,title:label,position:1}],diagnostics:{candidates:1,sources:[]},index:{profile_id:"p",index_revision:"r"}});
const batch=(start)=>({items:Array.from({length:10},(_,i)=>({id:start+i})),context:{seed:3,batch:1,recent_ids:[]},diagnostics:{}});
(async()=>{
  await radio.init();
  await radio.open({id:0,title:"Seed"});
  runTimers();await tick();
  const first=requests.at(-1);
  assert.equal(first.url,"/api/radio/preview");
  await radio.open({id:2,title:"Second"},true);runTimers();await tick();
  const latest=requests.at(-1);
  assert.deepEqual(latest.body.track_ids,[0,2]);
  assert(first.signal.aborted);
  latest.reply(previewReply("new"));await tick();
  first.reply(previewReply("old"));await tick();
  assert(element("r-results").children[1].innerHTML.includes("new"));
  assert.deepEqual(context.playbackQueue.map(t=>t.id),[30]);
  const starting=element("r-start").onclick();await tick();
  const pending=requests.at(-1);
  assert.equal(pending.url,"/api/radio/next");
  radio.refill();radio.refill();assert.equal(requests.filter(r=>r.url.endsWith("/next")).length,1);
  pending.reply(batch(3));await starting;
  assert.equal(context.playbackQueue.filter(t=>t.radioAuto).length,10);
  context.playbackQueue=context.playbackQueue.filter(t=>!t.radioAuto||t.id<6);
  const more=radio.refill();await tick();
  const second=requests.at(-1);assert.deepEqual(second.body.track_ids,[0,2]);
  second.reply(batch(13));await more;
  assert.equal(context.playbackQueue.filter(t=>t.radioAuto).length,13);
  // Apply new sources only to future auto tracks; manual queue remains.
  await radio.open({id:9,title:"Replacement"},false);
  assert.equal(context.playbackQueue.filter(t=>t.radioAuto).length,13);
  const applying=element("r-apply").onclick();await tick();
  const replacement=requests.at(-1);
  assert.deepEqual(replacement.body.track_ids,[9]);
  assert.deepEqual(context.playbackQueue.map(t=>t.id),[30]);
  replacement.reply(batch(25));await applying;
  context.playbackQueue=context.playbackQueue.filter(t=>!t.radioAuto||t.id<28);
  const late=radio.refill();await tick();
  const last=requests.at(-1);
  radio.stop();last.reply(batch(40));await late;
  assert.deepEqual(context.playbackQueue.map(t=>t.id),[30]);
  assert.equal(context.radioMode,false);
  console.log("Controller: debounce, stale responses, fixed seeds, queue and cancellation OK");
})().catch(err=>{console.error(err);process.exitCode=1;});
