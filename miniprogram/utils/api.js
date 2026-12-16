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

const CACHEABLE_PREFIXES = ['market', 'recommendations', 'portfolio', 'picks', 'events', 'maxims', 'stock/', 'short-term-paper']

function _cacheKey(path) {
  for (let i = 0; i < CACHEABLE_PREFIXES.length; i++) {
    const p = CACHEABLE_PREFIXES[i]
    if (path === p || path.indexOf(p) === 0) return 'hs_cache_' + path
  }
  return ''
}

function readCache(path) {
  const key = _cacheKey(path)
  if (!key) return null
  try {
    const raw = wx.getStorageSync(key)
    if (raw && raw.data && raw.savedAt) return raw
  } catch (e) {}
  return null
}

function writeCache(path, data) {
  const key = _cacheKey(path)
  if (!key || !data || typeof data !== 'object') return
  try {
    wx.setStorageSync(key, { data, savedAt: Date.now() })
  } catch (e) {}
}

/**
 * GET /api/mp/v1/<path>
 * 内置瞬态 502/超时静默重试 1 次 + 本地持久化缓存兜底（弱网/隧道重连不白屏）
 */
function get(path, params, opts) {
  const saved = getConfig()
  const options = opts || {}
  const base = (options.base != null ? String(options.base) : saved.base).trim().replace(/\/+$/, '')
  const token = options.token != null ? String(options.token).trim() : saved.token
  if (!token && !options.public) {
    return Promise.reject({ code: 'setup', message: '请先在「设置」中填写网关地址和访问令牌' })
  }
  const query = Object.keys(params || {})
    .filter((k) => params[k] !== undefined && params[k] !== null && params[k] !== '')
    .map((k) => encodeURIComponent(k) + '=' + encodeURIComponent(params[k]))
    .join('&')
  const url = base + '/api/mp/v1/' + path + (query ? '?' + query : '')
  const maxRetries = options.noRetry || path === 'ping' ? 0 : 1

  function attempt(left) {
    return new Promise((resolve, reject) => {
      wx.request({
        url,
        method: 'GET',
        timeout: options.timeout || 30000,
        header: token ? { Authorization: 'Bearer ' + token } : {},
        success(res) {
          const isObj = res.data && typeof res.data === 'object'
          const body = isObj ? res.data : {}
          if (res.statusCode === 200 && body.ok) {
            writeCache(path, body.data)
            return resolve(body.data)
          }
          if (res.statusCode === 401) {
            return reject({ code: 'auth', message: body.error || '访问令牌无效' })
          }
          const transient = res.statusCode === 502 || res.statusCode === 503 || res.statusCode === 504 || res.statusCode === 530
          if (transient && left > 0) {
            return setTimeout(() => attempt(left - 1).then(resolve, reject), 1000)
          }
          const msg = body.error || (transient
            ? '网关或隧道短暂波动（HTTP ' + res.statusCode + '），请下拉重试'
            : '服务异常（HTTP ' + res.statusCode + '）')
          reject({ code: 'server', statusCode: res.statusCode, transient, message: msg })
        },
        fail(err) {
          const msg = (err && err.errMsg) || ''
          if (left > 0 && msg.indexOf('url not in domain list') < 0) {
            return setTimeout(() => attempt(left - 1).then(resolve, reject), 1000)
          }
          let hint = '无法连接网关，请确认电脑端网关和内网穿透已启动'
          if (msg.indexOf('url not in domain list') >= 0) hint = '域名未在白名单：请在手机上打开「开发调试」，或在开发者工具勾选「不校验合法域名」'
          if (msg.indexOf('timeout') >= 0) hint = '请求超时，衡势面板可能正在抓取数据，请稍后下拉刷新'
          reject({ code: 'network', transient: true, message: hint, raw: msg })
        }
      })
    })
  }

  return attempt(maxRetries).catch((err) => {
    if (options.allowCache !== false && err && err.code !== 'auth' && err.code !== 'setup' && !(params && params.refresh)) {
      const hit = readCache(path)
      if (hit && hit.data && Date.now() - hit.savedAt < 48 * 3600000) {
        return Object.assign({}, hit.data, { _fromCache: true, _cachedAt: hit.savedAt })
      }
    }
    return Promise.reject(err)
  })
}

module.exports = { DEFAULT_BASE, getConfig, saveConfig, hasToken, get, readCache }
