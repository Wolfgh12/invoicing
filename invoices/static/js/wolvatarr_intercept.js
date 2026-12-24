(function () {
    'use strict';

    if (window.__WAI_SHIELD_MOUNTED__) return;
    window.__WAI_SHIELD_MOUNTED__ = true;

    const cfg = window.__WAI_CFG__ || {};
    const scriptEl = document.currentScript || document.querySelector('script[data-wai-beacon]');
    const beaconUrl = cfg.beacon || (scriptEl && scriptEl.dataset.waiBeacon) || '';
    const brandName = cfg.brand || (scriptEl && scriptEl.dataset.waiBrand) || 'Protected Workspace';

    const OVERLAY_ID = 'wai-security-curtain';
    const TOAST_ID = 'wai-intercept-notice';
    let curtainActive = false;
    let lastBeaconAt = 0;
    let lastToastAt = 0;
    let domObserver = null;

    function isEditableTarget(target) {
        if (!target || target.nodeType !== 1) return false;
        const tag = target.tagName;
        return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
    }

    function isTouchMobile() {
        return (
            ('ontouchstart' in window || navigator.maxTouchPoints > 0) &&
            Math.min(window.screen.width || 9999, window.screen.height || 9999) < 820
        );
    }

    function getCsrfToken() {
        const cookieMatch = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        if (cookieMatch && cookieMatch[1]) return decodeURIComponent(cookieMatch[1]);
        const inputEl = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return inputEl ? inputEl.value : '';
    }

    function sendTamperBeacon(reason) {
        if (!beaconUrl) return;
        const now = Date.now();
        if (now - lastBeaconAt < 12000) return;
        lastBeaconAt = now;

        const csrf = getCsrfToken();
        if (!csrf) return;

        try {
            const body = new URLSearchParams();
            body.set('reason', String(reason || 'tamper').slice(0, 40));
            body.set('path', window.location.pathname.slice(0, 140));
            fetch(beaconUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'X-CSRFToken': csrf,
                    'X-Requested-With': 'XMLHttpRequest'
                },
                body: body.toString(),
                credentials: 'same-origin',
                keepalive: true
            }).catch(function () {});
        } catch (err) {
            // Silent fail
        }
    }

    function showBriefNotice(message) {
        const now = Date.now();
        if (now - lastToastAt < 1400 || curtainActive) return;
        lastToastAt = now;

        let el = document.getElementById(TOAST_ID);
        if (!el) {
            el = document.createElement('div');
            el.id = TOAST_ID;
            el.setAttribute('role', 'alert');
            el.style.cssText = [
                'position:fixed',
                'bottom:22px',
                'left:50%',
                'transform:translateX(-50%) translateY(14px)',
                'z-index:2147483646',
                'background:linear-gradient(135deg,#001630 0%,#061a36 100%)',
                'color:#F7E29C',
                'border:1.5px solid #D4AF37',
                'border-radius:999px',
                'padding:10px 20px',
                'font-family:Inter,system-ui,-apple-system,sans-serif',
                'font-size:12px',
                'font-weight:800',
                'letter-spacing:0.4px',
                'box-shadow:0 16px 38px rgba(0,0,0,0.55)',
                'opacity:0',
                'pointer-events:none',
                'transition:opacity 0.2s ease,transform 0.2s ease'
            ].join(';');
            document.documentElement.appendChild(el);
        }

        el.textContent = message;
        requestAnimationFrame(function () {
            el.style.opacity = '1';
            el.style.transform = 'translateX(-50%) translateY(0)';
        });

        clearTimeout(el.__hideTimer);
        el.__hideTimer = setTimeout(function () {
            el.style.opacity = '0';
            el.style.transform = 'translateX(-50%) translateY(14px)';
        }, 2000);
    }

    function buildCurtainElement() {
        const wrap = document.createElement('div');
        wrap.id = OVERLAY_ID;
        wrap.setAttribute('data-wai-lock', '1');
        wrap.style.cssText = [
            'position:fixed',
            'inset:0',
            'z-index:2147483647',
            'display:flex',
            'align-items:center',
            'justify-content:center',
            'padding:24px',
            'background:rgba(2,8,20,0.94)',
            'backdrop-filter:blur(20px)',
            '-webkit-backdrop-filter:blur(20px)',
            'font-family:Inter,system-ui,-apple-system,sans-serif',
            'user-select:none'
        ].join(';');

        const card = document.createElement('div');
        card.style.cssText = [
            'max-width:460px',
            'width:100%',
            'text-align:center',
            'padding:36px 28px',
            'border-radius:24px',
            'background:linear-gradient(155deg,#001b3d 0%,#020b18 100%)',
            'border:1.5px solid rgba(212,175,55,0.65)',
            'box-shadow:0 30px 70px rgba(0,0,0,0.78),0 0 40px rgba(212,175,55,0.2)',
            'color:#F8FAFC'
        ].join(';');

        const badge = document.createElement('div');
        badge.textContent = 'WOLVATARR ACTIVE INTERCEPT';
        badge.style.cssText = [
            'display:inline-block',
            'font-size:10px',
            'font-weight:900',
            'letter-spacing:2px',
            'color:#F7E29C',
            'background:rgba(212,175,55,0.14)',
            'border:1px solid rgba(212,175,55,0.45)',
            'padding:5px 14px',
            'border-radius:999px',
            'margin-bottom:16px'
        ].join(';');

        const heading = document.createElement('h2');
        heading.textContent = 'Workspace Temporarily Shielded';
        heading.style.cssText = 'margin:0 0 10px;font-size:21px;font-weight:900;color:#FFFFFF;';

        const desc = document.createElement('p');
        desc.textContent =
            'Developer Tools or browser inspection was detected on ' +
            brandName +
            '. Close Developer Tools to automatically resume your secure session.';
        desc.style.cssText = 'margin:0;font-size:13.5px;line-height:1.65;color:#CBD5E1;';

        card.appendChild(badge);
        card.appendChild(heading);
        card.appendChild(desc);
        wrap.appendChild(card);
        return wrap;
    }

    function setCurtain(active, reason) {
        if (active === curtainActive) return;
        curtainActive = active;

        if (active) {
            sendTamperBeacon(reason || 'devtools_open');
            if (document.body) {
                document.body.style.setProperty('filter', 'blur(18px)', 'important');
                document.body.style.setProperty('pointer-events', 'none', 'important');
            }
            if (!document.getElementById(OVERLAY_ID)) {
                document.documentElement.appendChild(buildCurtainElement());
            }
            // Self-heal if someone tries deleting the curtain node
            if (!domObserver && window.MutationObserver) {
                domObserver = new MutationObserver(function () {
                    if (curtainActive && !document.getElementById(OVERLAY_ID)) {
                        document.documentElement.appendChild(buildCurtainElement());
                    }
                });
                domObserver.observe(document.documentElement, { childList: true });
            }
        } else {
            if (domObserver) {
                domObserver.disconnect();
                domObserver = null;
            }
            const existing = document.getElementById(OVERLAY_ID);
            if (existing) existing.remove();
            if (document.body) {
                document.body.style.removeProperty('filter');
                document.body.style.removeProperty('pointer-events');
            }
        }
    }

    // 1. Block Right-Click Context Menu Globally (window + document capture + handler)
    function blockContextMenu(e) {
        e.preventDefault();
        e.stopPropagation();
        if (typeof e.stopImmediatePropagation === 'function') {
            e.stopImmediatePropagation();
        }
        showBriefNotice('Protected by Wolvatarr Active Intercept');
        return false;
    }
    window.addEventListener('contextmenu', blockContextMenu, true);
    document.addEventListener('contextmenu', blockContextMenu, true);
    document.oncontextmenu = function () {
        showBriefNotice('Protected by Wolvatarr Active Intercept');
        return false;
    };

    // 2. Block Inspect, Console, View Source, Save Page & DevTools Shortcuts
    document.addEventListener(
        'keydown',
        function (e) {
            const key = (e.key || '').toLowerCase();
            const code = e.keyCode || e.which || 0;
            const ctrlOrMeta = e.ctrlKey || e.metaKey;
            const shift = e.shiftKey;
            const alt = e.altKey;

            const isF12 = key === 'f12' || code === 123;
            const isDevToolsCombo =
                (ctrlOrMeta && shift && (key === 'i' || key === 'j' || key === 'c' || key === 'k' || key === 'e' || key === 'm')) ||
                (e.metaKey && alt && (key === 'i' || key === 'j' || key === 'c' || key === 'u' || key === 'k'));
            const isViewSourceOrSave = ctrlOrMeta && !shift && (key === 'u' || key === 's');

            if (isF12 || isDevToolsCombo || isViewSourceOrSave) {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
                sendTamperBeacon(isViewSourceOrSave ? 'source_shortcut' : 'devtools_shortcut');
                showBriefNotice('Inspection & Developer Shortcuts Disabled');
                return false;
            }

            // Allow normal copy/paste/select-all inside form inputs
            if (isEditableTarget(e.target)) return true;
        },
        true
    );

    // 3. Prevent Drag-Ripping Images & Brand Assets
    document.addEventListener(
        'dragstart',
        function (e) {
            if (e.target && e.target.tagName === 'IMG') {
                e.preventDefault();
                return false;
            }
        },
        true
    );

    // 4. Neutralize Browser Console Output
    (function lockConsole() {
        try {
            const noop = function () {};
            if (window.console) {
                if (typeof window.console.clear === 'function') {
                    window.console.clear();
                }
                if (typeof window.console.log === 'function') {
                    window.console.log(
                        '%cWOLVATARR ACTIVE INTERCEPT',
                        'color:#F7E29C;background:#001630;font-size:16px;font-weight:900;padding:8px 16px;border:2px solid #D4AF37;border-radius:8px;'
                    );
                    window.console.log(
                        '%cThis financial workspace is actively monitored and protected against unauthorized inspection.',
                        'color:#f87171;font-size:12px;font-weight:700;'
                    );
                }
                ['log', 'info', 'warn', 'debug', 'table', 'dir', 'dirxml', 'trace', 'group', 'groupCollapsed'].forEach(function (fn) {
                    try {
                        Object.defineProperty(window.console, fn, {
                            value: noop,
                            writable: false,
                            configurable: false
                        });
                    } catch (err) {
                        window.console[fn] = noop;
                    }
                });
            }
        } catch (err) {
            // Ignore locked console environments
        }
    })();

    // 5. Continuous Docked & Undocked DevTools Detection (Zero Mobile False Positives)
    function checkDevToolsState() {
        if (document.hidden || isTouchMobile()) {
            if (curtainActive) setCurtain(false);
            return;
        }

        // Heuristic A: Docked DevTools viewport gap (desktop only)
        const threshold = 170;
        const widthGap = Math.abs((window.outerWidth || 0) - (window.innerWidth || 0));
        const heightGap = Math.abs((window.outerHeight || 0) - (window.innerHeight || 0));
        const dockedDetected =
            window.outerWidth > 0 &&
            window.innerWidth > 0 &&
            (widthGap > threshold || heightGap > threshold);

        // Heuristic B: Timing delta trap when DevTools actively pauses execution
        let debuggerPauseDetected = false;
        const t0 = performance.now();
        // eslint-disable-next-line no-new-func
        try {
            (function () {
                return false;
            })
                ['constructor']('debugger')
                ['call']();
        } catch (err) {
            // CSP or strict environment — rely on Heuristic A
        }
        const elapsed = performance.now() - t0;
        if (elapsed > 140) {
            debuggerPauseDetected = true;
        }

        if (dockedDetected || debuggerPauseDetected) {
            setCurtain(true, debuggerPauseDetected ? 'devtools_debugger' : 'devtools_docked');
        } else if (curtainActive) {
            setCurtain(false);
        }
    }

    window.addEventListener('resize', function () {
        setTimeout(checkDevToolsState, 180);
    });

    setInterval(checkDevToolsState, 1400);
})();