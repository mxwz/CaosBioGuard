import { api, state } from '../api.js';
import {
  badge, empty, esc, icon, openSheet, closeSheet, pageHead, toast, confirmSheet
} from '../ui.js';

let cache = { rows: [], specs: [] };
let filter = 'all';
let query = '';

const FALLBACK_SPECS = [
  { name: 'face', label: '人脸' }, { name: 'voiceprint', label: '声纹' },
  { name: 'fingerprint', label: '指纹' }, { name: 'iris', label: '虹膜' },
  { name: 'palmprint', label: '掌纹' }, { name: 'vein', label: '静脉' },
  { name: 'gait', label: '步态' }, { name: 'retina', label: '视网膜' },
  { name: 'signature', label: '签名' },
];

function specMap() {
  return Object.fromEntries((cache.specs || []).map(s => [s.name, s]));
}

function modalityLabel(name) {
  return specMap()[name]?.label || name;
}

function filteredRows() {
  const q = query.trim().toLowerCase();
  return (cache.rows || []).filter(row => {
    if (filter === 'admin' && !row.is_admin) return false;
    if (filter === 'black' && row.list_type !== 'black') return false;
    if (!q) return true;
    const hay = [row.subject, row.groups, ...(row.modality_keys || []), ...(row.devices || [])]
      .join(' ').toLowerCase();
    return hay.includes(q);
  });
}

function listHtml() {
  const rows = filteredRows();
  if (!rows.length) return empty(query ? '没有匹配的人员' : '还没有特征', '点右上角“注册”添加第一条');
  return rows.map(row => {
    const keys = row.modality_keys || [];
    const initial = (row.subject || '?').slice(0, 1).toUpperCase();
    const role = row.is_super ? '超级管理员' : (row.is_admin ? '管理员' : '');
    return `<button class="feature-card" data-feature="${esc(row.subject)}">
      <div class="avatar">${esc(initial)}</div>
      <div class="feature-main">
        <div class="feature-title"><strong>${esc(row.subject)}</strong>
          ${row.list_type === 'black' ? badge('黑名单', 'danger') : ''}
          ${role ? badge(role, row.is_super ? 'accent' : '') : ''}
        </div>
        <div class="feature-meta">${keys.length ? keys.map(k => `<span>${esc(modalityLabel(k))}</span>`).join('') : '<span>暂无模板</span>'}</div>
        <div class="feature-sub">${esc(row.groups === 'all' ? '全部分组' : row.groups)} · ${esc((row.devices || []).join('、') || '—')}</div>
      </div>
      <span class="chev">${icon('chevron', 16)}</span>
    </button>`;
  }).join('');
}

function detailBody(row) {
  const keys = row.modality_keys || [];
  const modalities = row.modalities || [];
  const sections = row.info_sections || [];
  return `<div class="detail-hero">
      <div class="avatar lg">${esc((row.subject || '?').slice(0, 1).toUpperCase())}</div>
      <div><h3>${esc(row.subject)}</h3><p>${esc(row.groups === 'all' ? '全部分组' : row.groups)} · ${row.list_type === 'black' ? '黑名单' : '白名单'}</p></div>
    </div>
    <div class="detail-tags">${keys.length ? keys.map(k => badge(modalityLabel(k), 'accent')).join('') : badge('暂无模板')}
      ${row.is_admin ? badge(row.is_super ? '超级管理员' : '管理员', 'ok') : ''}</div>
    <div class="kv-list">
      <div><span>所属设备</span><strong>${esc((row.devices || []).join('、') || '—')}</strong></div>
      <div><span>底图</span><strong>${row.has_image ? '已上传' : '未上传'}</strong></div>
      <div><span>后台钥匙</span><strong>${esc((row.admin_modalities || []).map(modalityLabel).join('、') || '—')}</strong></div>
    </div>
    <div class="table-wrap"><table class="data-table"><thead><tr><th>模态</th><th>设备</th><th>质量</th></tr></thead>
      <tbody>${modalities.length ? modalities.map(m => `<tr><td>${esc(modalityLabel(m.modality))}</td>
        <td>${esc((m.devices || [m.device_id]).join('、') || '—')}</td>
        <td>${m.quality == null ? '—' : Number(m.quality).toFixed(3)}</td></tr>`).join('') : '<tr><td colspan="3" class="muted">暂无模板</td></tr>'}</tbody></table></div>
    ${sections.length ? sections.map(sec => `<div class="info-section"><div class="info-head"><strong>${esc(sec.label)}</strong>${badge(sec.status || '', sec.status === '已填写' ? 'ok' : 'warn')}</div>
      <div class="kv-list">${(sec.fields || []).map(f => `<div><span>${esc(f.label)}</span><strong>${esc(f.value || '—')}</strong></div>`).join('')}</div></div>`).join('') : ''}
    ${row.subject !== 'admin' ? `<button class="btn danger block-btn" data-delete-feature="${esc(row.subject)}">${icon('x', 16)} 删除该人员全部特征</button>` : ''}`;
}

async function openDetail(subject, ctx) {
  const row = (cache.rows || []).find(r => r.subject === subject);
  if (!row) return;
  openSheet({
    title: '人员详情',
    subtitle: subject,
    body: detailBody(row),
    onMount(root) {
      const del = root.querySelector('[data-delete-feature]');
      if (!del) return;
      del.addEventListener('click', async () => {
        const ok = await confirmSheet('删除特征', `确认删除「${subject}」的全部特征？该操作不可撤销。`, '删除');
        if (!ok) return;
        try {
          await api('/api/features/delete', { method: 'POST', body: { subject } });
          closeSheet();
          toast('已删除');
          await ctx.reload(true);
        } catch (error) {
          toast('删除失败：' + error.message, true);
        }
      });
    }
  });
}

function openEnroll(ctx) {
  const specs = cache.specs || [];
  const devices = Array.from(new Set([...(cache.rows || []).flatMap(r => r.devices || []), 'admin']));
  const options = specs.map(s => `<option value="${esc(s.name)}" ${s.available === false ? 'disabled' : ''}>${esc(s.label || s.name)}${s.available === false ? '（依赖缺失）' : ''}</option>`).join('');
  openSheet({
    title: '注册新特征',
    subtitle: '上传样本，写入当前云端模板库',
    body: `<form id="enrollForm" class="form-stack">
      <label>姓名 / 主体<input name="name" required maxlength="64" placeholder="例如：林知远" autocomplete="off"></label>
      <div class="form-row">
        <label>模态<select name="modality" required>${options}</select></label>
        <label>设备<select name="device">${devices.map(d => `<option value="${esc(d)}">${esc(d === 'admin' ? '云端本机采集（Admin）' : d)}</option>`).join('')}</select></label>
      </div>
      <label>样本文件<input name="file" type="file" required></label>
      <p class="form-hint" id="modalityHint">图片模态上传单张清晰照片；声纹用 WAV；步态用 3–8 秒全身视频。</p>
      <label id="strokeLabel" class="hide">签名轨迹 JSON<textarea name="strokes" rows="3" placeholder='[[{"x":0,"y":0,"t":0}]]'></textarea></label>
      <div class="form-row">
        <label>分组<input name="groups" placeholder="多个用逗号分隔，留空为全部"></label>
        <label>名单<select name="list_type"><option value="white">白名单</option><option value="black">黑名单</option></select></label>
      </div>
      <label class="check-row"><input type="checkbox" name="overwrite" value="1"> 覆盖同名人员的同模态旧模板</label>
      <div class="form-error" id="enrollError"></div>
    </form>`,
    actions: `<button class="btn ghost" data-sheet-close>取消</button><button class="btn primary" id="enrollSubmit">开始注册</button>`,
    onMount(root) {
      const form = root.querySelector('#enrollForm');
      const modality = form.querySelector('[name=modality]');
      const file = form.querySelector('[name=file]');
      const hint = root.querySelector('#modalityHint');
      const strokeLabel = root.querySelector('#strokeLabel');
      const sync = () => {
        const m = modality.value;
        strokeLabel.classList.toggle('hide', m !== 'signature');
        if (m === 'voiceprint') { file.accept = '.wav,audio/wav'; hint.textContent = '声纹：单声道 WAV，建议 16kHz。'; }
        else if (m === 'gait') { file.accept = 'video/*,.mp4,.avi,.mov'; hint.textContent = '步态：3–8 秒、全身入镜视频。'; }
        else if (m === 'signature') { file.accept = 'image/*'; hint.textContent = '签名：上传签名图，或只填轨迹 JSON。'; }
        else { file.accept = 'image/*'; hint.textContent = '上传清晰的单张图片。'; }
      };
      modality.addEventListener('change', sync);
      sync();
      root.querySelector('#enrollSubmit').addEventListener('click', async () => {
        const name = form.querySelector('[name=name]').value.trim();
        const m = modality.value;
        const upload = file.files[0];
        const strokes = form.querySelector('[name=strokes]').value.trim();
        const errorEl = root.querySelector('#enrollError');
        errorEl.textContent = '';
        if (!name) { errorEl.textContent = '请填写姓名'; return; }
        if (!upload && !(m === 'signature' && strokes)) { errorEl.textContent = '请选择样本文件'; return; }
        const fd = new FormData();
        fd.append('name', name);
        fd.append('modalities', JSON.stringify([m]));
        fd.append('device_ids', JSON.stringify([form.querySelector('[name=device]').value]));
        const groups = form.querySelector('[name=groups]').value.split(',').map(s => s.trim()).filter(Boolean);
        fd.append('groups', JSON.stringify(groups));
        fd.append('list_type', form.querySelector('[name=list_type]').value);
        if (form.querySelector('[name=overwrite]').checked) fd.append('overwrite', '1');
        if (upload) fd.append(`file_${m}`, upload);
        if (strokes) fd.append('strokes', strokes);
        const btn = root.querySelector('#enrollSubmit');
        btn.disabled = true;
        btn.textContent = '注册中…';
        try {
          const result = await api('/api/features/enroll', { method: 'POST', body: fd });
          const failed = result.failed || [];
          if (failed.length) {
            errorEl.textContent = failed.map(f => f.reason || '注册失败').join('；');
            toast('部分样本注册失败', true);
          } else {
            closeSheet();
            toast('注册成功');
            await ctx.reload(true);
          }
        } catch (error) {
          errorEl.textContent = error.message;
          toast('注册失败', true);
        } finally {
          btn.disabled = false;
          btn.textContent = '开始注册';
        }
      });
    }
  });
}

export async function render() {
  if (state.session?.role === 'user') {
    return pageHead('我的特征', '个人模板') + empty('员工账号暂不支持管理特征');
  }
  const [rows, specs] = await Promise.all([
    api('/api/features/subjects'),
    api('/api/mobile/modalities').catch(() => []),
  ]);
  cache = { rows: rows || [], specs: (specs && specs.length) ? specs : FALLBACK_SPECS };
  return `${pageHead('特征管理', `${cache.rows.length} 人 · 多模态模板`, `<button class="btn primary compact" data-enroll>${icon('plus', 16)} 注册</button>`)}
    <div class="searchbar">${icon('search', 17)}<input id="featureSearch" placeholder="搜索姓名、分组、设备" value="${esc(query)}" autocomplete="off"><button class="icon-btn tiny" data-clear-search aria-label="清空">${icon('close', 15)}</button></div>
    <div class="filter-row" id="featureFilters">
      <button class="chip ${filter === 'all' ? 'active' : ''}" data-filter="all">全部</button>
      <button class="chip ${filter === 'admin' ? 'active' : ''}" data-filter="admin">管理员</button>
      <button class="chip ${filter === 'black' ? 'active' : ''}" data-filter="black">黑名单</button>
      <span class="filter-count" id="featureCount">${filteredRows().length} 条</span>
    </div>
    <div class="feature-list" id="featureList">${listHtml()}</div>`;
}

export function bind(root, ctx) {
  if (state.session?.role === 'user') return;
  const search = root.querySelector('#featureSearch');
  const list = root.querySelector('#featureList');
  const count = root.querySelector('#featureCount');
  const refreshList = () => {
    if (list) list.innerHTML = listHtml();
    if (count) count.textContent = `${filteredRows().length} 条`;
    root.querySelectorAll('[data-filter]').forEach(b => b.classList.toggle('active', b.dataset.filter === filter));
  };
  if (search) {
    let timer;
    search.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(() => { query = search.value; refreshList(); }, 180);
    });
  }
  root.querySelector('[data-clear-search]')?.addEventListener('click', () => {
    query = '';
    if (search) search.value = '';
    refreshList();
  });
  root.querySelectorAll('[data-filter]').forEach(btn => btn.addEventListener('click', () => {
    filter = btn.dataset.filter;
    refreshList();
  }));
  root.querySelector('[data-enroll]')?.addEventListener('click', () => openEnroll(ctx));
  if (list) {
    list.addEventListener('click', event => {
      const btn = event.target.closest('[data-feature]');
      if (btn) openDetail(btn.dataset.feature, ctx);
    });
  }
  if (ctx?.params?.action === 'enroll') setTimeout(() => openEnroll(ctx), 0);
}
