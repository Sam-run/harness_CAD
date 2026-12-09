// 访问统计:腾讯云 RUM(Aegis),统计每日 PV / UV
// 用法:页面 <head> 里加一行 <script src="/static/analytics.js" defer></script>
// 配置:RUM_ID 是腾讯云 RUM 应用的上报 ID(会出现在页面源码里,不是密钥)。留空时不加载 SDK、不发任何请求
// SDK:@tencent/aegis-web-sdk 1.43.60(MIT),副本在 static/vendor/aegis/。官方 CDN 只有会漂移的 latest,
//     所以固定版本放在本站,升级时手动替换
(function () {
  var RUM_ID = 'LlrK1ijxoow4POG70G';

  // 先放一个空函数,下面任何一步提前 return(本地开发、RUM_ID 为空、SDK 加载失败),调用方也能直接调用
  window.trackEvent = function () {};

  if (!RUM_ID) return;

  // 本地开发(127.0.0.1、localhost、局域网、file://)不上报,避免污染线上数据
  var h = location.hostname;
  var local = location.protocol === 'file:' || h === 'localhost' || h === '[::1]' || /\.local$/.test(h) ||
    /^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(h);
  if (local) return;

  // 统计出任何问题都不能影响页面本身:加载失败、初始化抛错一律静默
  try {
    var me = document.currentScript;
    if (!me || !me.src) return;
    var s = document.createElement('script');
    s.async = true;
    // 与本文件同目录的 vendor/aegis/aegis.min.js
    s.src = new URL('vendor/aegis/aegis.min.js', me.src).href;
    s.onload = function () {
      try {
        var aegis = new window.Aegis({
          id: RUM_ID,
          // 页面一次要加载几十个资源文件,逐个测速会让上报量成倍增加,这里显式关掉,防止升级后默认值变化
          reportApiSpeed: false,
          reportAssetSpeed: false,
        });
        // 自定义事件上报:window.trackEvent(事件名, 附带内容)。附带内容进 RUM 的 ext1 字段(最长 1024)
        // SDK 加载完成后才会替换掉开头的空函数,加载完成前的调用不会上报
        window.trackEvent = function (name, ext1) {
          try { aegis.reportEvent({ name: name, ext1: String(ext1 || '') }); } catch (e) { /* 静默 */ }
        };
      } catch (e) { /* 静默 */ }
    };
    document.head.appendChild(s);
  } catch (e) { /* 静默 */ }
})();
