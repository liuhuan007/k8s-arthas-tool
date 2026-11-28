(function () {
  const KEY = 'ops_ui_theme';
  const DEFAULT_THEME = 'apm';
  const VALID_THEMES = new Set(['apm', 'devops']);

  function normalizeTheme(theme) {
    return VALID_THEMES.has(theme) ? theme : DEFAULT_THEME;
  }

  function readTheme() {
    try {
      return normalizeTheme(localStorage.getItem(KEY) || DEFAULT_THEME);
    } catch (_) {
      return DEFAULT_THEME;
    }
  }

  function writeTheme(theme) {
    try {
      localStorage.setItem(KEY, theme);
    } catch (_) {}
  }

  function applyThemeToDocument(doc, theme) {
    if (!doc || !doc.documentElement) return;
    if (normalizeTheme(theme) === 'devops') {
      doc.documentElement.setAttribute('data-ops-theme', 'devops');
    } else {
      doc.documentElement.removeAttribute('data-ops-theme');
    }
  }

  function syncFrame(frame, theme) {
    if (!frame) return;
    const nextTheme = normalizeTheme(theme || readTheme());
    try {
      const targetDocument = frame.contentDocument;
      applyThemeToDocument(targetDocument, nextTheme);
      targetDocument?.querySelectorAll('iframe').forEach((childFrame) => syncFrame(childFrame, nextTheme));
    } catch (_) {}
    try {
      const target = new URL(frame.src || window.location.href, window.location.href);
      frame.contentWindow?.postMessage({ type: 'ops-ui-theme', theme: nextTheme }, target.origin);
    } catch (_) {}
  }

  function syncChildFrames(theme) {
    document.querySelectorAll('iframe').forEach((frame) => syncFrame(frame, theme));
  }

  function applyTheme(theme, options) {
    const nextTheme = normalizeTheme(theme);
    applyThemeToDocument(document, nextTheme);

    document.querySelectorAll('[data-theme-switcher]').forEach((control) => {
      if (control.value !== nextTheme) control.value = nextTheme;
    });

    if (!options || options.persist !== false) writeTheme(nextTheme);
    if (!options || options.broadcast !== false) syncChildFrames(nextTheme);
  }

  function initThemeSwitchers() {
    applyTheme(readTheme(), { persist: false });
    document.querySelectorAll('[data-theme-switcher]').forEach((control) => {
      control.addEventListener('change', () => applyTheme(control.value));
    });
    new MutationObserver((mutations) => {
      const hasFrame = mutations.some((mutation) => Array.from(mutation.addedNodes).some((node) =>
        node.nodeType === Node.ELEMENT_NODE && (node.matches('iframe') || node.querySelector('iframe'))
      ));
      if (hasFrame) syncChildFrames(readTheme());
    }).observe(document.documentElement, { childList: true, subtree: true });
  }

  window.addEventListener('storage', (event) => {
    if (event.key !== KEY) return;
    const nextTheme = normalizeTheme(event.newValue);
    applyTheme(nextTheme, { persist: false, broadcast: false });
    syncChildFrames(nextTheme);
  });

  window.addEventListener('message', (event) => {
    if (event.origin !== window.location.origin) return;
    if (event.data && event.data.type === 'ops-ui-theme') {
      const nextTheme = normalizeTheme(event.data.theme);
      applyTheme(nextTheme, { persist: false, broadcast: false });
      syncChildFrames(nextTheme);
    }
  });

  document.addEventListener('load', (event) => {
    if (event.target instanceof HTMLIFrameElement) syncFrame(event.target, readTheme());
  }, true);

  window.OpsTheme = {
    apply: applyTheme,
    current: readTheme,
    syncFrame,
    syncFrames: syncChildFrames,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initThemeSwitchers);
  } else {
    initThemeSwitchers();
  }
})();
