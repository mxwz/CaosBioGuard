/* 指纹采集器（拔插式）管理面板：常规设置页（本机）与设备详情页（云端 → 边缘）。
 * 安全约定：所有动态文本一律用 textContent，不用 innerHTML 拼接设备名/驱动名/参数值；
 * 事件全部经 csp_actions.js 的 data-ca-click="fingerprintAction" 分发（无 inline handler）。
 */
(function () {
    'use strict';

    var STATES = {};

    function h(tag, attrs, children) {
        var el = document.createElement(tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (k) {
                var v = attrs[k];
                if (v === null || v === undefined || v === false) return;
                if (k === 'text') { el.textContent = String(v); return; }
                if (k === 'className') { el.className = String(v); return; }
                if (k === 'dataset') {
                    Object.keys(v).forEach(function (dk) { el.dataset[dk] = String(v[dk]); });
                    return;
                }
                if (k.indexOf('on') === 0) return; // 绝不写 inline 事件
                el.setAttribute(k, v === true ? '' : String(v));
            });
        }
        (children || []).forEach(function (ch) {
            if (ch === null || ch === undefined) return;
            if (typeof ch === 'string' || typeof ch === 'number') {
                el.appendChild(document.createTextNode(String(ch)));
            } else {
                el.appendChild(ch);
            }
        });
        return el;
    }

    function stateOf(panel) {
        var id = panel.id;
        if (!STATES[id] || STATES[id].deviceId !== (panel.dataset.fpDeviceId || '')) {
            STATES[id] = {snap: null, deviceId: panel.dataset.fpDeviceId || '',
                          editId: '', message: '', error: false, loading: false, loaded: false};
        }
        return STATES[id];
    }

    function apiBase(panel) {
        if (panel.dataset.fpScope === 'device') {
            return '/api/device_fingerprint_collectors/' + encodeURIComponent(panel.dataset.fpDeviceId || '');
        }
        return '/api/local_fingerprint_collectors';
    }

    function driverById(snap, id) {
        var list = (snap && snap.drivers) || [];
        for (var i = 0; i < list.length; i++) {
            if (list[i].driver_id === id) return list[i];
        }
        return null;
    }

    function collectorById(snap, id) {
        var list = (snap && snap.registered) || [];
        for (var i = 0; i < list.length; i++) {
            if (list[i].id === id) return list[i];
        }
        return null;
    }

    function buildSkeleton(panel) {
        if (panel.dataset.fpReady === '1') return;
        panel.dataset.fpReady = '1';
        panel.innerHTML = '';
        var root = h('div', {className: 'fp-root'});
        root.appendChild(h('div', {className: 'd-flex flex-wrap align-items-center gap-2 mb-2'}, [
            h('button', {
                type: 'button', className: 'btn btn-sm btn-outline-primary',
                'data-ca-click': 'fingerprintAction', 'data-fp-act': 'refresh',
                'data-fp-panel': panel.id
            }, ['重新检测']),
            h('span', {className: 'small text-muted fp-hint',
                       text: '像摄像头一样：探测 → 注册 → 选用 → 按驱动设置参数；拔掉再插回同一台会自动恢复在线。'})
        ]));
        root.appendChild(h('div', {className: 'fp-status small mb-2'}));
        root.appendChild(h('div', {className: 'fp-active mb-3'}));
        root.appendChild(h('div', {className: 'fp-devices mb-3'}));
        root.appendChild(h('div', {className: 'fp-registered mb-3'}));
        root.appendChild(h('div', {className: 'fp-edit mb-2'}));
        panel.appendChild(root);
    }

    function setStatus(panel, st, text, isError) {
        st.message = text || '';
        st.error = !!isError;
        var box = panel.querySelector('.fp-status');
        if (box) {
            box.textContent = st.message;
            box.className = 'fp-status small mb-2 ' + (st.error ? 'text-danger' : 'text-success');
        }
    }

    function badge(text, cls) {
        return h('span', {className: 'badge ' + (cls || 'text-bg-secondary') + ' me-1', text: text});
    }

    function button(text, cls, attrs) {
        var a = attrs || {};
        a.type = 'button';
        a.className = 'btn btn-sm ' + (cls || 'btn-outline-primary');
        a['data-ca-click'] = 'fingerprintAction';
        return h('button', a, [text]);
    }

    function renderActive(panel, st) {
        var box = panel.querySelector('.fp-active');
        if (!box) return;
        box.innerHTML = '';
        var snap = st.snap || {};
        var act = snap.active || {};
        if (act.ok) {
            var src = act.source === 'selected' ? '已选用'
                    : (act.source === 'registered_auto' ? '已注册采集器（自动）' : '自动识别（未注册）');
            var dev = act.device || {};
            box.appendChild(h('div', {className: 'alert alert-success py-2 mb-0 small'}, [
                h('strong', {text: '当前生效：' + (act.name || '指纹采集器') + ' '}),
                badge(src, 'text-bg-success'),
                h('div', {className: 'text-muted', text: (dev.detail || '')})
            ]));
        } else {
            box.appendChild(h('div', {className: 'alert alert-warning py-2 mb-0 small'}, [
                h('strong', {text: '当前无可用采集器：'}),
                h('span', {text: act.reason || '未探测到设备'})
            ]));
        }
    }

    function renderDevices(panel, st) {
        var box = panel.querySelector('.fp-devices');
        if (!box) return;
        box.innerHTML = '';
        var snap = st.snap || {};
        var devices = snap.devices || [];
        box.appendChild(h('h6', {className: 'mb-2', text: '探测到的采集器（' + devices.length + '）'}));
        if (!devices.length) {
            box.appendChild(h('div', {className: 'small text-muted border rounded p-2 mb-2',
                text: '未探测到指纹采集器。请确认 USB 已插紧并已安装驱动/udev 权限规则；多台采集器会逐台列出。'}));
            return;
        }
        devices.forEach(function (d) {
            var row = h('div', {className: 'border rounded p-2 mb-2 d-flex flex-wrap align-items-start gap-2'});
            var info = h('div', {className: 'flex-grow-1'});
            info.appendChild(h('div', {className: 'fw-bold', text: d.name || d.key}));
            info.appendChild(h('div', {className: 'small text-muted', text: d.detail || ''}));
            var tags = h('div', {className: 'mt-1'});
            tags.appendChild(badge(d.online ? '在线' : '离线', d.online ? 'text-bg-success' : 'text-bg-secondary'));
            tags.appendChild(badge(d.vendor || d.driver_id, 'text-bg-light text-dark'));
            if (d.registered_id) tags.appendChild(badge('已注册', 'text-bg-info'));
            if (d.active) tags.appendChild(badge('使用中', 'text-bg-primary'));
            if (d.serial) tags.appendChild(badge('SN ' + d.serial, 'text-bg-light text-dark'));
            info.appendChild(tags);
            row.appendChild(info);

            var actions = h('div', {className: 'd-flex flex-wrap gap-1'});
            if (!d.registered_id) {
                var regBtn = button('注册', 'btn-outline-primary', {
                    'data-fp-act': 'register', 'data-fp-panel': panel.id,
                    'data-fp-driver': d.driver_id, 'data-fp-key': d.key, 'data-fp-select': '0'
                });
                var regUseBtn = button('注册并选用', 'btn-primary', {
                    'data-fp-act': 'register', 'data-fp-panel': panel.id,
                    'data-fp-driver': d.driver_id, 'data-fp-key': d.key, 'data-fp-select': '1'
                });
                if (!d.online) { regBtn.disabled = true; regUseBtn.disabled = true; }
                actions.appendChild(regBtn);
                actions.appendChild(regUseBtn);
            } else {
                actions.appendChild(button('查看/改参数', 'btn-outline-secondary', {
                    'data-fp-act': 'edit', 'data-fp-panel': panel.id,
                    'data-fp-id': d.registered_id
                }));
            }
            row.appendChild(actions);
            box.appendChild(row);
        });
    }

    function renderRegistered(panel, st) {
        var box = panel.querySelector('.fp-registered');
        if (!box) return;
        box.innerHTML = '';
        var snap = st.snap || {};
        var list = snap.registered || [];
        box.appendChild(h('h6', {className: 'mb-2', text: '已注册的采集器（' + list.length + '/' + (snap.max_collectors || 16) + '）'}));
        if (!list.length) {
            box.appendChild(h('div', {className: 'small text-muted border rounded p-2 mb-2',
                text: '还没有注册采集器。未注册时自动模式仍会使用第一台在线设备；注册后可命名、选用固定设备并保存参数。'}));
            return;
        }
        list.forEach(function (c) {
            var row = h('div', {className: 'border rounded p-2 mb-2 d-flex flex-wrap align-items-start gap-2'});
            var info = h('div', {className: 'flex-grow-1'});
            info.appendChild(h('div', {className: 'fw-bold', text: c.name}));
            info.appendChild(h('div', {className: 'small text-muted',
                text: (c.driver_name || c.driver_id) + ' · ' + (c.device_key || '')}));
            if (c.detail) info.appendChild(h('div', {className: 'small text-muted', text: c.detail}));
            var tags = h('div', {className: 'mt-1'});
            tags.appendChild(badge(c.online ? '在线' : '离线', c.online ? 'text-bg-success' : 'text-bg-secondary'));
            if (c.active) tags.appendChild(badge('当前生效', 'text-bg-primary'));
            if (snap.selected === c.id) tags.appendChild(badge('已选用', 'text-bg-info'));
            if (!c.driver_ready) tags.appendChild(badge('驱动库未就绪', 'text-bg-warning'));
            info.appendChild(tags);
            row.appendChild(info);

            var actions = h('div', {className: 'd-flex flex-wrap gap-1'});
            if (snap.selected !== c.id) {
                actions.appendChild(button('选用', 'btn-outline-primary', {
                    'data-fp-act': 'select', 'data-fp-panel': panel.id, 'data-fp-id': c.id
                }));
            } else {
                actions.appendChild(button('取消选用', 'btn-outline-secondary', {
                    'data-fp-act': 'select', 'data-fp-panel': panel.id, 'data-fp-id': ''
                }));
            }
            actions.appendChild(button('编辑参数', 'btn-outline-secondary', {
                'data-fp-act': 'edit', 'data-fp-panel': panel.id, 'data-fp-id': c.id
            }));
            actions.appendChild(button('删除', 'btn-outline-danger', {
                'data-fp-act': 'remove', 'data-fp-panel': panel.id, 'data-fp-id': c.id
            }));
            row.appendChild(actions);
            box.appendChild(row);
        });
    }

    function renderEdit(panel, st) {
        var box = panel.querySelector('.fp-edit');
        if (!box) return;
        box.innerHTML = '';
        var snap = st.snap || {};
        if (!st.editId) return;
        var c = collectorById(snap, st.editId);
        if (!c) { st.editId = ''; return; }
        var drv = driverById(snap, c.driver_id);
        var card = h('div', {className: 'card'});
        var body = h('div', {className: 'card-body'});
        body.appendChild(h('h6', {className: 'card-title mb-1', text: '编辑采集器：' + c.name}));
        body.appendChild(h('div', {className: 'small text-muted mb-2',
            text: (drv ? drv.display_name : c.driver_id) + ' · ' + (c.device_key || '')}));

        var nameRow = h('div', {className: 'mb-2'});
        nameRow.appendChild(h('label', {className: 'form-label small fw-bold mb-1', for: 'fpName_' + panel.id, text: '显示名称'}));
        var nameInput = h('input', {type: 'text', className: 'form-control form-control-sm',
            id: 'fpName_' + panel.id, maxlength: '40', 'data-fp-name': '1'});
        nameInput.value = c.name || '';
        nameRow.appendChild(nameInput);
        body.appendChild(nameRow);

        if (!drv) {
            body.appendChild(h('div', {className: 'alert alert-warning py-2 small',
                text: '该采集器的驱动未安装，只能改名或删除。'}));
        } else {
            var params = c.params || {};
            (drv.params || []).forEach(function (p) {
                var field = h('div', {className: 'mb-2'});
                var inputId = 'fp_' + panel.id + '_' + p.name;
                field.appendChild(h('label', {className: 'form-label small fw-bold mb-1', for: inputId, text: p.label || p.name}));
                if (p.kind === 'select') {
                    var sel = h('select', {className: 'form-select form-select-sm', id: inputId, 'data-fp-param': p.name});
                    (p.options || []).forEach(function (opt) {
                        var o = h('option', {value: String(opt.value), text: opt.label || String(opt.value)});
                        if (String(params[p.name]) === String(opt.value)) o.selected = true;
                        sel.appendChild(o);
                    });
                    field.appendChild(sel);
                } else if (p.kind === 'bool') {
                    var cb = h('input', {type: 'checkbox', className: 'form-check-input ms-2', id: inputId, 'data-fp-param': p.name});
                    cb.checked = !!params[p.name];
                    field.appendChild(cb);
                } else {
                    var inp = h('input', {type: 'number', className: 'form-control form-control-sm', id: inputId,
                        'data-fp-param': p.name});
                    if (p.min !== null && p.min !== undefined) inp.setAttribute('min', String(p.min));
                    if (p.max !== null && p.max !== undefined) inp.setAttribute('max', String(p.max));
                    inp.value = (params[p.name] !== undefined && params[p.name] !== null) ? params[p.name] : p.default;
                    field.appendChild(inp);
                }
                if (p.help) field.appendChild(h('div', {className: 'form-text', text: p.help}));
                body.appendChild(field);
            });
        }
        var bar = h('div', {className: 'd-flex gap-2 mt-2'}, [
            button('保存参数', 'btn-primary', {
                'data-fp-act': 'save-edit', 'data-fp-panel': panel.id, 'data-fp-id': c.id
            }),
            button('收起', 'btn-outline-secondary', {
                'data-fp-act': 'cancel-edit', 'data-fp-panel': panel.id
            })
        ]);
        body.appendChild(bar);
        card.appendChild(body);
        box.appendChild(card);
    }

    function render(panel) {
        var st = stateOf(panel);
        buildSkeleton(panel);
        renderActive(panel, st);
        renderDevices(panel, st);
        renderRegistered(panel, st);
        renderEdit(panel, st);
        var hint = panel.querySelector('.fp-hint');
        if (hint && st.loading) hint.textContent = '正在检测采集器…';
        else if (hint && st.snap) hint.textContent = '像摄像头一样：探测 → 注册 → 选用 → 按驱动设置参数；拔掉再插回同一台会自动恢复在线。';
    }

    function applySnapshot(panel, data) {
        var st = stateOf(panel);
        st.snap = {
            drivers: data.drivers || [],
            devices: data.devices || [],
            registered: data.registered || [],
            selected: data.selected || '',
            active: data.active || {},
            max_collectors: data.max_collectors || 16
        };
        if (st.editId && !collectorById(st.snap, st.editId)) st.editId = '';
        st.loaded = true;
        render(panel);
    }

    function loadPanel(panel, refresh) {
        var st = stateOf(panel);
        st.loading = true;
        var seq = (parseInt(panel.dataset.fpSeq || '0', 10) || 0) + 1;
        panel.dataset.fpSeq = String(seq);
        setStatus(panel, st, refresh ? '正在重新检测采集器…' : '正在读取采集器…', false);
        buildSkeleton(panel);
        fetch(apiBase(panel) + (refresh ? '?refresh=1' : ''), {credentials: 'same-origin'})
            .then(function (resp) {
                return resp.json().catch(function () { return {ok: false, message: 'HTTP ' + resp.status}; });
            })
            .then(function (data) {
                if (panel.dataset.fpSeq !== String(seq)) return;
                st.loading = false;
                if (!data || !data.ok) {
                    st.error = true;
                    setStatus(panel, st, '读取失败：' + ((data && data.message) || '未知错误'), true);
                    render(panel);
                    return;
                }
                if (data.message) setStatus(panel, st, data.message, false);
                applySnapshot(panel, data);
            })
            .catch(function (err) {
                if (panel.dataset.fpSeq !== String(seq)) return;
                st.loading = false;
                st.error = true;
                setStatus(panel, st, '边缘指纹采集器服务不可达：' + err, true);
                render(panel);
            });
    }

    function postAction(panel, action, payload, okText) {
        var st = stateOf(panel);
        setStatus(panel, st, '正在提交…', false);
        return fetch(apiBase(panel) + '/' + action, {
            method: 'POST', credentials: 'same-origin',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload || {})
        }).then(function (resp) {
            return resp.json().catch(function () { return {ok: false, message: 'HTTP ' + resp.status}; });
        }).then(function (data) {
            if (!data || !data.ok) {
                setStatus(panel, st, '操作失败：' + ((data && data.message) || '未知错误'), true);
                return data;
            }
            if (data.message) setStatus(panel, st, data.message, false);
            else if (okText) setStatus(panel, st, okText, false);
            applySnapshot(panel, data);
            return data;
        }).catch(function (err) {
            setStatus(panel, st, '操作失败：' + err, true);
            return null;
        });
    }

    function collectParams(panel, collectorId) {
        var st = stateOf(panel);
        var c = collectorById(st.snap, collectorId);
        var drv = c ? driverById(st.snap, c.driver_id) : null;
        var params = {};
        var types = {};
        if (drv) (drv.params || []).forEach(function (p) { types[p.name] = p.kind; });
        panel.querySelectorAll('.fp-edit [data-fp-param]').forEach(function (el) {
            var name = el.dataset.fpParam;
            var kind = types[name];
            if (kind === 'bool') params[name] = !!el.checked;
            else if (kind === 'int') params[name] = (el.value === '' ? null : parseInt(el.value, 10));
            else params[name] = el.value;
        });
        var nameEl = panel.querySelector('.fp-edit [data-fp-name]');
        return {name: nameEl ? nameEl.value : '', params: params};
    }

    window.caosFingerprintAction = function (el) {
        if (!el || !el.dataset) return;
        var panel = document.getElementById(el.dataset.fpPanel);
        if (!panel) return;
        var st = stateOf(panel);
        var act = el.dataset.fpAct;
        if (act === 'refresh') {
            loadPanel(panel, true);
        } else if (act === 'register') {
            var select = el.dataset.fpSelect === '1';
            postAction(panel, 'register', {
                driver_id: el.dataset.fpDriver,
                device_key: el.dataset.fpKey,
                select: select
            }, select ? '已注册并选用' : '已注册采集器');
        } else if (act === 'select') {
            postAction(panel, 'select', {collector_id: el.dataset.fpId || ''},
                el.dataset.fpId ? '已选用' : '已取消选用');
        } else if (act === 'remove') {
            var c = collectorById(st.snap, el.dataset.fpId);
            if (!window.confirm('确认删除采集器“' + ((c && c.name) || '') + '”？删除后重新插入将回到自动识别。')) return;
            if (st.editId === el.dataset.fpId) st.editId = '';
            postAction(panel, 'remove', {collector_id: el.dataset.fpId}, '已删除');
        } else if (act === 'edit') {
            st.editId = el.dataset.fpId || '';
            render(panel);
        } else if (act === 'cancel-edit') {
            st.editId = '';
            render(panel);
        } else if (act === 'save-edit') {
            var id = el.dataset.fpId;
            var payload = collectParams(panel, id);
            payload.collector_id = id;
            postAction(panel, 'update', payload, '参数已保存').then(function (data) {
                if (data && data.ok) {
                    st.editId = '';
                    render(panel);
                }
            });
        }
    };

    window.caosFingerprintChange = function () { /* 参数编辑无需即时保存，统一走「保存参数」 */ };

    function initLocalPanels() {
        document.querySelectorAll('[data-fp-scope="local"]').forEach(function (panel) {
            if (!panel.id) panel.id = 'fpLocalPanel';
            if (panel.dataset.fpInited === '1') return;
            panel.dataset.fpInited = '1';
            buildSkeleton(panel);
            render(panel);
            loadPanel(panel, false);
        });
    }

    window.caosFpInitDevice = function (deviceId) {
        var panel = document.getElementById('fpDevicePanel');
        if (!panel) return;
        panel.dataset.fpScope = 'device';
        panel.dataset.fpDeviceId = deviceId || '';
        panel.dataset.fpReady = '';
        panel.dataset.fpSeq = '0';
        delete STATES[panel.id];
        buildSkeleton(panel);
        render(panel);
        loadPanel(panel, false);
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initLocalPanels);
    } else {
        initLocalPanels();
    }
})();
