const api = require('../../utils/api')

// 各分组对应的第一性原理说明（与衡势 31 条大A祖训一一对应）
const GROUP_PRINCIPLE = {
  开盘观察: '集合竞价集中反映隔夜一致预期；一致高开往往透支日内买盘，接力不足极易高开低走。',
  早盘和尾盘: '早盘多为情绪宣泄与试盘，午后与尾盘代表大资金对次日风险的真实态度；偷袭拉升往往次日缺乏承接。',
  连涨连跌: '短线筹码获利盘或恐慌盘连续累积后会触发均值回归；未见止跌企稳前，顺惯性逆势操作胜率极低。',
  '量价和 K 线': '成交量是资金成本的直接足迹，K 线形态反映当日多空博弈结果；量价背离或长上影代表供应开始压倒需求。',
  仓位和交易纪律: '单笔胜率永远存在不确定性，决定长期曲线斜率的是止损纪律、仓位上限与不在情绪沸腾处追高。'
}

const FALLBACK_RULES = [
  { id: 0, group: '开盘观察', text: '高开必跑', condition: '三大指数实际开盘价均高于各自昨收。' },
  { id: 1, group: '早盘和尾盘', text: '早上大涨要减仓，早上大跌别慌张。', condition: '早盘相对昨收上涨或下跌达到指数 1%、持仓 3%。' },
  { id: 6, group: '早盘和尾盘', text: '尾盘偷袭突然拉，次日低开要提防。', condition: '14:55 后相对 14:45 上涨至少指数 0.8%、持仓 2%。' },
  { id: 11, group: '连涨连跌', text: '三天不创新高，短线谨防回调。', condition: '连续大涨后近三日未能再创新高。' },
  { id: 12, group: '连涨连跌', text: '涨三不追，跌三不抄。', condition: '连续三日收阳不追高，连续三日收阴不盲目抄底。' },
  { id: 17, group: '量价和 K 线', text: '放量滞涨要减仓，缩量企稳再观察。', condition: '成交量显著放大但涨幅收敛或高位收十字星。' },
  { id: 29, group: '仓位和交易纪律', text: '宁愿卖飞，不愿深套。', condition: '触及固定止损或较成本跌幅触及风控红线。' }
]

Page({
  data: {
    loading: true,
    error: null,
    d: null,
    groups: ['全部'],
    activeGroup: '全部',
    allRules: [],
    filteredRules: [],
    matches: []
  },

  onLoad() {
    this.load()
  },

  onPullDownRefresh() {
    this.load(true).then(() => wx.stopPullDownRefresh())
  },

  load(refresh) {
    this.setData({ loading: !this.data.d, error: null })
    return api
      .get('maxims', refresh ? { refresh: 1 } : null)
      .then((d) => {
        this.applyData(d, null)
      })
      .catch((e) => {
        if (this.data.d) {
          this.setData({ loading: false, error: e.message })
        } else {
          this.applyData(null, e.message)
        }
      })
  },

  applyData(d, err) {
    const matches = ((d && d.matches) || []).map((m, i) => ({ ...m, _k: i + '-' + (m.id || 0) }))
    const hitSet = {}
    const hitScopes = {}
    matches.forEach((m) => {
      if (m.id != null) {
        hitSet[m.id] = true
        if (!hitScopes[m.id]) hitScopes[m.id] = []
        if (m.scope && hitScopes[m.id].indexOf(m.scope) < 0) hitScopes[m.id].push(m.scope)
      }
    })
    const rawRules = (d && d.rules && d.rules.length) ? d.rules : FALLBACK_RULES
    const groupOrder = []
    const enriched = rawRules.map((r) => {
      const g = r.group || '交易纪律'
      if (groupOrder.indexOf(g) < 0) groupOrder.push(g)
      return {
        ...r,
        group: g,
        triggered: !!hitSet[r.id],
        hitText: (hitScopes[r.id] || []).join(' / '),
        principle: GROUP_PRINCIPLE[g] || '识别极端情绪拐点，用客观量化红线替代盘中情绪化决策。'
      }
    })
    const groups = matches.length ? ['全部', '今日触发'].concat(groupOrder) : ['全部'].concat(groupOrder)
    const activeGroup = groups.indexOf(this.data.activeGroup) >= 0 ? this.data.activeGroup : '全部'
    this.setData({
      d,
      error: err,
      loading: false,
      matches,
      allRules: enriched,
      groups,
      activeGroup
    })
    this.filterRules(activeGroup)
  },

  selectGroup(e) {
    const g = e.currentTarget.dataset.g
    if (!g) return
    this.setData({ activeGroup: g })
    this.filterRules(g)
  },

  filterRules(g) {
    const all = this.data.allRules || []
    let list = all
    if (g === '今日触发') {
      list = all.filter((r) => r.triggered)
    } else if (g !== '全部') {
      list = all.filter((r) => r.group === g)
    }
    this.setData({ filteredRules: list })
  },

  openMatch(e) {
    const { subject, scope } = e.currentTarget.dataset
    const m = String(subject || '').match(/(\d{6})/)
    if (!m || String(subject || '').indexOf('index:') === 0) return
    wx.navigateTo({
      url: '/pages/detail/detail?code=' + encodeURIComponent(m[1]) + '&name=' + encodeURIComponent(scope || '')
    })
  }
})
