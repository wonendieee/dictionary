// Keyboard shortcuts for review workflow
document.addEventListener('keydown', function(e) {
    // Don't trigger shortcuts when typing in text fields
    if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;

    switch(e.key.toLowerCase()) {
        case 'a':
            // Approve: find and click the approve button
            const approveBtn = document.querySelector('.btn-success');
            if (approveBtn && approveBtn.type === 'submit') {
                approveBtn.click();
            }
            break;
        case 'r':
            // Go back to review list
            window.location.href = '/review';
            break;
        case 'arrowright':
            // Next term
            const nextLink = document.querySelector('.detail-nav a:last-child');
            if (nextLink && nextLink.textContent.includes('Next')) {
                window.location.href = nextLink.href;
            }
            break;
        case 'arrowleft':
            // Prev term
            const prevLink = document.querySelector('.detail-nav a:first-child');
            if (prevLink && prevLink.textContent.includes('Prev')) {
                window.location.href = prevLink.href;
            }
            break;
    }
});

// Auto-focus translation textarea on detail page
const textarea = document.getElementById('translation');
if (textarea) {
    textarea.focus();
    // Place cursor at end
    textarea.setSelectionRange(textarea.value.length, textarea.value.length);
}

// ── Scroll position preservation for back-navigation ──
(function () {
    // Restore scroll position after navigating back
    var saved = sessionStorage.getItem('scrollPos');
    if (saved !== null) {
        window.scrollTo(0, parseInt(saved, 10));
        sessionStorage.removeItem('scrollPos');
    }

    // Save scroll position before leaving the page
    window.addEventListener('beforeunload', function () {
        sessionStorage.setItem('scrollPos', window.scrollY);
    });

    // Highlight the last-reviewed entry on the list page
    var lastId = sessionStorage.getItem('lastReviewId');
    if (lastId) {
        var row = document.querySelector('[data-entry-id="' + lastId + '"]');
        if (row) {
            row.scrollIntoView({ block: 'center' });
            row.style.background = '#fff3e0';
            setTimeout(function () { row.style.background = ''; }, 2500);
        }
        sessionStorage.removeItem('lastReviewId');
    }

    // On detail page: save current entry ID so we can find it when coming back
    var detailSpan = document.querySelector('.detail-nav span');
    if (detailSpan && detailSpan.textContent.startsWith('#')) {
        var entryId = detailSpan.textContent.replace('#', '');
        sessionStorage.setItem('lastReviewId', entryId);
    }
})();

// ── Translation Page ──
(function() {
    var uploadZone = document.getElementById('upload-zone');
    var fileInput = document.getElementById('file-input');
    var filenameDisplay = document.getElementById('filename-display');
    var startBtn = document.getElementById('start-btn');
    var progressSection = document.getElementById('progress-section');
    var resultSection = document.getElementById('result-section');
    var logContainer = null;

    if (!uploadZone) { /* not on translate page */ } else { initTranslate(); }

    function initTranslate() {
        fetch('/api/v1/sources')
            .then(function(r) { return r.json(); })
            .then(function(data) {
                var tree = document.getElementById('source-tree');
                tree.innerHTML = '';
                data.sources.forEach(function(s) { buildSourceCheckbox(tree, s, 0, ''); });
            });

        document.getElementById('source-tree').addEventListener('change', function(e) {
            var cb = e.target;
            if (cb.type !== 'checkbox') return;
            var fullName = cb.value;
            if (cb.hasAttribute('data-has-children')) {
                var children = document.querySelectorAll('#source-tree input[data-parent="' + fullName + '"]');
                children.forEach(function(child) { child.checked = cb.checked; });
            }
            var parentName = cb.getAttribute('data-parent');
            if (parentName) {
                var siblings = document.querySelectorAll('#source-tree input[data-parent="' + parentName + '"]');
                var allChecked = true;
                siblings.forEach(function(sib) { if (!sib.checked) allChecked = false; });
                var parentCb = document.querySelector('#source-tree input[value="' + parentName + '"]');
                if (parentCb) parentCb.checked = allChecked;
            }
        });

        fetch('/api/v1/llm/config')
            .then(function(r) { return r.json(); })
            .then(function(cfg) {
                document.getElementById('current-model').textContent = cfg.provider + ' / ' + cfg.model;
            })
            .catch(function() {
                document.getElementById('current-model').textContent = '(not configured)';
            });

        uploadZone.addEventListener('click', function() { fileInput.click(); });
        uploadZone.addEventListener('dragover', function(e) { e.preventDefault(); uploadZone.classList.add('drag-over'); });
        uploadZone.addEventListener('dragleave', function() { uploadZone.classList.remove('drag-over'); });
        uploadZone.addEventListener('drop', function(e) {
            e.preventDefault();
            uploadZone.classList.remove('drag-over');
            handleFile(e.dataTransfer.files[0]);
        });
        fileInput.addEventListener('change', function() { handleFile(fileInput.files[0]); });
        startBtn.addEventListener('click', startTranslation);
    }

    function buildSourceCheckbox(parent, source, depth, parentPrefix) {
        var div = document.createElement('div');
        div.className = 'source-item';
        div.style.paddingLeft = (depth * 20) + 'px';
        var label = document.createElement('label');
        label.className = 'checkbox-label';
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        var fullName = parentPrefix ? parentPrefix + '/' + source.name : source.name;
        cb.value = fullName;
        cb.checked = true;
        cb.setAttribute('data-source-name', source.name);
        if (parentPrefix) cb.setAttribute('data-parent', parentPrefix);
        if (source.children && source.children.length > 0) cb.setAttribute('data-has-children', '1');
        label.appendChild(cb);
        label.appendChild(document.createTextNode(
            (source.display_name || source.name) + ' (' + source.term_count.toLocaleString() + ')'
        ));
        div.appendChild(label);
        parent.appendChild(div);
        if (source.children) {
            source.children.forEach(function(c) { buildSourceCheckbox(parent, c, depth + 1, fullName); });
        }
    }

    var currentJobId = null;

    function showPreview(text, pageCount) {
        var previewBody = document.getElementById('preview-body');
        var pageInfo = document.getElementById('preview-page-info');
        if (pageCount) pageInfo.textContent = pageCount + ' pages';
        if (text) {
            previewBody.innerHTML = '<pre class="preview-text">' + escapeHtml(text) + '</pre>';
        }
    }

    function escapeHtml(str) {
        var div = document.createElement('div');
        div.textContent = str;
        return div.innerHTML;
    }

    async function handleFile(file) {
        if (!file) return;
        var ext = file.name.split('.').pop().toLowerCase();
        if (['pdf', 'docx'].indexOf(ext) === -1) { alert('Only PDF and DOCX supported'); return; }

        filenameDisplay.textContent = file.name + ' (' + (file.size / 1024 / 1024).toFixed(1) + ' MB) — Uploading...';
        filenameDisplay.style.display = 'block';
        startBtn.disabled = true;

        var formData = new FormData();
        formData.append('file', file);

        var r = await fetch('/api/v1/translate', { method: 'POST', body: formData });
        var data = await r.json();

        if (data.job_id) {
            currentJobId = data.job_id;
            filenameDisplay.textContent = file.name + ' (' + (file.size / 1024 / 1024).toFixed(1) + ' MB) — Ready';
            if (data.text_preview) showPreview(data.text_preview, data.page_count);
            startBtn.disabled = false;
            resultSection.style.display = 'none';
            progressSection.style.display = 'none';
        } else {
            filenameDisplay.textContent = file.name + ' — Upload failed';
        }
    }

    async function startTranslation() {
        if (!currentJobId) return;
        startBtn.disabled = true;
        progressSection.style.display = 'block';
        resultSection.style.display = 'none';
        progressSection.innerHTML =
            '<div class="progress-bar"><div class="progress-fill" style="width:0%"></div></div>' +
            '<p class="progress-text">Starting...</p>' +
            '<div class="progress-log" id="progress-log"></div>';
        logContainer = document.getElementById('progress-log');

        var formData = new FormData();
        formData.append('source_lang', document.getElementById('lang-dir').value === 'en2zh' ? 'English' : 'Simplified Chinese');
        formData.append('target_lang', document.getElementById('lang-dir').value === 'en2zh' ? 'Simplified Chinese' : 'English');

        var glossarySources = [];
        document.querySelectorAll('#source-tree input:checked').forEach(function(cb) {
            glossarySources.push(cb.value);
        });
        formData.append('glossary_sources', JSON.stringify(glossarySources));

        var outputFormats = [];
        if (document.getElementById('fmt-original').checked) outputFormats.push('original');
        if (document.getElementById('fmt-bilingual').checked) outputFormats.push('bilingual');
        formData.append('output_formats', JSON.stringify(outputFormats));

        var fontEl = document.getElementById('translation-font');
        if (fontEl) formData.append('translation_font', fontEl.value);

        var r = await fetch('/api/v1/translate/' + currentJobId + '/start', { method: 'POST', body: formData });
        var data = await r.json();

        if (data.status === 'completed') {
            showResult(data);
        } else if (data.status === 'processing') {
            subscribeProgress(currentJobId);
        } else {
            progressSection.innerHTML = '<p class="error">Translation failed to start</p>';
        }
    }

    function appendLog(msg) {
        if (logContainer) {
            var line = document.createElement('div');
            line.className = 'log-line';
            line.textContent = msg;
            logContainer.appendChild(line);
            logContainer.scrollTop = logContainer.scrollHeight;
        }
    }

    function subscribeProgress(jobId) {
        var evtSource = new EventSource('/api/v1/translate/' + jobId + '/progress');
        evtSource.addEventListener('progress', function(e) {
            var d = JSON.parse(e.data);
            var pct = Math.round(d.progress * 100);
            var fill = progressSection.querySelector('.progress-fill');
            if (fill) fill.style.width = pct + '%';
            var text = progressSection.querySelector('.progress-text');
            if (text) text.textContent = pct + '% — ' + statusLabel(d.status);
        });
        evtSource.addEventListener('log', function(e) {
            var d = JSON.parse(e.data);
            appendLog(d.msg);
        });
        evtSource.addEventListener('complete', function() {
            evtSource.close();
            fetch('/api/v1/translate/' + jobId).then(function(r) { return r.json(); }).then(function(data) {
                if (data.text_preview) showPreview(data.text_preview);
                appendLog('Done!');
                showResult(data);
            });
        });
        evtSource.addEventListener('error', function() {
            evtSource.close();
            appendLog('ERROR: Translation failed');
            progressSection.innerHTML += '<p class="error">Translation failed. Check history for details.</p>';
        });
    }

    function showResult(data) {
        resultSection.style.display = 'block';
        resultSection.innerHTML =
            '<h2>Translation Complete</h2>' +
            '<table class="stats-table"><tr><td>Terms Matched</td><td>' + data.total_terms_matched + '</td></tr>' +
            '<tr><td>LLM Tokens</td><td>' + (data.llm_tokens_used || 0).toLocaleString() + '</td></tr></table>' +
            '<div class="download-links">' +
            (data.downloads.original ? '<a href="' + data.downloads.original + '" class="btn btn-primary">Download Original Layout</a> ' : '') +
            (data.downloads.bilingual ? '<a href="' + data.downloads.bilingual + '" class="btn">Download Bilingual</a>' : '') +
            '</div>';
    }

    function statusLabel(s) {
        var map = {pending:'Waiting', parsing:'Parsing', translating:'Translating', assembling:'Assembling', completed:'Done'};
        return map[s] || s;
    }
})();

// ── Settings Page ──
document.addEventListener('DOMContentLoaded', function() {
    if (!document.getElementById('provider')) return;

    var modelLists = {
        deepseek: ['deepseek-chat', 'deepseek-v4-flash', 'deepseek-reasoner'],
        openai: ['gpt-4o-mini', 'gpt-4o', 'gpt-4.1', 'gpt-4.1-mini', 'gpt-4.1-nano', 'o4-mini', 'o3'],
        anthropic: ['claude-opus-4-7', 'claude-sonnet-4-6', 'claude-haiku-4-5'],
        ollama: ['qwen2.5:7b', 'llama3.2', 'mistral', 'gemma3'],
    };

    function populateModels(provider) {
        var datalist = document.getElementById('model-list');
        datalist.innerHTML = '';
        var models = modelLists[provider] || [];
        models.forEach(function(m) {
            var opt = document.createElement('option');
            opt.value = m;
            datalist.appendChild(opt);
        });
    }

    fetch('/api/v1/llm/config')
        .then(r => r.json())
        .then(cfg => {
            document.getElementById('provider').value = cfg.provider;
            document.getElementById('base_url').value = cfg.base_url;
            document.getElementById('model').value = cfg.model;
            var ks = document.getElementById('key_status');
            ks.textContent = cfg.api_key_set ? '(已设置)' : '(未设置)';
            ks.className = 'status-badge ' + (cfg.api_key_set ? 'ok' : 'warn');
            populateModels(cfg.provider);
        });

    document.getElementById('provider').addEventListener('change', function() {
        populateModels(this.value);
    });

    document.getElementById('save-btn').addEventListener('click', async () => {
        var body = {
            provider: document.getElementById('provider').value,
            base_url: document.getElementById('base_url').value,
            model: document.getElementById('model').value,
            temperature: parseFloat(document.getElementById('temperature').value),
            max_tokens: parseInt(document.getElementById('max_tokens').value),
        };
        var r = await fetch('/api/v1/llm/config', {
            method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        var result = document.getElementById('test-result');
        result.style.display = 'block';
        result.textContent = r.ok ? '设置已保存' : '保存失败';
        result.className = 'test-result ' + (r.ok ? 'success' : 'error');
    });

    document.getElementById('test-btn').addEventListener('click', async () => {
        var result = document.getElementById('test-result');
        result.style.display = 'block';
        result.textContent = '测试中...';
        var r = await fetch('/api/v1/llm/test', {method: 'POST'});
        var data = await r.json();
        result.textContent = r.ok ? '连接成功: ' + data.message : '连接失败: ' + (data.detail || '');
        result.className = 'test-result ' + (r.ok ? 'success' : 'error');
    });
});
