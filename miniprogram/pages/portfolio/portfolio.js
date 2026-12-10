const api = require('../../utils/api')
const time = require('../../utils/time')

Page({
  data: {
    loading: true,
    error: null,
    needSetup: false,
    d: null,
    brokerStamp: '',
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
    if (api.hasToken()) {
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
        if (app && app.globalData) app.globalData.portfolio = d
        this.setData({
          d,
          brokerStamp: (d.account?.broker_asof || '').slice(0, 16).replace('T', ' '),
          loading: false,
          needSetup: false,
          error: null,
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
    if (!code) return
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

  goSettings() {
    wx.navigateTo({ url: '/pages/settings/settings' })
  }
})
