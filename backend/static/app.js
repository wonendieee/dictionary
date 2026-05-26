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
