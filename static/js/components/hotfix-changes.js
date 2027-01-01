// Change review never substitutes for confirmation of a governed execution.
(() => {
  const statuses = {saved:'已备份', submitted:'待审核', approved:'审核通过 · 未执行',
    rejected:'已驳回', withdrawn:'已撤回', executing:'执行结果待核实', applied:'执行完成 · 待复测',
    verified:'人工复测通过', regressed:'人工复测异常', rollback_requested:'回滚待审核',
    rollback_approved:'回滚审核通过', rollback_rejected:'回滚已驳回', rolling_back:'回滚结果待核实',
    rolled_back:'回滚完成 · 待复测', rollback_verified:'回滚复测通过', rollback_issue:'回滚复测异常'};
  const labels = {submit:'提交审核', approve:'审核通过', reject:'驳回', withdraw:'撤回', restore:'恢复到工作台',
    sync:'核对执行结果', verify:'复测通过', regression:'记录异常', request_rollback:'申请回滚',
    approve_rollback:'同意回滚', reject_rollback:'驳回回滚', verify_rollback:'回滚复测通过', rollback_issue:'回滚仍异常',
    pending:'准备执行并确认'};
  let generation = 0;
  // Keep an in-flight operation locked even if the journal is reloaded or reopened.
  const busyChanges = new Set();
  const identifier = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value);
  const executionUnconfirmed = '执行结果待核实，请查看变更单和任务记录，勿重复执行';

  function add(parent, tag, text) {
    const el = document.createElement(tag);
    el.textContent = text;
    parent.append(el);
    return el;
  }

  function runDetail(parent, id, current) {
    if (!id || !/^[A-Za-z0-9_-]{1,128}$/.test(id) || typeof window.scViewRunDetail !== 'function') return;
    const button = add(parent, 'button', '查看任务详情');
    button.type = 'button';
    button.className = 'ib';
    button.setAttribute('aria-label', '查看任务详情 ' + id);
    button.onclick = async () => {
      if (!current() || button.disabled) return;
      button.disabled = true;
      try {
        await window.scViewRunDetail(id, current);
      } finally {
        button.disabled = false;
      }
    };
  }

  function entry(parent, label) {
    const wrapper = add(parent, 'label', label);
    wrapper.style.display = 'block';
    const field = add(wrapper, 'textarea', '');
    field.maxLength = 500;
    field.rows = 2;
    field.style.cssText = 'display:block;width:100%;box-sizing:border-box;background:var(--bg);color:var(--tx);border:1px solid var(--ln);padding:6px;border-radius:4px';
    return field;
  }

  async function load(message = '', proof = null) {
    syncHotfixTarget(hfContext());
    const state = _hfState, token = ++generation;
    const list = hfEl('hfChangeList'), status = hfEl('hfChangeStatus');
    list.replaceChildren();
    status.textContent = '正在读取变更单…';
    const current = () => {
      syncHotfixTarget(hfContext());
      return token === generation && state === _hfState && hfEl('hfChanges').open;
    };
    try {
      const resp = await fetch('/api/hotfix/changes?connection_id=' + encodeURIComponent(state.connectionId),
        {credentials:'include', cache:'no-store'});
      const data = await resp.json();
      if (!current()) return;
      if (!resp.ok || !data.ok) throw new Error(data.error || '读取失败');
      if (proof) {
        const matches = data.changes.filter(item => item.backup_id === proof.backup_id);
        const verified = matches.length === 1 && matches[0].status === proof.status &&
          matches[0].run_id === proof.run_id && matches[0].timeline?.some(
            event => event.status === proof.status && event.run_id === proof.run_id);
        status.textContent = verified ? '真实执行记录 ' + proof.run_id + ' · 请按计划复测业务' : executionUnconfirmed;
      } else {
        status.textContent = message || (data.changes.length ? '' : '暂无记录。备份运行中类后可提交审核。');
      }
      for (const item of data.changes) render(list, item, state, current);
    } catch (error) {
      if (current()) status.textContent = '无法读取变更单 · ' + error.message;
    }
  }

  function render(list, item, state, current) {
    const row = add(list, 'details', '');
    row.style.cssText = 'margin-top:8px;padding:10px;background:var(--bg);border:1px solid var(--ln);border-radius:6px;line-height:1.7';
    row.open = state.backupId === item.backup_id;
    const summary = add(row, 'summary', [statuses[item.status], item.name, item.created_at + ' UTC'].join(' · '));
    summary.style.cursor = 'pointer';
    const vm = item.identity;
    add(row, 'div', '变更单 ' + item.backup_id + ' · 申请人 #' + item.owner);
    add(row, 'div', 'Pod UID ' + vm.pod_uid + ' · ' + vm.container + ' · PID ' + vm.pid + ' · 加载器 ' + item.loader);
    add(row, 'div', '候选 SHA256 ' + item.candidate_sha256);
    add(row, 'div', '备份 SHA256 ' + item.original_sha256);
    if (item.execution && ['executing', 'rolling_back'].includes(item.status)) {
      const check = item.execution;
      add(row, 'div', check.message).setAttribute('role', 'status');
      add(row, 'div', ['会话 ' + check.session_id, '动作 ' + check.action_id,
        check.run_id && '任务 ' + check.run_id].filter(Boolean).join(' · '));
      if (check.can_view_run) runDetail(row, check.run_id, current);
    }
    if (item.reason) {
      add(row, 'div', '原因 · ' + item.reason);
      add(row, 'div', '验证计划 · ' + item.verification);
    }
    for (const event of item.timeline || []) {
      const text = [event.at + ' UTC', '#' + event.actor, statuses[event.status], event.comment,
        event.run_id && '运行 ' + event.run_id].filter(Boolean).join(' · ');
      const line = add(row, 'div', text);
      if (event.can_view_run) runDetail(line, event.run_id, current);
    }
    const fields = {};
    if (item.actions.includes('submit')) {
      fields.reason = entry(row, '变更原因');
      fields.verification = entry(row, '验证计划与回滚条件');
    } else if (item.actions.length && !item.actions.includes('sync')) {
      const hints = {withdraw:'撤回原因', verify:'复测请求、时段与结果', verify_rollback:'回滚复测请求与结果',
        request_rollback:'回滚原因及验证条件'};
      fields.comment = entry(row, hints[item.actions[0]] || '审核意见');
    }
    const actions = add(row, 'div', '');
    actions.style.cssText = 'display:flex;flex-wrap:wrap;gap:8px;margin:8px 0';
    const info = add(row, 'div', '');
    info.setAttribute('role', 'status');
    const busyKey = state.connectionId + ':' + item.backup_id;
    if (busyChanges.has(busyKey)) info.textContent = '操作仍在进行，请勿重复提交';
    const options = [...item.actions];
    if (item.can_confirm) options.push('pending');
    if (item.can_restore) options.push('restore');
    for (const action of options) {
      const btn = add(actions, 'button', labels[action]);
      btn.className = action === 'submit' ? 'ib primary' : 'ib';
      btn.type = 'button';
      btn.disabled = busyChanges.has(busyKey);
      btn.onclick = async () => {
        syncHotfixTarget(hfContext());
        if (!current() || busyChanges.has(busyKey)) return;
        const version = state.version;
        const payload = {connection_id:state.connectionId, backup_id:item.backup_id, action};
        if (action === 'restore') {
          if ((state.hasUnsavedChanges || state.compiledClass || state.uploadedFile) &&
              !confirm('恢复将替换工作台中的当前文件和未保存的编辑，继续吗？')) return;
        } else {
          for (const [key, field] of Object.entries(fields)) {
            if (!field.value.trim()) {
              info.textContent = '请填写完整信息';
              field.focus();
              return;
            }
            payload[key] = field.value.trim();
          }
        }
        busyChanges.add(busyKey);
        let reloaded = false;
        const reload = (...args) => {
          reloaded = true;
          busyChanges.delete(busyKey);
          return load(...args);
        };
        for (const button of actions.children) button.disabled = true;
        info.textContent = '正在核对变更单…';
        try {
          if (action === 'pending') {
            const input = {connection_id:state.connectionId, backup_id:item.backup_id};
            const lookup = await fetch('/api/hotfix/prepare', {method:'POST', credentials:'include',
              headers:{'Content-Type':'application/json'}, body:JSON.stringify(input)});
            const pending = await lookup.json();
            if (!current() || !hfCurrent(state, version)) return;
            if (!lookup.ok || !pending.ok) throw new Error(pending.error || '无法准备待确认动作');
            const rollback = item.status === 'rollback_approved';
            const expected = rollback ? item.original_sha256 : item.candidate_sha256;
            if (pending.sha256 !== expected || pending.rollback !== rollback || pending.backup_id !== item.backup_id ||
                !identifier(pending.session_id) || !identifier(pending.action_id) ||
                typeof pending.class_file_path !== 'string' || !pending.class_file_path.endsWith('.class'))
              return reload('准备结果待核实 · 动作与已审核文件不一致，未执行');
            const prompt = [rollback ? '确认回滚到备份字节码？' : '确认执行已审核的热更新？',
              state.connectionId, item.name, '容器 ' + vm.container + ' · PID ' + vm.pid + ' · 加载器 ' + item.loader,
              'Pod UID ' + vm.pod_uid, 'SHA256 ' + expected, '动作 ' + pending.action_id,
              '将改变运行中的类。中断后请核对执行结果，勿重复提交。'].join('\n');
            if (!confirm(prompt)) {
              info.textContent = '已取消，未提交执行';
              return;
            }
            const result = await fetch('/api/hotfix/redefine', {method:'POST', credentials:'include',
              headers:{'Content-Type':'application/json'}, body:JSON.stringify({...input, confirmed:true,
                session_id:pending.session_id, action_id:pending.action_id, class_file_path:pending.class_file_path})});
            const reply = await result.json();
            if (!current()) return;
            const event = reply.event;
            if (result.ok && reply.success === true && event?.event_type === 'evidence' &&
                event.status === 'completed' && event.session_id === pending.session_id &&
                event.action_id === pending.action_id && event.plan_step_id === 'hotfix.redefine' &&
                identifier(reply.run_id) && event.run_id === reply.run_id) {
              const synced = await fetch('/api/hotfix/changes', {method:'POST', credentials:'include',
                headers:{'Content-Type':'application/json'}, body:JSON.stringify({...input, action:'sync'})});
              const receipt = await synced.json();
              if (!current()) return;
              const expectedStatus = rollback ? 'rolled_back' : 'applied';
              if (synced.ok && receipt.ok === true && receipt.backup_id === item.backup_id &&
                  receipt.status === expectedStatus && receipt.run_id === reply.run_id)
                return reload('', {backup_id:item.backup_id, status:expectedStatus, run_id:reply.run_id});
            }
            return reload(executionUnconfirmed);
          }
          const resp = await fetch('/api/hotfix/changes', {method:'POST', credentials:'include',
            headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
          const data = await resp.json();
          if (!current()) return;
          if (!resp.ok || !data.ok || data.backup_id !== item.backup_id) throw new Error(data.error || '请刷新核实');
          if (action === 'sync') {
            const expectedStatus = item.status === 'rolling_back' ? 'rolled_back' : 'applied';
            if (data.status !== expectedStatus || !identifier(data.run_id)) return reload(executionUnconfirmed);
            return reload('', {backup_id:item.backup_id, status:expectedStatus, run_id:data.run_id});
          }
          if (action !== 'restore') return reload(statuses[data.status] + ' · ' + item.name);
          if (!hfCurrent(state, version)) return;
          syncHotfixTarget(hfContext(), true);
          hfCandidate({class_file:data.class_file_path, sha256:data.artifact_sha256, class_name:item.name, class_loader:item.loader});
          _hfState.original = data.original;
          _hfState.backupId = item.backup_id;
          await hotfixRedefine();
        } catch (error) {
          if (!current()) return;
          if (action === 'sync' || action === 'pending') return reload(executionUnconfirmed + ' · ' + error.message);
          info.textContent = '操作未确认 · ' + error.message;
        } finally {
          busyChanges.delete(busyKey);
          for (const button of actions.children) button.disabled = false;
          // Refreshing mid-operation invalidates the old UI callback, not the request.
          if (!reloaded && !current() && state.key === _hfState.key && hfEl('hfChanges').open)
            load('操作已返回，请核对最新变更单');
        }
      };
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    hfEl('hfReloadChanges').onclick = () => load();
    hfEl('hfChanges').ontoggle = event => {
      if (event.target.open) load();
      else generation++;
    };
  });
})();
