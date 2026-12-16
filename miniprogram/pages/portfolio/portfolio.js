const api = require('../../utils/api')
const time = require('../../utils/time')

Page({
  data: {
    loading: true,
    error: null,
    needSetup: false,
    d: null,
    brokerStamp: '',
    brokerStaleDays: 0,
    urgentPositions: [],
    expanded: true,
    trading: false,
    maximHits: 0
  },

  onShow() {
    this.load(!!this.data.d)
    time.startAuto(this, () => this.load(true), 15000)
  },

  onHide() {
    time.stopAuto(this)
  },

  onUnload() {
    time.stopAuto(this)
    this._portfolioLoad = null
  },

  onPullDownRefresh() {
    this.load(false, true).then(() => wx.stopPullDownRefresh())
  },

  load(silent, refresh) {
    const previous = this._portfolioLoad
    if (previous && previous.pending && (!refresh || previous.refresh)) return previous.promise

    const current = { refresh, pending: true }
    this._portfolioLoad = current
    if (!silent) this.setData({ loading: !this.data.d, error: null })
    const now = Date.now()
    if (api.hasToken() && (refresh || !this._lastMaximAt || now - this._lastMaximAt > 60000)) {
      this._lastMaximAt = now
      api.get('maxims').then((m) => {
        if (this._portfolioLoad === current) {
          this.setData({ maximHits: (m && m.matches && m.matches.length) || 0 })
        }
      }).catch(() => {})
    }
    current.promise = api
      .get('portfolio', refresh ? { refresh: 1 } : null)
      .then((d) => {
        if (this._portfolioLoad !== current) return
        const app = getApp()
        if (app && app.globalData) {
          app.globalData.portfolio = d
          app.globalData.portfolioAt = Date.now()
        }
        const positions = (d.positions || []).map((p) => {
          const dist = p.stop_distance_pct
          let safePct = 0
          if (dist != null) {
            safePct = Math.max(0, Math.min(100, Math.round((dist / 10) * 100)))
          }
          return { ...p, safeBarPct: safePct }
        })
        const urgentPositions = positions.filter((p) => p.stop_breached || p.near_stop)
        const enriched = { ...d, positions }
        this.setData({
          d: enriched,
          brokerStamp: (d.account?.broker_asof || '').slice(0, 16).replace('T', ' '),
          brokerStaleDays: (d.account && d.account.broker_stale_days) || 0,
          urgentPositions,
          loading: false,
          needSetup: false,
          error: d._fromCache ? '网络波动，当前展示本地缓存快照' : null,
          trading: time.isTradingTime()
        })
      })
      .catch((e) => {
        if (this._portfolioLoad !== current) return
        this.setData({
          loading: false,
          needSetup: e.code === 'setup' || e.code === 'auth',
          error: e.message
        })
      })
      .finally(() => {
        current.pending = false
      })
    return current.promise
  },

  retry() {
    this.load(false, true)
  },

  refreshNow() {
    wx.showNavigationBarLoading()
    this.load(false, true).finally(() => wx.hideNavigationBarLoading())
  },

  toggleSummary() {
    this.setData({ expanded: !this.data.expanded })
  },

  openDetail(e) {
    const { code, name, view } = e.currentTarget.dataset
    if (!code || !/^\d{6}$/.test(String(code))) return
    wx.navigateTo({
      url:
        '/pages/detail/detail?code=' +
        encodeURIComponent(code) +
        '&name=' +
        encodeURIComponent(name || '') +
        (view ? '&view=' + view : '')
    })
  },

  goRules() {
    wx.navigateTo({ url: '/pages/rules/rules' })
  },

  goMaxims() {
    wx.navigateTo({ url: '/pages/maxims/maxims' })
  },

  goPaper() {
    wx.navigateTo({ url: '/pages/paper/paper' })
  },

  goSettings() {
    wx.navigateTo({ url: '/pages/settings/settings' })
  }
})
