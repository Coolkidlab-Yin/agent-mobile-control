import type { EngineInterface, Register } from 'claude-code'

// 手機聊天室（claude-chat）的 mod。掛在每個 Claude Code 對話裡（桌面 app 與伺服器起的 -p 都會載）。
// 回報這幾件事：
//   turn.start / turn.complete → 伺服器知道這個對話「確認執行中」（比看 jsonl 有沒有在動準）
//   session.receive（手機直送的訊息抵達）→ 伺服器把等了 6 秒的回條標成「已送達」
//   這個對話當下的權限模式（每筆回報都帶；開場與換模式時另外報一次）→ 伺服器照它宣告直送的類別。
//     Claude Code 的規則：直送宣告的類別（bypass／prompting）跟收件對話不同，訊息會被扣住等核准、沒人理就作廢，
//     手機看起來就是「送出了卻沒出現」。宣告得對，手機那句才會跟在電腦上打字一樣馬上進對話。
//   萬一還是對不上（伺服器剛重啟、還不知道模式）：這裡當場擋下那句、回報真正的模式，伺服器馬上改類別重送。
//     擋下而不是放它被扣住，是因為扣住的訊息撤不回、之後換模式還會自己補跑（跟重送的那句變成跑兩次）。
// 另外替本人做一件事：手機要換這個對話的模型／思考力度時，伺服器送來一封只含票號的直送，
//   這裡攔下、向伺服器領票、代跑 /model 或 /effort、把結果回報。細節見 claude_chat/peer.py 的 CTL 那段。
// 手機按停止也走同一種票：票裡是 stop，這裡先把主對話正在前景跑的 shell 指令停掉、再中止那一輪，
//   等同本人在電腦上按停止。按停止之前就已經在背景的工作不碰。
// 伺服器沒開、埠不對、任何錯誤：安靜略過，對話照常。
// ponytail: 埠寫死 8899（與 claude_chat/config.py 的 PORT 一致）；要改成可設定再讀 options.userConfig。
const BASE = 'http://127.0.0.1:8899'

async function post($: EngineInterface, path: string, body: Record<string, unknown>): Promise<unknown> {
  try {
    const r = await $.http.fetch(BASE + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    return r.ok ? JSON.parse(r.text) : null
  } catch {
    return null   // 伺服器不在：不能影響對話
  }
}

// 引擎自己公布的權限模式（settings 的拼法：default、acceptEdits、bypassPermissions、plan…）；讀不到回空字串
const modeNow = async ($: EngineInterface): Promise<string> => {
  try {
    const r = (await $.state.get({ plugin: 'engine', key: 'mode' })) as { value?: unknown } | undefined
    return typeof r?.value === 'string' ? r.value : ''
  } catch {
    return ''
  }
}

// sid 每次現讀（async）：/clear 之後行程換了 session id，但不會再 fire session.start
const report = async ($: EngineInterface, body: Record<string, unknown>): Promise<unknown> =>
  post($, '/api/observe', { sid: await $.session.id(), ts: Date.now() / 1000, mode: await modeNow($), ...body })

// 手機那封直送在包裝上宣告的類別
const DECLARED = /<cross-session-message[^>]* from-mode="(bypass|prompting)"/

// 票號訊息＝包裝裡整段只有一個票號標籤。本人在一般訊息中間貼到同樣的字不算（前後還有別的字）
const TICKET = /<cross-session-message\b[^>]*>\s*<cc-control id="([0-9a-f]{32})"\/>\s*<\/cross-session-message>/
// 這個 mod 只肯代跑這兩個指令，參數只收模型代號／力度名稱會用到的字元；伺服器給別的一律不跑
const ALLOWED = new Set(['model', 'effort'])
const ARG = /^[A-Za-z0-9._\-[\]]{1,80}$/
// 主對話正在跑的那一輪的 id（turn.start 記下、turn.complete 清掉）。停止票只中止它：票裡不帶 id，伺服器指定不了別的
let mainTurn = ''
// 主對話裡正在前景跑的 shell 指令（最底下的 tool.call hook 握著、還沒回來的那些）。每一項是「叫它停」，
// 回傳的 promise 在那個指令真的收掉時完成。停止票只停這些：票來的那一刻不在這裡面的，一律不碰
const running = new Set<() => Promise<void>>()
// 被停掉的那次呼叫，模型（與畫面上那一格工具結果）讀到的字
const STOPPED = '手機按了停止：這個指令跑到一半被中止了（可能已經做了一部分）。先停下來，等本人說接下來怎麼做。'
// 等指令收掉最多幾毫秒就照樣中止回合。伺服器等這張票的回報有上限（peer.STOP_WAIT，test_peer 有一條測試釘住兩者的關係）
const CUT_WAIT = 2000
// 中止回合那一步平常 0.1 秒內回來。萬一一直不回來，不能讓下面的「停止處理中」永遠掛著（那個對話之後每個前景指令
// 都會被擋到重開為止）：等這麼久就照實回報失敗、解除旗標
const ABORT_WAIT = 5000
// 停止票正在處理（從叫停握著的指令到回合中止完成）：這段時間才開跑的前景 shell 指令直接不讓它跑。
// 不擋的話——同一則訊息的下一個指令、或指令賴著不走那 2 秒內模型又發的指令——會在回合中止時被引擎移到背景跑完、
// 跑完還叫醒對話，正是停止票要避免的事
let stopping = false

async function runTicket($: EngineInterface, id: string, sid: string, cmds: unknown): Promise<void> {
  // 先跟伺服器說「指令拿到了」：對話正忙時下面的指令要排隊，伺服器憑這個才敢跟手機說「已排隊」
  await post($, '/api/control/result', { id, sid, ack: true })
  const results: Array<Record<string, string>> = []
  for (const c of Array.isArray(cmds) ? cmds : []) {
    const [command, args] = Array.isArray(c) ? (c as unknown[]) : []
    if (command === 'stop' && args === '') {
      // 等同本人在電腦上按停止：先停正在前景跑的指令、等它收掉，再中止這一輪。順序不能反——用獨立行程量過：
      // 只呼叫 $.turn.abort 的話回合會結束，但跑到一半的指令被引擎移到背景繼續跑完，跑完還會叫醒對話、模型自己接著做。
      // 沒有回合在跑就什麼都不做，照實說（伺服器憑回報決定要不要走保底）
      stopping = true
      try {
        const cuts = [...running].map((cut) => cut())
        if (cuts.length) await Promise.race([Promise.all(cuts), $.clock.sleep(CUT_WAIT).catch(() => {})])
        const turnId = mainTurn
        if (turnId) {
          let hung = false
          // 計時自己出錯時不能算數（不然這場賽跑會搶在中止之前結束、把還沒中止的回合報成 aborted）：那就只等中止
          const timer = $.clock.sleep(ABORT_WAIT).then(() => { hung = true }, () => new Promise<void>(() => {}))
          await Promise.race([$.turn.abort({ turnId }), timer])
          if (hung) throw new Error('中止回合沒有回應')
        }
        results.push({ command, args, text: turnId ? 'aborted' : 'idle' })
      } catch (err) {
        results.push({ command, args, error: String(err) })
      } finally {
        stopping = false
      }
      continue
    }
    if (typeof command !== 'string' || typeof args !== 'string' || !ALLOWED.has(command) || !ARG.test(args)) {
      results.push({ command: String(command), args: String(args), error: 'mod 不代跑這個指令' })
      continue
    }
    try {
      // 等同本人打 /model、/effort：只改這個對話；對話正忙時引擎會排到它閒下來才跑
      const r = await $.command.run({ command, args })
      results.push({ command, args, text: r.text ?? '' })
    } catch (err) {
      results.push({ command, args, error: String(err) })
    }
  }
  await post($, '/api/control/result', { id, sid, results })
}

export const register: Register = (on) => {
  on('session.start', async ($, e, next) => {
    await report($, { kind: 'mode' })
    return next(e)
  })
  // 換權限模式（本人在電腦上切、模型進出 plan）：落地後引擎通知，馬上讓伺服器知道
  on('state.set', { plugin: 'engine', key: 'mode' }, async ($, e, next) => {
    const v = (e as { value?: unknown }).value
    await report($, { kind: 'mode', ...(typeof v === 'string' ? { mode: v } : {}) })
    return next(e)
  })
  // 子代理的回合（e.agentId）不算：它做完不代表這個對話停了，停止票要中止的也不是它
  on('turn.start', async ($, e, next) => {
    if (e.agentId !== undefined) return next(e)
    mainTurn = e.turnId
    await report($, { kind: 'turn.start', turnId: e.turnId })
    return next(e)
  })
  on('turn.complete', async ($, e, next) => {
    if (e.agentId !== undefined) return next(e)
    if (mainTurn === e.turnId) mainTurn = ''
    await report($, { kind: 'turn.complete', turnId: e.turnId, reason: e.reason })
    return next(e)
  })
  on('session.receive', async ($, e, next) => {
    // 只認手機聊天室直送的（伺服器登記的 peer 名字叫 phone）；別的 session 的訊息不關我們的事。
    // 型別裡 peer 類有兩個 kind（'peer'＝另一個對話的模型、'peer-send-message'＝走 prompt 那條），
    // 手機那封實際落在哪個沒有文件說，兩個都收，真正的判別是 from-name。
    const k = e.origin.kind
    if (!((k === 'peer' || k === 'peer-send-message') && /from-name="phone"/.test(e.text))) return next(e)
    const m = TICKET.exec(e.text)
    if (m) {
      // from-name 是訊息內容裡的字，誰都寫得出來；真假由伺服器認：領得到票（票號對、對話對、沒領過）才動手。
      // 領不到（票過期、伺服器剛重啟、回應掉在路上）也一樣吃掉、也不回報「訊息抵達」：
      // 票號訊息對模型沒有任何用處，漏進對話只會被當成一句話回、白花一輪。
      try {
        const sid = await $.session.id()
        const ticket = (await post($, '/api/control/claim', { id: m[1], sid })) as { cmds?: unknown } | null
        // 不等它跑完：對話正忙時指令要排隊，等下去會把這個 hook 卡到逾時
        if (ticket) void runTicket($, m[1], sid, ticket.cmds).catch(() => {})
      } catch {
        // 讀不到 session id 之類：照樣吃掉
      }
      return { consumed: 'claude-chat 的票（換模型／思考力度／停止）' }   // 不排進對話、模型看不到
    }
    // 宣告的類別跟這個對話對不對得上。plan 不判（它算哪一類要看進 plan 之前的模式，這裡看不到），交給引擎的閘門
    const mode = await modeNow($)
    const declared = DECLARED.exec(e.text)?.[1]
    const mine = mode === 'bypassPermissions' ? 'bypass' : 'prompting'
    const mismatch = !!declared && !!mode && mode !== 'plan' && declared !== mine
    const ans = (await report($, { kind: 'receive', mode, ...(mismatch ? { mismatch: true } : {}) })) as { resend?: unknown } | null
    // 伺服器明說「這句我會重送」才擋：伺服器不在、是舊版、或這句不是它在等的（例如插話），就照常放行讓引擎處理
    if (mismatch && ans?.resend === true) return { consumed: 'claude-chat：宣告的權限類別對不上，伺服器改類別重送' }
    return next(e)
  })
  // 握住主對話的前景 shell 指令，停止票才停得到它。平常原樣放行、結果原封不動交回。
  // 不握：子代理的呼叫（停止票只管主對話那一輪）、一開始就指定背景跑的（那是按停止之前就在背景的工作）。
  for (const tool of ['Bash', 'PowerShell'] as const) {
    on('tool.call', { tool }, async ($, e, next) => {
      if (e.agentId !== undefined || e.run_in_background === true) return next(e)
      if (stopping) return { deny: STOPPED }
      let fire = (): void => {}
      const stopped = new Promise<null>((resolve) => {
        fire = () => resolve(null)
      })
      const run = next(e)
      const cut = (): Promise<void> => {
        fire()   // 這個 hook 提早回 deny：引擎會把底下還在跑的指令結束掉，等它收掉 run 才回來（實測 0.1 秒內）
        // 萬一它沒被結束、而是被移到背景（結果帶背景編號）：照編號用內建的 TaskStop 停掉，不然它會跑完再叫醒對話
        return run
          .then(async (r) => {
            const id = (r.result as { backgroundTaskId?: unknown } | undefined)?.backgroundTaskId
            if (typeof id === 'string' && id) await $.tool.call({ tool: 'TaskStop', task_id: id })
          })
          .catch(() => {})
      }
      running.add(cut)
      try {
        return (await Promise.race([run, stopped])) ?? { deny: STOPPED }
      } finally {
        running.delete(cut)
      }
    })
  }
}
