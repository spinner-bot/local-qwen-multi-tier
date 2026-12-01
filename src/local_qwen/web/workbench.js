"use strict";
const el = id => document.getElementById(id);
const state = {token:"", session:null, sessions:[], query:"", busy:false, abort:null, timer:null, awaitingText:false, retry:null};
let noticeTimer;

function notice(message) {
  clearTimeout(noticeTimer);
  el("notice").textContent = message;
  el("notice").hidden = !message;
  noticeTimer = setTimeout(() => el("notice").hidden = true, 8000);
}
function logout() {
  clearTimeout(state.timer);
  state.timer = null;
  if (state.abort) state.abort.abort();
  Object.assign(state, {token:"", session:null, sessions:[], query:"", retry:null});
  el("workspace").hidden = el("logout").hidden = true;
  el("login").hidden = false;
  el("runtime").textContent = "";
  for (const id of ["messages","sessions","memories"]) el(id).replaceChildren();
  for (const id of ["prompt","project","key","value","token","query"]) el(id).value = "";
  el("title").textContent = "选择或新建会话";
  el("context").textContent = "";
  el("compose").hidden = el("remove").hidden = true;
  el("clear-search").hidden = el("no-matches").hidden = true;
  el("scope").replaceChildren(new Option("个人", ""));
  el("token").focus();
}
async function request(path, method, data, signal, headers={}) {
  const token = state.token;
  const response = await fetch(path, {method, signal, cache:"no-store",
    headers:{Authorization:"Bearer "+token, "Content-Type":"application/json", ...headers},
    body:data === undefined ? undefined : JSON.stringify(data)});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    if (response.status === 401 && token === state.token) logout();
    throw new Error(typeof error.detail === "string" ? error.detail : "请求失败 ("+response.status+")");
  }
  return response;
}
async function api(path, method="GET", data) {
  const response = await request(path, method, data);
  if (response.status !== 204) return response.json();
}
async function action(job) {
  if (state.busy) return;
  state.busy = true;
  const controls = document.querySelectorAll("button:not(#cancel), select, input, textarea");
  controls.forEach(item => item.disabled = true);
  try { await job(); }
  catch (e) { notice(e.name === "AbortError" ? "已停止等待。重新打开会话可同步最新记录。" : e.message); }
  finally {
    state.busy = false;
    controls.forEach(item => item.disabled = false);
    const create = el("create").querySelector("button");
    create.disabled = !el("model").options.length;
    create.textContent = create.disabled ? "尚未分配模型" : "新建会话";
  }
}
function button(text, job) {
  const item = document.createElement("button");
  item.type = "button"; item.textContent = text;
  item.onclick = () => action(job);
  return item;
}
function form(id, job) {
  el(id).onsubmit = event => { event.preventDefault(); action(job); };
}
async function refreshStatus() {
  const token = state.token;
  const controller = state.abort;
  const s = await api("/api/status");
  if (!token || token !== state.token) return;
  const load = s.loading ? "加载 "+s.loading : (s.model || "模型待机");
  el("runtime").textContent = s.user+" · "+load+(s.waiting ? " · 等待 "+s.waiting : "");
  if (!controller || controller !== state.abort || !state.awaitingText || !state.session) return;
  const request = (s.requests || []).find(row => row.session_id === state.session.id);
  if (!request) return;
  const stages = {queued:"排队第 "+request.queue_position+" 位", loading:"正在加载 "+request.model.toUpperCase(),
                  running:"模型已就绪，等待首段回答"};
  el("pending").textContent = stages[request.state]+" · 已用 "+request.elapsed_seconds+" 秒";
}
function pollStatus(interval) {
  clearTimeout(state.timer);
  const tick = async () => {
    const timer = state.timer;
    try { await refreshStatus(); }
    catch (error) { if (state.timer === timer) notice(error.message); }
    finally {
      if (state.timer === timer && state.token) state.timer = setTimeout(tick, interval);
    }
  };
  if (state.token) state.timer = setTimeout(tick, interval);
}
function renderSessions() {
  el("sessions").replaceChildren(...state.sessions.map(s => {
    const item = button(s.title || ("新会话 · "+s.tier.toUpperCase()), () => openSession(s.id));
    if (s.match_excerpt && s.match_excerpt !== s.title) {
      const excerpt = document.createElement("small");
      excerpt.textContent = s.match_excerpt;
      item.append(excerpt);
    }
    item.setAttribute("aria-current", String(!!state.session && s.id === state.session.id));
    return item;
  }));
}
async function list(append=false, query=state.query) {
  const params = new URLSearchParams({limit:"30", offset:String(append ? state.sessions.length : 0)});
  if (query) params.set("q", query);
  const rows = await api("/api/sessions?" + params);
  state.query = el("query").value = query;
  state.sessions = append ? state.sessions.concat(rows) : rows;
  renderSessions();
  el("more").hidden = rows.length < 30;
  el("clear-search").hidden = !query;
  el("no-matches").hidden = !query || state.sessions.length > 0;
}
function message(row) {
  const item = document.createElement("div");
  item.className = "message"+(row.role === "user" ? " mine" : "");
  const label = document.createElement("b");
  label.textContent = row.role === "user" ? "你" : "Qwen";
  item.append(label, document.createTextNode(row.content));
  el("messages").append(item);
  return item;
}
async function listMemories() {
  const project = el("scope").value;
  const rows = await api("/api/memories?project="+encodeURIComponent(project));
  el("memories").replaceChildren(...rows.map(row => {
    const item = document.createElement("article");
    const name = document.createElement("strong");
    name.textContent = row.key;
    const value = document.createElement("p");
    value.textContent = row.value;
    item.append(name,value,button("编辑", () => {
      el("key").value=row.key; el("value").value=row.value;
    }),button("删除", async () => {
      if (!confirm("删除记忆「"+row.key+"」？")) return;
      await api("/api/memories?"+new URLSearchParams({project,key:row.key}),"DELETE");
      await listMemories();
    }));
    return item;
  }));
}
async function openSession(id) {
  let after=0, detail;
  const rows=[];
  do {
    detail=await api("/api/sessions/"+id+"?limit=200&after="+after);
    rows.push(...detail.messages);
    if (detail.messages.length) after=detail.messages[detail.messages.length-1].id;
  } while (detail.has_more);
  state.session=detail;
  el("title").textContent=detail.title || "新会话";
  el("context").textContent=[detail.tier.toUpperCase(),detail.project].filter(Boolean).join(" · ");
  el("prompt").value="";
  el("messages").replaceChildren();
  rows.forEach(message);
  el("messages").scrollTop=el("messages").scrollHeight;
  el("scope").replaceChildren(new Option("个人",""));
  if (detail.project) el("scope").add(new Option(detail.project,detail.project));
  el("key").value=el("value").value="";
  el("compose").hidden=el("remove").hidden=false;
  renderSessions();
  await listMemories();
}
form("access",async () => {
  state.token=el("token").value.trim();
  await refreshStatus();
  const models=await api("/v1/models");
  el("model").replaceChildren(...models.data.map(m => new Option(m.id.toUpperCase(),m.id)));
  await list();
  await listMemories();
  el("token").value="";
  el("login").hidden=true;
  el("workspace").hidden=el("logout").hidden=false;
  pollStatus(5000);
});
el("logout").onclick=logout;
form("create",async () => {
  const s=await api("/api/sessions","POST",{model:el("model").value,project:el("project").value.trim()});
  await list(false, ""); await openSession(s.id);
});
form("search", () => list(false, el("query").value.trim()));
el("clear-search").onclick = () => action(() => list(false, ""));
el("more").onclick=() => action(() => list(true));
el("scope").onchange=() => action(async () => {
  el("key").value=el("value").value=""; await listMemories();
});
form("save",async () => {
  await api("/api/memories","PUT",{key:el("key").value,value:el("value").value,project:el("scope").value});
  el("key").value=el("value").value=""; await listMemories();
});
el("remove").onclick=() => action(async () => {
  if (!confirm("删除此会话和全部消息？")) return;
  await api("/api/sessions/"+state.session.id,"DELETE");
  state.session=null; el("messages").replaceChildren();
  el("title").textContent="选择或新建会话"; el("context").textContent="";
  el("compose").hidden=el("remove").hidden=true;
  el("scope").replaceChildren(new Option("个人",""));
  el("key").value=el("value").value="";
  await list(); await listMemories();
});
async function readAnswer(response, append) {
  if (!response.body) throw new Error("浏览器无法读取模型回复。");
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", {fatal:true});
  let buffer = "";
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) throw new Error("连接已中断，可重试原问题或刷新会话查看记录。");
      buffer += decoder.decode(chunk.value, {stream:true});
      let end;
      while ((end = buffer.indexOf("\n")) !== -1) {
        const event = JSON.parse(buffer.slice(0,end));
        buffer = buffer.slice(end+1);
        if (event.type === "done") return event;
        if (event.type === "error") throw new Error(event.detail);
        if (event.type !== "delta" || typeof event.text !== "string") throw new Error("回复格式无效");
        append(event.text);
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
form("compose",async () => {
  const content=el("prompt").value.trim();
  if (!content || !state.session) return;
  const id=state.session.id;
  state.abort=new AbortController();
  state.awaitingText=true;
  pollStatus(1000);
  el("cancel").hidden=false; el("pending").textContent="正在等待模型回答…";
  const history = el("messages");
  const question = message({role:"user", content});
  const preview = message({role:"assistant", content:""});
  preview.setAttribute("aria-busy","true");
  history.scrollTop=history.scrollHeight;
  let committed = false;
  try {
    if (!state.retry || state.retry.id!==id || state.retry.content!==content) {
      state.retry={id,content,key:crypto.randomUUID()};
    }
    const response = await request("/api/sessions/"+id+"/turns","POST",{content},state.abort.signal,
                {"Accept":"application/x-ndjson", "Idempotency-Key":state.retry.key});
    const answer = await readAnswer(response, text => {
      const follow = history.scrollHeight-history.scrollTop-history.clientHeight < 40;
      preview.lastChild.appendData(text);
      if (state.awaitingText) {
        state.awaitingText=false;
        pollStatus(5000);
        el("pending").textContent="正在回答…";
      }
      if (follow) history.scrollTop=history.scrollHeight;
    });
    committed=true;
    preview.removeAttribute("aria-busy");
    el("prompt").value="";
    state.retry=null;
    if (answer.omitted_history_turns) notice("本次回答少带入了 "+answer.omitted_history_turns+" 轮较早对话，历史记录已保留。");
    await list();
    const current=state.sessions.find(session => session.id === id);
    if (current && state.session && state.session.id === id) {
      state.session=current;
      el("title").textContent=current.title || "新会话";
    }
  } finally {
    if (!committed) { question.remove(); preview.remove(); }
    state.awaitingText=false; state.abort=null; pollStatus(5000);
    el("cancel").hidden=true; el("pending").textContent="";
  }
});
el("cancel").onclick=() => { if (state.abort) state.abort.abort(); };
