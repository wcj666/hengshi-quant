// 交易时段判断（北京时间），用于决定是否自动刷新
function beijingNow() {
  const now = new Date()
  return new Date(now.getTime() + (now.getTimezoneOffset() + 480) * 60000)
}

function isTradingTime() {
  const d = beijingNow()
  const day = d.getDay()
  if (day === 0 || day === 6) return false
  const hm = d.getHours() * 60 + d.getMinutes()
  return (hm >= 9 * 60 + 15 && hm <= 11 * 60 + 31) || (hm >= 12 * 60 + 59 && hm <= 15 * 60 + 1)
}

function hhmmss(iso) {
  if (!iso) return ''
  const m = String(iso).match(/(\d{2}:\d{2}(:\d{2})?)/)
  return m ? m[1] : String(iso)
}

/**
 * 页面自动刷新：交易时段内每 interval 毫秒执行一次 fn；页面隐藏时停止
 * 用法：onShow 中 startAuto(this, fn, 30000)，onHide/onUnload 中 stopAuto(this)
 */
function startAuto(page, fn, interval) {
  stopAuto(page)
  page._autoTimer = setInterval(() => {
    if (isTradingTime()) fn()
  }, interval)
}

function stopAuto(page) {
  if (page._autoTimer) {
    clearInterval(page._autoTimer)
    page._autoTimer = null
  }
}

module.exports = { isTradingTime, hhmmss, startAuto, stopAuto }
