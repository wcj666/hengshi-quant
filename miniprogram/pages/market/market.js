const api = require('../../utils/api')
const time = require('../../utils/time')

const TIER = {
  hot: { label: '过热', cls: 'up' },
  warm: { label: '偏暖', cls: 'up' },
  neutral: { label: '中性', cls: 'gold' },
  cold: { label: '低迷', cls: 'down' },
  freeze: { label: '冰点', cls: 'down' }
}
const LEVEL_CLS = { bull: 'red', bear: 'green', neutral: 'gold' }
const FLOW_TABS = [
  { key: 'industries_inflow', label: '行业流入' },
  { key: 'industries_outflow', label: '行业流出' },
  { key: 'concepts_inflow', label: '概念流入' },
  { key: 'concepts_outflow', label: '概念流出' },
  { key: 'divergence', label: '资金背离' },
  { key: 'rs_rank', label: '5日主线RS' }
]

Page({
  data: {
    loading: true,
    error: null,
    needSetup: false,
    d: null,
    tier: null,
    upW: 0,
    flatW: 0,
    flowTabs: FLOW_TABS,
    flowTab: 0,
    flowRows: [],
    levelCls: LEVEL_CLS,
    trading: false
  },

  onLoad() {
    this.load()
  },

  onShow() {
    time.startAuto(this, () => this.load(true), 30000)
    if (this.data.needSetup && api.hasToken()) this.load()
    else if (this.data.d && this._lastLoadedAt && Date.now() - this._lastLoadedAt > 60000) this.load(true)
  },

  onHide() {
    time.stopAuto(this)
  },

  onUnload() {
    time.stopAuto(this)
  },

  onPullDownRefresh() {
    this.load(false, true).then(() => wx.stopPullDownRefresh())
  },

  load(silent, refresh) {
    if (!silent) this.setData({ loading: !this.data.d, error: null })
    return api
      .get('market', refresh ? { refresh: 1 } : null)
      .then((d) => {
        const s = d.stats || {}
        const total = (s.advancing || 0) + (s.declining || 0) + (s.flat || 0)
        const score = (d.sentiment && d.sentiment.score) || 0
        let tier = TIER[d.sentiment && d.sentiment.tier]
        if (!tier) tier = score >= 70 ? TIER.warm : score >= 45 ? TIER.neutral : TIER.cold
        this._lastLoadedAt = Date.now()
        this.setData({
          d,
          tier,
          upW: total ? (s.advancing / total) * 100 : 0,
          flatW: total ? (s.flat / total) * 100 : 0,
          flowRows: (d.sectors && d.sectors[FLOW_TABS[this.data.flowTab].key]) || [],
          loading: false,
          needSetup: false,
          error: d._fromCache ? '当前为缓存快照（网络波动），请稍后下拉刷新' : null,
          trading: time.isTradingTime()
        })
      })
      .catch((e) => {
        this.setData({ loading: false, needSetup: e.code === 'setup' || e.code === 'auth', error: e.message })
      })
  },

  retry() {
    this.load(false, true)
  },

  switchFlow(e) {
    const i = Number(e.currentTarget.dataset.i)
    const sectors = (this.data.d && this.data.d.sectors) || {}
    this.setData({ flowTab: i, flowRows: sectors[FLOW_TABS[i].key] || [] })
  },

  goEvents() {
    wx.navigateTo({ url: '/pages/events/events' })
  },

  goSettings() {
    wx.navigateTo({ url: '/pages/settings/settings' })
  }
})
