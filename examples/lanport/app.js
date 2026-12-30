const path=location.pathname;
const page=({"/":"home","/console":"console","/docs":"docs","/status":"status"})[path]||"home";
document.getElementById(page).classList.add("active");
document.querySelectorAll("[data-nav]").forEach(a=>a.classList.toggle("active",a.dataset.nav===path));
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const when=t=>new Date(t).toLocaleTimeString("zh-CN",{hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});
async function api(url,options={}) {
  const opts={cache:"no-store",...options};
  if(opts.body&&typeof opts.body!=="string"){opts.body=JSON.stringify(opts.body);opts.headers={"Content-Type":"application/json",...(opts.headers||{})}}
  const r=await fetch(url,opts); let data;
  try {data=await r.json()} catch {throw Error("接口返回格式错误")}
  if(!r.ok)throw Error(data.error||"请求失败 "+r.status);
  return data;
}
let toastTimer;
function toast(msg){const el=document.getElementById("toast");el.textContent=msg;el.classList.add("show");clearTimeout(toastTimer);toastTimer=setTimeout(()=>el.classList.remove("show"),3000)}
function stateClass(v){return v==="温控预警"?"warn":v==="已签收"?"done":""}
let shipments=[],selectedFilter="",searchText="",selectedId=null,lastEventVersion=-1,loading=false;
function renderShips(){
  const items=shipments.filter(s=>(!selectedFilter||s.state===selectedFilter)&&(!searchText||[s.id,s.client,s.route,s.cargo].some(v=>v.toLowerCase().includes(searchText))));
  document.getElementById("ship-count").textContent=items.length+" 条";
  document.getElementById("ship-body").innerHTML=items.map(s=>'<tr data-id="'+esc(s.id)+'"><td><b>'+esc(s.id)+'</b></td><td>'+esc(s.route)+'</td><td>'+esc(s.client)+' · '+esc(s.cargo)+'</td><td><span class="state-badge '+stateClass(s.state)+'">'+esc(s.state)+'</span></td><td>'+esc(s.temp)+'°C</td><td>'+esc(s.eta)+'</td></tr>').join("")||'<tr><td colspan="6">没有匹配的运单</td></tr>';
  document.querySelectorAll("#ship-body tr[data-id]").forEach(tr=>tr.addEventListener("click",()=>showShip(tr.dataset.id)));
}
function renderAlerts(items){
  document.getElementById("alerts-preview").innerHTML=items.slice(0,3).map((a,i)=>'<div class="alert-item"><i class="alert-dot '+(a.severity==="高"?"red":a.status==="已确认"?"green":"")+'"></i><div class="alert-text"><b>'+esc(a.title)+'</b><span>'+esc(a.shipment_id)+' · '+esc(a.time)+' · '+esc(a.status)+'</span></div><button class="ack" data-alert="'+esc(a.id)+'" '+(a.status==="已确认"?"disabled":"")+'>'+(a.status==="已确认"?"已确认":"确认")+'</button></div>').join("");
  document.querySelectorAll(".ack:not([disabled])").forEach(b=>b.addEventListener("click",async()=>{
    b.disabled=true;
    try{await api("/api/v1/alerts/"+encodeURIComponent(b.dataset.alert)+"/ack",{method:"POST",body:{}});toast("预警已确认");await loadConsole()}
    catch(e){toast("操作失败："+e.message);b.disabled=false}
  }));
}
function detailFields(s){
  document.getElementById("detail-title").textContent="运单详情 · "+s.id;
  document.getElementById("detail-fields").innerHTML=[["客户",s.client],["货物",s.cargo],["线路",s.route],["温控区间",s.range],["最近温度",s.temp+"°C"],["预计抵达",s.eta]].map(([a,b])=>'<div><label>'+esc(a)+'</label><b>'+esc(b)+'</b></div>').join("");
  document.getElementById("detail-progress").style.width=s.progress+"%";
  document.getElementById("advance-btn").disabled=s.progress>=100;
}
async function loadEvents(id){
  const events=await api("/api/v1/shipments/"+encodeURIComponent(id)+"/events");
  if(id!==selectedId)return;
  document.getElementById("detail-events").innerHTML=events.items.map(e=>'<div class="timeline-entry"><time>'+esc(e.time)+'</time><span>'+esc(e.description)+'</span></div>').join("")||'<p class="count">暂无记录</p>';
}
async function showShip(id,scroll=true){
  const s=shipments.find(x=>x.id===id);if(!s)return;
  selectedId=id;detailFields(s);
  const box=document.getElementById("ship-detail");box.classList.add("open");
  try{await loadEvents(id)}catch(e){document.getElementById("detail-events").textContent="事件暂时不可用"}
  if(scroll)box.scrollIntoView({behavior:"smooth",block:"nearest"});
}
async function loadConsole(){
  if(loading)return;
  loading=true;
  try{
    const [o,sh,al]=await Promise.all([api("/api/v1/overview"),api("/api/v1/shipments"),api("/api/v1/alerts")]);
    document.getElementById("kpi-active").textContent=o.active_shipments.toLocaleString();
    document.getElementById("kpi-ontime").textContent=o.on_time_rate+"%";
    document.getElementById("kpi-alert").textContent=String(o.active_alerts).padStart(2,"0");
    document.getElementById("kpi-sites").textContent=o.connected_sites;
    document.getElementById("last-sync").textContent=when(o.updated_at);
    shipments=sh.items;renderShips();renderAlerts(al.items);
    if(selectedId){const s=shipments.find(x=>x.id===selectedId);if(s)detailFields(s);if(lastEventVersion!==o.event_version)loadEvents(selectedId)}
    lastEventVersion=o.event_version;
  }catch(e){document.getElementById("last-sync").textContent="连接中断";toast("数据刷新失败："+e.message)}
  finally{loading=false}
}
async function loadHomeActivity(){
  try{
    const d=await api("/api/v1/activity");
    document.getElementById("home-activity").innerHTML=d.items.slice(0,3).map(e=>'<div class="activity-card"><small>'+esc(e.time)+' · '+esc(e.shipment_id)+'</small><b>'+esc(e.kind==="note"?"处理记录":e.kind==="alert_ack"?"预警处置":e.kind==="delivered"?"签收完成":"线路更新")+'</b><p>'+esc(e.description)+'</p></div>').join("");
  }catch{document.getElementById("home-activity").textContent="事件暂时不可用"}
}
function modal(open){
  const el=document.getElementById("create-modal");el.classList.toggle("open",open);
  if(open)el.querySelector("input").focus();
}
if(page==="console"){
  loadConsole();setInterval(loadConsole,7000);
  document.querySelectorAll(".filter[data-filter]").forEach(b=>b.addEventListener("click",()=>{document.querySelectorAll(".filter[data-filter]").forEach(x=>x.classList.remove("active"));b.classList.add("active");selectedFilter=b.dataset.filter;renderShips()}));
  document.getElementById("ship-search").addEventListener("input",e=>{searchText=e.target.value.trim().toLowerCase();renderShips()});
  document.getElementById("detail-close").addEventListener("click",()=>{selectedId=null;document.getElementById("ship-detail").classList.remove("open")});
  document.getElementById("create-open").addEventListener("click",()=>modal(true));
  document.getElementById("modal-close").addEventListener("click",()=>modal(false));
  document.getElementById("modal-cancel").addEventListener("click",()=>modal(false));
  document.getElementById("create-modal").addEventListener("click",e=>{if(e.target.id==="create-modal")modal(false)});
  document.addEventListener("keydown",e=>{if(e.key==="Escape")modal(false)});
  document.getElementById("create-form").addEventListener("submit",async e=>{
    e.preventDefault();
    const form=e.currentTarget,button=form.querySelector('button[type="submit"]');
    button.disabled=true;
    try{
      const item=await api("/api/v1/shipments",{method:"POST",body:Object.fromEntries(new FormData(form))});
      form.reset();modal(false);selectedFilter="";searchText="";document.getElementById("ship-search").value="";
      document.querySelectorAll(".filter[data-filter]").forEach(b=>b.classList.toggle("active",b.dataset.filter===""));
      await loadConsole();await showShip(item.id);toast("演示运单已创建");
    }catch(err){toast("创建失败："+err.message)}
    finally{button.disabled=false}
  });
  document.getElementById("note-form").addEventListener("submit",async e=>{
    e.preventDefault();if(!selectedId)return;
    const input=document.getElementById("note-input");const note=input.value.trim();if(!note)return;
    try{await api("/api/v1/shipments/"+encodeURIComponent(selectedId)+"/note",{method:"POST",body:{note}});input.value="";await loadEvents(selectedId);toast("处理记录已保存")}
    catch(err){toast("保存失败："+err.message)}
  });
  document.getElementById("advance-btn").addEventListener("click",async e=>{
    if(!selectedId)return;const button=e.currentTarget;button.disabled=true;
    try{await api("/api/v1/shipments/"+encodeURIComponent(selectedId)+"/advance",{method:"POST",body:{}});await loadConsole();await loadEvents(selectedId);toast("线路进度已更新")}
    catch(err){toast("操作失败："+err.message)}
    finally{button.disabled=false}
  });
}
if(page==="home"){loadHomeActivity();setInterval(loadHomeActivity,7000)}
if(page==="status"){
  document.getElementById("uptime").innerHTML=Array.from({length:30},()=>'<span></span>').join("");
  const refresh=()=>api("/api/v1/health").then(x=>document.getElementById("status-time").textContent=new Date(x.time).toLocaleString("zh-CN",{hour12:false})).catch(()=>document.getElementById("status-time").textContent="连接中断");
  refresh();setInterval(refresh,7000);
}
