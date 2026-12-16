const api = require('../../utils/api')

Page({
  data: {
    loading: true,
    error: null,
    d: null,
    tab: 0, // 0: 持仓 1: 成交记录 2: 候选监控
    tabs: ['当前持仓', '成交记录', '候选监控']
  },

  onLoad() {
    this.load()
  },

  onShow() {
    if (this.data.d && this._loadedAt && Date.now() - this._loadedAt > 30000) {
      this.load(true)
    }
  },

  onPullDownRefresh() {
    this.load(false, true).finally(() => wx.stopPullDownRefresh())
  },

  load(silent, refresh) {
    if (!silent) this.setData({ loading: !this.data.d, error: null })
    return api
      .get('short-term-paper', refresh ? { refresh: 1 } : null)
      .then((d) => {
        this._loadedAt = Date.now()
        this.setData({
          d,
          loading: false,
          error: d._fromCache ? '网络波动，当前展示本地缓存快照' : null
        })
      })
      .catch((e) => {
        this.setData({ loading: false, error: e.message })
      })
  },

  retry() {
    this.load(false, true)
  },

  switchTab(e) {
    this.setData({ tab: Number(e.currentTarget.dataset.i) || 0 })
  },

  openDetail(e) {
    const { code, name } = e.currentTarget.dataset
    if (!code || !/^\d{6}$/.test(String(code))) return
    wx.navigateTo({
      url: '/pages/detail/detail?code=' + encodeURIComponent(code) + '&name=' + encodeURIComponent(name || '')
    })
  }
})
