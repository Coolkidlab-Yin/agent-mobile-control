import { expect, test } from 'claude-code/testing'
import type { Engine, On } from 'claude-code/testing'

type Req = { url: string; body: Record<string, unknown> | null }

// 引擎底下的世界：伺服器照 replies 依序回答輪詢；收到的請求都記在 reqs。bottom 記錄有沒有往下交給設定檔 hook。
// fail(url, i)：第 i 個請求（從 0 數）要不要連不上。sleeps 記錄 mod 睡了幾次、各多久。
function world(on: On, opts: { polls?: unknown[]; open?: unknown; env?: Record<string, string>; fail?: (url: string, i: number) => boolean } = {}) {
  const reqs: Req[] = []
  const polls = [...(opts.polls ?? [])]
  const state = { bottom: 0, now: 0, sleeps: [] as number[] }
  on('http.fetch', (_$, e) => {
    const { url, init } = e as { url: string; init?: { body?: string } }
    reqs.push({ url, body: init?.body ? JSON.parse(init.body) : null })
    if (opts.fail?.(url, reqs.length - 1)) throw new Error('ECONNREFUSED')
    let reply: unknown = { ok: true }
    if (url.endsWith('/api/perm')) reply = opts.open ?? { perm_id: 'p1' }
    else if (/\/api\/perm\/p1$/.test(url)) reply = polls.length ? polls.shift() : { pending: true }
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(reply) } } as never
  })
  on('env.get', (_$, e) => ({ value: (opts.env ?? {})[(e as { name: string }).name] }) as never)
  // 每問一次時間就過 1 分鐘：測逾時用，其他測試在 9 輪內就有答案
  on('clock.now', () => ({ value: (state.now += 60_000) }) as never)
  on('clock.sleep', (_$, e) => {
    state.sleeps.push((e as { ms: number }).ms)
    return { value: undefined } as never
  })
  on('classic.PermissionRequest', () => {
    state.bottom++
    return {}
  })
  return { reqs, state }
}

const ask = ($: Engine, tool_name: string, tool_input: Record<string, unknown>) =>
  $.classic.PermissionRequest({ tool_name, tool_input, session_id: 'sid-1', cwd: 'C:/p' } as never)

test('Bash：開卡帶 session_id 與 event，輪詢到允許 → allow，不往下交', async ($, on) => {
  const w = world(on, { polls: [{ pending: true }, { decision: 'allow' }] })
  const r = await ask($, 'Bash', { command: 'git push' })
  expect(r.decision).toEqual({ behavior: 'allow' })
  expect(w.reqs[0].url).toBe('http://127.0.0.1:8899/api/perm')
  expect(w.reqs[0].body).toEqual(expect.objectContaining({ session_id: 'sid-1', tool_name: 'Bash', event: 'PermissionRequest' }))
  expect(w.reqs.filter((q) => q.url.endsWith('/api/perm/p1')).length).toBe(2)
  expect(w.state.bottom).toBe(0)
})

test('Bash：手機拒絕 → deny 帶給模型的說明', async ($, on) => {
  world(on, { polls: [{ decision: 'deny' }] })
  const r = await ask($, 'Bash', { command: 'rm -rf x' })
  expect(r.decision?.behavior).toBe('deny')
  expect(String((r.decision as { message?: string }).message)).toContain('拒絕')
})

test('選擇題：手機答案回填 answers，打字作答補沒選的題', async ($, on) => {
  world(on, { polls: [{ decision: 'allow', answers: { 'Q1?': 'A' }, free_text: '自己寫的' }] })
  const input = { questions: [{ question: 'Q1?' }, { question: 'Q2?' }] }
  const r = await ask($, 'AskUserQuestion', input)
  expect(r.decision).toEqual({ behavior: 'allow', updatedInput: { ...input, answers: { 'Q1?': 'A', 'Q2?': '自己寫的' } } })
})

test('伺服器對帳發現桌面已答（decision ask）→ 不留意見、不往下交', async ($, on) => {
  const w = world(on, { polls: [{ decision: 'ask', by: 'desktop' }] })
  const r = await ask($, 'Bash', { command: 'ls' })
  expect(r.decision).toBeUndefined()
  expect(w.state.bottom).toBe(0)
})

const DESKTOP = { CLAUDE_CODE_ENTRYPOINT: 'claude-desktop' }

test('有人操作的桌面對話不分工具都開卡：Edit／Write／WebFetch／外掛工具，手機允許 → allow、不往下交', async ($, on) => {
  const cases: Array<[string, Record<string, unknown>]> = [
    ['Edit', { file_path: 'C:/p/a.py', old_string: '1', new_string: '2' }],
    ['Write', { file_path: 'C:/p/b.md', content: 'x' }],
    ['WebFetch', { url: 'https://example.com', prompt: '找價格' }],
    ['mcp__gmail__send_message', { to: 'a@b.c' }],
  ]
  const w = world(on, { env: DESKTOP, polls: cases.map(() => ({ decision: 'allow' })) })
  for (const [tool, input] of cases) {
    const r = await ask($, tool, input)
    expect(r.decision).toEqual({ behavior: 'allow' })
  }
  const opened = w.reqs.filter((q) => q.url.endsWith('/api/perm')).map((q) => q.body)
  expect(opened).toEqual(cases.map(([tool, input]) => expect.objectContaining({ tool_name: tool, tool_input: input, event: 'PermissionRequest', attended: true })))
  expect(w.state.bottom).toBe(0)
})

test('互動式終端機（entrypoint cli）也算有人操作：Edit 開卡', async ($, on) => {
  const w = world(on, { env: { CLAUDE_CODE_ENTRYPOINT: 'cli' }, polls: [{ decision: 'allow' }] })
  const r = await ask($, 'Edit', { file_path: 'a', old_string: '1', new_string: '2' })
  expect(r.decision).toEqual({ behavior: 'allow' })
  expect(w.reqs[0]?.body).toEqual(expect.objectContaining({ tool_name: 'Edit', attended: true }))
})

// -p 沒設 entrypoint 時 CLI 自己填 sdk-cli；拿不到也當沒人看著。
// 桌面對話的 Bash 裡再起的 claude -p 會繼承 claude-desktop，但多了 CLAUDE_CODE_CHILD_SESSION：也當沒人看著
for (const env of [{}, { CLAUDE_CODE_ENTRYPOINT: 'sdk-cli' }, { CLAUDE_CODE_ENTRYPOINT: 'sdk-ts' },
  { CLAUDE_CODE_ENTRYPOINT: 'claude-desktop', CLAUDE_CODE_CHILD_SESSION: '1' }] as Array<Record<string, string>>) {
  test('沒人看著的 claude -p（排程、腳本）：只接 Bash／選擇題，其他工具照舊交給下一層、不開卡 ' + JSON.stringify(env), async ($, on) => {
    const w = world(on, { env })
    for (const [tool, input] of [['Edit', { file_path: 'a' }], ['WebFetch', { url: 'https://x' }], ['ExitPlanMode', { plan: 'p' }],
      ['mcp__gmail__send_message', { to: 'a@b.c' }]] as Array<[string, Record<string, unknown>]>) {
      const r = await ask($, tool, input)
      expect(r.decision).toBeUndefined()
    }
    expect(w.state.bottom).toBe(4)
    expect(w.reqs.length).toBe(0)
  })
}

test('沒人看著的 claude -p 的 Bash 照舊開卡，但標明沒有桌面的框（attended false）', async ($, on) => {
  const w = world(on, { env: { CLAUDE_CODE_ENTRYPOINT: 'sdk-cli' }, polls: [{ decision: 'allow' }] })
  const r = await ask($, 'Bash', { command: 'git push' })
  expect(r.decision).toEqual({ behavior: 'allow' })
  expect(w.reqs[0]?.body).toEqual(expect.objectContaining({ tool_name: 'Bash', attended: false }))
})

test('核准計畫按「核准」→ allow 並帶回原本的輸入（CLI 對核准計畫光 allow 不算數）', async ($, on) => {
  const w = world(on, { env: DESKTOP, polls: [{ decision: 'allow' }] })
  const input = { plan: '# 計畫', planFilePath: 'C:/p/plan.md' }
  const r = await ask($, 'ExitPlanMode', input)
  expect(r.decision).toEqual({ behavior: 'allow', updatedInput: input })
  expect(w.reqs[0]?.body).toEqual(expect.objectContaining({ tool_name: 'ExitPlanMode', tool_input: input }))
  expect(w.state.bottom).toBe(0)
})

test('核准計畫按「先不要」→ deny，告訴模型別動手、等本人說要改哪裡', async ($, on) => {
  world(on, { env: DESKTOP, polls: [{ decision: 'deny' }] })
  const r = await ask($, 'ExitPlanMode', { plan: '# 計畫' })
  expect(r.decision?.behavior).toBe('deny')
  const msg = String((r.decision as { message?: string }).message)
  expect(msg).toContain('沒有核准')
  expect(msg).toContain('不要開始')
})

test('選擇題在手機按跳過 → deny，把「需要同意的別做、其他自行判斷」分開講', async ($, on) => {
  world(on, { polls: [{ decision: 'deny' }] })
  const r = await ask($, 'AskUserQuestion', { questions: [{ question: 'Q1?' }] })
  expect(r.decision).toEqual({
    behavior: 'deny',
    message: '使用者跳過了這題，等於沒有回答、也沒有同意。需要本人同意的動作不要做，說明停在哪裡；不需要同意的部分自行判斷繼續，不要重問同一題。',
  })
})

test('手機起的 -p 對話（有 CLAUDE_CHAT_RUN_ID）不歸這裡，哪種工具都一樣', async ($, on) => {
  const w = world(on, { env: { CLAUDE_CHAT_RUN_ID: 'r1', ...DESKTOP } })
  await ask($, 'Bash', { command: 'ls' })
  await ask($, 'Edit', { file_path: 'a' })
  expect(w.state.bottom).toBe(2)
  expect(w.reqs.length).toBe(0)
})

test('CLAUDE_CHAT_PORT 改埠', async ($, on) => {
  const w = world(on, { env: { CLAUDE_CHAT_PORT: '9911' }, polls: [{ decision: 'allow' }] })
  await ask($, 'Bash', { command: 'ls' })
  expect(w.reqs[0].url).toBe('http://127.0.0.1:9911/api/perm')
})

test('伺服器沒開（開卡就失敗）→ 往下交給設定檔 hook', async ($, on) => {
  const w = world(on, { fail: () => true })
  const r = await ask($, 'Bash', { command: 'ls' })
  expect(r.decision).toBeUndefined()
  expect(w.state.bottom).toBe(1)
})

test('開卡後一直連不上 → 睡滿 7 秒就放棄：不留意見，也不往下交（免得開第二張卡）', async ($, on) => {
  const w = world(on, { fail: (url) => url.endsWith('/api/perm/p1') })
  const r = await ask($, 'Bash', { command: 'ls' })
  expect(r.decision).toBeUndefined()
  expect(w.state.bottom).toBe(0)
  expect(w.state.sleeps).toEqual([1000, 1000, 1000, 1000, 1000, 1000, 1000])
  expect(w.reqs.some((q) => q.url.endsWith('/answer'))).toBe(false)
})

test('輪詢中途伺服器重啟（連不上幾秒）→ 睡一下再問，接得回來', async ($, on) => {
  // 第 0 個請求是開卡；第 1、2 個輪詢連不上（重啟中），第 3 個就有答案
  const w = world(on, { fail: (url, i) => url.endsWith('/api/perm/p1') && i <= 2, polls: [{ decision: 'allow' }] })
  const r = await ask($, 'Bash', { command: 'ls' })
  expect(r.decision).toEqual({ behavior: 'allow' })
  expect(w.state.sleeps).toEqual([1000, 1000])
  expect(w.state.bottom).toBe(0)
})

test('超過一小時沒人按還在等：第 70 分鐘才按允許 → allow，沒有回報 timeout', async ($, on) => {
  const w = world(on, { polls: [...Array(69).fill({ pending: true }), { decision: 'allow' }] })
  const r = await ask($, 'Bash', { command: 'ls' })
  expect(r.decision).toEqual({ behavior: 'allow' })
  expect(w.reqs.filter((q) => q.url.endsWith('/api/perm/p1')).length).toBe(70)
  expect(w.reqs.some((q) => q.url.endsWith('/answer'))).toBe(false)
})

test('24 小時沒人按 → 回報 timeout、不留意見', async ($, on) => {
  const w = world(on)
  const r = await ask($, 'Bash', { command: 'ls' })
  expect(r.decision).toBeUndefined()
  const last = w.reqs[w.reqs.length - 1]
  expect(last.url).toBe('http://127.0.0.1:8899/api/perm/p1/answer')
  expect(last.body).toEqual({ decision: 'ask', by: 'timeout' })
  // 算 deadline 那次 now() 也吃掉一分鐘，所以是 1439 輪
  expect(w.reqs.filter((q) => q.url.endsWith('/api/perm/p1')).length).toBe(24 * 60 - 1)
  expect(w.state.bottom).toBe(0)
})
