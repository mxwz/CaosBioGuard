/* Externalized page script (strict script-src CSP compliant). */
const __DS_527ae5d7 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_527ae5d7(k) { return __DS_527ae5d7[k] === undefined ? '' : __DS_527ae5d7[k]; }
  (function () {
    // 引导只出现一次：本地 localStorage + 服务端 [General] OnboardingSeen 双写，
    // 换浏览器/换访问地址（127.0.0.1 与局域网 IP）都不会重复弹出。
    var KEY = 'caos_onboarding_v1';
    var DISMISS_URL = __J_527ae5d7('p0');
    function markSeen() {
      try { localStorage.setItem(KEY, '1'); } catch (e) {}
      try {
        fetch(DISMISS_URL, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
          keepalive: true
        });
      } catch (e) {}
    }
    window.addEventListener('load', function () {
      if (localStorage.getItem(KEY)) return;
      var el = document.getElementById('caosOnboarding');
      if (!el || typeof bootstrap === 'undefined') return;
      new bootstrap.Modal(el).show();
      el.addEventListener('hidden.bs.modal', markSeen);
      // 「去配置」是跳转链接，不会触发 hidden 事件，必须点击时立刻记标记
      var go = document.getElementById('onboardingGoConfig');
      if (go) go.addEventListener('click', markSeen);
    });
  })();
