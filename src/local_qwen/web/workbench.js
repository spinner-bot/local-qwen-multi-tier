"use strict";
const el = id => document.getElementById(id);
const state = {token:"", session:null, sessions:[], query:"", project:null, before:null, after:null, lastMessage:0, epoch:0, busy:false, abort:null, timer:null, awaitingText:false, retry:null};
let noticeTimer;
let memoryBase = null;
let forkAttempt = null;
let importAttempt = null;
let renameBase = null;
let deleteReview = null;
let titleSearchDirty = false;
let projectPage = [];
let projectSequence = 0;
let usageSequence = 0;
let modelCatalogue = null;
let statusSequence = 0;
let appliedStatus = 0;
const withdrawing = new Set();

function notice(message) {
  clearTimeout(noticeTimer);
  el("notice").textContent = message;
  el("notice").hidden = !message;
  noticeTimer = setTimeout(() => el("notice").hidden = true, 8000);
}
class LoginChanged extends Error {}
function logout(reason="") {
  state.epoch++;
  clearTimeout(state.timer);
  state.timer = null;
  if (state.abort) state.abort.abort();
  Object.assign(state, {token:"", session:null, sessions:[], query:"", project:null, before:null, after:null, lastMessage:0, retry:null});
  el("workspace").hidden = el("logout").hidden = true;
  el("login").hidden = false;
  el("login-reason").textContent = reason;
  el("login-reason").hidden = !reason;
  notice("");
  el("runtime").textContent = "";
  resetExport();
  resetMemoryExport();
  resetMemoryImport();
  el("memory-import").reset();
  el("memory-import-menu").open = false;
  resetImport();
  projectPage = [];
  projectSequence++;
  el("project-filter").replaceChildren(new Option("全部项目",""));
  el("project-filter-label").hidden = false;
  el("more-projects").hidden = true;
  el("import-model").replaceChildren(new Option("沿用文件中的模型",""));
  resetDelete();
  resetRename();
  resetFork();
  el("open-rename").hidden = el("open-fork").hidden = el("export-menu").hidden = true;
  modelCatalogue = null;
  withdrawing.clear();
  titleSearchDirty = false;
  appliedStatus = ++statusSequence;
  renderRequests([]);
  el("queue-panel").open = false;
  usageSequence++;
  el("usage-panel").open = false;
  el("usage-days").value = "30";
  el("usage-through").value = "";
  el("usage-summary").textContent = "";
  el("usage-models").replaceChildren();
  el("model-details").open = false;
  el("model-details").removeAttribute("aria-busy");
  el("model-info").textContent = "";
  el("model").replaceChildren();
  for (const id of ["messages","sessions","memories"]) el(id).replaceChildren();
  el("compose").reset();
  for (const id of ["project","key","value","token","query"]) el(id).value = "";
  el("title").textContent = "选择或新建会话";
  el("context").textContent = "";
  el("history-nav").hidden = el("compose").hidden = el("remove").hidden = true;
  el("clear-search").hidden = el("no-matches").hidden = true;
  el("scope").replaceChildren(new Option("个人", ""));
  resetMemoryEditor();
  el("token").focus();
}
async function request(path, method, data, signal, headers={}) {
  const token = state.token;
  const response = await fetch(path, {method, signal, cache:"no-store",
    headers:{Authorization:"Bearer "+token, "Content-Type":"application/json", ...headers},
    body:data instanceof Blob ? data : data === undefined ? undefined : JSON.stringify(data)});
  if (token !== state.token) throw new LoginChanged();
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    if (token !== state.token) throw new LoginChanged();
    if (response.status === 401) {
      const wasConnected = !el("workspace").hidden;
      logout(wasConnected ? "当前访问令牌已失效。请使用有效令牌重新连接。" : "");
      if (wasConnected) throw new LoginChanged();
    }
    const failure = new Error(typeof error.detail === "string" ? error.detail : "请求失败 ("+response.status+")");
    failure.status = response.status;
    failure.code = error.code;
    if (error.code === "title_changed") failure.currentTitle = error.current_title;
    throw failure;
  }
  return response;
}
async function api(path, method="GET", data, headers={}) {
  const token = state.token;
  const response = await request(path, method, data, undefined, headers);
  const result = response.status === 204 ? undefined : await response.json();
  if (token !== state.token) throw new LoginChanged();
  return result;
}
async function action(job) {
  if (state.busy) return;
  state.busy = true;
  state.epoch++;
  const controls = document.querySelectorAll("button:not(#cancel):not([data-withdraw]), select, input, textarea");
  controls.forEach(item => item.disabled = true);
  try { await job(); }
  catch (e) {
    if (!(e instanceof LoginChanged)) notice(e.name === "AbortError" ? "已停止等待。重新打开会话可同步最新记录。" : e.message);
  }
  finally {
    state.busy = false;
    controls.forEach(item => item.disabled = false);
    updateCreateButton();
    if (!state.token && !el("login").hidden) el("token").focus();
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
function renderRequests(requests) {
  const list = el("queue-rows");
  const previous = new Map(Array.from(list.children, node => [node.dataset.id, node]));
  for (const row of requests) {
    let node = previous.get(row.id);
    if (node) previous.delete(row.id);
    else {
      node = document.createElement("article");
      node.dataset.id = row.id;
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.dataset.withdraw = row.id;
      cancel.onclick = () => withdrawRequest(row.id, cancel);
      node.append(document.createElement("strong"), document.createElement("small"), cancel);
      list.append(node);
    }
    const [stage, location, cancel] = node.children;
    const label = row.state === "queued" ? "排队第 "+row.queue_position+" 位" :
                  row.state === "loading" ? "正在加载" : "运行中";
    stage.textContent = row.model.toUpperCase()+" · "+label;
    location.textContent = (row.session_id ? "会话 "+row.session_id : "API 请求")+" · "+row.id;
    if (cancel === document.activeElement && row.state !== "queued") el("queue-panel").querySelector("summary").focus();
    cancel.hidden = row.state !== "queued";
    cancel.disabled = withdrawing.has(row.id);
    cancel.textContent = cancel.disabled ? "正在撤回…" : "撤回排队";
    cancel.setAttribute("aria-label", "撤回 "+row.model.toUpperCase()+" 排队请求 "+row.id);
  }
  for (const node of previous.values()) {
    if (node.contains(document.activeElement)) el("queue-panel").querySelector("summary").focus();
    node.remove();
  }
  el("queue-count").textContent = requests.length ? "（"+requests.length+"）" : "";
  el("queue-empty").hidden = requests.length > 0;
}
async function withdrawRequest(id, control) {
  if (withdrawing.has(id)) return;
  const token = state.token;
  const hadFocus = document.activeElement === control;
  withdrawing.add(id);
  control.disabled = true;
  control.textContent = "正在撤回…";
  try {
    await api("/api/queue/"+encodeURIComponent(id), "DELETE");
    if (token === state.token) notice("已撤回排队请求。");
  } catch (error) {
    if (token === state.token) notice(error.message);
  } finally {
    if (token === state.token) {
      appliedStatus = ++statusSequence;
      await refreshStatus().catch(error => { if (token === state.token) notice(error.message); });
    }
    withdrawing.delete(id);
    if (control.isConnected) { control.disabled = false; control.textContent = "撤回排队"; }
    if (hadFocus && token === state.token && document.activeElement === document.body && el("queue-panel").open) {
      const next = control.isConnected && !control.hidden ? control : el("queue-panel").querySelector("summary");
      next.focus({preventScroll:true});
    }
  }
}
el("queue-panel").ontoggle = () => {
  const token = state.token;
  if (el("queue-panel").open && token) refreshStatus().catch(error => {
    if (token === state.token) notice(error.message);
  });
};
async function refreshStatus() {
  const sequence = ++statusSequence;
  const token = state.token;
  const controller = state.abort;
  const id = !state.busy && !document.hidden && state.session ? state.session.id : null;
  const epoch = state.epoch;
  const s = await api(id ? "/api/status?session_id="+encodeURIComponent(id) : "/api/status");
  if (!token || token !== state.token || sequence < appliedStatus) return;
  appliedStatus = sequence;
  renderRequests(s.requests || []);
  const load = s.loading ? "加载 "+s.loading : (s.model || "模型待机");
  el("runtime").textContent = [s.user, s.device, load].filter(Boolean).join(" · ")+(s.waiting ? " · 等待 "+s.waiting : "");
  if (id && ownsView(id, epoch) && "session" in s) await followSession(id, epoch, s.session);
  if (!controller || controller !== state.abort || !state.awaitingText || !state.session) return;
  const request = (s.requests || []).find(row => row.session_id === state.session.id);
  if (!request) return;
  const stages = {queued:"排队第 "+request.queue_position+" 位", loading:"正在加载 "+request.model.toUpperCase(),
                  running:"模型已就绪，等待首段回答"};
  el("pending").textContent = stages[request.state]+" · 已用 "+request.elapsed_seconds+" 秒";
}
function pollStatus(interval, firstDelay=interval) {
  clearTimeout(state.timer);
  const tick = async () => {
    const timer = state.timer;
    try { await refreshStatus(); }
    catch (error) { if (state.timer === timer) notice(error.message); }
    finally {
      if (state.timer === timer && state.token) state.timer = setTimeout(tick, interval);
    }
  };
  if (state.token) state.timer = setTimeout(tick, firstDelay);
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && state.token && !state.busy) pollStatus(5000, 0);
});
function renderSessions() {
  el("sessions").replaceChildren(...state.sessions.map(s => {
    const item = button(s.tier.toUpperCase()+" · "+(s.title || "新会话"), () => openSession(s.id, s.match_id));
    if (s.match_excerpt && s.match_excerpt !== s.title) {
      const excerpt = document.createElement("small");
      excerpt.textContent = s.match_excerpt;
      item.append(excerpt);
    }
    item.setAttribute("aria-current", String(!!state.session && s.id === state.session.id));
    return item;
  }));
}
function projectValue(name) { return name === null ? "" : JSON.stringify(name); }
function projectLabel(name) {
  if (name === "") return "未分项目";
  return ["全部项目","未分项目"].includes(name) ? "项目「"+name+"」" : name;
}
async function refreshProjects(append=false) {
  const sequence = ++projectSequence;
  const params = new URLSearchParams({limit:"101"});
  if (append) params.set("after", projectPage[projectPage.length-1].project);
  let rows;
  try { rows = await api("/api/projects?"+params); }
  catch (error) {
    if (error instanceof LoginChanged) throw error;
    if (sequence !== projectSequence) return;
    if (error.status === 404 && state.project === null) {
      el("project-filter-label").hidden = el("more-projects").hidden = true;
    } else {
      notice("项目目录未刷新，点击「查找」可重试。"+error.message);
    }
    return;
  }
  if (sequence !== projectSequence) return;
  projectPage = (append ? projectPage : []).concat(rows.slice(0,100));
  const select = el("project-filter");
  const names = new Map(projectPage.map(row => [row.project, row.session_count]));
  if (!names.has("")) names.set("", 0);
  if (state.project !== null && !names.has(state.project)) names.set(state.project, null);
  const option = name => {
    const count = names.get(name);
    return new Option(projectLabel(name)+(count === null ? "" : "（"+count+"）"), projectValue(name));
  };
  select.replaceChildren(new Option("全部项目",""), option(""),
    ...Array.from(names.keys()).filter(name => name !== "").map(option));
  select.value = projectValue(state.project);
  el("project-filter-label").hidden = false;
  el("more-projects").hidden = rows.length <= 100;
}
async function readSessions(query, offset, limit, project=state.project) {
  const params = new URLSearchParams({limit:String(limit), offset:String(offset)});
  if (query) params.set("q", query);
  if (project === null) return api("/api/sessions?" + params);
  params.set("project", project);
  const token = state.token;
  const response = await request("/api/sessions?"+params, "GET");
  if (response.headers.get("X-Qwen-Project-Filter") !== "exact") throw new Error("网关未确认项目筛选。");
  const rows = await response.json();
  if (token !== state.token) throw new LoginChanged();
  return rows;
}
async function list(append=false, query=state.query, project=state.project) {
  const page = await readSessions(query, append ? state.sessions.length : 0, 31, project);
  const rows = page.slice(0,30);
  state.project = project;
  el("project-filter").value = projectValue(project);
  if (!append) titleSearchDirty = false;
  state.query = el("query").value = query;
  state.sessions = append ? state.sessions.concat(rows) : rows;
  renderSessions();
  el("more").hidden = page.length <= 30;
  el("clear-search").hidden = !query && project === null;
  el("no-matches").hidden = (!query && project === null) || state.sessions.length > 0;
}
function measuredTokens(row) {
  return "输入 "+row.prompt_tokens.toLocaleString()+" / 输出 "+row.completion_tokens.toLocaleString()+" token";
}
async function refreshUsage() {
  const sequence = ++usageSequence;
  if (!state.token || !el("usage-panel").open) return;
  const summary = el("usage-summary"), models = el("usage-models");
  summary.textContent = "正在读取用量…";
  models.replaceChildren();
  try {
    const params = new URLSearchParams({days:el("usage-days").value});
    if (el("usage-through").value) params.set("through", el("usage-through").value);
    const report = await api("/api/usage?"+params);
    if (sequence !== usageSequence) return;
    const total = report.totals;
    function describe(row) {
      const coverage = row.reported_requests+"/"+row.requests+" 次有用量回执";
      return coverage+(row.reported_requests ? "\n"+measuredTokens(row) : "");
    }
    const range = report.from_date === report.through_date ? report.from_date : report.from_date+" 至 "+report.through_date;
    summary.textContent = range+" UTC\n"+
      (total.requests ? describe(total) : "这段时间没有已记录的推理。");
    for (const row of report.by_model) {
      const li = document.createElement("li");
      const source = row.source === "workspace" ? "工作区" : "推理 API";
      li.textContent = row.model.toUpperCase()+" · "+source+"\n"+describe(row);
      models.append(li);
    }
  } catch (error) {
    if (sequence === usageSequence && !(error instanceof LoginChanged)) summary.textContent = "读取用量失败。"+error.message;
  }
}
el("usage-panel").ontoggle = refreshUsage;
el("usage-days").onchange = el("usage-through").onchange = refreshUsage;
el("usage-refresh").onclick = refreshUsage;
function markAnswerDetails(label, row) {
  if (row.usage) label.textContent += " · "+measuredTokens(row.usage);
  if (row.finish_reason === "length") label.textContent += " · 达到输出上限，可发消息继续";
  const context = row.history_context;
  if (context && Number.isSafeInteger(context.included_turns) && Number.isSafeInteger(context.total_turns)
      && context.included_turns >= 0 && context.included_turns < context.total_turns) {
    label.textContent += " · 带入历史 "+context.included_turns+"/"+context.total_turns+" 轮";
  }
}
function message(row, parent=el("messages"), query="") {
  const item = document.createElement("div");
  item.className = "message"+(row.role === "user" ? " mine" : "");
  const label = document.createElement("b");
  label.textContent = row.role === "user" ? "你" : "Qwen";
  if (row.origin_tier) label.textContent += " · "+row.origin_tier.toUpperCase();
  markAnswerDetails(label, row);
  item.append(label);
  const fold = text => text.replace(/[A-Z]/g, ch => ch.toLowerCase());
  const start = query ? fold(row.content).indexOf(fold(query)) : -1;
  if (start >= 0) {
    const mark = document.createElement("mark");
    mark.textContent = row.content.slice(start, start+query.length);
    item.append(row.content.slice(0,start), mark, row.content.slice(start+query.length));
  } else {
    item.append(document.createTextNode(row.content));
  }
  parent.append(item);
  return item;
}
function resetMemoryEditor() {
  memoryBase = null;
  el("memory-conflict").hidden = true;
  el("memory-conflict").textContent = "";
  el("memory-save").textContent = "保存记忆";
}
el("key").oninput = resetMemoryEditor;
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
      resetMemoryEditor();
      memoryBase = {project, key:row.key, revision:row.revision};
      el("key").value=row.key; el("value").value=row.value;
    }),button("删除", async () => {
      if (!confirm("删除记忆「"+row.key+"」？")) return;
      try {
        await api("/api/memories?"+new URLSearchParams({project,key:row.key}), "DELETE", undefined,
                  {"X-Memory-Revision":row.revision});
      } catch (error) {
        if (error.status !== 412) throw error;
        notice("记忆已在其他终端更改，列表已刷新。请核对后重新选择删除。");
      }
      await listMemories();
    }));
    return item;
  }));
  return rows;
}
function historyData(id, direction="", cursor=null) {
  const params = new URLSearchParams({limit:"40"});
  if (direction) params.set(direction, cursor);
  return api("/api/sessions/"+id+"/history?"+params);
}
function historyButtons() {
  el("older").hidden = !state.before;
  el("newer").hidden = el("latest").hidden = !state.after;
  el("history-nav").hidden = !state.before && !state.after;
}
function showHistory(page, direction="", cursor=null) {
  const rows = page.messages;
  const history = el("messages");
  const first = history.firstElementChild;
  const top = first && first.getBoundingClientRect().top;
  const fragment = document.createDocumentFragment();
  for (const row of rows) {
    message(row, fragment, direction === "through" && row.id === cursor ? state.query : "");
  }
  const firstAdded = fragment.firstElementChild;
  if (direction === "before") history.prepend(fragment);
  else if (direction === "after") history.append(fragment);
  else history.replaceChildren(fragment);
  if (direction !== "after") state.before = rows.length && page.has_older ? rows[0].id : null;
  if (direction !== "before") {
    if (rows.length) state.lastMessage = rows[rows.length-1].id;
    else if (direction !== "after") state.lastMessage = 0;
    state.after = page.has_newer && rows.length ? state.lastMessage : null;
  }
  historyButtons();
  if (direction === "before" && first) history.scrollTop += first.getBoundingClientRect().top-top;
  else if (direction === "after" || direction === "through") {
    const target = direction === "after" ? firstAdded : history.querySelector("mark");
    if (target) {
      const offset = direction === "through" ? history.clientHeight / 2 : 0;
      history.scrollTop += target.getBoundingClientRect().top-history.getBoundingClientRect().top-offset;
    }
  } else history.scrollTop = history.scrollHeight;
}
async function historyPage(id, direction="", cursor=null) {
  const page = await historyData(id, direction, cursor);
  showHistory(page, direction, cursor);
  return page;
}
function ownsView(id, epoch) {
  return state.epoch === epoch && state.session && state.session.id === id;
}
function followingLatest() {
  const history = el("messages");
  return history.scrollHeight-history.scrollTop-history.clientHeight < 40;
}
async function reflectTitle(id, epoch, title) {
  state.session.title = title;
  el("title").textContent = title || "新会话";
  const listed = state.sessions.find(row => row.id === id);
  if (listed) listed.title = title;
  renderSessions();
  titleSearchDirty = !!state.query;
  await refreshTitleSearch(id, epoch);
}
async function refreshTitleSearch(id, epoch) {
  if (!titleSearchDirty || !state.query) return;
  const query = state.query, title = state.session.title;
  // A title-only hit may have entered or left the current search.
  const count = Math.max(30, state.sessions.length);
  const rows = [];
  while (rows.length <= count) {
    const limit = Math.min(100, count+1-rows.length);
    const page = await readSessions(query, rows.length, limit);
    if (!ownsView(id, epoch) || state.query !== query || state.session.title !== title) return;
    rows.push(...page);
    if (page.length < limit) break;
  }
  titleSearchDirty = false;
  state.sessions = rows.slice(0,count);
  el("more").hidden = rows.length <= count;
  el("no-matches").hidden = state.sessions.length > 0;
  renderSessions();
}
async function followSession(id, epoch, head) {
  if (!head) {
    closeConversation(true);
    state.sessions = state.sessions.filter(row => row.id !== id);
    renderSessions();
    el("no-matches").hidden = (!state.query && state.project === null) || state.sessions.length > 0;
    notice("此会话已删除。");
    await refreshProjects();
    return;
  }
  if (state.session.title !== head.title) {
    await reflectTitle(id, epoch, head.title);
  } else if (titleSearchDirty) {
    await refreshTitleSearch(id, epoch);
  }
  if (!ownsView(id, epoch)) return;
  if (head.latest_id < state.lastMessage) {
    const page = await historyData(id);
    if (ownsView(id, epoch)) showHistory(page);
    return;
  }
  const provisional = el("messages").querySelector("[data-provisional]");
  if (state.after || (head.latest_id === state.lastMessage && !provisional)) return;
  if (!provisional && !followingLatest()) {
    state.after = state.lastMessage;
    historyButtons();
    return;
  }
  await syncMessages(id, epoch);
}
async function syncMessages(id, epoch) {
  const after = state.lastMessage;
  const page = await api("/api/sessions/"+id+"?after="+after+"&limit=40");
  if (!ownsView(id, epoch) || state.lastMessage !== after) return;
  const tail = page.has_more ? await historyData(id) : null;
  if (!ownsView(id, epoch) || state.lastMessage !== after) return;
  const history = el("messages");
  const provisional = history.querySelectorAll("[data-provisional]");
  const follow = followingLatest();
  if (!provisional.length && !follow) {
    state.after = after;
    historyButtons();
    return;
  }
  if (tail) {
    showHistory(tail);
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const row of page.messages) message(row, fragment);
  provisional.forEach(node => node.remove());
  history.append(fragment);
  if (page.messages.length) state.lastMessage = page.messages[page.messages.length-1].id;
  if (follow) history.scrollTop = history.scrollHeight;
}
async function openSession(id, match=null, preserveDraft=false) {
  const switching = state.session && state.session.id !== id;
  const detail = await historyPage(id, match ? "through" : "", match);
  state.session=detail;
  el("title").textContent=detail.title || "新会话";
  el("context").textContent=[detail.tier.toUpperCase(),detail.project].filter(Boolean).join(" · ");
  if (switching && !preserveDraft) el("compose").reset();
  if (switching) { resetFork(); resetRename(); resetDelete(); }
  el("send").hidden=false; el("pending").textContent="";
  el("scope").replaceChildren(new Option("个人",""));
  if (detail.project) el("scope").add(new Option(detail.project,detail.project));
  el("key").value=el("value").value="";
  resetMemoryEditor();
  resetExport();
  el("open-rename").hidden=el("open-fork").hidden=el("export-menu").hidden=el("compose").hidden=el("remove").hidden=false;
  if (window.matchMedia("(max-width:550px)").matches && el("title").getBoundingClientRect().top >= innerHeight) {
    el("title").scrollIntoView({block:"start"});
  }
  renderSessions();
  await listMemories();
}
function updateCreateButton() {
  const button = el("create").querySelector("button");
  button.disabled = !el("model").options.length;
  button.textContent = button.disabled ? "尚未分配模型" : "新建会话";
}
function showModelDetails() {
  if (!modelCatalogue) return;
  const row = modelCatalogue.data.find(model => model.id === el("model").value);
  if (!row) { el("model-info").textContent = "尚未分配模型"; return; }
  const weights = {ready:"权重已备齐", incomplete:"权重校验未通过", unknown:"权重状态未知"};
  const cards = {enough:"冷启动空闲卡足够", insufficient:"冷启动空闲卡不足", unknown:"冷启动空闲卡待确认"};
  const runtime = {warm:"网关已加载", loading:"网关正在加载", standby:"此模型待机"};
  const observed = new Date(modelCatalogue.sampled_at).toLocaleString("zh-CN", {hour12:false});
  el("model-info").textContent = [
    row.checkpoint,
    row.format+" · 上下文 "+(row.context_tokens || "未知"),
    weights[row.weights]+" · "+runtime[row.runtime],
    "同组 "+row.required_gpus+" 卡 · "+cards[row.gpu_capacity],
    "观测于 "+observed
  ].join("\n");
}
async function refreshModels() {
  const panel = el("model-details"), token = state.token;
  if (!token || !panel.open || panel.hasAttribute("aria-busy")) return;
  panel.setAttribute("aria-busy", "true");
  el("model-info").textContent = "正在检查本地权重和空闲卡…";
  try {
    const catalogue = await api("/api/models");
    if (state.token !== token) return;
    modelCatalogue = catalogue;
    const select = el("model"), selected = select.value;
    select.replaceChildren(...catalogue.data.map(row => new Option(row.id.toUpperCase(), row.id)));
    if (catalogue.data.some(row => row.id === selected)) select.value = selected;
    syncImportModels();
    if (!state.busy) updateCreateButton();
    showModelDetails();
  } catch (error) {
    if (state.token === token) {
      modelCatalogue = null;
      el("model-info").textContent = "读取模型状态失败，可重新刷新。"+error.message;
    }
  } finally {
    if (state.token === token) panel.removeAttribute("aria-busy");
  }
}
el("model-details").ontoggle = refreshModels;
el("model-refresh").onclick = refreshModels;
el("model").onchange = showModelDetails;
form("access",async () => {
  state.token=el("token").value.trim();
  await refreshStatus();
  const models=await api("/v1/models");
  el("model").replaceChildren(...models.data.map(m => new Option(m.id.toUpperCase(),m.id)));
  syncImportModels();
  await refreshProjects();
  await list();
  await listMemories();
  el("token").value="";
  el("login-reason").textContent=""; el("login-reason").hidden=true;
  el("login").hidden=true;
  el("workspace").hidden=el("logout").hidden=false;
  pollStatus(5000);
});
el("logout").onclick=() => logout();
function syncImportModels() {
  const select = el("import-model"), selected = select.value;
  select.replaceChildren(new Option("沿用文件中的模型",""),
    ...Array.from(el("model").options, option => new Option(option.text, option.value)));
  if (Array.from(select.options).some(option => option.value === selected)) select.value = selected;
}
function resetImport() {
  importAttempt = null;
  el("import-session").reset();
  el("import-menu").open = false;
  el("import-status").textContent = "";
  el("import-status").hidden = true;
}
form("import-session", async () => {
  const file = el("import-file").files[0], model = el("import-model").value;
  if (!file) return;
  if (!importAttempt || importAttempt.file !== file || importAttempt.model !== model) {
    importAttempt = {file, model, key:crypto.randomUUID()};
  }
  const status = el("import-status");
  status.hidden = false;
  status.textContent = "正在导入 "+file.name+"…";
  try {
    const path = "/api/sessions/import"+(model ? "?model="+encodeURIComponent(model) : "");
    const restored = await api(path, "POST", file, {"Idempotency-Key":importAttempt.key});
    if (!restored || typeof restored.id !== "string" || !restored.id) throw new Error("网关未确认导入，可重试此文件。");
    await refreshProjects();
    await list(false, "");
    await openSession(restored.id, null, true);
    resetImport();
    notice("已打开导入的会话。");
  } catch (error) {
    if (error instanceof LoginChanged) return;
    status.textContent = error.message;
  }
});
form("create",async () => {
  const s=await api("/api/sessions","POST",{model:el("model").value,project:el("project").value.trim()});
  await refreshProjects();
  await list(false, ""); await openSession(s.id);
});
el("project-filter").onchange = () => action(async () => {
  const value = el("project-filter").value;
  try { await list(false, el("query").value.trim(), value === "" ? null : JSON.parse(value)); }
  finally { el("project-filter").value = projectValue(state.project); }
});
el("more-projects").onclick = () => action(() => refreshProjects(true));
form("search", async () => {
  await list(false, el("query").value.trim());
  await refreshProjects();
});
el("clear-search").onclick = () => action(() => list(false, "", null));
el("older").onclick=() => action(() => historyPage(state.session.id,"before",state.before));
el("newer").onclick=() => action(() => historyPage(state.session.id,"after",state.after));
el("latest").onclick=() => action(() => historyPage(state.session.id));
el("more").onclick=() => action(() => list(true));
el("scope").onchange=() => action(async () => {
  resetMemoryEditor();
  el("key").value=el("value").value=""; await listMemories();
});
form("save",async () => {
  const key = el("key").value.trim(), project = el("scope").value;
  const revision = memoryBase && memoryBase.project === project && memoryBase.key === key ? memoryBase.revision : "absent";
  try {
    await api("/api/memories", "PUT", {key, value:el("value").value, project}, {"X-Memory-Revision":revision});
  } catch (error) {
    if (error.status !== 412) throw error;
    const rows = await listMemories();
    const current = rows.find(row => row.key === key);
    memoryBase = {project, key, revision:current ? current.revision : "absent"};
    el("memory-conflict").textContent = current ? "已保留草稿。服务器当前保存的内容为「"+current.value+"」。"
                                              : "这条记忆已被删除。草稿已保留，可以重新创建。";
    el("memory-conflict").hidden = false;
    el("memory-save").textContent = current ? "核对后保存草稿" : "重新创建记忆";
    return;
  }
  resetMemoryEditor();
  el("key").value=el("value").value=""; await listMemories();
});
function closeConversation(preserveDraft) {
  state.session=null; state.retry=null; state.lastMessage=0;
  resetRename(); resetFork(); resetExport(); resetDelete();
  el("open-rename").hidden=el("open-fork").hidden=el("export-menu").hidden=true;
  el("messages").replaceChildren();
  el("title").textContent="选择或新建会话"; el("context").textContent="";
  el("history-nav").hidden=el("remove").hidden=el("send").hidden=true;
  if (!preserveDraft) el("compose").reset();
  el("compose").hidden=!el("prompt").value;
  el("pending").textContent=el("compose").hidden ? "" : "原会话已删除，可在新会话继续这份草稿。";
  state.before=state.after=null;
}
function resetRename() {
  el("rename-dialog").close();
  renameBase = null;
  el("rename-title").value = "";
  el("rename-error").textContent = "";
  el("rename-error").hidden = true;
  el("rename-save").textContent = "保存标题";
}
el("open-rename").onclick = () => {
  if (!state.session || state.busy) return;
  resetRename();
  renameBase = state.session.title;
  el("rename-title").value = renameBase;
  el("rename-dialog").showModal();
  el("rename-title").select();
};
el("rename-cancel").onclick = resetRename;
el("rename-dialog").oncancel = event => {
  event.preventDefault();
  if (!state.busy) resetRename();
};
form("rename", async () => {
  const id = state.session.id, epoch = state.epoch, title = el("rename-title").value.trim();
  const errorBox = el("rename-error");
  if (!title || Array.from(title).length > 100 || /[\p{Cc}\p{Zl}\p{Zp}]/u.test(title)) {
    errorBox.textContent = "请输入 1 到 100 个字符的单行标题。";
    errorBox.hidden = false;
    return;
  }
  let result;
  try {
    result = await api("/api/sessions/"+id, "PATCH", {title, expected_title:renameBase});
  } catch (error) {
    if (!ownsView(id, epoch)) return;
    if (error.status === 404) { await followSession(id, epoch, null); return; }
    if (error.status === 412 && typeof error.currentTitle === "string") {
      renameBase = error.currentTitle;
      errorBox.textContent = "另一终端已改名为「"+(renameBase || "新会话")+"」。请核对后再保存你的标题。";
      el("rename-save").textContent = "核对后保存";
    } else {
      errorBox.textContent = error.message;
    }
    errorBox.hidden = false;
    return;
  }
  if (!ownsView(id, epoch)) return;
  resetRename();
  try { await reflectTitle(id, epoch, result.title); }
  finally {
    setTimeout(() => { if (ownsView(id, epoch) && !el("rename-dialog").open) el("open-rename").focus(); }, 0);
  }
});
function resetFork() {
  forkAttempt = null;
  el("fork-dialog").close();
  el("fork-model").replaceChildren();
  el("fork-error").hidden = true;
}
async function showForkDialog() {
  const source = state.session.id, epoch = state.epoch;
  const trigger = el("open-fork");
  trigger.textContent = "正在读取模型…";
  let models;
  try {
    models = (await api("/api/models")).data;
  } finally {
    trigger.textContent = "分支续聊";
  }
  if (!ownsView(source, epoch)) return;
  if (!models.length) { notice("当前账号尚未分配可用于续聊的模型。"); return; }
  const select = el("fork-model");
  select.replaceChildren(...models.map(row => new Option(row.id.toUpperCase()+" · "+row.checkpoint, row.id)));
  const previous = forkAttempt && forkAttempt.source === source && models.find(row => row.id === forkAttempt.model);
  const preferred = previous || models.find(row => row.id !== state.session.tier) || models[0];
  select.value = preferred.id;
  el("fork-error").hidden = true;
  el("fork-dialog").showModal();
}
el("open-fork").onclick = async () => {
  await action(showForkDialog);
  if (el("fork-dialog").open) el("fork-model").focus();
};
el("fork-cancel").onclick = () => el("fork-dialog").close();
el("fork-dialog").oncancel = event => { if (state.busy) event.preventDefault(); };
form("fork", async () => {
  const source = state.session.id, epoch = state.epoch, model = el("fork-model").value;
  if (!forkAttempt || forkAttempt.source !== source || forkAttempt.model !== model) {
    forkAttempt = {source, model, key:crypto.randomUUID()};
  }
  try {
    const branch = await api("/api/sessions/"+source+"/fork", "POST", {model}, {"Idempotency-Key":forkAttempt.key});
    if (!ownsView(source, epoch)) return;
    await refreshProjects();
    await list(false, "");
    if (!ownsView(source, epoch)) return;
    await openSession(branch.id, null, true);
    setTimeout(() => { if (state.session?.id === branch.id) el("prompt").focus(); }, 0);
  } catch (error) {
    if (!el("fork-dialog").open) throw error;
    if (error.status === 410) forkAttempt = null;
    el("fork-error").textContent = error.status === 410 ? error.message+"。再次创建会生成一个新分支。" : error.message;
    el("fork-error").hidden = false;
  }
});
async function saveDownload(response, filename, signal) {
  const file = await response.blob();
  if (signal.aborted) return;
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  try {
    document.body.append(link);
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
let memoryImport = null;
function resetMemoryImport() {
  memoryImport = null;
  el("memory-apply").hidden = true;
  el("memory-review").hidden = true;
  el("memory-review").textContent = "";
}
el("memory-file").onchange = resetMemoryImport;
function showMemoryReview(text) {
  el("memory-review").hidden = false;
  el("memory-review").textContent = text;
}
function reviewText(result) {
  const lines = ["将新增 "+result.missing+" 条，内容相同 "+result.same+" 条，保留已有冲突值 "+result.conflicts+" 条。"];
  const scope = project => project ? "项目 "+JSON.stringify(project) : "个人";
  for (const item of result.conflict_items) lines.push("冲突 · "+scope(item.project)+" · "+JSON.stringify(item.key));
  if (result.conflicts > result.conflict_items.length) lines.push("仅列出前 "+result.conflict_items.length+" 个冲突。");
  if (result.over_limit_scopes) {
    lines.push("有 "+result.over_limit_scopes+" 个范围超过每范围 "+result.scope_limit+" 条的额度。");
    for (const item of result.over_limit_items) {
      lines.push(scope(item.project)+" · 已有 "+item.existing+" 条，待新增 "+item.missing+" 条");
    }
  }
  return lines.join("\n");
}
function memoryImportError(error) {
  return [404,405].includes(error.status) ? "当前网关不支持记忆文件恢复，请升级网关。" : error.message;
}
form("memory-import", async () => {
  const file = el("memory-file").files[0];
  if (!file) return;
  resetMemoryImport();
  showMemoryReview("正在预览 "+file.name+"…");
  try {
    const result = await api("/api/memories/import", "POST", file);
    if (!result || !/^[0-9a-f]{64}$/.test(result.revision) || typeof result.can_apply !== "boolean") {
      throw new Error("网关没有返回可用的记忆预览。");
    }
    showMemoryReview(reviewText(result));
    if (result.can_apply && result.missing) {
      memoryImport = {file, revision:result.revision, key:crypto.randomUUID()};
      el("memory-apply").hidden = false;
    }
  } catch (error) {
    if (!(error instanceof LoginChanged)) showMemoryReview(memoryImportError(error));
  }
});
el("memory-apply").onclick = () => action(async () => {
  const attempt = memoryImport;
  if (!attempt || attempt.file !== el("memory-file").files[0]) return;
  try {
    const query = new URLSearchParams({mode:"apply",revision:attempt.revision});
    const result = await api("/api/memories/import?"+query, "POST", attempt.file, {"Idempotency-Key":attempt.key});
    if (result.revision !== attempt.revision || !Number.isInteger(result.added)) throw new Error("网关未确认恢复结果。");
    resetMemoryImport();
    const summary = "已新增 "+result.added+" 条，内容相同 "+result.same+" 条，保留已有冲突值 "+result.conflicts+" 条。";
    showMemoryReview(summary);
    try {
      await listMemories();
    } catch (refreshError) {
      if (!(refreshError instanceof LoginChanged)) showMemoryReview(summary+" 记忆列表暂时无法刷新。");
    }
  } catch (error) {
    if (error instanceof LoginChanged) return;
    if ([409,412,422].includes(error.status)) resetMemoryImport();
    showMemoryReview(memoryImportError(error) + (memoryImport ? " 可再次确认以取回同一次操作结果。" : ""));
  }
});
let memoryExportController = null;
function resetMemoryExport() {
  memoryExportController?.abort();
  memoryExportController = null;
  el("export-memories").removeAttribute("aria-busy");
  el("export-memories").textContent = "导出全部记忆 (.json)";
}
el("export-memories").onclick = async () => {
  if (!state.token || memoryExportController) return;
  const controller = new AbortController();
  memoryExportController = controller;
  const button = el("export-memories");
  button.setAttribute("aria-busy", "true");
  button.textContent = "正在导出记忆…";
  try {
    const response = await request("/api/memories/export", "GET", undefined, controller.signal);
    if (response.headers.get("Content-Type")?.split(";")[0].trim() !== "application/json") {
      throw new Error("网关未返回记忆 JSON 文件");
    }
    await saveDownload(response, "qwen-memories.json", controller.signal);
  } catch (error) {
    if (!controller.signal.aborted && !(error instanceof LoginChanged)) {
      notice(error.status === 404 ? "当前网关不支持完整记忆导出，请升级网关" : error.message);
    }
  } finally {
    if (memoryExportController === controller) {
      memoryExportController = null;
      button.removeAttribute("aria-busy");
      button.textContent = "导出全部记忆 (.json)";
    }
  }
};
let exportController = null;
function resetExport() {
  if (exportController) exportController.abort();
  exportController = null;
  el("export-menu").open = false;
  el("export-menu").querySelector("summary").textContent = "导出会话";
}
async function downloadSession(format) {
  if (!state.session || exportController) return;
  const id = state.session.id, controller = new AbortController();
  exportController = controller;
  const menu = el("export-menu");
  menu.open = false;
  menu.querySelector("summary").textContent = "正在导出…";
  try {
    const response = await request("/api/sessions/"+encodeURIComponent(id)+"/export?format="+format,
                                   "GET", undefined, controller.signal);
    const safeId = id.replace(/[^a-zA-Z0-9_-]/g, "_").slice(0,64);
    await saveDownload(response, "qwen-"+safeId+"."+format, controller.signal);
  } catch (error) {
    if (!controller.signal.aborted) notice(error.message);
  } finally {
    if (exportController === controller) {
      exportController = null;
      menu.querySelector("summary").textContent = "导出会话";
    }
  }
}
for (const format of ["txt","json"]) {
  el("export-"+format).onclick = () => downloadSession(format);
}
function resetDelete() {
  deleteReview = null;
  el("delete-dialog").close();
  el("delete-summary").textContent = el("delete-error").textContent = "";
  el("delete-error").hidden = el("delete-change").hidden = true;
}
el("remove").onclick = () => {
  if (!state.session || state.busy) return;
  resetDelete();
  const {id, title} = state.session;
  deleteReview = {id, title, latest_id:state.lastMessage};
  const last = el("messages").lastElementChild;
  let preview = "当前页面尚无消息。";
  if (last) {
    const content = last.textContent.slice(last.firstChild.textContent.length);
    const excerpt = content.match(/^.{0,120}/su)[0];
    preview = "页面最后一条消息："+excerpt+(excerpt.length < content.length ? "…" : "");
  }
  el("delete-summary").textContent = "将删除「"+(title || "未命名会话")+"」和全部已保存的问答。此操作无法撤销。\n\n"+preview;
  el("delete-dialog").showModal();
  el("delete-cancel").focus();
};
el("delete-cancel").onclick = resetDelete;
el("delete-dialog").oncancel = event => {
  event.preventDefault();
  if (!state.busy) resetDelete();
};
form("delete-session", async () => {
  if (!deleteReview) return;
  const {id, title, latest_id} = deleteReview, epoch = state.epoch;
  try {
    const response = await request("/api/sessions/"+id+"/delete","POST",{title, latest_id});
    if (response.status !== 204) throw new Error("网关未确认删除，请重新查看会话。");
  } catch (error) {
    if (!ownsView(id, epoch)) return;
    if (error.code === "session_not_found") { await followSession(id, epoch, null); return; }
    if (error.code === "session_changed") {
      resetDelete();
      let page;
      try { page = await historyData(id); }
      catch (refreshError) {
        if (refreshError.status === 404 && ownsView(id, epoch)) { await followSession(id, epoch, null); return; }
        throw refreshError;
      }
      if (!ownsView(id, epoch)) return;
      showHistory(page);
      el("delete-change").hidden = false;
      el("delete-change").focus();
      await reflectTitle(id, epoch, page.title);
      return;
    }
    el("delete-error").textContent = error.status === 404 || error.status === 405
      ? "当前网关未提供核对删除接口，请更新网关后重试。" : error.message;
    el("delete-error").hidden = false;
    return;
  }
  if (!ownsView(id, epoch)) return;
  closeConversation(true);
  resetMemoryEditor();
  el("scope").replaceChildren(new Option("个人",""));
  el("key").value=el("value").value="";
  await refreshProjects();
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
  const maxTokens=el("max-tokens").valueAsNumber;
  if (!content || !state.session) return;
  const id=state.session.id;
  if (state.after) await historyPage(id);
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
    if (!state.retry || state.retry.id!==id || state.retry.content!==content || state.retry.maxTokens!==maxTokens) {
      state.retry={id,content,maxTokens,key:crypto.randomUUID()};
    } else {
      notice("");
    }
    const response = await request("/api/sessions/"+id+"/turns","POST",{content,max_tokens:maxTokens},state.abort.signal,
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
    void refreshUsage();
    question.dataset.provisional = preview.dataset.provisional = "";
    markAnswerDetails(preview.firstChild, answer);
    preview.removeAttribute("aria-busy");
    el("compose").reset();
    state.retry=null;
    if (!answer.history_context && answer.omitted_history_turns) notice("本次回答少带入了 "+answer.omitted_history_turns+" 轮较早对话，历史记录已保留。");
    await syncMessages(id, state.epoch);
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
