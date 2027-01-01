/**
 * chart-lite.js — dependency-free Apple Stocks style interactive line chart.
 *
 * Supports:
 * - Crosshair scrubbing on pointermove / pointerdown (mouse & touch with
 *   touch-action: pan-y), binary-search nearest point lookup, 1px dashed
 *   crosshair, highlighted marker dot, non-overflowing >=13px readout pill,
 *   and optional options.onHover(pointOrNull) callback.
 * - Automatic `themechange` live re-rendering from CSS custom properties.
 * - Responsive redraw via ResizeObserver / window resize.
 * - Idempotent destroy() and automatic cleanup of any prior instance bound to
 *   the same <canvas> to guarantee zero listener leaks across polling/soft-refresh.
 */
(function (global) {
  'use strict';

  var FONT_SANS = '13px -apple-system, "Segoe UI", "PingFang SC", system-ui, sans-serif';
  var FONT_BOLD = '600 13px -apple-system, "Segoe UI", "PingFang SC", system-ui, sans-serif';

  function toNumber(v) {
    var n = typeof v === 'number' ? v : parseFloat(v);
    return isFinite(n) ? n : null;
  }

  function niceTicks(min, max, count) {
    if (!isFinite(min) || !isFinite(max)) return { ticks: [0], min: 0, max: 1 };
    if (min === max) {
      var pad = Math.abs(min) * 0.01 || 1;
      min -= pad;
      max += pad;
    }
    var span = max - min;
    var raw = span / count;
    var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var norm = raw / mag;
    var step = (norm >= 5 ? 10 : norm >= 2 ? 5 : norm >= 1 ? 2 : 1) * mag;
    var start = Math.floor(min / step) * step;
    var end = Math.ceil(max / step) * step;
    var ticks = [];
    for (var v = start; v <= end + step * 0.5; v += step) {
      ticks.push(Math.round(v / step) * step);
    }
    return { ticks: ticks, min: start, max: end };
  }

  function fmtY(v) {
    var abs = Math.abs(v);
    if (abs >= 1e9) return (v / 1e9).toFixed(2) + 'B';
    if (abs >= 1e6) return (v / 1e6).toFixed(2) + 'M';
    if (abs >= 1e4) return (v / 1e3).toFixed(1) + 'K';
    if (abs >= 100) return v.toFixed(0);
    if (abs >= 1) return v.toFixed(2);
    return v.toFixed(4);
  }

  function fmtReadoutNumber(v) {
    if (!isFinite(v)) return '—';
    try {
      return Number(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    } catch (_) {
      return Number(v).toFixed(2);
    }
  }

  function colorWithAlpha(color, alpha) {
    if (!color || typeof color !== 'string') return 'rgba(10, 132, 255, ' + alpha + ')';
    var c = color.trim();
    if (/^#[0-9a-fA-F]{6}$/.test(c)) {
      var r = parseInt(c.slice(1, 3), 16);
      var g = parseInt(c.slice(3, 5), 16);
      var b = parseInt(c.slice(5, 7), 16);
      return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha + ')';
    }
    if (/^#[0-9a-fA-F]{3}$/.test(c)) {
      var r3 = parseInt(c[1] + c[1], 16);
      var g3 = parseInt(c[2] + c[2], 16);
      var b3 = parseInt(c[3] + c[3], 16);
      return 'rgba(' + r3 + ',' + g3 + ',' + b3 + ',' + alpha + ')';
    }
    return c;
  }

  function readThemeTokens() {
    var doc = global.document;
    var root = doc && doc.documentElement;
    var css = root && typeof global.getComputedStyle === 'function'
      ? global.getComputedStyle(root)
      : null;
    var get = function (name, fallback) {
      if (!css) return fallback;
      var val = (css.getPropertyValue(name) || '').trim();
      return val || fallback;
    };
    var isLight = root && root.getAttribute && root.getAttribute('data-theme') === 'light';
    var line = get('--chart-line', '') || get('--accent', isLight ? '#0066cc' : '#0a84ff');
    return {
      isLight: !!isLight,
      line: line,
      accent: get('--accent', line),
      text0: get('--text-0', isLight ? '#1d1d1f' : '#f5f5f7'),
      text2: get('--text-2', isLight ? '#6e6e73' : '#98989d'),
      surface: get('--surface', isLight ? '#ffffff' : '#242426'),
      border: get('--border-strong', '') || get('--border', isLight ? 'rgba(0,0,0,0.14)' : 'rgba(255,255,255,0.16)'),
      grid: get('--chart-grid', '') || get('--border', isLight ? 'rgba(0,0,0,0.08)' : 'rgba(255,255,255,0.08)'),
      success: get('--success', isLight ? '#1b8a3e' : '#30d158'),
      danger: get('--danger', isLight ? '#d70015' : '#ff453a'),
    };
  }

  function drawRoundedRect(ctx, x, y, w, h, r) {
    var radius = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.lineTo(x + w - radius, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
    ctx.lineTo(x + w, y + h - radius);
    ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
    ctx.lineTo(x + radius, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
    ctx.lineTo(x, y + radius);
    ctx.quadraticCurveTo(x, y, x + radius, y);
    ctx.closePath();
  }

  function findNearestPoint(points, targetX) {
    if (!points || !points.length) return null;
    var lo = 0;
    var hi = points.length - 1;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (points[mid].x < targetX) lo = mid + 1;
      else hi = mid;
    }
    var best = points[lo];
    if (lo > 0) {
      var prev = points[lo - 1];
      if (Math.abs(prev.x - targetX) <= Math.abs(best.x - targetX)) {
        best = prev;
      }
    }
    return best;
  }

  function Chart(canvas, config) {
    if (typeof canvas === 'string') {
      canvas = global.document ? global.document.getElementById(canvas) : null;
    }
    if (!canvas) throw new Error('chart-lite: canvas not found');

    if (canvas._chartLiteInstance && typeof canvas._chartLiteInstance.destroy === 'function') {
      canvas._chartLiteInstance.destroy();
    }

    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.config = config || {};
    this._destroyed = false;
    this._activeIndex = null;
    this._hoverPoint = null;
    this._points = [];
    this._plot = null;
    this._rafId = null;
    this._pendingPointer = null;
    this._useLiveTheme = false;

    if (canvas.style) {
      canvas.style.touchAction = 'pan-y';
    }

    this._onResize = this._handleResize.bind(this);
    this._onThemeChange = this._handleThemeChange.bind(this);
    this._onPointerMove = this._handlePointer.bind(this);
    this._onPointerDown = this._handlePointer.bind(this);
    this._onPointerLeave = this._handlePointerLeave.bind(this);

    canvas._chartLiteInstance = this;
    canvas._chartLiteBound = true;

    if (typeof global.addEventListener === 'function') {
      global.addEventListener('resize', this._onResize);
      global.addEventListener('themechange', this._onThemeChange);
    }
    if (typeof canvas.addEventListener === 'function') {
      canvas.addEventListener('pointermove', this._onPointerMove);
      canvas.addEventListener('pointerdown', this._onPointerDown);
      canvas.addEventListener('pointerleave', this._onPointerLeave);
      canvas.addEventListener('pointercancel', this._onPointerLeave);
    }
    if (typeof global.ResizeObserver === 'function' && canvas.parentNode) {
      var self = this;
      this._resizeObserver = new global.ResizeObserver(function () {
        self._handleResize();
      });
      this._resizeObserver.observe(canvas.parentNode);
    } else {
      this._resizeObserver = null;
    }

    this.render();
  }

  Chart.prototype._handleResize = function () {
    if (this._destroyed) return;
    this.render();
  };

  Chart.prototype._handleThemeChange = function () {
    if (this._destroyed) return;
    this._useLiveTheme = true;
    this.render();
  };

  Chart.prototype._pointerCoords = function (e) {
    if (!e) return null;
    var rect = typeof this.canvas.getBoundingClientRect === 'function'
      ? this.canvas.getBoundingClientRect()
      : { left: 0, top: 0, width: 0, height: 0 };
    var x = typeof e.clientX === 'number' && isFinite(e.clientX)
      ? (e.clientX - (rect.left || 0))
      : (typeof e.offsetX === 'number' && isFinite(e.offsetX) ? e.offsetX : null);
    var y = typeof e.clientY === 'number' && isFinite(e.clientY)
      ? (e.clientY - (rect.top || 0))
      : (typeof e.offsetY === 'number' && isFinite(e.offsetY) ? e.offsetY : null);
    if (x === null) return null;
    return { x: x, y: y };
  };

  Chart.prototype._applyPointer = function (coords) {
    if (this._destroyed || !this._plot || !this._points.length) return;
    var plot = this._plot;
    var inX = coords.x >= plot.left - 10 && coords.x <= plot.right + 10;
    var inY = coords.y === null || (coords.y >= plot.top - 16 && coords.y <= plot.bottom + 16);
    if (!inX || !inY) {
      if (this._activeIndex !== null) {
        this._clearHover();
      }
      return;
    }
    var nearest = findNearestPoint(this._points, coords.x);
    if (!nearest) return;
    var changed = this._activeIndex !== nearest.index;
    this._activeIndex = nearest.index;
    this._hoverPoint = nearest;
    this.render();
    if (changed) {
      this._emitHover(nearest);
    }
  };

  Chart.prototype._handlePointer = function (e) {
    if (this._destroyed) return;
    var coords = this._pointerCoords(e);
    if (!coords) return;
    this._pendingPointer = coords;
    if (typeof global.requestAnimationFrame === 'function') {
      if (this._rafId !== null) return;
      var self = this;
      this._rafId = global.requestAnimationFrame(function () {
        self._rafId = null;
        var next = self._pendingPointer;
        self._pendingPointer = null;
        if (next) self._applyPointer(next);
      });
    } else {
      var direct = this._pendingPointer;
      this._pendingPointer = null;
      this._applyPointer(direct);
    }
  };

  Chart.prototype._clearHover = function () {
    var hadHover = this._activeIndex !== null;
    this._activeIndex = null;
    this._hoverPoint = null;
    if (hadHover) {
      this.render();
      this._emitHover(null);
    }
  };

  Chart.prototype._handlePointerLeave = function () {
    if (this._destroyed) return;
    this._pendingPointer = null;
    if (this._rafId !== null && typeof global.cancelAnimationFrame === 'function') {
      global.cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
    this._clearHover();
  };

  Chart.prototype._emitHover = function (point) {
    var opts = (this.config && this.config.options) || {};
    if (typeof opts.onHover === 'function') {
      opts.onHover(point ? {
        index: point.index,
        label: point.label,
        value: point.value,
        delta: point.delta,
        deltaPct: point.deltaPct,
        x: point.x,
        y: point.y,
      } : null);
    }
  };

  Chart.prototype.getHoverState = function () {
    return this._hoverPoint ? {
      index: this._hoverPoint.index,
      label: this._hoverPoint.label,
      value: this._hoverPoint.value,
      delta: this._hoverPoint.delta,
      deltaPct: this._hoverPoint.deltaPct,
    } : null;
  };

  Chart.prototype.update = function () {
    if (this._destroyed) return;
    this.render();
  };

  Chart.prototype.destroy = function () {
    if (this._destroyed) return;
    this._destroyed = true;
    this._activeIndex = null;
    this._hoverPoint = null;
    this._pendingPointer = null;
    if (this._rafId !== null && typeof global.cancelAnimationFrame === 'function') {
      global.cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
    if (typeof global.removeEventListener === 'function') {
      global.removeEventListener('resize', this._onResize);
      global.removeEventListener('themechange', this._onThemeChange);
    }
    if (this.canvas && typeof this.canvas.removeEventListener === 'function') {
      this.canvas.removeEventListener('pointermove', this._onPointerMove);
      this.canvas.removeEventListener('pointerdown', this._onPointerDown);
      this.canvas.removeEventListener('pointerleave', this._onPointerLeave);
      this.canvas.removeEventListener('pointercancel', this._onPointerLeave);
    }
    if (this._resizeObserver && typeof this._resizeObserver.disconnect === 'function') {
      this._resizeObserver.disconnect();
      this._resizeObserver = null;
    }
    if (this.canvas) {
      if (this.canvas._chartLiteInstance === this) {
        this.canvas._chartLiteInstance = null;
      }
      this.canvas._chartLiteBound = false;
    }
  };

  Chart.prototype.render = function () {
    if (this._destroyed) return;
    var canvas = this.canvas;
    var ctx = this.ctx;
    var cfg = this.config || {};
    var data = cfg.data || {};
    var datasets = data.datasets || [];
    var labels = data.labels || [];
    var opts = cfg.options || {};
    var plugins = opts.plugins || {};
    var scales = opts.scales || {};
    var xOpts = scales.x || {};
    var yOpts = scales.y || {};
    var xTicks = xOpts.ticks || {};
    var yTicks = yOpts.ticks || {};
    var theme = readThemeTokens();
    var useLive = this._useLiveTheme || opts.useThemeColors === true;

    var textColor = (!useLive && (xTicks.color || yTicks.color)) || theme.text2;
    var gridColor = (!useLive && ((xOpts.grid && xOpts.grid.color) || (yOpts.grid && yOpts.grid.color))) || theme.grid;

    var rect = typeof canvas.getBoundingClientRect === 'function'
      ? canvas.getBoundingClientRect()
      : { width: 600, height: 220 };
    var parent = canvas.parentNode;
    var parentW = parent && parent.clientWidth ? parent.clientWidth - 24 : 0;
    var cssW = Math.max(240, Math.floor(parentW || rect.width || 600));
    var attrH = typeof canvas.getAttribute === 'function' ? parseInt(canvas.getAttribute('height'), 10) : 0;
    var parentH = parent && parent.clientHeight ? parent.clientHeight : 0;
    var cssH = Math.max(180, attrH || 0, Math.floor(rect.height || parentH || 220));
    var dpr = global.devicePixelRatio || 1;

    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    if (canvas.style) {
      canvas.style.width = cssW + 'px';
      canvas.style.height = cssH + 'px';
    }
    if (typeof ctx.setTransform === 'function') {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    ctx.clearRect(0, 0, cssW, cssH);

    this._points = [];
    this._plot = null;

    if (!datasets.length) return;

    var values = [];
    datasets.forEach(function (ds) {
      (ds.data || []).forEach(function (v) {
        var n = toNumber(v);
        if (n !== null) values.push(n);
      });
    });
    if (!values.length) return;

    var vMin = Math.min.apply(null, values);
    var vMax = Math.max.apply(null, values);
    var pad = (vMax - vMin) * 0.08 || Math.abs(vMax) * 0.02 || 1;
    var scale = niceTicks(vMin - pad, vMax + pad, 5);

    var legendOn = !(plugins.legend && plugins.legend.display === false);
    var padTop = legendOn ? 30 : 28;
    ctx.font = FONT_SANS;
    var padLeft = Math.max(62, Math.ceil(Math.max.apply(null, scale.ticks.map(function (t) {
      return ctx.measureText(fmtY(t)).width;
    }))) + 12);
    var padRight = 14;
    var padBottom = 28;
    var plotW = cssW - padLeft - padRight;
    var plotH = cssH - padTop - padBottom;
    if (plotW <= 10 || plotH <= 10) return;

    this._plot = {
      left: padLeft,
      top: padTop,
      width: plotW,
      height: plotH,
      right: padLeft + plotW,
      bottom: padTop + plotH,
      cssW: cssW,
      cssH: cssH,
    };

    var xAt = function (i) {
      return labels.length <= 1
        ? padLeft + plotW / 2
        : padLeft + (plotW * i) / (labels.length - 1);
    };
    var yAt = function (v) {
      var t = (v - scale.min) / (scale.max - scale.min || 1);
      return padTop + plotH - t * plotH;
    };

    // Horizontal grid + Y labels
    ctx.font = FONT_SANS;
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'right';
    scale.ticks.forEach(function (t) {
      var y = yAt(t);
      if (y < padTop - 1 || y > padTop + plotH + 1) return;
      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padLeft, Math.round(y) + 0.5);
      ctx.lineTo(padLeft + plotW, Math.round(y) + 0.5);
      ctx.stroke();
      ctx.fillStyle = textColor;
      ctx.fillText(fmtY(t), padLeft - 8, y);
    });

    // X labels
    var maxTicks = Math.max(2, parseInt(xTicks.maxTicksLimit, 10) || 8);
    var labelStrs = labels.map(function (l) { return String(l); });
    var dateRe = /^(\d{4}-\d{2}-\d{2})/;
    var firstDate = (labelStrs[0] && labelStrs[0].match(dateRe) || [null, ''])[1];
    var sameDay = labelStrs.every(function (s) {
      return (s.match(dateRe) || [null, ''])[1] === firstDate;
    });
    var perTick = firstDate && !sameDay ? 110 : 86;
    var fitTicks = Math.max(2, Math.floor(plotW / perTick));
    maxTicks = Math.min(maxTicks, fitTicks);
    var stride = Math.max(1, Math.ceil(labels.length / maxTicks));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillStyle = textColor;
    for (var i = 0; i < labels.length; i += stride) {
      var rawLabel = labelStrs[i];
      var tickText = rawLabel;
      if (firstDate) {
        tickText = sameDay ? rawLabel.replace(/^.*\s/, '') : rawLabel.replace(/^\d{4}-/, '');
      }
      var halfW = ctx.measureText(tickText).width / 2;
      ctx.fillText(tickText, Math.min(Math.max(xAt(i), halfW), cssW - halfW), padTop + plotH + 8);
    }

    // Series
    var primaryLineColor = theme.line;
    datasets.forEach(function (ds, dsIdx) {
      var lineColor = (!useLive && ds.borderColor) ? ds.borderColor : theme.line;
      var fillColor = (!useLive && ds.backgroundColor) ? ds.backgroundColor : colorWithAlpha(lineColor, 0.12);
      if (dsIdx === 0) primaryLineColor = lineColor;

      var pts = (ds.data || []).map(function (v, idx) {
        var n = toNumber(v);
        return n === null ? null : { x: xAt(idx), y: yAt(n), value: n, index: idx };
      });

      if (dsIdx === 0) {
        var baseline = null;
        for (var b = 0; b < pts.length; b++) {
          if (pts[b]) { baseline = pts[b].value; break; }
        }
        for (var pIdx = 0; pIdx < pts.length; pIdx++) {
          var item = pts[pIdx];
          if (!item) continue;
          var delta = baseline !== null ? item.value - baseline : 0;
          var deltaPct = (baseline !== null && Math.abs(baseline) > 1e-12) ? (delta / Math.abs(baseline)) * 100 : null;
          this._points.push({
            index: item.index,
            x: item.x,
            y: item.y,
            value: item.value,
            label: labelStrs[item.index] || ('#' + (item.index + 1)),
            delta: delta,
            deltaPct: deltaPct,
          });
        }
      }

      if (ds.fill) {
        var first = null, last = null;
        for (var i2 = 0; i2 < pts.length; i2++) {
          if (pts[i2]) { if (first === null) first = i2; last = i2; }
        }
        if (first !== null) {
          ctx.beginPath();
          ctx.moveTo(pts[first].x, padTop + plotH);
          for (var j = first; j <= last; j++) {
            if (pts[j]) ctx.lineTo(pts[j].x, pts[j].y);
          }
          ctx.lineTo(pts[last].x, padTop + plotH);
          ctx.closePath();
          ctx.fillStyle = fillColor;
          ctx.fill();
        }
      }

      ctx.beginPath();
      ctx.lineWidth = ds.borderWidth || 2;
      ctx.lineJoin = 'round';
      ctx.strokeStyle = lineColor;
      var started = false;
      for (var k = 0; k < pts.length; k++) {
        var p = pts[k];
        if (!p) { started = false; continue; }
        if (!started) { ctx.moveTo(p.x, p.y); started = true; }
        else ctx.lineTo(p.x, p.y);
      }
      ctx.stroke();

      var radius = ds.pointRadius === undefined ? 0 : ds.pointRadius;
      if (radius > 0) {
        ctx.fillStyle = lineColor;
        pts.forEach(function (p) {
          if (!p) return;
          ctx.beginPath();
          ctx.arc(p.x, p.y, radius, 0, Math.PI * 2);
          ctx.fill();
        });
      }
    }, this);

    // Legend (hidden while actively scrubbing so top readout has clean space)
    if (legendOn && datasets[0].label && this._activeIndex === null) {
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.font = FONT_SANS;
      var legendColor = (!useLive && plugins.legend && plugins.legend.labels && plugins.legend.labels.color) || textColor;
      ctx.fillStyle = primaryLineColor;
      ctx.fillRect(padLeft, padTop - 16, 14, 3);
      ctx.fillStyle = legendColor;
      ctx.fillText(datasets[0].label, padLeft + 20, padTop - 15);
    }

    // Active crosshair + Apple Stocks readout pill
    if (this._activeIndex !== null && this._points.length) {
      var activePt = null;
      for (var a = 0; a < this._points.length; a++) {
        if (this._points[a].index === this._activeIndex) {
          activePt = this._points[a];
          break;
        }
      }
      if (activePt) {
        this._hoverPoint = activePt;
        var cx = Math.round(activePt.x) + 0.5;
        ctx.save();
        if (typeof ctx.setLineDash === 'function') ctx.setLineDash([4, 4]);
        ctx.strokeStyle = theme.text2;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(cx, padTop);
        ctx.lineTo(cx, padTop + plotH);
        ctx.stroke();
        ctx.restore();

        // Highlight point
        ctx.save();
        ctx.beginPath();
        ctx.arc(activePt.x, activePt.y, 5, 0, Math.PI * 2);
        ctx.fillStyle = primaryLineColor;
        ctx.fill();
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = theme.surface;
        ctx.stroke();
        ctx.restore();

        // Top readout pill
        var unit = opts.unit !== undefined ? String(opts.unit) : 'USDT';
        var valText = fmtReadoutNumber(activePt.value) + (unit ? ' ' + unit : '');
        var deltaText = '';
        if (this._points.length > 1) {
          var sign = activePt.delta > 0 ? '+' : '';
          deltaText = ' ' + sign + fmtReadoutNumber(activePt.delta);
          if (activePt.deltaPct !== null && isFinite(activePt.deltaPct)) {
            deltaText += ' (' + sign + activePt.deltaPct.toFixed(2) + '%)';
          }
        }
        var mainText = activePt.label + '  ' + valText;
        ctx.font = FONT_BOLD;
        var mainW = ctx.measureText(mainText).width;
        ctx.font = FONT_SANS;
        var deltaW = deltaText ? ctx.measureText(deltaText).width : 0;
        var padX = 10;
        var pillH = 22;
        var totalW = mainW + deltaW + padX * 2;
        if (totalW > plotW) {
          deltaText = '';
          deltaW = 0;
          totalW = Math.min(plotW, mainW + padX * 2);
        }
        var pillX = Math.min(Math.max(activePt.x - totalW / 2, padLeft), padLeft + plotW - totalW);
        var pillY = 3;

        ctx.save();
        drawRoundedRect(ctx, pillX, pillY, totalW, pillH, 6);
        ctx.fillStyle = theme.surface;
        ctx.fill();
        ctx.lineWidth = 1;
        ctx.strokeStyle = theme.border;
        ctx.stroke();

        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        ctx.font = FONT_BOLD;
        ctx.fillStyle = theme.text0;
        ctx.fillText(mainText, pillX + padX, pillY + pillH / 2);

        if (deltaText) {
          ctx.font = FONT_SANS;
          ctx.fillStyle = activePt.delta > 0 ? theme.success : activePt.delta < 0 ? theme.danger : theme.text2;
          ctx.fillText(deltaText, pillX + padX + mainW, pillY + pillH / 2);
        }
        ctx.restore();
      }
    }
  };

  global.Chart = Chart;
})(window);
