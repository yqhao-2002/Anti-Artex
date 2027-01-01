const $ = id => document.getElementById(id);
const labels = {captured:"已捕获",blocked:"已拦截",observed:"普通观察"};
let overview = null;
let selected = null;
const add = (parent,tag,text,cls) => { const node=document.createElement(tag); node.textContent=text; if(cls) node.className=cls; parent.append(node); return node; };
const timeText = value => value ? new Date(value).toLocaleString() : "—";
function showNotice(message,error=false){ $("notice").textContent=message; $("notice").className=error?"error":""; }
async function getJSON(path){ const response=await fetch(path,{cache:"no-store"}); if(!response.ok) throw new Error(response.status===503?"证据不可用或校验失败":"请求失败："+response.status); return response.json(); }
function renderStats(data){
 const cards=[["可见会话",data.visible_sessions,"最近证据窗口"],["已捕获",data.states.captured,"命中诱饵并进入镜像"],["入口事件",data.gateway_events,"哈希链已验证"],["镜像事件",data.mirror_events,"哈希链已验证"]];
 $("stats").replaceChildren();
 for(const [label,value,hint] of cards){ const card=add($("stats"),"div","","stat"); add(card,"div",label,"label"); add(card,"div",String(value),"value"); add(card,"div",hint,"hint"); }
}
function renderSessions(){
 const body=$("sessions"); body.replaceChildren();
 const filter=$("filter").value;
 const list=overview.sessions.filter(item=>filter==="all"||item.state===filter);
 if(!list.length){ const row=add(body,"tr",""); const cell=add(row,"td","当前筛选没有会话"); cell.colSpan=6; return; }
 for(const item of list){ const row=add(body,"tr","","clickable"+(selected===item.id?" active":"")); row.tabIndex=0;
   add(row,"td",item.id.slice(0,12)+"…","sid");
   add(row,"td",labels[item.state]||item.state,"pill "+item.state);
   add(row,"td",item.observed_source_ips.join(", ")||"—");
   add(row,"td",item.last_path||"—","path");
   add(row,"td",item.gateway_requests+" / "+item.mirror_requests);
   add(row,"td",timeText(item.last_seen));
   row.addEventListener("click",()=>selectSession(item.id));
   row.addEventListener("keydown",event=>{if(event.key==="Enter")selectSession(item.id);});
 }
}
function renderEvents(parent,title,events){
 add(parent,"h3",title+" · "+events.length);
 if(!events.length){add(parent,"p","没有关联事件");return;}
 for(const item of events.slice().reverse()){ const box=add(parent,"div","","event"); add(box,"small",timeText(item.at));
   add(box,"strong",(item.method||item.kind||"事件")+" "+(item.path||"")+" · "+(item.status??""));
   const text=[item.destination,item.route_reason,item.signal,item.control_revision?"版本 "+item.control_revision:null].filter(Boolean).join(" · ");
   if(text)add(box,"span",text);
 }
}
async function selectSession(id){
 try{ const data=await getJSON("/api/sessions/"+id); selected=id; renderSessions(); const pane=$("detail");pane.replaceChildren();
   const meta=add(pane,"div","","meta");
   const summary=overview.sessions.find(item=>item.id===id);
   add(meta,"b","会话 ID");add(meta,"span",data.id,"sid");
   add(meta,"b","当前分类");add(meta,"span",labels[summary?.state]||"—");
   add(meta,"b","入口观察地址");add(meta,"span",data.observed_source_ips.join(", ")||"—");
   add(meta,"b","框架线索");add(meta,"span",summary?.framework_candidates.join(", ")||"无（未验证）");
   add(meta,"b","最近活动");add(meta,"span",timeText(summary?.last_seen));
   renderEvents(pane,"入口时间线",data.gateway_events);
   renderEvents(pane,"镜像时间线",data.mirror_events);
 }catch(error){showNotice(error.message,true);}
}
async function refresh(){
 try{ const data=await getJSON("/api/overview?limit=100"); overview=data;renderStats(data);renderSessions();
   showNotice("证据链有效 · 最近每侧 "+data.event_window_per_chain+" 条事件窗口 · "+new Date().toLocaleTimeString());
   if(selected && data.sessions.some(item=>item.id===selected))await selectSession(selected);
 }catch(error){overview=null;$("sessions").replaceChildren();$("stats").replaceChildren();$("detail").textContent="证据不可用";showNotice(error.message,true);}
}
$("refresh").addEventListener("click",refresh);
$("filter").addEventListener("change",()=>{if(overview)renderSessions();});
refresh();
setInterval(refresh,10000);
