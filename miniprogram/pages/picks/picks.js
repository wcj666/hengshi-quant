const api = require('../../utils/api')
const time = require('../../utils/time')

const FAV_KEY = 'hs_fav_stocks'

const TABS = [
  { key: 'short', label: '短线' },
  { key: 'mid', label: '中线' },
  { key: 'portfolio', label: '打板' },
  { key: 'leader', label: '龙头' },
  { key: 'bottom_fractal', label: '底分型' },
  { key: 'uptrend_pullback', label: '回调再涨' }
]

const FILTERS = [
  { key: 'all', label: '全部' },
  { key: 'lot3k', label: '1手≤3000' },
  { key: 'lot5k', label: '1手≤5000' },
  { key: 'stop6', label: '止损≤6%' },
  { key: 'mainline', label: '主线流入' }
]

const STATES = {
  ready: '符合筛选条件',
  watch: '观察',
  review: '休市复盘',
  closed: '休市',
  unavailable: '待核验'
}

function beijingDay(ms) {
  return Number.isFinite(ms) ? new Date(ms + 8 * 3600000).toISOString().slice(0, 10) : ''
}

function loadFavMap() {
  try {
    const arr = wx.getStorageSync(FAV_KEY)
    const map = {}
    if (Array.isArray(arr)) {
      arr.forEach((x) => { if (x && x.code) map[x.code] = true })
    }
    return map
  } catch (e) {
    return {}
  }
}

function validCandidatesForStrategy(strategy) {
  if (!strategy || !Array.isArray(strategy.candidates)) return []
  const today = beijingDay(Date.now())
  const isReview = strategy.status === 'review'
  return strategy.candidates.filter((row) => {
    if (!row || !row.code) return false
    if (isReview) return row.price_kind === 'review' || row.review_only === true
    if (row.price_kind === 'live') {
      return !row.source_timestamp || beijingDay(Date.parse(row.source_timestamp)) === today
    }
    return false
  })
}

function matchFilter(row, filterKey) {
  if (!filterKey || filterKey === 'all') return true
  const lot = row.one_lot_cost != null ? Number(row.one_lot_cost) : (row.price != null ? Number(row.price) * 100 : null)
  if (filterKey === 'lot3k') return lot != null && lot <= 3000
  if (filterKey === 'lot5k') return lot != null && lot <= 5000
  if (filterKey === 'stop6') return row.stop_dist_pct != null && Number(row.stop_dist_pct) <= 6
  if (filterKey === 'mainline') return row.is_mainline === true || (row.sector_net_yi != null && Number(row.sector_net_yi) > 0)
  return true
}

function buildView(raw, active, filterKey, favMap) {
  const tabsWithCounts = TABS.map((t) => {
    const sec = raw && raw.strategies && raw.strategies[t.key]
    return { ...t, count: validCandidatesForStrategy(sec).length }
  })
  const strategy = raw && raw.strategies && raw.strategies[active]
  if (!strategy) return { tabs: tabsWithCounts, section: null, statusLabel: '', totalCount: 0 }
  const allCandidates = validCandidatesForStrategy(strategy).map((row) => ({
    ...row,
    isFav: !!favMap[row.code],
    lotCost: row.one_lot_cost != null ? Math.round(row.one_lot_cost) : (row.price != null ? Math.round(row.price * 100) : null)
  }))
  const candidates = allCandidates.filter((row) => matchFilter(row, filterKey))
  const quoteTime = strategy.asof && strategy.asof.replace('T', ' ').slice(0, 19)
  return {
    tabs: tabsWithCounts,
    section: { ...strategy, candidates, quoteTime, isReview: strategy.status === 'review' },
    statusLabel: STATES[strategy.status] || '观察',
    totalCount: allCandidates.length
  }
}

Page({
  data: {
    loading: true,
    error: null,
    fromCache: false,
    needSetup: false,
    raw: null,
    tabs: TABS.map((t) => ({ ...t, count: 0 })),
    filters: FILTERS,
    filterKey: 'all',
    active: 'short',
    showPrinciple: false,
    section: null,
    statusLabel: '',
    totalCount: 0
  },

  onLoad() {
    this._favMap = loadFavMap()
    this.load()
  },

  onShow() {
    this._visible = true
    this._favMap = loadFavMap()
    if (this.data.raw) {
      this.setData(buildView(this.data.raw, this.data.active, this.data.filterKey, this._favMap))
    }
    const staleMs = Date.now() - (this._lastLoadedAt || 0)
    if (!this.data.raw || this.data.error || staleMs > 45000) this.load()
    this.scheduleRefresh()
  },

  onHide() {
    this._visible = false
    clearTimeout(this._autoTimer)
  },

  onUnload() {
    this.onHide()
  },

  onPullDownRefresh() {
    this.load(true).finally(() => wx.stopPullDownRefresh())
  },

  load(refresh) {
    if (this._request) return this._request
    if (refresh || !this.data.raw) this.setData({ loading: true })
    this._request = api.get('recommendations', refresh ? { refresh: 1 } : null)
      .then((raw) => {
        if (!raw || !raw.strategies) throw new Error('推荐数据待更新，请稍后刷新')
        this._lastLoadedAt = Date.now()
        this.setData({
          raw,
          loading: false,
          needSetup: false,
          error: null,
          fromCache: !!raw._fromCache,
          ...buildView(raw, this.data.active, this.data.filterKey, this._favMap || loadFavMap())
        })
      })
      .catch((e) => {
        const needSetup = e.code === 'setup' || e.code === 'auth'
        const keepOld = !needSetup && !!this.data.raw
        this.setData({
          error: e.message,
          needSetup,
          loading: false,
          ...(keepOld ? {} : { raw: null, fromCache: false, ...buildView(null, this.data.active, this.data.filterKey, this._favMap || {}) })
        })
      })
      .finally(() => {
        this._request = null
        this.scheduleRefresh()
      })
    return this._request
  },

  scheduleRefresh() {
    clearTimeout(this._autoTimer)
    if (!this._visible || this.data.needSetup || !api.hasToken()) return
    if (!time.isTradingTime()) return
    const { raw, error } = this.data
    const seconds = (!error && raw && raw.poll_seconds) || 30
    this._autoTimer = setTimeout(() => this.load(), seconds * 1000)
  },

  retry() {
    this.load(true)
  },

  switchTab(e) {
    const key = e.currentTarget.dataset.key
    if (key && key !== this.data.active) {
      this.setData({
        active: key,
        showPrinciple: false,
        ...buildView(this.data.raw, key, this.data.filterKey, this._favMap || loadFavMap())
      })
    }
  },

  switchFilter(e) {
    const key = e.currentTarget.dataset.key || 'all'
    if (key !== this.data.filterKey) {
      this.setData({
        filterKey: key,
        ...buildView(this.data.raw, this.data.active, key, this._favMap || loadFavMap())
      })
    }
  },

  togglePrinciple() {
    this.setData({ showPrinciple: !this.data.showPrinciple })
  },

  toggleFav(e) {
    const { code, name } = e.currentTarget.dataset
    if (!code) return
    let list = []
    try {
      const saved = wx.getStorageSync(FAV_KEY)
      if (Array.isArray(saved)) list = saved
    } catch (err) {}
    const idx = list.findIndex((x) => x && x.code === code)
    if (idx >= 0) {
      list.splice(idx, 1)
      wx.showToast({ title: '已取消收藏', icon: 'none', duration: 1200 })
    } else {
      list.unshift({ code, name: name || code, type: 'stock' })
      list = list.slice(0, 40)
      wx.showToast({ title: '已加入收藏', icon: 'success', duration: 1200 })
    }
    try { wx.setStorageSync(FAV_KEY, list) } catch (err) {}
    this._favMap = loadFavMap()
    this.setData(buildView(this.data.raw, this.data.active, this.data.filterKey, this._favMap))
  },

  openArchive() {
    wx.navigateTo({ url: '/pages/picks/archive' })
  },

  openDetail(e) {
    const { code, name } = e.currentTarget.dataset
    if (!code) return
    wx.navigateTo({
      url: '/pages/detail/detail?code=' + encodeURIComponent(code) + '&name=' + encodeURIComponent(name || '')
    })
  },

  goSettings() {
    wx.navigateTo({ url: '/pages/settings/settings' })
  }
})
