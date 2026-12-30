const api = require('../../utils/api')
const playcards = require('../../data/beijing-top20-playcards')

const STYLE_OPTIONS = ['人文古迹', '博物馆', '美食', '拍照', '自然']
const PACE_OPTIONS = ['特种兵', '适中', '松弛']
const WAKE_OPTIONS = [{ label: '早起', time: '07:00' }, { label: '正常', time: '08:30' }, { label: '晚起', time: '10:00' }]
const STYLE_TO_INTEREST = {
  '人文古迹': '人文', '博物馆': '博物馆', '美食': '美食', '拍照': '摄影', '自然': '自然'
}

function newTripId() {
  return `trip-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
}

function flattenCandidates(candidates) {
  const groups = (candidates && candidates.experiences) || {}
  const rows = []
  Object.keys(groups).forEach(group => {
    ;(groups[group] || []).forEach(item => rows.push(Object.assign({ group, choice: 'want', child_count: (item.children || []).length }, item)))
  })
  return rows
}

function requirementDays(requirement) {
  return Number((requirement && requirement.duration_days) || 3)
}

function budgetTierValue(value) {
  return ({ budget: 'budget', '经济': 'budget', mid: 'mid', '舒适': 'mid', upscale: 'upscale', '高端': 'upscale', '豪华': 'upscale', luxury: 'luxury', '顶奢': 'luxury' })[value] || 'mid'
}

function matchesRequiredName(candidate, requested) {
  const item = String(candidate || '').replace(/[\s·・（）()\-—_/]/g, '')
  const name = String(requested || '').replace(/[\s·・（）()\-—_/]/g, '')
  return Boolean(name && (item.includes(name) || name.includes(item) || (name.startsWith('杭钢') && item.includes('杭州钢铁'))))
}

Page({
  data: {
    navH: 64, phase: 'input', prompt: '', busy: false, pendingTripId: '', existingDraft: false,
    clarificationText: '', clarificationReply: '',
    styles: STYLE_OPTIONS.map(label => ({ label, selected: false })),
    paces: PACE_OPTIONS.map(label => ({ label, selected: label === '适中' })),
    wakes: WAKE_OPTIONS.map(item => ({ ...item, selected: item.label === '正常' })),
    mustGo: '', avoid: '', profileHint: '', requirement: {},
    cityInput: '', daysInput: '', travelersInput: '', budgetTier: 'mid', wantSelfSelect: false,
    travelModes: ['暂不确定', '飞机', '火车', '预计时间'],
    legs: [{label:'首日到达', mode:0, time:''}, {label:'末日离开', mode:0, time:''}],
    progressText: '正在理解需求…', progressStep: 0, daySkeletons: [],
    candidates: [], selectedCount: 0, capacity: 0, overflow: 0,
    mealTypes: ['本地菜'], mealOptions: ['本地菜','面食','清淡','素食','火锅','咖啡简餐','随便'].map(label => ({ label, selected: label === '本地菜' })),
    restaurantNotes: '', restaurantKeyword: '本地菜', restaurantMeal: 'lunch', restaurantCandidates: [], selectedRestaurants: {},
    hotelTier: 'mid', hotelSkipped: false, hotelKeyword: '', hotelCandidates: [], selectedHotel: null, hotelAlternatives: [], restaurantAlternatives: { lunch: [], dinner: [] }, alternativeIds: {},
    placesLoading: false, placesError: '', placeCities: [], placeCity: '',
    hotelOptions: [{value:'budget',label:'经济'},{value:'mid',label:'舒适'},{value:'upscale',label:'豪华'},{value:'luxury',label:'顶奢'}],
    candidatePlay: null, selectedPlaces: [], excludedPlaces: [],
    draftDays: [], score: 0, qualityStatus: 'unknown', issues: [], planningError: '',
    partialDays: [], xhsNotes: [], xhsLoading: false, xhsLoaded: false,
    xhsError: '', showXhsSheet: false, xhsState: 'checking', xhsPhone: '', xhsCode: '',
    xhsBusy: false, xhsInfo: ''
  },

  onLoad(options = {}) {
    const prompt = wx.getStorageSync('travel-agent:draft-prompt') || ''
    wx.removeStorageSync('travel-agent:draft-prompt')
    this.setData({ prompt })
    this.loadProfile()
    const pendingTripId = wx.getStorageSync('travel-agent:planning-trip-id')
    if (options.resume) {
      this.setData({ pendingTripId: decodeURIComponent(options.resume) })
      return this.resumePreviousTrip()
    }
    if (pendingTripId && !prompt) this.setData({ pendingTripId })
  },

  onHide() { this.saveProgress() },
  onUnload() { this.saveProgress(); this._unloaded = true; this.stopProgress() },
  saveProgress() {
    if (!this._tripId || this._opened || this._unloaded || this._restoring || this.data.phase === 'input') return
    const saved = {}
    for (const key of ['phase','prompt','styles','paces','wakes','legs','mustGo','avoid','cityInput','daysInput',
      'travelersInput','budgetTier','wantSelfSelect','mealTypes','mealOptions','restaurantNotes','restaurantKeyword',
      'restaurantMeal','hotelTier','hotelKeyword','hotelSkipped','placeCity','clarificationReply']) saved[key] = this.data[key]
    saved.choices = this.data.candidates.map(item => [item.place_id || item.name, item.choice])
    saved.applied = !!this._placesApplied
    try { wx.setStorageSync('travel-agent:progress:' + this._tripId, saved) } catch (_) {}
  },
  onNavReady(event) { this.setData({ navH: event.detail.totalHeight }) },
  goBack() { wx.navigateBack() },
  onPromptInput(event) { this.setData({ prompt: event.detail.value }) },
  async resumePreviousTrip() {
    if (!this.data.pendingTripId || this.data.busy) return
    this._tripId = this.data.pendingTripId
    this.setData({ phase: 'planning', busy: true })
    this._restoring = true
    try {
      if (!(await this.resumePlanning())) {
        this.stopProgress()
        const missing = this._missingSession
        if (missing && wx.getStorageSync('travel-agent:planning-trip-id') === this._tripId) wx.removeStorageSync('travel-agent:planning-trip-id')
        this.setData({ phase: 'input', busy: false, pendingTripId: missing ? '' : this._tripId,
          resumeError: missing ? '该行程已不存在' : '恢复失败，请重试。' + (this._resumeError && this._resumeError.message || '') })
        this._tripId = ''
      } else wx.setStorageSync('travel-agent:planning-trip-id', this._tripId)
    } finally { this._restoring = false }
  },
  onClarificationInput(event) { this.setData({ clarificationReply: event.detail.value }) },
  choosePrompt(event) { this.setData({ prompt: event.currentTarget.dataset.text }) },
  onMustInput(event) { this.setData({ mustGo: event.detail.value }) },
  onAvoidInput(event) { this.setData({ avoid: event.detail.value }) },
  onCityInput(event) {
    this.setData({ cityInput:event.detail.value, legs:this.data.legs.map(l => ({...l, station:null, stations:[], stationError:'', stationBusy:false})) })
  },
  changeLeg(event) {
    const {index, field} = event.currentTarget.dataset
    const legs = this.data.legs.map((leg, i) => {
      if (i !== Number(index)) return leg
      return field === 'mode' ? {label:leg.label, mode:Number(event.detail.value), time:'', station:null, stations:[], keyword:''} : {...leg, time:event.detail.value}
    })
    this.setData({legs})
    if (field === 'mode' && [1,2].includes(legs[index].mode) && api.terminals) return this.findStations(event)
  },
  legPatch(index, patch) {
    this.setData({legs:this.data.legs.map((leg,n) => n===Number(index) ? {...leg,...patch} : leg)})
  },
  stationInput(event) {
    const index = event.currentTarget.dataset.index
    this.legPatch(index,{keyword:event.detail.value, station:null, stations:[],stationBusy:false,request:null})
  },
  async findStations(event) {
    const index = event.currentTarget.dataset.index
    const leg = this.data.legs[index]
    const city = this.data.cityInput.trim()
    if (!city) return this.legPatch(index,{stationError:'请先填写目的地'})
    const request = (this._stationSeq || 0) + 1
    this._stationSeq = request
    this.legPatch(index,{stationBusy:true,stationError:'',station:null,stations:[],request})
    try {
      const result = await api.terminals(city.includes("贵阳") && city.includes("凯里") ? "贵州" : city,this.data.travelModes[leg.mode],leg.keyword)
      if (this.data.legs[index].request!==request || city!==this.data.cityInput.trim()) return
      const stations = result.results || []
      this.legPatch(index,{stations,stationBusy:false,stationError:stations.length ? '' : '没有匹配的站点，请输入全名重试'})
    } catch (err) {
      if (this.data.legs[index].request===request) this.legPatch(index,{stationBusy:false,stationError:'查询失败，请重新搜索'})
    }
  },
  chooseStation(event) {
    const {index,row} = event.currentTarget.dataset
    const station = this.data.legs[index].stations[row]
    this.legPatch(index,{station,stations:[],keyword:'',stationError:''})
  },
  onDaysInput(event) { this.setData({ daysInput: event.detail.value }) },
  onTravelersInput(event) { this.setData({ travelersInput: event.detail.value }) },
  chooseBudgetTier(event) { this.setData({ budgetTier: event.currentTarget.dataset.value }) },
  toggleSelfSelect() { this.setData({ wantSelfSelect: !this.data.wantSelfSelect }) },
  onRestaurantNotes(event) { this.setData({ restaurantNotes: event.detail.value }) },
  onRestaurantKeyword(event) { this.setData({ restaurantKeyword: event.detail.value }) },
  onHotelKeyword(event) { this.setData({ hotelKeyword: event.detail.value }) },
  chooseRestaurantMeal(event) { this.setData({ restaurantMeal: event.currentTarget.dataset.value }) },
  placeScope(requirement, cityInput) {
    const regions = requirement.region_preferences || []
    const names = regions.includes('贵阳') && regions.includes('凯里')
      ? regions : (cityInput || requirement.destination || '').split(/[、,，/]/)
    const placeCities = [...new Set(names.map(name => name.trim()).filter(Boolean))]
    return { placeCities, placeCity: placeCities.includes(this.data.placeCity) ? this.data.placeCity : placeCities[0] || '' }
  },
  switchPlaceCity(event) {
    this.setData({ placeCity: event.currentTarget.dataset.city })
    return this.data.phase === 'hotel' ? this.searchHotels() : this.searchRestaurants()
  },
  async searchRestaurants() {
    const requestId = (this._placeSearchId || 0) + 1
    this._placeSearchId = requestId
    const scope = this.placeScope(this.data.requirement, this.data.cityInput)
    if (!scope.placeCity) return this.setData({ placesLoading: false, placesError: '请先确认目的地城市' })
    this.setData({ ...scope, placesLoading: true, placesError: '', hotelCandidates: [], restaurantCandidates: [] })
    try {
      const result = await api.discoverStaysDining(scope.placeCity, 'restaurant', 'mid', this.data.restaurantKeyword.trim())
      if (requestId !== this._placeSearchId) return
      this.setData({ restaurantCandidates: result.results || [], placesLoading: false,
        placesError: (result.results || []).length ? '' : '该关键词暂无可定位的餐厅，请换个菜系或店名' })
    } catch (error) { if (requestId !== this._placeSearchId) return; this.setData({ placesLoading: false, placesError: error.message }) }
  },
  previewPlayPhoto(event) {
    wx.previewImage({ urls: this.data.candidatePlay.photos, current: event.currentTarget.dataset.url })
  },
  previewRestaurant(event) {
    const row = this.data.restaurantCandidates[Number(event.currentTarget.dataset.index)]
    if (row && row.photos && row.photos.length) wx.previewImage({ urls: row.photos, current: event.currentTarget.dataset.url })
  },
  chooseRestaurant(event) {
    const item = this.data.restaurantCandidates[Number(event.currentTarget.dataset.index)]
    if (!item) return
    this.toggleAlternative(this.data.restaurantMeal, item)
  },
  toggleAlternative(kind, item) {
    const list = kind === 'hotels' ? this.data.hotelAlternatives : this.data.restaurantAlternatives[kind]
    const exists = list.some(row => row.place_id === item.place_id)
    if (!exists && list.length >= 5) { wx.showToast({ title: '每类最多5个备选', icon: 'none' }); return }
    const next = exists ? list.filter(row => row.place_id !== item.place_id) : list.concat(item)
    const alternativeIds = { ...this.data.alternativeIds, [`${kind}:${item.place_id}`]: !exists }
    this._placesApplied = false
    if (kind === 'hotels') this.setData({ hotelAlternatives: next, alternativeIds, hotelSkipped: false })
    else this.setData({ restaurantAlternatives: { ...this.data.restaurantAlternatives, [kind]: next }, alternativeIds })
    this.saveProgress()
    if (this._tripId) wx.setStorageSync(`travel-agent:alternatives:${this._tripId}`, {
      hotelAlternatives: this.data.hotelAlternatives, restaurantAlternatives: this.data.restaurantAlternatives, alternativeIds
    })
  },
  removeAlternative(event) {
    this.toggleAlternative(event.currentTarget.dataset.kind, { place_id: event.currentTarget.dataset.id })
  },
  async searchHotels() {
    const requestId = (this._placeSearchId || 0) + 1
    this._placeSearchId = requestId
    const scope = this.placeScope(this.data.requirement, this.data.cityInput)
    if (!scope.placeCity) return this.setData({ placesLoading: false, placesError: '请先确认目的地城市' })
    this.setData({ ...scope, placesLoading: true, placesError: '', hotelCandidates: [], restaurantCandidates: [] })
    try {
      const result = await api.discoverStaysDining(scope.placeCity, 'hotel', this.data.hotelTier, this.data.hotelKeyword.trim())
      if (requestId !== this._placeSearchId) return
      this.setData({ hotelCandidates: result.results || [], placesLoading: false,
        placesError: (result.results || []).length ? '' : scope.placeCity + '暂无匹配酒店，可搜索具体店名或切换档位' })
    } catch (error) { if (requestId !== this._placeSearchId) return; this.setData({ placesLoading: false, placesError: error.message }) }
  },
  chooseHotel(event) {
    const item = this.data.hotelCandidates[Number(event.currentTarget.dataset.index)]
    if (item) this.toggleAlternative('hotels', item)
  },
  toggleMeal(event) {
    const value = event.currentTarget.dataset.value
    const mealOptions = this.data.mealOptions.map(item => item.label === value ? { ...item, selected: !item.selected } : item)
    this.setData({ mealOptions, mealTypes: mealOptions.filter(item => item.selected).map(item => item.label) })
  },
  chooseHotelTier(event) { this.setData({ hotelTier: event.currentTarget.dataset.value }, () => this.searchHotels()) },
  async openCandidatePlay(event) {
    const index = Number(event.currentTarget.dataset.index)
    const item = this.data.candidates[index]
    if (!item) return
    const local = /北京/.test(this.data.cityInput || item.address || '') &&
      playcards.find(card => item.name && (item.name === card.name || item.name.startsWith(card.name + '（')))
    const play = local ? {
      title: local.name, summary: local.why, duration: local.durationMinutes,
      children: (local.route || []).map(row => ({ name: row.title, detail: `${row.time} · ${row.desc}` })),
      route: local.route || [], mustSee: local.mustSee || [], skippable: local.skippable || [], tips: local.tips || [],
      sourceStatus: local.sourceStatus || '示例 · 需核实', sources: local.sources || []
    } : {
      title: item.name, summary: (item.why_recommended || [])[0] || item.short_description || '',
      duration: item.duration_minutes || 0, children: (item.children || []).map(row => ({ name: row.name, detail: row.description || '' })),
      route: [], mustSee: item.highlights || [], skippable: [], tips: item.drawbacks || item.disadvantages || [],
      sourceStatus: (item.source && item.source.title) || '联网资料待核实',
      sources: item.source && item.source.url ? [item.source] : []
    }
    play.background = item.detailed_description || item.short_description || ''
    play.reasons = [...new Set([...(item.why_recommended || []), ...(item.advantages || [])])].filter(x => x && x !== play.summary)
    const stops = play.children.map(x => x.name).filter(Boolean)
    const minutes = Number(play.duration)
    const focus = stops[0] || play.mustSee[0] || item.name
    const advice = /古镇|古街|老街|古城|村寨|苗寨/.test(item.name)
      ? '从老街主轴辨认街巷格局，再挑一条支巷慢走。拍摄居民和店内陈设前先征得同意。'
      : /山|公园|湖|瀑布|峡谷/.test(item.name)
        ? '先看步道坡度和回程出口，优先走景观集中的一段。雨后避开湿滑临水路段。'
        : /馆|展览/.test(item.name)
          ? '先查预约与闭馆日，到馆看楼层导览，选一个主题细看，再按剩余时间补临展。'
          : '先看入口导览，选最感兴趣的一处细看，再沿出口方向补看周边，避免折返。'
    play.visit = [advice, minutes >= 30 ? '按 ' + minutes + ' 分钟估算，留 ' + Math.ceil(minutes / 5) + ' 分钟进出和休息，其余时间优先看' + focus + '。' : '建议先确认开放时间和最晚入场时间。']
    if (stops.length > 1) play.visit.push('时间充裕可加看' + stops.slice(1, 4).join('、') + '，实际顺序以现场导览为准。')
    play.mustSeeText = play.mustSee.join('、') || '暂无可核实建议'
    play.skippableText = play.skippable.join('、') || '暂无可核实建议'
    if (item.place_id) {
      try {
        wx.setStorageSync('travel-agent:visit:' + item.place_id, {
          why: [play.summary, play.background].filter(Boolean).join(' '), tips: [...play.visit, ...play.tips],
          mustSee: play.mustSee, skippable: play.skippable, sources: play.sources, route: play.route,
          sourceStatus: play.sourceStatus, updatedAt: new Date().toISOString().slice(0, 10)
        })
      } catch (_) { /* A full cache should not prevent opening a card. */ }
    }
    this.setData({ candidatePlay: { ...item, index, play, expanded: false, loading: Boolean(item.place_id), guideMessage: '' } })
    if (!item.place_id) return
    try {
      const guide = await api.getPlaceGuide(item.place_id)
      const details = guide.details || {}
      const current = this.data.candidatePlay
      if (!current || current.index !== index || current.place_id !== item.place_id) return
      const photos = [...new Set((details.photos || []).filter(url => typeof url === 'string' && /^https:\/\//.test(url)))]
      this.setData({ candidatePlay: { ...current, story: guide.story, rating: details.rating || current.rating, hours: (details.opening_hours || []).join(" · "), address: details.address, notes: guide.visitor_notes || [], guide, photos, loading: false } })
    } catch (_) {
      const current = this.data.candidatePlay
      if (current && current.index === index) this.setData({ candidatePlay: { ...current, loading: false, guideMessage: '暂无可核实的地点攻略，以下玩法资料如标为示例请以现场信息为准。' } })
    }
  },
  copyNote(event) {
    const url = event.currentTarget.dataset.url
    if (/^https:\/\/(?:www\.weather\.com\.cn|gy\.bendibao\.com|zhuanti\.mct\.gov\.cn)\//.test(url) || /^https:\/\/www\.xiaohongshu\.com\/explore\/[a-f0-9]{24}$/.test(url)) wx.setClipboardData({data:url})
  },
  closeCandidatePlay() { this.setData({ candidatePlay: null }) },
  togglePlayExpanded() {
    const current = this.data.candidatePlay
    if (current) this.setData({ candidatePlay: { ...current, expanded: !current.expanded } })
  },
  onXhsPhoneInput(event) { this.setData({ xhsPhone: event.detail.value }) },
  onXhsCodeInput(event) { this.setData({ xhsCode: event.detail.value }) },
  async startXhsFlow() {
    if (!this._tripId) return
    try {
      const result = await api.getXhsDirectStatus(this._tripId)
      if (this.data.phase !== 'planning') return
      if (result.state === 'authenticated' || result.state === 'done') {
        const notes = result.notes || []
        this.setData({ xhsInfo: notes.length ? `已检索到 ${notes.length} 条小红书攻略` : '小红书已登录，正在检索本行程攻略…', xhsNotes: notes, xhsLoaded: notes.length > 0 })
        return
      }
      if (result.state === 'needs_login') {
        this.setData({ showXhsSheet: true, xhsState: 'confirm',
          xhsPhone: wx.getStorageSync('travel-agent:xhs-last-phone') || '' })
      } else {
        this.setData({ xhsInfo: '小红书暂不可用，已用联网攻略与知识库继续规划。' })
      }
    } catch (_) { this.setData({ xhsInfo: '小红书暂不可用，已用联网攻略与知识库继续规划。' }) }
  },
  async refreshXhsStatus() {
    if (!this._tripId) return
    try {
      const result = await api.getXhsDirectStatus(this._tripId)
      if (result.state === 'done') {
        const notes = result.notes || []
        this.setData({ xhsNotes: notes, xhsLoaded: true,
          xhsInfo: notes.length ? `已检索到 ${notes.length} 条小红书攻略` : '小红书已登录，暂无相关笔记' })
      }
    } catch (_) {}
  },
  async searchXhsNow() {
    if (!this._tripId || this.data.xhsBusy || this.data.xhsLoading) return
    this.setData({ xhsBusy: true, xhsInfo: '正在检索小红书攻略…' })
    try {
      const result = await api.searchXhsDirect(this._tripId)
      if (result.state === 'done') {
        const notes = result.notes || []
        this.setData({ xhsNotes: notes, xhsLoaded: true, xhsInfo: `已检索到 ${notes.length} 条小红书攻略` })
      } else if (result.state === 'needs_login') {
        this.setData({ showXhsSheet: true, xhsState: 'confirm', xhsInfo: '小红书需要重新登录' })
      } else {
        if (['challenge', 'ip_restricted', 'login_blocked'].includes(result.state)) return this.handleXhsAction(result)
        this.setData({ xhsInfo: result.state === 'empty' ? '未找到相关笔记，点下方可重新搜索。' :
          result.state === 'ip_restricted' ? '小红书限制了当前网络，暂时无法搜索。' :
          result.state === 'challenge' ? '请在电脑完成小红书扫码验证后重试' : '小红书搜索暂不可用，请稍后重试' })
      }
    } catch (error) { this.setData({ xhsInfo: error.message || '小红书搜索失败' }) }
    finally { this.setData({ xhsBusy: false }) }
  },
  async confirmXhs() {
    if (this.data.xhsBusy) return
    const phone = String(this.data.xhsPhone || '').trim()
    if (!/^1[3-9]\d{9}$/.test(phone)) {
      this.setData({ xhsError: '请输入 11 位手机号' }); return
    }
    this.setData({ xhsBusy: true, xhsState: 'loading', xhsError: '' })
    try { this.handleXhsAction(await api.startXhsDirect(this._tripId, phone)) }
    catch (_) { this.handleXhsAction({ state: 'unavailable' }) }
  },
  async verifyXhs() {
    if (this.data.xhsBusy) return
    const code = String(this.data.xhsCode || '').trim()
    if (!/^\d{6}$/.test(code)) { this.setData({ xhsError: '请输入 6 位验证码' }); return }
    this.setData({ xhsBusy: true, xhsState: 'loading', xhsError: '', xhsCode: '' })
    try { this.handleXhsAction(await api.verifyXhsDirect(this._tripId, code)) }
    catch (_) { this.handleXhsAction({ state: 'unavailable' }) }
  },
  handleXhsAction(result) {
    const state = result.state
    if (['login_blocked', 'ip_restricted'].includes(state)) {
      const reason = state === 'login_blocked' ? '短信校验已通过，但小红书未放行登录。' :
        '小红书限制了当前网络。'
      this.setData({ xhsBusy: false, showXhsSheet: false, xhsState: state, xhsCode: '' })
      return this.loadXhsGuides(reason)
    }
    if (state === 'empty' || (state === 'done' && !(result.notes || []).length)) {
      this.setData({ xhsBusy: false, showXhsSheet: true, xhsState: 'failed',
        xhsError: '本次没有找到相关笔记，可直接重新搜索，无需重新发送验证码。' })
      return
    }
    if (state === 'done') {
      wx.setStorageSync('travel-agent:xhs-last-phone', this.data.xhsPhone)
      this.setData({ xhsBusy: false, showXhsSheet: false, xhsState: 'done', xhsLoaded: true,
        xhsNotes: result.notes || [], xhsInfo: `已检索到 ${(result.notes || []).length} 条小红书攻略` })
      wx.showToast({ title: '已补充小红书攻略', icon: 'none' })
    } else if (state === 'needs_code') {
      this.setData({ xhsBusy: false, xhsState: 'code', xhsError: '' })
    } else if (state === 'invalid_code') {
      this.setData({ xhsBusy: false, xhsState: 'code', xhsError: '验证码错误或已过期' })
    } else if (state === 'verify_unconfirmed' || state === 'login_rejected') {
      this.setData({ xhsBusy: false, xhsState: 'code',
        xhsError: state === 'verify_unconfirmed' ? '尚未确认登录成功，请核对验证码后重试。' : '小红书未通过登录，请核对验证码或重新发送。' })
    } else {
      this.setData({ xhsBusy: false, showXhsSheet: true, xhsState: 'failed',
        xhsError: state === 'challenge' ? '请在电脑弹出的小红书页面完成扫码或安全验证，然后点重试。' :
          state === 'ip_restricted' ? '小红书限制了当前网络。' :
          state === 'rate_limited' ? '小红书操作频繁，请稍后重试。' :
          state === 'login_form_lost' ? '登录页面已刷新，请重新获取验证码。' :
          state === 'send_failed' ? '小红书未发送验证码，请稍后重试。' :
          state === 'send_unconfirmed' ? '未能确认验证码已发送，请稍后重试。' : '小红书暂不可用。' })
    }
  },
  async skipXhs() {
    this.setData({ showXhsSheet: false, xhsBusy: false,
      xhsInfo: '小红书暂不可用，已用联网攻略与知识库继续规划。' })
    try { await api.skipXhsDirect(this._tripId) } catch (_) {}
  },
  retryXhs() {
    this.setData({ showXhsSheet: false, xhsError: '' })
    return this.searchXhsNow()
  },
  stopXhsSheetTap() {},
  async loadXhsGuides(reason = '') {
    if (!this._tripId || this.data.xhsLoading) return
    const tripId = this._tripId
    this.setData({ xhsLoading: true, xhsError: '', xhsInfo: reason + '正在搜索公开索引…' })
    try {
      const result = await api.getXhsGuides(tripId)
      if (tripId !== this._tripId) return
      const notes = (result.notes || []).map(note => ({
        title: '【公开索引】' + note.title, url: note.url,
        excerpt: String(note.snippet || '').replace(/^Published:.*\n|^Author:.*\n|^Highlights:\s*/gm, '').trim().slice(0, 180)
      }))
      this.setData({ xhsNotes: notes, xhsLoading: false, xhsLoaded: true,
        xhsInfo: reason + (notes.length ? '公开索引找到 ' + notes.length + ' 条小红书笔记' : '公开索引未找到相关笔记，继续使用其他攻略。') })
    } catch (error) {
      if (tripId === this._tripId) this.setData({ xhsLoading: false, xhsLoaded: false, xhsInfo: reason + '公开索引暂不可用，可稍后重试。' })
    }
  },
  copyXhsLink(event) {
    const note = this.data.xhsNotes[Number(event.currentTarget.dataset.index)]
    if (note) wx.setClipboardData({ data: note.url })
  },
  stopCandidatePlayTap() {},
  chooseCandidatePlay(event) {
    const index = Number(event.currentTarget.dataset.index)
    const choice = event.currentTarget.dataset.choice
    if (this.data.candidates[index] && this.data.candidates[index].fixedMust && choice !== 'must') {
      wx.showToast({ title: '需求中指定的必去地点不能排除', icon: 'none' }); return
    }
    const candidates = this.data.candidates.map((item, idx) => idx === index ? { ...item, choice } : item)
    const selectedCount = candidates.filter(item => item.choice !== 'exclude').length
    this.setData({ candidates, candidatePlay: null, selectedCount, overflow: Math.max(selectedCount - this.data.capacity, 0) })
  },

  async loadProfile() {
    const userId = wx.getStorageSync('travel-agent:user-id') || 'owner'
    wx.setStorageSync('travel-agent:user-id', userId)
    try {
      const context = await api.getPlanningContext(userId)
      const profile = context.profile || {}
      const interests = profile.interests || []
      const styles = this.data.styles.map(item => ({
        ...item, selected: interests.includes(STYLE_TO_INTEREST[item.label] || item.label)
      }))
      this.setData({
        styles: this._stylesEdited ? this.data.styles : styles,
        profileHint: context.prefilled ? '已按你的历史偏好预填，带「上次」的可直接确认' : ''
      })
    } catch (_) {}
  },

  toggleOption(key, index) {
    const multiple = key === 'styles'
    const rows = this.data[key].map((item, idx) => ({
      ...item, selected: multiple ? (idx === index ? !item.selected : item.selected) : idx === index
    }))
    this.setData({ [key]: rows })
  },
  toggleStyle(event) { this._stylesEdited = true; this.toggleOption('styles', Number(event.currentTarget.dataset.index)) },
  choosePace(event) { this.toggleOption('paces', Number(event.currentTarget.dataset.index)) },
  chooseWake(event) { this.toggleOption('wakes', Number(event.currentTarget.dataset.index)) },

  async submitIntent() {
    const prompt = this.data.prompt.trim()
    if (!prompt || this.data.busy) return
    const tripId = newTripId()
    const userId = wx.getStorageSync('travel-agent:user-id') || 'owner'
    this._tripId = tripId
    this._existingDraft = false
    this._placesApplied = false
    this.setData({ existingDraft: false, requirement: {}, legs:[{label:'首日到达',mode:0,time:''},{label:'末日离开',mode:0,time:''}], cityInput: '', candidates: [], selectedPlaces: [], excludedPlaces: [],
      hotelAlternatives: [], restaurantAlternatives: { lunch: [], dinner: [] }, alternativeIds: {}, hotelSkipped: false,
      placeCity: '', hotelKeyword: '', restaurantKeyword: '本地菜', restaurantNotes: '', planningError: '', resumeError: '' })
    this.setData({ busy: true, pendingTripId: '' })
    try {
      const result = await api.postChat(tripId, prompt, userId)
      wx.setStorageSync('travel-agent:planning-trip-id', tripId)
      this.handleRequirementResult(result)
      this.saveProgress()
    } catch (error) {
      this.setData({ busy: false, planningError: error.message, phase: 'error' })
    }
  },

  handleRequirementResult(result) {
    const data = result.data || {}
    const requirement = data.travel_requirement || this.data.requirement || {}
    if (['clarification', 'region_confirmation'].includes(data.stage)) {
      this.setData({
        busy: false,
        phase: 'clarification',
        requirement,
        clarificationText: result.response || '还需要补充一点信息，才能继续规划。',
        clarificationReply: ''
      })
      return
    }
    const days = requirementDays(requirement)
    this.setData({
      busy: false,
      phase: 'preferences',
      requirement,
      cityInput: requirement.region_preferences && requirement.region_preferences.includes('凯里') && requirement.region_preferences.includes('贵阳')
        ? requirement.region_preferences.join('、') : requirement.destination || '',
      daysInput: String(requirement.duration_days || ''),
      travelersInput: String(requirement.num_travelers || requirement.traveler_count || ''),
      budgetTier: budgetTierValue(requirement.budget_tier || (wx.getStorageSync('travel-agent:last-preferences') || {}).budgetTier),
      daySkeletons: Array.from({ length: days }, (_, i) => ({ day: i + 1, ready: false }))
    })
  },

  async submitClarification() {
    const reply = this.data.clarificationReply.trim()
    if (!reply || this.data.busy || !this._tripId) return
    this.setData({ busy: true })
    try {
      const result = await api.postChat(this._tripId, reply, wx.getStorageSync('travel-agent:user-id') || 'owner')
      this.handleRequirementResult(result)
    } catch (error) {
      this.setData({ busy: false })
      wx.showToast({ title: error.message || '补充信息失败', icon: 'none' })
    }
  },

  selectedLabel(key) {
    return this.data[key].filter(item => item.selected).map(item => item.label)
  },

  async confirmPreferences() {
    if (this.data.busy || this.data.phase !== 'preferences' || !this._tripId) return
    const city = this.data.cityInput.trim()
    const days = Number(this.data.daysInput)
    const travelers = Number(this.data.travelersInput)
    if (!city || !Number.isInteger(days) || days < 1 || days > 30 || !Number.isInteger(travelers) || travelers < 1 || travelers > 30) {
      wx.showToast({ title: '请确认城市、1—30 天和 1—30 人', icon: 'none' })
      return
    }
    const styles = this.selectedLabel('styles')
    const [arrival, departure] = this.data.legs
    if (this.data.legs.some(leg => leg.mode && !leg.time)) {
      wx.showToast({title:'请填写时间或选暂不确定',icon:'none'})
      return
    }
    const missing = this.data.legs.find(leg => [1,2].includes(leg.mode) && !leg.station)
    if (missing) {
      wx.showToast({title:'请选择'+missing.label+(missing.mode===1?'机场':'火车站'),icon:'none'})
      return
    }
    const minutes = t => Number(t.slice(0,2))*60+Number(t.slice(3))
    if ([1,2].includes(departure.mode) && minutes(departure.time)<(departure.mode===1?120:45)) {
      wx.showToast({title:'请将前一晚纳入返程安排',icon:'none'})
      return
    }
    if (days === 1 && arrival.time && departure.time && minutes(arrival.time)+([0,60,30,0][arrival.mode]) >= minutes(departure.time)-([0,120,45,0][departure.mode])) {
      wx.showToast({title:'请留足出站和返程时间',icon:'none'})
      return
    }
    if (!styles.includes('博物馆') && /博物馆|博物院|museum/i.test(this.data.mustGo)) {
      wx.showToast({title: '必去含博物馆，请勾选或移除', icon: 'none'})
      return
    }
    const pace = this.selectedLabel('paces')[0] || '适中'
    const wakeOption = this.data.wakes.find(item => item.selected) || this.data.wakes[1]
    const wake = wakeOption.label
    const interests = [...new Set(styles.map(label => STYLE_TO_INTEREST[label] || label))]
    const details = [
      `目的地：${city}`, `天数：${days}天`, `人数：${travelers}人`,
      ...this.data.legs.map(leg => leg.label + '：' + this.data.travelModes[leg.mode] + leg.time),
      ...this.data.legs.filter(leg => leg.station).map(leg => leg.label + '站点：' + leg.station.place_id + '（' + leg.station.name + '）'),
      `住宿预算档：${({budget:'经济',mid:'舒适',upscale:'豪华',luxury:'顶奢'})[this.data.budgetTier]}`,
      interests.length ? `兴趣：${interests.join('、')}` : '', `节奏：${pace}`, `作息：${wake}；起床时间：${wakeOption.time}`,
      this.data.mustGo.trim() ? `必去：${this.data.mustGo.trim()}` : '必去：无',
      '不想去：' + ([this.data.avoid.trim(), styles.includes('博物馆') ? '' : '博物馆'].filter(Boolean).join('、') || '无')
    ].filter(Boolean).join('；')
    wx.setStorageSync('travel-agent:last-preferences', { styles, pace, wake, budgetTier: this.data.budgetTier })
    this.setData({ busy: true, phase: 'planning', hotelTier: this.data.budgetTier, progressText: '正在准备目的地资料…' })
    this.saveProgress()
    this.startProgress()
    try {
      // First persist the edits, then confirm in a separate turn. Sending
      // “修改 + 确认” in one message made the confirmation node skip every
      // chip and must-go field on real devices.
      let result = await api.postChat(this._tripId, `请更新本次需求：${details}。`, wx.getStorageSync('travel-agent:user-id'))
      if (!result.data || result.data.stage !== 'confirmation') {
        this.stopProgress()
        this.handleRequirementResult(result)
        return
      }
      result = await api.postChat(this._tripId, '确认，按以上信息开始搜索和规划。', wx.getStorageSync('travel-agent:user-id'))
      if (!result.data || !['researching', 'research', 'selection', 'planning', 'done', 'post_plan_feedback'].includes(result.data.stage)) {
        throw new Error('需求尚未确认，未开始检索')
      }
      this.setData({ requirement: result.data.travel_requirement || this.data.requirement, hotelTier: this.data.budgetTier,
        phase: 'planning', busy: true, progressText: '正在使用联网攻略与知识库检索目的地资料…' })
      this.startXhsFlow()
      await this.advance(result)
    } catch (error) {
      if (!(await this.resumePlanning())) this.showPlanningError(error)
    }
  },

  startProgress() {
    this.stopProgress()
    const labels = ['正在理解偏好…', '正在搜索高德地点与攻略…', '正在匹配路线与开放时间…', '正在按天安排行程…', '正在进行质量评审…']
    this._progressTimer = setInterval(() => {
      const next = Math.min(this.data.progressStep + 1, labels.length - 1)
      const skeletons = this.data.daySkeletons.map((row, index) => ({ ...row, ready: index < Math.max(0, next - 2) }))
      this.setData({ progressStep: next, progressText: labels[next], daySkeletons: skeletons })
    }, 2400)
  },

  stopProgress() { if (this._progressTimer) clearInterval(this._progressTimer) },

  async waitResearch() {
    let consecutiveErrors = 0
    for (let attempt = 0; attempt < 90; attempt += 1) {
      await new Promise(resolve => setTimeout(resolve, 2000))
      if (this._unloaded) return null
      let status
      try {
        status = await api.getResearchStatus(this._tripId)
        consecutiveErrors = 0
      } catch (error) {
        consecutiveErrors += 1
        if (consecutiveErrors < 5) continue
        throw error
      }
      const done = Object.values(status.progress || {}).filter(value => value === 'done').length
      const total = Math.max(Object.keys(status.progress || {}).length, 1)
      this.setData({ progressText: `正在准备目的地资料… ${done}/${total}` })
      if (status.status === 'error') throw new Error(status.error || '资料准备失败')
      if (status.status === 'done' || status.status === 'idle') {
        try {
          const snapshot = await api.getSession(this._tripId)
          if (['researching','research','planning'].includes((snapshot.data || {}).stage)) continue
          return snapshot
        }
        catch (error) { if (attempt < 89) continue; throw error }
      }
    }
    throw new Error('资料准备超时，请稍后重试')
  },

  async advance(result) {
    if (this._unloaded) return
    const data = result.data || {}
    const stage = data.stage
    if (data.travel_requirement) this.setData({ requirement: data.travel_requirement })
    if (['researching', 'research', 'planning'].includes(stage)) {
      const next = await this.waitResearch()
      if (!this._unloaded) return this.advance(next)
      return
    }
    if (stage === 'selection') {
      const candidates = flattenCandidates(data.candidates).filter(item => item.type !== 'food' &&
        (!/咖啡|coffee|caf[eé]/i.test(item.name) || this.data.mustGo.includes(item.name))).filter(item =>
        this.selectedLabel('styles').includes('博物馆') || !/博物馆|博物院|museum/i.test([item.name, item.category, item.type].join(' ')))
      const days = requirementDays(data.travel_requirement || this.data.requirement)
      const dailyCount = Number((data.travel_requirement && data.travel_requirement.daily_attraction_count) || 3)
      const capacity = days * dailyCount
      const mustNames = this.data.mustGo.split(/[、,，]/).map(value => value.trim()).filter(Boolean)
      if (candidates.length) {
        const rows = candidates.map(item => {
          const fixedMust = mustNames.some(name => matchesRequiredName(item.name, name))
          return { ...item, fixedMust, choice: fixedMust ? 'must' : 'want' }
        })
        this.stopProgress()
        if (!this.data.wantSelfSelect && rows.length <= capacity) {
          this.setData({ phase: 'meals', busy: false, candidates: rows, capacity,
            selectedPlaces: rows, selectedCount: rows.length, excludedPlaces: [] })
          return
        }
        this.setData({
          phase: 'selection', busy: false, candidates: rows,
          selectedCount: rows.filter(item => item.choice !== 'exclude').length,
          capacity, overflow: Math.max(rows.filter(item => item.choice !== 'exclude').length - capacity, 0)
        })
        this.refreshXhsStatus()
        return
      }
      throw new Error('暂时没有可确认的主景点候选，请重试联网检索。')
    }
    if (['done', 'post_plan_feedback'].includes(stage) || data.itinerary || data.final_plan) {
      this._existingDraft = true
      this.setData({ existingDraft: true })
      this.stopProgress()
      const finalPlan = data.final_plan || {}
      const itinerary = data.itinerary || finalPlan.itinerary || {}
      const review = data.review_report || {}
      const score = Math.round(Number(review.score || 0))
      wx.setStorageSync('travel-agent:active-trip-id', this._tripId)
      wx.setStorageSync('travel-agent:session-id', this._tripId)
      let selectedDays = itinerary.days || []
      let selectionError = ''
      if (!this._placesApplied && (this.data.hotelAlternatives.length || this.data.restaurantAlternatives.lunch.length || this.data.restaurantAlternatives.dinner.length)) {
        try {
          const workspace = await api.getTripDays(this._tripId)
          const result = await api.applyPlaceAlternatives(this._tripId, {
            city: this.data.requirement.destination || this.data.cityInput, plan_version: workspace.plan_version,
            hotels: this.data.hotelSkipped ? [] : this.data.hotelAlternatives.map(row => row.place_id),
            lunch: this.data.restaurantAlternatives.lunch.map(row => row.place_id),
            dinner: this.data.restaurantAlternatives.dinner.map(row => row.place_id)
          })
          selectedDays = result.days || selectedDays
          this._placesApplied = true
        } catch (error) { selectionError = `备选安排未完成：${error.message}` }
      }
      const gaps = selectedDays.filter(day => !(day.items || []).some(row =>
        row.activity === 'attraction' && !/咖啡|coffee|café|cafe/i.test(row.name || row.location || '')))
        .map(day => '第' + day.day_number + '天没有主景点，请检查到离时间或补选景点。')
      this.setData({
        phase: 'draft', busy: false, draftDays: selectedDays, score,
        qualityStatus: selectionError || gaps.length ? 'draft' : (review.passed ? 'pass' : (Object.keys(review).length ? 'draft' : 'unknown')),
        issues: [selectionError, ...gaps, ...(review.issues || [])].filter(Boolean),
        planningError: selectionError,
        progressText: review.passed ? `评审通过 ${score}/100` : (Object.keys(review).length ? `草稿 · 质量 ${score}/100` : '草稿 · 评审状态未知')
      })
      return
    }
    throw new Error(result.response || '规划未能继续')
  },

  cycleChoice(event) {
    const index = Number(event.currentTarget.dataset.index)
    if (this.data.candidates[index] && this.data.candidates[index].fixedMust) {
      wx.showToast({ title: '需求中指定的必去地点不能排除', icon: 'none' })
      return
    }
    const order = ['must', 'want', 'optional', 'exclude']
    const candidates = this.data.candidates.map((item, idx) => idx === index
      ? { ...item, choice: order[(order.indexOf(item.choice) + 1) % order.length] } : item)
    const selectedCount = candidates.filter(item => item.choice !== 'exclude').length
    this.setData({ candidates, selectedCount, overflow: Math.max(selectedCount - this.data.capacity, 0) })
  },

  async submitSelection(event) {
    if (this.data.busy) return
    const chosen = this.data.candidates.filter(item => item.choice !== 'exclude')
    if (chosen.length > this.data.capacity) {
      wx.showToast({ title: `当前选了 ${chosen.length} 个，请控制在 ${this.data.capacity} 个以内`, icon: 'none' })
      return
    }
    this.setData({ phase: 'meals', busy: false, selectedPlaces: chosen, excludedPlaces: this.data.candidates.filter(item => item.choice === 'exclude').map(item => item.name) })
  },
  applyRecommendedSelection() {
    const must = this.data.candidates.filter(item => item.choice === 'must')
    if (must.length > this.data.capacity) {
      wx.showToast({ title: '必去地点超过天数容量，请先调整行程天数', icon: 'none' })
      return
    }
    const remaining = this.data.candidates.filter(item => item.choice !== 'must' && item.choice !== 'exclude')
    const anchors = ['黔灵山公园','西江千户苗寨','甲秀楼','下司古镇','凯里市苗侗风情园','青云市集']
    const priority = item => item.choice === 'optional' ? 100 : anchors.includes(item.name) ? anchors.indexOf(item.name) : 20
    const ranked = remaining.sort((a, b) => priority(a)-priority(b) || Number(b.rating || 0) - Number(a.rating || 0))
    const room = this.data.capacity - must.length
    const desiredNiche = Math.min(room, Math.max(0, Math.round(this.data.capacity * 0.45) - must.filter(item => item.selection_channel === 'niche').length))
    const niche = ranked.filter(item => item.selection_channel === 'niche').slice(0, desiredNiche)
    const mainstream = ranked.filter(item => item.selection_channel !== 'niche').slice(0, room - niche.length)
    const selectedNames = new Set(must.concat(mainstream, niche).map(item => item.name))
    const extras = ranked.filter(item => !selectedNames.has(item.name)).slice(0, Math.max(0, room - mainstream.length - niche.length))
    const chosen = must.concat(mainstream, niche, extras)
    const regions = this.data.requirement.region_preferences || []
    const protectedItems = new Set(must)
    for (let round = 0; round < Math.floor(this.data.capacity / Math.max(1,regions.length)); round++) {
      for (const region of regions) {
        const best = ranked.find(item => item.region === region && !protectedItems.has(item) && item.choice !== 'optional')
        if (!best) continue
        if (!chosen.includes(best)) {
          const victim = ranked.slice().reverse().find(item => chosen.includes(item) && !protectedItems.has(item))
          if (!victim) continue
          chosen[chosen.indexOf(victim)] = best
        }
        protectedItems.add(best)
      }
    }
    const chosenNames = new Set(chosen.map(item => item.name))
    const candidates = this.data.candidates.map(item => chosenNames.has(item.name) ? item : { ...item, choice: 'exclude' })
    this.setData({ phase: 'meals', busy: false, candidates, selectedPlaces: chosen,
      selectedCount: chosen.length, overflow: 0,
      excludedPlaces: candidates.filter(item => item.choice === 'exclude').map(item => item.name) })
  },

  continueMeals() {
    if (!this.data.mealTypes.length) { wx.showToast({ title: '请至少选择一种餐型', icon: 'none' }); return }
    this.setData({ phase: 'restaurants' })
    this.saveProgress()
    this.searchRestaurants()
  },
  continueRestaurants() { this.setData({ phase: 'hotel', placesError: '' }); this.saveProgress(); this.searchHotels() },
  changePlaceSelection() { this.setData({ phase: 'restaurants', planningError: '' }); this.searchRestaurants() },
  generateSelectedPlan(event) {
    const skip = event && event.currentTarget && event.currentTarget.dataset.skip === 'true'
    if (skip) this.setData({ hotelSkipped: true })
    return this._generateSelectedPlan(skip)
  },
  async _generateSelectedPlan(skipHotel) {
    if (this.data.busy) return
    if (this._existingDraft) {
      this.setData({ phase: 'planning', busy: true, progressText: '正在确认新选择的酒店和餐厅…' })
      try { await this.advance(await api.getSession(this._tripId)) }
      catch (error) { this.showPlanningError(error) }
      return
    }
    const names = this.data.selectedPlaces.map(item => item.name)
    const message = [
      `只安排这些主景点：${names.join('、')}。`,
      this.data.excludedPlaces.length ? `以下地点明确排除：${this.data.excludedPlaces.join('、')}。` : '',
      `餐型偏好：${this.data.mealTypes.join('、')}。`,
      this.data.restaurantNotes.trim() ? `餐厅偏好：${this.data.restaurantNotes.trim()}。` : '未选的餐位请沿路线安排；无可靠候选时保留待定餐位。',
      '酒店和餐厅无需提前锁定，先按景点生成路线，再从用户保留的多个备选中择近安排，不顺路的备选不用强行加入。',
      '请遵守已确认的日期、人数、预算、必去与不想去约束，完成质量评审后生成行程草稿。'
    ].filter(Boolean).join('')
    this.setData({ phase: 'planning', busy: true, progressText: '正在按你的景点、餐食与住宿偏好排程…' })
    this.startProgress()
    try { await this.advance(await api.postChat(this._tripId, message, wx.getStorageSync('travel-agent:user-id'))) }
    catch (error) { this.showPlanningError(error) }
  },

  async autoFix() {
    if (this.data.busy) return
    this.setData({ busy: true, phase: 'planning', progressText: '正在按评审问题自动修正…' })
    this.startProgress()
    try {
      const userId = wx.getStorageSync('travel-agent:user-id')
      let result = await api.postChat(this._tripId, '请根据评审问题自动修正行程，仍不达标时保留草稿并列出问题。', userId)
      if (result.need_user_input && result.current_node === 'clarify_post_plan') {
        result = await api.postChat(
          this._tripId,
          '直接按评审建议修正：不改目的地、日期、预算、必去和不想去；新增内容优先，装不下的放候补，无需再次确认。',
          userId
        )
      }
      await this.advance(result)
    }
    catch (error) { this.showPlanningError(error) }
  },

  async retryPlaceBinding() {
    if (this.data.busy) return
    this.setData({ busy: true, planningError: '' })
    try { await this.advance(await api.getSession(this._tripId)) }
    catch (error) { this.setData({ busy: false, planningError: error.message }) }
  },

  showPlanningError(error) {
    this.stopProgress()
    this.setData({ busy: false, phase: 'error', planningError: error.message || '规划失败' })
    api.getSession(this._tripId).then(result => {
      const itinerary = (result.data && (result.data.itinerary || (result.data.final_plan || {}).itinerary)) || {}
      this.setData({ partialDays: itinerary.days || [] })
    }).catch(() => {})
  },

  async resumePlanning() {
    if (!this._tripId || this._resuming) return false
    this._resuming = true
    this._resumeError = null
    this._missingSession = false
    let fetched = false
    try {
      const result = await api.getSession(this._tripId)
      fetched = true
      if (this._unloaded) return false
      const stage = result.data && result.data.stage
      const saved = this._restoring && wx.getStorageSync('travel-agent:progress:' + this._tripId)
      if (saved) {
        const { phase, choices, applied, ...fields } = saved
        this._stylesEdited = true
        this._placesApplied = applied
        this.setData(fields)
      }
      if (this._restoring) {
        const alternatives = wx.getStorageSync('travel-agent:alternatives:' + this._tripId)
        if (alternatives) this.setData(alternatives)
      }
      const requirement = result.data && result.data.travel_requirement
      if (requirement) this.setData({ requirement, cityInput: saved && saved.cityInput || requirement.destination || '',
        hotelTier: saved && saved.hotelTier || budgetTierValue(requirement.budget_tier) })
      if (['researching', 'research', 'selection', 'planning', 'done', 'post_plan_feedback'].includes(stage)) {
        this.setData({ phase: 'planning', busy: true, planningError: '' })
        this.startProgress()
        await this.advance(result)
        if (stage === 'selection' && saved && saved.choices && saved.choices.length) {
          const choices = new Map(saved.choices)
          const candidates = this.data.candidates.map(row => ({ ...row,
            choice: row.fixedMust ? 'must' : choices.get(row.place_id || row.name) || row.choice }))
          const selectedPlaces = candidates.filter(row => row.choice !== 'exclude')
          const overflow = Math.max(0, selectedPlaces.length - this.data.capacity)
          this.setData({ candidates, selectedPlaces, overflow, selectedCount: selectedPlaces.length,
            excludedPlaces: candidates.filter(row => row.choice === 'exclude').map(row => row.name) })
          if (['meals','restaurants','hotel'].includes(saved.phase) && !overflow && selectedPlaces.length) {
            this.setData({ phase: saved.phase })
            if (saved.phase === 'hotel') await this.searchHotels()
            if (saved.phase === 'restaurants') await this.searchRestaurants()
          } else this.setData({ phase: 'selection' })
        }
        return true
      }
      if (['confirmation', 'clarification', 'region_confirmation'].includes(stage)) {
        this.stopProgress()
        this.handleRequirementResult(result)
        if (saved && saved.phase === 'preferences' && stage === 'confirmation') {
          this.setData({ cityInput: saved.cityInput, daysInput: saved.daysInput, travelersInput: saved.travelersInput, budgetTier: saved.budgetTier })
        }
        if (saved && saved.phase === 'clarification') this.setData({ clarificationReply: saved.clarificationReply })
        return true
      }
      return false
    } catch (error) {
      this._missingSession = !fetched && error.statusCode === 404
      this._resumeError = error
      this.stopProgress()
      return false
    }
    finally { this._resuming = false }
  },
  async retry() {
    if (await this.resumePlanning()) return
    if (this._missingSession && this.data.prompt) {
      this.setData({ phase: 'input', busy: false })
      return this.submitIntent()
    }
    this.setData({ phase: 'error', busy: false, planningError: this._resumeError && this._resumeError.message || '暂时无法恢复，请重试' })
  },
  editRequest() { this.stopProgress(); this.setData({ phase: 'input', busy: false }) },
  openTrip() {
    if (!this._tripId || this._opened) return
    this._opened = true
    const id = this._tripId
    wx.setStorageSync('travel-agent:active-trip-id', id)
    wx.setStorageSync('travel-agent:session-id', id)
    wx.reLaunch({ url: '/pages/itinerary/index?tripId=' + encodeURIComponent(id),
      success: () => {
        if (wx.getStorageSync('travel-agent:planning-trip-id') === id) wx.removeStorageSync('travel-agent:planning-trip-id')
        wx.removeStorageSync('travel-agent:progress:' + id)
      }, fail: () => { this._opened = false; wx.showToast({ title: '打开失败，请重试', icon: 'none' }) } })
  }
})
