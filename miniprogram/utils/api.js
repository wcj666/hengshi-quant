// 网关请求封装：统一处理地址、令牌、超时和错误提示
let local = {}
try {
  local = require('./local')
} catch (e) {}

const DEFAULT_BASE = (local && local.base) || 'http://127.0.0.1:8766'
const DEFAULT_TOKEN = (local && local.token) || ''

function getConfig() {
  return {
    base: (wx.getStorageSync('hs_base') || DEFAULT_BASE).replace(/\/+$/, ''),
    token: wx.getStorageSync('hs_token') || DEFAULT_TOKEN
  }
}

function saveConfig(base, token) {
  wx.setStorageSync('hs_base', (base || '').trim().replace(/\/+$/, ''))
  wx.setStorageSync('hs_token', (token || '').trim())
}

function hasToken() {
  return !!getConfig().token
}

/**
 * GET /api/mp/v1/<path>
 * @returns Promise<data>；失败时 reject({code, message})
 *   code: 'setup' 未配置令牌 | 'auth' 令牌无效 | 'network' 网络 | 'server' 服务端
 */
function get(path, params, opts) {
  const cfg = getConfig()
  const options = opts || {}
  if (!cfg.token && !options.public) {
    return Promise.reject({ code: 'setup', message: '请先在「设置」中填写网关地址和访问令牌' })
  }
  const query = Object.keys(params || {})
    .filter((k) => params[k] !== undefined && params[k] !== null && params[k] !== '')
    .map((k) => encodeURIComponent(k) + '=' + encodeURIComponent(params[k]))
    .join('&')
  const url = cfg.base + '/api/mp/v1/' + path + (query ? '?' + query : '')
  return new Promise((resolve, reject) => {
    wx.request({
      url,
      method: 'GET',
      timeout: options.timeout || 30000,
      header: cfg.token ? { Authorization: 'Bearer ' + cfg.token } : {},
      success(res) {
        const body = res.data || {}
        if (res.statusCode === 200 && body.ok) return resolve(body.data)
        if (res.statusCode === 401) return reject({ code: 'auth', message: body.error || '访问令牌无效' })
        reject({ code: 'server', message: body.error || ('服务异常（HTTP ' + res.statusCode + '）') })
      },
      fail(err) {
        const msg = (err && err.errMsg) || ''
        let hint = '无法连接网关，请确认电脑端网关和内网穿透已启动'
        if (msg.indexOf('url not in domain list') >= 0) hint = '域名未在白名单：请在手机上打开「开发调试」，或在开发者工具勾选「不校验合法域名」'
        if (msg.indexOf('timeout') >= 0) hint = '请求超时，衡势面板可能正在抓取数据，请稍后下拉刷新'
        reject({ code: 'network', message: hint, raw: msg })
      }
    })
  })
}

module.exports = { DEFAULT_BASE, getConfig, saveConfig, hasToken, get }
