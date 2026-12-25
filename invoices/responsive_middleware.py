"""
NanaBill Universal Screen-Optimization Middleware (320px Mobile -> 4K Ultra-Wide).

Automatically hardens every HTML response (public pages, login, 2FA, checkout,
and every portal screen) with:
1. Viewport & safe-area normalization (prevents mobile zoom/drift).
2. Zero-specificity (:where) media & anti-stretch image armor + live aspect-ratio
   guard so logos, photos, and avatars never squash or stretch on any screen.
3. Zero horizontal overflow (overflow-x: clip preserves sticky rails), fluid
   mobile typography, and clean word wrapping without crushing text.
4. Automatic touch-scroll wrapping for wide data tables (Ledger, Dashboard,
   Receipts, Team Management) + iOS 16px input anti-zoom lock.
5. 4K ultra-wide readability cap so dashboards never stretch edge-to-edge.

Skips Django Admin (/admin/), PDFs, JSON APIs, CSV exports, webhooks, and static/media.
"""
import re
from django.conf import settings


_VIEWPORT_META_RE = re.compile(r'<meta\b[^>]*name=["\']viewport["\'][^>]*>', re.IGNORECASE)
_HEAD_CLOSE_RE = re.compile(rb'</head\s*>', re.IGNORECASE)
_BODY_CLOSE_RE = re.compile(rb'</body\s*>', re.IGNORECASE)

_VIEWPORT_META_TAG = (
    '<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">'
)

UNIVERSAL_RESPONSIVE_CSS = """
/* === NANABILL UNIVERSAL SCREEN OPTIMIZER (320px -> 4K) === */
:where(*, *::before, *::after) {
    box-sizing: border-box;
}

html {
    -webkit-text-size-adjust: 100%;
    text-size-adjust: 100%;
    max-width: 100%;
    overflow-x: clip;
}

body {
    max-width: 100%;
    overflow-x: clip;
}

/* Zero-specificity media armor: never overrides explicit object-fit/circle rules */
:where(img, picture, video, svg) {
    max-width: 100%;
}

:where(img) {
    height: auto;
    object-fit: contain;
}

:where(canvas, iframe, embed, object) {
    max-width: 100%;
}

/* Prevent flex/grid children & cards from forcing sideways page stretch */
:where(#content, main, section, article, .container, .container-fluid, .card, .tm-card, .nb-set-card, .glass-panel, .tab-content, .tab-pane) {
    min-width: 0;
    max-width: 100%;
}

:where(.row > *) {
    min-width: 0;
}

/* Clean text wrapping without awkward mid-word splits */
:where(h1, h2, h3, h4, h5, h6, p, li, label, small, .card-title, .dashboard-title, .nb-set-card-title) {
    overflow-wrap: break-word;
    word-break: normal;
}

/* Auto-contained smooth touch scrolling for wide tables */
.nb-auto-table-scroll,
.table-responsive {
    width: 100%;
    max-width: 100%;
    overflow-x: auto !important;
    -webkit-overflow-scrolling: touch;
}

/* Mobile Sidebar Backdrop */
#nb-mobile-sidebar-backdrop {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 15, 34, 0.58);
    backdrop-filter: blur(4px);
    -webkit-backdrop-filter: blur(4px);
    z-index: 1040;
}
#nb-mobile-sidebar-backdrop.is-open {
    display: block;
}

/* === TABLET & MOBILE (<= 992px) === */
@media (max-width: 992px) {
    #sidebar {
        z-index: 1045 !important;
        max-width: 82vw !important;
    }

    #content {
        margin-left: 0 !important;
        width: 100% !important;
        max-width: 100% !important;
    }

    /* Keep top bar, user badge, and branch switcher cleanly aligned */
    .welcome-badge {
        padding: 4px 6px !important;
        gap: 8px !important;
        min-width: 0;
    }

    .top-bar-actions {
        padding: 6px 12px !important;
        gap: 10px !important;
        flex-wrap: nowrap;
    }

    /* Modals & Studio overlays stay inside screen safe area */
    .modal-dialog {
        margin: 0.65rem auto !important;
        max-width: calc(100vw - 1.3rem) !important;
    }

    .modal-card,
    .nb-guide-dialog,
    .cutout-studio-card,
    .global-dispatch-card {
        max-width: calc(100vw - 1.25rem) !important;
        max-height: 92dvh !important;
        overflow-y: auto;
    }

    .nb-floating-save-bar {
        width: calc(100vw - 1.5rem) !important;
        border-radius: 18px !important;
        bottom: calc(14px + env(safe-area-inset-bottom, 0px)) !important;
        padding: 10px 14px !important;
    }

    #godmode-toast-stack {
        top: 12px !important;
        right: 12px !important;
        left: 12px !important;
        width: auto !important;
    }
}

/* === PHONES (<= 768px) === */
@media (max-width: 768px) {
    /* Stop iOS Safari aggressive page zoom when tapping inputs/selects */
    input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="color"]),
    select,
    textarea {
        font-size: 16px !important;
    }

    .nb-set-card,
    .tm-card,
    .tm-kpi-banner {
        padding: 1.05rem 1rem !important;
        border-radius: 16px !important;
    }

    /* Prevent horizontal select overflow inside dense tables/forms */
    select.form-select {
        max-width: 100% !important;
    }

    /* Readable data tables on phones (scroll cleanly instead of squishing letters) */
    .nb-auto-table-scroll > table,
    .table-responsive > table {
        min-width: 600px;
    }

    .nb-auto-table-scroll > table th,
    .nb-auto-table-scroll > table td,
    .table-responsive > table th,
    .table-responsive > table td {
        padding-top: 0.65rem;
        padding-bottom: 0.65rem;
    }

    /* Stack wide button/control strips cleanly */
    .input-group {
        max-width: 100%;
    }
}

/* === COMPACT PHONES (<= 576px) === */
@media (max-width: 576px) {
    #content {
        padding-left: 0.8rem !important;
        padding-right: 0.8rem !important;
    }

    :where(h1) {
        font-size: clamp(1.4rem, 6.2vw, 2rem);
        line-height: 1.22;
    }

    :where(h2) {
        font-size: clamp(1.2rem, 5.2vw, 1.65rem);
        line-height: 1.25;
    }

    :where(h3) {
        font-size: clamp(1.08rem, 4.5vw, 1.4rem);
    }

    .modal-card {
        padding: 1.5rem 1.15rem !important;
        border-radius: 20px !important;
    }

    .btn-group {
        flex-wrap: wrap;
    }

    .badge {
        white-space: normal;
        text-align: left;
    }
}

/* === ULTRA-WIDE & 4K DISPLAYS (>= 1920px) === */
@media (min-width: 1920px) {
    #content > .flex-grow-1 {
        max-width: 1680px;
        margin-left: auto;
        margin-right: auto;
    }
}

@media print {
    #nb-mobile-sidebar-backdrop {
        display: none !important;
    }
}
"""

UNIVERSAL_RESPONSIVE_JS = """
(function () {
    'use strict';
    if (window.__NB_SCREEN_OPT_MOUNTED__) return;
    window.__NB_SCREEN_OPT_MOUNTED__ = true;

    function fixStretchedImage(img) {
        if (!img || img.closest('#wolvatarr-lockdown-shield')) return;
        if (!img.complete || !img.naturalWidth || !img.naturalHeight) return;

        var rect = img.getBoundingClientRect();
        if (rect.width < 4 || rect.height < 4) return;

        var cs = window.getComputedStyle(img);
        if (cs.objectFit && cs.objectFit !== 'fill') return;

        var natRatio = img.naturalWidth / img.naturalHeight;
        var renRatio = rect.width / rect.height;
        var distortion = Math.abs(natRatio - renRatio) / natRatio;

        if (distortion > 0.04) {
            var isCircle = (
                img.classList.contains('rounded-circle') ||
                img.classList.contains('rounded-full') ||
                cs.borderRadius.indexOf('50%') !== -1 ||
                cs.borderRadius.indexOf('999') !== -1
            );
            img.style.objectFit = isCircle ? 'cover' : 'contain';
        }
    }

    function wrapUncontainedTables() {
        var tables = document.querySelectorAll('table');
        for (var i = 0; i < tables.length; i++) {
            var tbl = tables[i];
            if (
                tbl.closest('.table-responsive') ||
                tbl.closest('.nb-auto-table-scroll') ||
                tbl.closest('.overflow-x-auto') ||
                tbl.closest('.overflow-auto') ||
                tbl.closest('#wolvatarr-lockdown-shield')
            ) {
                continue;
            }
            var parent = tbl.parentNode;
            if (!parent) continue;
            var wrap = document.createElement('div');
            wrap.className = 'nb-auto-table-scroll';
            parent.insertBefore(wrap, tbl);
            wrap.appendChild(tbl);
        }
    }

    function setupMobileSidebarBackdrop() {
        var sidebar = document.getElementById('sidebar');
        var toggleBtn = document.getElementById('sidebarCollapse');
        if (!sidebar || !toggleBtn || document.getElementById('nb-mobile-sidebar-backdrop')) return;

        var backdrop = document.createElement('div');
        backdrop.id = 'nb-mobile-sidebar-backdrop';
        backdrop.className = 'no-print';
        document.body.appendChild(backdrop);

        function syncBackdrop() {
            var isOpen = sidebar.classList.contains('active') && window.innerWidth <= 992;
            backdrop.classList.toggle('is-open', isOpen);
        }

        function closeSidebar() {
            sidebar.classList.remove('active');
            var icon = toggleBtn.querySelector('i');
            if (icon && icon.classList.contains('fa-times')) {
                icon.classList.replace('fa-times', 'fa-bars');
            }
            syncBackdrop();
        }

        backdrop.addEventListener('click', closeSidebar);

        var closeBtn = document.getElementById('sidebarCloseBtn');
        if (closeBtn) {
            closeBtn.addEventListener('click', closeSidebar);
        }

        toggleBtn.addEventListener('click', function () {
            setTimeout(syncBackdrop, 20);
        });

        if (window.MutationObserver) {
            new MutationObserver(syncBackdrop).observe(sidebar, {
                attributes: true,
                attributeFilter: ['class']
            });
        }

        window.addEventListener('resize', syncBackdrop, { passive: true });
        syncBackdrop();
    }

    function runPass() {
        wrapUncontainedTables();
        var imgs = document.querySelectorAll('img');
        for (var i = 0; i < imgs.length; i++) {
            fixStretchedImage(imgs[i]);
            if (!imgs[i].dataset.nbImgHooked) {
                imgs[i].dataset.nbImgHooked = '1';
                imgs[i].addEventListener('load', function () { fixStretchedImage(this); });
            }
        }
    }

    var debounceTimer = null;
    function schedulePass() {
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(runPass, 90);
    }

    function boot() {
        setupMobileSidebarBackdrop();
        runPass();
        window.addEventListener('resize', schedulePass, { passive: true });
        window.addEventListener('orientationchange', schedulePass, { passive: true });
        if (window.MutationObserver && document.body) {
            new MutationObserver(schedulePass).observe(document.body, {
                childList: true,
                subtree: true
            });
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
})();
"""


class UniversalScreenOptimizerMiddleware:
    """
    Injects the universal responsive stylesheet & lightweight anti-stretch runtime
    into every non-admin text/html response with zero template modifications.
    """

    SKIP_PREFIXES = (
        '/admin/',
        '/webhooks/',
        '/api/',
    )

    def __init__(self, get_response):
        self.get_response = get_response
        self._style_bytes = (
            f'\n<style data-nb-responsive="1">{UNIVERSAL_RESPONSIVE_CSS}</style>\n'
        ).encode('utf-8')
        self._script_bytes = (
            f'\n<script data-nb-responsive-js="1">{UNIVERSAL_RESPONSIVE_JS}</script>\n'
        ).encode('utf-8')
        self._viewport_bytes = f'\n{_VIEWPORT_META_TAG}\n'.encode('utf-8')

    def _should_skip(self, request, response):
        if not getattr(settings, 'NANABILL_UNIVERSAL_RESPONSIVE_ENABLED', True):
            return True

        path = request.path or '/'
        if any(path.startswith(prefix) for prefix in self.SKIP_PREFIXES):
            return True

        static_url = getattr(settings, 'STATIC_URL', '/static/') or '/static/'
        media_url = getattr(settings, 'MEDIA_URL', '/media/') or '/media/'
        if path.startswith(static_url) or path.startswith(media_url):
            return True

        if getattr(response, 'streaming', False) or response.has_header('Content-Encoding'):
            return True

        content_type = (response.get('Content-Type') or '').lower()
        if 'text/html' not in content_type:
            return True

        return False

    def __call__(self, request):
        response = self.get_response(request)

        # Safely render deferred TemplateResponse (e.g. django-two-factor-auth views)
        if hasattr(response, 'is_rendered') and not response.is_rendered:
            try:
                response.render()
            except Exception:
                return response

        if self._should_skip(request, response):
            return response

        try:
            content = response.content
        except Exception:
            return response

        if not content or b'data-nb-responsive="1"' in content:
            return response

        head_match = _HEAD_CLOSE_RE.search(content)
        if not head_match:
            return response

        # Ensure viewport meta tag exists on standalone pages
        head_slice_text = content[:head_match.start()].decode('utf-8', errors='ignore')
        head_inject = self._style_bytes
        if not _VIEWPORT_META_RE.search(head_slice_text):
            head_inject = self._viewport_bytes + head_inject

        pos = head_match.start()
        new_content = content[:pos] + head_inject + content[pos:]

        body_matches = list(_BODY_CLOSE_RE.finditer(new_content))
        if body_matches:
            bpos = body_matches[-1].start()
            new_content = new_content[:bpos] + self._script_bytes + new_content[bpos:]
            new_content = new_content[:bpos] + self._script_bytes + new_content[bpos:]

        response.content = new_content
        if response.has_header('Content-Length'):
            response['Content-Length'] = str(len(new_content))

        return response