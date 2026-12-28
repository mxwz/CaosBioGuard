/* Externalized page script (strict script-src CSP compliant). */
const __DS_8afe15a5 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_8afe15a5(k) { return __DS_8afe15a5[k] === undefined ? '' : __DS_8afe15a5[k]; }
const TEMPLATES = JSON.parse(__J_8afe15a5('p0'));
const CUSTOM = JSON.parse(__J_8afe15a5('p1'));
const FIELD_TYPES = [
    ['text','文本'],['textarea','多行文本'],['number','数字'],['tel','电话'],
    ['email','邮箱'],['url','链接'],['date','日期'],['datetime','日期时间'],
    ['id_card','身份证'],['enum','单选'],['multiselect','多选'],['checkbox','勾选']
];

function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, c =>
        ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function typeOptions(selected) {
    return FIELD_TYPES.map(([value, label]) =>
        `<option value="${value}" ${value === selected ? 'selected' : ''}>${label}</option>`).join('');
}

function fieldRow(field, group, index) {
    const f = field || {name: `field_${index}`, label: '新字段', type: 'text', required: false,
                        options: [], placeholder: '', help: ''};
    const fixed = f.name === 'name';
    return `<tr data-field>
        <td><input class="form-control form-control-sm f-name" value="${esc(f.name)}" ${fixed ? 'readonly' : ''}></td>
        <td><input class="form-control form-control-sm f-label" value="${esc(f.label)}"></td>
        <td><select class="form-select form-select-sm f-type">${typeOptions(f.type)}</select></td>
        <td class="text-center"><input class="form-check-input f-required" type="checkbox" ${f.required ? 'checked' : ''}></td>
        <td><textarea class="form-control form-control-sm f-options" rows="2" placeholder="每行一个选项">${esc((f.options || []).join('\n'))}</textarea></td>
        <td><input class="form-control form-control-sm f-placeholder" value="${esc(f.placeholder || '')}"></td>
        <td><input class="form-control form-control-sm f-help" value="${esc(f.help || '')}"></td>
        <td class="text-end">${fixed ? '' : '<button type="button" class="btn btn-sm btn-link text-danger p-0" data-remove-field>&times;</button>'}</td>
    </tr>`;
}

function ensureCustomForm(group) {
    const form = document.querySelector(`.custom-template-form[data-group="${group}"]`);
    if (!form) return null;
    form.classList.remove('d-none');
    form.querySelector('.empty-custom')?.remove();
    return form;
}

function collectFields(form) {
    const rows = [...form.querySelectorAll('tbody tr[data-field]')];
    return rows.map(row => {
        const options = row.querySelector('.f-options').value
            .split('\n').map(s => s.trim()).filter(Boolean);
        return {
            name: row.querySelector('.f-name').value.trim(),
            label: row.querySelector('.f-label').value.trim(),
            type: row.querySelector('.f-type').value,
            required: row.querySelector('.f-required').checked,
            options: options,
            placeholder: row.querySelector('.f-placeholder').value.trim(),
            help: row.querySelector('.f-help').value.trim(),
        };
    });
}

document.querySelectorAll('[data-create-template]').forEach(btn => {
    btn.addEventListener('click', () => {
        const group = btn.dataset.createTemplate;
        const form = ensureCustomForm(group);
        if (!form) return;
        const tbody = form.querySelector('tbody[data-fields]');
        if (!tbody.querySelector('tr[data-field]')) {
            tbody.innerHTML = fieldRow({name: 'name', label: '姓名', type: 'text', required: true}, group, 0);
        }
        btn.closest('.text-center')?.classList.add('d-none');
    });
});

document.querySelectorAll('[data-add-field]').forEach(btn => {
    btn.addEventListener('click', () => {
        const group = btn.dataset.addField;
        const form = ensureCustomForm(group);
        if (!form) return;
        const tbody = form.querySelector('tbody[data-fields]');
        const index = tbody.querySelectorAll('tr[data-field]').length + 1;
        tbody.insertAdjacentHTML('beforeend', fieldRow(null, group, index));
    });
});

document.addEventListener('click', ev => {
    const remove = ev.target.closest('[data-remove-field]');
    if (remove) {
        const row = remove.closest('tr[data-field]');
        if (row) row.remove();
    }
});

document.querySelectorAll('.custom-template-form').forEach(form => {
    form.addEventListener('submit', ev => {
        const fields = collectFields(form);
        if (!fields.length) {
            ev.preventDefault();
            alert('至少保留姓名字段');
            return;
        }
        const names = fields.map(f => f.name).filter(Boolean);
        if (new Set(names).size !== names.length) {
            ev.preventDefault();
            alert('字段名不能重复');
            return;
        }
        form.querySelector('input[name="fields_json"]').value = JSON.stringify(fields);
    });
});

document.querySelectorAll('[data-delete-template]').forEach(btn => {
    btn.addEventListener('click', () => {
        const group = btn.dataset.deleteTemplate;
        if (!confirm('删除自定义模板后，将回落到默认模板；已填写的历史数据不会被删除。是否继续？')) return;
        document.getElementById('deleteTemplateGroup').value = group;
        document.getElementById('deleteTemplateForm').submit();
    });
});
