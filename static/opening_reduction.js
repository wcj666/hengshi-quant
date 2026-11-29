(() => {
  const form = document.getElementById('opening-inventory-form');
  if (!form) return;
  const status = document.getElementById('opening-inventory-status');
  const submit = form.querySelector('button[type="submit"]');
  const token = document.querySelector('meta[name="csrf-token"]').content;

  form.addEventListener('submit', async event => {
    event.preventDefault();
    submit.disabled = true;
    status.textContent = '正在保存…';
    try {
      for (const input of form.querySelectorAll('.opening-quantity')) {
        const response = await fetch('/api/t-availability', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': token },
          body: JSON.stringify({ code: input.dataset.code, available_quantity: input.valueAsNumber }),
        });
        const body = await response.json();
        if (!response.ok || !body.ok) throw new Error(body.error || '保存可卖量失败。');
      }
      status.textContent = '可卖量已保存，后台会在下一轮核验后更新测算。';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      submit.disabled = false;
    }
  });
})();
