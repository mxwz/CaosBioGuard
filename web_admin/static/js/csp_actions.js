/* Global CSP-safe event dispatcher (script-src "self": no inline handlers, no eval). */
(function () {
    'use strict';

    const ACTIONS = {
        'applyCamera': function (el, ev) { applyCamera(); },
        'applyLocalCameraResolution': function (el, ev) { applyLocalCameraResolution(); },
        'click_image1': function (el, ev) { const t = document.getElementById(el.dataset.caTarget); if (t) t.click(); },
        'click_image2': function (el, ev) { const t = document.getElementById(el.dataset.caTarget); if (t) t.click(); },
        'click_newProvider': function (el, ev) { const t = document.getElementById(el.dataset.caTarget); if (t) t.click(); },
        'click_newSearch': function (el, ev) { const t = document.getElementById(el.dataset.caTarget); if (t) t.click(); },
        'click_newService': function (el, ev) { const t = document.getElementById(el.dataset.caTarget); if (t) t.click(); },
        'click_searchImage': function (el, ev) { const t = document.getElementById(el.dataset.caTarget); if (t) t.click(); },
        'compareFaces': function (el, ev) { compareFaces(); },
        'confirmClear': function (el, ev) { return confirmClear() },
        'confirmMsg': function (el, ev) { return confirm(el.dataset.p0) },
        'fingerprintAction': function (el, ev) { if (window.caosFingerprintAction) window.caosFingerprintAction(el, ev); },
        'fingerprintChange': function (el, ev) { if (window.caosFingerprintChange) window.caosFingerprintChange(el, ev); },
        'detectCamerasFalse': function (el, ev) { detectCameras(false); },
        'detectCamerasTrue': function (el, ev) { detectCameras(true); },
        'loadConflicts': function (el, ev) { loadConflicts(); },
        'loadLocalCameraTrue': function (el, ev) { loadLocalCamera(true); },
        'manualSync': function (el, ev) { manualSync(); },
        'navSetRailOpen': function (el, ev) { if (window.CaosNav) { window.CaosNav.setRail(false); } else { document.body.classList.remove('rail-collapsed'); } },
        'onAdminDeviceSelect': function (el, ev) { onAdminDeviceSelect(); },
        'onCameraPick': function (el, ev) { onCameraPick(); },
        'onEditAdminDeviceSelect': function (el, ev) { onEditAdminDeviceSelect(); },
        'onEditSpecificDeviceSelect': function (el, ev) { onEditSpecificDeviceSelect(); },
        'onSpecificDeviceSelect': function (el, ev) { onSpecificDeviceSelect(); },
        'openSettingsDevice': function (el, ev) { openSettings(el.dataset.p0); },
        'openSettingsUser': function (el, ev) { openSettings(el.dataset.p0, el.dataset.p1, el.dataset.p2, el.dataset.p3); },
        'previewImage1': function (el, ev) { previewImage(el, 'preview1', 'placeholder1'); },
        'previewImage2': function (el, ev) { previewImage(el, 'preview2', 'placeholder2'); },
        'previewImageSearch': function (el, ev) { previewImage(el, 'searchPreview', 'searchPlaceholder'); },
        'reloadPage': function (el, ev) { location.reload(); },
        'resetForm': function (el, ev) { resetForm(); },
        'resetSearch': function (el, ev) { resetSearch(); },
        'resolveKeepLocal': function (el, ev) { resolveConflict(Number(el.dataset.p0), 'keep_local'); },
        'resolveUseRemote': function (el, ev) { resolveConflict(Number(el.dataset.p0), 'use_remote'); },
        'saveDeviceHardware': function (el, ev) { saveDeviceHardware(); },
        'saveSettings': function (el, ev) { saveSettings(); },
        'searchFace': function (el, ev) { searchFace(); },
        'testDeviceCamera': function (el, ev) { testDeviceCamera(el); },
        'testDeviceMic': function (el, ev) { testDeviceMic(el); },
        'testDeviceSpeaker': function (el, ev) { testDeviceSpeaker(el); },
        'toggleCustomDate': function (el, ev) { toggleCustomDate(); },
        'updateFormFields': function (el, ev) { updateFormFields(); },
        'viewDetailsDevice': function (el, ev) { viewDetails(el.dataset.p0); },
        'viewDetailsUser': function (el, ev) { viewDetails(JSON.parse(el.dataset.p0 || '{}'), el.dataset.p1, el.dataset.p2, el.dataset.p3, el.dataset.p4 === 'true', el.dataset.p5); },
    };

    function isDisabled(el) {
        return !!(el && el.closest && el.closest('button:disabled, input:disabled, select:disabled, textarea:disabled, fieldset:disabled'));
    }

    document.addEventListener('click', function (ev) {
        if (!ev.target || typeof ev.target.closest !== 'function') return;
        const el = ev.target.closest('[data-ca-click]');
        if (!el || isDisabled(el)) return;
        const fn = ACTIONS[el.getAttribute('data-ca-click')];
        if (!fn) return;
        const res = fn(el, ev);
        if (res === false) ev.preventDefault();
    });

    document.addEventListener('change', function (ev) {
        if (!ev.target || typeof ev.target.closest !== 'function') return;
        const el = ev.target.closest('[data-ca-change]');
        if (!el || isDisabled(el)) return;
        const fn = ACTIONS[el.getAttribute('data-ca-change')];
        if (!fn) return;
        const res = fn(el, ev);
        if (res === false) ev.preventDefault();
    });

    document.addEventListener('submit', function (ev) {
        const form = ev.target && ev.target.hasAttribute && ev.target.hasAttribute('data-ca-submit') ? ev.target : null;
        if (!form) return;
        const fn = ACTIONS[form.getAttribute('data-ca-submit')];
        if (!fn) return;
        const res = fn(form, ev);
        if (res === false || ev.defaultPrevented) ev.preventDefault();
    });

    function applyImgFallback(img) {
        if (!img || img.tagName !== 'IMG') return;
        const fallback = img.getAttribute('data-ca-img-fallback');
        if (!fallback || img.dataset.caImgTried === '1') return;
        img.dataset.caImgTried = '1';
        img.src = fallback;
    }

    document.addEventListener('error', function (ev) {
        applyImgFallback(ev.target);
    }, true);

    function bindDirect() {
        document.querySelectorAll('[data-ca-stopprop]').forEach(function (el) {
            if (el.dataset.caStopBound === '1') return;
            el.dataset.caStopBound = '1';
            el.addEventListener('click', function (ev) { ev.stopPropagation(); });
        });
        document.querySelectorAll('img[data-ca-img-fallback]').forEach(function (img) {
            if (img.complete && img.naturalWidth === 0) applyImgFallback(img);
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bindDirect);
    } else {
        bindDirect();
    }
    window.CaosBindDirectActions = bindDirect;
})();
