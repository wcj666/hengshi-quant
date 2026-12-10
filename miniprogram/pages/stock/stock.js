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

  syncPortfolio() {
    if (!api.hasToken()) return
    const app = getApp()
    const cached = app && app.globalData && app.globalData.portfolio
    if (cached) {
      this.setData({
        holdings: cached.positions || [],
        watchlist: cached.watchlist || []
      })
      return
    }
    api
      .get('portfolio')
      .then((d) => {
        if (app && app.globalData) app.globalData.portfolio = d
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
    const { code, name } = e.currentTarget.dataset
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
