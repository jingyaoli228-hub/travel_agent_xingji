const config = require("../config")
const { apiBaseUrl } = config
const localApi = config.transport === 'local-demo' ? require('./local-api') : null

function getAccessToken() {
  if (config.authMode === 'trial' && config.trialAccessKey) return Promise.resolve('')
  const token = wx.getStorageSync('travel-agent:access-token')
  const expiresAt = Number(wx.getStorageSync('travel-agent:access-token-exp') || 0)
  if (token && expiresAt - Date.now() > 60 * 1000) return Promise.resolve(token)
  return new Promise((resolve, reject) => {
    wx.login({
      success: login => {
        if (!login.code) return reject(new Error('微信登录失败，请重新打开小程序'))
        wx.request({
          url: `${apiBaseUrl}/api/auth/wechat`, method: 'POST', data: { code: login.code },
          header: { 'content-type': 'application/json' }, timeout: 15000,
          success: response => {
            if (response.statusCode < 200 || response.statusCode >= 300 || !response.data.access_token) {
              return reject(new Error((response.data && response.data.detail) || '微信登录失败'))
            }
            wx.setStorageSync('travel-agent:access-token', response.data.access_token)
            wx.setStorageSync('travel-agent:access-token-exp', Date.now() + Number(response.data.expires_in || 0) * 1000)
            wx.setStorageSync('travel-agent:user-id', response.data.user_id)
            resolve(response.data.access_token)
          },
          fail: err => reject(new Error(err.errMsg || '微信登录服务不可用'))
        })
      },
      fail: err => reject(new Error(err.errMsg || '微信登录失败'))
    })
  })
}

function request(path, options = {}) {
  return new Promise(async (resolve, reject) => {
    let token = ''
    try { if (!localApi) token = await getAccessToken() } catch (error) { reject(error); return }
    wx.request({
      url: `${apiBaseUrl}${path}`,
      method: options.method || "GET",
      data: options.data,
      header: {
        "content-type": "application/json",
        ...(config.authMode === 'trial' && config.trialAccessKey ? { "X-Xingji-Trial-Key": config.trialAccessKey } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(options.header || {})
      },
      timeout: options.timeout || 60000,
      success(res) {
        if (res.statusCode >= 200 && res.statusCode < 300) resolve(res.data)
        else {
          const detail = res.data && res.data.detail
          const error = new Error(typeof detail === "string" ? detail : (detail && detail.message) || `请求失败 (${res.statusCode})`)
          error.statusCode = res.statusCode
          error.detail = detail
          reject(error)
        }
      },
      fail(err) { reject(new Error(err.errMsg || "网络连接失败")) }
    })
  })
}

function parseSse(payload) {
  if (payload && typeof payload === "object") return payload
  const blocks = String(payload || "").split(/\n\n+/)
  let finalEvent = null
  blocks.forEach((block) => {
    const line = block.split("\n").find((item) => item.indexOf("data: ") === 0)
    if (!line) return
    try {
      const event = JSON.parse(line.slice(6))
      if (event.type === "final") finalEvent = event
    } catch (_) {}
  })
  if (!finalEvent) throw new Error("服务未返回完整对话结果")
  return finalEvent
}

function postChat(sessionId, message, userId) {
  if (localApi) return localApi.postChat(sessionId, message, userId)
  return request("/api/chat/stream", {
    method: "POST",
    data: { session_id: sessionId, user_id: userId, message },
    timeout: 180000
  }).then(parseSse)
}

function getPlanningContext(userId) {
  if (localApi) return localApi.getPlanningContext(userId)
  return request(`/api/users/${encodeURIComponent(userId)}/planning-context`, { timeout: 15000 })
}

function getResearchStatus(sessionId) {
  if (localApi) return localApi.getResearchStatus(sessionId)
  return request(`/api/research/status?session_id=${encodeURIComponent(sessionId)}`, { timeout: 15000 })
}

function getXhsGuides(sessionId) {
  if (localApi && localApi.getXhsGuides) return localApi.getXhsGuides(sessionId)
  if (localApi) return Promise.resolve({ mode: 'public_index', notes: [] })
  return request(`/api/guides/xhs?session_id=${encodeURIComponent(sessionId)}`, { timeout: 45000 })
}

function getXhsDirectStatus(sessionId) {
  if (localApi) return Promise.resolve({ state: 'unavailable' })
  return request(`/api/xhs/status?session_id=${encodeURIComponent(sessionId)}`, { timeout: 45000 })
}

function startXhsDirect(sessionId, phone) {
  if (localApi) return Promise.resolve({ state: 'unavailable' })
  return request('/api/xhs/start', { method: 'POST', data: { session_id: sessionId, phone }, timeout: 65000 })
}

function verifyXhsDirect(sessionId, code) {
  if (localApi) return Promise.resolve({ state: 'unavailable' })
  return request('/api/xhs/verify', { method: 'POST', data: { session_id: sessionId, code }, timeout: 65000 })
}

function searchXhsDirect(sessionId) {
  if (localApi) return Promise.resolve({ state: 'unavailable' })
  return request('/api/xhs/search', { method: 'POST', data: { session_id: sessionId }, timeout: 65000 })
}

function skipXhsDirect(sessionId) {
  if (localApi) return Promise.resolve({ state: 'skipped' })
  return request('/api/xhs/skip', { method: 'POST', data: { session_id: sessionId }, timeout: 15000 })
}

function prefetchResearch(sessionId, travelRequirement) {
  if (localApi && localApi.prefetchResearch) return localApi.prefetchResearch(sessionId, travelRequirement)
  if (localApi) return Promise.resolve({ status: 'skipped' })
  return request('/api/research/prefetch', {
    method: 'POST', data: { session_id: sessionId, travel_requirement: travelRequirement }, timeout: 15000
  })
}

function getSession(sessionId) {
  if (localApi) return localApi.getSession(sessionId)
  return request(`/api/session/${encodeURIComponent(sessionId)}`, { timeout: 30000 })
}

function getTripOverview(tripId) {
  if (localApi) return localApi.getTripOverview(tripId)
  return request(`/api/trips/${encodeURIComponent(tripId)}/overview`, { timeout: 120000 })
}
function getTripDays(tripId) {
  if (localApi) return localApi.getTripOverview(tripId).then(overview => ({ days: overview.days || [], plan_version: overview.plan_version || 1 }))
  return request(`/api/trips/${encodeURIComponent(tripId)}/days`, { timeout: 30000 })
}

function rollbackPatch(tripId, planVersion) {
  if (localApi) return localApi.rollbackPatch(tripId, planVersion)
  return request(`/api/trips/${encodeURIComponent(tripId)}/rollback-patch`, {
    method: "POST",
    data: { plan_version: planVersion, request_id: `undo-${Date.now()}` },
    timeout: 30000
  })
}

function autocompletePlaces(query, city, latitude, longitude, radiusMeters) {
  if (localApi) return localApi.autocompletePlaces(query, city, latitude, longitude)
  const params = [`q=${encodeURIComponent(query)}`, `city=${encodeURIComponent(city || '')}`]
  if (latitude != null) params.push(`latitude=${encodeURIComponent(latitude)}`)
  if (longitude != null) params.push(`longitude=${encodeURIComponent(longitude)}`)
  if (radiusMeters != null) params.push(`radius_meters=${encodeURIComponent(radiusMeters)}`)
  return request(`/api/places/autocomplete?${params.join('&')}`, { timeout: 30000 })
}

function selectTerminal(tripId,leg,placeId,version) {
  return request('/api/trips/'+encodeURIComponent(tripId)+'/terminals',{method:'POST',timeout:120000,
    data:{leg,place_id:placeId,plan_version:version,request_id:'station-'+Date.now()}})
}

function terminals(city, mode, keyword) {
  return request(`/api/places/terminals?city=${encodeURIComponent(city)}&mode=${encodeURIComponent(mode)}&keyword=${encodeURIComponent(keyword || '')}`, {timeout:30000})
}

function discoverStaysDining(city, kind, tier, keyword) {
  if (localApi && localApi.discoverStaysDining) return localApi.discoverStaysDining(city, kind, tier, keyword)
  if (localApi) return Promise.resolve({ results: [] })
  return request(`/api/places/stays-dining?city=${encodeURIComponent(city)}&kind=${encodeURIComponent(kind)}&tier=${encodeURIComponent(tier || 'mid')}&keyword=${encodeURIComponent(keyword || '')}`, { timeout: 45000 })
}

function selectHotel(tripId, city, placeId, version) {
  if (localApi) return Promise.resolve({ plan_version: version, days: [] })
  return request(`/api/trips/${encodeURIComponent(tripId)}/hotels/select`, { method: 'POST',
    data: { city, place_id: placeId, plan_version: version, request_id: `hotel-${Date.now()}` }, timeout: 120000 })
}

function mealOptions(tripId, dayId, itemId, keyword) {
  if (localApi) return Promise.reject(new Error('请联网后选择餐厅'))
  return request(`/api/trips/${encodeURIComponent(tripId)}/days/${encodeURIComponent(dayId)}/meals/${encodeURIComponent(itemId)}?keyword=${encodeURIComponent(keyword)}`, { timeout: 45000 })
}

function selectRestaurant(tripId, city, placeId, meal, version, dayId, itemId) {
  if (localApi) return Promise.resolve({ plan_version: version, days: [] })
  return request(`/api/trips/${encodeURIComponent(tripId)}/restaurants/select`, { method: 'POST',
    data: { city, place_id: placeId, meal, day_id: dayId, item_id: itemId, plan_version: version, request_id: `restaurant-${Date.now()}-${meal}` }, timeout: 120000 })
}

function previewInsert(tripId, dayId, payload) {
  if (localApi) return localApi.previewInsert(tripId, dayId, payload)
  return request(`/api/trips/${encodeURIComponent(tripId)}/days/${encodeURIComponent(dayId)}/preview-insert`, {
    method: 'POST', data: payload, timeout: 120000
  })
}

function applyPatch(tripId, payload) {
  if (localApi) return localApi.applyPatch(tripId, payload)
  return request(`/api/trips/${encodeURIComponent(tripId)}/apply-patch`, {
    method: 'POST', data: payload, timeout: 120000
  })
}

function reorderDay(tripId, dayId, payload) {
  if (localApi && localApi.reorderDay) return localApi.reorderDay(tripId, dayId, payload)
  return request(`/api/trips/${encodeURIComponent(tripId)}/days/${encodeURIComponent(dayId)}/reorder`, {
    method: 'POST', data: payload, timeout: 120000
  })
}

function previewReorder(tripId, dayId, payload) {
  if (localApi && localApi.previewReorder) return localApi.previewReorder(tripId, dayId, payload)
  return request(`/api/trips/${encodeURIComponent(tripId)}/days/${encodeURIComponent(dayId)}/preview-reorder`, {
    method: 'POST', data: payload, timeout: 120000
  })
}

function setItemLock(tripId, dayId, itemId, payload) {
  if (localApi && localApi.setItemLock) return localApi.setItemLock(tripId, dayId, itemId, payload)
  return request(`/api/trips/${encodeURIComponent(tripId)}/days/${encodeURIComponent(dayId)}/items/${encodeURIComponent(itemId)}/lock`, {
    method: 'POST', data: payload, timeout: 30000
  })
}

function deleteItem(tripId, dayId, itemId, payload) {
  if (localApi && localApi.deleteItem) return localApi.deleteItem(tripId, dayId, itemId, payload)
  return request(`/api/trips/${encodeURIComponent(tripId)}/days/${encodeURIComponent(dayId)}/items/${encodeURIComponent(itemId)}/delete`, {
    method: 'POST', data: payload, timeout: 120000
  })
}

function listTrips(userId) { return localApi ? localApi.listTrips(userId) : request(`/api/trips?user_id=${encodeURIComponent(userId)}`, { timeout: 30000 }) }
function deleteTrip(tripId) { return localApi ? localApi.deleteTrip(tripId) : request(`/api/trips/${encodeURIComponent(tripId)}`, { method: 'DELETE', timeout: 30000 }) }
function copyTrip(tripId, userId) { return localApi ? localApi.copyTrip(tripId, userId) : request(`/api/trips/${encodeURIComponent(tripId)}/copy`, { method: 'POST', data: { user_id: userId }, timeout: 30000 }) }
function getTripInsight(tripId) { return localApi ? localApi.getTripInsight(tripId) : request(`/api/trips/${encodeURIComponent(tripId)}/insight`, { timeout: 30000 }) }
function getPlaceGuide(placeId) { return request(`/api/places/${encodeURIComponent(placeId)}/guide`, { timeout: 30000 }) }
function parseXhs(userId, content) { return localApi ? localApi.parseXhs(userId, content) : request('/api/imports/xhs/parse', { method: 'POST', data: { user_id: userId, content }, timeout: 120000 }) }
function storeXhs(payload) { return localApi ? localApi.storeXhs(payload) : request('/api/imports/xhs/store', { method: 'POST', data: payload, timeout: 60000 }) }
function listXhsImports() { return localApi && localApi.listXhsImports ? localApi.listXhsImports() : (localApi ? Promise.resolve({ imports: [] }) : request('/api/imports/xhs', { timeout: 30000 })) }

function ensureDemo() {
  return localApi ? localApi.ensureDemo() : Promise.resolve({ tripId: '', overview: null })
}

module.exports = {
  authenticate: getAccessToken,
  postChat, getResearchStatus, getXhsGuides, getXhsDirectStatus, startXhsDirect, verifyXhsDirect, searchXhsDirect, skipXhsDirect,
  prefetchResearch, getSession, getPlanningContext, getTripOverview, getTripDays, rollbackPatch,
  autocompletePlaces, terminals, selectTerminal, discoverStaysDining, selectHotel, selectRestaurant, mealOptions, previewInsert, applyPatch, reorderDay, previewReorder, setItemLock, deleteItem,
  listTrips, deleteTrip, copyTrip, getTripInsight, getPlaceGuide,
  parseXhs, storeXhs, listXhsImports, ensureDemo, isLocalMode: Boolean(localApi),
  demoTripId: localApi ? localApi.DEMO_TRIP_ID : ''
}

module.exports.applyPlaceAlternatives = (tripId, data) => request(`/api/trips/${encodeURIComponent(tripId)}/place-alternatives`, { method: 'POST', data, timeout: 30000 })
