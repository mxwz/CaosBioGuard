/* Externalized page script (strict script-src CSP compliant). */
const __DS_b9db4a75 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_b9db4a75(k) { return __DS_b9db4a75[k] === undefined ? '' : __DS_b9db4a75[k]; }
(function () {
    const PRESETS = JSON.parse(__J_b9db4a75('p1'));
    const presetMap = {};
    PRESETS.forEach((item) => { presetMap[item.key] = item; });

    const presetSelect = document.getElementById('presetSelect');
    const note = document.getElementById('presetNote');
    if (presetSelect) {
        presetSelect.addEventListener('change', () => {
            const preset = presetMap[presetSelect.value];
            if (!preset) {
                note.textContent = '选择预设会自动填好 Base URL 和候选模型，只需补 API Key。';
                return;
            }
            document.getElementById('add_name').value = preset.name;
            document.getElementById('add_kind').value = preset.kind;
            document.getElementById('add_base_url').value = preset.base_url;
            const models = preset.models || [];
            document.getElementById('add_model').value = models[0] || '';
            document.getElementById('add_models').value = models.join(', ');
            document.getElementById('add_vision').checked = !!preset.vision;
            note.textContent = preset.note || '';
        });
    }

    async function testProvider(payload, output) {
        output.textContent = '测试中…';
        output.className = 'small js-test-result text-muted';
        try {
            const response = await fetch(__J_b9db4a75('p0'), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const data = await response.json();
            if (data.ok) {
                output.textContent = `连接成功 · ${data.latency_ms}ms · ${data.model || ''}`;
                output.className = 'small js-test-result text-success';
            } else {
                output.textContent = `失败：${data.error || '未知错误'}`;
                output.className = 'small js-test-result text-danger';
            }
        } catch (err) {
            output.textContent = `失败：${err.message}`;
            output.className = 'small js-test-result text-danger';
        }
    }

    document.querySelectorAll('.js-test-provider').forEach((button) => {
        button.addEventListener('click', () => {
            const form = button.closest('form');
            const output = form.querySelector('.js-test-result');
            testProvider({
                provider_id: button.dataset.provider,
                kind: form.querySelector('[name=kind]').value,
                base_url: form.querySelector('[name=base_url]').value,
                model: form.querySelector('[name=model]').value,
                api_key: form.querySelector('[name=api_key]').value || '',
            }, output);
        });
    });

    const testAdd = document.getElementById('testAddProvider');
    if (testAdd) {
        testAdd.addEventListener('click', () => {
            testProvider({
                kind: document.getElementById('add_kind').value,
                base_url: document.getElementById('add_base_url').value,
                model: document.getElementById('add_model').value,
                api_key: document.getElementById('add_api_key').value,
            }, document.getElementById('addTestResult'));
        });
    }
})();
