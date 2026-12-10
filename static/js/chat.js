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

/* 手機送出時本地先畫的那句（還沒被紀錄認領）。直送、排隊、打斷都是同一套，狀態只有 setLocal 這一份：
     wait    等電腦處理：正常泡泡（送出時的預設；手機不再追、但之後可能還會被處理的也是它，另附一行說明）
     queued  排隊中：淡色，時間後面寫「已排在電腦那邊，它忙完就會處理」
     landed  已落地：正常泡泡；下次重載由紀錄裡那句取代
     lost    沒送成、但不確定（扣住、電腦閒下來卻找不到它、收下了沒動靜）：標「沒送成」；之後紀錄裡出現它照樣認領
     unrun   沒送成、確定沒執行（拒收、作廢）：標「電腦那邊沒有執行」；不再認領，再送同一句不會被它搶走
     unsent  根本沒送出去：標「沒送出」；不認領，重載就拿掉（字已經放回輸入框）
   data-pending＝原文（還能被紀錄認領）、data-mark＝送出當下這間的紀錄讀到哪裡（位元組，""＝不知道）：只認位置在 mark
   之後、同一句的本人文字，不比手機與電腦的時鐘——更早的同一句「好」認不走它，時鐘差多少都認得到。
   去留也只有一套：除了 unsent，沒被認領的都照送出順序留在畫面上（說明那一行跟著泡泡走），直到被紀錄認領或離開這間。
   排位：data-pos（有的話）否則 data-mark。工作進行中送的（排隊、打斷）當下的 mark 是這個工作開始前的舊位置，
   拿來排位會跑到這輪第一句上面，所以先標 data-float：重載時排在「下一句已進紀錄的本地句子」前面，沒有就排這一頁最後，
   排定後記成 data-pos，之後不再動。 */
let markSid = null;   // watchOffset 是哪一間的紀錄位置
let localSeq = 0;     // 送出順序（落地的排隊句會被挪到畫面最下面，不能拿畫面順序當送出順序）
function samePending(el, it) {
  return el.dataset.pending != null && it.role === "user" && it.kind === "text" && it.text === el.dataset.pending &&
    (it.o == null || el.dataset.mark === "" || it.o >= Number(el.dataset.mark));
}
const localEls = () => [...msgsEl.querySelectorAll(".msg.user[data-mark]")].sort((a, b) => a.dataset.seq - b.dataset.seq);
const markOf = (el) => el.dataset.mark === "" ? Infinity : Number(el.dataset.mark);
const posOf = (el) => el.dataset.pos != null ? Number(el.dataset.pos) : markOf(el);
const LOCAL_LABEL = { queued: " · 已排在電腦那邊，它忙完就會處理", lost: " · 沒送成", unrun: " · 電腦那邊沒有執行", unsent: " · 沒送出" };
/* why：說明那一行（sysNote 的元素）；null＝拿掉原有的；不給＝不動 */
function setLocal(el, state, why) {
  el.dataset.local = state;
  el.classList.toggle("queued", state === "queued");
  el.classList.toggle("failed", state === "lost" || state === "unrun" || state === "unsent");
  el.querySelector(".msg-st").textContent = LOCAL_LABEL[state] || "";
  if (state === "unrun" || state === "unsent") delete el.dataset.pending;
  if (state === "unsent") delete el.dataset.mark;
  if (why === undefined) return;
  if (el._why) el._why.remove();
  el._why = why;
  if (why) { why._aux = el; el.after(why); }
  pointDown(el);
}
function dropLocal(el) {   // 紀錄裡已經有它了：本地那個（連同說明與底部那行）拿掉
  if (el._why) el._why.remove();
  if (el._ptr) el._ptr.remove();
  el.remove();
}
/* 說明那一行跟著泡泡走：泡泡後面已經有別的內容（電腦正忙時排的句子，常在好幾屏上面），本人看著最底下會以為它還排著。
   這時最底下也留一行「上面那句『…』沒送成」，點了捲回那顆泡泡；泡泡本來就在最後就不重複。_aux＝這個元素是哪顆泡泡的附屬 */
const PTR_STATE = { unrun: "電腦那邊沒有執行", lost: "沒送成" };
const clip = (s, n) => (s.length > n ? s.slice(0, n) + "…" : s);
function pointDown(el) {
  if (el._ptr) { el._ptr.remove(); el._ptr = null; }
  if (!el._why || !el.isConnected) return;
  let buried = false;
  for (let x = el._why.nextElementSibling; x && !buried; x = x.nextElementSibling) buried = x !== typingEl && !x._aux;
  if (!buried) return;
  const p = document.createElement("div");
  p.className = "local-ptr" + (el._why.classList.contains("err") ? " err" : "");
  p.setAttribute("role", "button");
  p.textContent = "↑ 上面那句「" + clip((el.querySelector(".bubble").textContent || "").trim(), 12) + "」" +
    (PTR_STATE[el.dataset.local] || "有新的說明") + "，點這裡看";
  p.onclick = () => el.scrollIntoView({ block: "center" });
  p._aux = el;
  el._ptr = p;
  msgsEl.insertBefore(p, typingEl && typingEl.parentNode === msgsEl ? typingEl : null);
}
/* 畫面最底下接了新內容之後叫：有說明的本地句子重算一次——底部那一行要一直在最底下（電腦繼續輸出就會把它捲上去），
   沒送成當下還在最後、所以沒加那一行的，後面有了內容也要補上 */
function repoint() {
  for (const el of msgsEl.querySelectorAll(".msg.user[data-local]")) if (el._why) pointDown(el);
}
/* 手機那句落地／被紀錄認領時，後面已經有別的內容（電腦是做完手上那一輪才處理它）：挪到那些內容後面——
   打字泡泡、附屬的說明、還沒落地的句子之前——問與答的順序才跟紀錄一樣。本來就在最後的不動 */
function moveDown(el) {
  for (let x = msgsEl.lastElementChild; x && x !== el; x = x.previousElementSibling) {
    if (x === typingEl || x._aux || x.matches('.msg.user[data-pending]:not([data-local="landed"])')) continue;
    x.after(el);
    if (el._why) el.after(el._why);
    return;
  }
}
/* 同一句有好幾顆都認得：先認已經落地的（紀錄裡那一筆就是它），再認其餘不是「沒送成」的、照送出順序最早的
   （電腦那邊先進先出），最後才是「沒送成」的。例：沒送成之後照說明重送一字不差的同一句 → 認重送的那顆，
   剩下標著「沒送成」的舊泡泡；連排兩句「好」、一句落地一句沒輪到 → 認落地的那顆，沒輪到的連同說明留著 */
function pickLocal(list, it) {
  const rank = (el) => (el.dataset.local === "landed" ? 2 : el.dataset.local === "lost" ? 0 : 1) * 1e9 - Number(el.dataset.seq || 0);
  let k = -1;
  list.forEach((el, i) => { if (samePending(el, it) && (k < 0 || rank(el) > rank(list[k]))) k = i; });
  return k;
}
/* 畫一顆不是這支手機剛送的本人句子（開房接回工作時還沒落地的、落地通知帶來的）：一律純文字 */
function userBubble(text) {
  const el = renderItem({ role: "user", kind: "text", text, ts: Date.now() });
  el.querySelector(".msg-time").insertAdjacentHTML("beforeend", '<span class="msg-st"></span>');
  return el;
}

function applyTailItems(items) {
  for (const it of items) {
    if (it.kind === "ctx") { setCtx(it); continue; }
    const ls = localEls(), mine = ls[pickLocal(ls, it)];
    if (mine) {   // 它就是紀錄裡那句了：變回正常泡泡，不再算本地的（下次重載不會再被排回去）
      setLocal(mine, "landed", null);
      delete mine.dataset.pending;
      delete mine.dataset.mark;
      moveDown(mine);
      continue;
    }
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
    repoint();
    scrollBottom();
  }
}

function stopWatch() {
  if (watchTimer) { clearInterval(watchTimer); watchTimer = null; watchTick = null; }
  if (watchBusy) { watchBusy = false; hideTyping(); if (current) setSub(""); }
  setWatchStop(false);
}

/* 旁觀中電腦那邊正在跑一輪、而且手機停得了它（伺服器說的 can_stop）：亮出停止鍵。送出鍵照樣留著（送出＝排在後面）。
   手機自己有工作在追時，這兩顆由 attachRun／detachRun 管，這裡不碰。
   停止鍵在輸入列上方那一排靠右（跟「打斷」同一排）：送出鍵在任何狀態下都不移位，手指落在送出鍵上不會變成按到停止 */
let watchCanStop = false;
function setWatchStop(on) {
  if (watchCanStop === on) return;
  watchCanStop = on;
  if (!activeRun) {
    $("#btn-stop").textContent = "停止";
    $("#btn-stop").classList.toggle("hidden", !on);
  }
  updateInterruptChip();
  scrollBottom();   // 那一排長出來／收起來會改訊息區高度：本來就在底部的跟著捲
}

/* 「打斷，先處理這句」：只在電腦那邊正忙、輸入框有字時出現，放在輸入列上方靠左——離送出鍵遠，不會誤觸 */
function updateInterruptChip() {
  const busy = (activeRun && activeRun.peer) || watchCanStop;
  const chip = $("#btn-interrupt"), show = !!(busy && inputEl.value.trim());
  if (chip.classList.contains("hidden") === !show) return;
  chip.classList.toggle("hidden", !show);
  scrollBottom();   // 這顆佔掉訊息區一點高度：本來就在底部的跟著捲，最後一則才不會被它蓋住
}

/* 這間有幾張卡還沒答：輸入列上方給一顆「N 張卡在等你」，點了在這裡開清卡抽屜（只列這間）。
   用 MutationObserver 看訊息區，畫卡、鎖卡、整份重載哪條路都算得到，不必每個地方記得叫 */
let cardsTick = 0;
function updateCardsChip() {
  cardsTick = 0;
  const n = current && current.sid ? msgsEl.querySelectorAll(".ask-card:not(.done)").length : 0;
  const chip = $("#btn-cards");
  chip.textContent = n + " 張卡在等你 ›";   // 問題和授權都算，不一律說「回答」
  if (chip.classList.contains("hidden") === !n) return;
  chip.classList.toggle("hidden", !n);
  scrollBottom();   // 這一排長出來／收起來會改訊息區高度
}
new MutationObserver(() => { if (!cardsTick) cardsTick = requestAnimationFrame(updateCardsChip); })
  .observe(msgsEl, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });
$("#btn-cards").onclick = () => { if (current && current.sid) openInbox(current.sid); };

function showPendingPerms(d) {
  for (const p of d.pending || []) {
    if (!msgsEl.querySelector('.perm-card[data-perm-id="' + p.perm_id + '"]')) { hideTyping(); renderPermCard(p); scrollBottom(); }
  }
  for (const p of d.answered || []) lockPermCard(p.perm_id, permNote(p.answer, p.by, p.tool));
  if (Array.isArray(d.pending)) lockStalePerms(d.pending.map((p) => p.perm_id));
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
      if (followMove(d.moved_to)) return;
      setDesk(d.desk);
      showPendingPerms(d);   // 要交給事件流之前先放：事件流從 n_events 接起，中間送出的卡不會重播
      if (d.running) {
        // 手機這邊起的工作（例如背景重連）→ 交給事件流
        const st = await api("/api/status").catch(() => null);
        if (stale()) return;
        const info = st && st.running[sid];
        if (info) { attachRun(info.run_id, info.n_events, true, info.peer); return; }
      }
      watchOffset = d.offset;
      setWatchStop(!!d.can_stop);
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
let sendsInFlight = 0;   // 送出還在等伺服器回：這段時間不跟著換段（見 followMove）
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

/* 電腦那邊清過對話（/clear、自動交接）：同一個桌面對話換了新的一段，伺服器的對照確定時才會回 moved_to。
   換到新的一段重載，打到一半的字與附件跟著帶過去。手機自己正在跑工作時不換（伺服器那時也不回）。
   送出還在路上時也先不換：等它回來——被拒（409）字會放回輸入框，下一輪旁觀再換、字跟著帶過去；
   成功就接上舊段那條工作看完，跑完旁觀才換。不然換了之後那句的下場畫在看不到的舊段，字也找不回來 */
function followMove(mv) {
  if (!current || !mv || !mv.sid || !mv.slug || mv.sid === current.sid || activeRun || sendsInFlight) return false;
  const old = current;
  // 直送電腦、還在等它處理的本地句子（扣住、排隊沒下落、不確定的沒送成）跟著過去：收它的是電腦上那個行程，行程已經
  // 換到新的一段，之後被處理時紀錄寫在新段。新段的紀錄全都算送出之後寫的（mark 0），位置等重載時排在最後。
  // 其餘不帶，那是舊段的事：確定沒執行的、沒送出的、已經落地的（紀錄在舊段）、手機自己另起行程跑的（寫在舊段的檔）。
  // 沒送出、字又沒放回輸入框的那句（當時已經打了新的字）併回輸入框，不能跟著畫面消失
  const carry = localEls().filter((el) => el.dataset.pending != null && el.dataset.peer && el.dataset.local !== "landed");
  const unsent = [...msgsEl.querySelectorAll(".msg.user[data-unsent]")].map((el) => el.dataset.unsent);
  if (unsent.length) inputEl.value = unsent.join("\n") + (inputEl.value.trim() ? "\n" + inputEl.value : "");
  stashDraft();
  const k = draftKey(old);
  if (drafts[k]) { drafts[mv.sid] = drafts[k]; delete drafts[k]; }
  openRoom(Object.assign({}, old, { sid: mv.sid, slug: mv.slug, _moved: Date.now() - (old._ran || 0) < 15000 ? "ran" : true, _ran: 0, _desk: null }), true);
  for (const el of carry) {
    el.dataset.mark = 0;
    el.dataset.float = "1";
    delete el.dataset.pos;
    msgsEl.appendChild(el);
    if (el._why) msgsEl.appendChild(el._why);
  }
  return true;
}

function openRoom(room, fromPop) {
  stashDraft();
  unlockStop();
  current = Object.assign({}, room);
  restoreDraft();
  toolChips = {};
  $("#chat-title").textContent = room.title || "新聊天室";
  setSub("");
  setCtx(null);
  setDesk(null);   // 會順便更新右上角模型按鈕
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
      if (followMove(data.moved_to)) return;
      if (current._moved) {
        // 手機自己剛在舊的那一段跑完一輪：那一輪的問答留在舊段，新的一段裡沒有，要講明（不然看起來像回覆憑空消失）
        sysNote("電腦那邊清過對話，已接到新的一段" + (current._moved === "ran"
          ? "。剛才手機那一輪的內容留在清掉之前的那一段，新的一段裡沒有；要它接著做，在這裡再說一次。" : ""));
        delete current._moved;
      }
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
      if (info) {
        drawWaiting(info, data);
        attachRun(info.run_id, info.n_events, true, info.peer);
        activeRun.recorded = info.recorded || [];
      } else startWatch();
      saidLater();
    }).catch((e) => {
      if (current !== opened) return;
      const ld = msgsEl.querySelector(".sys-note.loading");
      if (ld) ld.remove();
      sysNote("讀不到紀錄：" + e.message, true);
      saidLater();
      startWatch();
    });
  } else {
    msgsEl.innerHTML = '<div class="sys-note">新聊天室（' + esc(room.project_name) + '）— 送出第一句就開始</div>';
  }
}

/* 停止的回應在歷史還在載入時就回來了：那時寫上去會被重畫清掉，先記在房間上（見停止鍵的 say），畫完才寫 */
function saidLater() {
  for (const [text, isErr] of current._said || []) sysNote(text, isErr);
  delete current._said;
}

/* 開房接回還在跑的直送工作：這個工作裡還沒落地的句子（伺服器在歷史回應的 run.waiting 帶來，紀錄裡已經有的它先剔掉）
   畫成排隊中——排隊中離開再回來、重新整理也看得到那句。跟這支手機剛送的本地泡泡同一套：落地通知照 mid 認，
   之後紀錄裡出現它照樣認領（位置從這次讀到的紀錄大小算起，不會被更早的同一句認走） */
function drawWaiting(info, data) {
  for (const w of info.waiting || []) {
    if (!w || !w.text) continue;
    const el = userBubble(w.text);
    el.dataset.pending = w.text;
    el.dataset.seq = ++localSeq;
    el.dataset.mark = typeof data.size === "number" ? data.size : "";
    el.dataset.peer = "1";
    if (w.mid === "main") el.dataset.run = info.run_id;   // 收尾說沒執行時找得到它（見 finishRun）
    setLocal(el, "queued");
    el.dataset.mid = w.mid;
    msgsEl.appendChild(el);
  }
  scrollBottom();
}

function closeRoom() {
  unlockStop();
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
  if (before == null && "desk" in data) setDesk(data.desk);
  if (before == null && typeof data.size === "number") { watchOffset = data.size; markSid = current.sid; }
  const frag = document.createDocumentFragment();
  if (data.more) {
    const btn = document.createElement("div");
    btn.className = "load-more";
    btn.textContent = "載入更早的訊息";
    btn.onclick = () => { btn.remove(); loadHistory(data.oldest).catch(() => { if (current === room) msgsEl.prepend(btn); }); };
    frag.appendChild(btn);
  }
  // 本地先畫的那幾句（見 setLocal 上面的說明）：紀錄裡已經有的以紀錄為準（本地那個拿掉）；還沒有的照送出順序排回去，
  // 不能重載一次就消失、也不一律丟最底。往上載入時只處理位置落在這一頁裡的（回合超過一頁時那句在更早的頁）
  const lastO = data.items.length ? data.items[data.items.length - 1].o : null;
  const inPage = (v) => before == null || (lastO != null && v <= lastO);
  const local = localEls().filter((el) => inPage(markOf(el)));
  for (const it of data.items) {
    const node = renderItem(it);
    if (it.o != null) node.dataset.o = it.o;
    frag.appendChild(node);
    const k = pickLocal(local, it);
    if (k < 0) continue;
    dropLocal(local.splice(k, 1)[0]);
    if (it.o == null) continue;
    // 送出順序：比它早送、位置還沒定的排在它前面；比它晚送的不能排到它上面
    for (const el of local.slice(0, k)) if (el.dataset.float) { delete el.dataset.float; el.dataset.pos = it.o; }
    for (const el of local.slice(k)) if (!el.dataset.float && posOf(el) <= it.o) el.dataset.pos = it.o + 1;
  }
  for (const el of local) {
    if (el.dataset.float) {
      if (before != null) continue;   // 位置等整份重載才定
      delete el.dataset.float;
      el.dataset.pos = typeof data.size === "number" ? data.size : Number.MAX_SAFE_INTEGER;
    }
    if (!inPage(posOf(el))) continue;   // 排在比較新的那一頁：留在原地
    const ref = [...frag.children].find((x) => x.dataset.o != null && Number(x.dataset.o) >= posOf(el)) || null;
    frag.insertBefore(el, ref);
    if (el._why) frag.insertBefore(el._why, ref);
  }
  if (before != null) {
    const oldH = msgsEl.scrollHeight;
    msgsEl.prepend(frag);
    msgsEl.scrollTop += msgsEl.scrollHeight - oldH;
  } else {
    msgsEl.innerHTML = "";
    msgsEl.appendChild(frag);
    // 整份重載會把畫面上的卡一起清掉：在等的卡馬上畫回來（回合收尾、回到前景都走這裡，以前要等下一次旁觀輪詢才冒出來）
    showPendingPerms(data);
    for (const el of localEls()) pointDown(el);   // 重載後同一套規則：說明不在最後一屏的，最底下再留一行
    scrollBottom(true);
  }
  return data;
}

function renderItem(it) {
  if (it.kind === "note") {   // 例：手機按了停止——不是本人打的字，一行小字就好
    const el = document.createElement("div");
    el.className = "sys-note";
    el.textContent = it.text;
    return el;
  }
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
/* 送出編號：同一間、同一個 AI、同一句重送（斷線後再按一次）沿用同一個，伺服器就不會跑第二次；改過內容或換了房再送換新的
   （別間沿用的話：兩邊都是新對話會被接到上一間的 run、上一間根本沒跑；有 sid 的則每次 409 直到改字或重載）。
   認房兩種擇一：同一個 current 物件（新對話回應弄丟後才拿到 sid，草稿鍵變了但還是這間，不能換號跑第二次），
   或草稿鍵相同（離開再回來 openRoom 會複製一份新物件，靠 sid／新對話的專案認） */
let lastSend = null;
function sendId(text, room) {
  const engine = room.engine || "claude";
  if (!lastSend || lastSend.text !== text || lastSend.engine !== engine ||
      (lastSend.room !== room && lastSend.key !== draftKey(room))) {
    lastSend = { text, engine, room, key: draftKey(room),
      id: (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : Date.now() + "-" + Math.random().toString(16).slice(2) };
  }
  return lastSend.id;
}

/* 排隊中的那句：電腦那邊正忙時送出的句子先排在它那邊；伺服器追到它的下落時再改（queued 事件）。狀態見 setLocal。
   mid＝伺服器給這句的編號（電腦正忙時送的第一句固定叫 main） */
function markQueued(el, mid) {
  setLocal(el, "queued");
  el.dataset.mid = mid;
  // 落地的通知可能比 /api/send 的回應早到（慢連線）：已經有下落的直接套用，不能卡在排隊中
  const known = activeRun && activeRun.settled[mid];
  if (known) settleQueued(known);
}
function settleQueued(it, el) {   // el：呼叫端已經知道是哪顆（這輪原本那句沒排過隊、沒有編號）
  el = el || msgsEl.querySelector('.msg.user.queued[data-mid="' + CSS.escape(String(it.mid)) + '"]');
  if (!el) return false;
  if (it.state === "landed") {
    // 進到對話裡了：變回正常泡泡，挪到它排隊期間那些輸出的後面（電腦是做完那些才看到這句的）
    setLocal(el, "landed", null);
    moveDown(el);
    scrollBottom();
    return true;
  }
  // unknown＝手機不再追這句、但它之後可能還是會被處理（到時會從紀錄檔出現）：中性地說，不標成沒送成。
  // 帶 unrun＝電腦那邊明說不收（作廢、拒絕）；其餘（扣住、閒下來卻找不到）不確定，之後紀錄裡出現它照樣認領
  const why = it.text ? sysNote(it.text, it.state !== "unknown") : null;
  setLocal(el, it.state === "unknown" ? "wait" : it.unrun ? "unrun" : "lost", why);
  return true;
}

/* interrupt=true：打斷電腦那邊正在做的事、先處理這句（「打斷，先處理這句」那顆）；送出鍵一律是排在後面 */
async function sendMsg(interrupt) {
  interrupt = interrupt === true;   // 當成按鈕的 onclick 用時，傳進來的是事件物件
  let text = inputEl.value.trim();
  if ((!text && !attachments.length) || !current) return;
  if (activeRun && !activeRun.peer) return;
  stopRec(true);
  const room = current;
  const sameRun = !!(activeRun && activeRun.peer);   // 電腦那邊的工作手機正追著：這句進同一個工作（排隊或打斷）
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
    '<div class="msg-time">' + fmtTime(Date.now()) + '<span class="msg-st"></span></div>';
  el.dataset.pending = text;
  el.dataset.seq = ++localSeq;
  // 新對話還沒有紀錄檔：之後寫進來的全都算送出後（位置 0）。不記的話回合超過一頁時，這句會被接到最底、往上載入變兩個
  el.dataset.mark = !current.sid ? 0 : markSid === current.sid ? watchOffset : "";
  if (sameRun) el.dataset.float = "1";   // 進同一個工作的（排隊、打斷）：mark 是這個工作開始前的舊位置，不能拿來排位
  setLocal(el, "wait");
  msgsEl.appendChild(el);
  stickBottom = true;
  scrollBottom(true);
  showTyping();
  sendsInFlight++;
  try {
    const body = { text, mode: mode(), engine: current.engine || "claude" };
    if ((current.engine || "claude") === "claude") {
      if (effModel() !== "default") body.model = effModel();
      if (effEffort() !== "default") body.effort = effEffort();
    }
    if (current.sid) { body.sid = current.sid; body.slug = current.slug; }
    else { body.project = current.project; if (current.name) body.name = current.name; }
    body.client_msg_id = sendId(text, room);
    if (interrupt) body.interrupt = true;
    const r = await api("/api/send", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      timeout: 60000,   // 直送桌面要等桌面收下，比一般請求久
    });
    lastSend = null;
    if (!(sameRun && activeRun && r.run_id === activeRun.id)) el.dataset.run = r.run_id;   // 這輪收尾說沒執行時找得到它
    if (r.peer) el.dataset.peer = "1";   // 直送進電腦上那個行程的（跟到新的一段時只帶這種，見 followMove）
    for (const a of draft.attachments) URL.revokeObjectURL(a.url);
    // 等回應時切到別的房：工作照跑，回原房時開房會自己接上；在這裡接，原房的事件流會畫進新房
    if (current !== room) return;
    if (r.dedup) sysNote("這句剛才已經送出過，接回同一個工作");
    if (sameRun && activeRun && r.run_id === activeRun.id) {   // 排隊或打斷：同一條事件流繼續看
      if (r.queued) markQueued(el, r.queued);
      return;
    }
    attachRun(r.run_id, 0, false, r.peer);
    if (r.queued) markQueued(el, r.queued);   // 電腦那邊正忙時送的第一句：一樣先顯示成排隊中
  } catch (e) {
    // 打好的字和附件不能丟：放回輸入框（已經打了新的字就不蓋掉）；已換房就收進那間的草稿。
    // 再按送出時內容一樣 → sendId 沿用同一個 client_msg_id，伺服器其實收到了也不會跑第二次
    setLocal(el, "unsent");   // 沒送出的不等紀錄認領、重載就拿掉；再按送出會畫新的一句
    if (current === room) {
      hideTyping();
      if (!inputEl.value.trim() && !attachments.length) {
        inputEl.value = draft.text;
        attachments = draft.attachments;
        renderAttachStrip();
        autoGrow();
      } else {
        el.dataset.unsent = draft.text;   // 字只剩在這顆泡泡上：畫面被換掉之前（跟到新的一段）要併回輸入框，見 followMove
      }
    } else if (!drafts[draftKey(room)]) {
      drafts[draftKey(room)] = draft;
    }
    sysNote((current === room ? "" : "「" + (room.title || "上一個對話") + "」") + "送不出去：" + e.message, true);
  } finally {
    sendsInFlight--;
  }
}

function attachRun(runId, from, isReattach, peer) {
  stopWatch();
  const recorded = activeRun && activeRun.id === runId ? activeRun.recorded : [];   // 斷線重接同一個工作：照舊
  detachRun(true);
  const es = new EventSource("/api/run/" + runId + "/events?start=" + (from || 0));
  // next：下一則要收的事件序號。斷線重接從這裡接，不從 0 重播（以前每斷一次，整輪回覆與卡片就重複一份）
  // settled：排隊的句子後來的下落（mid → queued 事件），給晚到的 /api/send 回應對
  // recorded：開房當下紀錄裡已經有、落地通知還沒發的句子編號（伺服器在歷史回應的 run.recorded 給）——通知來了不再補畫
  activeRun = { id: runId, es, peer: !!peer, next: from || 0, settled: {}, recorded };
  setSub(peer ? "桌面工作中…（再送的會排隊）" : "Claude 工作中…");
  // 直送桌面的工作：停止＝等同在電腦上按 Esc；輸入框保持可用，送出＝排在後面（跟在電腦上忙碌時打字一樣）
  $("#btn-stop").textContent = peer ? "停止" : "■";
  $("#btn-send").disabled = !peer;   // 手機自己起的工作不收插話：送出鍵停用但留在原位（不讓停止鍵佔它的位置）
  $("#btn-stop").classList.remove("hidden");
  updateInterruptChip();
  scrollBottom();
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
    if (it.kind === "queued") {
      if (activeRun && activeRun.es === es) activeRun.settled[it.mid] = it;
      let mine = settleQueued(it);
      if (!mine && it.mid === "main") {
        // 這輪原本那句的下落（沒排過隊的也會報）：進到紀錄了；或沒落地、電腦那個行程就不在了（說明跟著那句泡泡）
        const first = localEls().find((el) => el.dataset.run === runId && el.dataset.local === "wait");
        if (first) mine = settleQueued(it, first);
      }
      // 畫面上找不到那句（排隊中離開再回來、重新整理過）：照通知帶的內文（body）補畫一顆，純文字。
      // queued 事件的 text 是給本人看的說明，不是那句本身，不能拿來畫。不補畫的三種：
      // 開房時伺服器說紀錄裡已經有它了（run.recorded，照編號認）；本地那顆還在等 /api/send 的回應、還沒拿到編號
      // （回應回來後 markQueued 會照 settled 補上）；旁觀剛從紀錄畫出那句才接上事件流——畫面最後一句本人的話就是它
      const body = typeof it.body === "string" ? it.body.trim() : "";
      const said = [...msgsEl.querySelectorAll('.msg.user:not([data-pending]) .bubble')].pop();
      const known = activeRun && activeRun.es === es && activeRun.recorded.includes(it.mid);
      const unnamed = localEls().some((el) => el.dataset.pending === body && !el.dataset.mid && el.dataset.local === "wait");
      if (!mine && it.state === "landed" && body && !known && !unnamed && !(said && said.textContent === body)) {
        hideTyping();
        msgsEl.appendChild(userBubble(it.body.trim()));
        showTyping();
      }
      scrollBottom();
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
    repoint();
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
    $("#btn-send").disabled = false;
    $("#btn-stop").classList.add("hidden");
    updateInterruptChip();
    scrollBottom();
  }
}

async function finishRun(doneEv) {
  const wasNew = current && !current.slug;
  const run = activeRun;
  detachRun(false);
  setSub("");
  if (current) current._ran = Date.now();   // 手機剛在這一段跑完一輪（緊接著跟到新的一段時要講明，見 openRoom）
  // 工作收掉時還在排隊的句子：手機不再追它了，留一句說明（不能讓它無聲消失）
  for (const el of msgsEl.querySelectorAll(".msg.user.queued")) {
    const said = (el.querySelector(".bubble").textContent || "").trim();
    settleQueued({ mid: el.dataset.mid, state: "unknown",
                   text: "剛才排隊的那句（" + (said.length > 20 ? said.slice(0, 20) + "…" : said) + "）還沒輪到，手機先不追它了。" +
                         "之後回來這個聊天室會看到結果；先別重送，不然可能跑兩次。" });
  }
  const errNote = doneEv.error ? sysNote("出了點問題：" + doneEv.error, true) : null;
  // 這輪原本那句還沒進紀錄：收尾的說明跟著它（重載後還看得到），直送電腦的再照收尾標狀態——
  // 帶 unrun＝確定沒執行；ok 是 false＝沒送成但不確定（之後紀錄裡出現它照樣認領）；其餘照舊等電腦處理
  const main = run && localEls().find((el) => el.dataset.run === run.id && el.dataset.pending != null);
  const landed = run && run.settled.main && run.settled.main.state === "landed";
  if (main && !landed) {
    setLocal(main, !run.peer ? main.dataset.local : doneEv.unrun ? "unrun" : doneEv.ok === false ? "lost" : main.dataset.local,
             errNote || undefined);
  }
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
  return el;
}

$("#btn-send").onclick = sendMsg;
// 按下箭頭時別讓輸入框失焦：失焦＝iPhone 鍵盤收起、輸入列往下掉，注音選字中還會被拿去確認選字，第一下就這樣被吃掉（「每次都要按兩次」的成因）
for (const ev of ["pointerdown", "mousedown"]) $("#btn-send").addEventListener(ev, (e) => e.preventDefault());
$("#btn-interrupt").onclick = () => sendMsg(true);
for (const ev of ["pointerdown", "mousedown"]) $("#btn-interrupt").addEventListener(ev, (e) => e.preventDefault());   // 同送出鍵：別讓鍵盤收起
/* 停止鍵等回應時的鎖定：換房（開房、關房）就解除，不然回到房裡停止鍵亮著卻按不動。stopTok 讓舊的那次回來時不去動新的鎖 */
let stopTok = 0;
function unlockStop() { stopTok++; $("#btn-stop").disabled = false; }
$("#btn-stop").onclick = async () => {
  const room = current, btn = $("#btn-stop");
  if (btn.disabled || !room) return;
  const run = activeRun;
  if (!run && !(watchCanStop && room.sid)) return;
  const tok = ++stopTok;
  btn.disabled = true;   // 等電腦那邊回應的這幾秒別重複送
  // 結果寫在同一間（用 sid 比，離開再回來同一間照樣顯示）；換到別間就不寫
  const here = () => current && (current === room || (!!room.sid && current.sid === room.sid));
  // 離開又回到同一間、歷史還在「載入中…」：這時寫上去，載完整份重畫就把它清掉了——先記在房間上，openRoom 畫完再寫
  const say = (text, isErr) => {
    if (msgsEl.querySelector(".sys-note.loading")) (current._said = current._said || []).push([text, isErr]);
    else sysNote(text, isErr);
  };
  try {
    // 電腦上開著的對話：停止＝等同在電腦上按 Esc。手機沒有在追自己送的句子（旁觀中）也停得了，走 /api/peer-stop
    const r = run
      ? await api("/api/run/" + run.id + "/stop", { method: "POST", timeout: 30000 })
      : await api("/api/peer-stop", { method: "POST", headers: { "Content-Type": "application/json" },
                                      body: JSON.stringify({ sid: room.sid }), timeout: 30000 });
    if (!here()) return;
    if (run && !run.peer) say("已請它停下");
    else if (r && r.ok === false) say(r.error || "停不下來", true);
    else if (r && r.stopped) say("已停止電腦那邊這一輪，跑到一半的指令也一起停掉了（跟在電腦上按停止一樣；原本就在背景跑的工作不受影響）。");
  } catch (e) {
    if (here()) say("停不下來：" + e.message, true);
  } finally { if (tok === stopTok) btn.disabled = false; }
};

/* ---------- 輸入框 ---------- */
function autoGrow() {
  inputEl.style.height = "auto";
  inputEl.style.height = Math.min(inputEl.scrollHeight, 132) + "px";
  updateInterruptChip();   // 每次輸入框內容變動都會經過這裡（打字、送出後清空、還原草稿）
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
