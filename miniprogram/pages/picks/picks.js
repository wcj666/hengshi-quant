const api = require('../../utils/api')

const TABS = [
  { key: 'short', label: '短线' },
  { key: 'mid', label: '中线' },
  { key: 'portfolio', label: '组合' },
  { key: 'leader', label: '龙头' }
]

const STATES = {
  ready: '符合筛选条件',
  watch: '观察',
  closed: '休市',
  unavailable: '待核验'
}

function beijingDay(ms) {
  return Number.isFinite(ms) ? new Date(ms + 8 * 3600000).toISOString().slice(0, 10) : ''
}

function isCurrentSnapshot(raw) {
  return raw && beijingDay(Date.parse(raw.generated_at)) === beijingDay(Date.now())
}

function sectionView(raw, active) {
  const strategy = isCurrentSnapshot(raw) && raw.strategies && raw.strategies[active]
  if (!strategy) return { section: null, statusLabel: '' }
  const today = beijingDay(Date.now())
  const candidates = (strategy.candidates || []).filter((row) =>
    row.price_kind === 'live' && beijingDay(Date.parse(row.source_timestamp)) === today
  )
  const quoteTime = strategy.asof && strategy.asof.replace('T', ' ').slice(0, 19)
  return {
    section: { ...strategy, candidates, quoteTime },
    statusLabel: STATES[strategy.status] || '观察'
  }
}

Page({
  data: {
    loading: true,
    error: null,
    needSetup: false,
    raw: null,
    tabs: TABS,
    active: 'short',
    section: null,
    statusLabel: ''
  },

  onLoad() {
    this.load()
  },

  onShow() {
    this._visible = true
    if (this.data.raw || this.data.error) this.load()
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
    if (this.data.raw && !isCurrentSnapshot(this.data.raw)) {
      this.setData({ raw: null, loading: true, error: null, ...sectionView(null, this.data.active) })
    }
    if (this._request) return this._request
    if (refresh || !this.data.raw) this.setData({ loading: true })
    this._request = api.get('recommendations', refresh ? { refresh: 1 } : null)
      .then((raw) => {
        if (!isCurrentSnapshot(raw)) throw new Error('推荐数据待更新，请稍后刷新')
        this.setData({
          raw,
          loading: false,
          needSetup: false,
          error: null,
          ...sectionView(raw, this.data.active)
        })
      })
      .catch((e) => {
        const needSetup = e.code === 'setup' || e.code === 'auth'
        this.setData({
          error: e.message,
          needSetup,
          loading: false,
          raw: null,
          ...sectionView(null, this.data.active)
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
    const { raw, error } = this.data
    const seconds = (!error && raw && raw.poll_seconds) || 30
    this._autoTimer = setTimeout(() => this.load(), seconds * 1000)
  },

  retry() {
    this.load(true)
  },

  switchTab(e) {
    const key = e.currentTarget.dataset.key
    if (key !== this.data.active) this.setData({ active: key, ...sectionView(this.data.raw, key) })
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
