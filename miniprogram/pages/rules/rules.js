// A股黄金铁律：7不买 + 3不卖 + Canvas 2D 形态图解
const BUY_RULES = [
  {
    id: 0,
    short: '1. 周线顶分',
    title: '1. 周线顶分型不买',
    tag: '中期拐点',
    subtitle: '第2周为顶点，第3周收盘跌破中K下方',
    maLabel: 'MA5周线拐头',
    callout: '周线顶分成型 · 不买',
    principle:
      '周线代表中期资金与机构共识；顶分型意味着连续 3 周多头无法再推高重心，且右肩资金开始集中派发，中期趋势转入下跌或深幅调整。',
    level: '周线 3 根 K',
    redline: '破第2周低点',
    stop: '回撤 10%~25%',
    tip: '顶分型第 3 周若放量长阴并跌破 5 周均线，中期至少回避 4~8 周。',
    // [o, h, l, c, vol] 归一化到 0~100
    bars: [
      [30, 38, 25, 36, 32],
      [38, 49, 35, 46, 40],
      [48, 60, 45, 56, 55],
      [58, 76, 54, 68, 78],
      [70, 82, 65, 76, 95],
      [75, 78, 56, 60, 88],
      [59, 63, 44, 48, 66],
      [47, 52, 34, 38, 54]
    ],
    ma: [33, 42, 52, 64, 73, 66, 54, 43],
    calloutIdx: 4
  },
  {
    id: 1,
    short: '2. 高位横盘',
    title: '2. 高位横盘不买',
    tag: '高位派发',
    subtitle: '翻倍或大涨后箱体久盘不上，量能持续消耗',
    maLabel: '高位箱体滞涨',
    callout: '久盘必跌 · 警惕出货',
    principle:
      '大涨之后筹码获利盘丰厚；主力在箱体内反复拉高诱多、逢高派发，成交量放大却无法突破前高，一旦承接耗尽极易向下破箱体。',
    level: '日线 10~20 天',
    redline: '跌破箱体下沿',
    stop: '防向下破位',
    tip: '高位横盘期间阴线放量、阳线缩量，是典型派发信号，宁可错过也不赌突破。',
    bars: [
      [28, 42, 26, 40, 48],
      [42, 62, 40, 60, 72],
      [62, 78, 60, 74, 88],
      [75, 81, 69, 71, 82],
      [72, 79, 68, 76, 65],
      [76, 80, 66, 68, 90],
      [69, 75, 65, 72, 58],
      [71, 73, 48, 50, 96]
    ],
    ma: [35, 50, 66, 73, 74, 72, 71, 60],
    refLine: 66,
    refLabel: '箱体下沿',
    calloutIdx: 5
  },
  {
    id: 2,
    short: '3. 长上影线',
    title: '3. 高位长上影不买',
    tag: '抛压沉重',
    subtitle: '冲高回落留下避雷针，上方套牢盘与兑现盘涌出',
    maLabel: '冲高回落抛压',
    callout: '长上影试盘失败 · 不追',
    principle:
      '高位长上影线说明盘中多头试图拉升时遭遇大规模集中抛售，收盘被砸回开盘附近，当日追高资金全部被套，次日极易形成核按钮惯性。',
    level: '日线关键 K',
    redline: '次日无法反包',
    stop: '防次日低开闷杀',
    tip: '实体很小、上影线超过实体 2 倍且伴随近期天量，先看 2~3 天能否反包，绝不当场接盘。',
    bars: [
      [30, 38, 28, 36, 35],
      [37, 47, 35, 45, 44],
      [46, 56, 44, 54, 52],
      [55, 68, 53, 66, 65],
      [68, 92, 62, 65, 98],
      [64, 67, 52, 54, 76],
      [53, 57, 42, 45, 60],
      [45, 48, 36, 39, 48]
    ],
    ma: [34, 41, 49, 59, 66, 60, 52, 44],
    calloutIdx: 4
  },
  {
    id: 3,
    short: '4. 放量滞涨',
    title: '4. 放量滞涨不买',
    tag: '天量见顶',
    subtitle: '成交量成倍放大，价格涨幅却明显收窄',
    maLabel: '量增价平背离',
    callout: '放量滞涨 · 主力对倒派发',
    principle:
      '量是因、价是果。正常上涨需要筹码锁定；若巨量换手却推不动股价，唯一解释是有人在高位源源不断抛出筹码，由散户承接。',
    level: '日线量价关系',
    redline: '量比>2 且涨幅<2%',
    stop: '防情绪退潮',
    tip: '高位换手率骤增至平日 2~3 倍而 K 线收十字星或小阴小阳，大概率是阶段性顶部。',
    bars: [
      [30, 40, 28, 38, 30],
      [39, 52, 37, 50, 42],
      [51, 65, 49, 63, 55],
      [64, 72, 61, 67, 88],
      [67, 74, 64, 68, 100],
      [68, 72, 62, 64, 94],
      [63, 65, 48, 50, 82],
      [49, 52, 38, 40, 64]
    ],
    ma: [35, 45, 57, 65, 67, 66, 58, 48],
    calloutIdx: 4
  },
  {
    id: 4,
    short: '5. 破位下跌',
    title: '5. 破位下跌不买',
    tag: '趋势破位',
    subtitle: '放量跌穿前期平台支撑，空头趋势确立',
    maLabel: '均线空头向下',
    callout: '平台破位 · 严禁盲目抄底',
    principle:
      '前期密集成交区一旦向下击穿，所有支撑瞬间转化为上方套牢阻力；任何弱反抽都会遭到解套盘打压，接飞刀盈亏比极差。',
    level: '日/周线结构',
    redline: '有效跌破前低平台',
    stop: '至少等右侧底分型',
    tip: '破位后不要因为「跌多了很便宜」就补仓，必须等放量站回平台或出现右侧止跌结构。',
    bars: [
      [68, 74, 63, 70, 45],
      [70, 75, 64, 67, 42],
      [67, 72, 62, 66, 40],
      [65, 67, 48, 50, 88],
      [50, 56, 46, 53, 52],
      [52, 54, 38, 40, 74],
      [40, 44, 30, 32, 62],
      [32, 35, 22, 25, 58]
    ],
    ma: [70, 69, 67, 59, 55, 47, 38, 30],
    refLine: 62,
    refLabel: '前平台支撑',
    calloutIdx: 3
  },
  {
    id: 5,
    short: '6. 长期萎靡',
    title: '6. 长期阴跌萎靡不买',
    tag: '流动性枯竭',
    subtitle: '日均成交低迷、小阴小阳绵绵阴跌，无主力关照',
    maLabel: '均线压制阴跌',
    callout: '无量阴跌 · 时间成本极高',
    principle:
      '股价上涨需要新增资金推动。没有成交额和催化逻辑的标的，即使估值看着便宜也会长期边缘化，消耗机会成本且遇大盘下跌照样跟跌。',
    level: '中期量能观察',
    redline: 'MA20/60 空头压制',
    stop: '回避无量僵尸股',
    tip: '日成交额持续低于 1 亿元、波动极窄且均线空头排列的标的，不要提前潜伏。',
    bars: [
      [62, 65, 58, 59, 32],
      [59, 61, 54, 55, 26],
      [55, 57, 50, 52, 24],
      [52, 55, 49, 50, 22],
      [50, 52, 45, 46, 20],
      [46, 49, 43, 45, 21],
      [45, 47, 40, 41, 18],
      [41, 43, 36, 38, 19]
    ],
    ma: [64, 60, 56, 53, 50, 47, 44, 41],
    calloutIdx: 4
  },
  {
    id: 6,
    short: '7. 破重要均线',
    title: '7. 跌破生命线不买',
    tag: '生命线失守',
    subtitle: '有效跌破 MA20 / MA60 生命线且反抽受阻',
    maLabel: 'MA20 生命线失守',
    callout: '跌破生命线 · 停止开仓',
    principle:
      'MA20 是波段多空分水岭，MA60 是中期牛熊线。价格运行在重要均线下方说明近期买入者普遍亏损，顺势而为的第一条就是不在水下买股。',
    level: 'MA20 / MA60',
    redline: '连续 2~3 日在水下',
    stop: '站回均线再看',
    tip: '反抽触及下弯的 20 日均线无力突破时，不是买点而是离场或减仓点。',
    bars: [
      [62, 70, 60, 68, 54],
      [68, 72, 63, 65, 50],
      [64, 66, 52, 54, 82],
      [54, 60, 51, 58, 48],
      [58, 62, 50, 51, 66],
      [50, 53, 42, 44, 60],
      [44, 47, 36, 38, 55],
      [38, 42, 32, 34, 52]
    ],
    ma: [65, 65, 63, 61, 58, 54, 50, 46],
    calloutIdx: 2
  }
]

const SELL_RULES = [
  {
    id: 0,
    short: '1. 缩量洗盘',
    title: '1. 上升趋势缩量回踩不卖',
    tag: '筹码锁定',
    subtitle: '回踩 MA10/MA20 成交量明显萎缩，主力并未离场',
    maLabel: 'MA10 支撑向上',
    callout: '缩量洗盘 · 筹码锁定不卖',
    principle:
      '真正的出货必然伴随放量；若上升通道中回调大幅缩量且在关键均线上方企稳，说明只是浮筹清洗，主力筹码高度锁定，轻易交出筹码容易卖飞主升浪。',
    level: '日线回踩 2~4 天',
    redline: '不破前阳底/MA10',
    stop: '放量破位再止盈',
    tip: '回调量能缩至前高启动量的一半以内、且未破坏上升低点，耐心持股等待再次放量。',
    bars: [
      [26, 34, 24, 33, 42],
      [34, 46, 32, 45, 68],
      [46, 62, 44, 60, 92],
      [60, 63, 52, 54, 40],
      [54, 57, 49, 51, 30],
      [51, 56, 48, 55, 34],
      [56, 72, 55, 70, 86],
      [71, 86, 69, 84, 96]
    ],
    ma: [28, 37, 48, 51, 50, 52, 62, 74],
    calloutIdx: 4
  },
  {
    id: 1,
    short: '2. 沿5日线强推',
    title: '2. 沿 5 日线主升强推不卖',
    tag: '主升加速',
    subtitle: '重心稳步抬高，收盘始终站稳 5 日线之上',
    maLabel: 'MA5 强势托举',
    callout: '右侧主升浪 · 让利润奔跑',
    principle:
      '主升浪的核心特征是资金持续正反馈、分歧转一致。在强势趋势未破 5 日线前猜顶下车，往往只吃到鱼头却错过最肥厚的鱼身段。',
    level: '日线 MA5 跟踪',
    redline: '收盘不破 MA5',
    stop: '破 5 日线或放巨量分批减',
    tip: '盘中洗盘下探 MA5 后能迅速收回均线上方，继续按均线移动止盈持有。',
    bars: [
      [24, 32, 22, 31, 45],
      [32, 41, 30, 39, 52],
      [40, 49, 38, 48, 58],
      [48, 58, 46, 56, 65],
      [56, 66, 53, 64, 72],
      [64, 75, 62, 73, 78],
      [73, 84, 70, 82, 84],
      [82, 92, 79, 90, 90]
    ],
    ma: [26, 34, 42, 50, 58, 66, 74, 83],
    calloutIdx: 4
  },
  {
    id: 2,
    short: '3. 放量突破前高',
    title: '3. 底部放量突破平台不卖',
    tag: '平台突破',
    subtitle: '长期横盘蓄势后放量长阳突破箱体上沿',
    maLabel: '突破前期箱体',
    callout: '有效突破 · 刚启动别急卖',
    principle:
      '横有多长、竖有多高。箱体长时间换手消化了历史套牢盘，放量阳线突破意味着新资金愿意以更高成本接管筹码，行情往往刚进入第一阶段。',
    level: '日/周线平台',
    redline: '回踩不跌回箱体内',
    stop: '以突破阳线低点防守',
    tip: '刚解套或微盈 5%~8% 就急着落袋最容易卖飞，可把止损上移到突破位上方锁住利润。',
    bars: [
      [36, 43, 33, 40, 32],
      [40, 45, 35, 38, 28],
      [38, 44, 34, 42, 30],
      [42, 46, 36, 39, 26],
      [40, 45, 37, 43, 34],
      [44, 64, 43, 62, 94],
      [62, 72, 58, 69, 82],
      [70, 84, 68, 82, 90]
    ],
    ma: [38, 39, 40, 40, 41, 52, 62, 73],
    refLine: 46,
    refLabel: '箱体上沿',
    calloutIdx: 5
  }
]

const UP = '#f2495c'
const DOWN = '#1fbf75'

Page({
  data: {
    buyRules: BUY_RULES,
    sellRules: SELL_RULES,
    buyIdx: 0,
    sellIdx: 0,
    curBuy: BUY_RULES[0],
    curSell: SELL_RULES[0]
  },

  onReady() {
    this.initCanvas('#buyChart', 'buy', () => this.drawRule('buy', this.data.curBuy, DOWN))
    this.initCanvas('#sellChart', 'sell', () => this.drawRule('sell', this.data.curSell, UP))
  },

  initCanvas(selector, key, cb) {
    this.createSelectorQuery()
      .select(selector)
      .fields({ node: true, size: true })
      .exec((res) => {
        const r = res && res[0]
        if (!r || !r.node) return
        const win = wx.getWindowInfo ? wx.getWindowInfo() : wx.getSystemInfoSync()
        const dpr = win.pixelRatio || 2
        const canvas = r.node
        canvas.width = r.width * dpr
        canvas.height = r.height * dpr
        const ctx = canvas.getContext('2d')
        ctx.scale(dpr, dpr)
        this._charts = this._charts || {}
        this._charts[key] = { ctx, w: r.width, h: r.height }
        if (cb) cb()
      })
  },

  selectBuy(e) {
    const idx = Number(e.currentTarget.dataset.i)
    const rule = BUY_RULES[idx]
    if (!rule) return
    this.setData({ buyIdx: idx, curBuy: rule })
    this.drawRule('buy', rule, DOWN)
  },

  selectSell(e) {
    const idx = Number(e.currentTarget.dataset.i)
    const rule = SELL_RULES[idx]
    if (!rule) return
    this.setData({ sellIdx: idx, curSell: rule })
    this.drawRule('sell', rule, UP)
  },

  drawRule(key, rule, accent) {
    const c = this._charts && this._charts[key]
    if (!c || !rule) return
    const { ctx, w, h } = c
    ctx.clearRect(0, 0, w, h)

    const padX = 18
    const top = 28
    const priceH = Math.round((h - 46) * 0.68)
    const volTop = top + priceH + 22
    const volH = h - volTop - 8
    const bars = rule.bars
    const n = bars.length
    const step = (w - padX * 2) / n
    const bw = Math.min(18, step * 0.42)
    const x = (i) => padX + i * step + step / 2
    const y = (v) => top + (100 - v) / 100 * priceH

    // 均线/结构标题
    ctx.fillStyle = '#f5b83d'
    ctx.font = '11px sans-serif'
    ctx.textAlign = 'left'
    ctx.fillText(rule.maLabel, 8, 16)

    // 分隔线 + 成交量标签
    ctx.strokeStyle = 'rgba(255,255,255,0.08)'
    ctx.lineWidth = 1
    ctx.beginPath()
    ctx.moveTo(8, volTop - 14)
    ctx.lineTo(w - 8, volTop - 14)
    ctx.stroke()
    ctx.fillStyle = '#6f788b'
    ctx.font = '10px sans-serif'
    ctx.fillText('成交量', 8, volTop - 2)

    // 可选支撑/阻力虚线
    if (rule.refLine != null) {
      const ry = y(rule.refLine)
      ctx.save()
      ctx.strokeStyle = 'rgba(76, 141, 255, 0.55)'
      ctx.setLineDash && ctx.setLineDash([4, 4])
      ctx.beginPath()
      ctx.moveTo(8, ry)
      ctx.lineTo(w - 8, ry)
      ctx.stroke()
      ctx.restore()
      if (rule.refLabel) {
        ctx.fillStyle = '#7baeff'
        ctx.font = '10px sans-serif'
        ctx.textAlign = 'right'
        ctx.fillText(rule.refLabel, w - 10, ry - 4)
        ctx.textAlign = 'left'
      }
    }

    // 蜡烛 + 量柱
    bars.forEach((b, i) => {
      const [o, hi, lo, cl, vol] = b
      const isUp = cl >= o
      const col = isUp ? UP : DOWN
      const cx = x(i)
      ctx.strokeStyle = col
      ctx.fillStyle = col
      ctx.lineWidth = 1.5
      ctx.beginPath()
      ctx.moveTo(cx, y(hi))
      ctx.lineTo(cx, y(lo))
      ctx.stroke()
      const y1 = y(Math.max(o, cl))
      const y2 = y(Math.min(o, cl))
      ctx.fillRect(cx - bw / 2, y1, bw, Math.max(3, y2 - y1))

      const vh = (vol / 100) * volH
      ctx.fillRect(cx - bw / 2, volTop + volH - vh, bw, Math.max(2, vh))
    })

    // 均线曲线
    if (rule.ma && rule.ma.length === n) {
      ctx.strokeStyle = '#f5b83d'
      ctx.lineWidth = 1.6
      ctx.beginPath()
      rule.ma.forEach((v, i) => {
        if (i === 0) ctx.moveTo(x(i), y(v))
        else ctx.lineTo(x(i), y(v))
      })
      ctx.stroke()
    }

    // 顶部重点标注框（对齐参考图样式）
    if (rule.callout) {
      ctx.font = 'bold 11px sans-serif'
      const tw = ctx.measureText(rule.callout).width
      const boxW = tw + 18
      const boxH = 22
      const bx = Math.max(8, Math.min(w - boxW - 8, x(rule.calloutIdx || 4) - boxW / 2))
      const by = 4
      ctx.fillStyle = 'rgba(11, 15, 23, 0.88)'
      ctx.fillRect(bx, by, boxW, boxH)
      ctx.strokeStyle = accent
      ctx.lineWidth = 1
      ctx.strokeRect(bx, by, boxW, boxH)
      ctx.fillStyle = accent
      ctx.textAlign = 'center'
      ctx.fillText(rule.callout, bx + boxW / 2, by + 15)
    }
  }
})
