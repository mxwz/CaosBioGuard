import { icon, pageHead } from '../ui.js';

const AGENT_URL = 'https://udify.app/agent/rb15kkmMCXYaYueN';

export async function render() {
  return `${pageHead('AI 助手', '自然语言查询、诊断与运营问答', `<a class="icon-btn" href="${AGENT_URL}" target="_blank" rel="noopener" aria-label="新窗口打开">${icon('external', 18)}</a>`)}
    <section class="assistant-card">
      <iframe class="assistant-frame" id="assistantFrame" src="${AGENT_URL}" title="CaosBioGuard AI 助手"
        allow="microphone;clipboard-write" referrerpolicy="no-referrer-when-downgrade"></iframe>
    </section>
    <div class="assistant-fallback">
      <p>内嵌页面加载较慢或被浏览器拦截时，可直接在系统浏览器打开。</p>
      <a class="btn primary block" href="${AGENT_URL}" target="_blank" rel="noopener">在新窗口打开 AI 助手</a>
    </div>
    <p class="footnote">AI 助手由 Dify Agent 提供，登录态与 Web 后台一致。</p>`;
}

export function bind(root) {
  const frame = root.querySelector('#assistantFrame');
  if (!frame) return;
  let settled = false;
  const slow = setTimeout(() => {
    if (!settled) frame.classList.add('slow');
  }, 6000);
  frame.addEventListener('load', () => {
    settled = true;
    clearTimeout(slow);
    frame.classList.remove('slow');
  });
}
