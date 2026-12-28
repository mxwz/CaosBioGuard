/* Externalized page script (strict script-src CSP compliant). */
const __DS_b16d2216 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_b16d2216(k) { return __DS_b16d2216[k] === undefined ? '' : __DS_b16d2216[k]; }
function __escHtml(v) {
    return String(v === null || v === undefined ? '' : v).replace(/[&<>"']/g, function (ch) {
        return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch];
    });
}
const EDIT_FACE_URL = (__DS_b16d2216.editUrl || '/edit_face');
const CLOUD_DEVICES = (function () {
    try {
        const raw = JSON.parse(__DS_b16d2216.cloudDevices || '[]');
        return raw.map(function (r, i) {
            const id = String(r[0] == null ? '' : r[0]);
            const mc = String(r[1] == null ? '' : r[1]);
            return { id: id, sid: id.slice(0, 8), smc: mc.slice(0, 8), idx: (r[2] || (i + 1)) };
        });
    } catch (e) { return []; }
})();
    // Templates data from backend
    const templates = JSON.parse(__J_b16d2216('p0'));
    const enums = JSON.parse(__J_b16d2216('p1'));

    // Init fields
    // Wait for DOM content loaded to ensure elements exist
    document.addEventListener('DOMContentLoaded', function() {
        updateFormFields();
    });

    function onAdminDeviceSelect() {
        // 勾选“全局”时清空所有具体设备
        const adminEl = document.getElementById('device_admin');
        const deviceChecks = document.querySelectorAll('.device-checkbox');
        if (adminEl && adminEl.checked) {
            deviceChecks.forEach(cb => cb.checked = false);
        }
    }

    function onSpecificDeviceSelect() {
        // 勾选任一具体设备时取消“全局”
        const adminEl = document.getElementById('device_admin');
        const deviceChecks = document.querySelectorAll('.device-checkbox');
        let anyChecked = false;
        deviceChecks.forEach(cb => { if (cb.checked) anyChecked = true; });
        if (anyChecked && adminEl) {
            adminEl.checked = false;
        }
    }

    function onEditAdminDeviceSelect() {
        // 编辑弹窗：勾选“全局”时清空所有具体设备
        const adminEl = document.getElementById('edit_device_admin');
        const deviceChecks = document.querySelectorAll('.edit-device-checkbox');
        if (adminEl && adminEl.checked) {
            deviceChecks.forEach(cb => cb.checked = false);
        }
    }

    function onEditSpecificDeviceSelect() {
        // 编辑弹窗：勾选任一具体设备时取消“全局”
        const adminEl = document.getElementById('edit_device_admin');
        const deviceChecks = document.querySelectorAll('.edit-device-checkbox');
        let anyChecked = false;
        deviceChecks.forEach(cb => { if (cb.checked) anyChecked = true; });
        if (anyChecked && adminEl) {
            adminEl.checked = false;
        }
    }

    function updateFormFields() {
        // Determine which templates to show based on checkboxes
        const attendanceEl = document.getElementById('group_attendance');
        const accessEl = document.getElementById('group_access');
        
        // Safety check if elements exist
        if (!attendanceEl || !accessEl) return;
        
        const attendanceChecked = attendanceEl.checked;
        const accessChecked = accessEl.checked;
        
        const container = document.getElementById('dynamic_fields');
        container.innerHTML = '';
        
        let templatesToShow = [];
        // Only show if checkbox is checked.
        if (attendanceChecked) templatesToShow.push('company');
        if (accessChecked) templatesToShow.push('community');
        
        console.log("Templates available:", Object.keys(templates)); // Debug
        console.log("Templates to show:", templatesToShow); // Debug
        
        if (templatesToShow.length === 0) {
             // Optional: Show message or keep empty
             return;
        }

        templatesToShow.forEach(type => {
            if (templates[type]) {
                const header = document.createElement('h6');
                header.className = 'mt-3 mb-2 border-bottom pb-1';
                header.innerText = type === 'company' ? '企业考勤信息' : '社区门禁信息';
                container.appendChild(header);
                
                templates[type].forEach(field => {
                    if (field.name === 'name') return; 
                    
                    const div = document.createElement('div');
                    div.className = 'mb-3';
                    
                    const label = document.createElement('label');
                    label.className = 'form-label';
                    label.innerText = field.label;
                    div.appendChild(label);
                    
                    // Prefix field name with template type to avoid collision (e.g. note)
                    // We need to handle this in backend too.
                    // For simplicity, let's use the field name directly but be aware of overwrites if same name.
                    // "note" is in both. If user fills both, last one wins? 
                    // Better to prefix: "Company_note", "Community_note". 
                    // BUT database metadata is flat. 
                    // Let's prefix in UI name attribute, and merge in backend.
                    const inputName = `${type}_${field.name}`;
                    
                    if (field.type === 'enum' && enums[field.name]) {
                        const select = document.createElement('select');
                        select.className = 'form-select';
                        select.name = inputName;
                        if (field.required) select.required = true;
                        
                        // Add empty option
                        const defaultOpt = document.createElement('option');
                        defaultOpt.value = "";
                        defaultOpt.innerText = "请选择...";
                        select.appendChild(defaultOpt);
                        
                        enums[field.name].forEach(opt => {
                            const option = document.createElement('option');
                            option.value = opt;
                            option.innerText = opt;
                            select.appendChild(option);
                        });
                        div.appendChild(select);
                    } else if (field.type === 'multiselect' && enums[field.name]) {
                        // Multi-select checkboxes
                        const wrapper = document.createElement('div');
                        enums[field.name].forEach(opt => {
                            const checkDiv = document.createElement('div');
                            checkDiv.className = 'form-check form-check-inline';
                            
                            const checkbox = document.createElement('input');
                            checkbox.className = 'form-check-input';
                            checkbox.type = 'checkbox';
                            checkbox.name = inputName; // Same name for all, Flask handles list
                            checkbox.value = opt;
                            checkbox.id = inputName + '_' + opt;
                            
                            const lbl = document.createElement('label');
                            lbl.className = 'form-check-label';
                            lbl.htmlFor = checkbox.id;
                            lbl.innerText = opt;
                            
                            checkDiv.appendChild(checkbox);
                            checkDiv.appendChild(lbl);
                            wrapper.appendChild(checkDiv);
                        });
                        div.appendChild(wrapper);
                    } else if (field.type === 'date') {
                        const input = document.createElement('input');
                        input.type = 'date';
                        input.className = 'form-control';
                        input.name = inputName;
                        if (field.required) input.required = true;
                        div.appendChild(input);
                    } else if (field.type === 'datetime') {
                        const input = document.createElement('input');
                        input.type = 'datetime-local';
                        input.className = 'form-control';
                        input.name = inputName;
                        // Default to now + 1 year if empty? No, leave empty
                        input.step = "1"; // Allow seconds
                        if (field.required) input.required = true;
                        div.appendChild(input);
                    } else {
                        const input = document.createElement('input');
                        input.type = 'text';
                        input.className = 'form-control';
                        input.name = inputName;
                        if (field.required) input.required = true;
                        
                        // Add Validation
                        if (field.name === 'id_card') {
                            input.pattern = "(^\\d{15}$)|(^\\d{18}$)|(^\\d{17}(\\d|X|x)$)";
                            input.title = "请输入正确的身份证号";
                        } else if (field.name === 'phone') {
                            // Simple international phone regex or +86 specific
                            input.pattern = "^\\+86\\d{11}$"; 
                            input.title = "请输入正确的手机号 (例如 +8613800138000)";
                            input.placeholder = "+8613800138000";
                        } else if (field.name === 'email') {
                            input.type = 'email';
                        }
                        
                        div.appendChild(input);
                    }
                    
                    container.appendChild(div);
                });
            }
        });
    }
    
    function openSettings(name, groups, listType, deviceId) {
        document.getElementById('settings_name').value = name;
        document.getElementById('settings_device_id').value = deviceId;
        
        // Reset checkboxes
        document.getElementById('settings_group_attendance').checked = false;
        document.getElementById('settings_group_access').checked = false;
        
        if (groups === 'all') {
            document.getElementById('settings_group_attendance').checked = true;
            document.getElementById('settings_group_access').checked = true;
        } else {
            const groupList = groups.split(',');
            groupList.forEach(g => {
                if (g.trim() === 'attendance') document.getElementById('settings_group_attendance').checked = true;
                if (g.trim() === 'access') document.getElementById('settings_group_access').checked = true;
            });
        }
        
        document.getElementById('settings_list_type').value = listType;
        
        const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('settingsModal'));
        modal.show();
    }

    function viewDetails(metadata, name, groups, device_id, is_admin, current_user) {
        const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('detailsModal'));
        const modalBody = document.querySelector('#detailsModal .modal-body');
        const modalFooter = document.querySelector('#detailsModal .modal-content').appendChild(document.createElement('div'));
        modalFooter.className = "modal-footer";
        
        // Remove existing footer if any
        const existingFooter = document.querySelector('#detailsModal .modal-footer');
        if(existingFooter) existingFooter.remove();
        
        // Check if user has permission to edit this profile
        // Super admin ('admin') can edit anyone
        // Current user can edit themselves
        // Sub-admin cannot edit other Web admins (including themselves from list, they can edit profile from header though)
        let canEdit = true;
        if (current_user !== 'admin') {
            if (device_id === 'admin') {
                canEdit = false;
            }
        }
        
        // Determine tabs based on groups
        let showCompany = false;
        let showCommunity = false;
        
        if (groups === 'all') {
            showCompany = true;
            showCommunity = true;
        } else {
            const groupList = groups.split(',');
            if (groupList.includes('attendance')) showCompany = true;
            if (groupList.includes('access')) showCommunity = true;
        }

        // Build Tabs for Multi-template
        let tabsHtml = `<ul class="nav nav-tabs mb-3" id="detailTabs" role="tablist">`;
        
        if (showCompany) {
            tabsHtml += `
                <li class="nav-item" role="presentation">
                    <button class="nav-link ${showCompany ? 'active' : ''}" id="company-tab" data-bs-toggle="tab" data-bs-target="#company-pane" type="button" role="tab" aria-controls="company-pane" aria-selected="${showCompany}">企业考勤</button>
                </li>`;
        }
        
        if (showCommunity) {
            tabsHtml += `
                <li class="nav-item" role="presentation">
                    <button class="nav-link ${!showCompany && showCommunity ? 'active' : ''}" id="community-tab" data-bs-toggle="tab" data-bs-target="#community-pane" type="button" role="tab" aria-controls="community-pane" aria-selected="${!showCompany && showCommunity}">社区门禁</button>
                </li>`;
        }
            
        tabsHtml += `</ul>
            <form id="editFaceForm" action="${EDIT_FACE_URL}" method="post">
                <input type="hidden" name="name" value="${name}">
                <input type="hidden" name="old_device_id" value="${device_id}">
                
                <div class="mb-3 p-2 border rounded bg-light">
                    <label class="form-label fw-bold">所属设备（可多选）</label>
                    <div class="border rounded p-2" style="max-height: 160px; overflow-y: auto;">
                        <div class="form-check">
                            <input class="form-check-input" type="checkbox" name="device_id" value="admin" id="edit_device_admin" ${device_id === 'admin' ? 'checked' : ''} ${!canEdit ? 'disabled' : ''} data-ca-change="onEditAdminDeviceSelect">
                            <label class="form-check-label" for="edit_device_admin">全局 (所有设备)</label>
                        </div>
                        ${CLOUD_DEVICES.map(function (d) { return `
                        <div class="form-check">
                            <input class="form-check-input edit-device-checkbox" type="checkbox" name="device_id" value="${__escHtml(d.id)}" id="edit_device_${d.idx}" ${device_id === d.id ? 'checked' : ''} ${!canEdit ? 'disabled' : ''} data-ca-change="onEditSpecificDeviceSelect">
                            <label class="form-check-label" for="edit_device_${d.idx}">
                                ${__escHtml(d.sid)}... (${__escHtml(d.smc)})
                            </label>
                        </div>
                        `; }).join('')}
                    </div>
                </div>
                
                <div class="tab-content" id="detailTabContent">
        `;
        
        // Helper to build table for a template type (Editable)
        const buildTable = (type) => {
            type = type.toLowerCase(); // Ensure lowercase for template lookup if keys are capitalized in backend but we use lowercase here? 
            // Wait, in backend config keys are "Company" and "Community". 
            // But we pushed 'company' and 'community' to templatesToShow in add face.
            // Let's check templates object keys. They come from config.ini [Templates] section keys.
            // ConfigParser keys are case-insensitive by default but preserved?
            // Actually ConfigParser converts keys to lowercase by default!
            // So templates['company'] is correct.
            
            let html = `<div class="p-2">`;
            
            // We need to access templates with correct case. 
            // Let's try to match case-insensitively or assume lowercase from config parser.
            let templateFields = templates[type] || templates[type.charAt(0).toUpperCase() + type.slice(1)];
            
            if (templateFields) {
                templateFields.forEach(field => {
                    if (field.name === 'name') return;
                    
                    // Prefix key logic must match backend. Backend uses template_type + "_" + field_name.
                    // If template key is "Company", prefix is "Company_".
                    // If ConfigParser made it "company", prefix is "company_".
                    // Let's rely on the key we found in templates object.
                    // We need to find the key in templates object that matches 'type'.
                    let realTypeKey = Object.keys(templates).find(k => k.toLowerCase() === type.toLowerCase());
                    const prefixedKey = `${realTypeKey}_${field.name}`;
                    
                    // For multiselect, value might be a comma separated string
                    const value = metadata[prefixedKey] || metadata[field.name] || ''; 
                    
                    html += `<div class="mb-2 row">
                        <label class="col-sm-4 col-form-label fw-bold">${field.label}</label>
                        <div class="col-sm-8">`;
                    
                    if (field.type === 'enum' && enums[field.name]) {
                        html += `<select class="form-select form-select-sm" name="${prefixedKey}" ${!canEdit ? 'disabled' : ''}>
                                    <option value="">请选择...</option>`;
                        enums[field.name].forEach(opt => {
                            const selected = value === opt ? 'selected' : '';
                            html += `<option value="${opt}" ${selected}>${opt}</option>`;
                        });
                        html += `</select>`;
                    } else if (field.type === 'multiselect' && enums[field.name]) {
                        html += `<div>`;
                        const currentValues = value.split(',');
                        enums[field.name].forEach(opt => {
                            const checked = currentValues.includes(opt) ? 'checked' : '';
                            // Use same name to get list in backend
                            html += `<div class="form-check form-check-inline">
                                        <input class="form-check-input" type="checkbox" name="${prefixedKey}" value="${opt}" ${checked} ${!canEdit ? 'disabled' : ''}>
                                        <label class="form-check-label">${opt}</label>
                                     </div>`;
                        });
                        html += `</div>`;
                    } else if (field.type === 'date') {
                        html += `<input type="date" class="form-control form-control-sm" name="${prefixedKey}" value="${value}" ${!canEdit ? 'readonly' : ''}>`;
                    } else if (field.type === 'datetime') {
                        html += `<input type="datetime-local" class="form-control form-control-sm" name="${prefixedKey}" value="${value}" step="1" ${!canEdit ? 'readonly' : ''}>`;
                    } else {
                        let inputType = 'text';
                        let pattern = '';
                        let title = '';
                        
                         if (field.name === 'id_card') {
                            pattern = "(^\\d{15}$)|(^\\d{18}$)|(^\\d{17}(\\d|X|x)$)";
                            title = "请输入正确的身份证号";
                        } else if (field.name === 'phone') {
                            pattern = "^\\+86\\d{11}$"; 
                            title = "请输入正确的手机号 (+86...)";
                        } else if (field.name === 'email') {
                            inputType = 'email';
                        }
                        
                        html += `<input type="${inputType}" class="form-control form-control-sm" name="${prefixedKey}" value="${value}" pattern="${pattern}" title="${title}" ${!canEdit ? 'readonly' : ''}>`;
                    }
                    
                    html += `</div></div>`;
                });
            } else {
                html += `<div class="text-center text-muted py-3">无模板信息</div>`;
            }
            html += `</div>`;
            return html;
        };

        if (showCompany) {
            tabsHtml += `<div class="tab-pane fade ${showCompany ? 'show active' : ''}" id="company-pane" role="tabpanel">${buildTable('company')}</div>`;
        }
        if (showCommunity) {
             tabsHtml += `<div class="tab-pane fade ${!showCompany && showCommunity ? 'show active' : ''}" id="community-pane" role="tabpanel">${buildTable('community')}</div>`;
        }
        
        tabsHtml += `</div></form>`;
        
        modalBody.innerHTML = tabsHtml;
        
        // Add footer buttons
        let footerHtml = `
            <div class="modal-footer border-top-0">
                <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">关闭</button>`;
        
        if (canEdit) {
            footerHtml += `<button type="submit" form="editFaceForm" class="btn btn-primary">保存修改</button>`;
        }
        
        footerHtml += `</div>`;
        modalBody.insertAdjacentHTML('beforeend', footerHtml);
        
        modal.show();
    }

    // Init fields
    updateFormFields();
