import { expect, mock, test } from 'claude-code/testing'
import type { Engine, On } from 'claude-code/testing'

// 引擎底下的世界：伺服器收到的回報都記在 posts；session id 固定。
// mode＝引擎公布的權限模式（null＝讀不到）；answer＝伺服器對每筆回報回什麼；queued＝真的排進對話的訊息
function world(on: On, opts: { mode?: string | null; answer?: (body: Record<string, unknown>) => unknown } = {}) {
  const posts: Array<Record<string, unknown>> = []
  const queued: string[] = []
  const state = { mode: opts.mode === undefined ? 'bypassPermissions' : opts.mode, answer: opts.answer }
  on('http.fetch', (_$, e) => {
    const init = (e as { init?: { body?: string } }).init
    const body = JSON.parse(init?.body ?? '{}')
    posts.push(body)
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(state.answer?.(body) ?? {}) } } as never
  })
  on('state.get', () => {
    if (state.mode === null) throw new Error('not served')
    return { value: { value: state.mode, version: 1 } } as never
  })
  on('session.id', () => ({ value: 'sid-1' }) as never)
  on('session.start', () => ({ cwd: 'C:/p' }) as never)
  on('turn.start', (_$, e) => ({ turnId: e.turnId }) as never)
  on('turn.complete', () => ({ text: '' }) as never)
  on('session.receive', (_$, e) => { queued.push(e.text); return { text: e.text } as never })
  return Object.assign(posts, { queued, state })
}

const start = ($: Engine) => $.session.start({ cwd: 'C:/p', surface: 'terminal', isInteractive: true } as never)
const phoneMsg = (declared: string, name = 'phone') =>
  `Another Claude session sent a message: <cross-session-message from="uds:x" from-name="${name}" from-mode="${declared}">\nhi\n</cross-session-message>`

test('回合開始與結束各回報一次，帶對話 id 與 turnId；開場先報一次權限模式，之後每筆都帶', async ($, on) => {
  const posts = world(on, { mode: 'acceptEdits' })
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't1' } as never)
  await $.turn.complete({ reason: 'answer', turnId: 't1', answer: 'ok', durationMs: 1, isAborted: false } as never)
  expect(posts.map((p) => p.kind)).toEqual(['mode', 'turn.start', 'turn.complete'])
  expect(posts.map((p) => p.mode)).toEqual(['acceptEdits', 'acceptEdits', 'acceptEdits'])
  expect(posts[1].turnId).toBe('t1')
  expect(posts[1].sid).toBe('sid-1')
  expect(posts[2].reason).toBe('answer')
})

test('只有手機直送的訊息才回報抵達', async ($, on) => {
  const posts = world(on)
  await start($)
  const wrap = (name: string) => `<cross-session-message from="uds:x" from-name="${name}" from-mode="bypass">\nhi\n</cross-session-message>`
  await $.session.receive({ origin: { kind: 'peer' }, text: wrap('phone') } as never)
  await $.session.receive({ origin: { kind: 'peer-send-message' }, text: wrap('phone') } as never)
  await $.session.receive({ origin: { kind: 'peer' }, text: wrap('other-session') } as never)
  await $.session.receive({ origin: { kind: 'bridge' }, text: wrap('phone') } as never)
  expect(posts.map((p) => p.kind)).toEqual(['mode', 'receive', 'receive'])
  expect(posts.queued.length).toBe(4)   // 類別對得上：全部照常進對話
})

// ---------- 直送宣告的權限類別對不對得上這個對話 ----------

test('類別對不上、伺服器說會重送：當場擋下不進對話（不讓它被扣住），並回報真正的模式', async ($, on) => {
  const posts = world(on, { mode: 'acceptEdits', answer: (b) => (b.kind === 'receive' ? { ok: true, resend: true } : {}) })
  await start($)
  const r = await $.session.receive({ origin: { kind: 'peer' }, text: phoneMsg('bypass') } as never)
  expect((r as { consumed?: string }).consumed).toBeTruthy()
  expect(posts.queued).toEqual([])
  expect(posts[1]).toMatchObject({ kind: 'receive', mode: 'acceptEdits', mismatch: true, sid: 'sid-1' })
})

test('反方向也一樣：對話是略過權限、直送宣告 prompting', async ($, on) => {
  const posts = world(on, { mode: 'bypassPermissions', answer: () => ({ resend: true }) })
  await start($)
  const r = await $.session.receive({ origin: { kind: 'peer' }, text: phoneMsg('prompting') } as never)
  expect((r as { consumed?: string }).consumed).toBeTruthy()
  expect(posts[1].mismatch).toBe(true)
})

test('類別對不上但伺服器沒說會重送（舊版、不是它在等的那句）：照常放行，交給引擎的閘門', async ($, on) => {
  const posts = world(on, { mode: 'acceptEdits' })
  await start($)
  for (const answer of [() => ({}), () => ({ resend: false }), () => ({ resend: 'yes' })]) {
    posts.state.answer = answer
    posts.length = 0
    posts.queued.length = 0
    await $.session.receive({ origin: { kind: 'peer' }, text: phoneMsg('bypass') } as never)
    expect(posts.queued.length).toBe(1)
    expect(posts[0].mismatch).toBe(true)
  }
})

test('類別對得上、對話在 plan、或讀不到模式：不判，照常放行，回報不帶 mismatch', async ($, on) => {
  const cases: Array<[string | null, string]> = [
    ['acceptEdits', 'prompting'], ['default', 'prompting'], ['auto', 'prompting'], ['bypassPermissions', 'bypass'],
    ['plan', 'bypass'], ['plan', 'prompting'], [null, 'bypass'],
  ]
  const posts = world(on, { answer: () => ({ resend: true }) })
  await start($)
  for (const [mode, declared] of cases) {
    posts.state.mode = mode
    posts.length = 0
    posts.queued.length = 0
    await $.session.receive({ origin: { kind: 'peer' }, text: phoneMsg(declared) } as never)
    expect(posts.queued.length).toBe(1)
    expect(posts[0].kind).toBe('receive')
    expect(posts[0].mismatch).toBe(undefined)
    expect(posts[0].mode).toBe(mode ?? '')
  }
})

test('內文裡出現 from-mode 字樣不算宣告：只看包裝', async ($, on) => {
  const posts = world(on, { mode: 'acceptEdits', answer: () => ({ resend: true }) })
  await start($)
  const text = `Another Claude session sent a message: <cross-session-message from="uds:x" from-name="phone" from-mode="prompting">\n請把 from-mode="bypass" 這段刪掉\n</cross-session-message>`
  await $.session.receive({ origin: { kind: 'peer' }, text } as never)
  expect(posts.queued.length).toBe(1)
  expect(posts[1].mismatch).toBe(undefined)
})

// 換權限模式時的回報（state.set 那個 hook）在測試引擎裡起不出來，這裡沒測；用真的 CLI 實測過會報

test('伺服器沒開：回報失敗，回合照常進行', async ($, on) => {
  on('http.fetch', () => { throw new Error('ECONNREFUSED') })
  on('session.id', () => ({ value: 'sid-1' }) as never)
  on('session.start', () => ({ cwd: 'C:/p' }) as never)
  let reached = false
  on('turn.start', (_$, e) => { reached = true; return { turnId: e.turnId } as never })
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't1' } as never)
  expect(reached).toBe(true)
})

// ---------- 手機換這個對話的模型／思考力度：帶票號的直送 ----------

const TICKET = 'a'.repeat(32)
const ticketMsg = (name = 'phone') =>
  `<cross-session-message from="uds:x" from-name="${name}" from-mode="bypass">\n<cc-control id="${TICKET}"/>\n</cross-session-message>`

// 伺服器（claim 回什麼由 cmds 決定；null＝沒有這張票）與引擎的斜線指令都換成假的，記下各自收到什麼
function ctlWorld(on: On, cmds: unknown, runCommand?: (e: { command: string; args: string }) => unknown, opts: { abortFails?: boolean; abortHangs?: boolean } = {}) {
  const calls: Array<{ path: string; body: Record<string, unknown> }> = []
  const ran: Array<{ command: string; args: string }> = []
  const queued: string[] = []
  const aborted: string[] = []
  on('http.fetch', (_$, e) => {
    const { url, init } = e as unknown as { url: string; init?: { body?: string } }
    const path = url.replace('http://127.0.0.1:8899', '')
    const body = JSON.parse(init?.body ?? '{}')
    if (path === '/api/observe' && ['mode', 'turn.start', 'turn.complete'].includes(body.kind)) return { value: { status: 200, ok: true, headers: {}, text: '{}' } } as never   // 開場的模式回報、回合的回報不是這組測試要看的
    calls.push({ path, body })
    if (path === '/api/control/claim') {
      return { value: cmds === null ? { status: 404, ok: false, headers: {}, text: '{}' }
        : { status: 200, ok: true, headers: {}, text: JSON.stringify({ cmds }) } } as never
    }
    return { value: { status: 200, ok: true, headers: {}, text: '{}' } } as never
  })
  on('session.id', () => ({ value: 'sid-1' }) as never)
  on('session.start', () => ({ cwd: 'C:/p' }) as never)
  on('turn.start', (_$, e) => ({ turnId: e.turnId }) as never)
  on('turn.complete', () => ({ text: '' }) as never)
  on('turn.abort', (_$, e) => {
    aborted.push((e as { turnId: string }).turnId)
    if (opts.abortFails) throw new Error('turn t-x is not the running turn')
    if (opts.abortHangs) return new Promise(() => {}) as never
    return { value: undefined } as never
  })
  on('session.receive', (_$, e) => { queued.push(e.text); return { text: e.text } as never })
  on('command.run', (_$, e) => {
    ran.push({ command: e.command, args: e.args })
    if (runCommand) return runCommand(e) as never
    if (e.args === 'boom') throw new Error('the session was stopped')
    return { text: `Set ${e.command} to ${e.args}` } as never
  })
  return { calls, ran, queued, aborted }
}

// runTicket 是射後不理（對話忙時指令要排隊，不能卡住 hook）：測試裡讓出幾輪，等它把回報送完
const settle = () => new Promise((res) => setTimeout(res, 80))

test('領得到票：吃掉那封直送、代跑 /model 與 /effort、把指令印的字回報', async ($, on) => {
  const w = ctlWorld(on, [['model', 'claude-opus-5-5'], ['effort', 'high']])
  await start($)
  const r = await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect((r as { consumed?: string }).consumed).toBeTruthy()
  expect(w.queued).toEqual([])                       // 沒有排進對話：模型看不到
  expect(w.ran).toEqual([{ command: 'model', args: 'claude-opus-5-5' }, { command: 'effort', args: 'high' }])
  // 領票 → 先說「拿到了」→ 回報結果；不回報「訊息抵達」
  expect(w.calls.map((c) => c.path)).toEqual(['/api/control/claim', '/api/control/result', '/api/control/result'])
  expect(w.calls[0].body).toEqual({ id: TICKET, sid: 'sid-1' })
  expect(w.calls[1].body).toEqual({ id: TICKET, sid: 'sid-1', ack: true })
  expect(w.calls[2].body).toEqual({
    id: TICKET, sid: 'sid-1',
    results: [
      { command: 'model', args: 'claude-opus-5-5', text: 'Set model to claude-opus-5-5' },
      { command: 'effort', args: 'high', text: 'Set effort to high' },
    ],
  })
})

test('領不到票（票過期、伺服器剛重啟、不認）：什麼都不跑，但那封照樣吃掉、不漏給模型', async ($, on) => {
  const w = ctlWorld(on, null)
  await start($)
  const r = await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect((r as { consumed?: string }).consumed).toBeTruthy()
  expect(w.ran).toEqual([])
  expect(w.queued).toEqual([])
  expect(w.calls.map((c) => c.path)).toEqual(['/api/control/claim'])   // 也不回報「訊息抵達」（會誤標別封的回條）
})

test('本人的訊息裡夾了票號字樣（前後還有別的字）：是一般訊息，照常進對話', async ($, on) => {
  const w = ctlWorld(on, [['model', 'claude-opus-5-5']])
  await start($)
  const text = `<cross-session-message from="uds:x" from-name="phone" from-mode="bypass">\n這行是什麼 <cc-control id="${TICKET}"/>\n\n（提示）\n</cross-session-message>`
  await $.session.receive({ origin: { kind: 'peer' }, text } as never)
  await settle()
  expect(w.ran).toEqual([])
  expect(w.queued.length).toBe(1)
  expect(w.calls.map((c) => c.path)).toEqual(['/api/observe'])
})

test('對話正忙、指令還在排隊：那封直送立刻吃掉，不等指令跑完；先回「拿到了」，跑完才回結果', async ($, on) => {
  let release: (v: unknown) => void = () => {}
  const w = ctlWorld(on, [['model', 'claude-opus-5-5']], () => new Promise((res) => { release = res }))
  await start($)
  const r = await Promise.race([
    $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never),
    new Promise((res) => setTimeout(() => res('BLOCKED'), 1500)),
  ])
  expect(r).not.toBe('BLOCKED')
  expect((r as { consumed?: string }).consumed).toBeTruthy()
  await settle()
  expect(w.calls.map((c) => c.path)).toEqual(['/api/control/claim', '/api/control/result'])
  expect(w.calls[1].body.ack).toBe(true)
  release({ text: 'Set model to x' })
  await new Promise((res) => setTimeout(res, 100))
  expect(w.calls.length).toBe(3)
  expect((w.calls[2].body.results as Array<Record<string, string>>)[0].text).toBe('Set model to x')
})

test('不是手機送來的，就算長得像票也不去領', async ($, on) => {
  const w = ctlWorld(on, [['model', 'claude-opus-5-5']])
  await start($)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg('other-session') } as never)
  await $.session.receive({ origin: { kind: 'bridge' }, text: ticketMsg() } as never)
  await settle()
  expect(w.ran).toEqual([])
  expect(w.calls).toEqual([])
  expect(w.queued.length).toBe(2)
})

test('票裡夾了別的指令或怪參數：不跑，照實回報；指令自己丟錯也回報', async ($, on) => {
  const w = ctlWorld(on, [['config', 'model=x'], ['model', 'a b; rm'], ['effort', 'boom'], 'junk'])
  await start($)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect(w.ran).toEqual([{ command: 'effort', args: 'boom' }])
  const results = w.calls[2].body.results as Array<Record<string, string>>
  expect(results.length).toBe(4)
  expect(results[0].error).toBe('mod 不代跑這個指令')
  expect(results[1].error).toBe('mod 不代跑這個指令')
  expect(results[2].error).toBeTruthy()   // 指令丟錯：原樣轉成字回報（測試引擎會把丟錯的假 hook 換成自己的錯誤訊息）
  expect(results[2].text).toBeUndefined()
  expect(results[3].error).toBe('mod 不代跑這個指令')
})

// ---------- 手機按停止：停止票＝等同本人按 Esc ----------

const lastResults = (w: { calls: Array<{ path: string; body: Record<string, unknown> }> }) =>
  w.calls[w.calls.length - 1].body.results as Array<Record<string, string>>

test('停止票：中止主對話正在跑的那一輪（turn.start 記下的 id），那封直送吃掉、不進對話，回報 aborted', async ($, on) => {
  const w = ctlWorld(on, [['stop', '']])
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const r = await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect((r as { consumed?: string }).consumed).toBeTruthy()
  expect(w.queued).toEqual([])                       // 票不能進到模型的對話裡
  expect(w.aborted).toEqual(['t-main'])
  expect(w.ran).toEqual([])                          // 不是斜線指令
  expect(w.calls.map((c) => c.path)).toEqual(['/api/control/claim', '/api/control/result', '/api/control/result'])
  expect(w.calls[1].body.ack).toBe(true)
  expect(lastResults(w)).toEqual([{ command: 'stop', args: '', text: 'aborted' }])
})

test('停止票：子代理的回合不算。它開始不會蓋掉主對話那一輪的 id，它結束也不會把 id 清掉', async ($, on) => {
  const w = ctlWorld(on, [['stop', '']])
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  await $.turn.start({ text: 'sub', turnId: 't-sub', agentId: 'a1' } as never)
  await $.turn.complete({ reason: 'answer', turnId: 't-sub', agentId: 'a1', answer: '', durationMs: 1, isAborted: false } as never)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect(w.aborted).toEqual(['t-main'])
})

test('停止票：沒有回合在跑（或那一輪已經結束）就不中止任何東西，回報 idle', async ($, on) => {
  const w = ctlWorld(on, [['stop', '']])
  await start($)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect(w.aborted).toEqual([])
  expect(lastResults(w)).toEqual([{ command: 'stop', args: '', text: 'idle' }])
  await $.turn.start({ text: 'hi', turnId: 't1' } as never)
  await $.turn.complete({ reason: 'answer', turnId: 't1', answer: 'ok', durationMs: 1, isAborted: false } as never)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect(w.aborted).toEqual([])
  expect(lastResults(w)).toEqual([{ command: 'stop', args: '', text: 'idle' }])
})

test('停止票：引擎不肯中止（那一輪剛好換了）照實回報錯誤，不假裝停了', async ($, on) => {
  const w = ctlWorld(on, [['stop', '']], undefined, { abortFails: true })
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  const res = lastResults(w)
  expect(res.length).toBe(1)
  expect(res[0].error).toBeTruthy()
  expect(res[0].text).toBeUndefined()
})

test('停止票只收不帶參數的 stop：帶了參數一律不跑', async ($, on) => {
  const w = ctlWorld(on, [['stop', 'all'], ['stop', 't-other']])
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect(w.aborted).toEqual([])
  expect(lastResults(w).map((x) => x.error)).toEqual(['mod 不代跑這個指令', 'mod 不代跑這個指令'])
})

test('子代理的回合開始與結束不回報：伺服器的「確認執行中」只看主對話', async ($, on) => {
  const posts = world(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't1' } as never)
  await $.turn.start({ text: 'sub', turnId: 't2', agentId: 'a1' } as never)
  await $.turn.complete({ reason: 'answer', turnId: 't2', agentId: 'a1', answer: '', durationMs: 1, isAborted: false } as never)
  expect(posts.map((p) => p.kind)).toEqual(['mode', 'turn.start'])   // 子代理做完不能讓伺服器以為整個對話停了
  await $.turn.complete({ reason: 'answer', turnId: 't1', answer: 'ok', durationMs: 1, isAborted: false } as never)
  expect(posts.map((p) => p.kind)).toEqual(['mode', 'turn.start', 'turn.complete'])
})

// ---------- 停止票要連「正在前景跑的指令」一起停 ----------
// 引擎的行為（用獨立行程量的）：$.turn.abort 只結束回合，跑到一半的前景指令會被移到背景繼續跑完、跑完還叫醒對話；
// tool.call hook 握著那次呼叫、提早回 deny，引擎才會把底下還在跑的指令結束掉（跟在電腦上按停止一樣）。

// 底下的「引擎」：shell 指令一開跑就卡著不回，直到測試放行（finish），或上面的 hook 放手——那時引擎會中止底下這次執行
// （signal），onCut 決定它怎麼收場（預設＝被結束掉；回 null＝賴著不走）。TaskStop 的呼叫另外記在 taskStops。
function shellWorld(on: On, opts: { onCut?: (command: string) => unknown; abortHangs?: boolean } = {}) {
  const w = ctlWorld(on, [['stop', '']], undefined, { abortHangs: opts.abortHangs })
  const clock = mock.clock(on)
  const cut: string[] = []
  const abortedAtCut: number[] = []
  const taskStops: string[] = []
  const finish = new Map<string, (r: unknown) => void>()
  on('tool.call', (_$, e, next) => {
    const call = e as unknown as { tool: string; command?: string; task_id?: string }
    if (call.tool === 'TaskStop') {
      taskStops.push(String(call.task_id))
      return { result: { message: 'stopped', task_id: call.task_id }, text: 'stopped' } as never
    }
    const command = String(call.command)
    return new Promise((resolve) => {
      finish.set(command, resolve)
      next.signal.addEventListener('abort', () => {
        cut.push(command)
        abortedAtCut.push(w.aborted.length)
        const end = opts.onCut ? opts.onCut(command) : { result: { stdout: '', stderr: '', interrupted: true }, text: 'Exit code 137' }
        if (end !== null) resolve(end)
      })
    }) as never
  })
  return Object.assign(w, { clock, cut, abortedAtCut, taskStops, finish })
}

const bash = ($: Engine, command: string, extra: Record<string, unknown> = {}) =>
  $.tool.call({ tool: 'Bash', command, ...extra } as never) as Promise<{ deny?: string; text?: string; result?: unknown }>
const stopTicket = async ($: Engine, w: { clock: { settle: () => Promise<void> } }) => {
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await w.clock.settle()
  await settle()
}

test('沒按停止：shell 指令原樣放行，結果原封不動交回', async ($, on) => {
  const w = shellWorld(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const call = bash($, 'ping -n 30 127.0.0.1')
  await w.clock.settle()
  w.finish.get('ping -n 30 127.0.0.1')?.({ result: { stdout: 'ok', stderr: '', interrupted: false }, text: 'ok' })
  const r = await call
  expect(r.deny).toBeUndefined()
  expect(r.text).toBe('ok')
  expect(w.cut).toEqual([])
})

test('停止票：正在前景跑的指令先被結束（那次呼叫提早回 deny），等它收掉才中止回合', async ($, on) => {
  const w = shellWorld(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const call = bash($, 'ping -n 30 127.0.0.1')
  await w.clock.settle()
  await stopTicket($, w)
  expect(w.cut).toEqual(['ping -n 30 127.0.0.1'])
  expect(w.abortedAtCut).toEqual([0])                // 指令被結束的當下回合還沒中止：先中止的話引擎會把指令移到背景
  expect(w.aborted).toEqual(['t-main'])
  expect((await call).deny).toBeTruthy()
  expect(w.taskStops).toEqual([])                    // 指令是被結束的，沒有背景工作要另外停
  expect(lastResults(w)).toEqual([{ command: 'stop', args: '', text: 'aborted' }])
})

test('停止票：同時在跑的兩個前景指令都停；停完之後握著的清單清空，下一次停止不會重複去停', async ($, on) => {
  const w = shellWorld(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const a = bash($, 'cmd-a')
  const b = bash($, 'cmd-b')
  await w.clock.settle()
  await stopTicket($, w)
  expect([...w.cut].sort()).toEqual(['cmd-a', 'cmd-b'])
  expect((await a).deny).toBeTruthy()
  expect((await b).deny).toBeTruthy()
  await $.turn.start({ text: 'again', turnId: 't-2' } as never)
  await stopTicket($, w)
  expect(w.cut.length).toBe(2)
  expect(w.aborted).toEqual(['t-main', 't-2'])
})

test('停止票：指令沒被結束、而是被引擎移到背景（結果帶背景編號）→ 照那個編號把它停掉', async ($, on) => {
  const w = shellWorld(on, { onCut: () => ({ result: { stdout: '', stderr: '', interrupted: false, backgroundTaskId: 'bg-77' }, text: 'Command running in background with ID: bg-77.' }) })
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  void bash($, 'ping -n 30 127.0.0.1')
  await w.clock.settle()
  await stopTicket($, w)
  expect(w.taskStops).toEqual(['bg-77'])
  expect(w.aborted).toEqual(['t-main'])
})

test('停止票：按停止之前就在背景的工作不碰——一開始就指定背景跑的指令、子代理的指令都不握', async ($, on) => {
  const w = shellWorld(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  let bgDone = false
  let subDone = false
  void bash($, 'server --watch', { run_in_background: true }).then(() => { bgDone = true })
  void bash($, 'sub-cmd', { agentId: 'a1' }).then(() => { subDone = true })
  await w.clock.settle()
  await stopTicket($, w)
  expect(w.cut).toEqual([])
  expect(w.taskStops).toEqual([])
  expect([bgDone, subDone]).toEqual([false, false])   // 兩個呼叫都還在跑，沒被 deny
  expect(w.aborted).toEqual(['t-main'])
})

test('停止票：指令賴著不走也不會卡住停止——等 2 秒就照樣中止回合；它之後若被移到背景，仍會照編號停掉', async ($, on) => {
  const w = shellWorld(on, { onCut: () => null })
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const call = bash($, 'stubborn')
  await w.clock.settle()
  await stopTicket($, w)
  expect((await call).deny).toBeTruthy()             // 那次呼叫已經回 deny
  expect(w.aborted).toEqual([])                      // 還在等它收掉
  await w.clock.advance(2000)
  await settle()
  expect(w.aborted).toEqual(['t-main'])
  expect(lastResults(w)).toEqual([{ command: 'stop', args: '', text: 'aborted' }])
  w.finish.get('stubborn')?.({ result: { stdout: '', stderr: '', interrupted: false, backgroundTaskId: 'bg-9' }, text: '' })
  await settle()
  expect(w.taskStops).toEqual(['bg-9'])
})

test('PowerShell 工具的指令一樣握、一樣停', async ($, on) => {
  const w = shellWorld(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const call = $.tool.call({ tool: 'PowerShell', command: 'Start-Sleep 100' } as never) as Promise<{ deny?: string }>
  await w.clock.settle()
  await stopTicket($, w)
  expect(w.cut).toEqual(['Start-Sleep 100'])
  expect((await call).deny).toBeTruthy()
})

test('停止票：之前就被移到背景的指令不碰——那次呼叫早就回來了（例如本人在電腦上按了移到背景），之後按停止不會去停它', async ($, on) => {
  const w = shellWorld(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const call = bash($, 'npm run dev')
  await w.clock.settle()
  w.finish.get('npm run dev')?.({ result: { stdout: '', stderr: '', interrupted: false, backgroundTaskId: 'bg-user', backgroundedByUser: true }, text: 'Command running in background with ID: bg-user.' })
  expect((await call).deny).toBeUndefined()
  await stopTicket($, w)
  expect(w.cut).toEqual([])
  expect(w.taskStops).toEqual([])
  expect(w.aborted).toEqual(['t-main'])
})

test('停止票處理中才開跑的前景指令直接不讓它跑：同一則訊息的下一個指令不會在回合中止時被移到背景跑完', async ($, on) => {
  const w = shellWorld(on)
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  const a = bash($, 'cmd-a')
  await w.clock.settle()
  let b: Promise<{ deny?: string }> | undefined
  let abortedWhenBStarted = -1
  // 引擎依序跑同一則訊息的兩個指令：A 一被 deny 就接著開 B
  void a.then(() => { abortedWhenBStarted = w.aborted.length; b = bash($, 'cmd-b') })
  await stopTicket($, w)
  expect(abortedWhenBStarted).toBe(0)            // B 是在回合中止之前進來的
  expect((await b!).deny).toBeTruthy()
  expect(w.finish.has('cmd-b')).toBe(false)      // 沒有真的開跑
  expect(w.aborted).toEqual(['t-main'])
  // 停止處理完就恢復：之後的指令照常跑
  await $.turn.start({ text: 'again', turnId: 't-2' } as never)
  void bash($, 'cmd-c')
  await w.clock.settle()
  expect(w.finish.has('cmd-c')).toBe(true)
})

test('中止回合那一步不回來：等 5 秒就照實回報失敗並解除「停止處理中」，之後的前景指令照常跑', async ($, on) => {
  const w = shellWorld(on, { abortHangs: true })
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect(w.aborted).toEqual(['t-main'])          // 已經叫引擎中止，只是它一直沒回來
  expect((await bash($, 'during')).deny).toBeTruthy()   // 還在處理中：照舊不讓跑
  await w.clock.advance(5000)
  await settle()
  const res = lastResults(w)
  expect(res.length).toBe(1)
  expect(String(res[0]?.error).includes('沒有回應')).toBe(true)
  void bash($, 'after')
  await w.clock.settle()
  expect(w.finish.has('after')).toBe(true)       // 旗標解除了：不必重開對話
})

test('指令賴著不走的那 2 秒內模型又發的前景指令也不讓它跑', async ($, on) => {
  const w = shellWorld(on, { onCut: (c) => (c === 'stubborn' ? null : { result: { stdout: '', stderr: '', interrupted: true }, text: 'Exit code 137' }) })
  await start($)
  await $.turn.start({ text: 'hi', turnId: 't-main' } as never)
  void bash($, 'stubborn')
  await w.clock.settle()
  await $.session.receive({ origin: { kind: 'peer' }, text: ticketMsg() } as never)
  await settle()
  expect(w.aborted).toEqual([])                  // 還在等 stubborn 收掉
  const late = bash($, 'late-cmd')
  expect((await late).deny).toBeTruthy()
  expect(w.finish.has('late-cmd')).toBe(false)
  await w.clock.advance(2000)
  await settle()
  expect(w.aborted).toEqual(['t-main'])
})
