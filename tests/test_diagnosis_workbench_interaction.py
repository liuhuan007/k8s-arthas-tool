"""Diagnosis workbench interaction redesign: stepper progress, visible new-diagnosis feedback, process-first layout."""
import re
from pathlib import Path

from test_intelligent_diagnosis_workbench import ROOT, run_contract


AGENT = ROOT / "static/js/components/agent-chat.js"
STYLES = ROOT / "static/css/components/diagnosis.css"


def test_task_progress_is_a_horizontal_connected_stepper_with_accessible_state():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tagName) { this.tagName = String(tagName || '').toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.className = ''; this.disabled = false; this._text = ''; }
          get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
          set textContent(value) { this._text = String(value); this.children = []; }
          appendChild(child) { this.children.push(child); return child; }
          replaceChildren(...children) { this.children = children; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          removeAttribute(name) { delete this.attributes[name]; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
          focus() { this.focused = true; }
        }
        const classes = node => String(node.className || '').split(/\s+/).filter(Boolean);
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); (node.children || []).forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag), activeElement: null, body: new FakeNode('body') };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' };
        workbench.__test.reset({ scope });
        workbench.state.problem = 'CPU high';
        workbench.state.plan = { steps: [
          { action_id: 'action-thread', risk_level: 'low' },
          { action_id: 'action-profiler', risk_level: 'medium', requires_confirmation: true }
        ] };
        workbench.__test.addEvent({ sequence_no: 1, type: 'tool_start', action_id: 'action-thread', run_id: 'run-thread', payload: { run_id: 'run-thread' } });
        workbench.__test.addEvent({ sequence_no: 2, type: 'evidence', action_id: 'action-thread', payload: { evidence_id: 'ev-thread' } });
        workbench.__test.addEvent({ sequence_no: 3, type: 'need_confirmation', action_id: 'action-profiler', payload: { reason: 'CPU profiling can consume resources' } });

        const root = new FakeNode('div');
        workbench.__test.renderTaskProgress(root);
        const section = root.children[0];
        if (!classes(section).includes('diagnosis-agent-task-progress')) throw new Error('progress section was not rendered');
        if (section.getAttribute('role') !== 'status' || section.getAttribute('aria-live') !== 'polite' || section.getAttribute('aria-label') !== '诊断任务进度') throw new Error('progress live-region semantics were lost');
        if (!classes(section).includes('is-active')) throw new Error('in-progress diagnosis did not mark the stepper as active for the pulse animation');
        const list = walk(section, node => node.tagName === 'OL')[0];
        if (!list || !classes(list).includes('diagnosis-agent-task-stage-list')) throw new Error('stepper must be an ordered list');
        const items = list.children.filter(node => node.tagName === 'LI');
        const expected = [['analysis', true, false, '已完成'], ['plan', true, false, '已完成'], ['execution', true, false, '已完成'], ['confirmation', false, true, '待确认'], ['evidence', false, false, '待开始'], ['report', false, false, '待开始']];
        if (items.length !== 6) throw new Error('stepper must render exactly six stages');
        items.forEach((item, index) => {
          const [key, complete, current, status] = expected[index];
          const cls = classes(item);
          if (!cls.includes('diagnosis-agent-task-stage') || item.getAttribute('data-stage') !== key) throw new Error('stage ' + key + ' is missing its stable data-stage hook');
          if (cls.includes('is-complete') !== complete || cls.includes('is-current') !== current) throw new Error('stage ' + key + ' has wrong state classes: ' + cls.join(' '));
          if (item.getAttribute('aria-current') !== (current ? 'step' : null)) throw new Error('stage ' + key + ' must expose aria-current=step only on the current stage');
          const dot = item.children.find(node => classes(node).includes('diagnosis-agent-task-stage-dot'));
          const label = item.children.find(node => classes(node).includes('diagnosis-agent-task-stage-label'));
          if (!dot || !label) throw new Error('stage ' + key + ' must render a dot and a label block');
          if (complete && dot.textContent !== '✓') throw new Error('completed stage dot must show a check mark instead of the index');
          if (!complete && dot.textContent !== String(index + 1)) throw new Error('pending stage dot must show its ordinal');
          if (label.children[0].textContent !== workbench.__test.taskStages()[index].label) throw new Error('stage label text drifted from taskStages()');
          if (label.children[1].textContent !== status) throw new Error('stage status text drifted: ' + label.children[1].textContent);
        });
        if (walk(section, node => classes(node).includes('diagnosis-agent-task-stage-index')).length) throw new Error('legacy two-digit stage index chip must be replaced by the stepper dot');

        workbench.__test.reset({ scope });
        const idle = new FakeNode('div');
        workbench.__test.renderTaskProgress(idle);
        if (classes(idle.children[0]).includes('is-active')) throw new Error('idle diagnosis must not pulse');
        const idleItems = walk(idle, node => node.tagName === 'LI');
        if (!classes(idleItems[0]).includes('is-current') || idleItems.slice(1).some(node => classes(node).includes('is-current') || classes(node).includes('is-complete'))) throw new Error('idle diagnosis must start at the first stage');
        '''
    )


def test_new_diagnosis_gives_visible_feedback_and_guards_unfinished_diagnosis():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        let scrolled = [];
        // A small but DOM-faithful stub: parent-aware remove(), attribute-selector
        // querySelector(All) and classList, which the dialog and toast code rely on.
        const matches = (node, selector) => {
          const attr = selector.match(/^\[([a-zA-Z-]+)(?:="([^"]*)")?\]$/);
          if (attr) {
            const value = node.getAttribute && node.getAttribute(attr[1]);
            return value !== null && value !== undefined && (attr[2] === undefined || value === attr[2]);
          }
          return selector.startsWith('.') && classes(node).includes(selector.slice(1));
        };
        class FakeNode {
          constructor(tagName) { this.tagName = String(tagName || '').toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.className = ''; this.disabled = false; this._text = ''; this.isConnected = true; this.parentNode = null; }
          scrollIntoView(options) { scrolled.push({ target: this, options }); }
          get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
          set textContent(value) { this._text = String(value); this.children = []; }
          get classList() { const self = this; return { add(name) { if (!classes(self).includes(name)) self.className = (self.className + ' ' + name).trim(); }, contains(name) { return classes(self).includes(name); } }; }
          appendChild(child) { if (child.parentNode) child.parentNode.children = child.parentNode.children.filter(item => item !== child); child.parentNode = this; this.children.push(child); return child; }
          replaceChildren(...children) { this.children.forEach(child => { child.parentNode = null; }); this.children = []; children.forEach(child => this.appendChild(child)); }
          remove() { if (!this.parentNode) return; this.parentNode.children = this.parentNode.children.filter(child => child !== this); this.parentNode = null; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
          focus() { document.activeElement = this; }
          contains(node) { return this === node || this.children.some(child => child.contains && child.contains(node)); }
          querySelectorAll(selector) { return walk(this, node => node !== this && matches(node, selector)); }
          querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
          // Real DOM reflects element.title through getAttribute('title'); mirror that so the stub stays faithful.
          set title(value) { this.setAttribute('title', value); }
          get title() { return this.getAttribute('title'); }
        }
        const classes = node => String(node.className || '').split(/\s+/).filter(Boolean);
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); (node.children || []).forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: (fn) => { fn(); return 0; }, clearTimeout: () => {}, location: { search: '', hash: '' }, scrollTo: options => scrolled.push(options) };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag), activeElement: null, body: new FakeNode('body') };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' };
        const mount = new FakeNode('div');
        workbench.__test.reset({ scope });
        // Mount the way the application does so new-diagnosis can find the workbench to scroll and focus.
        window.renderDiagnosisAgentWorkbench(mount, { scope });

        // Idle diagnosis: new-diagnosis is immediate, scrolls to the workbench, focuses the composer, and shows a toast.
        const newButtons = walk(mount, node => node.tagName === 'BUTTON' && node.textContent === '新建诊断');
        if (newButtons.length < 2) throw new Error('header and scope new-diagnosis buttons must both exist');
        if (!newButtons[0].getAttribute('title')) throw new Error('new-diagnosis button must explain itself with a title');
        newButtons[0].handlers.click();
        if (!scrolled.length) throw new Error('new diagnosis did not scroll the workbench into view');
        if (document.activeElement && document.activeElement.getAttribute('data-agent-focus') !== 'problem') throw new Error('new diagnosis did not focus the problem composer');
        const toast = walk(document.body, node => classes(node).includes('diagnosis-agent-toast'))[0];
        if (!toast || !toast.textContent.includes('已新建诊断会话')) throw new Error('new diagnosis did not announce itself with a toast');
        if (toast.getAttribute('role') !== 'status') throw new Error('toast must be a polite live region');
        if (walk(document.body, node => classes(node).includes('diagnosis-agent-dialog-backdrop')).length) throw new Error('idle diagnosis must not ask for confirmation');

        // Unfinished diagnosis: new-diagnosis asks first and keeps the current session when cancelled.
        workbench.__test.reset({ scope });
        workbench.state.sessionId = 'session-1';
        workbench.state.problem = 'CPU high';
        workbench.state.plan = { steps: [{ action_id: 'action-profiler', risk_level: 'medium', requires_confirmation: true }] };
        workbench.__test.addEvent({ sequence_no: 1, type: 'need_confirmation', action_id: 'action-profiler', payload: { reason: 'CPU profiling can consume resources' } });
        const guarded = new FakeNode('div');
        workbench.__test.renderAgent(guarded);
        const guardedButton = walk(guarded, node => node.tagName === 'BUTTON' && node.textContent === '新建诊断')[0];
        guardedButton.focused = true;
        document.activeElement = guardedButton;
        guardedButton.handlers.click();
        const backdrop = walk(document.body, node => classes(node).includes('diagnosis-agent-dialog-backdrop'))[0];
        if (!backdrop) throw new Error('unfinished diagnosis must open a confirmation dialog before starting a new one');
        const dialog = walk(backdrop, node => classes(node).includes('diagnosis-agent-dialog'))[0];
        if (!dialog || dialog.getAttribute('role') !== 'dialog' || dialog.getAttribute('aria-modal') !== 'true') throw new Error('confirmation must be a modal dialog');
        if (!dialog.textContent.includes('当前诊断尚未完成')) throw new Error('dialog must explain why it is asking');
        if (workbench.state.sessionId !== 'session-1') throw new Error('opening the dialog must not reset the current session');
        const focusedAfterOpen = document.activeElement;
        if (!focusedAfterOpen || !backdrop.contains(focusedAfterOpen)) throw new Error('dialog must take focus when it opens');
        const cancel = walk(dialog, node => node.tagName === 'BUTTON' && node.textContent === '取消')[0];
        cancel.handlers.click();
        if (walk(document.body, node => classes(node).includes('diagnosis-agent-dialog-backdrop')).length) throw new Error('cancel must close the dialog');
        if (workbench.state.sessionId !== 'session-1' || !workbench.state.plan) throw new Error('cancel must keep the unfinished diagnosis untouched');
        if (document.activeElement !== guardedButton) throw new Error('closing the dialog must return focus to the new-diagnosis button');

        // Escape closes the dialog like cancel.
        guardedButton.handlers.click();
        const secondBackdrop = walk(document.body, node => classes(node).includes('diagnosis-agent-dialog-backdrop'))[0];
        secondBackdrop.handlers.keydown({ key: 'Escape', preventDefault: () => {}, stopPropagation: () => {} });
        if (walk(document.body, node => classes(node).includes('diagnosis-agent-dialog-backdrop')).length) throw new Error('Escape must close the confirmation dialog');
        if (workbench.state.sessionId !== 'session-1') throw new Error('Escape must keep the unfinished diagnosis untouched');

        // Confirm: the unfinished session is kept in history but the workbench resets and announces.
        guardedButton.handlers.click();
        const thirdDialog = walk(document.body, node => classes(node).includes('diagnosis-agent-dialog'))[0];
        const confirm = walk(thirdDialog, node => node.tagName === 'BUTTON' && node.textContent === '确定新建')[0];
        confirm.handlers.click();
        if (workbench.state.sessionId !== null || workbench.state.plan || workbench.state.problem) throw new Error('confirm must reset into a fresh diagnosis');
        if (!walk(document.body, node => classes(node).includes('diagnosis-agent-toast')).length) throw new Error('confirmed new diagnosis must still announce itself');

        // A finished or not-yet-started diagnosis never asks for confirmation.
        workbench.__test.reset({ scope });
        if (workbench.__test.diagnosisInProgress()) throw new Error('a diagnosis without a session is not in progress');
        workbench.state.sessionId = 'session-done';
        workbench.state.reportStatus = 'generated';
        if (workbench.__test.diagnosisInProgress()) throw new Error('a diagnosis with a generated report is not in progress');
        '''
    )


def test_workbench_layout_puts_the_process_first_and_collapses_secondary_panels():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tagName) { this.tagName = String(tagName || '').toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.className = ''; this.disabled = false; this._text = ''; this.open = false; }
          get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
          set textContent(value) { this._text = String(value); this.children = []; }
          appendChild(child) { this.children.push(child); return child; }
          replaceChildren(...children) { this.children = children; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          removeAttribute(name) { delete this.attributes[name]; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
          focus() {}
          set title(value) { this.setAttribute('title', value); }
          get title() { return this.getAttribute('title'); }
        }
        const classes = node => String(node.className || '').split(/\s+/).filter(Boolean);
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); (node.children || []).forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' }, scrollTo: () => {} };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag), activeElement: null, body: new FakeNode('body') };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' };
        workbench.__test.reset({ scope });
        const root = new FakeNode('div');
        workbench.__test.renderAgent(root);
        const app = walk(root, node => classes(node).includes('diagnosis-agent-workbench'))[0];
        const shell = walk(app, node => classes(node).includes('diagnosis-agent-shell'))[0];
        const body = walk(app, node => classes(node).includes('diagnosis-agent-body'))[0];
        const sidebar = walk(app, node => classes(node).includes('diagnosis-agent-sessions'))[0];
        if (!shell || !body || !sidebar) throw new Error('workbench must render the sidebar shell with a sessions column and a diagnosis body');
        if (walk(sidebar, node => classes(node).includes('diagnosis-agent-layout')).length) throw new Error('the diagnosis process must not render inside the sessions sidebar');
        const order = body.children.map(node => classes(node)[0] || '');
        const progressIndex = order.indexOf('diagnosis-agent-task-progress');
        const composerIndex = order.indexOf('diagnosis-agent-composer');
        const layoutIndex = order.indexOf('diagnosis-agent-layout');
        if ([progressIndex, composerIndex, layoutIndex].some(index => index < 0)) throw new Error('progress, composer, and layout must be direct children of the diagnosis body: ' + order.join(','));
        if (!(progressIndex < composerIndex && composerIndex < layoutIndex)) throw new Error('progress must sit directly above the composer and the process column');
        const scopeNode = walk(app, node => classes(node).includes('diagnosis-agent-scope'))[0];
        if (!scopeNode || scopeNode.tagName !== 'DETAILS') throw new Error('scope must stay a collapsible details element');
        if (scopeNode.open !== true) throw new Error('a new diagnosis without a stable scope must keep the scope form open');
        const header = walk(app, node => classes(node).includes('diagnosis-agent-workbench-header'))[0];
        if (!header) throw new Error('workbench header is missing');
        if (walk(header, node => classes(node).includes('diagnosis-agent-subtitle')).length) throw new Error('header subtitle must be folded into the title tooltip to keep the header on one row');
        const title = walk(header, node => classes(node).includes('diagnosis-agent-title'))[0];
        if (!title.getAttribute('title')) throw new Error('condensed header must keep the subtitle as a title tooltip');
        const actions = walk(header, node => classes(node).includes('diagnosis-agent-header-actions'))[0];
        const headerButtons = walk(actions, node => node.tagName === 'BUTTON');
        if (headerButtons.length !== 2) throw new Error('header actions must stay to the sidebar toggle + new diagnosis: ' + headerButtons.map(node => node.textContent).join('|'));
        const historyToggle = headerButtons[0];
        if (!classes(historyToggle).includes('diagnosis-agent-history-toggle') || historyToggle.getAttribute('aria-controls') !== 'diagnosis-agent-sessions-list' || historyToggle.getAttribute('aria-expanded') !== 'true') throw new Error('header history action must be the expanded sessions sidebar toggle');
        if (!classes(headerButtons[1]).includes('diagnosis-agent-new-diagnosis') || headerButtons[1].textContent !== '新建诊断') throw new Error('header second action must stay new diagnosis');
        workbench.state.sessionsCollapsed = true;
        const collapsedRoot = new FakeNode('div');
        workbench.__test.renderAgent(collapsedRoot);
        const collapsedHeader = walk(collapsedRoot, node => classes(node).includes('diagnosis-agent-workbench-header'))[0];
        const collapsedToggle = walk(collapsedHeader, node => classes(node).includes('diagnosis-agent-history-toggle'))[0];
        if (collapsedToggle.getAttribute('aria-expanded') !== 'false' || collapsedToggle.textContent !== '展开会话栏') throw new Error('collapsed sidebar must flip the header toggle to the expand state');
        workbench.state.sessionsCollapsed = false;

        // A bound (stable) scope collapses the form to a single summary row.
        workbench.__test.reset({ scope });
        workbench.state.stableScope = true;
        const bound = new FakeNode('div');
        workbench.__test.renderAgent(bound);
        const boundScope = walk(bound, node => classes(node).includes('diagnosis-agent-scope'))[0];
        if (boundScope.open !== false) throw new Error('a stable scope must collapse the scope form by default');
        if (!boundScope.children[0].textContent.includes(scope.cluster_name)) throw new Error('collapsed scope summary must still show the bound target');
        '''
    )


def test_stepper_layout_and_feedback_styles_are_token_driven_and_motion_safe():
    agent = AGENT.read_text(encoding="utf-8")
    styles = STYLES.read_text(encoding="utf-8")

    for token in (
        "diagnosis-agent-task-stage-dot",
        "diagnosis-agent-task-stage-label",
        "diagnosis-agent-task-progress",
        "aria-current",
        "diagnosis-agent-toast",
        "diagnosis-agent-dialog-backdrop",
        "diagnosis-agent-dialog",
        "当前诊断尚未完成",
        "已新建诊断会话",
        "确定新建",
        "diagnosisInProgress",
    ):
        assert token in agent, token

    def rule(selector):
        # Anchor on a line start so ".diagnosis-agent-results {" does not match the
        # nested ".diagnosis-agent-grid > .diagnosis-agent-results {" selector first.
        start = styles.index("\n" + selector) + 1
        return styles[start:styles.index("}", start)]

    stage_list = rule(".diagnosis-agent-task-stage-list {")
    assert "display: flex" in stage_list
    assert "grid-template-columns: repeat(4" not in stage_list
    progress = rule(".diagnosis-agent-task-progress {")
    assert "position: sticky" in progress
    stage_after = rule(".diagnosis-agent-task-stage::after {")
    assert "flex: 1 1 0" in stage_after
    assert "var(--diagnosis-agent-border-strong)" in stage_after
    assert "background: var(--diagnosis-agent-success)" in rule(".diagnosis-agent-task-stage.is-complete::after {")
    assert "var(--diagnosis-agent-accent)" in rule(".diagnosis-agent-task-stage.is-current::after {")
    assert "diagnosis-stage-pulse" in styles
    assert ".diagnosis-agent-task-progress.is-active .diagnosis-agent-task-stage.is-current .diagnosis-agent-task-stage-dot" in styles
    layout = rule(".diagnosis-agent-layout,\n.diagnosis-agent-grid {")
    assert "minmax(300px, 32%)" in layout
    assert "minmax(320px, 360px)" not in layout
    assert "scroll-padding-top" in styles
    results = rule(".diagnosis-agent-results {")
    assert "position: static" in results
    assert "max-height: none" in results
    # The pulse must be neutralised for users who prefer reduced motion, and the
    # overlay/toast are rendered outside the workbench so they need explicit coverage.
    reduced = styles[styles.index("@media (prefers-reduced-motion: reduce)"):]
    assert "animation-duration: .01ms !important" in reduced
    assert "diagnosis-agent-toast" in reduced
    assert "diagnosis-agent-dialog-backdrop" in reduced


def test_reconciliation_retry_sends_explicit_human_acknowledgement_and_renders_real_action_contract():
    run_contract(
        r'''
        (async () => {
        const fs = require('fs');
        const vm = require('vm');
        let posted = [];
        class FakeNode {
          constructor(tagName) { this.tagName = String(tagName || '').toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.className = ''; this.disabled = false; this._text = ''; }
          get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
          set textContent(value) { this._text = String(value); this.children = []; }
          appendChild(child) { this.children.push(child); return child; }
          replaceChildren(...children) { this.children = children; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
          focus() {}
          remove() {}
        }
        const classes = node => String(node.className || '').split(/\s+/).filter(Boolean);
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); (node.children || []).forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag), activeElement: null, body: new FakeNode('body') };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async (url, options) => {
          if (url.endsWith('/run')) posted.push(JSON.parse(options.body));
          return { ok: true, status: 200, json: async () => ({ run: { state: 'need_confirmation' }, events: [] }) };
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
        workbench.state.sessionId = 'session-1';
        workbench.__test.addEvent({ sequence_no: 1, type: 'need_action', action_id: 'act-1', payload: {
          reason_code: 'action_claim_reconciliation_required',
          action_required: { type: 'reconcile_task_center_run' }
        } });
        workbench.state.plan = { steps: [{ action_id: 'act-1', risk_level: 'low' }] };
        const root = new FakeNode('div');
        workbench.__test.renderPlan(root);
        if (!root.textContent.includes('人工核对')) throw new Error('reconciliation action was not rendered from payload.action_required');
        const review = walk(root, node => node.tagName === 'BUTTON' && node.textContent === '人工核对 Task Center 是否已启动')[0];
        if (!review) throw new Error('reconciliation review entry is missing');
        await review.handlers.click();
        if (posted.length) throw new Error('opening the review dialog must not retry automatically');
        const dialog = walk(document.body, node => node.tagName === 'BUTTON' && node.textContent === '已核对未启动，重试执行')[0];
        if (!dialog) throw new Error('explicit human acknowledgement retry button is missing');
        await dialog.handlers.click();
        const run = posted.find(item => item.trigger === 'retry_failed');
        if (!run || JSON.stringify(run.reconciliation) !== JSON.stringify({ action_id: 'act-1', outcome: 'not_started' })) throw new Error('retry did not send the governed reconciliation acknowledgement');
        if (posted.some(item => item.reconciliation && item.reconciliation.outcome !== 'not_started')) throw new Error('unsafe reconciliation outcome was sent');
        })().catch(error => { throw error; });
        '''
    )


def test_body_level_dialog_buttons_keep_their_accent_surface_outside_the_workbench():
    styles = STYLES.read_text(encoding="utf-8")

    def rule(selector):
        start = styles.index("\n" + selector) + 1
        return styles[start:styles.index("}", start)]

    primary = rule(".diagnosis-agent-primary {")
    # The dialog is appended to <body>, outside the workbench token block. A gradient that
    # references an unmapped token becomes invalid at computed-value time and the confirm
    # button silently renders transparent, so every painted token must be re-mapped on the
    # overlay host.
    consumed = {
        name
        for name in re.findall(r"var\((--diagnosis-agent-[a-z-]+)", primary)
        if name != "--diagnosis-agent-on-accent"
    }
    host = rule(".diagnosis-agent-toast,\n.diagnosis-agent-dialog-backdrop {")
    defined = set(re.findall(r"(--diagnosis-agent-[a-z-]+)\s*:", host))
    assert consumed, "primary button should still be token driven"
    assert consumed <= defined, sorted(consumed - defined)
