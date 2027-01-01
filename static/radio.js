/* Radio panel and queue controller. Player bindings are resolved only when called. */
const Radio = (() => {
  const labels = {clap_mean:"Общее звучание CLAP",clap_segments:"Сходство фрагментов",
    valence:"Эмоциональная окраска",arousal:"Активность",style:"Музыкальный стиль",
    bpm:"Темп",energy:"Энергия",key:"Тональность"};
  const groups = {clap:"CLAP",acoustic:"Акустика",style:"Стиль",mood:"Настроение"};
  const featureGroup = {clap_mean:"clap",clap_segments:"clap",valence:"mood",arousal:"mood",
    style:"style",bpm:"acoustic",energy:"acoustic",key:"acoustic"};
  const $ = id => document.getElementById("r-"+id);
  const esc = s => String(s ?? "").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const clone = x => JSON.parse(JSON.stringify(x));
  const local = t => t && Number.isSafeInteger(t.id) && t.id >= 0;
  let seeds=[], presets, weights={}, storageKey=null, marks={}, capability={}, initialized;
  let previewTimer, previewAbort, seq=0, latest=null, fixedA=null, comparison=null;
  let session=null, nextAbort=null, pending=null, jobTimer, jobBusy=false, job=null, analysisInfo=null;
  let searchAbort, analysisSeq=0, compareSeq=0, compareAbort;
  const why = {no_comparable_tracks:"Нет сравнимых кандидатов.",quota_unavailable:"В пуле не хватает выбранной группы знакомости.",
    exhausted:"Допустимые треки закончились."};
  const reason = {missing_seed:"нет данных у источника",missing_candidate:"нет данных у кандидата",constant:"одинаковые значения",
    small_sample:"малая выборка",no_candidates:"нет кандидатов"};
  const num = v => typeof v==="number" ? v.toFixed(3) : "—";
  const setStatus = (id,msg) => { if ($(id)) $(id).textContent=msg; };
  async function api(path, body, signal) {
    const r=await fetch("/api/radio"+path,{signal,...(body===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})});
    const data=await r.json();
    if (!r.ok) throw Error(typeof data.detail==="string"?data.detail:(data.detail||[]).map(x=>x.msg).join("; ")||("HTTP "+r.status));
    return data;
  }
  function stored() { try { return storageKey ? (JSON.parse(localStorage.getItem(storageKey)||"{}")||{}) : {}; } catch { return {}; } }
  function persist(data) { if(storageKey) try {localStorage.setItem(storageKey,JSON.stringify({...stored(),...data}));} catch {} }
  function setup() {
    const panel=document.createElement("dialog"); panel.id="radio-panel";
    panel.innerHTML=`
      <div class="r-row r-between"><h2>Радио по треку</h2><button class="btn-pill" id="r-close">Закрыть</button></div>
      <div class="r-row"><button class="btn-pill btn-pill-primary" id="r-start">Запустить радио</button><button class="btn-pill" id="r-apply">Применить к радио</button><button class="btn-pill" id="r-stop">Остановить радио</button><button class="btn-pill" id="r-current">Добавить текущий</button></div>
      <p class="r-hint">Текущий трек продолжит играть. Обычная очередь сохранится, радио заменяет только свой будущий хвост.</p>
      <div id="r-session" class="r-hint" role="status"></div><div id="r-queue-why"></div>
      <h3>Источники (1–8)</h3><div id="r-seeds" class="r-list"></div>
      <div class="r-row"><input id="r-search" type="search" placeholder="Найти локальный трек" aria-label="Поиск источника"><button class="btn-pill" id="r-find">Найти</button></div><div id="r-found" class="r-list"></div>
      <div class="r-row"><label>Режим <select id="r-combination"><option value="common">Общее</option><option value="mix">Смесь</option></select></label><span class="r-hint">Общее — похожее на все источники; смесь — по очереди.</span></div>
      <details open><summary>Настройки радио</summary>
      <div class="r-row"><label>Пресет <select id="r-preset"><option value="balance">Баланс</option><option value="legacy">Старый CLAP</option><option value="clap">Только новый CLAP</option><option value="mood">Только настроение</option><option value="custom">Мой</option></select></label><button id="r-save" class="btn-pill">Сохранить мой</button><button id="r-reset" class="btn-pill">Сбросить</button><label>Профиль <select id="r-windows"><option>3</option><option selected>5</option><option>7</option></select></label></div>
      <div id="r-weights"></div><p class="r-hint">Окраска — мрачное/позитивное; активность — спокойное/возбуждённое. Перцентили описывают место среди кандидатов.</p>
      <div id="r-coverage" class="r-hint"></div>
      <div class="r-row"><label>Строгость сходства <input id="r-strictness" type="range" min="0" max="100" value="80"><output id="r-strictness-val">80</output></label><label>Разнообразие <input id="r-diversity" type="range" min="0" max="100" value="30"><output id="r-diversity-val">30</output></label></div>
      <div class="r-row"><label>Знакомость <select id="r-familiarity"><option value="any">Без фильтра</option><option value="favorite">Любимое</option><option value="heard">Знакомое</option><option value="new">Незнакомое</option></select></label><label><input id="r-relax" type="checkbox"> Разрешить замену</label><label><input id="r-repeat" type="checkbox"> Повторы после исчерпания</label></div>
      <p class="r-hint">Эти настройки влияют только на очередь после применения.</p></details>
      <div class="r-row"><button id="r-preview" class="btn-pill">Предпросмотр</button><button id="r-fix" class="btn-pill">Зафиксировать A</button><button id="r-compare" class="btn-pill">Сравнить с текущим B</button></div>
      <div id="r-preview-status" role="status" class="r-hint"></div><div id="r-results"></div><div id="r-ab-status" class="r-hint" role="status"></div><div id="r-ab" class="r-ab"></div>
      <details id="r-analysis" open><summary>Анализ библиотеки</summary>
      <div class="r-row"><label>Профиль задания <select id="r-job-windows"><option>3</option><option selected>5</option><option>7</option></select></label><label>Устройство <select id="r-device"><option value="auto">auto</option><option value="cpu">CPU</option><option value="cuda">CUDA</option></select></label><button id="r-refresh" class="btn-pill">Обновить</button></div>
      <div id="r-group-list"></div><div id="r-owner-hint" class="r-hint"></div>
      <div id="r-job-actions" class="r-row"><button class="btn-pill" data-mode="sample">Тест на 200 треках</button><button class="btn-pill" data-mode="missing">Досчитать отсутствующее</button><button class="btn-pill" data-mode="retry_failed">Повторить ошибки</button><button class="btn-pill" data-mode="rebuild">Пересчитать выбранное</button><button id="r-cancel" class="btn-pill">Остановить после батча</button><button id="r-resume" class="btn-pill">Продолжить задание</button></div>
      <p id="r-job-status" class="r-hint" role="status"></p><progress id="r-progress" max="1" value="0"></progress></details>`;
    document.body.append(panel);
    $("job-actions").style.display="none";$("fix").disabled=true;
    $("close").onclick=()=>{panel.close();$("queue-why").replaceChildren();};
    $("start").onclick=()=>start(false); $("apply").onclick=()=>start(true); $("stop").onclick=stop;
    $("current").onclick=()=>add(currentTrack,true);
    $("find").onclick=find; $("search").onkeydown=e=>{if(e.key==="Enter")find();};
    $("preset").onchange=()=>{loadPreset($("preset").value); schedule();};
    $("save").onclick=()=>{if(!presets)return;persist({weights:clone(weights)});$("preset").value="custom";renderWeights();schedule();};
    $("reset").onclick=()=>{persist({weights:null});$("preset").value="balance";loadPreset("balance");schedule();};
    for(const id of ["combination","windows"]) $(id).onchange=()=>{if(id==="windows")refreshCoverage();schedule();};
    for(const id of ["strictness","diversity"]) $(id).oninput=()=>{$(id+"-val").value=$(id).value;};
    $("preview").onclick=preview; $("fix").onclick=fix; $("compare").onclick=compare;
    $("job-windows").onchange=refreshAnalysis; $("refresh").onclick=()=>{refreshAnalysis();pollJob();refreshCoverage();};
    $("job-actions").querySelectorAll("[data-mode]").forEach(b=>b.onclick=()=>launch(b.dataset.mode));
    $("cancel").onclick=()=>jobAction("cancel");$("resume").onclick=()=>jobAction("resume");
    $("group-list").innerHTML=Object.entries(groups).map(([k,v])=>`<div class="r-item"><label><input type="checkbox" data-group="${k}" checked> ${v}</label><div class="r-hint" id="r-group-${k}"></div></div>`).join("");
  }
  async function init() {
    if(initialized) return initialized;
    initialized=(async()=>{
      if(!$("close"))setup();
      try {
        const [profile,p,c]=await Promise.all([fetch("/me").then(r=>{if(!r.ok)throw Error("Войдите в аккаунт");return r.json();}),api("/presets"),api("/capabilities")]);
        storageKey="reki.radio.v1."+encodeURIComponent(profile.username);
        marks=stored().marks||{};presets=p;capability=c;
        $("preset").value=stored().weights?"custom":"balance";loadPreset($("preset").value);
        $("job-actions").hidden=!c.owner; $("owner-hint").textContent=c.owner?(c.full?"Модели готовятся вручную в Full (команды ниже).":"Для анализа установите Full: requirements-radio.txt."):"Анализ запускает только владелец.";
        $("job-actions").style.display=c.owner?"":"none";
        refreshCoverage();refreshAnalysis();pollJob();
      } catch(e){setStatus("preview-status",e.message);initialized=null;}
    })();
    return initialized;
  }
  async function open(track=null,mix=false) {
    if(!$("close"))setup();
    const panel=document.getElementById("radio-panel");if(!panel.open)panel.show();
    if(track)add(track,mix);else if(!seeds.length&&local(currentTrack))add(currentTrack,true);
    await init();renderSeeds();if(seeds.length)schedule();
  }
  function add(track,mix) {
    if(!local(track)){setStatus("preview-status","Нет локальных признаков");return;}
    if(!mix)seeds=[track];else if(!seeds.some(t=>t.id===track.id)&&seeds.length<8)seeds.push(track);
    else if(!seeds.some(t=>t.id===track.id)){setStatus("preview-status","Максимум 8 источников");return;}
    renderSeeds();schedule();
  }
  function renderSeeds(){
    if(!$("seeds"))return;
    $("seeds").replaceChildren(...seeds.map((t,i)=>{
      const el=document.createElement("div");el.className="r-item r-row r-between";
      el.innerHTML=`<span>${esc(t.artist)} · <strong>${esc(t.title)}</strong></span><button class="btn-pill">Убрать</button>`;
      el.querySelector("button").onclick=()=>{seeds.splice(i,1);renderSeeds();schedule();};return el;
    }));
  }
  async function find(){
    searchAbort?.abort();const ctrl=searchAbort=new AbortController();const q=$("search").value.trim();
    if(!q)return;
    try{const r=await fetch("/tracks?q="+encodeURIComponent(q)+"&limit=30",{signal:ctrl.signal});if(!r.ok)throw Error("Поиск недоступен");
      const tracks=(await r.json()).filter(local);if(ctrl.signal.aborted)return;
      $("found").replaceChildren(...tracks.map(t=>{
        const el=document.createElement("div");el.className="r-item r-row r-between";
        el.innerHTML=`<span>${esc(t.artist)} · ${esc(t.title)}</span><button class="btn-pill">Добавить</button><button class="btn-pill">Заменить набор</button>`;
        el.children[1].onclick=()=>add(t,true);el.children[2].onclick=()=>add(t,false);return el;
      }));if(!tracks.length)$("found").textContent="Нет локальных треков";
    }catch(e){if(!ctrl.signal.aborted)$("found").textContent=e.message;}
  }
  function loadPreset(name){
    if(!presets)return;
    weights=Object.fromEntries(Object.keys(labels).map(k=>[k,{weight:presets[name]?.[k]??presets.balance[k],enabled:!!presets[name]?.[k]}]));
    if(name==="custom"){
      const saved=stored().weights;
      weights=Object.fromEntries(Object.entries(presets.balance).map(([k,w])=>[k,{weight:saved&&Number.isFinite(saved[k]?.weight)?Math.round(Math.max(0,Math.min(100,saved[k].weight))):w,enabled:saved?!!saved[k]?.enabled:true}]));
    }
    renderWeights();
  }
  function renderWeights(){
    $("weights").innerHTML=Object.entries(labels).map(([k,v])=>`<div class="r-weight" data-feature="${k}"><label><input type="checkbox" ${weights[k]?.enabled?"checked":""}> ${v}</label><input type="range" aria-label="${v}" min="0" max="100" step="1" value="${weights[k]?.weight||0}"><input type="number" aria-label="${v}, вес" min="0" max="100" step="1" value="${weights[k]?.weight||0}"><small>—</small></div>`).join("");
    $("weights").querySelectorAll(".r-weight").forEach(row=>{
      const [check,slider,number]=row.querySelectorAll("input");const k=row.dataset.feature;
      for(const field of [check,slider,number]){field.disabled=$("preset").value==="legacy";field.oninput=()=>{
        const value=Math.round(Math.max(0,Math.min(100,Number(field===number?number.value:slider.value)||0)));
        slider.value=number.value=value;weights[k]={weight:value,enabled:check.checked};$("preset").value="custom";schedule();
      };}
    });refreshCoverage();
  }
  let coverageSeq=0;
  async function refreshCoverage(){
    if(!$("windows"))return;
    const token=++coverageSeq;
    try{const data=await api("/features?windows="+$("windows").value);if(token!==coverageSeq)return;
      $("weights").querySelectorAll(".r-weight").forEach(row=>{const g=data.groups[featureGroup[row.dataset.feature]];row.querySelector("small").textContent=g.count+"/"+data.total;row.querySelector("small").dataset.coverage=g.count+"/"+data.total;row.querySelector("small").title=g.ready?"Группа готова":g.missing.join(", ");});
      setStatus("coverage","Покрытие по группам выбранного профиля (смена профиля может потребовать анализа). Если данных не хватает, откройте «Анализ библиотеки» ниже. "+($("preset").value==="legacy"?"Старый CLAP использует отдельный индекс.":""));
      if(fixedA && fixedA.request.preset!=="legacy" && Number($("windows").value)===fixedA.request.windows &&
         (fixedA.data.index.index_revision!==data.index_revision||fixedA.data.index.profile_id!==data.profile_id))setStatus("ab-status","A устарел — пересчитайте A.");
    }catch(e){if(token===coverageSeq)setStatus("coverage",e.message);}
  }
  function settings(){
    const preset=$("preset").value;
    if(!seeds.length)throw Error("Добавьте локальный источник");
    if(!presets)throw Error("Настройки радио ещё загружаются");
    if(!capability.full)throw Error("Для радио требуется Full (requirements-radio.txt)");
    if(preset!=="legacy"&&!Object.values(weights).some(w=>w.enabled&&w.weight>0))throw Error("Включите хотя бы один признак");
    return {track_ids:seeds.map(t=>t.id),windows:Number($("windows").value),preset:preset==="custom"?"balance":preset,
      ...(preset==="legacy"?{}:{weights:clone(weights)}),combination:$("combination").value,explain:true};
  }
  function invalidate(){++seq;++compareSeq;compareAbort?.abort();previewAbort?.abort();latest=null;$("fix").disabled=true;$("results").replaceChildren();
    if(fixedA)setStatus("ab-status","Настройки изменились. Сравните с A заново; при смене источников зафиксируйте A снова.");
    comparison=null;$("ab").replaceChildren();
  }
  function schedule(){
    if(!$("close"))return;
    clearTimeout(previewTimer);
    invalidate();
    setStatus("preview-status","Рассчитываем…");
    previewTimer=setTimeout(preview,300);
  }
  async function preview(){
    clearTimeout(previewTimer);previewTimer=null;invalidate();const token=seq;const ctrl=previewAbort=new AbortController();
    try{const request={...settings(),limit:20};setStatus("preview-status","Рассчитываем…");
      const data=await api("/preview",request,ctrl.signal);if(token!==seq)return;
      latest={request,data};$("fix").disabled=false;
      setStatus("preview-status",data.items.length+" из "+data.diagnostics.candidates+" кандидатов"+(data.reason?" · "+(why[data.reason]||data.reason):""));
      for(const row of $("weights").querySelectorAll(".r-weight")){const k=row.dataset.feature;const notes=data.diagnostics.sources.map(s=>s.notes[k]).filter(Boolean);if(notes.length){const small=row.querySelector("small");const message=notes.map(n=>reason[n]||n).join("; ");small.title=message;small.textContent=(small.dataset.coverage||"—")+" · "+message;}}
      renderList($("results"),data.items,request.track_ids,null,data.index.profile_id==="legacy");
    }catch(e){if(token===seq&&!ctrl.signal.aborted){$("results").replaceChildren();setStatus("preview-status",e.message+" · Проверьте признаки и профиль в анализе библиотеки.");}}
  }
  function summary(v){if(v==null)return "нет данных";if(Array.isArray(v))return v.join(", ");if(typeof v==="object")return Object.entries(v).map(([k,a])=>k+": "+(typeof a==="number"?num(a):a)).join(", ");return String(v);}
  function explanation(t,legacy){
    const e=t.explanation;if(!e)return "";
    return `<details><summary>Почему этот трек?</summary>${e.sources.map(s=>`<details><summary>Источник ${s.track_id} · покрытие ${num(s.coverage)} · оценка ${num(s.score)}</summary><div class="r-table"><table><thead><tr>${["Признак","Исходный","Кандидат","Сходство",legacy?"Косинус":"Перцентиль","Эфф. вес","Вклад"].map(x=>"<th>"+x+"</th>").join("")}</tr></thead><tbody>${Object.entries(s.features).map(([k,f])=>`<tr><td>${esc(labels[k])}<br>${esc(reason[f.missing_reason]||f.note||"")}</td><td>${esc(summary(f.seed))}</td><td>${esc(summary(f.candidate))}</td><td>${num(f.raw_similarity)}</td><td>${num(f.normalized)}</td><td>${num(f.effective_weight)}</td><td>${num(f.contribution)}</td></tr>`).join("")}</tbody></table></div><p class="r-hint">База ${num(s.base)} · поправка ${num(s.coverage_adjustment)} · вклад источника ${num(s.contribution)}</p></details>`).join("")}<p class="r-hint">Штраф ${num(e.penalty)} · ${e.selection==="weighted_random"?"взвешенная выборка":"по рейтингу"} ${e.quota?"· квота "+esc(e.quota):""} ${e.relaxed?"· замена":""}</p></details>`;
  }
  function markKey(ids,id){return [...ids].sort((a,b)=>a-b).join(",")+"/"+id;}
  function stats(list,ids){const rated=list.map(t=>marks[markKey(ids,t.id)]).filter(Boolean);return rated.length+" оценено · "+(rated.length?Math.round(100*rated.filter(x=>x==="good").length/rated.length)+"% подходят":"—");}
  function renderList(container,list,ids,other=null,legacy=false){
    container.replaceChildren();const info=document.createElement("p");info.className="r-hint";info.textContent=stats(list,ids);container.append(info);
    for(const t of list){
      const el=document.createElement("div");el.className="r-item";const previous=other?.findIndex(x=>x.id===t.id);
      el.innerHTML=`<div class="r-row r-between"><span><strong>${t.position}. ${esc(t.title)}</strong> · ${esc(t.artist)} · ${num(t.score)} ${other?(previous===-1?"· только здесь":"· "+(previous+1)+" → "+t.position):""}</span><button class="btn-pill">Слушать</button></div><select aria-label="Оценка"><option value="">Не оценено</option><option value="good">Подходит</option><option value="mood">Не то настроение</option><option value="similarity">Не похоже</option></select>${explanation(t,legacy)}`;
      el.querySelector("button").onclick=()=>{stop();if(currentTrack)playbackHistory.push(currentTrack);playTrack(t);};
      const sel=el.querySelector("select"),key=markKey(ids,t.id);sel.value=marks[key]||"";
      sel.onchange=()=>{if(sel.value)marks[key]=sel.value;else delete marks[key];persist({marks});info.textContent=stats(list,ids);if(comparison)renderAB();};
      container.append(el);
    }
  }
  function fix(){if(!latest)return;++compareSeq;compareAbort?.abort();fixedA=clone(latest);comparison=null;$("ab").replaceChildren();setStatus("ab-status","A зафиксирован.");}
  function rankConfig(r){const {track_ids,combination,explain,limit,...config}=r;return config;}
  const revisionEqual=(a,b)=>a.index_revision===b.index_revision&&a.profile_id===b.profile_id&&a.snapshot_id===b.snapshot_id;
  async function compare(){
    // Flush a pending preview before it can cancel the new A/B request.
    if(previewTimer)preview();
    if(!fixedA){setStatus("ab-status","Сначала зафиксируйте A");return;}
    const token=++compareSeq, a=fixedA;compareAbort?.abort();const ctrl=compareAbort=new AbortController();try{
      const b={...settings(),limit:10};if(JSON.stringify(a.request.track_ids)!==JSON.stringify(b.track_ids))throw Error("A устарел: изменились источники. Зафиксируйте A повторно.");
      setStatus("ab-status","Считаем общий каталог…");
      const [left,right]=await Promise.all([api("/preview",{...a.request,limit:10,common_with:rankConfig(b)},ctrl.signal),api("/preview",{...b,common_with:rankConfig(a.request)},ctrl.signal)]);
      if(token!==compareSeq||fixedA!==a)return;
      if(!revisionEqual(a.data.index,left.index))throw Error("A устарел: изменился индекс. Выполните preview и зафиксируйте A снова.");
      if(!revisionEqual(left.index,right.common_with)||!revisionEqual(right.index,left.common_with)||left.diagnostics.candidates!==right.diagnostics.candidates)throw Error("Индекс изменился во время сравнения. Повторите.");
      comparison={left,right,ids:b.track_ids};renderAB();setStatus("ab-status","Общий каталог: "+left.diagnostics.candidates+" · только A: выпали из B; только B: новые.");
    }catch(e){if(token===compareSeq&&!ctrl.signal.aborted)setStatus("ab-status",e.message);}
  }
  function renderAB(){if(!comparison)return;const {left,right,ids}=comparison;
    $("ab").replaceChildren(...[[left,right,"A"],[right,left,"B"]].map(([d,o,title])=>{const el=document.createElement("section");el.innerHTML="<h3>"+title+"</h3>";const list=document.createElement("div");el.append(list);renderList(list,d.items,ids,o.items,d.index.profile_id==="legacy");return el;}));}
  function stop(){
    session=null;radioMode=false;nextAbort?.abort();nextAbort=null;pending=null;
    playbackQueue=playbackQueue.filter(t=>!t.radioAuto);updateQueueUI();
    document.getElementById("radio-btn").classList.remove("active");setStatus("session","Радио остановлено.");
  }
  async function start(apply){
    if(apply&&!session){setStatus("session","Сначала запустите радио");return;}
    try{
      const config={...settings(),limit:10,strictness:Number($("strictness").value),diversity:Number($("diversity").value),
        familiarity:$("familiarity").value,relax:$("relax").checked,allow_repeats:$("repeat").checked};
      const old=session;const already=apply?old.consumed:[];stop();
      session={config,seedTrack:seeds[0],context:{seed:Math.floor(Math.random()*2**32),recent_ids:[...new Set([...already,...playbackQueue.filter(local).map(t=>t.id),...(local(currentTrack)?[currentTrack.id]:[])])].slice(-50000)},consumed:[...already],blocked:false};
      radioMode=true;document.getElementById("radio-btn").classList.add("active");
      const active=session;await refill(true);if(session!==active)return;
      if(!apply&&(!currentTrack||audio.ended||audio.paused)&&playbackQueue.length)playTrack(active.seedTrack);
    }catch(e){setStatus("session",e.message);}
  }
  function played(track){if(session&&local(track)&&!session.consumed.includes(track.id)){session.consumed.push(track.id);if(session.consumed.length>50000)session.consumed.shift();}}
  function refill(force=false){
    if(!session||session.blocked||(!force&&playbackQueue.filter(t=>t.radioAuto).length>3))return Promise.resolve(false);
    if(pending)return pending;
    const active=session,ctrl=nextAbort=new AbortController();
    const run=(async()=>{
      try{setStatus("session","Подбираем следующую порцию…");
        const data=await api("/next",{...active.config,context:active.context},ctrl.signal);
        if(session!==active||ctrl.signal.aborted)return false;
        active.context=data.context;
        const excluded=new Set([currentTrack?.id,...playbackQueue.map(t=>t.id)]);
        const tracks=data.items.filter(t=>{if(excluded.has(t.id))return false;excluded.add(t.id);return true;});
        playbackQueue.push(...tracks.map(t=>({...t,radioAuto:true,radioLegacy:active.config.preset==="legacy"})));updateQueueUI();
        active.blocked=!!data.reason||!tracks.length;
        setStatus("session",active.blocked?(why[data.reason]||"Нет новых треков в порции.")+" Измените настройки и нажмите «Применить».":"Радио активно · "+playbackQueue.filter(t=>t.radioAuto).length+" в очереди"+(Object.keys(data.diagnostics.shortages||{}).length?" · нехватка группы":""));
        return tracks.length>0;
      }catch(e){if(session===active&&!ctrl.signal.aborted){active.blocked=true;setStatus("session",e.message+" · Примените настройки повторно.");}return false;}
      finally{if(session===active&&nextAbort===ctrl){pending=null;nextAbort=null;}}
    })();pending=run;return run;
  }
  async function continuePlayback(){const active=session,track=currentTrack;await refill(true);if(session===active&&currentTrack===track&&playbackQueue.length)playNextInQueue();}
  async function refreshAnalysis(){
    const ticket=++analysisSeq;analysisInfo=null;try{const d=await api("/features?windows="+$("job-windows").value);if(ticket!==analysisSeq)return;analysisInfo=d;
      for(const [k,g] of Object.entries(d.groups))setStatus("group-"+k,`${g.count}/${d.total} · версия ${g.version.slice(0,10)} · ${g.ready?"готово":"не хватает: "+g.missing.join(", ")}${g.ready?"":k==="acoustic"?"\npython -m pip install -r requirements-radio.txt":"\npython -m app.radio prepare --groups "+k+" --download"}${g.last_error?"\n"+g.last_error.message:""}`);
    }catch(e){setStatus("owner-hint",e.message);}
  }
  async function launch(mode){
    if(!capability.owner||!capability.full)return;
    if(jobBusy){setStatus("job-status","Обновляем состояние; повторите через секунду.");return;}
    const selected=[...$("group-list").querySelectorAll("input:checked")].map(x=>x.dataset.group);
    if(!selected.length){setStatus("job-status","Выберите группы");return;}
    if(mode==="rebuild"&&!analysisInfo){setStatus("job-status","Дождитесь загрузки объёма библиотеки.");return;}
    if(mode==="rebuild"&&!confirm("Пересчитать выбранные группы для "+analysisInfo.total+" треков?"))return;
    const ids=[...new Set([...seeds.map(t=>t.id),...Object.keys(marks).filter(k=>k.startsWith(seeds.map(t=>t.id).sort((a,b)=>a-b).join(",")+"/")).map(k=>Number(k.split("/")[1]))])].slice(0,200);
    jobBusy=true;
    try{await api("/jobs",{groups:selected,windows:Number($("job-windows").value),device:$("device").value,mode,count:200,seed:42,...(mode==="sample"?{include_ids:ids}:{})});}
    catch(e){setStatus("job-status",e.message);jobBusy=false;return;}
    jobBusy=false;pollJob();
  }
  async function jobAction(action){if(!job||!capability.owner)return;if(jobBusy){setStatus("job-status","Обновляем состояние; повторите через секунду.");return;}jobBusy=true;try{await api("/jobs/"+job.id+"/"+action,{});}catch(e){setStatus("job-status",e.message);jobBusy=false;return;}jobBusy=false;pollJob();}
  function secs(v){return v==null?"—":Math.round(v)+" с";}
  async function pollJob(){
    clearTimeout(jobTimer);if(jobBusy)return;jobBusy=true;
    try{const prev=job;job=await api("/jobs/current");const active=job&&["queued","running"].includes(job.state);
      $("job-actions").querySelectorAll("[data-mode]").forEach(b=>b.disabled=!!active||!capability.full);
      $("cancel").disabled=!active||!!job?.cancel;$("resume").disabled=!job||!["cancelled","failed","interrupted"].includes(job.state)||!capability.full;
      $("progress").max=job?.total||1;$("progress").value=job?.processed||0;
      setStatus("job-status",job?`${job.state} · ${job.stage||"ожидание"} · ${job.spec.windows} окон · ${job.device||job.spec.device}
${job.processed||0}/${job.total||0} · новые ${job.succeeded||0} · кеш ${job.cached||0} · частичные ${job.partial||0} · ошибки ${job.failed||0}
${job.rate?job.rate+" треков/с":"Оцениваем скорость"} · прошло ${secs(job.elapsed)} · осталось ${secs(job.eta)} · прогрев ${secs(job.warmup_seconds)}
${job.estimate_reliable?"Прогноз":"Предварительная оценка"}: 20 000 — ${secs(job.estimate_20000_seconds)} · остаток — ${secs(job.estimate_remaining_seconds)}
${Object.entries(job.groups||{}).map(([k,g])=>groups[k]+": "+(g.succeeded||0)+" новых, "+(g.cached||0)+" кеш, "+(g.failed||0)+" ошибок").join("\n")}
${(job.errors||[]).slice(-5).join("\n")}`:"Заданий нет");
      if(active)jobTimer=setTimeout(pollJob,1500);else if(prev&&["queued","running"].includes(prev.state)){refreshAnalysis();refreshCoverage();schedule();}
    }catch(e){setStatus("job-status","Связь потеряна. Последнее известное состояние: "+(job?.state||"неизвестно")+". "+e.message);if(job&&["queued","running"].includes(job.state))jobTimer=setTimeout(pollJob,2000);}
    finally{jobBusy=false;}
  }
  async function showWhy(track){await open();$("queue-why").innerHTML="<h3>"+esc(track.title)+" · выбор очереди</h3>"+explanation(track,track.radioLegacy);$("queue-why").querySelector("details")?.setAttribute("open","");$("queue-why").scrollIntoView({block:"start"});}
  return {open,init,local,stop,refill,continuePlayback,played,showWhy};
})();
