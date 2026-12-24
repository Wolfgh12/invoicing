(function () {
    'use strict';

    function initAdminActionsSync() {
        if (window.__NB_ADMIN_ACTIONS_SYNCED__) return;

        const root =
            document.getElementById('changelist') ||
            document.getElementById('content') ||
            document;

        function isIgnoredForm(f) {
            if (!f) return true;
            if (f.id === 'logout-form' || f.id === 'changelist-search') return true;
            const act = (f.getAttribute('action') || '').toLowerCase();
            return act.includes('logout');
        }

        function findChangelistForm() {
            const byId = document.getElementById('changelist-form');
            if (byId && !isIgnoredForm(byId) && (byId.getAttribute('method') || byId.method || '').toLowerCase() === 'post') {
                return byId;
            }

            const forms = Array.from(document.querySelectorAll('form')).filter(function (f) {
                return !isIgnoredForm(f);
            });

            for (const f of forms) {
                if (f.querySelector('select[name="action"]')) return f;
            }
            for (const f of forms) {
                if ((f.getAttribute('method') || f.method || '').toLowerCase() === 'post' && f.querySelector('#result_list, table')) {
                    return f;
                }
            }
            return (byId && !isIgnoredForm(byId)) ? byId : null;
        }

        const form = findChangelistForm();
        const table =
            (form && (form.querySelector('#result_list') || form.querySelector('table'))) ||
            root.querySelector('#result_list') ||
            root.querySelector('table');

        if (!table) return;

        const actionSelect =
            (form && form.querySelector('select[name="action"]')) ||
            root.querySelector('select[name="action"]');

        if (!actionSelect && !form) return;

        window.__NB_ADMIN_ACTIONS_SYNCED__ = true;

        const selectAll =
            document.getElementById('action-toggle') ||
            table.querySelector('thead input[type="checkbox"]');

        function getRowCheckboxes() {
            const named = Array.from(
                table.querySelectorAll('tbody input[type="checkbox"][name="_selected_action"]')
            );
            if (named.length) return named;

            const classed = Array.from(
                table.querySelectorAll('tbody input[type="checkbox"].action-select')
            );
            if (classed.length) return classed;

            return Array.from(
                table.querySelectorAll('tbody tr td:first-child input[type="checkbox"], tbody tr th:first-child input[type="checkbox"]')
            ).filter(function (cb) {
                return cb !== selectAll;
            });
        }

        function findCounterElement() {
            const standard =
                (form && form.querySelector('span.action-counter, .action-counter')) ||
                root.querySelector('span.action-counter, .action-counter');
            if (standard) return standard;

            // Fallback for custom admin templates that omit the .action-counter class
            const candidates = root.querySelectorAll('span, div, small, p');
            for (const el of candidates) {
                if (el.children.length === 0 && /^\d+\s+of\s+\d+\s+selected$/i.test(el.textContent.trim())) {
                    return el;
                }
            }
            return null;
        }

        const counterEl = findCounterElement();

        function syncSelectionUI() {
            const rowBoxes = getRowCheckboxes();
            let checkedCount = 0;

            rowBoxes.forEach(function (cb) {
                if (!cb.name) cb.name = '_selected_action';
                const row = cb.closest('tr');
                if (cb.checked) {
                    checkedCount += 1;
                    if (row) row.classList.add('selected');
                } else if (row) {
                    row.classList.remove('selected');
                }
            });

            if (selectAll) {
                selectAll.checked = rowBoxes.length > 0 && checkedCount === rowBoxes.length;
                selectAll.indeterminate = checkedCount > 0 && checkedCount < rowBoxes.length;
            }

            if (counterEl) {
                counterEl.textContent = `${checkedCount} of ${rowBoxes.length} selected`;
            }

            return rowBoxes;
        }

        // Sync Select-All checkbox (also beats any stale state from Django's built-in actions.js)
        if (selectAll) {
            selectAll.addEventListener('change', function () {
                const targetChecked = Boolean(selectAll.checked);
                getRowCheckboxes().forEach(function (cb) {
                    cb.checked = targetChecked;
                });
                syncSelectionUI();
            });
        }

        // Sync individual row checkboxes via event delegation
        table.addEventListener('change', function (e) {
            const target = e.target;
            if (!target || target.tagName !== 'INPUT' || target.type !== 'checkbox') return;
            if (target === selectAll) return;
            syncSelectionUI();
        });

        function getCsrfToken() {
            const scoped = form && form.querySelector('input[name="csrfmiddlewaretoken"]');
            if (scoped && scoped.value) return scoped.value;
            const anyInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
            if (anyInput && anyInput.value) return anyInput.value;
            const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
            return match ? decodeURIComponent(match[1]) : '';
        }

        let isSubmitting = false;

        function submitDetachedAction(actionVal, checkedBoxes) {
            if (isSubmitting) return true;
            const csrf = getCsrfToken();
            if (!csrf) return false;

            isSubmitting = true;
            const proxyForm = document.createElement('form');
            proxyForm.method = 'post';
            proxyForm.action = window.location.pathname + window.location.search;
            proxyForm.style.display = 'none';

            function addField(name, value) {
                const inp = document.createElement('input');
                inp.type = 'hidden';
                inp.name = name;
                inp.value = String(value);
                proxyForm.appendChild(inp);
            }

            addField('csrfmiddlewaretoken', csrf);
            addField('action', actionVal);
            addField('index', '0');

            const selectAcross = root.querySelector('input[name="select_across"]');
            addField('select_across', selectAcross ? (selectAcross.value || '0') : '0');

            checkedBoxes.forEach(function (cb) {
                if (cb.value !== undefined && cb.value !== '') {
                    addField('_selected_action', cb.value);
                }
            });

            document.body.appendChild(proxyForm);
            proxyForm.submit();
            return true;
        }

        // Locate RUN / GO buttons anywhere in the changelist content (excluding logout, search & formaction buttons)
        const runButtons = Array.from(
            root.querySelectorAll('button[name="index"], button.button, input[type="submit"][name="index"], .actions button, .actions input[type="submit"], button')
        ).filter(function (btn, idx, arr) {
            if (arr.indexOf(btn) !== idx) return false;
            if (btn.hasAttribute('formaction')) return false;
            if (btn.closest('#logout-form, #changelist-search')) return false;
            const txt = (btn.textContent || btn.value || '').trim().toUpperCase();
            return btn.name === 'index' || txt === 'RUN' || txt === 'GO';
        });

        runButtons.forEach(function (btn) {
            if (btn.tagName === 'BUTTON' && btn.type !== 'submit') {
                btn.type = 'submit';
            }
            if (!btn.name) {
                btn.name = 'index';
            }
            if (!btn.value) {
                btn.value = '0';
            }

            btn.addEventListener('click', function (e) {
                const rowBoxes = syncSelectionUI();
                const val = actionSelect ? (actionSelect.value || '').trim() : '';
                if (!val) return;

                const checkedBoxes = rowBoxes.filter(function (cb) {
                    return cb.checked;
                });

                const isPostForm = Boolean(
                    form && (form.getAttribute('method') || form.method || '').toLowerCase() === 'post'
                );
                const hasNativeCsrf = Boolean(
                    form && form.querySelector('input[name="csrfmiddlewaretoken"]')
                );
                const btnInside = Boolean(form && form.contains(btn));
                const selectInside = Boolean(form && actionSelect && form.contains(actionSelect));
                const allBoxesInside = Boolean(
                    form && checkedBoxes.every(function (cb) {
                        return form.contains(cb);
                    })
                );

                // If the custom template left the button, dropdown, or checkboxes outside a valid POST form, bridge them safely
                if (!(isPostForm && hasNativeCsrf && btnInside && selectInside && allBoxesInside)) {
                    if (submitDetachedAction(val, checkedBoxes)) {
                        e.preventDefault();
                        e.stopPropagation();
                    }
                }
            });
        });

        // Initial sync on load (handles browser-preserved checkbox state after refresh)
        syncSelectionUI();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initAdminActionsSync);
    } else {
        initAdminActionsSync();
    }
})();