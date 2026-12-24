(function() {
    'use strict';
    if (window.__NB_COPILOT_MOUNTED__) return;
    window.__NB_COPILOT_MOUNTED__ = true;

    function mountNanaBillCopilot() {
        const drawer = document.getElementById('nbCopilotDrawer');
        const backdrop = document.getElementById('nbCopilotBackdrop');
        const openBtns = document.querySelectorAll('[data-nb-copilot-open], #nbCopilotOpenBtn');
        if (!drawer) return;

        // Portal drawer & backdrop directly to document.body so parent stacking contexts never clip them
        if (backdrop && backdrop.parentElement !== document.body) document.body.appendChild(backdrop);
        if (drawer.parentElement !== document.body) document.body.appendChild(drawer);

        const pageContext = drawer.dataset.pageContext || 'dashboard';
        const pageLabel = drawer.dataset.pageLabel || 'Portal';
        let activeCurrency = (drawer.dataset.defaultCurrency || 'GHS').toUpperCase();
        const aiLogo = drawer.dataset.aiLogo || '';
        const aiFallbackLogo = drawer.dataset.aiFallbackLogo || '';
        const askUrl = drawer.dataset.askUrl || '/api/ask-ai/';
        const threadsUrl = drawer.dataset.threadsUrl || '/api/ask-ai/threads/';
        const threadBaseUrl = drawer.dataset.threadBaseUrl || '/api/ask-ai/threads/';

        const closeBtn = document.getElementById('nbCopCloseBtn');
        const expandBtn = document.getElementById('nbCopExpandBtn');
        const expandIcon = document.getElementById('nbCopExpandIcon');
        const noticeBtn = document.getElementById('nbCopNoticeBtn');
        const legalBar = document.getElementById('nbCopLegalBar');

        const bodyGrid = document.getElementById('nbCopBodyGrid');
        const chatsToggleBtn = document.getElementById('nbCopChatsToggleBtn');
        const threadsCloseBtn = document.getElementById('nbCopThreadsCloseBtn');
        const threadsListEl = document.getElementById('nbCopThreadsList');
        const threadCountEl = document.getElementById('nbCopThreadCount');
        const threadsCurrEl = document.getElementById('nbCopThreadsCurr');
        const railCurrEl = document.getElementById('nbCopRailCurr');

        const newChatBtn = document.getElementById('nbCopNewChatBtn');
        const railNewBtn = document.getElementById('nbCopRailNewBtn');

        const activeBar = document.getElementById('nbCopActiveBar');
        const activeCurrBadge = document.getElementById('nbCopActiveCurrBadge');
        const activeTitleEl = document.getElementById('nbCopActiveTitle');
        const renameForm = document.getElementById('nbCopRenameForm');
        const renameInput = document.getElementById('nbCopRenameInput');
        const renameCancel = document.getElementById('nbCopRenameCancel');
        const renameBtn = document.getElementById('nbCopRenameBtn');
        const pinBtn = document.getElementById('nbCopPinBtn');
        const deleteBtn = document.getElementById('nbCopDeleteBtn');

        const viewport = document.getElementById('nbCopViewport');
        const welcomeEl = document.getElementById('nbCopWelcome');
        const feedEl = document.getElementById('nbCopFeed');
        const chatCol = document.getElementById('nbCopChatCol');

        const form = document.getElementById('nbCopForm');
        const input = document.getElementById('nbCopInput');
        const sendBtn = document.getElementById('nbCopSendBtn');
        const stopBtn = document.getElementById('nbCopStopBtn');
        const fileInput = document.getElementById('nbCopFileInput');
        const attachBtn = document.getElementById('nbCopAttachBtn');
        const attachPreview = document.getElementById('nbCopAttachPreview');
        const attachThumb = document.getElementById('nbCopAttachThumb');
        const attachIcon = document.getElementById('nbCopAttachIcon');
        const attachName = document.getElementById('nbCopAttachName');
        const attachMeta = document.getElementById('nbCopAttachMeta');
        const attachRemove = document.getElementById('nbCopAttachRemove');

        let activeThreadId = null;
        let threadsCache = [];
        let pendingDeleteId = null;
        let activeAbort = null;
        let streamTimer = null;
        let isBusy = false;
        let isOpen = false;
        let selectedFile = null;
        let previewUrl = null;
        let hasLoadedInitialThreads = false;

        function getCsrfToken() {
            return form?.querySelector('[name="csrfmiddlewaretoken"]')?.value || '';
        }

        function setDrawerOpen(open) {
            isOpen = Boolean(open);
            drawer.classList.toggle('is-open', isOpen);
            drawer.setAttribute('aria-hidden', isOpen ? 'false' : 'true');
            backdrop?.classList.toggle('d-none', !isOpen);
            if (isOpen) {
                if (!hasLoadedInitialThreads) {
                    hasLoadedInitialThreads = true;
                    fetchThreads(activeCurrency);
                }
                setTimeout(() => input?.focus(), 140);
            }
        }

        openBtns.forEach(btn => btn.addEventListener('click', () => setDrawerOpen(true)));
        closeBtn?.addEventListener('click', () => setDrawerOpen(false));
        backdrop?.addEventListener('click', () => setDrawerOpen(false));

        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && isOpen) {
                setDrawerOpen(false);
            } else if ((e.ctrlKey || e.metaKey) && e.key === '/') {
                e.preventDefault();
                setDrawerOpen(!isOpen);
            }
        });

        expandBtn?.addEventListener('click', () => {
            const expanded = drawer.classList.toggle('is-expanded');
            if (expandIcon) expandIcon.className = expanded ? 'fas fa-compress' : 'fas fa-expand';
        });

        noticeBtn?.addEventListener('click', () => legalBar?.classList.toggle('is-collapsed'));

        function toggleChatsRail(force) {
            if (!bodyGrid) return;
            const next = typeof force === 'boolean' ? force : !bodyGrid.classList.contains('has-chats-open');
            bodyGrid.classList.toggle('has-chats-open', next);
            if (next && !drawer.classList.contains('is-expanded') && window.innerWidth >= 900) {
                drawer.classList.add('is-expanded');
                if (expandIcon) expandIcon.className = 'fas fa-compress';
            }
        }
        chatsToggleBtn?.addEventListener('click', () => toggleChatsRail());
        threadsCloseBtn?.addEventListener('click', () => toggleChatsRail(false));

        // Currency Switcher (Strict Per-Currency Isolation)
        document.querySelectorAll('[data-cop-curr]').forEach(btn => {
            btn.addEventListener('click', function() {
                const nextCurr = (this.dataset.copCurr || '').toUpperCase();
                if (!nextCurr || nextCurr === activeCurrency) return;
                activeCurrency = nextCurr;
                document.querySelectorAll('[data-cop-curr]').forEach(b => b.classList.toggle('is-active', b === this));
                if (threadsCurrEl) threadsCurrEl.textContent = activeCurrency;
                if (railCurrEl) railCurrEl.textContent = activeCurrency;
                startFreshChat(false);
                fetchThreads(activeCurrency);
            });
        });

        // File Attachment Handling
        function detectKind(name) {
            const ext = String(name || '').split('.').pop().toLowerCase();
            if (['jpg', 'jpeg', 'png', 'webp'].includes(ext)) return 'IMAGE';
            if (ext === 'pdf') return 'PDF';
            if (['xlsx', 'csv'].includes(ext)) return 'SPREADSHEET';
            return '';
        }

        function clearAttachment() {
            selectedFile = null;
            if (previewUrl) {
                try { URL.revokeObjectURL(previewUrl); } catch (e) {}
                previewUrl = null;
            }
            if (fileInput) fileInput.value = '';
            attachPreview?.classList.add('d-none');
            attachThumb?.classList.add('d-none');
            attachIcon?.classList.remove('d-none');
            attachBtn?.classList.remove('has-file');
        }

        function setAttachment(file) {
            if (!file) return;
            const kind = detectKind(file.name);
            if (!kind) {
                alert('Please attach a JPG, PNG, WEBP, PDF, XLSX, or CSV file.');
                return;
            }
            if (file.size > 5 * 1024 * 1024) {
                alert('File exceeds the 5 MB limit.');
                return;
            }
            clearAttachment();
            selectedFile = file;
            const kb = Math.max(1, Math.round(file.size / 1024));
            if (attachName) attachName.textContent = file.name;
            if (attachMeta) attachMeta.textContent = `${kind} • ${kb} KB • Ready to explain`;

            if (kind === 'IMAGE' && attachThumb) {
                previewUrl = URL.createObjectURL(file);
                attachThumb.src = previewUrl;
                attachThumb.classList.remove('d-none');
                attachIcon?.classList.add('d-none');
            } else if (attachIcon) {
                const ico = attachIcon.querySelector('i');
                if (ico) ico.className = kind === 'PDF' ? 'fas fa-file-pdf' : 'fas fa-file-excel';
                attachIcon.classList.remove('d-none');
            }
            attachPreview?.classList.remove('d-none');
            attachBtn?.classList.add('has-file');
            input?.focus();
        }

        attachBtn?.addEventListener('click', () => { if (!isBusy) fileInput?.click(); });
        fileInput?.addEventListener('change', function() { if (this.files?.[0]) setAttachment(this.files[0]); });
        attachRemove?.addEventListener('click', clearAttachment);

        if (chatCol) {
            chatCol.addEventListener('dragover', (e) => { e.preventDefault(); chatCol.classList.add('is-dragover'); });
            chatCol.addEventListener('dragleave', () => chatCol.classList.remove('is-dragover'));
            chatCol.addEventListener('drop', (e) => {
                e.preventDefault();
                chatCol.classList.remove('is-dragover');
                if (!isBusy && e.dataTransfer?.files?.[0]) setAttachment(e.dataTransfer.files[0]);
            });
        }

        function autoResize() {
            if (!input) return;
            input.style.height = 'auto';
            input.style.height = Math.min(input.scrollHeight, 110) + 'px';
        }
        input?.addEventListener('input', autoResize);
        input?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                if (!isBusy) {
                    const q = input.value;
                    input.value = '';
                    autoResize();
                    sendQuestion(q);
                }
            }
        });

        function scrollBottom() {
            if (viewport) viewport.scrollTop = viewport.scrollHeight;
        }

        function setBusy(busy) {
            isBusy = busy;
            if (input) input.disabled = busy;
            if (attachBtn) attachBtn.disabled = busy;
            if (sendBtn) {
                sendBtn.disabled = busy;
                sendBtn.classList.toggle('d-none', busy);
            }
            if (stopBtn) stopBtn.classList.toggle('d-none', !busy);
            drawer.querySelectorAll('[data-cop-prompt]').forEach(b => { b.disabled = busy; });
        }

        function stopActive() {
            if (activeAbort) {
                try { activeAbort.abort(); } catch (e) {}
                activeAbort = null;
            }
            if (streamTimer) {
                clearTimeout(streamTimer);
                streamTimer = null;
            }
            setBusy(false);
        }
        stopBtn?.addEventListener('click', stopActive);

        function syncActiveBar() {
            const th = threadsCache.find(t => t.id === activeThreadId) || null;
            if (!th || !activeBar) {
                activeBar?.classList.add('d-none');
                return;
            }
            activeBar.classList.remove('d-none');
            if (activeCurrBadge) activeCurrBadge.textContent = th.currency;
            if (activeTitleEl) {
                activeTitleEl.textContent = th.title;
                activeTitleEl.classList.remove('d-none');
            }
            renameForm?.classList.add('d-none');
            if (pinBtn) pinBtn.classList.toggle('is-pinned', Boolean(th.is_pinned));
        }

        function startFreshChat(focus = true) {
            stopActive();
            activeThreadId = null;
            pendingDeleteId = null;
            if (feedEl) {
                feedEl.textContent = '';
                feedEl.classList.add('d-none');
            }
            welcomeEl?.classList.remove('d-none');
            syncActiveBar();
            renderThreads();
            if (window.innerWidth < 768) toggleChatsRail(false);
            if (focus) input?.focus();
        }
        newChatBtn?.addEventListener('click', () => startFreshChat(true));
        railNewBtn?.addEventListener('click', () => startFreshChat(true));

        renameBtn?.addEventListener('click', () => {
            const th = threadsCache.find(t => t.id === activeThreadId);
            if (!th || !renameForm || !renameInput) return;
            activeTitleEl?.classList.add('d-none');
            renameForm.classList.remove('d-none');
            renameInput.value = th.title;
            renameInput.focus();
            renameInput.select();
        });
        renameCancel?.addEventListener('click', () => {
            renameForm?.classList.add('d-none');
            activeTitleEl?.classList.remove('d-none');
        });
        renameForm?.addEventListener('submit', async (e) => {
            e.preventDefault();
            if (!activeThreadId || !renameInput) return;
            const title = renameInput.value.trim();
            if (title.length >= 2) await patchThread(activeThreadId, { title });
        });
        pinBtn?.addEventListener('click', async () => {
            if (activeThreadId) await patchThread(activeThreadId, { toggle_pin: '1' });
        });
        let delTimer = null;
        deleteBtn?.addEventListener('click', async function() {
            if (!activeThreadId) return;
            if (this.dataset.confirming === '1') {
                clearTimeout(delTimer);
                this.dataset.confirming = '';
                this.classList.remove('is-confirming');
                await deleteThread(activeThreadId);
            } else {
                this.dataset.confirming = '1';
                this.classList.add('is-confirming');
                delTimer = setTimeout(() => {
                    this.dataset.confirming = '';
                    this.classList.remove('is-confirming');
                }, 3000);
            }
        });

        function upsertThread(th) {
            if (!th || !th.id) return;
            const idx = threadsCache.findIndex(t => t.id === th.id);
            if (idx >= 0) threadsCache[idx] = th;
            else threadsCache.unshift(th);
            threadsCache.sort((a, b) => (Boolean(b.is_pinned) !== Boolean(a.is_pinned) ? (b.is_pinned ? 1 : -1) : b.id - a.id));
            renderThreads();
            syncActiveBar();
        }

        async function fetchThreads(curr) {
            try {
                const url = `${threadsUrl}?page_context=${encodeURIComponent(pageContext)}&currency=${encodeURIComponent(curr)}`;
                const resp = await fetch(url, { credentials: 'same-origin' });
                const ct = resp.headers.get('content-type') || '';
                if (!ct.includes('application/json')) return;
                const data = await resp.json();
                if (resp.ok && data.ok && data.currency === activeCurrency) {
                    threadsCache = Array.isArray(data.threads) ? data.threads : [];
                    renderThreads();
                    syncActiveBar();
                }
            } catch (e) {}
        }

        async function openThread(threadId) {
            if (!threadId || isBusy) return;
            stopActive();
            try {
                const resp = await fetch(`${threadBaseUrl}${encodeURIComponent(threadId)}/`, { credentials: 'same-origin' });
                const ct = resp.headers.get('content-type') || '';
                if (!ct.includes('application/json')) throw new Error('Session expired. Refresh and try again.');
                const data = await resp.json();
                if (!resp.ok || !data.ok) throw new Error(data.message || 'Could not open thread.');
                if (data.thread && data.thread.currency !== activeCurrency) return;

                activeThreadId = data.thread.id;
                upsertThread(data.thread);
                welcomeEl?.classList.add('d-none');
                if (feedEl) {
                    feedEl.textContent = '';
                    feedEl.classList.remove('d-none');
                    (data.messages || []).forEach(m => {
                        if (m.role === 'user') {
                            appendUserBubble(m.content, m.attachment || null);
                        } else {
                            const node = createAiBubble();
                            renderFormatted(node.body, m.content);
                        }
                    });
                }
                if (window.innerWidth < 768) toggleChatsRail(false);
                scrollBottom();
                input?.focus();
            } catch (err) {
                alert(err.message || 'Unable to load conversation.');
            }
        }

        async function patchThread(threadId, fields) {
            try {
                const resp = await fetch(`${threadBaseUrl}${encodeURIComponent(threadId)}/update/`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-CSRFToken': getCsrfToken() },
                    body: new URLSearchParams(fields).toString(),
                    credentials: 'same-origin',
                });
                const data = await resp.json();
                if (resp.ok && data.ok && data.thread) upsertThread(data.thread);
            } catch (e) {}
        }

        async function deleteThread(threadId) {
            try {
                const resp = await fetch(`${threadBaseUrl}${encodeURIComponent(threadId)}/delete/`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-CSRFToken': getCsrfToken() },
                    credentials: 'same-origin',
                });
                const data = await resp.json();
                if (resp.ok && data.ok) {
                    threadsCache = threadsCache.filter(t => t.id !== threadId);
                    if (activeThreadId === threadId) startFreshChat(false);
                    else renderThreads();
                }
            } catch (e) {}
        }

        function renderThreads() {
            if (threadCountEl) threadCountEl.textContent = String(threadsCache.length);
            if (!threadsListEl) return;
            threadsListEl.textContent = '';
            if (!threadsCache.length) {
                const empty = document.createElement('div');
                empty.style.cssText = 'text-align:center;padding:1.5rem 0.5rem;font-size:0.7rem;color:#64748B;';
                empty.textContent = `No saved ${pageLabel} (${activeCurrency}) chats yet.`;
                threadsListEl.appendChild(empty);
                return;
            }
            threadsCache.forEach(th => {
                const row = document.createElement('div');
                row.className = 'nb-cop-thread-row' + (th.id === activeThreadId ? ' is-active' : '');

                const openBtn = document.createElement('button');
                openBtn.type = 'button';
                openBtn.className = 'nb-cop-thread-open';
                openBtn.addEventListener('click', () => openThread(th.id));

                const tTitle = document.createElement('div');
                tTitle.className = 'nb-cop-thread-title';
                tTitle.textContent = (th.is_pinned ? '📌 ' : '') + th.title;
                const tMeta = document.createElement('div');
                tMeta.className = 'nb-cop-thread-meta';
                tMeta.textContent = th.updated_at;
                openBtn.appendChild(tTitle);
                openBtn.appendChild(tMeta);

                const pBtn = document.createElement('button');
                pBtn.type = 'button';
                pBtn.className = 'nb-cop-mini-btn' + (th.is_pinned ? ' is-pinned' : '');
                pBtn.title = th.is_pinned ? 'Unpin' : 'Pin';
                const pIco = document.createElement('i');
                pIco.className = 'fas fa-thumbtack';
                pBtn.appendChild(pIco);
                pBtn.addEventListener('click', (e) => { e.stopPropagation(); patchThread(th.id, { toggle_pin: '1' }); });

                const dBtn = document.createElement('button');
                dBtn.type = 'button';
                dBtn.className = 'nb-cop-mini-btn is-del' + (pendingDeleteId === th.id ? ' is-confirming' : '');
                dBtn.title = pendingDeleteId === th.id ? 'Click again to delete' : 'Delete';
                const dIco = document.createElement('i');
                dIco.className = pendingDeleteId === th.id ? 'fas fa-check' : 'fas fa-trash-alt';
                dBtn.appendChild(dIco);
                dBtn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    if (pendingDeleteId === th.id) {
                        pendingDeleteId = null;
                        deleteThread(th.id);
                    } else {
                        pendingDeleteId = th.id;
                        renderThreads();
                    }
                });

                row.appendChild(openBtn);
                row.appendChild(pBtn);
                row.appendChild(dBtn);
                threadsListEl.appendChild(row);
            });
        }

        function appendRichText(parent, text) {
            const re = /((?:GHS|USD|EUR|GBP|GH₵|\$|€|£)\s?-?\d[\d,]*(?:\.\d{1,2})?|[+-]?\d+(?:\.\d+)?%)/g;
            let last = 0;
            let m;
            while ((m = re.exec(text)) !== null) {
                if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
                const span = document.createElement('span');
                span.className = 'nb-cop-metric';
                span.textContent = m[0];
                parent.appendChild(span);
                last = m.index + m[0].length;
            }
            if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
        }

        function renderFormatted(el, rawText) {
            el.textContent = '';
            const lines = String(rawText || '').replace(/\r\n/g, '\n').split('\n');
            let ul = null;
            lines.forEach(line => {
                const t = line.trim();
                if (!t) { ul = null; return; }
                const bm = t.match(/^(?:•|-|\*|\d+\.)\s+(.*)$/);
                if (bm) {
                    if (!ul) {
                        ul = document.createElement('ul');
                        ul.className = 'nb-cop-list';
                        el.appendChild(ul);
                    }
                    const li = document.createElement('li');
                    appendRichText(li, bm[1]);
                    ul.appendChild(li);
                } else {
                    ul = null;
                    const p = document.createElement('p');
                    p.className = 'nb-cop-para';
                    appendRichText(p, t);
                    el.appendChild(p);
                }
            });
        }

        function appendUserBubble(text, attMeta = null) {
            if (!feedEl) return;
            welcomeEl?.classList.add('d-none');
            feedEl.classList.remove('d-none');
            const row = document.createElement('div');
            row.className = 'nb-cop-row is-user';
            const bub = document.createElement('div');
            bub.className = 'nb-cop-bubble is-user';
            if (attMeta && attMeta.name) {
                const chip = document.createElement('div');
                chip.className = 'nb-cop-file-chip';
                const ico = document.createElement('i');
                ico.className = attMeta.kind === 'IMAGE' ? 'fas fa-image' : (attMeta.kind === 'PDF' ? 'fas fa-file-pdf' : 'fas fa-file-excel');
                const lbl = document.createElement('span');
                lbl.textContent = attMeta.size_kb ? `${attMeta.name} (${attMeta.size_kb} KB)` : attMeta.name;
                chip.appendChild(ico);
                chip.appendChild(lbl);
                bub.appendChild(chip);
            }
            const body = document.createElement('div');
            body.textContent = text;
            bub.appendChild(body);
            row.appendChild(bub);
            feedEl.appendChild(row);
            scrollBottom();
        }

        function createAiBubble() {
            const row = document.createElement('div');
            row.className = 'nb-cop-row is-ai';
            const av = document.createElement('div');
            av.className = 'nb-cop-msg-av';
            const img = document.createElement('img');
            img.src = aiLogo;
            img.alt = 'AskNanaBill AI';
            img.onerror = function() { this.onerror = null; this.src = aiFallbackLogo; };
            av.appendChild(img);

            const bub = document.createElement('div');
            bub.className = 'nb-cop-bubble is-ai';
            const head = document.createElement('div');
            head.style.cssText = 'display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;';
            const name = document.createElement('span');
            name.style.cssText = 'font-size:0.68rem;font-weight:800;color:#F3D478;';
            name.textContent = 'AskNanaBill AI';
            head.appendChild(name);

            const body = document.createElement('div');
            bub.appendChild(head);
            bub.appendChild(body);
            row.appendChild(av);
            row.appendChild(bub);
            feedEl.appendChild(row);
            return { bub, head, body };
        }

        function streamAnswer(node, fullText) {
            return new Promise(resolve => {
                const tokens = String(fullText || '').match(/\S+\s*/g) || [String(fullText || '')];
                let idx = 0;
                let shown = '';
                function step() {
                    if (!isBusy) {
                        renderFormatted(node.body, shown || fullText);
                        resolve(shown || fullText);
                        return;
                    }
                    shown += tokens.slice(idx, idx + 3).join('');
                    idx += 3;
                    renderFormatted(node.body, shown);
                    scrollBottom();
                    if (idx >= tokens.length) {
                        streamTimer = null;
                        resolve(fullText);
                    } else {
                        streamTimer = setTimeout(step, 20);
                    }
                }
                step();
            });
        }

        async function sendQuestion(rawQ) {
            const typedQ = String(rawQ || '').trim();
            const fileObj = selectedFile;
            if ((!typedQ && !fileObj) || !form || isBusy) return;

            const attMeta = fileObj
                ? { name: fileObj.name, kind: detectKind(fileObj.name), size_kb: Math.max(1, Math.round(fileObj.size / 1024)) }
                : null;
            const displayQ = typedQ || `Please read and explain ${fileObj.name}`;
            const reqCurr = activeCurrency;

            appendUserBubble(displayQ, attMeta);
            clearAttachment();

            const aiNode = createAiBubble();
            const dots = document.createElement('span');
            dots.className = 'nb-cop-dots';
            for (let i = 0; i < 3; i++) dots.appendChild(document.createElement('span'));
            aiNode.body.appendChild(dots);
            scrollBottom();

            setBusy(true);
            const controller = new AbortController();
            activeAbort = controller;

            try {
                const fd = new FormData();
                fd.append('question', typedQ);
                fd.append('page_context', pageContext);
                fd.append('currency', reqCurr);
                if (activeThreadId) fd.append('thread_id', String(activeThreadId));
                if (fileObj) fd.append('attachment', fileObj);

                const resp = await fetch(askUrl, {
                    method: 'POST',
                    headers: { 'X-CSRFToken': getCsrfToken() },
                    body: fd,
                    credentials: 'same-origin',
                    signal: controller.signal,
                });
                const ct = resp.headers.get('content-type') || '';
                if (!ct.includes('application/json')) {
                    throw new Error(resp.status === 403 ? 'Session or security token expired. Please refresh the page.' : 'Temporary hiccup — please send again.');
                }
                const data = await resp.json();
                if (!resp.ok || !data.ok) throw new Error(data.message || 'Could not get a response right now.');
                if (reqCurr !== activeCurrency) return;

                if (data.thread && data.thread.id) {
                    activeThreadId = data.thread.id;
                    upsertThread(data.thread);
                }
                if (isBusy) {
                    const rendered = await streamAnswer(aiNode, data.answer);
                    const copyBtn = document.createElement('button');
                    copyBtn.type = 'button';
                    copyBtn.className = 'nb-cop-mini-btn';
                    copyBtn.title = 'Copy answer';
                    const cIco = document.createElement('i');
                    cIco.className = 'far fa-copy';
                    copyBtn.appendChild(cIco);
                    copyBtn.addEventListener('click', async () => {
                        try {
                            await navigator.clipboard.writeText(rendered);
                            cIco.className = 'fas fa-check';
                            setTimeout(() => { cIco.className = 'far fa-copy'; }, 1500);
                        } catch (e) {}
                    });
                    aiNode.head.appendChild(copyBtn);
                }
            } catch (err) {
                renderFormatted(aiNode.body, err && err.name === 'AbortError' ? 'Response stopped.' : (err.message || 'Unable to respond right now.'));
            } finally {
                activeAbort = null;
                setBusy(false);
                scrollBottom();
                input?.focus();
            }
        }

        form?.addEventListener('submit', (e) => {
            e.preventDefault();
            const q = input ? input.value : '';
            if (input) { input.value = ''; autoResize(); }
            sendQuestion(q);
        });

        drawer.querySelectorAll('[data-cop-prompt]').forEach(btn => {
            btn.addEventListener('click', () => sendQuestion(btn.dataset.copPrompt));
        });
        window.openNanaBillCopilot = () => setDrawerOpen(true);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', mountNanaBillCopilot);
    } else {
        mountNanaBillCopilot();
    }
})();