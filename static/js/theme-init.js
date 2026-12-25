(function () {
  try {
    if (localStorage.getItem('ops_ui_theme') === 'devops') {
      document.documentElement.setAttribute('data-ops-theme', 'devops');
    } else {
      document.documentElement.removeAttribute('data-ops-theme');
    }
  } catch (_) {}
})();
