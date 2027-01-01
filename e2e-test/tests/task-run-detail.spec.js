const { test, expect } = require('@playwright/test');
const path = require('node:path');

const artifact = id => ({id:'artifact-1',name:id+'-output.txt',size:128,
  download_url:'/api/tasks/runs/'+id+'/artifacts/artifact-1/download'});
const logs = id => ({run:{id,task_name:'Task '+id,status:'success',exit_code:0,
  stdout:'stdout '+id,result:{artifacts:[artifact(id)]}}});
const listing = id => ({ok:true,run_id:id,artifacts:[artifact(id)]});
const modal = page => page.locator('.sc-run-detail-overlay');
async function setup(page) {
  await page.setContent('<div id="panel-task-center"></div>');
  await page.evaluate(()=>{
    window.requests=[];
    window.alertMessages=[];
    window.alert=message=>window.alertMessages.push(message);
    window.safeGet=(url)=>new Promise((resolve,reject)=>{
      window.requests.push({url,resolve,reject});
    });
    window.scopeCurrent=true;
  });
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/components/task-center.js')});
}
async function open(page,id,guard=false) {
  await page.evaluate(({id,guard})=>{window.scViewRunDetail(id,guard?()=>window.scopeCurrent:undefined);},{id,guard});
}
async function respond(page,url,data,fail=false) {
  await expect.poll(()=>page.evaluate(url=>window.requests.filter(r=>r.url===url&&!r.done).length,url)).toBeGreaterThan(0);
  await page.evaluate(({url,data,fail})=>{
    const request=window.requests.find(r=>r.url===url&&!r.done);
    request.done=true;
    if (fail) request.reject(new Error(data)); else request.resolve(data);
  },{url,data,fail});
}
const logURL=id=>'/tasks/runs/'+id+'/logs';
const artifactsURL=id=>'/tasks/runs/'+id+'/artifacts';

test('latest Run B remains the only dialog when Run A returns late',async({page})=>{
  await setup(page); await open(page,'A'); await respond(page,logURL('A'),logs('A'));
  await open(page,'B'); await respond(page,logURL('B'),logs('B'));
  await respond(page,artifactsURL('B'),listing('B'));
  await expect(modal(page)).toContainText('Task B');
  await respond(page,artifactsURL('A'),listing('A'));
  await page.waitForTimeout(75);
  await expect(modal(page)).toHaveCount(1,{timeout:1200});
  await expect(modal(page)).toContainText('Task B');
  await expect(modal(page)).not.toContainText('Task A');
});
test('wrong log run ID is rejected before reading artifact list',async({page})=>{
  await setup(page); await open(page,'A'); await respond(page,logURL('A'),logs('B'));
  await page.waitForTimeout(75);
  expect(await page.evaluate(()=>window.requests.map(r=>r.url))).toEqual([logURL('A')]);
  await expect(modal(page)).toContainText('运行记录与所选 Run 不匹配');
  await expect(modal(page)).not.toContainText('Task B');
});
test('artifact response with a different Run ID displays no download',async({page})=>{
  await setup(page); await open(page,'A'); await respond(page,logURL('A'),logs('A'));
  await respond(page,artifactsURL('A'),listing('B'));
  await expect(modal(page)).toContainText('产物清单与所选 Run 不匹配');
  await expect(modal(page).locator('a.sc-artifact-download')).toHaveCount(0);
  await expect(modal(page)).not.toContainText('B-output.txt');
});
test('artifact denial is unknown, not a stale downloadable snapshot or empty success',async({page})=>{
  await setup(page); await open(page,'A'); await respond(page,logURL('A'),logs('A'));
  await respond(page,artifactsURL('A'),'无权限',true);
  await expect(modal(page)).toContainText('无权限');
  await expect(modal(page).locator('a.sc-artifact-download')).toHaveCount(0,{timeout:1200});
  await expect(modal(page).locator('.sc-artifacts-count')).toHaveText('—');
  await expect(modal(page)).not.toContainText('暂无运行产物');
});
test('artifact href cannot refer to a different Run or non-download endpoint',async({page})=>{
  await setup(page); await open(page,'A'); await respond(page,logURL('A'),logs('A'));
  await respond(page,artifactsURL('A'),{ok:true,run_id:'A',artifacts:[
    artifact('B'),{id:'artifact-2',name:'wrong-endpoint',download_url:'/api/tasks/runs/A/logs/download'},
    {id:'artifact-3',name:'valid',download_url:'/api/tasks/runs/A/artifacts/artifact-3/download'},
  ]});
  await expect(modal(page).locator('a.sc-artifact-download')).toHaveCount(1,{timeout:1200});
  await expect(modal(page).locator('a.sc-artifact-download')).toHaveAttribute('href','/api/tasks/runs/A/artifacts/artifact-3/download');
});
test('close during load prevents delayed results from opening again',async({page})=>{
  await setup(page); await open(page,'A');
  await expect(modal(page)).toContainText('正在加载',{timeout:1200});
  await modal(page).getByRole('button',{name:'关闭'}).click();
  await respond(page,logURL('A'),logs('A'));
  await page.waitForTimeout(75);
  await expect(modal(page)).toHaveCount(0);
  expect(await page.evaluate(()=>window.requests.map(r=>r.url))).toEqual([logURL('A')]);
});
test('caller scope invalidation removes only its own pending dialog',async({page})=>{
  await setup(page); await open(page,'A',true); await respond(page,logURL('A'),logs('A'));
  await page.evaluate(()=>window.scopeCurrent=false);
  await respond(page,artifactsURL('A'),listing('A'));
  await page.waitForTimeout(75);
  await expect(modal(page)).toHaveCount(0);
});
test('verified same Run details and artifact download remain usable',async({page})=>{
  await setup(page); await open(page,'A'); await respond(page,logURL('A'),logs('A'));
  await respond(page,artifactsURL('A'),listing('A'));
  await expect(modal(page)).toContainText('stdout A');
  await expect(modal(page).locator('a.sc-artifact-download')).toHaveAttribute('href',artifact('A').download_url);
  await modal(page).getByRole('button',{name:'关闭'}).click();
  await expect(modal(page)).toHaveCount(0);
});
