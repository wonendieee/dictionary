(function(root, factory) {
  var api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.TranslationProgress = api;
})(typeof window !== 'undefined' ? window : null, function() {
  var labels = {
    parsing: 'Parsing',
    pdfmath: 'PDF page processing',
    primary_validation: 'Primary artifact validation',
    fallback_translation: 'Text block translation',
    assembly: 'PDF assembly',
    final_validation: 'Final artifact validation',
    completed: 'Done'
  };

  function format(state) {
    var pct = Math.round((state.progress || 0) * 100);
    var label = labels[state.stage] || state.stage || state.status || 'Working';
    var counter = state.total > 0 ? ' ' + state.current + '/' + state.total : '';
    return label + counter + ' - ' + pct + '%';
  }

  function shouldReconnect(status) {
    return ['completed', 'failed', 'cancelled'].indexOf(status) === -1;
  }

  return {format: format, shouldReconnect: shouldReconnect};
});
