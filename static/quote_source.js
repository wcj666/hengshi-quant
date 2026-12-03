const quoteSourceForm = document.getElementById('quote-source-form');
const quoteKey = document.getElementById('quote-api-key');
const quoteStatus = document.getElementById('quote-status');
const quoteButtons = [document.getElementById('quote-save'), document.getElementById('quote-remove')];

async function updateQuoteSource(method) {
  const options = {
    method,
    headers: { 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content }
  };
  if (method === 'PUT') {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify({ api_key: quoteKey.value.trim() });
  }
  quoteKey.value = '';
  quoteButtons.forEach(button => { button.disabled = true; });
  quoteStatus.textContent = method === 'PUT' ? '正在验证同花顺取数权限…' : '正在移除本机 Key…';
  try {
    const response = await fetch('/api/quote-source/tonghuashun', options);
    const result = await response.json();
    if (!response.ok || !result.ok) {
      throw new Error(result.error || '请求失败，请刷新页面重试。');
    }
    quoteStatus.textContent = result.message;
  } catch (error) {
    quoteStatus.textContent = error.message || '请求失败，请刷新页面重试。';
  } finally {
    quoteButtons.forEach(button => { button.disabled = false; });
  }
}

quoteSourceForm.addEventListener('submit', event => {
  event.preventDefault();
  updateQuoteSource('PUT');
});
document.getElementById('quote-remove').addEventListener('click', () => updateQuoteSource('DELETE'));
