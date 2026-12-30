const api = require('../../utils/api')
const cache = require('../../utils/trip-cache')
const { COLOR, poiMarker, typeMarker, routeLineByMode } = require('../../utils/map-style')
const playcards = require('../../data/beijing-top20-playcards')
const { validRoute, minutesLabel } = require('../../utils/route-quality')

const MODE = {
  WALK: { component: 'walk', label: '步行' },
  TRANSIT: { component: 'subway', label: '公共交通' },
  DRIVE: { component: 'taxi', label: '打车' },
  BICYCLE: { component: 'bike', label: '骑行' },
  FERRY: { component: 'bus', label: '轮渡' },
  FLIGHT: { component: 'bus', label: '飞机' }
}

function tripIdFromStorage() {
  return wx.getStorageSync('travel-agent:active-trip-id') || wx.getStorageSync('travel-agent:session-id') || ''
}

function localDate() {
  const now = new Date()
  const pad = value => String(value).padStart(2, '0')
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`
}

function durationLabel(minutes) {
  const value = Number(minutes || 0)
  if (!value) return ''
  if (value < 60) return `${value}min`
  const hours = Math.floor(value / 60)
  const rest = value % 60
  return rest ? `${hours}h${rest}min` : `${hours}h`
}

function cleanName(item) {
  return (item.name || item.location || '未命名地点').replace(/\s*\([^)]*\)\s*$/, '')
}

function isPendingMeal(item) {
  return ['lunch', 'dinner'].includes(item.activity) &&
    (!item.place_id || /当地特色餐厅|待定/.test(cleanName(item)))
}

Page({
  copyNote(event) {
    const url = event.currentTarget.dataset.url
    if (/^https:\/\/(?:www\.weather\.com\.cn|gy\.bendibao\.com|zhuanti\.mct\.gov\.cn)\//.test(url) || /^https:\/\/www\.xiaohongshu\.com\/explore\/[a-f0-9]{24}$/.test(url)) wx.setClipboardData({data:url})
  },
  data: {
    tripId: '', navH: 64, loading: true, hasTrip: false, sending: false, offlineNoCache: false,
    title: '行迹', subtitle: '', planVersion: 0, level: 'half', windowHeight: 800,
    offline: false, readOnly: false, cachedAt: '',
    score: 0, qualityStatus: 'unknown', qualityIssues: [], alerts: [],
    days: [], currentDay: 0, dayEntries: [], daySummary: '', sorting: false, dragIndex: -1,
    markers: [], polyline: [], includePoints: [], latitude: 39.9042, longitude: 116.4074, scale: 13,
    focusItem: null, conversationOpen: false, qualityOpen: false, reorderPreview: null,
    messages: [], changes: [], emptyPrompts: [
      '北京 3 天，第一次去，想看经典景点',
      '周末去杭州，节奏轻松一点',
      '带父母去成都 4 天，少走路'
    ]
  },

  onLoad(options = {}) {
    const tripId = options.tripId ? decodeURIComponent(options.tripId) : tripIdFromStorage()
    this.setData({ tripId, windowHeight:(wx.getWindowInfo ? wx.getWindowInfo() : wx.getSystemInfoSync()).windowHeight })
    this._networkHandler = status => this.onNetworkChange(status.isConnected)
    wx.onNetworkStatusChange(this._networkHandler)
    wx.getNetworkType({
      success: result => {
        const offline = result.networkType === 'none'
        this.setData({ offline, readOnly: offline })
        this.loadOverview()
      },
      fail: () => this.loadOverview()
    })
  },

  onUnload() {
    clearTimeout(this._routeRefreshTimer)
    if (this._networkHandler && wx.offNetworkStatusChange) wx.offNetworkStatusChange(this._networkHandler)
  },

  onNavReady(event) { this.setData({ navH: event.detail.totalHeight }) },
  onMyTrips() { wx.navigateTo({ url: '/pages/trips/index' }) },

  onShow() {
    if (this.data.tripId && this.data.hasTrip) this.loadOverview({ silent: true })
  },

  async loadOverview(options = {}) {
    const tripId = this.data.tripId
    if (!tripId) {
      this.setData({ loading: false, hasTrip: false })
      return
    }
    if (this.data.offline) {
      const cached = cache.loadTrip(tripId)
      if (cached) this.applyOverview(cached, true)
      else this.setData({ loading: false, hasTrip: false, readOnly: true, offlineNoCache: true })
      return
    }
    if (!options.silent) this.setData({ loading: true })
    try {
      const overview = await api.getTripOverview(tripId)
      if (tripId !== this.data.tripId || (overview && overview.plan_version < this.data.planVersion)) return
      if (!overview || !overview.days || !overview.days.length) throw new Error('这趟行程还没有可显示的日程')
      try { cache.saveTrip(overview) } catch (_) { wx.showToast({ title: '本地空间不足，当前在线行程仍可查看', icon: 'none' }) }
      this.applyOverview(overview, false)
      clearTimeout(this._routeRefreshTimer)
      if (overview.routes_pending && (this._routeRefreshCount || 0) < 20) {
        this._routeRefreshCount = (this._routeRefreshCount || 0) + 1
        this._routeRefreshTimer = setTimeout(() => this.loadOverview({ silent: true }), 3000)
      } else if (!overview.routes_pending) this._routeRefreshCount = 0
    } catch (error) {
      if (error.statusCode === 404) {
        this.setData({ loading: false, hasTrip: false, loadError: '行程不存在或已删除', offlineNoCache: this.data.offline })
        return
      }
      const cached = cache.loadTrip(tripId)
      if (cached) {
        cached.alerts = [{ id: 'api-error', type: 'error', text: '云端暂不可用，正在显示本地版本', actionText: '重试' }].concat(cached.alerts || [])
        this.setData({ readOnly: true })
        this.applyOverview(cached, true)
      } else {
        if (this.data.hasTrip) return
        this.setData({ loading: false, hasTrip: false, loadError: error.message || '行程加载失败' })
        wx.showToast({ title: error.message || '行程加载失败', icon: 'none' })
      }
    }
  },

  applyOverview(overview, fromCache) {
    const today = localDate()
    const rawDays = overview.days || []
    const latestDiff = overview.latest_diff || {}
    const changedDays = new Set((latestDiff.changed_scope && latestDiff.changed_scope.day_numbers) || [])
    const days = rawDays.map((day, index) => ({
      label: `Day ${day.day_number || index + 1}`,
      sub: day.date ? day.date.slice(5).replace('-', '/') : '',
      today: day.date === today,
      warn: false,
      changed: changedDays.has(day.day_number || index + 1),
      dayId: day.day_id || `day_${day.day_number || index + 1}`,
      raw: day
    }))
    const todayIndex = days.findIndex(day => day.today)
    const currentDay = !this.data.hasTrip && todayIndex >= 0 ? todayIndex : Math.min(this.data.currentDay, Math.max(days.length - 1, 0))
    const quality = overview.quality || {}
    this._overview = overview
    this.setData({
      loading: false,
      hasTrip: rawDays.length > 0, loadError: '',
      title: overview.title || '行迹',
      subtitle: overview.subtitle || '',
      planVersion: overview.plan_version || 0,
      tripStatus: overview.status || 'draft',
      score: Number(quality.score || 0),
      qualityStatus: quality.status || (quality.passed ? 'pass' : (Number(quality.score || 0) > 0 ? 'draft' : 'unknown')),
      qualityIssues: quality.issues || [],
      alerts: overview.alerts || [],
      days,
      currentDay,
      messages: this.data.sending ? this.data.messages :
        (overview.edit_trip_id === this.data.tripId ? overview.conversation_history || [] : []),
      changes: overview.changes || [],
      latestDiff: Object.assign({ changed_items: [], warnings: [] }, latestDiff),
      cachedAt: fromCache && overview.cached_at ? this.formatCacheTime(overview.cached_at) : '',
      readOnly: this.data.offline || fromCache || overview.status === 'traveled',
      offlineNoCache: false
    }, () => { if (!this.data.focusItem) this.renderDay(currentDay) })
  },

  formatCacheTime(timestamp) {
    const date = new Date(timestamp)
    const pad = value => String(value).padStart(2, '0')
    return `${pad(date.getMonth() + 1)}/${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
  },

  renderDay(index) {
    const descriptor = this.data.days[index]
    if (!descriptor || !this._overview) return
    const day = descriptor.raw
    const routes = (this._overview.route_segments_by_day || {})[descriptor.dayId] || []
    const routeByFrom = {}
    routes.forEach(route => { routeByFrom[route.from_item_id] = route })
    const items = day.items || []
    const entries = items.map((item, itemIndex) => {
      const route = routeByFrom[item.item_id]
      const next = route ? items.find(i => i.item_id === route.to_item_id) : items.slice(itemIndex+1).find(i => !isPendingMeal(i))
      const skipped = next && next !== items[itemIndex+1]
      const transportText = (next && next.transport) || ''
      const inferredMode = /步行/.test(transportText) ? 'WALK' : /驾车|打车|出租/.test(transportText) ? 'DRIVE' : /骑行|自行车/.test(transportText) ? 'BICYCLE' : 'TRANSIT'
      const mode = MODE[(route && route.travel_mode) || inferredMode] || MODE.TRANSIT
      const routeIsVerified = validRoute(route, item, next)
      const samePlace = route && String(route.warning || '').includes('同一地点，无需交通')
      const pendingLocation = route && /地点待确认|餐食地点待确认/.test(route.warning || '')
      return {
        node: Object.assign({}, item, {
          displayName: cleanName(item),
          durationLabel: durationLabel(item.duration_minutes),
          pendingMeal: isPendingMeal(item),
          meta: item.reason || item.location || '',
          index: itemIndex + 1,
          conflictReason: item.conflict_reason || '',
          draggable: Boolean(item.place_id) && !item.user_locked && !['hotel', 'return_to_hotel'].includes(item.activity)
        }),
        transit: !isPendingMeal(item) && !samePlace && (route || transportText || next && next.transport_duration_minutes) && next ? {
          mode: mode.component,
          text: routeIsVerified ? `${skipped ? cleanName(item)+" → "+cleanName(next)+" · " : ""}${mode.label} ${minutesLabel(route.duration_minutes)}${route.alternative_mode === 'DRIVE' ? ` · 打车约${minutesLabel(route.alternative_duration_minutes)}` : ''}` : (pendingLocation ? '地点待选，选定后计算交通时间' : `${mode.label}路线待核实`),
          estimated: !routeIsVerified
        } : null
      }
    })

    const markers = []
    const markerToItem = {}
    const pointsByItem = {}
    items.forEach((item, itemIndex) => {
      if (item.latitude == null || item.longitude == null) return
      if (item.place_details_status === 'ANCHOR_ONLY') return
      const markerId = markers.length + 1
      markerToItem[markerId] = item.item_id
      pointsByItem[item.item_id] = { latitude: Number(item.latitude), longitude: Number(item.longitude) }
      const type = item.item_type || item.activity
      if (type === 'hotel' || item.activity === 'return_to_hotel') {
        markers.push(typeMarker(markerId, Number(item.latitude), Number(item.longitude), 'hotel'))
      } else if (type === 'restaurant' || ['lunch', 'dinner'].includes(item.activity)) {
        markers.push(typeMarker(markerId, Number(item.latitude), Number(item.longitude), 'restaurant-orange'))
      } else {
        markers.push(poiMarker(markerId, Number(item.latitude), Number(item.longitude), itemIndex + 1))
      }
    })
    const polyline = []
    routes.forEach(route => {
      const left = items.find(item => item.item_id === route.from_item_id)
      const right = items.find(item => item.item_id === route.to_item_id)
      let points = (route.polyline || []).map(point => ({ latitude: Number(point.lat), longitude: Number(point.lng) }))
      if (validRoute(route, left, right)) polyline.push(routeLineByMode(points, route.travel_mode, route.status))
    })
    const mapPoints = markers.map(marker => ({ latitude: marker.latitude, longitude: marker.longitude }))
    const bounds = mapPoints.slice()
    polyline.forEach(line => (line.points || []).forEach(point => bounds.push(point)))
    if (bounds.length > 1) {
      const xs = bounds.map(p => p.longitude), ys = bounds.map(p => p.latitude)
      const left = Math.min(...xs), right = Math.max(...xs), top = Math.max(...ys), bottom = Math.min(...ys)
      const dx = Math.max(0.002, (right-left)*0.12), dy = Math.max(0.002, (top-bottom)*0.24)
      mapPoints.push({latitude:top+dy,longitude:left-dx},{latitude:bottom-dy,longitude:right+dx})
    }
    const center = mapPoints.length ? mapPoints.reduce((sum, point) => ({
      latitude: sum.latitude + point.latitude / mapPoints.length,
      longitude: sum.longitude + point.longitude / mapPoints.length
    }), { latitude: 0, longitude: 0 }) : { latitude: this.data.latitude, longitude: this.data.longitude }
    const verifiedRoutes = routes.filter(route => validRoute(route,
      items.find(item => item.item_id === route.from_item_id), items.find(item => item.item_id === route.to_item_id)))
    const walking = verifiedRoutes.filter(route => route.travel_mode === 'WALK').reduce((sum, route) => sum + Number(route.distance_meters || 0), 0)
    const transportMinutes = verifiedRoutes.reduce((sum, route) => sum + Number(route.duration_minutes || 0), 0)
    const unverified = routes.filter(route => !validRoute(route,
      items.find(item => item.item_id === route.from_item_id), items.find(item => item.item_id === route.to_item_id)) &&
      !String(route.warning || '').includes('同一地点，无需交通')).length
    const summary = `${items.length} 站 · 已核实交通 ${minutesLabel(transportMinutes)}${unverified ? ` · ${unverified} 段路线待核实` : ''}${walking ? ` · 步行 ${(walking / 1000).toFixed(1)}km` : ''}`
    const hotel = items.find(i => i.activity==='hotel' && i.place_id)
    const end = items.find(i => i.activity==='departure')
    let exitSummary = null
    if (end) {
      const route = routes.find(r => r.to_item_id===end.item_id)
      const from = route && items.find(i => i.item_id===route.from_item_id)
      const ok = validRoute(route,from,end)
      const [h,m] = end.time.split(':').map(Number)
      const latest = ok ? h*60+m-Math.ceil(route.duration_minutes) : null
      const format = n => String(Math.floor(n/60)).padStart(2,'0')+':'+String(n%60).padStart(2,'0')
      const prior = items[items.indexOf(end)-1]
      const finish = prior && prior.time ? Number(prior.time.slice(0,2))*60+Number(prior.time.slice(3))+prior.duration_minutes : 0
      exitSummary = {
        title:(from ? cleanName(from)+' → ' : '')+end.name,
        info:ok ? ((MODE[route.travel_mode] || MODE.DRIVE).label+'约 '+minutesLabel(route.duration_minutes)
          +' · '+(latest<0?'需前一天出发':'最晚 '+format(latest)+' 出发')) :
          (from ? '交通路线待核实，请提前确认' : '请先确定出发地点'),
        target:end.time+' 前到达 · '+end.reason,
        warning:ok && finish>latest ? '当前安排可能赶不上，请提前结束上一项。' : end.conflict_reason || ''
      }
    }
    this._markerToItem = markerToItem
    this._offlineGeometry = { markers, polyline }
    this.setData({
      currentDay: index, dayEntries: entries, daySummary: summary, exitSummary,
      hotelName:hotel ? hotel.name : '',
      ticketButtons:['arrival','departure'].filter(key => (this._overview.ticket_legs || {})[key] &&
        (key==='arrival' ? index===0 : index===this.data.days.length-1)).map(key=>{
          const ticket = this._overview.ticket_legs[key]
          const node = items.find(i=>i.activity===key && i.source==='transport')
          return {key,mode:ticket.mode, name:node ? node.name : '', label:(key==='arrival'?'到达':'离开')+(ticket.mode==='飞机'?'机场':'火车站')}
        }),
      hotelEnabled: !!day.city && (!day.departure_cutoff || index>0) && !(end && index===0),
      markers, polyline, includePoints: mapPoints, latitude: center.latitude, longitude: center.longitude,
      focusItem: null, qualityOpen: false, scale: 11
    }, () => { if (this.data.offline || this.data.readOnly) setTimeout(() => this.drawOfflineRoute(), 30) })
  },

  onDay(event) { this.setData({conversationOpen:false}); this.renderDay(Number(event.detail.index)) },
  onLevel(event) { this.setData({ level: event.detail.level }) },
  onMarker(event) { this.focusById(this._markerToItem && this._markerToItem[event.detail.markerId]) },
  openTerminal(event) {
    if (this.data.readOnly || this.data.offline) return
    const ticket = this.data.ticketButtons[event.currentTarget.dataset.index]
    const day = this.data.days[this.data.currentDay]
    this.setData({mealPicker:{leg:ticket.key,mode:ticket.mode,dayId:day.dayId,city:day.raw.city,
      version:this.data.planVersion,title:ticket.label,current:ticket.name || '待选',keyword:'',rows:[]}})
    return this.searchMeal()
  },
  openHotel() {
    if (this.data.readOnly || this.data.offline || this.data.sorting) return
    const day = this.data.days[this.data.currentDay]
    this.setData({mealPicker:{hotel:true, dayId:day.dayId, city:day.raw.city, version:this.data.planVersion,
      title:day.raw.city+' · 选择酒店',current:this.data.hotelName || '待定', keyword:'', rows:[]}})
    return this.searchMeal()
  },
  sortRestaurants(rows, key) {
    return [...rows].sort((a,b) => (a[key] == null ? Infinity : a[key]) - (b[key] == null ? Infinity : b[key])
      || (Number(b.rating)||0) - (Number(a.rating)||0))
  },
  switchDistance(e) {
    const picker = this.data.mealPicker
    const key = e.currentTarget.dataset.key
    if (!picker || picker.busy || picker.saving || !picker.rows.some(r=>r[key]!=null)) return
    this.setData({'mealPicker.sort':key,'mealPicker.rows':this.sortRestaurants(picker.rows,key)})
  },
  openMeal(event) {
    if (this.data.readOnly || this.data.offline || this.data.sorting) return
    const day = this.data.days[this.data.currentDay]
    const node = day.raw.items.find(i => i.item_id === event.currentTarget.dataset.id)
    if (!node) return
    this.setData({ mealPicker: { dayId: day.dayId, itemId: node.item_id, city: day.raw.city, version: this.data.planVersion,
      type: node.activity, title: '第' + day.raw.day_number + '天 · ' + (node.activity === 'lunch' ? '午餐' : '晚餐'),
      current: isPendingMeal(node) ? '待定' : node.name, keyword: '', rows: [] } })
    return this.searchMeal()
  },
  closeMeal() {
    if (this.data.mealPicker && !this.data.mealPicker.saving) {
      this._mealSeq = (this._mealSeq || 0) + 1
      this.setData({ mealPicker: null })
    }
  },
  mealInput(e) { this.setData({ 'mealPicker.keyword': e.detail.value }) },
  async searchMeal() {
    const picker = this.data.mealPicker
    if (!picker || picker.saving) return
    const seq = this._mealSeq = (this._mealSeq || 0) + 1
    this.setData({ 'mealPicker.busy': true, 'mealPicker.error': '', 'mealPicker.rows': [] })
    try {
      const result = picker.leg ? await api.terminals(picker.city,picker.mode,picker.keyword.trim()) : picker.hotel ? await api.discoverStaysDining(picker.city,'hotel','mid',picker.keyword.trim())
        : await api.mealOptions(this.data.tripId, picker.dayId, picker.itemId, picker.keyword.trim())
      if (seq !== this._mealSeq) return
      const rows = (result.results || []).map(row => Object.assign({},row,{ distance: [
        row.before_km != null ? '距上一站 '+row.before_km+' km' : '',
        row.after_km != null ? '距下一站 '+row.after_km+' km' : '',
        row.detour_km != null ? '多走约 '+row.detour_km+' km' : ''
      ].filter(Boolean).join(' · ') }))
      const hasBefore = rows.some(r => r.before_km!=null)
      const hasAfter = rows.some(r => r.after_km!=null)
      const sort = hasAfter && (picker.sort==='after_km' || !hasBefore) ? 'after_km' : 'before_km'
      this.setData({ 'mealPicker.rows': picker.hotel || picker.leg ? rows : this.sortRestaurants(rows,sort), 'mealPicker.busy': false,
        'mealPicker.sort':sort, 'mealPicker.hasBefore':hasBefore, 'mealPicker.hasAfter':hasAfter,
        'mealPicker.context': (result.anchors || []).filter(Boolean).join(' → '),
        'mealPicker.error': rows.length ? '' : picker.leg ? '未找到站点，请核对票面名称' : picker.hotel ? '没有找到酒店，请换一个名称。' : '没有找到匹配餐厅，试试店名或菜系。' })
    } catch (err) {
      if (seq === this._mealSeq) this.setData({ 'mealPicker.busy': false, 'mealPicker.error': err.message || '搜索失败，请重试' })
    }
  },
  async saveMeal(event) {
    const picker = this.data.mealPicker
    if (!picker || picker.saving || picker.busy) return
    const row = picker.rows[event.currentTarget.dataset.index]
    if (!row) return
    this.setData({ 'mealPicker.saving': true, 'mealPicker.error': '' })
    try {
      const state = picker.leg ? await api.selectTerminal(this.data.tripId,picker.leg,row.place_id,picker.version) : picker.hotel ? await api.selectHotel(this.data.tripId,picker.city,row.place_id,picker.version)
        : await api.selectRestaurant(this.data.tripId, picker.city, row.place_id, picker.type, picker.version, picker.dayId, picker.itemId)
      const savedDay = (state.days || []).find(d => d.day_id === picker.dayId)
      if (picker.hotel && (!savedDay || !savedDay.items.some(i => i.activity==='hotel' && i.place_id===row.place_id))) throw new Error('未确认酒店变更，请刷新后核对')
      if (picker.leg && (!savedDay || !savedDay.items.some(i=>i.activity===picker.leg && i.place_id===row.place_id))) throw new Error('站点未更新，请刷新')
      if (!picker.leg && !picker.hotel && (!savedDay || !savedDay.items.some(i => i.item_id === picker.itemId && i.place_id === row.place_id))) throw new Error('未确认餐位变更，请刷新后核对')
      const overview = Object.assign({},this._overview,{ days: state.days, plan_version: state.plan_version, route_segments_by_day: state.route_segments_by_day })
      this.setData({ mealPicker: null })
      this.applyOverview(overview, false)
      try { cache.saveTrip(overview) } catch (_) {}
      wx.showToast({ title: '已更新'+picker.title, icon: 'none' })
      await this.loadOverview({silent:true})
    } catch (err) {
      if (err.statusCode === 409) {
        this.setData({ mealPicker: null })
        await this.loadOverview({silent:true})
        wx.showToast({ title:'行程有变化，请重新选择', icon:'none' })
      } else if (this.data.mealPicker) {
        this.setData({ 'mealPicker.saving': false, 'mealPicker.error': err.message || '保存失败，请重试' })
      }
    }
  },
  previewPhoto(e) {
    const data = e.currentTarget.dataset
    const photos = this.data.mealPicker ? this.data.mealPicker.rows[data.row].photos : this.data.focusItem.play.photos
    wx.previewImage({ urls:photos, current:data.url })
  },
  onCard(event) { this.focusById(event.detail.id) },

  focusById(itemId) {
    if (!itemId) return
    const entry = this.data.dayEntries.find(row => row.node.item_id === itemId)
    if (!entry) return
    const node = entry.node
    if (!this.data.focusItem) {
      const {level,latitude,longitude,scale,includePoints,currentDay} = this.data
      this._beforeCard = {level,latitude,longitude,scale,includePoints,currentDay}
    }
    const entryIndex = this.data.dayEntries.findIndex(row => row.node.item_id === itemId)
    const nextEntry = this.data.dayEntries.slice(entryIndex + 1).find(row => !row.node.pendingMeal)
    const afterText = nextEntry
      ? `离开后前往${nextEntry.node.displayName}${entry.transit ? `（${entry.transit.text}）` : ''}`
      : (this.data.days[this.data.currentDay].raw.accommodation
        ? `当天最后一站；之后可返回住宿点：${this.data.days[this.data.currentDay].raw.accommodation}`
        : '当天最后一站；可按体力安排返程或休息')
    const rawPlay = (node.place_id && wx.getStorageSync('travel-agent:visit:' + node.place_id)) ||
      cache.loadPlayCard(node.displayName) || (/北京/.test(node.city || this.data.title) && playcards.find(card => node.displayName === card.name))
    const play = Object.assign({ why: node.reason || '根据地点资料加入当天行程。', mustSee: [], skippable: [], tips: [], route: [] }, rawPlay || {}, {
      sources: ((rawPlay && rawPlay.sources) || []).filter(source => source.url && source.url !== 'https://www.xiaohongshu.com/' && source.url !== 'https://www.xiaohongshu.com'),
      sourceStatus: rawPlay && rawPlay.sourceStatus || '地点信息待核验', after: afterText,
      photos: [], guide: [], guideLoading: Boolean(node.place_id),
      guideMessage: node.place_id ? '' : '暂无可核验的地点编号，入口、停车场及历史资料暂未提供。'
    })
    this.setData({
      focusItem: Object.assign({}, node, {
        play: play || null,
        steps: play ? play.route : [{ title: node.displayName, desc: node.reason || '', time: node.durationLabel }]
      }),
      conversationOpen: false, qualityOpen: false, level: 'half'
    })
    if (node.latitude != null && node.longitude != null) {
      this.setData({ latitude: Number(node.latitude), longitude: Number(node.longitude), includePoints: [], scale: 13 })
    }
    if (play && node.place_id) {
      api.getPlaceGuide(node.place_id).then(result => {
        if (!this.data.focusItem || this.data.focusItem.item_id !== node.item_id) return
        const details = result.details || {}
        const photos = (details.photos || []).filter(Boolean)
        const guide = [
          { label: '地址', value: details.address || '暂未核实' },
          { label: '开放时间', value: (details.opening_hours || []).join('；') || '暂未核实，请以景区官方公告为准' },
          { label: '类别', value: details.primary_category || (details.types || []).join('、') || '暂未核实' },
          { label: '电话', value: details.phone_number || '暂未核实' },
          { label: '高德评分', value: details.rating ? details.rating+' 分' : '暂无评分' }
        ]
        this.setData({ 'focusItem.play': Object.assign({}, this.data.focusItem.play, {
          photos, guide, story: result.story, rating: details.rating, notes: result.visitor_notes || [], guideLoading: false,
          guideMessage: photos.length ? '' : '地图数据源暂无照片；攻略字段仅展示已核实信息。',
          sourceStatus: result.source || '地点数据源'
        }) })
      }).catch(() => {
        if (this.data.focusItem && this.data.focusItem.item_id === node.item_id) {
          this.setData({ 'focusItem.play.guideLoading': false, 'focusItem.play.guideMessage': '地点攻略暂时加载失败，入口、停车及历史信息未核实。' })
        }
      })
    }
    if (play) {
      api.listXhsImports().then(result => {
        const imported = (result.imports || []).flatMap(row => ((row.parsed || {}).places || []).map(place => ({ place, row })))
          .find(entry => entry.place.name === node.displayName && (entry.place.source_url || entry.row.parsed.source_url))
        if (!imported || !this.data.focusItem || this.data.focusItem.item_id !== node.item_id) return
        const source = imported.place.source_url || imported.row.parsed.source_url
        const enriched = Object.assign({}, this.data.focusItem.play, {
          sourceStatus: '你的导入笔记',
          sources: [{ title: imported.row.content.slice(0, 60) || '你导入的小红书笔记', url: source }]
        })
        cache.savePlayCard(Object.assign({}, enriched, { name: play.name, after: undefined }))
        this.setData({ 'focusItem.play': enriched })
      }).catch(() => {})
    }
  },

  onCloseNode() {
    const saved = this._beforeCard
    this.setData({ ...(saved && saved.currentDay === this.data.currentDay ? saved : {}), focusItem:null })
    this._beforeCard = null
  },
  onExpandNode(event) { this.setData({ level: event.detail.expanded ? 'full' : 'half' }) },
  async onNodeAction(event) {
    if (this.data.readOnly) return
    const day = this.data.days[this.data.currentDay]
    const entry = this.data.dayEntries.find(row => row.node.item_id === event.detail.id)
    if (!day || !entry) return
    if (event.detail.act === 'lock') {
      try {
        await api.setItemLock(this.data.tripId, day.dayId, entry.node.item_id, {
          locked: !entry.node.user_locked, plan_version: this.data.planVersion, request_id: `lock-${Date.now()}`
        })
        await this.loadOverview({ silent: true })
        wx.showToast({ title: entry.node.user_locked ? '已解锁，可拖动或删除' : '已锁定', icon: 'none' })
      } catch (error) { wx.showToast({ title: error.message || '操作失败', icon: 'none' }) }
      return
    }
    if (event.detail.act === 'delete') {
      const confirmed = await new Promise(resolve => wx.showModal({
        title: '删除这个地点？', content: entry.node.displayName,
        confirmText: '删除', confirmColor: '#B42318', success: result => resolve(result.confirm)
      }))
      if (!confirmed) return
      try {
        await api.deleteItem(this.data.tripId, day.dayId, entry.node.item_id, {
          plan_version: this.data.planVersion, request_id: `delete-${Date.now()}`
        })
        await this.loadOverview({ silent: true })
        this.selectComponent('#toast').show({ text: '已删除并重算当天路线', payload: { undo: true } })
      } catch (error) { wx.showToast({ title: error.message || '删除失败', icon: 'none' }) }
      return
    }
    this.openAddPlace({ detail: { name: entry.node.displayName } })
  },

  startReorder(event) {
    if (this.data.readOnly || this.data.sorting) return
    const index = Number(event.currentTarget.dataset.index)
    const entry = this.data.dayEntries[index]
    if (!entry || !entry.node.draggable) {
      wx.showToast({ title: entry && entry.node.user_locked ? '请先解锁再排序' : '这个节点不能拖动', icon: 'none' })
      return
    }
    this._dragOriginal = this.data.dayEntries.slice()
    this.createSelectorQuery().selectAll('.timeline-row').boundingClientRect(rects => { this._dragRects = rects || [] }).exec()
    this.setData({ sorting: true, dragIndex: index })
    wx.vibrateShort({ type: 'light' })
  },

  moveReorder(event) {
    if (!this.data.sorting || !this._dragRects || !event.touches || !event.touches[0]) return
    const y = event.touches[0].clientY
    let target = this._dragRects.findIndex(rect => y < rect.top + rect.height / 2)
    if (target < 0) target = this._dragRects.length - 1
    if (target === this.data.dragIndex || target < 0) return
    const entries = this.data.dayEntries.slice()
    const moved = entries.splice(this.data.dragIndex, 1)[0]
    entries.splice(target, 0, moved)
    this.setData({ dayEntries: entries, dragIndex: target })
  },

  async endReorder() {
    if (!this.data.sorting) return
    const original = this._dragOriginal || []
    const entries = this.data.dayEntries.slice()
    const changed = entries.some((row, index) => !original[index] || row.node.item_id !== original[index].node.item_id)
    this.setData({ sorting: false, dragIndex: -1 })
    if (!changed) return
    const day = this.data.days[this.data.currentDay]
    try {
      const preview = await api.previewReorder(this.data.tripId, day.dayId, {
        ordered_item_ids: entries.map(row => row.node.item_id),
        plan_version: this.data.planVersion, request_id: `reorder-${Date.now()}`
      })
      if (preview.status !== 'PREVIEW') return this.setData({ dayEntries: original })
      const schedule = ((preview.updated_day_plan || {}).items || []).map(item => ({
        time: item.time || '待定', name: item.name || item.location || '未命名地点',
        locked: Boolean(item.user_locked), conflict: item.conflict_reason || ''
      }))
      const routeSummaries = (preview.updated_route_segments || []).map(route => ({
        mode: (MODE[route.travel_mode] || MODE.TRANSIT).label,
        minutes: Math.round(Number(route.duration_minutes || 0)),
        status: route.status === 'REAL_ROUTE' ? '实际路线' : '估算路线'
      }))
      this.setData({ dayEntries: original, reorderPreview: Object.assign({}, preview, { conflicts: preview.conflicts || [], schedule, routeSummaries }) })
    } catch (error) {
      this.setData({ dayEntries: original })
      await this.handleWorkspaceError(error)
    }
  },

  cancelReorderPreview() { this.setData({ reorderPreview: null }) },
  keepReorderPreview() {},

  async confirmReorderPreview() {
    const preview = this.data.reorderPreview
    if (!preview) return
    try {
      await api.applyPatch(this.data.tripId, {
        patch_id: preview.patch_id, plan_version: preview.plan_version,
        request_id: `apply-${preview.patch_id}`
      })
      this.setData({ reorderPreview: null })
      await this.loadOverview({ silent: true })
      this.selectComponent('#toast').show({ text: '顺序和当天交通已重算', payload: { undo: true } })
    } catch (error) {
      this.setData({ reorderPreview: null })
      await this.handleWorkspaceError(error)
    }
  },

  async handleWorkspaceError(error) {
    if (error.statusCode === 409) {
      await this.loadOverview({ silent: true })
      wx.showToast({ title: '行程已更新，已刷新到最新版本', icon: 'none' })
    } else wx.showToast({ title: error.message || '操作失败', icon: 'none' })
  },

  openAddPlace(event) {
    if (this.data.readOnly) return
    const day = this.data.days[this.data.currentDay]
    const query = event && event.detail && event.detail.name ? `&query=${encodeURIComponent(event.detail.name)}` : ''
    wx.navigateTo({ url: `/pages/add-place/index?tripId=${encodeURIComponent(this.data.tripId)}&dayId=${encodeURIComponent(day.dayId)}${query}` })
  },

  expandPlay() {
    if (!this.data.focusItem || !this.data.focusItem.play) return
    this.setData({ level: 'full' })
    this.selectComponent('#toast').show({ text: '已展开玩法子节点，当天总时长不变' })
  },

  copyPlaySource(event) {
    const url = event.currentTarget.dataset.url
    if (!url) return
    wx.setClipboardData({ data: url, success: () => wx.showToast({ title: '已复制，到小红书粘贴打开', icon: 'none' }) })
  },

  openInsight() {
    wx.navigateTo({ url: `/pages/agent-insight/index?tripId=${encodeURIComponent(this.data.tripId)}` })
  },

  async copyAsNewTrip() {
    try {
      const result = await api.copyTrip(this.data.tripId, wx.getStorageSync('travel-agent:user-id') || 'owner')
      wx.setStorageSync('travel-agent:active-trip-id', result.trip_id)
      wx.setStorageSync('travel-agent:session-id', result.trip_id)
      this.setData({ tripId: result.trip_id, readOnly: false })
      await this.loadOverview()
      wx.showToast({ title: '已复制为新行程', icon: 'success' })
    } catch (error) { wx.showToast({ title: error.message, icon: 'none' }) }
  },

  onChatFocus() {
    this.setData({ conversationOpen: true, qualityOpen: false, focusItem: null, level: 'full' })
  },

  openConversation() { this.onChatFocus() },

  async onSend(event) {
    const value = event.detail.value
    if (!value || this.data.readOnly || this.data.sending) return
    const messages = this.data.messages.concat({ role: 'user', content: value })
    this.setData({ messages, conversationOpen: true, level: 'full', sending: true })
    try {
      const userId = wx.getStorageSync('travel-agent:user-id') || this.data.tripId
      const beforeVersion = this.data.planVersion
      const result = await api.postChat(this.data.tripId, value, userId)
      await this.loadOverview({ silent: true })
      const diff = (result.data && result.data.latest_diff) || {}
      const changed = this.data.planVersion > beforeVersion && (!diff.plan_version || diff.plan_version === this.data.planVersion)
      const latestDiff = changed ? diff : {}
      const first = (latestDiff.changed_items || []).find(row => row.day)
      const index = first && this.data.days.findIndex(d => d.raw.day_number === first.day)
      if (index >= 0 && first) this.renderDay(index)
      this.setData({
        latestDiff,
        conversationOpen: true,
        messages: messages.concat({ role: 'assistant', content: !changed && (diff.plan_version || /^(行程已更新|已保存以下调整|凯里只留一天)/.test(result.response || ''))
          ? '暂未看到行程变化，请刷新核对或指定要修改的日期和地点。' : result.response || '未收到修改结果，请刷新核对。' })
      })
      if (changed) this.selectComponent('#toast').show({ text: '已根据对话更新行程', payload: { undo: true } })
    } catch (error) {
      this.setData({ messages: this.data.messages.concat({ role: 'assistant', content: `修改失败：${error.message}` }) })
    } finally {
      this.setData({ sending: false })
    }
  },

  async undoLatestChange() {
    if (this.data.readOnly || !this.data.changes.some(change => change.can_undo)) return
    try {
      await api.rollbackPatch(this.data.tripId, this.data.planVersion)
      await this.loadOverview({ silent: true })
      this.selectComponent('#toast').show({ text: '已撤销上一次改动', actionText: '' })
    } catch (error) {
      wx.showToast({ title: error.message || '撤销失败', icon: 'none' })
    }
  },

  onToastAction(event) { if (event.detail.payload && event.detail.payload.undo) this.undoLatestChange() },
  onViewChange(event) {
    const change = this.data.changes[event.currentTarget.dataset.index]
    const items = (change && change.changed_items) || []
    const summary = items.map(item => item.name || item.action).filter(Boolean).join('、')
    wx.showToast({ title: summary || (change && change.summary) || '行程改动', icon: 'none' })
  },

  onAlertAction(event) {
    const id = event.detail.id
    if (id === 'route-degraded' || id === 'api-error') this.loadOverview()
    else if (id === 'quality') this.openInsight()
  },

  onNetworkChange(isConnected) {
    const offline = !isConnected
    this.setData({ offline, readOnly: offline })
    if (offline) {
      const cached = cache.loadTrip(this.data.tripId)
      if (cached) this.applyOverview(cached, true)
      else this.setData({ loading: false, hasTrip: false, offlineNoCache: true })
    } else {
      this.setData({ offlineNoCache: false })
      this.loadOverview()
    }
  },

  retryOnline() {
    wx.getNetworkType({ success: result => this.onNetworkChange(result.networkType !== 'none') })
  },

  drawOfflineRoute() {
    if (!this._offlineGeometry || !this.data.hasTrip) return
    const info = wx.getWindowInfo ? wx.getWindowInfo() : wx.getSystemInfoSync()
    const width = info.windowWidth
    const height = info.windowHeight
    const ctx = wx.createCanvasContext('offlineRouteCanvas', this)
    ctx.setFillStyle(COLOR.mapBg); ctx.fillRect(0, 0, width, height)
    ctx.setStrokeStyle(COLOR.grid); ctx.setLineWidth(1)
    for (let x = 0; x < width; x += 40) { ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, height); ctx.stroke() }
    for (let y = 0; y < height; y += 40) { ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(width, y); ctx.stroke() }
    const all = []
    this._offlineGeometry.polyline.forEach(line => (line.points || []).forEach(point => all.push(point)))
    this._offlineGeometry.markers.forEach(marker => all.push(marker))
    if (!all.length) { ctx.draw(); return }
    const lats = all.map(point => Number(point.latitude)); const lngs = all.map(point => Number(point.longitude))
    const minLat = Math.min(...lats); const maxLat = Math.max(...lats); const minLng = Math.min(...lngs); const maxLng = Math.max(...lngs)
    const project = point => ({
      x: 32 + (Number(point.longitude) - minLng) / Math.max(maxLng - minLng, 0.0001) * (width - 64),
      y: this.data.navH + 18 + (maxLat - Number(point.latitude)) / Math.max(maxLat - minLat, 0.0001) * Math.max((height - this.data.navH) * 0.30 - 36, 1)
    })
    this._offlineGeometry.polyline.forEach(line => {
      const points = line.points || []; if (points.length < 2) return
      ctx.beginPath(); const first = project(points[0]); ctx.moveTo(first.x, first.y)
      points.slice(1).forEach(point => { const next = project(point); ctx.lineTo(next.x, next.y) })
      ctx.setStrokeStyle(String(line.color || COLOR.primary).slice(0, 7)); ctx.setLineWidth(line.width || 4); ctx.stroke()
    })
    this._offlineGeometry.markers.forEach((marker, index) => {
      const point = project(marker); ctx.beginPath(); ctx.arc(point.x, point.y, 10, 0, Math.PI * 2)
      ctx.setFillStyle(COLOR.primary); ctx.fill(); ctx.setFillStyle(COLOR.white); ctx.setFontSize(11)
      ctx.fillText(String(index + 1), point.x - 3, point.y + 4)
    })
    ctx.draw()
  },

  onEmptyPrompt(event) {
    wx.setStorageSync('travel-agent:draft-prompt', event.detail.text)
    wx.navigateTo({ url: '/pages/planning/index' })
  },

  startPlanning() {
    wx.navigateTo({ url: '/pages/planning/index' })
  }
})
