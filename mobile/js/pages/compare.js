import { api, rawApi } from '../api.js';
import { badge, esc, icon, pageHead, toast } from '../ui.js';

let mode = 'verify';
let objectUrl = '';
let specs = [];

function resultHtml(kind, data) {
  if (kind === 'verify') {
    const sim = Number(data.similarity || 0);
    return `<div class="compare-result ${data.is_match ? 'match' : 'miss'}">
      <div class="compare-score">${(sim * 100).toFixed(1)}<small>%</small></div>
      ${badge(data.is_match ? '同一人' : '非同一人', data.is_match ? 'ok' : 'danger')}
      <p>阈值 ${(Number(data.threshold || 0.6) * 100).toFixed(0)}% · 余弦相似度</p>
    </div>`;
  }
  if (kind === 'search') {
    const sim = Number(data.similarity || 0);
    return `<div class="compare-result match">
      <div class="compare-score">${(sim * 100).toFixed(1)}<small>%</small></div>
      ${badge('最相似', 'ok')}
      <h3>${esc(data.name || '未命名')}</h3>
      <p>${esc(data.device_id || '')} · ${esc(data.groups || 'all')} · ${esc(data.list_type || 'white')}</p>
      <div class="compare-photo" id="comparePhoto">${data.image_url ? '<span class="muted">加载底图…</span>' : ''}</div>
    </div>`;
  }
  const score = Number(data.score || 0);
  return `<div class="compare-result ${data.passed ? 'match' : 'miss'}">
    <div class="compare-score">${(score * 100).toFixed(1)}<small>%</small></div>
    ${badge(data.passed ? '命中模板' : '未命中', data.passed ? 'ok' : 'danger')}
    <h3>${esc(data.subject || '未匹配到主体')}</h3>
    <p>阈值 ${data.threshold ?? '—'} · 模态 ${esc(data.modality || currentSpec()?.label || '')}</p>
  </div>`;
}

function currentSpec() {
  const select = document.querySelector('#compareModality');
  return specs.find(item => item.name === select?.value);
}

function formHtml() {
  if (mode === 'verify') {
    return `<form id="compareForm" class="form-stack compare-form">
      <div class="form-row">
        <label>图片 A<input name="image1" type="file" accept="image/*" capture="environment" required></label>
        <label>图片 B<input name="image2" type="file" accept="image/*" capture="environment" required></label>
      </div>
      <p class="form-hint">两张人脸照片做 1:1 比对；建议正脸、光线均匀。</p>
      <button class="btn primary block" id="compareSubmit" type="submit">开始比对</button>
      <div id="compareResult"></div>
    </form>`;
  }
  if (mode === 'search') {
    return `<form id="compareForm" class="form-stack compare-form">
      <label>检索图片<input name="image" type="file" accept="image/*" capture="environment" required></label>
      <p class="form-hint">在已注册人脸库中做 1:N 检索，返回最相似人员。</p>
      <button class="btn primary block" id="compareSubmit" type="submit">开始检索</button>
      <div id="compareResult"></div>
    </form>`;
  }
  const options = specs.filter(item => item.name !== 'face').map(item =>
    `<option value="${esc(item.name)}" ${item.available ? '' : 'disabled'}>${esc(item.label || item.name)}${item.available ? '' : '（引擎不可用）'}</option>`).join('');
  const selected = specs.find(item => item.name !== 'face' && item.available) || {};
  const accept = selected.name === 'voiceprint' ? 'audio/wav,audio/x-wav'
    : selected.name === 'gait' ? 'video/mp4,video/*' : 'image/*';
  return `<form id="compareForm" class="form-stack compare-form">
    <label>模态<select name="modality" id="compareModality">${options || '<option value="">没有可用模态</option>'}</select></label>
    <label>探针样本<input name="file" type="file" accept="${esc(accept)}" required></label>
    <label>判定阈值（可选）<input name="threshold" type="number" min="0" max="1" step="0.01" placeholder="默认按引擎推荐"></label>
    <p class="form-hint">在已注册的多模态模板中做 1:N 检索；阈值留空使用引擎推荐值。</p>
    <button class="btn primary block" id="compareSubmit" type="submit">开始检索</button>
    <div id="compareResult"></div>
  </form>`;
}

export async function render() {
  try {
    specs = await api('/api/biometrics/modalities') || [];
  } catch (_) {
    specs = [];
  }
  return `${pageHead('特征比对', '人脸 1:1 / 1:N 与多模态检索')}
    <div class="segment" id="compareTabs">
      <button class="segment-btn ${mode === 'verify' ? 'active' : ''}" data-compare-mode="verify">1:1 比对</button>
      <button class="segment-btn ${mode === 'search' ? 'active' : ''}" data-compare-mode="search">1:N 人脸</button>
      <button class="segment-btn ${mode === 'modality' ? 'active' : ''}" data-compare-mode="modality">多模态</button>
    </div>
    <section class="card compare-card" id="compareFormWrap">${formHtml()}</section>
    <p class="footnote">人脸使用专用比对接口；掌纹、声纹、步态等模态走统一生物特征检索。</p>`;
}

export function bind(root) {
  const wrap = root.querySelector('#compareFormWrap');
  const bindForm = () => {
    const form = root.querySelector('#compareForm');
    if (!form) return;
    form.querySelector('[name=modality]')?.addEventListener('change', event => {
      const spec = specs.find(item => item.name === event.target.value) || {};
      const file = form.querySelector('[name=file]');
      if (file) file.accept = spec.name === 'voiceprint' ? 'audio/wav,audio/x-wav'
        : spec.name === 'gait' ? 'video/mp4,video/*' : 'image/*';
    });
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const button = root.querySelector('#compareSubmit');
      const result = root.querySelector('#compareResult');
      const data = new FormData();
      if (mode === 'verify') {
        const a = form.querySelector('[name=image1]').files[0];
        const b = form.querySelector('[name=image2]').files[0];
        if (!a || !b) return toast('请选择两张图片', true);
        data.append('image1', a);
        data.append('image2', b);
      } else if (mode === 'search') {
        const image = form.querySelector('[name=image]').files[0];
        if (!image) return toast('请选择图片', true);
        data.append('image', image);
      } else {
        const select = form.querySelector('[name=modality]');
        const file = form.querySelector('[name=file]').files[0];
        if (!select?.value) return toast('没有可用的比对模态', true);
        if (!file) return toast('请选择探针样本', true);
        data.append('modality', select.value);
        data.append('file', file);
        const threshold = form.querySelector('[name=threshold]').value;
        if (threshold) data.append('threshold', threshold);
      }
      button.disabled = true;
      button.textContent = '处理中…';
      try {
        let out;
        if (mode === 'verify') out = await api('/api/face_compare', { method: 'POST', body: data });
        else if (mode === 'search') out = await api('/api/face_search', { method: 'POST', body: data });
        else out = await api('/api/biometrics/verify', { method: 'POST', body: data });
        result.innerHTML = resultHtml(mode, out || {});
        if (mode === 'search' && out?.image_url) {
          if (objectUrl) URL.revokeObjectURL(objectUrl);
          try {
            const res = await rawApi(out.image_url);
            objectUrl = URL.createObjectURL(await res.blob());
            const holder = root.querySelector('#comparePhoto');
            if (holder) holder.innerHTML = `<img src="${objectUrl}" alt="${esc(out.name || '')}">`;
          } catch (_) {
            const holder = root.querySelector('#comparePhoto');
            if (holder) holder.innerHTML = '<span class="muted">底图加载失败</span>';
          }
        }
      } catch (error) {
        result.innerHTML = `<div class="form-error">${esc(error.message)}</div>`;
        toast(error.message, true);
      } finally {
        button.disabled = false;
        button.textContent = mode === 'verify' ? '开始比对' : '开始检索';
      }
    });
  };

  root.querySelectorAll('[data-compare-mode]').forEach(btn => btn.addEventListener('click', () => {
    mode = btn.dataset.compareMode;
    if (objectUrl) { URL.revokeObjectURL(objectUrl); objectUrl = ''; }
    root.querySelectorAll('[data-compare-mode]').forEach(b => b.classList.toggle('active', b === btn));
    wrap.innerHTML = formHtml();
    bindForm();
  }));
  bindForm();
}