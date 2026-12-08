/* claude-chat 前端 — chat：對話頁：進出房間、歷史訊息、旁觀桌面、送訊息與事件流、附件、輸入框、語音
   拆自 app.js；瀏覽器拿到的 /static/app.js 是伺服器把 static/js/ 依序接起來的（順序見 api.py 的 JS_PARTS）。 */
"use strict";

/* ---------- 進出聊天室 ---------- */
/* 上下文用量條 */
function setCtx(c) {
  const bar = $("#ctx-bar");
  chatScreen.style.setProperty("--ctx", (c && c.tokens ? Math.min(100, c.pct) : 0) + "%");   // 收起時把手上的那條用量
  if (!c || !c.tokens) { bar.classList.add("hidden"); return; }
  bar.classList.remove("hidden");
  const fill = $("#ctx-fill");
  fill.style.width = Math.min(100, c.pct) + "%";
  fill.className = c.pct >= 85 ? "hot" : c.pct >= 70 ? "warn" : "";
  $("#ctx-label").textContent = "上下文 " + fmtTok(c.tokens) + " / " + fmtTok(c.window) + " · " + c.pct + "%";
}

/* 上下文膠囊與背景任務小標可以收起來，只留一條細把手；記在這台裝置上，每間聊天室共用 */
function setInfoMin(min) {
  const t = $("#info-toggle");
  chatScreen.classList.toggle("info-min", min);
  t.setAttribute("aria-expanded", String(!min));
  t.setAttribute("aria-label", (min ? "展開" : "收起") + "上下文與背景任務");
}
setInfoMin(localStorage.getItem("cc-info-min") === "1");
$("#info-toggle").onclick = () => {
  const atBottom = stickBottom;
  const min = !chatScreen.classList.contains("info-min");
  localStorage.setItem("cc-info-min", min ? "1" : "0");
  setInfoMin(min);
  if (atBottom) scrollBottom(true);   // 展開讓訊息區上方內距變大（不觸發 scroll），原本停在最底的要跟著補回去
};

/* ---------- 旁觀桌面正在跑的對話（尾讀 jsonl） ---------- */
let watchTimer = null;
let watchOffset = 0;
let watchBusy = false;
let watchTick = null;   // 目前這輪旁觀的 tick：回前景時只跑一次它，不整份重載歷史

function applyTailItems(items) {
  for (const it of items) {
    if (it.kind === "ctx") { setCtx(it); continue; }
    if (it.kind === "tool_ok") {
      const chip = toolChips[it.tool_use_id];
      if (chip) {
        const st = chip.querySelector(".t-state");
        if (st) { st.className = "t-state " + (it.ok ? "ok" : "bad"); st.textContent = it.ok ? "✓" : "✕"; }
      }
      continue;
    }
    hideTyping();
    it.ts = it.ts || Date.now();
    msgsEl.appendChild(renderItem(it));
    scrollBottom();
  }
}

function stopWatch() {
  if (watchTimer) { clearInterval(watchTimer); watchTimer = null; watchTick = null; }
  if (watchBusy) { watchBusy = false; hideTyping(); if (current) setSub(""); }
}

function showPendingPerms(d) {
  for (const p of d.pending || []) {
    if (!msgsEl.querySelector('.perm-card[data-perm-id="' + p.perm_id + '"]')) { hideTyping(); renderPermCard(p); scrollBottom(); }
  }
  for (const p of d.answered || []) lockPermCard(p.perm_id, permNote(p.answer, p.by, p.tool));
}

function startWatch() {
  stopWatch();
  if (!current || !current.sid || !current.slug || activeRun) return;
  if ((current.engine || "claude") !== "claude") return;
  const sid = current.sid;
  let timer = null;
  let inFlight = false;   // 上一次還沒回來就跳過：慢網路下每 2.5 秒疊一個，回來時同一段訊息會畫兩次
  // 這輪旁觀已經被換掉（換房、關房、重新開始旁觀）就別再動畫面
  const stale = () => watchTimer !== timer || !current || current.sid !== sid || activeRun;
  const tick = async () => {
    if (inFlight || stale() || document.hidden) return;
    inFlight = true;
    try {
      let d;
      try {
        d = await api("/api/tail/" + current.slug + "/" + sid + "?offset=" + watchOffset);
      } catch (e) { return; }
      if (stale()) return;
      showPendingPerms(d);   // 要交給事件流之前先放：事件流從 n_events 接起，中間送出的卡不會重播
      if (d.running) {
        // 手機這邊起的工作（例如背景重連）→ 交給事件流
        const st = await api("/api/status").catch(() => null);
        if (stale()) return;
        const info = st && st.running[sid];
        if (info) { attachRun(info.run_id, info.n_events, true, info.peer); return; }
      }
      watchOffset = d.offset;
      if (d.items && d.items.length) applyTailItems(d.items);
      if (d.busy !== watchBusy) {
        watchBusy = d.busy;
        if (d.busy) { setSub("桌面工作中…"); showTyping(); scrollBottom(); }
        else { hideTyping(); setSub(""); }
      } else if (d.busy && d.items && d.items.length) {
        showTyping(); scrollBottom();
      }
    } finally { inFlight = false; }
  };
  timer = watchTimer = setInterval(tick, 2500);
  watchTick = tick;
  tick();
}

/* 草稿按房間分開放：輸入框與附件全部房間共用一個，不分開的話 A 房打到一半的字、選好的圖會跟著切到 B 房 */
const drafts = {};
const draftKey = (r) => r.sid || "new:" + (r.project || "");
function stashDraft() {
  stopRec(true);
  if (!current) return;
  const k = draftKey(current);
  if (inputEl.value.trim() || attachments.length) drafts[k] = { text: inputEl.value, attachments };
  else delete drafts[k];
  inputEl.value = "";
  attachments = [];
  renderAttachStrip();
  autoGrow();
}
function restoreDraft() {
  const d = drafts[draftKey(current)];
  if (!d) return;
  delete drafts[draftKey(current)];
  inputEl.value = d.text;
  attachments = d.attachments;
  renderAttachStrip();
  autoGrow();
}

function openRoom(room, fromPop) {
  stashDraft();
  current = Object.assign({}, room);
  restoreDraft();
  toolChips = {};
  $("#chat-title").textContent = room.title || "新聊天室";
  setSub("");
  setCtx(null);
  updateRoomBtn();
  // 模型/力度按鈕只對 Claude Code 有意義
  $("#btn-room").classList.toggle("hidden", (room.engine || "claude") !== "claude");
  $("#btn-chat-desktop").classList.toggle("hidden", !canOpenDesktop(room));
  msgsEl.innerHTML = "";
  chatScreen.classList.remove("hidden-right");
  if (!fromPop) history.pushState({ chat: 1 }, "");
  stickBottom = true;
  startBgPoll();
  if (room.sid) {
    msgsEl.innerHTML = '<div class="sys-note loading">載入中…</div>';
    const opened = current;
    loadHistory().then((data) => {
      if (!data) return;   // 讀的時候已經換房，新房自己會接
      // 若這個房間有背景工作進行中 → 接上事件流；否則旁觀桌面那邊的進度
      // （run 資訊由 history 一起帶回，省掉一趟 /api/status——手機常在慢連線上）
      const info = data.run;
      // 先把已經在等的卡片放上來：接即時連線是從 n_events 之後開始，早先送出的卡不會再來一次
      showPendingPerms(data);
      // 上一輪在伺服器重啟時中斷：紀錄只到那裡，結果不明——說一聲，不然看起來像它自己停了
      const lr = data.last_run;
      if (lr && lr.status === "unknown" && !info) {
        const t = lr.ended ? new Date(lr.ended * 1000).toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit" }) : "";
        sysNote("伺服器在上一輪進行中重啟" + (t ? "（" + t + "）" : "") + "，之後的過程沒有紀錄，結果不明", true);
      }
      if (info) attachRun(info.run_id, info.n_events, true, info.peer);
      else startWatch();
    }).catch((e) => {
      if (current !== opened) return;
      const ld = msgsEl.querySelector(".sys-note.loading");
      if (ld) ld.remove();
      sysNote("讀不到紀錄：" + e.message, true);
      startWatch();
    });
  } else {
    msgsEl.innerHTML = '<div class="sys-note">新聊天室（' + esc(room.project_name) + '）— 送出第一句就開始</div>';
  }
}

function closeRoom() {
  hideViewers();
  stopBgPoll();
  chatScreen.classList.add("hidden-right");
  stopWatch();
  detachRun(false);
  stashDraft();
  current = null;
  loadRooms(true);
}

window.addEventListener("popstate", () => {
  // 看圖／看檔開著時，任何返回（左上鍵、系統邊緣手勢、安卓返回鍵）先關它，不要把底下的房間關掉
  if (viewerOpen()) { hideViewers(); return; }
  if (current) closeRoom();
});
function goBack() {
  if (history.state && history.state.chat) history.back();
  else closeRoom();
}
$("#btn-back").onclick = goBack;

const ENGINE_ICON = { claude: "✳", codex: "◆", grok: "𝕏", gemini: "✦", openai: "◎", deepseek: "◇", openrouter: "⇄" };
const ENGINE_NAME = { claude: "Claude Code", codex: "Codex", grok: "Grok", gemini: "Gemini", openai: "ChatGPT", deepseek: "DeepSeek", openrouter: "OpenRouter" };

function setSub(state) {
  const parts = [];
  if (current && current.engine && current.engine !== "claude") {
    parts.push(esc(ENGINE_NAME[current.engine] || current.engine));
  }
  if (current && current.project_name) parts.push(esc(current.project_name));
  const el = $("#chat-sub");
  el.innerHTML = parts.join(" · ") + (state ? ' · <span class="working">' + state + "</span>" : "");
}

/* ---------- 歷史訊息 ---------- */
/* 回 null＝讀的時候已經換房（慢網路下快速換房，B 房顯示 A 房對話），呼叫端就此打住 */
async function loadHistory(before) {
  if (!current || !current.sid) return null;
  const room = current;
  const url = "/api/history/" + current.slug + "/" + current.sid +
    (before != null ? "?before=" + before : "");
  const data = await api(url);
  if (current !== room) return null;
  if (before == null && data.context) setCtx(data.context);
  if (before == null && typeof data.size === "number") watchOffset = data.size;
  const frag = document.createDocumentFragment();
  if (data.more) {
    const btn = document.createElement("div");
    btn.className = "load-more";
    btn.textContent = "載入更早的訊息";
    btn.onclick = () => { btn.remove(); loadHistory(data.oldest).catch(() => { if (current === room) msgsEl.prepend(btn); }); };
    frag.appendChild(btn);
  }
  for (const it of data.items) frag.appendChild(renderItem(it));
  if (before != null) {
    const oldH = msgsEl.scrollHeight;
    msgsEl.prepend(frag);
    msgsEl.scrollTop += msgsEl.scrollHeight - oldH;
  } else {
    msgsEl.innerHTML = "";
    msgsEl.appendChild(frag);
    scrollBottom(true);
  }
  return data;
}

function renderItem(it) {
  if (it.kind === "info") {
    const el = document.createElement("div");
    el.className = "info-chip";
    el.innerHTML = icon("doc") + " " + esc(it.label || "摘要") +
      '（點開看）<div class="full">' + esc(it.text) + "</div>";
    el.onclick = () => el.classList.toggle("expand");
    return el;
  }
  if (it.kind === "tool") {
    const el = document.createElement("div");
    el.className = "tool-chip";
    const state = it.ok === true ? '<span class="t-state ok">✓</span>'
      : it.ok === false ? '<span class="t-state bad">✕</span>'
      : '<span class="t-state"><span class="spin"></span></span>';
    el.innerHTML = '<span class="t-name">' + icon("wrench") + " " + esc(it.tool) + "</span>" +
      (it.detail ? '<span class="t-detail">' + esc(it.detail) + "</span>" : "") + state;
    el.onclick = () => el.classList.toggle("expand");
    if (it.tool_use_id) toolChips[it.tool_use_id] = el;
    return el;
  }
  const el = document.createElement("div");
  el.className = "msg " + (it.role === "user" ? "user" : "ai");
  const body = it.role === "user"
    ? '<div class="bubble">' + linkifyFiles(esc(it.text).replace(/\n/g, "<br>")) + "</div>"
    : '<div class="bubble">' + linkifyFiles(md(it.text)) + "</div>";
  el.innerHTML = body + (it.ts ? '<div class="msg-time">' + fmtTime(it.ts) + "</div>" : "");
  const handoff = it.role === "user" ? null : RELAY_PATH_RE.exec(it.text || "");
  if (handoff) {
    const btn = document.createElement("button");
    btn.className = "hc-cta relay-go";
    btn.textContent = "在新對話接手 ›";
    btn.onclick = () => { btn.disabled = true; relayResume(handoff[1]); };
    el.appendChild(btn);
  }
  const quota = it.role === "user" ? null : quotaButton(it.text);
  if (quota) el.appendChild(quota);
  return el;
}

/* ---------- Claude 額度用完 → 改用 Codex 接手 ----------
   錯誤長這樣："You've hit your monthly spend limit · … · your session limit resets 12am (Asia/Taipei)"。
   原本的 Claude 對話動不了（連交接檔都寫不了），所以由手機抓最後幾則訊息，開 Codex 新對話接手。 */
const QUOTA_RE = /hit your [\w ]*limit|usage limit reached/i;
const quotaReset = (t) => { const m = /resets\s+([^·\n|]+)/i.exec(t || ""); return m ? m[1].trim() : ""; };
const CODEX_TAKEOVER = (title, reset, file, msgs) => "【Claude 額度用完・改由 Codex 接手】同一個專案裡的 Claude Code 對話「" + title +
  "」因為額度用完停住了" + (reset ? "（" + reset + " 恢復）" : "") + "。下面是那個對話最後幾則訊息" +
  (file ? "；完整紀錄在 " + file + "（JSONL，很大，需要時從尾巴讀）" : "") + "。\n" +
  "先讀懂做到哪裡，用磁碟與 git 確認現況，再接著把本人最後交代的事做完。做法要跟先前的決定一致；拿不準或要做不可逆的事，先停下來問。\n\n" +
  "--- 最後幾則訊息 ---\n" + msgs;

function quotaButton(text) {
  if (!QUOTA_RE.test(text || "") || !current || (current.engine || "claude") !== "claude") return null;
  const reset = quotaReset(text);
  const wrap = document.createElement("div");
  wrap.className = "quota-go";
  wrap.innerHTML = '<div class="quota-note">Claude 額度用完了' + (reset ? "，" + esc(reset) + " 恢復" : "") + "</div>";
  const btn = document.createElement("button");
  btn.className = "hc-cta quota-cta";
  btn.textContent = "改用 Codex 接著做 ›";
  btn.onclick = () => { btn.disabled = true; codexTakeover(reset).finally(() => { btn.disabled = false; }); };
  wrap.appendChild(btn);
  return wrap;
}

async function codexTakeover(reset) {
  const from = current;
  if (!from || !from.sid || !from.slug) return;
  let data;
  try { data = await api("/api/history/" + from.slug + "/" + from.sid + "?limit=60"); }
  catch (e) { if (current === from) sysNote("讀不到這個對話的紀錄：" + e.message, true); return; }
  if (current !== from) return;   // 等紀錄時已經換房：別把別的房間換成 Codex
  // 從最新往回收文字訊息，總長 12000 字內；工具呼叫與額度錯誤本身不帶
  const picked = [];
  let budget = 12000;
  for (const it of data.items.slice().reverse()) {
    if (it.kind !== "text" || !it.text || QUOTA_RE.test(it.text)) continue;
    const t = it.text.length > 1500 ? it.text.slice(0, 1500) + "…（截斷）" : it.text;
    const s = "[" + (it.role === "user" ? "本人" : "Claude") + "] " + t;
    if (s.length > budget) break;
    budget -= s.length;
    picked.unshift(s);
  }
  stopWatch();
  detachRun(false);
  // 名字沿用（交接後換名字會搞不清楚）；清單上靠引擎圖示分得出是 Codex 那間
  openRoom({ slug: null, sid: null, engine: "codex", title: from.title || "對話", name: from.title || "",
             project: from.project, project_name: from.project_name });
  inputEl.value = CODEX_TAKEOVER(from.title || "對話", reset, data.file, picked.join("\n\n"));
  sendMsg();
}

/* ---------- 一鍵交接 ----------
   第一步把交接指令送進這個對話（直送桌面或接著跑，跟一般訊息同一條路）；它寫好交接檔後回覆最後一行
   HANDOFF_PATH: <路徑>，那則訊息下面就長出「在新對話接手」，同一個專案開新對話、帶接手指令。
   不靠 /clear：手機直送進去的是一般文字，不是斜線指令。 */
const RELAY_PATH_RE = /^HANDOFF_PATH:\s*[`"']?(.+?)[`"']?\s*$/m;
const RELAY_PROMPT = "【手機一鍵交接】本人在手機按了交接：這個對話要換到新對話接手。現在只做交接，不開新工作。\n" +
  "照你的交接慣例（有 context-continuity 之類的交接規範就照它）寫一份交接檔，讓新對話不看這段對話也能接手：" +
  "目標與完成定義、已完成且驗證過的事、未完成與風險、決策與失敗過的做法、檔案與 git 狀態、驗證證據、下一步。\n" +
  "寫完後回覆的最後一行只寫：HANDOFF_PATH: <交接檔的絕對路徑>\n" +
  "如果現在沒辦法安全交接（例如做到一半的部署或資料搬移），不要寫這一行，改說明原因。";
const RELAY_RESUME = (path) => "【手機一鍵交接・接手】讀 " + path + " 接手上一段對話。" +
  "先用磁碟、git 與實跑結果驗證交接內容（工作目錄、git status、重讀相關檔案、對照驗證證據），" +
  "確認後回報接手狀態與下一步，等我確認再繼續動手。";

function relayResume(path) {
  const from = current;
  if (!from) return;
  // 房間直接換房間（平常是先返回再開）：舊房的事件流與旁觀計時要先收，不然新房被當成「還在跑」送不出去
  stopWatch();
  detachRun(false);
  // 名字沿用舊對話（交接後換名字會搞不清楚這間在做什麼），送出時帶 name 寫進新對話
  openRoom({ slug: null, sid: null, engine: "claude", title: from.title || "對話", name: from.title || "",
             project: from.project, project_name: from.project_name });
  inputEl.value = RELAY_RESUME(path);
  sendMsg();
}

$("#btn-relay").onclick = () => {
  $("#sheet-room").classList.add("hidden");
  if (!current || !current.sid) { sysNote("新對話還沒內容，不用交接"); return; }
  // 直送中的桌面工作也擋：插話會打斷做到一半的事，交接檔要在停下來的狀態寫
  if (activeRun) { sysNote("這個對話還在跑，等它停下來再交接"); return; }
  inputEl.value = RELAY_PROMPT;
  sendMsg();
};

/* ---------- 捲動 ---------- */
function scrollBottom(force) {
  if (force || stickBottom) msgsEl.scrollTop = msgsEl.scrollHeight;
}
msgsEl.addEventListener("scroll", () => {
  stickBottom = msgsEl.scrollHeight - msgsEl.scrollTop - msgsEl.clientHeight < 80;
  $("#jump-bottom").classList.toggle("hidden", stickBottom);
});
// 圖片晚到才撐高訊息區（agent 回截圖）：本來就在底部的才跟著捲，正在往上看的不拉下來。load 不冒泡，要用捕獲階段
msgsEl.addEventListener("load", () => scrollBottom(), true);
$("#jump-bottom").onclick =() => { stickBottom = true; scrollBottom(true); $("#jump-bottom").classList.add("hidden"); };

/* ---------- 打字中指示 ---------- */
function showTyping() {
  if (typingEl) return;
  typingEl = document.createElement("div");
  typingEl.className = "msg ai";
  typingEl.innerHTML = '<div class="bubble typing"><i></i><i></i><i></i></div>';
  msgsEl.appendChild(typingEl);
  scrollBottom();
}
function hideTyping() { if (typingEl) { typingEl.remove(); typingEl = null; } }

/* ---------- 附件上傳 ---------- */
let attachments = [];   // {path, name, url, uploading}

const isImagePath = (p) => /\.(png|jpe?g|gif|webp)$/i.test(p || "");

function renderAttachStrip() {
  const strip = $("#attach-strip");
  if (!attachments.length) { strip.classList.add("hidden"); strip.innerHTML = ""; return; }
  strip.classList.remove("hidden");
  strip.innerHTML = "";
  attachments.forEach((a, i) => {
    const el = document.createElement("div");
    el.className = "attach-item" + (a.uploading ? " uploading" : "");
    el.innerHTML = (isImagePath(a.name) ? '<img src="' + a.url + '">'
      : '<div class="doc">' + icon("doc") + '<span>' + esc((a.name || "").split(".").pop().toUpperCase()) + "</span></div>") +
      '<div class="rm">✕</div>';
    el.querySelector(".rm").onclick = () => { URL.revokeObjectURL(a.url); attachments.splice(i, 1); renderAttachStrip(); };
    strip.appendChild(el);
  });
}

$("#btn-attach").onclick = () => $("#file-input").click();
$("#file-input").addEventListener("change", async (e) => {
  for (const f of e.target.files) {
    const item = { path: null, name: f.name, url: URL.createObjectURL(f), uploading: true };
    attachments.push(item);
    renderAttachStrip();
    try {
      const fd = new FormData();
      fd.append("file", f);
      const r = await fetch("/api/upload", { method: "POST", body: fd });
      if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
      const d = await r.json();
      item.path = d.path;
      item.uploading = false;
    } catch (err) {
      URL.revokeObjectURL(item.url);
      attachments = attachments.filter((x) => x !== item);
      sysNote("上傳失敗：" + err.message, true);
    }
    renderAttachStrip();
  }
  e.target.value = "";
});

/* ---------- 送訊息與事件流 ---------- */
/* 送出編號：同一句重送（斷線後再按一次）沿用同一個，伺服器就不會跑第二次；改過內容再送換新的 */
let lastSend = null;
function sendId(text) {
  if (!lastSend || lastSend.text !== text) {
    lastSend = { text, id: (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : Date.now() + "-" + Math.random().toString(16).slice(2) };
  }
  return lastSend.id;
}

async function sendMsg() {
  let text = inputEl.value.trim();
  if ((!text && !attachments.length) || !current) return;
  if (activeRun && !activeRun.peer) return;
  stopRec(true);
  const room = current;
  const interrupting = !!(activeRun && activeRun.peer);
  if (attachments.some((a) => a.uploading)) { sysNote("圖片還在上傳，等一下再送"); return; }
  const paths = attachments.map((a) => a.path).filter(Boolean);
  if (paths.length) {
    const lines = paths.map((p) => (isImagePath(p) ? "[手機傳圖，請用 Read 工具查看: " : "[手機傳檔，請用 Read 工具讀取: ") + p + "]");
    text = (text ? text + "\n\n" : "") + lines.join("\n");
  }
  const draft = { text: inputEl.value, attachments };   // 送不出去時還原用
  attachments = [];
  renderAttachStrip();
  inputEl.value = "";
  autoGrow();
  const el = document.createElement("div");
  el.className = "msg user";
  el.innerHTML = '<div class="bubble">' + linkifyFiles(esc(text).replace(/\n/g, "<br>")) + "</div>" +
    '<div class="msg-time">' + fmtTime(Date.now()) + "</div>";
  msgsEl.appendChild(el);
  stickBottom = true;
  scrollBottom(true);
  showTyping();
  try {
    const body = { text, mode: mode(), engine: current.engine || "claude" };
    if ((current.engine || "claude") === "claude") {
      if (effModel() !== "default") body.model = effModel();
      if (effEffort() !== "default") body.effort = effEffort();
    }
    if (current.sid) { body.sid = current.sid; body.slug = current.slug; }
    else { body.project = current.project; if (current.name) body.name = current.name; }
    body.client_msg_id = sendId(text);
    const r = await api("/api/send", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      timeout: 60000,   // 直送桌面要等桌面收下，比一般請求久
    });
    lastSend = null;
    for (const a of draft.attachments) URL.revokeObjectURL(a.url);
    // 等回應時切到別的房：工作照跑，回原房時開房會自己接上；在這裡接，原房的事件流會畫進新房
    if (current !== room) return;
    if (r.dedup) sysNote("這句剛才已經送出過，接回同一個工作");
    if (interrupting && activeRun && r.run_id === activeRun.id) return; // 插話：同一條事件流繼續看
    attachRun(r.run_id, 0, false, r.peer);
  } catch (e) {
    // 打好的字和附件不能丟：放回輸入框（已經打了新的字就不蓋掉）；已換房就收進那間的草稿。
    // 再按送出時內容一樣 → sendId 沿用同一個 client_msg_id，伺服器其實收到了也不會跑第二次
    el.classList.add("failed");
    el.querySelector(".msg-time").textContent += " · 沒送出";
    if (current === room) {
      hideTyping();
      if (!inputEl.value.trim() && !attachments.length) {
        inputEl.value = draft.text;
        attachments = draft.attachments;
        renderAttachStrip();
        autoGrow();
      }
    } else if (!drafts[draftKey(room)]) {
      drafts[draftKey(room)] = draft;
    }
    sysNote((current === room ? "" : "「" + (room.title || "上一個對話") + "」") + "送不出去：" + e.message, true);
  }
}

function attachRun(runId, from, isReattach, peer) {
  stopWatch();
  detachRun(true);
  const es = new EventSource("/api/run/" + runId + "/events?start=" + (from || 0));
  // next：下一則要收的事件序號。斷線重接從這裡接，不從 0 重播（以前每斷一次，整輪回覆與卡片就重複一份）
  activeRun = { id: runId, es, peer: !!peer, next: from || 0 };
  setSub(peer ? "桌面工作中…（可直接打字插話）" : "Claude 工作中…");
  // 直送桌面的工作：停止＝打斷桌面的動作；輸入框保持可用，送出＝打斷並插話
  $("#btn-stop").textContent = peer ? "打斷" : "■";
  $("#btn-send").classList.toggle("hidden", !peer);
  $("#btn-stop").classList.remove("hidden");
  if (isReattach) showTyping();

  es.onmessage = (ev) => {
    if (ev.lastEventId !== "" && activeRun && activeRun.es === es) activeRun.next = Number(ev.lastEventId) + 1;   // 伺服器每則帶 id: 序號
    let it;
    try { it = JSON.parse(ev.data); } catch (e) { return; }
    if (it.kind === "init") {
      if (current && !current.sid && it.sid) current.sid = it.sid;
      return;
    }
    if (it.kind === "ctx") {
      setCtx(it);
      return;
    }
    if (it.kind === "note") {
      sysNote(it.text);
      return;
    }
    if (it.kind === "ask") {
      hideTyping();
      renderAskCard(it);
      showTyping();
      scrollBottom();
      return;
    }
    if (it.kind === "ask_done") {
      lockAskCard(it.ask_id, null);
      return;
    }
    if (it.kind === "perm") {
      hideTyping();
      renderPermCard(it);
      showTyping();
      scrollBottom();
      return;
    }
    if (it.kind === "perm_done") {
      lockPermCard(it.perm_id, permNote(it.decision, it.by, it.tool));
      return;
    }
    if (it.kind === "tool_ok") {
      const chip = toolChips[it.tool_use_id];
      if (chip) {
        const st = chip.querySelector(".t-state");
        if (st) { st.className = "t-state " + (it.ok ? "ok" : "bad"); st.textContent = it.ok ? "✓" : "✕"; }
      }
      return;
    }
    if (it.kind === "done") {
      finishRun(it);
      return;
    }
    hideTyping();
    it.ts = it.ts || Date.now();
    msgsEl.appendChild(renderItem(it));
    showTyping();
    scrollBottom();
  };
  es.onerror = () => {
    // 連線斷了：工作若還在跑，稍後重連；不在了就收尾
    if (!activeRun || activeRun.es !== es) return;
    es.close();
    retryRun(es, 1500);
  };
}

/* 事件流斷了之後：問伺服器這個工作還在不在。問不到（手機斷網、Tailscale 重連中）就拉長間隔一直問（1.5→3→6 秒，之後每 6 秒），
   工作真的不在了才收尾。以前斷幾秒就收成「連線中斷」，之後畫面不再更新、桌機其實還在跑。 */
function retryRun(es, wait) {
  setTimeout(async () => {
    const live = () => activeRun && activeRun.es === es;   // 期間換房、回前景重接過，就交給新的那條
    if (!live()) return;
    let st;
    try { st = await api("/api/status"); }
    catch (e) {
      if (!live()) return;
      setSub("連線中斷，重連中…");
      retryRun(es, Math.min(wait * 2, 6000));
      return;
    }
    if (!live()) return;
    // 用 run_id 找：新對話收到 init 之前還沒有 sid
    const still = Object.values(st.running).find((r) => r.run_id === activeRun.id);
    if (still) attachRun(activeRun.id, activeRun.next, true, still.peer);
    else finishRun({ ok: true });
  }, wait);
}

function detachRun(keepUI) {
  if (activeRun && activeRun.es) activeRun.es.close();
  activeRun = null;
  if (!keepUI) {
    hideTyping();
    $("#btn-send").classList.remove("hidden");
    $("#btn-stop").classList.add("hidden");
  }
}

async function finishRun(doneEv) {
  const wasNew = current && !current.slug;
  detachRun(false);
  setSub("");
  if (doneEv.error) sysNote("出了點問題：" + doneEv.error, true);
  // 額度用完：串流裡那句回覆通常已經帶了按鈕，沒有才補在錯誤下面
  const quota = doneEv.error && !msgsEl.querySelector(".quota-go") ? quotaButton(doneEv.error) : null;
  if (quota) { msgsEl.appendChild(quota); scrollBottom(); }
  if (!current) return;
  const room = current;
  if (doneEv.sid && !current.sid) current.sid = doneEv.sid;
  // 用檔案裡的正式紀錄取代串流畫面（順便補時間戳）
  // 首頁清單只有新對話要查 slug 時才抓；其他情況人在房裡看不到首頁，關房時會抓
  if (wasNew || !current.slug) {
    await loadRooms(true);
    if (current !== room) return;
    const found = rooms.find((r) => r.sid === current.sid);
    if (found) { current.slug = found.slug; $("#chat-title").textContent = found.title; }
  }
  if (current.slug && current.sid) {
    setTimeout(() => {
      // 重載失敗也要讓旁觀接手，不然這間從此不再更新
      if (current === room && !activeRun) loadHistory().then((d) => { if (d) startWatch(); }).catch(() => startWatch());
    }, 400);
  }
}

function sysNote(text, isErr) {
  const el = document.createElement("div");
  el.className = "sys-note" + (isErr ? " err" : "");
  el.textContent = text;
  msgsEl.appendChild(el);
  scrollBottom();
}

$("#btn-send").onclick = sendMsg;
// 按下箭頭時別讓輸入框失焦：失焦＝iPhone 鍵盤收起、輸入列往下掉，注音選字中還會被拿去確認選字，第一下就這樣被吃掉（「每次都要按兩次」的成因）
for (const ev of ["pointerdown", "mousedown"]) $("#btn-send").addEventListener(ev, (e) => e.preventDefault());
$("#btn-stop").onclick = async () => {
  if (!activeRun) return;
  const peer = activeRun.peer;
  try {
    const r = await api("/api/run/" + activeRun.id + "/stop", { method: "POST", timeout: 30000 });   // 直送桌面要等桌面打斷
    if (!peer) sysNote("已請它停下");
    else if (r && r.ok === false) sysNote(r.error || "打斷失敗", true);
  } catch (e) { sysNote("停不下來：" + e.message, true); }
};

/* ---------- 輸入框 ---------- */
function autoGrow() {
  inputEl.style.height = "auto";
  inputEl.style.height = Math.min(inputEl.scrollHeight, 132) + "px";
}
inputEl.addEventListener("input", autoGrow);
// 鍵盤的 Enter 一律換行（手機上那顆鍵標成「換行」）；送出只靠箭頭鈕或電腦的 Ctrl／Cmd＋Enter。
// 試過手機 Enter 直送，結果想換行時變成直接送出，所以退回。
inputEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.isComposing) { e.preventDefault(); sendMsg(); }
});

/* iOS 鍵盤把輸入列蓋住的修正：鍵盤開著時把聊天畫面底邊推到鍵盤上緣。
 * 只在有輸入框拿到焦點時才推，沒焦點一律歸零，並在回到前景、焦點變動時重算。
 * 2026-10-04 事故：App 從背景回來時 iOS 沒再發 resize，舊的推高值卡住，
 * 房間只剩上面一截、底下露出列表，換房間也一樣（值掛在共用的聊天畫面上）。 */
if (window.visualViewport) {
  const vv = window.visualViewport;
  const NOT_TEXT = /^(button|checkbox|radio|submit|reset|file|range|color|image|hidden)$/;
  const typing = () => {
    const el = document.activeElement;
    if (!el) return false;
    if (el.tagName === "TEXTAREA" || el.isContentEditable) return true;
    return el.tagName === "INPUT" && !NOT_TEXT.test(el.type);
  };
  let lastGap = 0;
  const fix = () => {
    let gap = 0;
    if (typing()) {
      // ponytail: 上限 60% 螢幕高。真的鍵盤不會更高，超過代表讀到壞值（剛從背景回來、畫面被縮放）。
      gap = Math.max(0, Math.min(window.innerHeight - vv.height - vv.offsetTop, window.innerHeight * 0.6));
    }
    chatScreen.style.bottom = gap + "px";
    if (gap !== lastGap) scrollBottom();
    lastGap = gap;
  };
  vv.addEventListener("resize", fix);
  vv.addEventListener("scroll", fix);
  document.addEventListener("focusin", fix);
  document.addEventListener("focusout", () => setTimeout(fix, 60));
  document.addEventListener("visibilitychange", fix);
  window.addEventListener("pageshow", fix);
}

/* ---------- 語音輸入 ---------- */
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
let rec = null, recBase = "";

function stopRec(discard) {
  // discard：送出或切房時用。stop() 之後還會再補一次最後結果，把剛送出的字整段填回輸入框（再切房就帶到別房）
  if (rec) {
    if (discard) rec.onresult = null;
    try { discard ? rec.abort() : rec.stop(); } catch (e) { /* ignore */ }
    rec = null;
  }
  $("#btn-mic").classList.remove("rec");
}

$("#btn-mic").onclick = () => {
  if (rec) { stopRec(); return; }
  if (!SR) {
    sysNote("這個瀏覽器不支援語音辨識——可以改用鍵盤上的麥克風聽寫鍵");
    return;
  }
  rec = new SR();
  rec.lang = "zh-TW";
  rec.interimResults = true;
  rec.continuous = true;
  recBase = inputEl.value ? inputEl.value + " " : "";
  rec.onresult = (e) => {
    let done = "", interim = "";
    for (const r of e.results) {
      if (r.isFinal) done += r[0].transcript;
      else interim += r[0].transcript;
    }
    inputEl.value = recBase + done + interim;
    autoGrow();
  };
  rec.onend = () => { rec = null; $("#btn-mic").classList.remove("rec"); };
  rec.onerror = (e) => {
    if (e.error === "not-allowed" || e.error === "service-not-allowed") {
      sysNote("麥克風權限被擋了——也可以用鍵盤上的麥克風聽寫鍵", true);
    }
    stopRec();
  };
  try {
    rec.start();
    $("#btn-mic").classList.add("rec");
  } catch (e) {
    stopRec();
  }
};
