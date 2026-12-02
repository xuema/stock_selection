/* KlineFB — 日K多源兜底：东财多镜像 → 腾讯 → 同花顺
   用法：KlineFB.fetch(code, {lmt, fqt, order}, cb)
        cb(err, bars, srcName)；bars 升序 [{d,o,c,h,l,v}]，v 单位=手
   口径坑：东财/腾讯 列序 O,C,H,L,V；同花顺 列序 O,H,L,C 且日期 YYYYMMDD、量为股(÷100)；同花顺盘中不含今日 bar */
(function (global) {
'use strict';
var EM_HOSTS = [
  'https://push2his.eastmoney.com',
  'https://82.push2his.eastmoney.com',
  'https://72.push2his.eastmoney.com',
  'https://7.push2his.eastmoney.com',
  'https://23.push2his.eastmoney.com'
];
var SRC_NAME = { em: '东财', tx: '腾讯', ths: '同花顺' };
var seq = 0;
function noop() {}

function loadScript(url, ms, cb) {
  var s = document.createElement('script'), done = false;
  var t = setTimeout(function () { fin(new Error('timeout')); }, ms);
  function fin(err) {
    if (done) return; done = true;
    clearTimeout(t); s.onload = s.onerror = null;
    if (s.parentNode) s.parentNode.removeChild(s);
    cb(err);
  }
  s.onload = function () { fin(null); };
  s.onerror = function () { fin(new Error('script-error')); };
  s.src = url;
  (document.head || document.documentElement).appendChild(s);
}

function parseEM(js) {
  var ks = js && js.data && js.data.klines;
  if (!ks || !ks.length) return null;
  var out = [];
  for (var i = 0; i < ks.length; i++) {
    var p = ks[i].split(',');
    if (p.length < 6) continue;
    out.push({ d: p[0], o: +p[1], c: +p[2], h: +p[3], l: +p[4], v: +p[5] });
  }
  return out.length ? out : null;
}
function parseTX(js, sym) {
  var d = js && js.data && js.data[sym];
  var rows = d && (d.qfqday || d.day);
  if (!rows || !rows.length) return null;
  var out = [];
  for (var i = 0; i < rows.length; i++) {
    var p = rows[i];
    if (!p || p.length < 6) continue;
    out.push({ d: p[0], o: +p[1], c: +p[2], h: +p[3], l: +p[4], v: +p[5] });
  }
  return out.length ? out : null;
}
function parseTHS(js, lmt) {
  var str = js && js.data;
  if (typeof str !== 'string' || !str) return null;
  var rows = str.split(';'), out = [];
  for (var i = 0; i < rows.length; i++) {
    var p = rows[i].split(',');
    if (p.length < 6 || !/^\d{8}$/.test(p[0])) continue;
    var d = p[0];
    out.push({ d: d.slice(0, 4) + '-' + d.slice(4, 6) + '-' + d.slice(6, 8), o: +p[1], h: +p[2], l: +p[3], c: +p[4], v: +p[5] / 100 });
  }
  if (!out.length) return null;
  if (lmt && out.length > lmt) out = out.slice(-lmt);
  return out;
}

function emFetch(code, lmt, fqt, host, cb) {
  var name = '__kfb_em' + (++seq) + '_' + Date.now();
  global[name] = function (js) {
    global[name] = noop; // 超时后才到的响应不报错
    var bars = null;
    try { bars = parseEM(js); } catch (e) {}
    cb(bars ? null : new Error('empty'), bars);
  };
  var url = host + '/api/qt/stock/kline/get?cb=' + name
    + '&secid=' + (code.charAt(0) === '6' ? '1.' : '0.') + code
    + '&klt=101&fqt=' + fqt + '&lmt=' + lmt + '&end=20500101'
    + '&fields1=f1&fields2=f51,f52,f53,f54,f55,f56&_=' + Date.now();
  loadScript(url, 3000, function (err) {
    if (err) { global[name] = noop; cb(err); }
  });
}
function txFetch(code, lmt, fqt, cb) {
  var sym = (code.charAt(0) === '6' ? 'sh' : 'sz') + code;
  var name = '__kfb_tx' + (++seq) + '_' + Date.now();
  var param = sym + ',day,,,' + lmt + ',' + (fqt === '1' ? 'qfq' : '');
  var url = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?_var=' + name
    + '&param=' + encodeURIComponent(param) + '&_=' + Date.now();
  loadScript(url, 10000, function (err) {
    var bars = null;
    if (!err) { try { bars = parseTX(global[name], sym); } catch (e) {} }
    try { delete global[name]; } catch (e) { global[name] = noop; }
    cb(bars ? null : new Error(err ? 'script-error' : 'empty'), bars);
  });
}
function thsFetch(code, lmt, cb) {
  var name = 'quotebridge_v6_line_hs_' + code + '_01_last';
  var done = false;
  global[name] = function (js) {
    if (done) return; done = true;
    global[name] = noop;
    var bars = null;
    try { bars = parseTHS(js, lmt); } catch (e) {}
    cb(bars ? null : new Error('empty'), bars);
  };
  loadScript('https://d.10jqka.com.cn/v6/line/hs_' + code + '/01/last.js?_=' + Date.now(), 10000, function (err) {
    if (err && !done) { done = true; global[name] = noop; cb(err); }
  });
}

var impl = {
  emChain: function (code, lmt, fqt, cb) {
    var i = 0;
    (function tryHost() {
      if (i >= EM_HOSTS.length) return cb(new Error('em-all'));
      emFetch(code, lmt, fqt, EM_HOSTS[i++], function (err, bars) {
        if (err || !bars) return tryHost();
        cb(null, bars);
      });
    })();
  },
  tx: txFetch,
  ths: thsFetch
};
/* 熔断：东财连续 EM_TRIP 只全镜像失败 → 冷却 EM_COOL_MS 内直接跳过东财（避免每只烧 5×3s） */
var EM_TRIP = 6, EM_COOL_MS = 10 * 60 * 1000;
var emStreak = 0, emCoolUntil = 0;
impl.em = function (code, lmt, fqt, cb) {
  if (Date.now() < emCoolUntil) { cb(new Error('em-cool')); return; }
  impl.emChain(code, lmt, fqt, function (err, bars) {
    if (err) {
      emStreak++;
      if (emStreak >= EM_TRIP) { emStreak = 0; emCoolUntil = Date.now() + EM_COOL_MS; }
    } else emStreak = 0;
    cb(err, bars);
  });
};

function fetch(code, opts, cb) {
  opts = opts || {};
  code = String(code || '');
  if (!/^\d{6}$/.test(code)) { cb(new Error('bad-code'), null, ''); return; }
  var lmt = opts.lmt || 140;
  var fqt = (opts.fqt === 0 || opts.fqt === '0') ? '0' : '1';
  var order = opts.order || ['em', 'ths', 'tx'];
  var i = 0;
  (function next() {
    if (i >= order.length) { cb(new Error('all-failed'), null, ''); return; }
    var src = order[i++];
    var done = function (err, bars) {
      if (!err && bars && bars.length) { cb(null, bars, SRC_NAME[src] || src); return; }
      next();
    };
    if (src === 'em') impl.em(code, lmt, fqt, done);
    else if (src === 'tx') impl.tx(code, lmt, fqt, done);
    else impl.ths(code, lmt, done);
  })();
}

global.KlineFB = {
  fetch: fetch,
  hosts: EM_HOSTS,
  _impl: impl,
  _parse: { em: parseEM, tx: parseTX, ths: parseTHS },
  _resetBreaker: function () { emStreak = 0; emCoolUntil = 0; }
};
})(window);
