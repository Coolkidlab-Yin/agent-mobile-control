/* claude-chat 前端 — sheets：底部面板：開新聊天室、API key、房間模型／力度、額度與用量、設定
   拆自 app.js；瀏覽器拿到的 /static/app.js 是伺服器把 static/js/ 依序接起來的（順序見 api.py 的 JS_PARTS）。 */
"use strict";

/* ---------- 新聊天室：先選 AI，再選專案 ---------- */
let engines = [];

$("#btn-new").onclick = async () => {
  const sheet = $("#sheet-engine");
  sheet.classList.remove("hidden");
  const box = $("#engine-list");
  box.innerHTML = '<div class="empty-hint">載入中…</div>';
  try {
    const data = await api("/api/engines");
    engines = data.engines;
    box.innerHTML = "";
    for (const e of engines) {
      const usable = e.kind === "cli" ? e.ready : e.has_key;
      const el = document.createElement("div");
      el.className = "project-item" + (usable ? "" : " dim");
      el.innerHTML = '<div class="e-icon">' + esc(e.icon) + "</div>" +
        '<div><div class="p-name">' + esc(e.label) +
        (usable ? "" : '<span class="tag" style="margin-left:6px">未設定</span>') + "</div>" +
        '<div class="p-path">' + esc(e.note) + "</div></div>";
      el.onclick = () => {
        if (!usable) {
          sheet.classList.add("hidden");
          alert(e.kind === "cli" ? "這台電腦沒有安裝 " + e.label
            : "先到「設定 → 其他 AI」貼上 " + e.label + " 的 API key");
          return;
        }
        sheet.classList.add("hidden");
        if (e.kind === "api") {
          openRoom({ slug: null, sid: null, engine: e.id, title: "新聊天室",
                     project: "", project_name: e.label });
        } else {
          pickProject(e.id);
        }
      };
      box.appendChild(el);
    }
  } catch (e) {
    box.innerHTML = '<div class="empty-hint">' + esc(e.message) + "</div>";
  }
};

async function pickProject(engineId) {
  const sheet = $("#sheet-new");
  sheet.classList.remove("hidden");
  const box = $("#project-list");
  box.innerHTML = '<div class="empty-hint">載入中…</div>';
  try {
    const data = await api("/api/projects");
    box.innerHTML = "";
    for (const p of data.projects) {
      const el = document.createElement("div");
      el.className = "project-item";
      el.innerHTML = '<div><div class="p-name">' + esc(p.name) + '</div>' +
        '<div class="p-path">' + esc(p.path) + "</div></div>";
      el.onclick = () => {
        sheet.classList.add("hidden");
        openRoom({ slug: null, sid: null, engine: engineId, title: "新聊天室",
                   project: p.path, project_name: p.name });
      };
      box.appendChild(el);
    }
  } catch (e) {
    box.innerHTML = '<div class="empty-hint">' + esc(e.message) + "</div>";
  }
}

/* ---------- 其他 AI 的 API key ---------- */
let keysLoaded = false;

async function renderKeys() {
  const box = $("#keys-panel");
  box.innerHTML = '<div class="empty-hint">載入中…</div>';
  try {
    const data = await api("/api/engines");
    engines = data.engines;
    box.innerHTML = "";
    for (const e of engines.filter((x) => x.kind === "api")) {
      const row = document.createElement("div");
      row.className = "key-row";
      row.innerHTML =
        '<div class="key-head">' + esc(e.icon) + " " + esc(e.label) +
        (e.has_key ? '<span class="tag live">已設定</span>' : '<span class="tag">未設定</span>') + "</div>" +
        '<input class="key-in" type="password" placeholder="' +
        (e.has_key ? "已存好，要換再貼新的" : "貼上 API key") + '" autocomplete="off">' +
        '<input class="model-in" type="text" placeholder="型號" value="' + esc(e.model) + '">' +
        '<div class="key-btns"><button class="key-save">存起來</button>' +
        (e.has_key ? '<button class="key-clear">清除</button>' : "") + "</div>";
      const keyIn = row.querySelector(".key-in");
      const modelIn = row.querySelector(".model-in");
      row.querySelector(".key-save").onclick = async () => {
        try {
          await api("/api/engines/" + e.id + "/key", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key: keyIn.value || null, model: modelIn.value }),
          });
          keyIn.value = "";
          renderKeys();
        } catch (err) { alert("存不起來：" + err.message); }
      };
      const clr = row.querySelector(".key-clear");
      if (clr) clr.onclick = async () => {
        if (!confirm("清除 " + e.label + " 的 API key？")) return;
        await api("/api/engines/" + e.id + "/key", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key: "" }),
        });
        renderKeys();
      };
      box.appendChild(row);
    }
  } catch (e) {
    box.innerHTML = '<div class="empty-hint">' + esc(e.message) + "</div>";
  }
}

$("#keys-toggle").onclick = () => {
  const panel = $("#keys-panel");
  const closed = panel.classList.toggle("hidden");
  $("#keys-toggle").textContent = "Grok / Gemini / ChatGPT / DeepSeek… " + (closed ? "▾" : "▴");
  if (!closed && !keysLoaded) { keysLoaded = true; renderKeys(); }
};

/* ---------- 聊天室內調模型/力度 ---------- */
// 手機自己起的回合：選的是手機這邊的偏好，下一句帶給 CLI。
// 電腦上開著的對話（peer）：回覆由電腦那邊產生，手機的偏好管不到它——選了就直接請那個對話換（/api/peer-set），
// 換成功才記下來、按鈕才亮，沒換成就維持原樣並說明原因。
// 手機讀不到電腦那邊目前用哪個模型，所以 peer 模式亮的只有「這個電腦行程上、從手機換成功過的那一顆」
//（紀錄帶著行程啟動時間；電腦把對話重開後舊紀錄就不算）。沒換過就一顆都不亮，不拿手機自己的偏好充數。
const ROOM_NOTE = "「預設」= 用設定頁裡的全域選擇。從下一句開始生效。";
const ROOM_NOTE_PEER = "這個對話在電腦上開著：在這裡選，會直接換掉電腦那邊這個對話的模型／思考力度，下一句開始生效。" +
  "亮著的是電腦那邊目前用的（看它最近一次回覆用的是哪個；剛從手機換過、它還沒回下一句時，先亮你換成的）。" +
  "電腦畫面上顯示的模型名稱不會跟著變；那個對話在電腦上被重新啟動後會回到電腦記的設定。";
let roomSetBusy = false;   // 換的請求還在路上（最多等電腦 20 秒）：不收新的點擊，免得兩個請求誰先回來不一定
$("#btn-room").onclick = async () => {
  if (!current) return;
  const room = current;
  // 還在同一個聊天室嗎（離開再回來 current 會是新物件，所以有 sid 就比 sid）
  const here = () => !!current && (current === room || (!!room.sid && current.sid === room.sid));
  let peer = null;   // null＝手機自己的回合；{ready, started}＝電腦上開著
  const note = $("#room-note");
  const say = (text, bad) => { note.textContent = text; note.classList.toggle("err", !!bad); };
  say(ROOM_NOTE);
  $("#sheet-room").classList.remove("hidden");
  const lit = (kind) => {
    if (!peer) return roomOv(kind) || "default";
    // 有電腦那邊現況就照它亮（認不得的模型一顆都不亮），沒有才退回手機換過的紀錄
    if (here() && current._desk && current._desk.live && current._desk.started === peer.started) return deskPick(kind);
    try {
      const rec = JSON.parse(localStorage.getItem(peerRecKey(kind, room.sid)) || "null");
      return rec && rec.started === peer.started ? rec.v : null;
    } catch (e) { return null; }
  };
  const sync = {};
  // 先問伺服器這個對話是不是在電腦上開著；點選項的處理一律等這個答案，免得還沒查完就當成手機自己的回合
  const settled = !room.sid ? Promise.resolve() : api("/api/peer-settings/" + encodeURIComponent(room.sid))
    .then((s) => {
      if (!here() || !s.live) return;
      peer = s;
      say(ROOM_NOTE_PEER);
      sync.model();
      sync.effort();
    })
    .catch(() => { /* 查不到就當手機自己的回合，照舊 */ });
  const pick = (kind) => async (v) => {
    await settled;
    if (!here()) return;
    if (!peer) { setRoomOv(kind, v); updateRoomBtn(); sync[kind](); return; }
    if (v === "default") { say("電腦上開著的對話沒有「預設」可選：直接點要換成哪一個。"); return; }
    if (!peer.ready) {
      say("這個對話是在小外掛更新前打開的，把它關掉重開就可以。", true);
      return;
    }
    if (roomSetBusy) return;
    roomSetBusy = true;
    say("正在請電腦那邊換…");
    try {
      const r = await api("/api/peer-set", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sid: room.sid, [kind]: v }),
        timeout: 40000,   // 伺服器最多等電腦那邊 20 秒
      });
      if (r.ok) {
        // 先照 sid 記下來（就算人已經離開這個聊天室，電腦那邊也真的換了），再決定要不要動畫面
        // seen：換的當下紀錄檔最後一筆回覆的時間，之後有更新的回覆就改信紀錄檔（見 state.js 的 deskPick）
        const seen = (room._desk && room._desk.at) || 0;
        localStorage.setItem(peerRecKey(kind, room.sid), JSON.stringify({ v, started: peer.started, seen }));
        localStorage.setItem("cc-room-" + kind + ":" + room.sid, v);   // 電腦關掉後手機自己接手時沿用
      }
      if (!here()) return;
      if (!r.ok) { say("沒換成：" + r.results.map((x) => x.text).join("；"), true); return; }
      setDesk(current._desk);   // 標題下那排小字跟著換（setDesk 會順便更新按鈕）
      sync[kind]();
      say(r.pending ? "已送到。那個對話正在忙，等它這一輪跑完就會換。"
        : "換好了，電腦那邊下一句開始用。（" + r.results.map((x) => x.text).join("；") + "）");
    } catch (e) {
      if (here()) say("沒換成：" + e.message, true);
    } finally {
      roomSetBusy = false;
    }
  };
  sync.model = bindSeg("#seg-room-model", () => lit("model"), pick("model"));
  sync.effort = bindSeg("#seg-room-effort", () => lit("effort"), pick("effort"));
};

async function loadLimits() {
  const box = $("#limits-box");
  box.textContent = "查詢額度中…";
  try {
    const u = await api("/api/limits");
    if (!u.ok) { box.textContent = "額度查不到：" + u.error; return; }
    let html = "";
    for (const l of u.limits) {
      const cls = l.percent >= 80 ? "hot" : l.percent >= 50 ? "warn" : "";
      html += '<div class="lim-row"><div class="lim-top"><span class="l-name">' + esc(l.label) +
        '</span><span class="l-val">' + l.percent + "%" + (l.resets_at ? " · " + fmtReset(l.resets_at) : "") +
        '</span></div><div class="lim-track"><i class="' + cls + '" style="width:' +
        Math.min(100, l.percent) + '%"></i></div></div>';
    }
    if (u.credits) {
      html += '<div class="usage-row" style="margin-top:6px"><span class="u-k">加購額度</span><span class="u-v">$' +
        u.credits.used.toFixed(2) + " / $" + u.credits.limit.toFixed(2) + "</span></div>";
    }
    box.innerHTML = html || "沒有額度資料";
  } catch (e) {
    box.textContent = "額度查不到：" + e.message;
  }
}

async function loadUsage() {
  const box = $("#usage-box");
  box.textContent = "統計 token 中…（第一次會多花幾秒）";
  try {
    const u = await api("/api/usage");
    const row = (k, v) => '<div class="usage-row"><span class="u-k">' + esc(k) + '</span><span class="u-v">' + esc(v) + "</span></div>";
    const line = (d) => "回 " + d.msgs + " 次 · 輸入 " + fmtTok(d.in) + " · 輸出 " + fmtTok(d.out) + " · 快取 " + fmtTok(d.cache_read);
    let html = row("今天", line(u.today)) + row("近 7 天", line(u.window));
    const models = Object.entries(u.models).slice(0, 5);
    if (models.length) {
      html += '<div class="usage-sub">';
      for (const [name, d] of models) html += row(name, line(d));
      html += "</div>";
    }
    box.innerHTML = html;
  } catch (e) {
    box.textContent = "統計不出來：" + e.message;
  }
}

let usageLoaded = false;
$("#usage-toggle").onclick = () => {
  const panel = $("#usage-panel");
  const open = panel.classList.toggle("hidden");
  $("#usage-toggle").textContent = "額度百分比＋token 統計 " + (open ? "▾" : "▴");
  if (!open && !usageLoaded) {
    usageLoaded = true;
    loadLimits();
    loadUsage();
  } else if (!open) {
    loadLimits();
  }
};

/* ---------- 設定 ---------- */
$("#btn-settings").onclick = async () => {
  $("#sheet-settings").classList.remove("hidden");
  const bindRadios = (name, getter, key) => {
    document.querySelectorAll('input[name="' + name + '"]').forEach((r) => {
      r.checked = r.value === getter();
      r.onchange = () => localStorage.setItem(key, r.value);
    });
  };
  bindRadios("mode", mode, "cc-mode");
  bindRadios("model", modelPick, "cc-model");
  bindRadios("effort", effortPick, "cc-effort");
  bindSeg("#seg-theme", themePick, (v) => { localStorage.setItem("cc-theme", v); applyTheme(); });
  const chk = $("#chk-all");
  chk.checked = showAll();
  chk.onchange = () => {
    localStorage.setItem("cc-show-all", chk.checked ? "1" : "0");
    loadRooms();
  };
  // 真機上版面沒鋪滿時，截這一行就知道是哪一種狀況；「補到螢幕最底」只在用得上的時候才出現
  let growShown = false;   // 這次開面板時看得到，就一直留到面板關掉：取消勾選的當下這一列不會從手指底下消失
  const showLayout = () => {
    const L = layoutInfo();
    const on = document.documentElement.classList.contains("short");   // 印 <html> 實際掛的，不是剛剛重量的
    $("#layout-line").textContent = `版面 ${L.w}×${L.h} · 螢幕 ${L.sw}×${L.sh} · 安全區 上 ${L.top} 下 ${L.bottom} · lvh ${L.lvh} · ` +
      (L.app ? "主畫面 App" : "瀏覽器分頁") + (on ? " · 版面比螢幕短，已補償" : "") +
      (L.short !== on ? (L.short ? " · 量到短版面但未補償" : " · 已補償但現在量不到短版面") : "") +
      (document.documentElement.classList.contains("grow") ? " · 補到底：開" : "");
    growShown = growShown || L.short || L.fill;
    $("#grow-opt").classList.toggle("hidden", !growShown);
    if (L.short !== on) fitLayout();   // 先把不一致印出來當證據，再校正
  };
  const grow = $("#chk-grow");
  grow.checked = growOn();
  grow.onchange = () => {
    localStorage.setItem("cc-fill", grow.checked ? "1" : "0");
    fitLayout();
    showLayout();
    setTimeout(showLayout, 1200);   // 版面放大是幾百毫秒後的事，等它定下來再印一次數字
  };
  showLayout();
  try {
    const h = await api("/api/health");
    serverInfo = h;
    $("#health-line").textContent = "伺服器正常 · " + h.claude +
      (h.desktop_app ? " · 桌面 App：有" + (h.desktop_registry ? "（登錄檔已對上）" : "") : " · 桌面 App：沒裝");
    $("#desktop-sync-opts").classList.toggle("hidden", !h.desktop_app);
    document.querySelectorAll('input[name="dsync"]').forEach((r) => {
      r.checked = r.value === h.desktop_sync;
      r.onchange = async () => {
        try {
          const d = await api("/api/settings", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ desktop_sync: r.value }),
          });
          serverInfo.desktop_sync = d.desktop_sync;
        } catch (e) { sysNote("設定沒存成功：" + e.message, true); }
      };
    });
  } catch (e) {
    $("#health-line").textContent = "伺服器連不上：" + e.message;
  }
};

document.querySelectorAll("[data-close]").forEach((b) => {
  b.onclick = () => $("#" + b.dataset.close).classList.add("hidden");
});
document.querySelectorAll(".sheet-mask").forEach((m) => {
  m.addEventListener("click", (e) => { if (e.target === m) m.classList.add("hidden"); });
});

/* ---------- 面板往下滑關閉 ----------
   設定面板很長，關閉鈕在最底下，得捲到底才按得到；原生 app 的底部面板都是往下一拉就收。
   只在面板捲到最頂時接手（捲到一半往下滑是要看上面的內容，讓它自己捲）；
   跟手、放開超過門檻或甩得夠快就關，不然彈回。邏輯跟對話頁的右滑返回同一套，只是換成直向。 */
(function sheetSwipeDown() {
  document.querySelectorAll(".sheet-mask").forEach((mask) => {
    const sheet = mask.querySelector(".sheet");
    if (!sheet) return;
    let x0 = 0, y0 = 0, dy = 0, mode = "off";   // off=不處理, wait=還沒判方向, drag=跟手中
    let py = 0, pt = 0, vel = 0;
    sheet.addEventListener("touchstart", (e) => {
      mode = "off";
      if (e.touches.length !== 1 || sheet.scrollTop > 0) return;
      if (e.target.closest("input[type=range], select, textarea")) return;
      x0 = e.touches[0].clientX; y0 = py = e.touches[0].clientY; pt = Date.now(); dy = 0; vel = 0;
      mode = "wait";
    }, { passive: true });
    sheet.addEventListener("touchmove", (e) => {
      if (mode === "off") return;
      const ddx = e.touches[0].clientX - x0, ddy = e.touches[0].clientY - y0;
      if (mode === "wait") {
        if (Math.abs(ddx) < 10 && Math.abs(ddy) < 10) return;
        if (!(ddy > 0 && ddy > Math.abs(ddx) * 1.2)) { mode = "off"; return; }   // 往上是要捲內容，橫向是在選字
        mode = "drag";
        sheet.style.transition = "none";
      }
      e.preventDefault();
      const y = e.touches[0].clientY, now = Date.now();
      if (now > pt) { vel = 0.7 * (y - py) / (now - pt) + 0.3 * vel; py = y; pt = now; }
      dy = Math.max(0, ddy);
      sheet.style.transform = "translateY(" + dy + "px)";
    }, { passive: false });
    function end() {
      if (mode !== "drag") { mode = "off"; return; }
      mode = "off";
      const fast = dy > 40 && vel > 0.5 && Date.now() - pt < 100;   // 停在半路再放開不算甩
      const leave = dy > Math.min(140, sheet.clientHeight / 3) || fast;
      sheet.style.transition = "";
      sheet.style.transform = "";
      if (leave) mask.classList.add("hidden");
    }
    sheet.addEventListener("touchend", end);
    sheet.addEventListener("touchcancel", end);
  });
})();
