const api = require('../../utils/api')

Page({
  data: {
    base: '',
    token: '',
    testing: false,
    result: null
  },

  onLoad() {
    const cfg = api.getConfig()
    this.setData({ base: cfg.base, token: cfg.token })
  },

  onBaseInput(e) {
    this.setData({ base: e.detail.value })
  },

  onTokenInput(e) {
    this.setData({ token: e.detail.value })
  },

  saveAndTest() {
    if (this.data.testing) return
    const base = (this.data.base || '').trim().replace(/\/+$/, '')
    const token = (this.data.token || '').trim()
    if (!base || !/^https?:\/\/.+/.test(base)) {
      return this.setData({ result: { ok: false, text: '请填写以 http:// 或 https:// 开头的有效网关地址' } })
    }
    if (!token) {
      return this.setData({ result: { ok: false, text: '请填写访问令牌（在电脑端运行 --add-token 生成）' } })
    }
    this.setData({ testing: true, result: null })
    api
      .get('whoami', null, { base, token, timeout: 10000 })
      .then((d) => {
        api.saveConfig(base, token)
        const app = getApp()
        if (app && app.globalData) {
          app.globalData.portfolio = null
          app.globalData.portfolioAt = 0
        }
        const up = d.upstream_ok ? '衡势本地面板在线' : '网关在线，但衡势本地面板(8765)未响应'
        const ths = d.ths_connected ? ' · 同花顺实时接口已就绪' : ''
        this.setData({
          testing: false,
          result: {
            ok: !!d.upstream_ok,
            text: `连接成功并已保存 · 身份：${d.user} · 网关 v${d.version} · ${up}${ths}`
          }
        })
        if (d.upstream_ok) {
          wx.showToast({ title: '已连接并保存', icon: 'success' })
        }
      })
      .catch((e) => {
        this.setData({ testing: false, result: { ok: false, text: '连接失败（原配置未改动）：' + e.message } })
      })
  },

  resetDefault() {
    this.setData({ base: api.DEFAULT_BASE })
  }
})
