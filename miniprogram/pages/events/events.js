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
    this.load(this.data.month).then(() => wx.stopPullDownRefresh())
  },

  load(month) {
    this.setData({ loading: true, error: null })
    return api
      .get('events', month ? { month } : null)
      .then((d) => {
        this.setData({ d, month: d.month || month, loading: false, error: null })
      })
      .catch((e) => {
        this.setData({ loading: false, error: e.message })
      })
  },

  retry() {
    this.load(this.data.month)
  },

  prevMonth() {
    if (this.data.d && this.data.d.prev_month) this.load(this.data.d.prev_month)
  },

  nextMonth() {
    if (this.data.d && this.data.d.next_month) this.load(this.data.d.next_month)
  }
})
