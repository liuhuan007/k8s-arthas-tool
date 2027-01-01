// Actual hotfix workbench controls with deterministic HTTP response fixtures.
const {test, expect} = require('@playwright/test');
const fs = require('node:fs');
const path = require('node:path');
const backup = '1'.repeat(32);
const digest = 'a'.repeat(64);
async function setup(page, fault, rollback = false) {
  const root = path.resolve(__dirname, '../..');
  const html = fs.readFileSync(path.join(root, 'static/index.html'), 'utf8');
  await page.setContent(html.slice(html.indexOf('<div class="panel" id="panel-hotfix">'),
    html.indexOf('<!-- JProfiler -->')).replace('class="panel" id="panel-hotfix"', 'id="panel-hotfix"'));
  await page.addScriptTag({path:path.join(root, 'static/js/components/hotfix.js')});
  await page.addScriptTag({path:path.join(root, 'static/js/components/hotfix-changes.js')});
  await page.evaluate(({backup,digest,fault,rollback}) => {
    const target = {connection_id:'qa/orders/orders-1', cluster_name:'qa', namespace:'orders',
      pod_name:'orders-1', container_name:'app', java_pid:7};
    window.ConnectionWorkspace = {getDiagnosisContext:()=>({scope:{runtime_target:target}})};
    const applied = rollback ? 'rolled_back' : 'applied';
    const expected = rollback ? 'b'.repeat(64) : digest;
    const record = {backup_id:backup, name:'qa.Demo', owner:1, created_at:'2027-01-01',
      identity:{pod_uid:'uid1', container:'app', pid:7}, loader:'abc1',
      candidate_sha256:digest, original_sha256:'b'.repeat(64),
      status:rollback?'rollback_approved':'approved', can_confirm:true, actions:[], timeline:[]};
    window.calls = [];
    window.fetch = async (url, options) => {
      const payload = options?.body ? JSON.parse(options.body) : null;
      window.calls.push({url, payload});
      const respond = data => ({ok:true, json:async()=>data});
      if (url.includes('changes?')) return respond({ok:true, changes:[record]});
      if (url.endsWith('/prepare')) return respond({ok:true, backup_id:backup, rollback,
        sha256:expected, session_id:fault==='prepare-missing'?'':'s1', action_id:'a1', class_file_path:'candidate/Demo.class'});
      if (url.endsWith('/redefine')) {
        if (fault === 'delayed') await new Promise(resolve=>window.finishRedefine=resolve);
        Object.assign(record,{status:rollback?'rolling_back':'executing',can_confirm:false,actions:['sync']});
        return respond({success:true, run_id:'run-1', event:{event_type:'evidence',status:'completed',
          session_id:'s1', action_id:fault==='event-action'?'other':'a1', run_id:'run-1', plan_step_id:'hotfix.redefine'}});
      }
      if (url.endsWith('/changes') && payload.action === 'sync') {
        if (fault !== 'journal-stale') Object.assign(record, {status:applied, run_id:'run-1', can_confirm:false,
          actions:rollback?['verify_rollback']:['verify'], timeline:[{status:applied,actor:1,at:'2027-01-01',run_id:'run-1'}]});
        return respond({ok:true, backup_id:fault==='receipt-backup'?'other':backup,
          status:fault==='receipt-status'?'executing':applied,run_id:fault==='receipt-run'?'other':'run-1'});
      }
      throw Error('unexpected '+url);
    };
    document.dispatchEvent(new Event('DOMContentLoaded'));
    syncHotfixTarget(hfContext(), true);
    document.getElementById('hfChanges').open = true;
  },{backup,digest,fault,rollback});
  await page.locator('#hfChangeList details summary').click();
  await expect(page.locator('#hfChangeList').getByText('准备执行并确认',{exact:true})).toBeVisible();
}
for (const fault of ['receipt-backup','receipt-status','receipt-run','journal-stale','event-action']) {
  test('never labels unbound or unverified execution successful: '+fault, async({page})=>{
    await setup(page,fault);
    page.once('dialog', d=>d.accept());
    await page.getByText('准备执行并确认',{exact:true}).click();
    await expect(page.locator('#hfChangeStatus')).toContainText('待核实',{timeout:1500});
    await expect(page.locator('#hfChangeStatus')).not.toContainText('真实执行记录');
    if (fault==='event-action') expect(await page.evaluate(()=>calls.filter(c=>c.payload?.action==='sync').length)).toBe(0);
  });
}
test('incomplete prepared action never opens execution confirmation', async({page})=>{
  await setup(page,'prepare-missing');
  let dialogs=0;
  page.on('dialog',async d=>{dialogs++;await d.accept();});
  await page.getByText('准备执行并确认',{exact:true}).click();
  await expect(page.locator('#hfChangeStatus')).toContainText('待核实',{timeout:1500});
  expect(dialogs).toBe(0);
  expect(await page.evaluate(()=>calls.filter(c=>c.url.endsWith('/redefine')).length)).toBe(0);
});
test('refresh while execution is outstanding cannot open another confirmation', async({page})=>{
  await setup(page,'delayed');
  page.once('dialog',d=>d.accept());
  await page.getByText('准备执行并确认',{exact:true}).click();
  await expect.poll(()=>page.evaluate(()=>typeof window.finishRedefine)).toBe('function');
  await page.locator('#hfReloadChanges').click();
  await expect(page.getByText('准备执行并确认',{exact:true})).toBeDisabled({timeout:1500});
  await page.evaluate(()=>finishRedefine());
  await expect(page.locator('#hfChangeList')).toContainText('执行结果待核实');
  expect(await page.evaluate(()=>calls.filter(c=>c.url.endsWith('/prepare')).length)).toBe(1);
  await page.locator('#hfChangeList details summary').click();
  await page.getByText('核对执行结果',{exact:true}).click();
  await expect(page.locator('#hfChangeStatus')).toContainText('真实执行记录 run-1');
  await expect(page.locator('#hfChangeList')).toContainText('执行完成 · 待复测');
  expect(await page.evaluate(()=>calls.filter(c=>c.url.endsWith('/redefine')).length)).toBe(1);
});
for (const rollback of [false,true]) {
  test('verified '+(rollback?'rollback':'execution')+' is linked to exact persisted run',async({page})=>{
    await setup(page,'ok',rollback);
    page.once('dialog',d=>d.accept());
    await page.getByText('准备执行并确认',{exact:true}).click();
    await expect(page.locator('#hfChangeStatus')).toContainText('真实执行记录 run-1');
    await expect(page.locator('#hfChangeList')).toContainText(rollback?'回滚完成 · 待复测':'执行完成 · 待复测');
  });
}
