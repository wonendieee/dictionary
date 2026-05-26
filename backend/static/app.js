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

    if (!uploadZone) { /* not on translate page */ } else { initTranslate(); }

    function initTranslate() {
        fetch('/api/v1/sources')
            .then(function(r) { return r.json(); })
            .then(function(data) {
                var tree = document.getElementById('source-tree');
                tree.innerHTML = '';
                data.sources.forEach(function(s) { buildSourceCheckbox(tree, s, 0); });
            });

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

    function buildSourceCheckbox(parent, source, depth) {
        var div = document.createElement('div');
        div.className = 'source-item';
        div.style.paddingLeft = (depth * 20) + 'px';
        var label = document.createElement('label');
        label.className = 'checkbox-label';
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.value = source.name;
        cb.checked = true;
        cb.setAttribute('data-source-name', source.name);
        label.appendChild(cb);
        label.appendChild(document.createTextNode(
            (source.display_name || source.name) + ' (' + source.term_count.toLocaleString() + ')'
        ));
        div.appendChild(label);
        parent.appendChild(div);
        if (source.children) {
            source.children.forEach(function(c) { buildSourceCheckbox(parent, c, depth + 1); });
        }
    }

    var selectedFile = null;
    function handleFile(file) {
        if (!file) return;
        var ext = file.name.split('.').pop().toLowerCase();
        if (['pdf', 'docx'].indexOf(ext) === -1) { alert('Only PDF and DOCX supported'); return; }
        selectedFile = file;
        filenameDisplay.textContent = file.name + ' (' + (file.size / 1024 / 1024).toFixed(1) + ' MB)';
        filenameDisplay.style.display = 'block';
        startBtn.disabled = false;
    }

    async function startTranslation() {
        if (!selectedFile) return;
        startBtn.disabled = true;
        progressSection.style.display = 'block';
        progressSection.innerHTML = '<div class="progress-bar"><div class="progress-fill" style="width:0%"></div></div><p class="progress-text">Uploading...</p>';

        var formData = new FormData();
        formData.append('file', selectedFile);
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

        var r = await fetch('/api/v1/translate', { method: 'POST', body: formData });
        var data = await r.json();

        if (data.status === 'completed') { showResult(data); }
        else if (data.status === 'processing') { subscribeProgress(data.job_id); }
        else { progressSection.innerHTML = '<p class="error">Translation failed to start</p>'; }
    }

    function subscribeProgress(jobId) {
        var evtSource = new EventSource('/api/v1/translate/' + jobId + '/progress');
        evtSource.addEventListener('progress', function(e) {
            var data = JSON.parse(e.data);
            var pct = Math.round(data.progress * 100);
            progressSection.innerHTML = '<div class="progress-bar"><div class="progress-fill" style="width:' + pct + '%"></div></div><p class="progress-text">' + pct + '% &mdash; ' + statusLabel(data.status) + '</p>';
        });
        evtSource.addEventListener('complete', function() {
            evtSource.close();
            fetch('/api/v1/translate/' + jobId).then(function(r) { return r.json(); }).then(showResult);
        });
        evtSource.addEventListener('error', function() {
            evtSource.close();
            progressSection.innerHTML = '<p class="error">Translation failed. Check history for details.</p>';
        });
    }

    function showResult(data) {
        progressSection.style.display = 'none';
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

    fetch('/api/v1/llm/config')
        .then(r => r.json())
        .then(cfg => {
            document.getElementById('provider').value = cfg.provider;
            document.getElementById('base_url').value = cfg.base_url;
            document.getElementById('model').value = cfg.model;
            var ks = document.getElementById('key_status');
            ks.textContent = cfg.api_key_set ? '(已设置)' : '(未设置)';
            ks.className = 'status-badge ' + (cfg.api_key_set ? 'ok' : 'warn');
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
