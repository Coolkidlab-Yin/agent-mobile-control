import type { EngineInterface, PermissionRequestDecision, Register } from 'claude-code'

// 手機聊天室（claude-chat）的授權卡 mod：桌面對話要你按「允許／拒絕」或回答選擇題時，
// 同一題同時送到手機（POST /api/perm），手機按了就把答案交給確認框；桌面先按也行，誰先算誰。
//
// 取代 settings.json 的 PermissionRequest hook（perm-bridge.js），比它多知道一件事：
// 桌面先按時引擎會中止這個 hook（next.signal），mod 當場告訴伺服器「桌面答了」，手機卡片馬上收掉，
// 不用等伺服器翻 jsonl 對帳（那條對帳仍在，當中止沒觸發時的備援）。
//
// 鏈的順序是 [managed 設定 hook, ...mods, 其他設定 hook]：這裡接手就不呼叫 next，perm-bridge.js 不會再開第二張卡；
// 這個 hook 出錯（丟例外、超出預算）時引擎改跑底下的 perm-bridge.js，等於自動退回舊做法。
// 伺服器起的手機 -p 對話（環境有 CLAUDE_CHAT_RUN_ID）不歸這裡：那條由 --settings 的 PreToolUse 處理。
//
// 有人操作的對話（桌面 App、互動式終端機）不分工具都開卡：這個事件只在確認框真的要跳時才來，電腦跳了什麼手機就該收到什麼。
// 以前只接 Bash／選擇題（照 settings.json 的 matcher），Edit、Write、WebFetch、外掛工具、核准計畫…只跳在電腦上，
// 手機只看到工具一直轉圈。settings.json 那條 perm-bridge.js 的 matcher 不動：它只是這裡出錯時的備援。
// 沒人看著的 claude -p（排程、腳本）維持舊範圍：它們沒有框可按，以前其他工具當場被拒、工作繼續跑完；
// 改成也開卡的話會停在半路等手機（最長一天）。分辨靠 CLAUDE_CODE_ENTRYPOINT（CLI 2.1.335 的行為）：
// 桌面 App 啟動時帶 claude-desktop；互動式終端機 CLI 自己填 cli；-p 沒帶時 CLI 填 sdk-cli（帶 cli 也改成 sdk-cli）。
// 桌面對話的 Bash 裡再起的 claude -p 會繼承 claude-desktop，所以 claude-desktop 還要沒有 CLAUDE_CODE_CHILD_SESSION
// （CLI 給它起的子行程才有；CLI 自己判斷「有沒有人顧」也是這樣看）。其他值、拿不到 → 當沒人看著（保守那邊）。
const ALWAYS = new Set(['Bash', 'AskUserQuestion'])   // 沒人看著時也接的（與 settings.json 原本的 matcher 相同）
// 只回允許／拒絕，不帶 updatedPermissions（「之後都允許」會擴大權限，沒人要）。
// 伺服器那邊每輪長輪詢約 20 秒。perm-bridge.js 被設定檔 hook 的 600 秒逾時卡在 9.5 分鐘，
// 手機離開十分鐘卡片就沒了；mod 等 $.http.fetch 不算預算，等多久都行。
// 桌面的確認框沒有時限，這裡也不該有：原本等 55 分鐘，使用者離開超過一小時回來，桌面還在問、手機的卡早被收掉。
// 一天只是給沒人理的確認框一個收尾；伺服器那邊卡片的存活上限（perm.PERM_TTL）要比這裡長。
const WAIT_TOTAL_MS = 24 * 60 * 60 * 1000
// 伺服器重啟（restart-server.cmd 約 3-5 秒）時輪詢會連不上：睡一下再問，卡片重啟後會從 state.sqlite 載回來。
// $.clock.sleep 算在 hook 的 10 秒預算裡（$.http.fetch 不算），所以一張卡總共最多睡這麼久，睡滿就跟以前一樣放棄。
const RETRY_SLEEP_MS = 1000
const RETRY_SLEEP_MAX_MS = 7000

type Json = Record<string, unknown>

async function call($: EngineInterface, base: string, path: string, body?: Json): Promise<Json | null> {
  const r = await $.http.fetch(base + path, body === undefined ? undefined : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!r.ok) return null
  try {
    return JSON.parse(r.text) as Json
  } catch {
    return null
  }
}

// 選擇題按「跳過」時告訴模型的話；perm-bridge.js 有同一句，兩邊要一致
export const SKIP_MESSAGE =
  '使用者跳過了這題，等於沒有回答、也沒有同意。需要本人同意的動作不要做，說明停在哪裡；不需要同意的部分自行判斷繼續，不要重問同一題。'

/** 伺服器的答案 → 確認框的決定（與 perm-bridge.js 的 permissionRequest 同一套文字）。 */
export function toDecision(tool: string, input: Json, d: Json): PermissionRequestDecision {
  if (tool === 'AskUserQuestion') {
    // 桌面 app 回答選擇題的方式是在確認框裡把 answers 回填進工具輸入；手機答案走同一條
    if (d.decision !== 'allow') {
      // 跳過＝沒回答也沒同意：以前只說「自行判斷後繼續」，模型會把需要同意的動作也當成可以做
      return { behavior: 'deny', message: SKIP_MESSAGE }
    }
    const answers: Record<string, string> = { ...((d.answers as Record<string, string>) || {}) }
    const free = String(d.free_text || '').trim()
    const qs = Array.isArray(input.questions) ? (input.questions as Array<{ question?: string }>) : []
    if (free) for (const q of qs) if (q.question && !answers[q.question]) answers[q.question] = free
    return { behavior: 'allow', updatedInput: { ...input, answers } }
  }
  // 核准計畫要把原本的輸入帶回去：CLI 對「確認框本身就是作答介面」的工具，hook 光回 allow 不算數，
  // 桌面的框會一直掛著、手機卻顯示已核准（獨立行程實測；帶 updatedInput 後才收框、模式切出 plan）。
  // 一般工具不帶：Write 實測光 allow 就生效，帶了反而會讓 CLI 再檢查一次輸入
  if (d.decision === 'allow') return tool === 'ExitPlanMode' ? { behavior: 'allow', updatedInput: input } : { behavior: 'allow' }
  if (tool === 'ExitPlanMode') {
    return { behavior: 'deny', message: '使用者在手機上沒有核准這份計畫。先不要開始照計畫動手；說明計畫重點後停下來，等本人說要改哪裡。' }
  }
  return { behavior: 'deny', message: '使用者在手機上拒絕了這個動作。不要重試同一個動作；換個做法或說明原因後停下來。' }
}

export const register: Register = (on) => {
  on('classic.PermissionRequest', async ($, e, next) => {
    if (await $.env.get('CLAUDE_CHAT_RUN_ID')) return next(e)
    const entry = await $.env.get('CLAUDE_CODE_ENTRYPOINT')
    const attended = entry === 'cli' || (entry === 'claude-desktop' && !(await $.env.get('CLAUDE_CODE_CHILD_SESSION')))
    if (!attended && !ALWAYS.has(e.tool_name)) return next(e)
    const base = 'http://127.0.0.1:' + ((await $.env.get('CLAUDE_CHAT_PORT')) || '8899')
    const input = (e.tool_input && typeof e.tool_input === 'object' ? e.tool_input : {}) as Json

    let permId: string | undefined
    try {
      const d = await call($, base, '/api/perm', {
        session_id: e.session_id, cwd: e.cwd, tool_name: e.tool_name, tool_input: input,
        reason: '', event: 'PermissionRequest', source: 'mod',   // source：分得出是 mod 還是 perm-bridge.js 開的卡
        attended,   // 卡片上「桌面也跳了同一個框」只在有人操作的對話才屬實
      })
      permId = d?.perm_id as string | undefined
    } catch {
      // 伺服器沒開：往下交給 perm-bridge.js（它也會連不上、安靜退出），確認框照常
    }
    if (!permId) return next(e)

    // 桌面先按、使用者中斷、上層 hook 先定案 → signal 中止。跟每一輪輪詢賽跑，不必等那輪 20 秒跑完。
    const aborted = new Promise<'aborted'>((resolve) => {
      if (next.signal.aborted) resolve('aborted')
      else next.signal.addEventListener('abort', () => resolve('aborted'), { once: true })
    })
    const deadline = (await $.clock.now()) + WAIT_TOTAL_MS
    let slept = 0
    while ((await $.clock.now()) < deadline) {
      let d: Json | 'aborted' | null
      try {
        d = await Promise.race([call($, base, '/api/perm/' + permId), aborted])
      } catch {
        // 連不上（伺服器正在重啟）：已經開過卡，不往下交（否則 perm-bridge.js 會再開一張）；睡一下再問，睡滿就放棄，確認框照常
        if (slept >= RETRY_SLEEP_MAX_MS) return {}
        slept += RETRY_SLEEP_MS
        try {
          await $.clock.sleep(RETRY_SLEEP_MS, { signal: next.signal })
        } catch {
          // 桌面先按了：下一輪由 aborted 收尾
        }
        continue
      }
      if (d === 'aborted') {
        try {
          await call($, base, '/api/perm/' + permId + '/answer', { decision: 'ask', by: 'desktop' })
        } catch {
          // 伺服器不在：沒人輪詢的卡手機自己會收掉（waiter_gone）
        }
        return {}
      }
      if (!d) return {}                       // 卡片不見了（伺服器重啟又沒載回、或過期）：不留意見，確認框照常
      if (d.decision === 'allow' || d.decision === 'deny') return { decision: toDecision(e.tool_name, input, d) }
      if (d.decision === 'ask') return {}     // 桌面已答（伺服器對帳發現）或卡片被改回桌面自己問
    }
    try {
      await call($, base, '/api/perm/' + permId + '/answer', { decision: 'ask', by: 'timeout' })
    } catch {
      // 同上
    }
    return {}
  })
}
