/* 后台定时器垫片
 * 把页面里延时 >=300ms 的 setTimeout 交给 Web Worker 计时。
 * 目的：浏览器标签页切到后台时，主线程定时器会被钳制（先 1s、5 分钟后 1 分钟一次），
 * 抓数据页的限速节奏链会因此"看起来停了"；Worker 内的定时器不受该钳制，
 * 点过"立即计算/刷新"后即使切走页面，任务也能在后台跑完并渲染结果。
 * 短延时（UI 排版）与字符串回调保持原生行为；Worker 不可用（如 file://）时整体退回原生。
 */
(function () {
  if (typeof Worker === 'undefined' || typeof Blob === 'undefined' || typeof URL === 'undefined'
      || typeof URL.createObjectURL !== 'function') return;
  var MIN_MS = 300;
  var worker;
  try {
    var src = 'onmessage=function(e){var d=e.data;setTimeout(function(){postMessage(d.id)},d.ms);}';
    worker = new Worker(URL.createObjectURL(new Blob([src], { type: 'text/javascript' })));
  } catch (e) { return; }

  var nativeSet = window.setTimeout;
  var nativeClear = window.clearTimeout;
  var pending = Object.create(null);
  var seq = 0;

  worker.onmessage = function (e) {
    var id = e.data;
    var entry = pending[id];
    if (!entry) return;
    delete pending[id];
    entry.fn.apply(window, entry.args);
  };

  window.setTimeout = function (fn, ms) {
    if (typeof fn !== 'function' || typeof ms !== 'number' || ms < MIN_MS) {
      return nativeSet.apply(window, arguments);
    }
    var id = ++seq;
    pending[id] = { fn: fn, args: Array.prototype.slice.call(arguments, 2) };
    worker.postMessage({ id: id, ms: ms });
    return 'wt' + id;
  };

  window.clearTimeout = function (h) {
    if (typeof h === 'string' && h.slice(0, 2) === 'wt') {
      delete pending[+h.slice(2)];
      return;
    }
    return nativeClear.apply(window, arguments);
  };
})();
