const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

const pageSource = fs.readFileSync(path.join(__dirname, '../pages/planning/index.js'), 'utf8')
const template = fs.readFileSync(path.join(__dirname, '../pages/planning/index.wxml'), 'utf8')

function mount(responses, xhs = {}) {
  let page
  const calls = []
  const storage = {}
  const api = {
    getPlaceGuide: async () => xhs.guide || {},
    postChat: async (id, message) => { calls.push({ method: 'chat', message }); return responses.shift() },
    prefetchResearch: async () => { calls.push({ method: 'prefetch' }); return {} },
    getXhsGuides: async () => ({ mode: 'public_index', notes: [{ title: '杭州徒步路线', url: 'https://www.xiaohongshu.com/discovery/item/642be8f5000000000800c128', snippet: '杭州路线' }] }),
    getXhsDirectStatus: async () => xhs.status || { state: 'unavailable' },
    startXhsDirect: async () => xhs.start || { state: 'needs_code' },
    verifyXhsDirect: async () => xhs.verify || { state: 'done', notes: [{ title: '杭州徒步路线', url: 'https://www.xiaohongshu.com/explore/one' }] },
    skipXhsDirect: async () => { calls.push({ method: 'skip_xhs' }); return { state: 'skipped' } },
    getSession: async () => xhs.session || { data: { stage: 'selection', travel_requirement: { destination: '杭州', duration_days: 2 }, candidates: { experiences: { landmark: [{ name: '西湖' }] } } } },
    discoverStaysDining: async (city, kind, tier) => ({ results: kind === 'hotel'
      ? [{ place_id: 'marriott', name: '杭州 JW 万豪酒店', location: { lat: 30.2, lng: 120.1 } }]
      : [{ place_id: 'restaurant', name: '杭州酒家', location: { lat: 30.2, lng: 120.1 } }] }),
    getTripDays: async () => ({ plan_version: 1, days: [] }),
    applyPlaceAlternatives: async (id, payload) => { calls.push({method:'alternatives', id, payload}); return {plan_version:2, days:[]} },
    selectHotel: async (id, city, placeId, version) => { calls.push({ method: 'hotel', placeId, version }); return { plan_version: version + 1, days: [] } },
    selectRestaurant: async (id, city, placeId, meal, version) => { calls.push({ method: 'restaurant', placeId, meal, version }); return { plan_version: version + 1, days: [] } },
  }
  const wx = {
    getStorageSync: key => storage[key], setStorageSync: (key, value) => { storage[key] = value },
    removeStorageSync: key => { delete storage[key] },
    showToast: () => {}, setClipboardData: ({ data }) => { storage.copied = data },
  }
  vm.runInNewContext(pageSource, {
    require: key => key.endsWith('/utils/api') ? api : [],
    Page: definition => { page = definition }, wx,
    setInterval: () => 1, clearInterval: () => {},
  }, { filename: 'planning/index.js' })
  page.setData = patch => { Object.assign(page.data, patch) }
  return { page, calls, storage }
}

test('T12: no research or draft before preference confirmation', async () => {
  const { page, calls } = mount([
    { data: { stage: 'confirmation', travel_requirement: { destination: '杭州', duration_days: 2, num_travelers: 2 } } },
    { data: { stage: 'confirmation', travel_requirement: { destination: '杭州', duration_days: 2, num_travelers: 2, budget_tier: 'mid' } } },
    { data: { stage: 'selection', travel_requirement: { destination: '杭州', duration_days: 2, num_travelers: 2, confirmed: true },
      candidates: { experiences: { landmark: [{ name: '西湖' }] } } } },
  ])
  page.setData({ prompt: '杭州 2 天 2 人，预算 2000 元' })
  await page.submitIntent()
  assert.equal(page.data.phase, 'preferences')
  assert.equal(page.data.cityInput, '杭州')
  assert.equal(calls.length, 1)
  assert.equal(calls.some(call => call.method === 'prefetch'), false)
  assert.notEqual(page.data.phase, 'draft')
  const change = (index, field, value) => page.changeLeg({currentTarget:{dataset:{index, field}}, detail:{value}})
  change(0, 'mode', '1')
  await page.confirmPreferences()
  assert.equal(calls.length, 1)
  change(0, 'time', '13:30')
  change(1, 'mode', '2')
  change(1, 'time', '16:00')
  await page.confirmPreferences()
  assert.equal(calls.length, 1)
  for (const index of [0,1]) {
    page.legPatch(index,{stations:[{place_id:'pid'+index,name:index?'杭州东站':'杭州萧山国际机场'}]})
    page.chooseStation({currentTarget:{dataset:{index,row:0}}})
  }
  await page.confirmPreferences()
  assert.match(calls[1].message, /首日到达站点：pid0.*末日离开站点：pid1/)
  assert.match(calls[1].message, /首日到达：飞机13:30.*末日离开：火车16:00/)
  assert.equal(calls.length, 3)
  assert.match(calls[1].message, /目的地：杭州.*天数：2天.*人数：2人.*住宿预算档：舒适/)
  assert.equal(calls[2].message.startsWith('确认'), true)
  assert.equal(calls.some(call => call.method === 'prefetch'), false)
  assert.equal(page.data.phase, 'meals')
  assert.equal(template.includes('跳过并继续规划'), false)
})

test('T12: invalid city, days or travelers never starts research', async () => {
  const { page, calls } = mount([])
  page._tripId = 'trip-invalid'
  page.setData({ phase: 'preferences', cityInput: '', daysInput: '0', travelersInput: '0' })
  await page.confirmPreferences()
  assert.equal(calls.length, 0)
  assert.equal(page.data.phase, 'preferences')
})

test('T12: Chinese budget tier from requirement preselects a valid option', () => {
  const { page } = mount([])
  page.handleRequirementResult({ data: { stage: 'confirmation', travel_requirement: {
    destination: '杭州', duration_days: 2, num_travelers: 2, budget_tier: '舒适'
  } } })
  assert.equal(page.data.budgetTier, 'mid')
})

test('hotel and restaurant choices are real POIs and are applied after planning', async () => {
  const { page, calls } = mount([])
  page._tripId = 'test-trip'
  page.setData({ requirement: { destination: '杭州' }, phase: 'meals' })
  page.continueMeals()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(page.data.restaurantCandidates[0].place_id, 'restaurant')
  page.chooseRestaurant({ currentTarget: { dataset: { index: 0 } } })
  page.continueRestaurants()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(page.data.hotelCandidates[0].place_id, 'marriott')
  page.chooseHotel({ currentTarget: { dataset: { index: 0 } } })
  await page.advance({ data: { stage: 'done', itinerary: { days: [] }, review_report: { passed: true, score: 90 } } })
  const saved = calls.filter(call => call.method === 'alternatives')
  assert.equal(saved.length, 1)
  assert.equal(saved[0].id, 'test-trip')
  assert.deepEqual(JSON.parse(JSON.stringify(saved[0].payload)), {city:'杭州', plan_version:1, hotels:['marriott'], lunch:['restaurant'], dinner:[]})
})

test('museum off is independent of heritage and removes museums from automatic choices', async () => {
  const {page, calls} = mount([{data:{stage:'confirmation'}},{data:{stage:'selection',candidates:{experiences:{culture:[{name:'民族博物馆'},{name:'下司古镇'}]}}}}])
  page._tripId = 'pair'
  page.setData({phase:'preferences',cityInput:'贵阳、凯里', daysInput:'3', travelersInput:'2'})
  for (const index of [0,1,1]) page.toggleStyle({currentTarget:{dataset:{index}}})
  await page.confirmPreferences()
  assert.match(calls[0].message,/兴趣：人文；.*不想去：博物馆/)
  assert.equal(page.data.candidates.length,1)
  assert.equal(page.data.candidates[0].name,'下司古镇')
})

test('recommended selection reserves regional highlights despite rating imbalance', () => {
  const {page}=mount([])
  const candidates=['甲秀楼','黔灵山公园','普通公园','街区','下司古镇','西江千户苗寨'].map((name,i)=>({
    name,region:i<4?'贵阳':'凯里',choice:'want',rating:i<4?5:3
  }))
  page.setData({candidates,capacity:4,requirement:{region_preferences:['贵阳','凯里']}})
  page.applyRecommendedSelection()
  assert.deepEqual(Array.from(page.data.selectedPlaces,x=>x.name).sort(),['甲秀楼','黔灵山公园','下司古镇','西江千户苗寨'].sort())
})

test('day sheet returns to previous scroll position and ignores horizontal swipes', () => {
  let sheet
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../components/xj-bottom-sheet/index.js'),'utf8'),
    {Component:x=>{sheet=x},wx:{nextTick:f=>f()}})
  const ctx={...sheet.methods,_winH:800,_rpx:0.5,_day:0,data:{level:'half',dayIndex:0,topOffset:60,halfRatio:0.7*740/800,peekHeight:340,y:222},
    setData(d,cb){Object.assign(this.data,d);if(cb)cb()}}
  assert.ok(Math.abs(ctx.snaps().half-222)<0.1)
  ctx.remember({detail:{scrollTop:513}})
  for(const detail of [true,false]){
    ctx.data.detail=detail
    sheet.observers['detail, dayIndex'].call(ctx,detail,0)
    assert.equal(ctx.data.offset,detail?0:513)
    ctx.remember({detail:{scrollTop:111}})
  }
  ctx.onStart({touches:[{clientX:100,clientY:300}]})
  ctx.onMove({touches:[{clientX:200,clientY:298}]})
  assert.equal(ctx.data.y,222)
  ctx.onMove({touches:[{clientX:105,clientY:180}]})
  assert.equal(ctx.data.y,102)
})

test('opening a card again reads newly published notes', async () => {
  const guide = {visitor_notes:[]}
  const {page} = mount([], {guide})
  page.setData({candidates:[{name:'黄山风景区',place_id:'hs'}]})
  const event = {currentTarget:{dataset:{index:0}}}
  await page.openCandidatePlay(event)
  assert.equal(page.data.candidatePlay.notes.length,0)
  guide.visitor_notes = [{text:'从玉屏索道上山'}]
  await page.openCandidatePlay(event)
  assert.equal(page.data.candidatePlay.notes[0].text,'从玉屏索道上山')
  assert.ok(template.includes('candidatePlay.notes'))
})

test('planning play card keeps the description and adds time and child suggestions', async () => {
  const {page} = mount([])
  page.setData({candidates:[{name:'下司古镇',duration_minutes:90,children:[{name:'码头'},{name:'老街'}],detailed_description:'古镇沿河而建'}]})
  await page.openCandidatePlay({currentTarget:{dataset:{index:0}}})
  assert.match(page.data.candidatePlay.play.visit.join(' '), /90.*码头.*老街/)
  assert.equal(page.data.candidatePlay.play.background,'古镇沿河而建')
})

test('T10: planning UI has no online-search switch', () => {
  assert.equal(template.includes('是否联网'), false)
  assert.equal(template.includes('联网开关'), false)
  assert.equal(template.includes('bindchange="toggleOnline'), false)
  assert.match(template, /确认，开始规划/)
})

test('T14: picker is skipped only when main candidates fit and user did not opt in', async () => {
  const { page } = mount([])
  const result = { data: {
    stage: 'selection', travel_requirement: { destination: '杭州', duration_days: 2, daily_attraction_count: 3 },
    candidates: { experiences: { landmark: [{ name: '西湖' }, { name: '灵隐寺' }], local_life: [{ name: '白塔公园', selection_channel: 'niche' }] } },
  } }
  page.setData({ requirement: result.data.travel_requirement })
  await page.advance(result)
  assert.equal(page.data.phase, 'meals')
  assert.equal(page.data.selectedPlaces.length, 3)
  page.setData({ wantSelfSelect: true })
  await page.advance(result)
  assert.equal(page.data.phase, 'selection')
})

test('T01: opening a play card does not change its choice', async () => {
  const { page } = mount([])
  page.setData({ candidates: [{ name: '白塔公园', choice: 'optional', short_description: '杭州特色公园' }] })
  await page.openCandidatePlay({ currentTarget: { dataset: { index: 0 } } })
  assert.equal(page.data.candidates[0].choice, 'optional')
  assert.equal(page.data.candidatePlay.name, '白塔公园')
})

test('choice: user marked 必去 can return to 想去; requirement 必去 remains fixed', () => {
  const { page } = mount([])
  page.setData({ capacity: 2, candidates: [{ name: '西湖', choice: 'want' }, { name: '灵隐寺', choice: 'must', fixedMust: true }] })
  page.chooseCandidatePlay({ currentTarget: { dataset: { index: 0, choice: 'must' } } })
  assert.equal(page.data.candidates[0].choice, 'must')
  page.cycleChoice({ currentTarget: { dataset: { index: 0 } } })
  assert.equal(page.data.candidates[0].choice, 'want')
  page.cycleChoice({ currentTarget: { dataset: { index: 1 } } })
  assert.equal(page.data.candidates[1].choice, 'must')
})

test('authenticated XHS session remains visible in selection', async () => {
  const { page } = mount([], { status: { state: 'done', notes: [{ title: '杭州攻略', url: 'https://www.xiaohongshu.com/explore/one' }] } })
  page._tripId = 'trip-xhs-visible'
  page.setData({ phase: 'planning' })
  await page.startXhsFlow()
  assert.match(page.data.xhsInfo, /小红书攻略/)
  assert.equal(page.data.xhsNotes.length, 1)
  assert.match(template, /小红书补充攻略/)
})

test('T07: no session opens one planning sheet; code submission immediately searches', async () => {
  const { page, storage } = mount([], { status: { state: 'needs_login' } })
  page._tripId = 'trip-confirmed'
  page.setData({ phase: 'planning', xhsPhone: '13800138000' })
  await page.startXhsFlow()
  assert.equal(page.data.showXhsSheet, true)
  assert.equal(page.data.xhsState, 'confirm')
  page.onXhsPhoneInput({ detail: { value: '13800138000' } })
  await page.confirmXhs()
  assert.equal(page.data.xhsState, 'code')
  page.onXhsCodeInput({ detail: { value: '123456' } })
  await page.verifyXhs()
  assert.equal(page.data.showXhsSheet, false)
  assert.equal(page.data.xhsNotes.length, 1)
  assert.equal(storage['travel-agent:xhs-last-phone'], '13800138000')
  assert.match(template, /验证并开始搜索/)
})

test('T08: skipping XHS keeps planning and shows fallback', async () => {
  const { page, calls } = mount([], { status: { state: 'needs_login' } })
  page._tripId = 'trip-confirmed'
  page.setData({ phase: 'planning' })
  await page.startXhsFlow()
  await page.skipXhs()
  assert.equal(page.data.phase, 'planning')
  assert.equal(page.data.showXhsSheet, false)
  assert.match(page.data.xhsInfo, /知识库继续规划/)
  assert.equal(calls.some(call => call.method === 'skip_xhs'), true)
})

test('T07: an unconfirmed SMS request never claims that a code was sent', async () => {
  const { page } = mount([], { start: { state: 'send_unconfirmed' } })
  page._tripId = 'trip-confirmed'
  page.setData({ phase: 'planning', xhsPhone: '13800138000' })
  await page.confirmXhs()
  assert.equal(page.data.xhsState, 'failed')
  assert.match(page.data.xhsError, /未能确认验证码已发送/)
})

test('T07: uncertain login stays on the code form with a specific retry message', () => {
  const { page } = mount([])
  page.setData({ xhsState: 'loading', xhsBusy: true })
  page.handleXhsAction({ state: 'verify_unconfirmed' })
  assert.equal(page.data.xhsState, 'code')
  assert.match(page.data.xhsError, /尚未确认登录成功/)
})

test('T07: extra account verification points to the computer browser', () => {
  const { page } = mount([])
  page.handleXhsAction({ state: 'challenge' })
  assert.equal(page.data.xhsState, 'failed')
  assert.match(page.data.xhsError, /电脑弹出的小红书页面/)
})

test('T08: an interrupted response resumes the existing server-side trip', async () => {
  const { page } = mount([])
  page._tripId = 'trip-confirmed'
  page.setData({ phase: 'error', planningError: 'fail interrupted', wantSelfSelect: true })
  await page.retry()
  assert.equal(page.data.phase, 'selection')
  assert.equal(page.data.planningError, '')
  assert.equal(page.data.candidates.length, 1)
})

test('T08: reopening planning offers resume without blocking a new trip', async () => {
  const { page, storage } = mount([])
  storage['travel-agent:planning-trip-id'] = 'trip-confirmed'
  page.loadProfile = async () => {}
  page.onLoad()
  assert.equal(page.data.phase, 'input')
  assert.equal(page.data.pendingTripId, 'trip-confirmed')
  await page.resumePreviousTrip()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(page._tripId, 'trip-confirmed')
  assert.equal(page.data.phase, 'meals')
})

test('T08: a new request replaces the previous pending trip', async () => {
  const { page, storage } = mount([{ data: { stage: 'confirmation', travel_requirement: { destination: '北京', duration_days: 2, num_travelers: 2 } } }])
  storage['travel-agent:planning-trip-id'] = 'trip-old'
  page.loadProfile = async () => {}
  page.onLoad()
  page.setData({ prompt: '北京两天两人' })
  await page.submitIntent()
  assert.equal(page.data.phase, 'preferences')
  assert.notEqual(page._tripId, 'trip-old')
  assert.equal(storage['travel-agent:planning-trip-id'], page._tripId)
})

test('HTTP 471 after SMS uses labelled public results without resending a code', async () => {
  const { page } = mount([])
  page._tripId = 'trip-confirmed'
  await page.handleXhsAction({ state: 'login_blocked' })
  assert.equal(page.data.showXhsSheet, false)
  assert.match(page.data.xhsInfo, /未放行登录/)
  assert.match(page.data.xhsNotes[0].title, /公开索引/)
})
