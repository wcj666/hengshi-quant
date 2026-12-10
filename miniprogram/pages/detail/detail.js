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

function saveRecent(code, name) {
  const list = loadList(RECENT_KEY).filter((x) => x.code !== code)
  list.unshift({ code, name: name || code })
  wx.setStorageSync(RECENT_KEY, list.slice(0, 12))
}

Page({
  data: {
    code: '',
    name: '',
    view: 'diag', // diag | kline
    loading: true,
    error: null,
    d: null,
    isFav: false,
    openPlan: false,
    openFund: true,
    openTech: true,
    openChan: false
  },

  onLoad(opts) {
    const code = decodeURIComponent((opts && opts.code) || '')
    const name = decodeURIComponent((opts && opts.name) || '')
    const view = opts && opts.view === 'kline' ? 'kline' : 'diag'
    this.setData({ code, name, view, isFav: this.checkFav(code) })
    if (name) {
      wx.setNavigationBarTitle({ title: `${name} (${code})` })
    } else if (code) {
      wx.setNavigationBarTitle({ title: code })
    }
    if (code) this.load()
  },

  onPullDownRefresh() {
    this.load(true).then(() => wx.stopPullDownRefresh())
  },

  checkFav(code) {
    return loadList(FAV_KEY).some((x) => x.code === code)
  },

  toggleFav() {
    const code = this.data.code
    if (!code) return
    const name = (this.data.d && this.data.d.name) || this.data.name || code
    let list = loadList(FAV_KEY)
    const exists = list.some((x) => x.code === code)
    if (exists) {
      list = list.filter((x) => x.code !== code)
    } else {
      list.unshift({ code, name })
    }
    wx.setStorageSync(FAV_KEY, list.slice(0, 50))
    this.setData({ isFav: !exists })
    wx.showToast({ title: exists ? '已取消收藏' : '已加入收藏', icon: 'none' })
  },

  load(refresh) {
    this.setData({ loading: !this.data.d, error: null })
    return api
      .get('stock/' + this.data.code, refresh ? { refresh: 1 } : null, { timeout: 90000 })
      .then((d) => {
        const name = d.name || this.data.name || d.code
        wx.setNavigationBarTitle({ title: `${name} (${d.code})` })
        saveRecent(d.code, name)
        this.setData({ d, name, loading: false, error: null })
      })
      .catch((e) => {
        this.setData({ loading: false, error: e.message })
      })
  },

  retry() {
    this.load(true)
  },

  switchView(e) {
    const view = e.currentTarget.dataset.v
    if (view && view !== this.data.view) this.setData({ view })
  },

  toggleSection(e) {
    const key = e.currentTarget.dataset.k
    if (key) this.setData({ [key]: !this.data[key] })
  }
})
