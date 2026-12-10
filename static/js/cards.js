/* claude-chat 前端 — cards：選項卡與授權卡（AskUserQuestion、先問我模式、桌面確認框）
   拆自 app.js；瀏覽器拿到的 /static/app.js 是伺服器把 static/js/ 依序接起來的（順序見 api.py 的 JS_PARTS）。 */
"use strict";

/* ---------- AskUserQuestion 選項卡 ---------- */
function renderAskCard(it, parent) {
  const card = buildAskCard(it.questions, icon("help") + "它想問你", (answers, freeText, skipped) => {
    postCard(card, "/api/ask/" + it.ask_id + "/answer",
      { answers: answers || {}, free_text: freeText || "", skipped: !!skipped },
      () => lockAskCard(it.ask_id, skipped ? "（已跳過）" : null));
  });
  card.dataset.askId = it.ask_id;
  (parent || msgsEl).appendChild(card);
}

/* 選項卡本體：questions 依 AskUserQuestion 格式；submit(answers, freeText, skipped) */
function buildAskCard(questions, head, submit) {
  const card = document.createElement("div");
  card.className = "msg ai ask-card";
  // 只有一題、單選：一按就送，選項右邊畫箭頭不畫圓圈（圓圈看起來像「先選再按送出」）
  if ((questions || []).length === 1 && !questions[0].multiSelect) card.classList.add("ask-instant");
  const picked = {};   // question -> Set(labels)

  let html = '<div class="ask-head">' + head + "</div>";
  for (const q of questions || []) {
    const multi = !!q.multiSelect;
    html += '<div class="ask-q" data-q="' + esc(q.question) + '" data-multi="' + (multi ? 1 : 0) + '">';
    if (q.header) html += '<div class="ask-tag">' + esc(q.header) + "</div>";
    html += '<div class="ask-question">' + esc(q.question) + "</div>";
    for (const o of q.options || []) {
      html += '<button class="ask-opt" data-label="' + esc(o.label) + '">' +
        '<b>' + esc(o.label) + "</b>" +
        (o.description ? "<span>" + esc(o.description) + "</span>" : "") +
        "</button>";
    }
    if (multi) html += '<button class="ask-multi-ok">就選這些</button>';
    html += "</div>";
  }
  html += '<div class="ask-free"><input type="text" placeholder="或用打字回答…">' +
    '<button class="ask-send">送出文字</button></div>' +
    '<button class="ask-skip">跳過，讓它自己決定</button>';
  card.innerHTML = html;

  card.querySelectorAll(".ask-q").forEach((qEl) => {
    const qText = qEl.dataset.q;
    const multi = qEl.dataset.multi === "1";
    qEl.querySelectorAll(".ask-opt").forEach((btn) => {
      btn.onclick = () => {
        const label = btn.dataset.label;
        if (multi) {
          const set = picked[qText] = picked[qText] || new Set();
          if (set.has(label)) { set.delete(label); btn.classList.remove("on"); }
          else { set.add(label); btn.classList.add("on"); }
          return;
        }
        picked[qText] = new Set([label]);
        // 同一題換選：前一個的勾拿掉（多題卡、送出失敗解鎖後重按，不然會同時兩個勾）
        qEl.querySelectorAll(".ask-opt.on").forEach((o) => o.classList.remove("on"));
        btn.classList.add("on");
        // 單選題全部答完才送出
        const allQ = [...card.querySelectorAll(".ask-q")];
        if (allQ.every((x) => picked[x.dataset.q] && picked[x.dataset.q].size)) {
          const answers = {};
          for (const [k, v] of Object.entries(picked)) answers[k] = [...v].join("、");
          submit(answers, "", false);
        }
      };
    });
  });
  card.querySelectorAll(".ask-multi-ok").forEach((btn) => {
    btn.onclick = () => {
      const answers = {};
      for (const [k, v] of Object.entries(picked)) answers[k] = [...v].join("、");
      submit(answers, "", false);
    };
  });
  card.querySelector(".ask-send").onclick = () => {
    const v = card.querySelector(".ask-free input").value.trim();
    if (!v) return;
    const answers = {};
    for (const [k, s] of Object.entries(picked)) answers[k] = [...s].join("、");
    submit(answers, v, false);
  };
  card.querySelector(".ask-skip").onclick = () => submit({}, "", true);
  return card;
}

function lockAskCard(askId, note) {
  // 同一張卡可能同時在對話頁和「一次清完」抽屜裡，兩邊都鎖
  document.querySelectorAll('.ask-card[data-ask-id="' + askId + '"]').forEach((card) => lockCard(card, note));
}

/* 卡片送出：先標「送出中…」、按鈕先鎖住；伺服器收到才鎖成最終狀態，沒送到就解鎖讓人再按。
   以前是先畫成「已允許」再送、失敗吞掉：斷網時按了允許，伺服器沒收到，agent 一直卡著等。 */
function cardStatus(card, text, isErr) {
  let n = card.querySelector(".card-status");
  if (!text) { if (n) n.remove(); return; }
  if (!n) { n = document.createElement("div"); card.appendChild(n); }
  n.className = "ask-note card-status" + (isErr ? " err" : "");
  n.textContent = text;
}
function postCard(card, url, body, onOk) {
  cardStatus(card, "送出中…");
  card.querySelectorAll("button, input").forEach((el) => { el.disabled = true; });
  api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then(() => { cardStatus(card, null); onOk(); })
    .catch((e) => {
      if (card.classList.contains("done")) return;   // 等的時候桌面或事件流已經答掉了
      card.querySelectorAll("button, input").forEach((el) => { el.disabled = false; });
      cardStatus(card, "沒送到，再按一次（" + e.message + "）", true);
    });
}

function lockCard(card, note) {
  if (card.classList.contains("done")) return;
  cardStatus(card, null);
  card.classList.add("done");
  card.querySelectorAll("button, input").forEach((el) => { el.disabled = true; });
  if (note) {
    const n = document.createElement("div");
    n.className = "ask-note";
    n.textContent = note;
    card.appendChild(n);
  }
}

/* ---------- 逐項授權卡（先問我模式／危險指令，桌面 session 的也會出現在這） ---------- */
function permNote(decision, by, tool) {
  // 沒人看著的 claude -p 等滿 24 小時：那種對話沒有桌面的框，不能說「改由桌面處理」（伺服器記成 expired）
  if (by === "expired") return tool === "AskUserQuestion" ? "太久沒有人答，這題已經放掉了" : "太久沒有人按，這題已經放掉了";
  if (tool === "AskUserQuestion") {
    if (by === "desktop") return "已在桌面回答了";
    if (by === "timeout" || decision === "ask") return "太久沒人答，改由桌面 App 自己問";
    return decision === "deny" ? "（已跳過）" : "已回答";
  }
  const who = by === "desktop" ? "已在桌面按了：" : by === "timeout" ? "沒人按，改由桌面 App 自己問：" : "";
  const plan = tool === "ExitPlanMode";
  if (decision === "allow_all") return "已允許（之後不再問）";
  if (decision === "allow") return who + (plan ? "已核准計畫" : "已允許");
  if (decision === "deny") return who + (plan ? "先不核准" : "已拒絕");
  // 授權卡 mod 在桌面先按時只知道「桌面處理了」，不知道按了允許還是拒絕（mods/perm）
  if (decision === "ask") return by === "desktop" ? "已在桌面處理了" : "太久沒人按，改由桌面 App 的確認框處理";
  return who || null;
}

function renderPermCard(it, parent) {
  if (it.tool === "AskUserQuestion" && it.questions) {
    // 桌面正在跑的對話問選擇題：答案走授權通道回填。「桌面也跳了」只在有人操作的對話才屬實（排程的 claude -p 沒有框）
    const both = it.attended ? "（桌面也跳了同一題，先答的算數）" : "";
    const qc = buildAskCard(it.questions, icon("help") + "桌面的對話想問你" + both, (answers, freeText, skipped) => {
      postCard(qc, "/api/perm/" + it.perm_id + "/answer",
        { decision: skipped ? "deny" : "allow", answers: answers || {}, free_text: freeText || "" },
        () => lockPermCard(it.perm_id, skipped ? "（已跳過）" : "已回答"));
    });
    qc.classList.add("perm-card");
    qc.dataset.permId = it.perm_id;
    qc.dataset.src = it.source || "";
    (parent || msgsEl).appendChild(qc);
    return;
  }
  const card = document.createElement("div");
  card.className = "msg ai ask-card perm-card";
  card.dataset.permId = it.perm_id;
  card.dataset.src = it.source || "";
  const plan = it.tool === "ExitPlanMode";
  // 只在有人操作的對話（mod 判斷 attended）才屬實；排程、腳本的 claude -p 沒有框可按
  const both = it.source === "desktop" && it.attended ? "（桌面也跳了同一個框，先按的算數）" : "";
  const head = it.reason
    ? icon("alert") + (it.source === "desktop" ? "桌面正在跑的對話碰到危險指令，要放行嗎？" + both : "危險指令，要放行嗎？")
    : icon("lock") + (plan ? "它擬好計畫了，要照這個做嗎？" : "它想做這件事，可以嗎？") + both;
  // 內容全來自模型的工具輸入：一律 esc／textContent，不當 HTML
  card.innerHTML =
    '<div class="ask-head">' + head + "</div>" +
    (it.reason ? '<div class="perm-reason">' + esc(it.reason) + "</div>" : "") +
    '<div class="ask-tag">' + esc(it.label || it.tool || "工具") + "</div>" +
    (it.detail ? '<div class="ask-question">' + esc(it.detail) + "</div>" : "") +
    '<div class="perm-sections"></div>' +
    '<div class="perm-btns">' +
      '<button class="ask-opt perm-allow"><b>' + (plan ? "核准計畫" : "允許") + "</b></button>" +
      '<button class="ask-opt perm-deny"><b>' + (plan ? "先不要" : "拒絕") + "</b></button>" +
    "</div>" +
    (it.source === "desktop" ? "" : '<button class="ask-skip perm-all">這次工作剩下的全部允許（不再問）</button>');
  // 長內容（改了什麼、計畫全文、外掛工具的輸入）一段一段畫，太長就在框裡捲；重啟前落地的舊卡只有 preview
  const sections = it.sections && it.sections.length ? it.sections
    : it.preview && it.preview !== it.detail ? [{ label: "", text: it.preview }] : [];
  const box = card.querySelector(".perm-sections");
  // 有哪一段的中間被省略了：在最上面明講少了幾個字（省略那句本身埋在一萬五千字之後，不捲到看不到）。允許鍵照樣能按
  const cut = sections.reduce((n, s) => n + (Number(s.omitted) || 0), 0);
  if (cut) {
    const w = document.createElement("div");
    w.className = "perm-reason perm-cut";
    w.textContent = "內容太長：手機只顯示開頭和結尾，中間有 " + cut + " 字沒顯示。完整內容要到電腦上看。";
    card.querySelector(".ask-head").after(w);
  }
  for (const s of sections) {
    if (s.label) {
      const l = document.createElement("div");
      l.className = "perm-label";
      l.textContent = s.label;
      box.appendChild(l);
    }
    const pre = document.createElement("pre");
    pre.className = "perm-preview";
    pre.textContent = s.text;
    box.appendChild(pre);
  }
  const submit = (decision) => postCard(card, "/api/perm/" + it.perm_id + "/answer", { decision },
    () => lockPermCard(it.perm_id, permNote(decision, "phone", it.tool)));
  card.querySelector(".perm-allow").onclick = () => submit("allow");
  card.querySelector(".perm-deny").onclick = () => submit("deny");
  const allBtn = card.querySelector(".perm-all");
  if (allBtn) allBtn.onclick = () => submit("allow_all");
  (parent || msgsEl).appendChild(card);
}

function lockPermCard(permId, note) {
  document.querySelectorAll('.perm-card[data-perm-id="' + permId + '"]').forEach((card) => lockCard(card, note));
}

/* 房裡還開著、伺服器說已經沒人在等的桌面卡（電腦那邊逾時、對話關了、伺服器重啟、危險指令提醒過了 40 秒）：
   鎖起來寫明。不鎖的話房裡的「N 張卡在等你」一直算它，點開清卡抽屜卻是 0 張。
   只動桌面卡：手機自己工作的卡不在 open_perms 裡，不能拿它判斷 */
function lockStalePerms(openIds) {
  const open = new Set(openIds);
  msgsEl.querySelectorAll('.perm-card[data-src="desktop"]:not(.done)').forEach((card) => {
    if (!open.has(card.dataset.permId)) lockPermCard(card.dataset.permId, "這張已經沒人在等了，電腦那邊逾時或關掉了");
  });
}
