const api = require('../../utils/api')

Page({
  data: {
    loading: true,
    error: null,
    d: null,
    month: ''
  },

  onLoad(opts) {
    this.load(opts && opts.month ? opts.month : '')
  },

  onPullDownRefresh() {
    this.load(this.data.month, true).then(() => wx.stopPullDownRefresh())
  },

  load(month, refresh) {
    const seq = (this._seq || 0) + 1
    this._seq = seq
    this.setData({ loading: true, error: null })
    const params = {}
    if (month) params.month = month
    if (refresh) params.refresh = 1
    return api
      .get('events', Object.keys(params).length ? params : null)
      .then((d) => {
        if (this._seq !== seq) return
        this.setData({ d, month: d.month || month, loading: false, error: null })
      })
      .catch((e) => {
        if (this._seq !== seq) return
        this.setData({ loading: false, error: e.message })
      })
  },

  retry() {
    this.load(this.data.month, true)
  },

  goCurrentMonth() {
    this.load('', false)
  },

  prevMonth() {
    if (this.data.d && this.data.d.prev_month) this.load(this.data.d.prev_month)
  },

  nextMonth() {
    if (this.data.d && this.data.d.next_month) this.load(this.data.d.next_month)
  }
})
