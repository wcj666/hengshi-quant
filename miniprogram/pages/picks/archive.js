const api = require('../../utils/api')

const TABS = [
  { key: 'after_close', label: '盘后精选' },
  { key: 'v1', label: 'V1 策略' }
]
const SORTS = [
  { key: 'default', label: '综合排序' },
  { key: 'pct', label: '涨幅' },
  { key: 'volume_ratio', label: '量比' },
  { key: 'amount20_yi', label: '成交额' }
]

Page({
  data: {
    loading: true,
    error: null,
    needSetup: false,
    raw: null,
    tabs: TABS,
    tab: 0,
    sorts: SORTS,
    sortIdx: 0,
    section: null,
    rows: []
  },

  onLoad() {
    this.load()
  },

  onShow() {
    if (this.data.needSetup && api.hasToken()) this.load()
  },

  onPullDownRefresh() {
    this.load(true).then(() => wx.stopPullDownRefresh())
  },

  load(refresh) {
    this.setData({ loading: !this.data.raw, error: null })
    return api
      .get('picks', refresh ? { refresh: 1 } : null)
      .then((d) => {
        this.setData({ raw: d, loading: false, needSetup: false, error: null })
        this.applyView()
      })
      .catch((e) => {
        this.setData({
          loading: false,
          needSetup: e.code === 'setup' || e.code === 'auth',
          error: e.message
        })
      })
  },

  retry() {
    this.load(true)
  },

  applyView() {
    const raw = this.data.raw
    if (!raw) return
    const key = TABS[this.data.tab].key
    const section = raw[key] || { rows: [] }
    const rows = (section.rows || []).slice()
    const sortKey = SORTS[this.data.sortIdx].key
    if (sortKey !== 'default') {
      rows.sort((a, b) => {
        const av = a[sortKey] == null ? -1e18 : Number(a[sortKey])
        const bv = b[sortKey] == null ? -1e18 : Number(b[sortKey])
        return bv - av
      })
    }
    this.setData({ section, rows })
  },

  switchTab(e) {
    const tab = Number(e.currentTarget.dataset.i)
    if (tab === this.data.tab) return
    this.setData({ tab, sortIdx: 0 })
    this.applyView()
  },

  switchSort(e) {
    const sortIdx = Number(e.currentTarget.dataset.i)
    this.setData({ sortIdx })
    this.applyView()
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
