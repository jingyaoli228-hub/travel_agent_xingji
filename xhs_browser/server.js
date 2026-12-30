'use strict'

// A private, single-account browser service. Only the application containers
// on the Docker bridge may connect; requests also require a shared secret.
const http = require('node:http')
const crypto = require('node:crypto')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const port = Number(process.env.XHS_BROWSER_PORT || 8765)
const host = process.env.XHS_BROWSER_BIND || '172.17.0.1'
const token = process.env.XHS_BROWSER_TOKEN || ''
const profile = process.env.XHS_BROWSER_PROFILE || '/opt/travel-agent/runtime/xhs-browser/profile'
const chrome = process.env.XHS_CHROME_PATH || '/usr/bin/google-chrome'
if (token.length < 32) throw new Error('XHS_BROWSER_TOKEN must have at least 32 characters')
fs.mkdirSync(profile, { recursive: true, mode: 0o700 })

let context
let page
let pendingPhone = ''
let queue = Promise.resolve()

function serial(fn) {
  const result = queue.then(fn, fn)
  queue = result.catch(() => {})
  return result
}

function secureEqual(value) {
  const a = Buffer.from(value || '')
  const b = Buffer.from(token)
  return a.length === b.length && crypto.timingSafeEqual(a, b)
}

function send(response, status, body) {
  response.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' })
  response.end(JSON.stringify(body))
}

async function browserPage() {
  if (!context) {
    context = await chromium.launchPersistentContext(profile, {
      executablePath: chrome, headless: false, locale: 'zh-CN',
      viewport: { width: 1320, height: 900 },
      args: ['--no-sandbox', '--disable-dev-shm-usage'],
    })
    page = context.pages()[0] || await context.newPage()
  }
  if (!page || page.isClosed()) page = await context.newPage()
  return page
}

function queryUrl(query) {
  return `https://www.xiaohongshu.com/search_result?keyword=${encodeURIComponent(query)}`
}

async function openSearch(query, refresh = false) {
  const tab = await browserPage()
  const target = queryUrl(query)
  if (!refresh && tab.url() === target) return tab
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      await tab.goto(target, { waitUntil: 'commit', timeout: 14000 })
      break
    } catch (error) {
      if (attempt === 1) throw error
      await tab.waitForTimeout(800)
    }
  }
  await tab.waitForTimeout(2500)
  return tab
}

async function state(tab) {
  if (tab.url().includes('error_code=300012')) return 'ip_restricted'
  if (await tab.getByText('登录后查看搜索结果').count() ||
      await tab.locator('input[name="xhs-pc-web-phone"]').isVisible().catch(() => false)) return 'needs_login'
  if (await tab.getByText('滑块').count() || await tab.getByText('安全验证').count()) return 'challenge'
  return 'authenticated'
}

async function results(tab) {
  const cards = await tab.locator('.note-item').evaluateAll((nodes) => nodes.slice(0, 20).map((node) => {
    const link = node.querySelector('a[href*="/search_result/"],a[href*="/explore/"],a[href*="/discovery/item/"]')
    const title = node.querySelector('.title, .note-title, [class*="title"]')
    const author = node.querySelector('.author, [class*="author"]')
    return { title: (title?.textContent || link?.textContent || '').trim(),
      url: link?.href || '', author: (author?.textContent || '').trim() }
  }))
  return cards.filter((item) => item.title && /^https:\/\/www\.xiaohongshu\.com\//.test(item.url))
}

async function search(query) {
  const tab = await openSearch(query, true)
  const current = await state(tab)
  if (current !== 'authenticated') return { state: current, notes: [] }
  await tab.locator('.note-item').first().waitFor({ state: 'visible', timeout: 12000 }).catch(() => {})
  const afterLoad = await state(tab)
  if (afterLoad !== 'authenticated') return { state: afterLoad, notes: [] }
  const notes = await results(tab)
  return notes.length ? { state: 'done', notes } : { state: 'empty', notes: [] }
}

async function start(phone, query) {
  if (!/^1[3-9]\d{9}$/.test(phone)) return { state: 'invalid_phone' }
  const tab = await openSearch(query)
  const current = await state(tab)
  if (current === 'authenticated') return search(query)
  if (current !== 'needs_login') return { state: current }
  await tab.locator('input[name="xhs-pc-web-phone"]').fill(phone)
  // The mini-program's "确认并搜索" action includes the agreement text.
  // The web form starts unchecked; set it before submitting the SMS request.
  await tab.locator('.agreements .agree-icon').click({ timeout: 6000 })
  const sent = []
  const watch = (response) => {
    if (!/xiaohongshu\.com/.test(response.url()) || !/(login|sms|captcha|verify|code)/i.test(response.url())) return
    sent.push(response)
  }
  tab.on('response', watch)
  try {
    await tab.getByText('获取验证码', { exact: true }).first().click({ timeout: 6000 })
    await tab.waitForTimeout(2000)
  } finally { tab.off('response', watch) }
  if (tab.url().includes('error_code=300012')) return { state: 'ip_restricted' }
  if (await tab.getByText('滑块').count() || await tab.getByText('安全验证').count()) return { state: 'challenge' }
  const outcomes = await Promise.all(sent.map(async (response) => {
    let data = {}
    try { data = await response.json() } catch (_) {}
    return { status: response.status(), code: data.code, success: data.success,
      message: String(data.msg || data.message || '').slice(0, 100) }
  }))
  console.log('XHS SMS request:', JSON.stringify(outcomes.map(({ status, code, success }) => ({ status, code, success }))))
  const failure = outcomes.find(({ status, code, success }) => status >= 400 || success === false || (code !== undefined && code !== 0 && code !== '0'))
  if (failure) { pendingPhone = ''; return { state: 'send_failed', reason: failure.message || '小红书拒绝发送验证码' } }
  const countdown = await tab.getByText(/\d+\s*秒后重新获取|\d+\s*s后重新获取|重新获取\s*\d+/).count()
  if (!outcomes.length && !countdown) { pendingPhone = ''; return { state: 'send_unconfirmed' } }
  pendingPhone = phone
  return { state: 'needs_code' }
}

async function verify(code, query) {
  if (!pendingPhone || !/^\d{6}$/.test(code)) return { state: 'invalid_code' }
  const tab = await browserPage()
  const input = tab.getByPlaceholder('输入验证码')
  await input.fill(code)
  const loginResponses = []
  const watch = (response) => {
    if (/xiaohongshu\.com/.test(response.url()) && /login/i.test(response.url())) loginResponses.push(response)
  }
  tab.on('response', watch)
  try {
    const button = tab.getByRole('button', { name: '登录', exact: true }).first()
    try { await button.click({ timeout: 5000 }) }
    catch (error) {
      if (await tab.getByText('滑块').count() || await tab.getByText('安全验证').count()) return { state: 'challenge' }
      // The web login panel sometimes keeps an invisible layer over its
      // active button. Dispatch the same button click through the DOM.
      if (!await button.isVisible().catch(() => false)) return { state: 'login_form_lost' }
      await button.evaluate((element) => element.click())
    }
    await tab.waitForTimeout(5000)
  } finally { tab.off('response', watch) }
  const outcomes = await Promise.all(loginResponses.map(async (response) => {
    let data = {}
    try { data = await response.json() } catch (_) {}
    return { path: new URL(response.url()).pathname, status: response.status(), code: data.code, success: data.success,
      message: String(data.msg || data.message || '').slice(0, 100) }
  }))
  console.log('XHS login request:', JSON.stringify(outcomes.map(({ path, status, code, success }) => ({ path, status, code, success }))))
  const rejected = outcomes.find(({ status, code, success }) => status >= 400 || success === false || (code !== undefined && code !== 0 && code !== '0'))
  if (rejected) {
    if (rejected.status === 471) {
      const checked = outcomes.some(r => r.path.endsWith('/check_code') && r.status === 200 && r.success === true)
      return { state: checked ? 'login_blocked' : 'challenge' }
    }
    if (rejected.status === 429) return { state: 'rate_limited' }
    if (/验证码|校验码|过期/.test(rejected.message)) return { state: 'invalid_code' }
    if (/频繁|稍后/.test(rejected.message)) return { state: 'rate_limited' }
    return { state: 'login_rejected' }
  }
  if (!outcomes.length && await state(tab) === 'needs_login') return { state: 'verify_unconfirmed' }
  // A successful login response can leave the modal visible briefly. Search
  // again with the persisted browser cookies to verify the actual session.
  const result = await search(query)
  if (result.state === 'needs_login') {
    pendingPhone = ''
    return { state: 'login_form_lost' }
  }
  if (result.state === 'done' || result.state === 'empty') pendingPhone = ''
  return { ...result, phone_verified: result.state === 'done' || result.state === 'empty' }
}

async function handle(request, response) {
  if (!secureEqual((request.headers.authorization || '').replace(/^Bearer /i, ''))) {
    send(response, 401, { error: 'unauthorized' }); return
  }
  let raw = ''
  for await (const chunk of request) {
    raw += chunk
    if (raw.length > 4096) { send(response, 413, { error: 'too_large' }); return }
  }
  let body
  try { body = raw ? JSON.parse(raw) : {} } catch (_) { send(response, 400, { error: 'invalid_json' }); return }
  const query = String(body.query || '').trim().slice(0, 80)
  try {
    const result = await serial(async () => {
      if (request.url === '/health') return { state: 'ready' }
      if (request.url === '/status') {
        // Polling must not destroy the code/QR panel while the user is
        // completing the site's extra authentication step.
        const tab = pendingPhone ? await browserPage() : await openSearch(query || '杭州')
        return { state: await state(tab) }
      }
      if (!query) return { state: 'invalid_query' }
      if (request.url === '/search') return search(query)
      if (request.url === '/start') return start(String(body.phone || ''), query)
      if (request.url === '/verify') return verify(String(body.code || ''), query)
      return { state: 'unknown_action' }
    })
    console.log('XHS action:', request.url, result.state)
    send(response, 200, result)
  } catch (error) {
    console.error('browser action failed:', String(error).slice(0, 1200))
    send(response, 503, { state: 'unavailable' })
  }
}

http.createServer(handle).listen(port, host, () => console.log(`XHS browser listening on ${host}:${port}`))
process.on('SIGTERM', async () => { if (context) await context.close(); process.exit(0) })
