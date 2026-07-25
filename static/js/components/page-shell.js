/* Global intelligent diagnosis drawer with modal focus containment. */
class PageShell {
  constructor() { this.lastFocusedElement = null; this.backgroundNodes = []; this.focusHandler = this.trapFocus.bind(this); this.init(); }
  init() { this.renderHeader(); this.renderDiagnosisDrawer(); document.addEventListener('keydown', (event) => { if (event.key === 'Escape') this.closeDiagnosisDrawer(); }); }
  renderHeader() {
    if (document.getElementById('diagnosis-agent-entry') || document.getElementById('diagnosis-agent-top-entry')) return;
    const entry = document.createElement('button');
    entry.id = 'diagnosis-agent-entry'; entry.type = 'button'; entry.className = 'diagnosis-agent-entry'; entry.textContent = '智能诊断'; entry.setAttribute('aria-label', '打开智能诊断'); entry.addEventListener('click', () => this.openDiagnosisDrawer());
    (document.querySelector('.tb-right') || document.querySelector('.header-right') || document.querySelector('.topbar') || document.body).appendChild(entry);
  }
  renderDiagnosisDrawer() {
    if (document.getElementById('diagnosis-agent-drawer')) return;
    const scrim = document.createElement('div'); scrim.id = 'diagnosis-agent-scrim'; scrim.className = 'diagnosis-agent-scrim'; scrim.hidden = true; scrim.addEventListener('click', () => this.closeDiagnosisDrawer());
    const drawer = document.createElement('aside'); drawer.id = 'diagnosis-agent-drawer'; drawer.className = 'diagnosis-agent-drawer'; drawer.hidden = true; drawer.setAttribute('role', 'dialog'); drawer.setAttribute('aria-modal', 'true'); drawer.setAttribute('aria-label', '智能诊断工作台');
    const header = document.createElement('header'); header.className = 'diagnosis-agent-drawer-header'; const title = document.createElement('h2'); title.textContent = '智能诊断'; const close = document.createElement('button'); close.type = 'button'; close.className = 'diagnosis-agent-button'; close.textContent = '关闭'; close.setAttribute('aria-label', '关闭智能诊断'); close.addEventListener('click', () => this.closeDiagnosisDrawer()); header.append(title, close);
    const mount = document.createElement('div'); mount.id = 'diagnosisAgentDrawerMount'; drawer.append(header, mount); document.body.append(scrim, drawer);
  }
  focusable() { return Array.from(document.querySelectorAll('#diagnosis-agent-drawer button:not([disabled]), #diagnosis-agent-drawer input:not([disabled]), #diagnosis-agent-drawer select:not([disabled]), #diagnosis-agent-drawer textarea:not([disabled]), #diagnosis-agent-drawer [tabindex]:not([tabindex="-1"])')); }
  trapFocus(event) { const drawer = document.getElementById('diagnosis-agent-drawer'); if (!drawer || drawer.hidden) return; if (event.type === 'focusin' && !drawer.contains(event.target)) { const first = this.focusable()[0]; if (first) first.focus(); } if (event.type === 'keydown' && event.key === 'Tab') { const items = this.focusable(); if (!items.length) return; const first = items[0], last = items[items.length - 1]; if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); } else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); } } }
  setBackgroundDisabled(disabled) {
    const drawer = document.getElementById('diagnosis-agent-drawer');
    const scrim = document.getElementById('diagnosis-agent-scrim');
    if (disabled) {
      this.backgroundNodes = Array.from(document.body.children)
        .filter((node) => node !== drawer && node !== scrim && node.tagName !== 'SCRIPT')
        .map((node) => ({ node, inert: Boolean(node.inert), ariaHidden: node.getAttribute('aria-hidden') }));
      this.backgroundNodes.forEach((item) => { if ('inert' in item.node) item.node.inert = true; item.node.setAttribute('aria-hidden', 'true'); });
      return;
    }
    this.backgroundNodes.forEach((item) => {
      if ('inert' in item.node) item.node.inert = item.inert;
      if (item.ariaHidden === null) item.node.removeAttribute('aria-hidden'); else item.node.setAttribute('aria-hidden', item.ariaHidden);
    });
    this.backgroundNodes = [];
  }
  diagnosisContext(context) { if (context && typeof context === 'object' && Object.keys(context).length) return context; if (window.ConnectionWorkspace && typeof window.ConnectionWorkspace.getDiagnosisContext === 'function') return window.ConnectionWorkspace.getDiagnosisContext() || {}; return {}; }
  openDiagnosisDrawer(context) { const scrim = document.getElementById('diagnosis-agent-scrim'), drawer = document.getElementById('diagnosis-agent-drawer'); if (!scrim || !drawer) return; const resolvedContext = this.diagnosisContext(context); this.lastFocusedElement = document.activeElement; scrim.hidden = false; drawer.hidden = false; this.setBackgroundDisabled(true); document.addEventListener('focusin', this.focusHandler); document.addEventListener('keydown', this.focusHandler); if (window.DiagnosisAgentWorkbench && typeof window.DiagnosisAgentWorkbench.open === 'function') window.DiagnosisAgentWorkbench.open(resolvedContext); if (typeof window.renderDiagnosisAgentWorkbench === 'function') window.renderDiagnosisAgentWorkbench('diagnosisAgentDrawerMount', resolvedContext); const first = this.focusable()[0]; if (first) first.focus(); }
  closeDiagnosisDrawer() { const scrim = document.getElementById('diagnosis-agent-scrim'), drawer = document.getElementById('diagnosis-agent-drawer'); if (!drawer || drawer.hidden) return; scrim.hidden = true; drawer.hidden = true; document.removeEventListener('focusin', this.focusHandler); document.removeEventListener('keydown', this.focusHandler); this.setBackgroundDisabled(false); if (this.lastFocusedElement && this.lastFocusedElement.focus) this.lastFocusedElement.focus(); }
  toggleAIDrawer() { const drawer = document.getElementById('diagnosis-agent-drawer'); if (drawer && !drawer.hidden) this.closeDiagnosisDrawer(); else this.openDiagnosisDrawer(); }
}
document.addEventListener('DOMContentLoaded', function () { window.pageShell = new PageShell(); });
function toggleAIDrawer() { if (window.pageShell) window.pageShell.toggleAIDrawer(); }
