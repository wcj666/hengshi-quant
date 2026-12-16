// K 线组件：Canvas 2D 绘制蜡烛、均线、成交量与止损/止盈/中枢参考线，支持 30/60/120 根缩放与手指滑动
const UP = '#f2495c'
const DOWN = '#1fbf75'
const GRID = '#222a38'
const LABEL = '#6f788b'
const MA_COLORS = { ma5: '#f5b83d', ma10: '#4cc3ff', ma20: '#b57bff' }

Component({
  properties: {
    bars: { type: Array, value: [] }, // [{d,o,h,l,c,v,ma5,ma10,ma20}]
    mas: { type: Array, value: ['ma5', 'ma10', 'ma20'] },
    title: { type: String, value: '' },
    height: { type: Number, value: 420 }, // rpx
    levels: { type: Object, value: null }, // { stop, target1, target2, pivotLower, pivotUpper }
    zoomable: { type: Boolean, value: true }
  },

  data: { info: null, maItems: [], span: 60, spans: [30, 60, 120] },

  observers: {
    'bars, mas, levels': function () {
      this.setInfo(null)
      this.draw()
    }
  },

  lifetimes: {
    ready() {
      this.init()
    }
  },

  methods: {
    init() {
      this.createSelectorQuery()
        .select('#k')
        .fields({ node: true, size: true, rect: true })
        .exec((res) => {
          const r = res && res[0]
          if (!r || !r.node) return
          const info = wx.getWindowInfo ? wx.getWindowInfo() : wx.getSystemInfoSync()
          const dpr = info.pixelRatio || 2
          const canvas = r.node
          canvas.width = r.width * dpr
          canvas.height = r.height * dpr
          const ctx = canvas.getContext('2d')
          ctx.scale(dpr, dpr)
          this._canvas = canvas
          this._ctx = ctx
          this._w = r.width
          this._h = r.height
          this._left = r.left || 0
          this.draw()
        })
    },

    visibleBars() {
      const all = this.data.bars || []
      const span = this.data.zoomable ? (this.data.span || 60) : all.length
      return all.length > span ? all.slice(-span) : all
    },

    switchSpan(e) {
      const s = Number(e.currentTarget.dataset.s)
      if (!s || s === this.data.span) return
      this._cross = null
      this.setData({ span: s, info: null }, () => this.draw())
    },

    layout() {
      const w = this._w
      const h = this._h
      const top = 6
      const priceH = Math.round((h - 26) * 0.72)
      const volTop = top + priceH + 18
      const volH = h - volTop - 4
      return { w, h, top, priceH, volTop, volH, left: 0, right: w }
    },

    draw(cross) {
      const ctx = this._ctx
      if (!ctx) return
      const bars = this.visibleBars()
      const mas = this.data.mas || []
      const lv = this.data.levels || null
      const L = this.layout()
      ctx.clearRect(0, 0, L.w, L.h)
      if (!bars.length) {
        ctx.fillStyle = LABEL
        ctx.font = '12px sans-serif'
        ctx.textAlign = 'center'
        ctx.fillText('暂无K线数据', L.w / 2, L.h / 2)
        this.setMa(null)
        return
      }
      let hi = -Infinity
      let lo = Infinity
      let vmax = 0
      bars.forEach((b) => {
        hi = Math.max(hi, b.h)
        lo = Math.min(lo, b.l)
        mas.forEach((k) => {
          if (b[k] != null) {
            hi = Math.max(hi, b[k])
            lo = Math.min(lo, b[k])
          }
        })
        vmax = Math.max(vmax, b.v || 0)
      })
      // Keep reference levels within a reasonable expansion band so extreme targets don't squash candles
      const barSpan = Math.max(hi - lo, hi * 0.05)
      if (lv) {
        ;['stop', 'target1', 'target2', 'pivotLower', 'pivotUpper'].forEach((k) => {
          const val = Number(lv[k])
          if (Number.isFinite(val) && val > 0 && val >= lo - barSpan * 0.6 && val <= hi + barSpan * 0.6) {
            hi = Math.max(hi, val)
            lo = Math.min(lo, val)
          }
        })
      }
      const pad = (hi - lo) * 0.06 || 1
      hi += pad
      lo -= pad
      const n = bars.length
      const step = L.w / n
      const bw = Math.max(1.2, step * 0.68)
      const y = (v) => L.top + (hi - v) / (hi - lo) * L.priceH
      const x = (i) => i * step + step / 2
      this._geo = { step, n }

      // 网格与价格刻度
      ctx.strokeStyle = GRID
      ctx.lineWidth = 0.5
      ctx.fillStyle = LABEL
      ctx.font = '10px sans-serif'
      ctx.textAlign = 'left'
      for (let i = 0; i <= 3; i++) {
        const gy = L.top + L.priceH * i / 3
        ctx.beginPath()
        ctx.moveTo(0, gy)
        ctx.lineTo(L.w, gy)
        ctx.stroke()
        const val = hi - (hi - lo) * i / 3
        ctx.fillText(val.toFixed(2), 2, i === 0 ? gy + 10 : gy - 2)
      }
      ctx.beginPath()
      ctx.moveTo(0, L.volTop)
      ctx.lineTo(L.w, L.volTop)
      ctx.stroke()

      // 缠论中枢阴影带
      if (lv && Number.isFinite(Number(lv.pivotLower)) && Number.isFinite(Number(lv.pivotUpper))) {
        const pLo = Number(lv.pivotLower)
        const pHi = Number(lv.pivotUpper)
        if (pHi > pLo && pHi >= lo && pLo <= hi) {
          const py1 = Math.max(L.top, y(pHi))
          const py2 = Math.min(L.top + L.priceH, y(pLo))
          if (py2 > py1) {
            ctx.fillStyle = 'rgba(181, 123, 255, 0.10)'
            ctx.fillRect(0, py1, L.w, py2 - py1)
          }
        }
      }

      // 蜡烛与成交量
      bars.forEach((b, i) => {
        const up = b.c >= b.o
        const color = up ? UP : DOWN
        const cx = x(i)
        ctx.strokeStyle = color
        ctx.fillStyle = color
        ctx.lineWidth = 1
        ctx.beginPath()
        ctx.moveTo(cx, y(b.h))
        ctx.lineTo(cx, y(b.l))
        ctx.stroke()
        const y1 = y(Math.max(b.o, b.c))
        const y2 = y(Math.min(b.o, b.c))
        ctx.fillRect(cx - bw / 2, y1, bw, Math.max(1, y2 - y1))
        if (vmax > 0 && b.v) {
          const vh = (b.v / vmax) * L.volH
          ctx.globalAlpha = 0.85
          ctx.fillRect(cx - bw / 2, L.volTop + L.volH - vh, bw, vh)
          ctx.globalAlpha = 1
        }
      })

      // 均线
      mas.forEach((k) => {
        ctx.strokeStyle = MA_COLORS[k] || '#ccc'
        ctx.lineWidth = 1
        ctx.beginPath()
        let started = false
        bars.forEach((b, i) => {
          if (b[k] == null) return
          if (!started) {
            ctx.moveTo(x(i), y(b[k]))
            started = true
          } else ctx.lineTo(x(i), y(b[k]))
        })
        ctx.stroke()
      })

      // 止损 / 第一止盈 / 第二止盈 参考虚线
      if (lv) {
        const refLines = [
          { key: 'stop', label: '止损', color: '#22c55e' },
          { key: 'target1', label: 'TP1', color: '#f5b83d' },
          { key: 'target2', label: 'TP2', color: '#4cc3ff' }
        ]
        ctx.font = '9px sans-serif'
        ctx.textAlign = 'right'
        refLines.forEach((rl) => {
          const val = Number(lv[rl.key])
          if (!Number.isFinite(val) || val <= 0 || val < lo || val > hi) return
          const ry = y(val)
          ctx.strokeStyle = rl.color
          ctx.lineWidth = 0.9
          ctx.setLineDash && ctx.setLineDash([4, 3])
          ctx.beginPath()
          ctx.moveTo(0, ry)
          ctx.lineTo(L.w, ry)
          ctx.stroke()
          ctx.setLineDash && ctx.setLineDash([])
          ctx.fillStyle = rl.color
          ctx.fillText(`${rl.label} ${val.toFixed(2)}`, L.w - 2, ry > L.top + 12 ? ry - 3 : ry + 10)
        })
      }

      // 日期刻度
      ctx.fillStyle = LABEL
      ctx.font = '10px sans-serif'
      ctx.textAlign = 'left'
      ctx.fillText(bars[0].d.slice(2), 2, L.volTop - 5)
      ctx.textAlign = 'center'
      ctx.fillText(bars[Math.floor(n / 2)].d.slice(2), L.w / 2, L.volTop - 5)
      ctx.textAlign = 'right'
      ctx.fillText(bars[n - 1].d.slice(2), L.w - 2, L.volTop - 5)

      // 十字光标
      if (cross != null && bars[cross]) {
        const cx = x(cross)
        const cy = y(bars[cross].c)
        ctx.strokeStyle = 'rgba(232,235,242,0.55)'
        ctx.lineWidth = 0.5
        ctx.setLineDash && ctx.setLineDash([3, 3])
        ctx.beginPath()
        ctx.moveTo(cx, L.top)
        ctx.lineTo(cx, L.volTop + L.volH)
        ctx.moveTo(0, cy)
        ctx.lineTo(L.w, cy)
        ctx.stroke()
        ctx.setLineDash && ctx.setLineDash([])
      }
      this.setMa(cross != null ? bars[cross] : bars[n - 1])
    },

    setMa(bar) {
      const items = (this.data.mas || []).map((k) => ({
        k: k.toUpperCase().replace('MA', 'MA'),
        color: MA_COLORS[k] || '#ccc',
        v: bar && bar[k] != null ? Number(bar[k]).toFixed(2) : '--'
      }))
      this.setData({ maItems: items })
    },

    setInfo(bar, prev) {
      if (!bar) return this.setData({ info: null })
      const base = prev ? prev.c : bar.o
      const pct = base ? ((bar.c / base - 1) * 100) : 0
      this.setData({
        info: {
          d: bar.d,
          o: bar.o.toFixed(2),
          h: bar.h.toFixed(2),
          l: bar.l.toFixed(2),
          c: bar.c.toFixed(2),
          pct: (pct > 0 ? '+' : '') + pct.toFixed(2) + '%',
          cls: pct > 0 ? 'up' : pct < 0 ? 'down' : ''
        }
      })
    },

    onTouch(e) {
      const t = e.touches && e.touches[0]
      if (!t || !this._geo) return
      const px = typeof t.x === 'number' ? t.x : (t.clientX - (this._left || 0))
      const i = Math.max(0, Math.min(this._geo.n - 1, Math.floor(px / this._geo.step)))
      if (i === this._cross) return
      this._cross = i
      const bars = this.visibleBars()
      this.setInfo(bars[i], bars[i - 1])
      this.draw(i)
    },

    onTouchEnd() {
      this._cross = null
      this.setInfo(null)
      this.draw()
    }
  }
})
