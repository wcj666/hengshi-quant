const api = require('../../utils/api')

const RECENT_KEY = 'hs_recent_stocks'
const FAV_KEY = 'hs_fav_stocks'

function loadList(key) {
  try {
    const arr = wx.getStorageSync(key)
    return Array.isArray(arr) ? arr : []
  } catch (e) {
    return []
  }
}

Page({
  data: {
    query: '',
    searching: false,
    results: [],
    searchErr: '',
    recent: [],
    favs: [],
    holdings: [],
    watchlist: [],
    needSetup: false
  },

  onShow() {
    this.setData({
      recent: loadList(RECENT_KEY),
      favs: loadList(FAV_KEY),
      needSetup: !api.hasToken()
    })
    this.syncPortfolio()
  },

  onHide() {
    clearTimeout(this._timer)
  },

  onUnload() {
    clearTimeout(this._timer)
  },

  onPullDownRefresh() {
    this.setData({ recent: loadList(RECENT_KEY), favs: loadList(FAV_KEY) })
    const app = getApp()
    if (app && app.globalData) app.globalData.portfolioAt = 0
    Promise.resolve(this.syncPortfolio()).finally(() => wx.stopPullDownRefresh())
  },

  syncPortfolio() {
    if (!api.hasToken()) return
    const app = getApp()
    const cached = app && app.globalData && app.globalData.portfolio
    const cachedAt = (app && app.globalData && app.globalData.portfolioAt) || 0
    if (cached) {
      this.setData({
        holdings: cached.positions || [],
        watchlist: cached.watchlist || []
      })
      if (Date.now() - cachedAt < 60000) return
    }
    api
      .get('portfolio')
      .then((d) => {
        if (app && app.globalData) {
          app.globalData.portfolio = d
          app.globalData.portfolioAt = Date.now()
        }
        this.setData({
          holdings: d.positions || [],
          watchlist: d.watchlist || [],
          needSetup: false
        })
      })
      .catch(() => {})
  },

  onInput(e) {
    const q = (e.detail.value || '').trim()
    this.setData({ query: q, searchErr: '' })
    clearTimeout(this._timer)
    if (!q) {
      this.setData({ results: [], searching: false })
      return
    }
    this._timer = setTimeout(() => this.doSearch(q), 260)
  },

  onConfirm() {
    const q = (this.data.query || '').trim()
    if (!q) return
    if (/^\d{6}$/.test(q)) {
      this.openStock(q, '')
      return
    }
    this.doSearch(q)
  },

  clearQuery() {
    clearTimeout(this._timer)
    this.setData({ query: '', results: [], searching: false, searchErr: '' })
  },

  doSearch(q) {
    if (!api.hasToken()) {
      return this.setData({ needSetup: true, searching: false })
    }
    this.setData({ searching: true, searchErr: '' })
    api
      .get('search', { q }, { timeout: 10000 })
      .then((rows) => {
        if (this.data.query !== q) return
        this.setData({ results: Array.isArray(rows) ? rows : [], searching: false })
      })
      .catch((e) => {
        if (this.data.query !== q) return
        this.setData({ searching: false, searchErr: e.message })
      })
  },

  onPick(e) {
    const { code, name, kind } = e.currentTarget.dataset
    if (kind === 'index') {
      wx.showToast({ title: '正在前往大盘护城河', icon: 'none', duration: 1200 })
      wx.switchTab({ url: '/pages/market/market' })
      return
    }
    this.openStock(code, name)
  },

  openStock(code, name) {
    if (!code) return
    wx.navigateTo({
      url: '/pages/detail/detail?code=' + encodeURIComponent(code) + '&name=' + encodeURIComponent(name || '')
    })
  },

  clearRecent() {
    wx.removeStorageSync(RECENT_KEY)
    this.setData({ recent: [] })
  },

  goSettings() {
    wx.navigateTo({ url: '/pages/settings/settings' })
  }
})
