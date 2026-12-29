/* 危险操作集中确认，仅用户确认后调用原接口。 */
let confirmationBusy = false;

function formatConfirmScope(scope) {
  if (!scope || typeof scope !== 'object') return null;
  const ex = String(scope.exchange || '').trim().toLowerCase();
  const env = String(scope.environment || '').trim().toLowerCase();
  if (scope.label && String(scope.label).trim()) {
    const isLive = env === 'live' || env === 'all' || !env;
    return { text: `目标执行作用域：${String(scope.label).trim()}`, isLive };
  }
  if (!ex || ex === 'all' || !env || env === 'all') {
    if (ex && ex !== 'all') {
      return {
        text: `目标执行作用域：${ex.toUpperCase()} 全部环境（若含实盘将涉及真实资金）`,
        isLive: true,
      };
    }
    if (env === 'live') {
      return {
        text: '目标执行作用域：全部交易所 实盘 · 涉及真实资金',
        isLive: true,
      };
    }
    if (env === 'demo' || env === 'sim') {
      return {
        text: '目标执行作用域：全部交易所 模拟盘',
        isLive: false,
      };
    }
    return {
      text: '目标执行作用域：当前筛选的全部交易所 / 环境（若含实盘将涉及真实资金）',
      isLive: true,
    };
  }
  const isLive = env === 'live';
  return {
    text: isLive
      ? `目标执行作用域：${ex.toUpperCase()} 实盘 · 涉及真实资金`
      : `目标执行作用域：${ex.toUpperCase()} 模拟盘`,
    isLive,
  };
}

async function confirmAction({title, detail, confirmText = '确认', danger = false, scope = null}) {
  if (confirmationBusy) return false;
  confirmationBusy = true;
  const dialog = document.createElement('dialog');
  dialog.className = 'pp-confirm';
  const heading = document.createElement('h2'); heading.textContent = title; heading.id = 'confirmationTitle';
  const environment = document.createElement('p'); environment.className = 'pp-confirm-environment'; environment.textContent = '正在核对交易环境…';
  const description = document.createElement('p'); description.textContent = detail; description.id = 'confirmationDetail';
  dialog.setAttribute('aria-labelledby', heading.id); dialog.setAttribute('aria-describedby', description.id);
  const actions = document.createElement('div'); actions.className = 'pp-confirm-actions';
  const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = 'btn btn-outline-secondary'; cancel.textContent = '取消';
  const accept = document.createElement('button'); accept.type = 'button'; accept.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`; accept.textContent = confirmText; accept.disabled = true;
  actions.append(cancel, accept); dialog.append(heading, environment, description, actions); document.body.append(dialog);
  let accepted = false;
  const result = new Promise(resolve => {
    cancel.onclick = () => dialog.close();
    accept.onclick = () => { accepted = true; dialog.close(); };
    dialog.addEventListener('close', () => {dialog.remove(); confirmationBusy = false; resolve(accepted);}, {once:true});
  });
  dialog.showModal(); cancel.focus();
  const formattedScope = formatConfirmScope(scope);
  if (formattedScope) {
    environment.textContent = formattedScope.text;
    environment.classList.toggle('is-live', formattedScope.isLive);
    accept.disabled = false;
    return result;
  }
  try {
    const config = await api('GET', '/system/config');
    if (!dialog.open) return result;
    const isLive = !config.okx_simulated;
    environment.textContent = isLive ? '当前已保存环境：OKX 实盘 · 涉及真实资金' : '当前已保存环境：OKX 模拟盘';
    environment.classList.toggle('is-live', isLive);
    accept.disabled = false;
  } catch (_) {
    environment.textContent = '无法核对当前交易环境，操作已禁用。请取消并刷新后重试。';
  }
  return result;
}
if (typeof window !== 'undefined') {
  window.confirmAction = confirmAction;
  window.formatConfirmScope = formatConfirmScope;
}
