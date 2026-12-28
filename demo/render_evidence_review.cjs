/** 在各版本自己的阅读组件中回读真实会话，保留答复首屏和可访问文字。 */
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require(require.resolve('playwright', { paths: [path.resolve(__dirname, '../client/ui')] }))

async function captureFirstScreen(page, reply) {
  const collapsed = reply.locator('.collapsed-preview')
  const message = await collapsed.isVisible() ? collapsed : reply.locator('.message-content')
  const condensed = message.locator('.answer-preview')
  const reader = await condensed.count() ? condensed : message
  const node = await reader.elementHandle()
  try {
    // 每侧保留同样高度的第一屏；取证只改变离线评审会话中的裁切范围。
    await message.evaluate(el => {
      el.style.maxHeight = Math.min(650, el.closest('.ai-messages').clientHeight) + 'px'
      el.style.overflow = 'hidden'
      el.scrollIntoView({ block: 'start', behavior: 'instant' })
    })
    await page.waitForFunction(el => {
      el.scrollIntoView({ block: 'start', behavior: 'instant' })
      return el.innerText.replace('复制全文', '').trim().length > 0
        && [...el.querySelectorAll('.answer-lead, .answer-gap')].every(row => row.innerText.trim().length > 0)
    }, node)
    const screenshot = await message.screenshot({ type: 'jpeg', quality: 76, animations: 'disabled' })
    return { text: await reader.innerText(), image: 'data:image/jpeg;base64,' + screenshot.toString('base64') }
  } finally {
    await node.dispose()
  }
}

async function render(folder, baseURL, baselineURL) {
  const read = file => JSON.parse(fs.readFileSync(path.join(folder, file), 'utf8'))
  const keys = read('blind-key.json')
  const cards = read('blind-review.json')
  const views = Object.fromEntries(cards.map(card => [card.id, {}]))
  const browser = await chromium.launch({ headless: true })
  try {
    const page = await browser.newPage({ viewport: { width: 1420, height: 900 } })
    let messages = []
    let sessionMeta = {}
    await page.route('**/api/agent/sessions**', async route => {
      const list = route.request().url().split('?')[0].endsWith('/sessions')
      const item = { ...sessionMeta, title: '评审样本', msg_count: messages.length }
      await route.fulfill({ json: { code: 200, data: list ? [item] : messages } })
    })
    const runs = [...new Set(keys.flatMap(row => [row.A, row.B]))]
    for (const version of runs) {
      const url = version === 'baseline' ? baselineURL : baseURL
      for (let start = 0; start < cards.length; start += 8) {
        messages = []
        const batch = []
        for (const card of cards.slice(start, start + 8)) {
          const key = keys.find(row => row.id === card.id)
          const side = key.A === version ? 'A' : 'B'
          const trial = read(path.join(version, card.id + '.json'))
          views[card.id][side] = { text: card[side] }
          if (!trial.session || !card[side]) continue
          const file = path.join(folder, version, 'sessions', trial.session + '.jsonl')
          if (!fs.existsSync(file)) continue
          const history = fs.readFileSync(file, 'utf8').trim().split(/\r?\n/).map(line => JSON.parse(line))
          const answer = history.find(row => row.role === 'assistant' && row.trace_id === trial.trace)
          if (!answer || answer.content !== card[side]) throw Error(card.id + ' 的会话与 SSE 不一致')
          sessionMeta = { ...history[0], key: trial.session }
          messages.push({ role: 'user', content: card.question }, answer)
          batch.push([card.id, side])
        }
        if (!batch.length) continue
        await page.goto(url + '/data-center')
        const toggle = page.getByRole('button', { name: 'AI 助手', exact: true })
        await toggle.waitFor()
        const history = page.getByRole('button', { name: '历史记录', exact: true })
        if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
        await history.click()
        await page.locator('.history-item').first().click()
        const replies = page.locator('article.ai-msg.bot')
        await replies.nth(batch.length - 1).waitFor()
        if (await replies.count() !== batch.length) throw Error('回读答复数量不一致')
        for (const [index, [id, side]] of batch.entries()) {
          try {
            views[id][side] = await captureFirstScreen(page, replies.nth(index))
          } catch (error) {
            throw Error(id + ' 答复 ' + side + ' 首屏未能验证：' + error.message)
          }
        }
      }
    }
    fs.writeFileSync(path.join(folder, 'blind-views.json'), JSON.stringify(views, null, 2), 'utf8')
  } finally {
    await browser.close()
  }
}

render(path.resolve(process.argv[2]), process.argv[3], process.argv[4]).catch(error => {
  process.exitCode = 1
  console.error(error.message)
})
