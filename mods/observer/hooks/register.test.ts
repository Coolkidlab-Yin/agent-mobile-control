import { expect, test } from 'claude-code/testing'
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
function ctlWorld(on: On, cmds: unknown, runCommand?: (e: { command: string; args: string }) => unknown) {
  const calls: Array<{ path: string; body: Record<string, unknown> }> = []
  const ran: Array<{ command: string; args: string }> = []
  const queued: string[] = []
  on('http.fetch', (_$, e) => {
    const { url, init } = e as unknown as { url: string; init?: { body?: string } }
    const path = url.replace('http://127.0.0.1:8899', '')
    const body = JSON.parse(init?.body ?? '{}')
    if (path === '/api/observe' && body.kind === 'mode') return { value: { status: 200, ok: true, headers: {}, text: '{}' } } as never   // 開場的模式回報不是這組測試要看的
    calls.push({ path, body })
    if (path === '/api/control/claim') {
      return { value: cmds === null ? { status: 404, ok: false, headers: {}, text: '{}' }
        : { status: 200, ok: true, headers: {}, text: JSON.stringify({ cmds }) } } as never
    }
    return { value: { status: 200, ok: true, headers: {}, text: '{}' } } as never
  })
  on('session.id', () => ({ value: 'sid-1' }) as never)
  on('session.start', () => ({ cwd: 'C:/p' }) as never)
  on('session.receive', (_$, e) => { queued.push(e.text); return { text: e.text } as never })
  on('command.run', (_$, e) => {
    ran.push({ command: e.command, args: e.args })
    if (runCommand) return runCommand(e) as never
    if (e.args === 'boom') throw new Error('the session was stopped')
    return { text: `Set ${e.command} to ${e.args}` } as never
  })
  return { calls, ran, queued }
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
