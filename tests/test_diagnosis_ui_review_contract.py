from pathlib import Path
import shutil
import subprocess
import textwrap


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

if NODE is None:
    raise RuntimeError(
        "node is required to execute frontend contract scripts; "
        "install node or make it available on PATH"
    )


def run_contract(script):
    result = subprocess.run(
        [NODE, "-e", textwrap.dedent(script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_report_status_is_whitelisted_before_class_and_text_rendering():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const escapeHtml = value => String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        class FakeNode {
          constructor(tag) {
            this.tagName = String(tag || '').toUpperCase();
            this.children = [];
            this.attributes = {};
            this.handlers = {};
            this.className = '';
            this._text = '';
            this._innerHTML = '';
            this.classList = { add: name => { this.className = (this.className + ' ' + name).trim(); } };
          }
          get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
          set textContent(value) { this._text = String(value); this.children = []; this._innerHTML = ''; }
          get innerHTML() { return this._innerHTML || escapeHtml(this._text); }
          set innerHTML(value) { this._innerHTML = String(value); }
          appendChild(child) { this.children.push(child); return child; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          addEventListener(name, handler) { this.handlers[name] = handler; }
          scrollIntoView() {}
        }
        const find = (node, predicate) => {
          if (predicate(node)) return node;
          for (const child of node.children || []) {
            const match = find(child, predicate);
            if (match) return match;
          }
          return null;
        };
        global.window = {};
        global.document = {
          getElementById: () => null,
          createElement: tag => new FakeNode(tag),
          createElementNS: (_, tag) => new FakeNode(tag),
          createTextNode: value => ({ textContent: String(value), children: [] })
        };
        global.navigator = {};
        vm.runInThisContext(fs.readFileSync('static/js/components/diagnosis-report.js', 'utf8'));

        const injected = 'failed\" onclick=\"alert(1)';
        const legacy = new FakeNode('div');
        window.diagReportShow({ status: injected, message: 'safe text' }, null, legacy);
        if (!legacy.innerHTML.includes('status-unknown') || !legacy.innerHTML.includes('未知')) throw new Error('legacy report did not downgrade unknown status');
        if (legacy.innerHTML.includes(injected) || legacy.innerHTML.includes('status-failed&quot;')) throw new Error('status was interpolated into legacy HTML');

        const markup = '<img src=x onerror=alert(1)>';
        const scenario = new FakeNode('div');
        window.diagReportShow({
          status: 'success',
          render_mode: 'scenario',
          completed_steps: markup,
          total_steps: markup,
          steps: [{ step_order: markup, desc: 'safe step', success: true }]
        }, null, scenario);
        if (scenario.innerHTML.includes(markup) || scenario.innerHTML.includes('<img')) throw new Error('legacy report interpolated untrusted progress or step order');
        if (!scenario.innerHTML.includes('&lt;img')) throw new Error('legacy report did not escape progress or step order');

        const agent = new FakeNode('div');
        window.renderAgentReport(agent, { status: injected }, [], {});
        const status = find(agent, node => String(node.className).includes('diagnosis-agent-status'));
        if (!status || !String(status.className).includes('diagnosis-agent-status-unknown') || status.textContent !== '报告状态未知') throw new Error('agent report did not use the unknown status whitelist entry');
        if (String(status.className).includes('onclick') || status.textContent.includes(injected)) throw new Error('agent status leaked untrusted status data');

        const prior = {session_id:'s',plan_id:'p',report_id:'r1',version:1,status:'generated',
          missing_evidence:['cpu_profile','thread_stacks','gc_summary'],
          evidence_refs:[{evidence_type:'thread_stacks',status:'success',evidence_id:'old'}]};
        const current = {...prior,report_id:'r4',version:4,missing_evidence:['jvm_overview'],
          evidence_refs:[...prior.evidence_refs,{evidence_type:'cpu_profile',status:'failed',evidence_id:'bad'},
            {evidence_type:'gc_summary',status:'success',evidence_id:'gc'}]};
        let selected;
        window.renderAgentReport(agent,current,[current,{...prior,version:3,plan_id:'other',missing_evidence:[]},
          {...prior,version:2,session_id:'other',missing_evidence:[]},prior],{onEvidenceSelect:id=>selected=id});
        for (const expected of ['版本 1 → 4','待核对 · CPU 采样','待核对 · 线程栈','新增缺口 · JVM 概览']) {
          if (!agent.textContent.includes(expected)) throw new Error(agent.textContent);
        }
        find(agent,node=>node.tagName==='BUTTON' && node.textContent.includes('已补齐 · GC 摘要')).handlers.click();
        if (selected !== 'gc') throw new Error('incorrect evidence link');

        const gaps = {...current, missing_evidence:['cpu_profile','gc_summary','gc_summary','thread_stacks']};
        window.renderAgentReport(agent,gaps,[gaps],{gapGuide:(_,type)=>({
          description:type,priority:{cpu_profile:100,thread_stacks:1,gc_summary:null}[type],
          reason:'check ' + type,inspect:type==='gc_summary'?()=>{ selected='existing'; }:null,locate:()=>{}
        })});
        const sorted = find(agent,node=>node.className.includes('diagnosis-agent-report-missing'));
        const rows = sorted.children.filter(node=>node.className==='diagnosis-agent-gap');
        if (rows.length!==3 || !rows[0].textContent.includes('优先核对 · check thread_stacks') ||
            !rows[1].textContent.includes('CPU 采样')) throw new Error(sorted.textContent);
        find(rows[2],node=>node.tagName==='BUTTON' && node.textContent.includes('查看已有证据')).handlers.click();
        if (selected !== 'existing' || rows[2].textContent.includes('定位采集步骤')) throw new Error('duplicate collection offered');


        '''
    )


def test_report_server_links_reject_javascript_data_vbscript_and_controls():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const escapeHtml = value => String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        class FakeNode {
          constructor() { this.classList = { add: () => {} }; this._text = ''; this._innerHTML = ''; }
          get textContent() { return this._text; }
          set textContent(value) { this._text = String(value); this._innerHTML = ''; }
          get innerHTML() { return this._innerHTML || escapeHtml(this._text); }
          set innerHTML(value) { this._innerHTML = String(value); }
          scrollIntoView() {}
        }
        global.window = {};
        global.document = { getElementById: () => null, createElement: () => new FakeNode() };
        global.navigator = {};
        vm.runInThisContext(fs.readFileSync('static/js/components/diagnosis-report.js', 'utf8'));
        const render = url => {
          const container = new FakeNode();
          window.diagReportShow({ status: 'success', render_mode: 'file_link', structured_data: url }, null, container);
          return container.innerHTML;
        };
        ['https://example.test/report.html', 'http://example.test/report.html', '/api/files/report', './report.html', '../report.html'].forEach(url => {
          if (!render(url).includes('href=')) throw new Error('allowed report URL was rejected: ' + url);
        });
        ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,unsafe', 'vbscript:msgbox(1)', 'blob:https://example.test/id', '//evil.test/report', '/safe\njavascript:alert(1)', '\u0000/api/file'].forEach(url => {
          const html = render(url);
          if (html.includes('href=') || html.toLowerCase().includes('javascript:') || html.toLowerCase().includes('vbscript:')) throw new Error('unsafe report URL was accepted: ' + JSON.stringify(url));
        });
        '''
    )


def test_terminal_action_state_ignores_late_pending_until_plan_revision_changes():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
        const plan = { plan_id: 'plan-cpu', version: 1, steps: [{ action_id: 'action-profiler', requires_confirmation: true }] };
        workbench.__test.applyPlanResponse({ plan, pending_confirmation: { action_id: 'action-profiler', reason: 'confirm' } });
        workbench.__test.addEvent({ type: 'evidence', action_id: 'action-profiler', run_id: 'run-1', payload: { run_id: 'run-1' } });
        if (workbench.__test.actionStatus('action-profiler').state !== 'terminal') throw new Error('terminal action setup failed');
        workbench.__test.addEvent({ type: 'need_confirmation', action_id: 'action-profiler', payload: { reason: 'late confirmation' } });
        workbench.__test.addEvent({ type: 'need_action', action_id: 'action-profiler', payload: { reason: 'late action' } });
        if (workbench.__test.actionStatus('action-profiler').state !== 'terminal' || workbench.__test.pendingConfirmation('action-profiler')) throw new Error('late pending event reversed terminal action state');
        workbench.__test.applyPlanResponse({ plan, pending_confirmation: { action_id: 'action-profiler', reason: 'same plan retry' } });
        if (workbench.__test.actionStatus('action-profiler').state !== 'terminal') throw new Error('same plan revision reset terminal action state');
        workbench.__test.applyPlanResponse({ plan: { plan_id: 'plan-cpu', version: 2, steps: plan.steps }, pending_confirmation: { action_id: 'action-profiler', reason: 'new plan retry' } });
        if (workbench.__test.actionStatus('action-profiler').state !== 'pending') throw new Error('new plan revision did not reset action state');
        '''
    )


def test_every_result_tab_controls_an_existing_persistent_tabpanel():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tag) {
            this.tagName = String(tag || '').toUpperCase();
            this.children = [];
            this.attributes = {};
            this.handlers = {};
            this.className = '';
            this.id = '';
            this.hidden = false;
            this.disabled = false;
            this._text = '';
          }
          get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
          set textContent(value) { this._text = String(value); this.children = []; }
          appendChild(child) { this.children.push(child); return child; }
          setAttribute(name, value) { this.attributes[name] = String(value); if (name === 'id') this.id = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          removeAttribute(name) { delete this.attributes[name]; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
        }
        const walk = (node, predicate, found = []) => {
          if (predicate(node)) found.push(node);
          (node.children || []).forEach(child => walk(child, predicate, found));
          return found;
        };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag) };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
        const root = new FakeNode('div');
        workbench.__test.renderResults(root);
        const tabs = walk(root, node => node.getAttribute && node.getAttribute('role') === 'tab');
        const panels = walk(root, node => node.getAttribute && node.getAttribute('role') === 'tabpanel');
        if (tabs.length !== 4 || panels.length !== 4) throw new Error('all tabs and persistent panels were not rendered');
        tabs.forEach(tab => {
          const controls = tab.getAttribute('aria-controls');
          const panel = panels.find(item => item.id === controls);
          if (!controls || !panel) throw new Error('tab aria-controls does not resolve: ' + controls);
          if (panel.getAttribute('aria-labelledby') !== tab.id) throw new Error('tabpanel label does not resolve back to tab');
          const selected = tab.getAttribute('aria-selected') === 'true';
          if (panel.hidden === selected) throw new Error('tabpanel hidden state does not match tab selection');
        });
        '''
    )
