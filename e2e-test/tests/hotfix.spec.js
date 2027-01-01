// Regression at the actual workbench controls, with no production Pod or model.
const { test, expect } = require('@playwright/test');
const fs = require('node:fs');
const path = require('node:path');

test('reviewed hotfix prepares a fixed action, cancels safely, and shows verified run', async ({page}) => {
  const root = path.resolve(__dirname, '../..');
  const html = fs.readFileSync(path.join(root, 'static/index.html'), 'utf8');
  const fragment = html.slice(html.indexOf('<div class="panel" id="panel-hotfix">'),
    html.indexOf('<!-- JProfiler -->'));
  await page.setContent(fragment.replace('class="panel" id="panel-hotfix"', 'id="panel-hotfix"'));
  await page.addScriptTag({path:path.join(root, 'static/js/components/hotfix.js')});
  await page.addScriptTag({path:path.join(root, 'static/js/components/hotfix-changes.js')});
  await page.evaluate(() => {
    const target = {connection_id:'qa/orders/orders-1', cluster_name:'qa', namespace:'orders',
      pod_name:'orders-1', container_name:'app', java_pid:7};
    window.ConnectionWorkspace = {getDiagnosisContext:()=>({scope:{runtime_target:target}})};
    const backup = '1'.repeat(32), digest = 'a'.repeat(64);
    const record = {backup_id:backup, name:'qa.Demo', owner:1, created_at:'2027-01-01',
      identity:{pod_uid:'uid1', container:'app', pid:7}, loader:'abc1',
      candidate_sha256:digest, original_sha256:'b'.repeat(64),
      status:'approved', can_confirm:true, actions:[], timeline:[]};
    window.calls = [];
    window.fetch = async (url, options) => {
      const payload = options?.body ? JSON.parse(options.body) : null;
      window.calls.push({url, payload});
      const respond = data => ({ok:true, json:async()=>data});
      if (url.includes('changes?')) return respond({ok:true, changes:[record]});
      if (url.endsWith('/prepare')) return respond({ok:true, backup_id:backup, rollback:false,
        sha256:digest, session_id:'s1', action_id:'a1', class_file_path:'candidate/Demo.class'});
      if (url.endsWith('/redefine')) return respond({success:true, run_id:'run-1', event:{event_type:'evidence',status:'completed',session_id:'s1',action_id:'a1',run_id:'run-1',plan_step_id:'hotfix.redefine'}});
      if (url.endsWith('/changes') && payload.action === 'sync') {
        Object.assign(record, {status:'applied', run_id:'run-1', can_confirm:false, actions:['verify','regression'],
          timeline:[{status:'applied',actor:1,at:'2027-01-01',run_id:'run-1'}]});
        return respond({ok:true, backup_id:backup, status:'applied',run_id:'run-1'});
      }
      throw new Error('Unexpected request '+url);
    };
    // The component normally installs these handlers during page load.
    document.dispatchEvent(new Event('DOMContentLoaded'));
    syncHotfixTarget(hfContext(), true);
    document.getElementById('hfChanges').open = true;
  });
  const journal = page.locator('#hfChangeList');
  await journal.locator('details summary').click();
  const button = journal.getByText('准备执行并确认',{exact:true});
  await expect(button).toBeVisible();
  page.once('dialog', d => d.dismiss());
  await button.click();
  await expect(journal).toContainText('已取消，未提交执行');
  expect(await page.evaluate(()=>window.calls.filter(c=>c.url.endsWith('/redefine')).length)).toBe(0);
  page.once('dialog', d => d.accept());
  await button.click();
  await expect(journal).toContainText('执行完成 · 待复测');
  await expect(page.locator('#hfChangeStatus')).toContainText('真实执行记录 run-1');
  await expect(journal).toContainText('复测通过');
  const calls = await page.evaluate(()=>window.calls);
  expect(calls.filter(c=>c.url.endsWith('/redefine'))).toHaveLength(1);
  expect(calls.find(c=>c.url.endsWith('/redefine')).payload).toEqual({
    connection_id:'qa/orders/orders-1', backup_id:'1'.repeat(32), confirmed:true,
    session_id:'s1', action_id:'a1', class_file_path:'candidate/Demo.class',
  });
  expect(calls.find(c=>c.url.endsWith('/changes')).payload.action).toBe('sync');
});
