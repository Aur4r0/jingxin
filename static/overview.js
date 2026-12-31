/* 只读净值图表（本地零依赖 chart-lite.js 驱动，支持十字准星读数与主题实时重绘）。 */
let overviewChartInstance = null;

function disposeOverviewChart() {
  if (overviewChartInstance) {
    overviewChartInstance.destroy();
    overviewChartInstance = null;
  }
}

function renderOverviewChart(data) {
  disposeOverviewChart();
  const canvas = document.getElementById('equityChart');
  const summary = document.getElementById('chartSummary');
  if (!canvas || !data.length) return;
  if (typeof Chart === 'undefined') {
    if (summary) summary.textContent = '图表模块加载失败，请刷新页面重试。';
    return;
  }

  const number = value => Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const first = Number(data[0].equity);
  const last = Number(data[data.length - 1].equity);
  const totalChange = last - first;

  const renderDefaultSummary = () => {
    if (!summary) return;
    const caption = document.createElement('span');
    caption.textContent = `期初 ${number(first)} → 期末 ${number(last)} USDT`;
    const delta = document.createElement('span');
    delta.textContent = `区间变化 ${totalChange >= 0 ? '+' : ''}${number(totalChange)}${first > 0 ? `（${(totalChange / first * 100).toFixed(2)}%）` : ''}`;
    delta.className = totalChange > 0 ? 'overview-positive' : totalChange < 0 ? 'text-danger' : '';
    summary.replaceChildren(caption, delta);
  };

  const renderHoverSummary = point => {
    if (!summary) return;
    if (!point) {
      renderDefaultSummary();
      return;
    }
    const caption = document.createElement('span');
    caption.textContent = `${point.label} · 权益 ${number(point.value)} USDT`;
    const delta = document.createElement('span');
    const diff = Number(point.delta || 0);
    const pctText = (point.deltaPct !== null && Number.isFinite(point.deltaPct))
      ? `（${diff >= 0 ? '+' : ''}${point.deltaPct.toFixed(2)}%）`
      : '';
    delta.textContent = `较期初 ${diff >= 0 ? '+' : ''}${number(diff)}${pctText}`;
    delta.className = diff > 0 ? 'overview-positive' : diff < 0 ? 'text-danger' : '';
    summary.replaceChildren(caption, delta);
  };

  renderDefaultSummary();

  const labels = data.map(d => new Date(d.time).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }));

  overviewChartInstance = new Chart(canvas, {
    type: 'line',
    data: {
      labels,
      datasets: [{
        label: '账户权益 · USDT',
        data: data.map(d => d.equity),
        borderWidth: 2.5,
        pointRadius: data.length === 1 ? 4 : 0,
        fill: true,
      }],
    },
    options: {
      responsive: true,
      useThemeColors: true,
      unit: 'USDT',
      onHover: renderHoverSummary,
      plugins: { legend: { display: false } },
      scales: {
        x: { ticks: { maxTicksLimit: 5 } },
        y: {},
      },
    },
  });
}
