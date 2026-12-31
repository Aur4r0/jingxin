/**
 * kline-lite.js — dependency-free Apple Stocks style candlestick chart.
 *
 * Usage:
 *   new KlineLite(canvas, {
 *     candles: [[ts_ms, open, high, low, close, volume], ...],
 *     markers: [{ index, label, color, position: 'above' | 'below' }],
 *     lines:   [{ price, label, color }],
 *     onHover: (candleOrNull) => {},
 *   });
 *
 * Supports:
 * - Crosshair scrubbing (pointermove / pointerdown / pointerleave with rAF
 *   throttling and touch-action: pan-y), showing time + O/H/L/C + bar change%
 *   and trade marker summary in >=13px font.
 * - Automatic `themechange` live re-rendering from CSS custom properties.
 * - Responsive redraw via ResizeObserver / window resize.
 * - Idempotent destroy() and auto-cleanup of prior instance on the same canvas.
 */
(function (global) {
  'use strict';

  var FONT_SANS = '13px -apple-system, "Segoe UI", "PingFang SC", system-ui, sans-serif';
  var FONT_MONO = '13px Consolas, "Cascadia Mono", monospace';

  function pad2(n) { return String(n).padStart(2, '0'); }

  function niceTicks(min, max, count) {
    if (!isFinite(min) || !isFinite(max)) return { ticks: [0], min: 0, max: 1 };
    if (min === max) {
      var p = Math.abs(min) * 0.01 || 1;
      min -= p;
      max += p;
    }
    var raw = (max - min) / count;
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

  function fmtPrice(v) {
    var abs = Math.abs(v);
    if (abs >= 1000) return v.toFixed(2);
    if (abs >= 1) return v.toFixed(4);
    if (abs >= 0.01) return v.toFixed(6);
    return v.toFixed(8);
  }

  function bjParts(ts) {
    var d = new Date(Number(ts) + 8 * 3600 * 1000);
    return {
      y: d.getUTCFullYear(),
      mo: pad2(d.getUTCMonth() + 1),
      day: pad2(d.getUTCDate()),
      h: pad2(d.getUTCHours()),
      mi: pad2(d.getUTCMinutes()),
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

  function findNearestCandle(items, targetX) {
    if (!items || !items.length) return null;
    var lo = 0;
    var hi = items.length - 1;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (items[mid].x < targetX) lo = mid + 1;
      else hi = mid;
    }
    var best = items[lo];
    if (lo > 0) {
      var prev = items[lo - 1];
      if (Math.abs(prev.x - targetX) <= Math.abs(best.x - targetX)) {
        best = prev;
      }
    }
    return best;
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
    return {
      isLight: !!isLight,
      up: get('--success', isLight ? '#1b8a3e' : '#30d158'),
      down: get('--danger', isLight ? '#d70015' : '#ff453a'),
      text0: get('--text-0', isLight ? '#1d1d1f' : '#f5f5f7'),
      text2: get('--text-2', isLight ? '#6e6e73' : '#98989d'),
      surface: get('--surface', isLight ? '#ffffff' : '#242426'),
      border: get('--border-strong', '') || get('--border', isLight ? 'rgba(0,0,0,0.14)' : 'rgba(255,255,255,0.16)'),
      grid: get('--chart-grid', '') || get('--border', isLight ? 'rgba(0,0,0,0.08)' : 'rgba(255,255,255,0.08)'),
      tagText: isLight ? '#ffffff' : '#00160c',
    };
  }

  function KlineLite(canvas, config) {
    if (typeof canvas === 'string') {
      canvas = global.document ? global.document.getElementById(canvas) : null;
    }
    if (!canvas) throw new Error('kline-lite: canvas not found');

    if (canvas._klineLiteInstance && typeof canvas._klineLiteInstance.destroy === 'function') {
      canvas._klineLiteInstance.destroy();
    }

    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.config = config || {};
    this._destroyed = false;
    this._activeIndex = null;
    this._hoverCandle = null;
    this._candles = [];
    this._plot = null;
    this._rafId = null;
    this._pendingPointer = null;

    if (canvas.style) {
      canvas.style.touchAction = 'pan-y';
    }

    this._onResize = this._handleResize.bind(this);
    this._onThemeChange = this._handleThemeChange.bind(this);
    this._onPointerMove = this._handlePointer.bind(this);
    this._onPointerDown = this._handlePointer.bind(this);
    this._onPointerLeave = this._handlePointerLeave.bind(this);

    canvas._klineLiteInstance = this;
    canvas._klineLiteBound = true;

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

  KlineLite.prototype._handleResize = function () {
    if (this._destroyed) return;
    this.render();
  };

  KlineLite.prototype._handleThemeChange = function () {
    if (this._destroyed) return;
    this.render();
  };

  KlineLite.prototype._pointerCoords = function (e) {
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

  KlineLite.prototype._applyPointer = function (coords) {
    if (this._destroyed || !this._plot || !this._candles.length) return;
    var plot = this._plot;
    var inX = coords.x >= plot.left - 8 && coords.x <= plot.right + 8;
    var inY = coords.y === null || (coords.y >= plot.top - 16 && coords.y <= plot.bottom + 16);
    if (!inX || !inY) {
      if (this._activeIndex !== null) {
        this._clearHover();
      }
      return;
    }
    var nearest = findNearestCandle(this._candles, coords.x);
    if (!nearest) return;
    var changed = this._activeIndex !== nearest.index;
    this._activeIndex = nearest.index;
    this._hoverCandle = nearest;
    this.render();
    if (changed) {
      this._emitHover(nearest);
    }
  };

  KlineLite.prototype._handlePointer = function (e) {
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

  KlineLite.prototype._clearHover = function () {
    var hadHover = this._activeIndex !== null;
    this._activeIndex = null;
    this._hoverCandle = null;
    if (hadHover) {
      this.render();
      this._emitHover(null);
    }
  };

  KlineLite.prototype._handlePointerLeave = function () {
    if (this._destroyed) return;
    this._pendingPointer = null;
    if (this._rafId !== null && typeof global.cancelAnimationFrame === 'function') {
      global.cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
    this._clearHover();
  };

  KlineLite.prototype._emitHover = function (item) {
    if (this.config && typeof this.config.onHover === 'function') {
      this.config.onHover(item ? {
        index: item.index,
        ts: item.ts,
        label: item.label,
        open: item.o,
        high: item.h,
        low: item.l,
        close: item.c,
        changePct: item.changePct,
        markers: item.markers.slice(),
      } : null);
    }
  };

  KlineLite.prototype.getHoverState = function () {
    var item = this._hoverCandle;
    return item ? {
      index: item.index,
      ts: item.ts,
      label: item.label,
      open: item.o,
      high: item.h,
      low: item.l,
      close: item.c,
      changePct: item.changePct,
      markers: item.markers.slice(),
    } : null;
  };

  KlineLite.prototype.destroy = function () {
    if (this._destroyed) return;
    this._destroyed = true;
    this._activeIndex = null;
    this._hoverCandle = null;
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
      if (this.canvas._klineLiteInstance === this) {
        this.canvas._klineLiteInstance = null;
      }
      this.canvas._klineLiteBound = false;
    }
  };

  KlineLite.prototype.render = function () {
    if (this._destroyed) return;
    var canvas = this.canvas;
    var ctx = this.ctx;
    var cfg = this.config || {};
    var candles = [];
    (cfg.candles || []).forEach(function (c) {
      if (!c || c.length < 5) return;
      var row = {
        ts: Number(c[0]), o: Number(c[1]), h: Number(c[2]),
        l: Number(c[3]), c: Number(c[4]),
      };
      if ([row.ts, row.o, row.h, row.l, row.c].every(isFinite)) candles.push(row);
    });

    var theme = readThemeTokens();
    var up = theme.up;
    var down = theme.down;
    var textColor = theme.text2;
    var gridColor = theme.grid;
    var tagText = theme.tagText;

    var rect = typeof canvas.getBoundingClientRect === 'function'
      ? canvas.getBoundingClientRect()
      : { width: 600, height: 280 };
    var parent = canvas.parentNode;
    var parentW = parent && parent.clientWidth ? parent.clientWidth - 8 : 0;
    var cssW = Math.max(260, Math.floor(parentW || rect.width || 600));
    var attrH = typeof canvas.getAttribute === 'function' ? parseInt(canvas.getAttribute('height'), 10) : 0;
    var parentH = parent && parent.clientHeight ? parent.clientHeight : 0;
    var cssH = Math.max(200, attrH || Math.floor(rect.height || parentH || 280));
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

    this._candles = [];
    this._plot = null;

    if (!candles.length) {
      ctx.fillStyle = textColor;
      ctx.font = FONT_SANS;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('暂无K线数据', cssW / 2, cssH / 2);
      return;
    }

    var overlayLines = (cfg.lines || []).filter(function (l) {
      return l && isFinite(Number(l.price));
    });

    var lo = Infinity, hi = -Infinity;
    candles.forEach(function (c) {
      if (c.l < lo) lo = c.l;
      if (c.h > hi) hi = c.h;
    });
    overlayLines.forEach(function (l) {
      var p = Number(l.price);
      if (p < lo) lo = p;
      if (p > hi) hi = p;
    });

    var pad = (hi - lo) * 0.06 || Math.abs(hi) * 0.005 || 1;
    var scale = niceTicks(lo - pad, hi + pad, 5);
    ctx.font = FONT_MONO;
    var labelW = Math.max.apply(null, scale.ticks.concat([candles[candles.length - 1].c]).map(function (t) {
      return ctx.measureText(fmtPrice(t)).width;
    }));
    var padLeft = 8, padRight = Math.max(78, Math.ceil(labelW) + 16), padTop = 30, padBottom = 28;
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

    var yAt = function (p) {
      return padTop + (scale.max - p) / (scale.max - scale.min || 1) * plotH;
    };
    var slot = plotW / candles.length;
    var xAt = function (i) { return padLeft + slot * (i + 0.5); };

    // Index markers by candle index for readout
    var markersByIdx = {};
    (cfg.markers || []).forEach(function (m) {
      var idx = Math.max(0, Math.min(candles.length - 1, parseInt(m.index, 10) || 0));
      if (!markersByIdx[idx]) markersByIdx[idx] = [];
      if (m.label) markersByIdx[idx].push(String(m.label));
    });

    // Grid + price labels
    ctx.font = FONT_SANS;
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';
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
      ctx.fillText(fmtPrice(t), padLeft + plotW + 6, y);
    });

    // Time labels
    var first = bjParts(candles[0].ts);
    var last = bjParts(candles[candles.length - 1].ts);
    var sameDay = first.y === last.y && first.mo === last.mo && first.day === last.day;
    var maxXTicks = Math.max(2, Math.floor(plotW / (sameDay ? 80 : 110)));
    var stride = Math.max(1, Math.ceil(candles.length / maxXTicks));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillStyle = textColor;
    for (var i = 0; i < candles.length; i += stride) {
      var p = bjParts(candles[i].ts);
      var label = sameDay ? p.h + ':' + p.mi : p.mo + '-' + p.day + ' ' + p.h + ':' + p.mi;
      var halfW = ctx.measureText(label).width / 2;
      ctx.fillText(label, Math.min(Math.max(xAt(i), halfW), cssW - halfW), padTop + plotH + 8);
    }

    // Candles + cache coordinates
    var bodyW = Math.max(1, Math.min(14, slot * 0.62));
    candles.forEach(function (c, idx) {
      var x = xAt(idx);
      var color = c.c >= c.o ? up : down;
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = Math.max(1, Math.min(2, slot * 0.12));
      ctx.beginPath();
      ctx.moveTo(x, yAt(c.h));
      ctx.lineTo(x, yAt(c.l));
      ctx.stroke();
      var openY = yAt(c.o);
      var closeY = yAt(c.c);
      var top = Math.min(openY, closeY);
      var bodyH = Math.max(1, Math.abs(closeY - openY));
      ctx.fillRect(x - bodyW / 2, top, bodyW, bodyH);

      var bp = bjParts(c.ts);
      var tsLabel = bp.mo + '-' + bp.day + ' ' + bp.h + ':' + bp.mi;
      var chgPct = c.o > 0 ? ((c.c - c.o) / c.o) * 100 : 0;
      this._candles.push({
        index: idx,
        x: x,
        closeY: closeY,
        ts: c.ts,
        label: tsLabel,
        o: c.o,
        h: c.h,
        l: c.l,
        c: c.c,
        changePct: chgPct,
        markers: markersByIdx[idx] || [],
      });
    }, this);

    // Last price line
    var lastCandle = candles[candles.length - 1];
    var lastColor = lastCandle.c >= lastCandle.o ? up : down;
    var lastY = yAt(lastCandle.c);
    ctx.save();
    if (typeof ctx.setLineDash === 'function') ctx.setLineDash([4, 4]);
    ctx.strokeStyle = lastColor;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padLeft, lastY);
    ctx.lineTo(padLeft + plotW, lastY);
    ctx.stroke();
    ctx.restore();
    ctx.fillStyle = lastColor;
    ctx.fillRect(padLeft + plotW + 2, lastY - 10, padRight - 6, 20);
    ctx.fillStyle = tagText;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.font = FONT_MONO;
    ctx.fillText(fmtPrice(lastCandle.c), padLeft + plotW + 6, lastY);

    // Custom horizontal lines (TP / SL...)
    overlayLines.forEach(function (l) {
      var yp = yAt(Number(l.price));
      var color = l.color || textColor;
      ctx.save();
      if (typeof ctx.setLineDash === 'function') ctx.setLineDash([6, 4]);
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(padLeft, yp);
      ctx.lineTo(padLeft + plotW, yp);
      ctx.stroke();
      ctx.restore();
      ctx.fillStyle = color;
      ctx.font = FONT_SANS;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'bottom';
      ctx.fillText((l.label || '') + ' ' + fmtPrice(Number(l.price)), padLeft + 6, yp - 3);
    });

    // Decision markers
    (cfg.markers || []).forEach(function (m) {
      var idx = Math.max(0, Math.min(candles.length - 1, parseInt(m.index, 10) || 0));
      var c = candles[idx];
      var x = xAt(idx);
      var color = m.color || textColor;
      var above = m.position !== 'below';
      var anchorY = above ? yAt(c.h) - 10 : yAt(c.l) + 10;
      if (above) anchorY = Math.max(padTop + 24, anchorY);
      else anchorY = Math.min(padTop + plotH - 24, anchorY);

      ctx.fillStyle = color;
      ctx.beginPath();
      if (above) {
        ctx.moveTo(x, anchorY);
        ctx.lineTo(x - 5, anchorY - 8);
        ctx.lineTo(x + 5, anchorY - 8);
      } else {
        ctx.moveTo(x, anchorY);
        ctx.lineTo(x - 5, anchorY + 8);
        ctx.lineTo(x + 5, anchorY + 8);
      }
      ctx.closePath();
      ctx.fill();

      ctx.font = FONT_SANS;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      var text = String(m.label || '');
      var textW = ctx.measureText(text).width + 12;
      var tx = Math.min(Math.max(x, padLeft + textW / 2), padLeft + plotW - textW / 2);
      var ty = above ? anchorY - 20 : anchorY + 20;
      ctx.fillStyle = color;
      ctx.fillRect(tx - textW / 2, ty - 10, textW, 20);
      ctx.fillStyle = m.color ? '#ffffff' : tagText;
      ctx.fillText(text, tx, ty);
    });

    // Active crosshair + OHLC readout strip
    if (this._activeIndex !== null && this._candles[this._activeIndex]) {
      var active = this._candles[this._activeIndex];
      this._hoverCandle = active;
      var cx = Math.round(active.x) + 0.5;
      var barColor = active.c >= active.o ? up : down;

      ctx.save();
      if (typeof ctx.setLineDash === 'function') ctx.setLineDash([4, 4]);
      ctx.strokeStyle = theme.text2;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx, padTop);
      ctx.lineTo(cx, padTop + plotH);
      ctx.stroke();
      ctx.restore();

      // Highlight dot at close price
      ctx.save();
      ctx.beginPath();
      ctx.arc(active.x, active.closeY, 4.5, 0, Math.PI * 2);
      ctx.fillStyle = barColor;
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = theme.surface;
      ctx.stroke();
      ctx.restore();

      var sign = active.changePct >= 0 ? '+' : '';
      var chgStr = sign + active.changePct.toFixed(2) + '%';
      var markerStr = active.markers.length ? ' · ' + active.markers.join('/') : '';
      var fullText = active.label + '  开 ' + fmtPrice(active.o) + ' 高 ' + fmtPrice(active.h) +
        ' 低 ' + fmtPrice(active.l) + ' 收 ' + fmtPrice(active.c) + ' (' + chgStr + ')' + markerStr;
      var compactText = active.label + '  收 ' + fmtPrice(active.c) + ' (' + chgStr + ')' + markerStr;

      ctx.font = FONT_SANS;
      var readout = ctx.measureText(fullText).width + 18 <= cssW - 12 ? fullText : compactText;
      var boxW = Math.min(cssW - 12, ctx.measureText(readout).width + 18);
      var boxH = 22;
      var boxX = Math.min(Math.max(padLeft, active.x - boxW / 2), cssW - boxW - 6);
      var boxY = 3;

      ctx.save();
      drawRoundedRect(ctx, boxX, boxY, boxW, boxH, 6);
      ctx.fillStyle = theme.surface;
      ctx.fill();
      ctx.lineWidth = 1;
      ctx.strokeStyle = theme.border;
      ctx.stroke();
      ctx.fillStyle = theme.text0;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.font = FONT_SANS;
      ctx.fillText(readout, boxX + 9, boxY + boxH / 2);
      ctx.restore();
    }
  };

  global.KlineLite = KlineLite;
})(window);
