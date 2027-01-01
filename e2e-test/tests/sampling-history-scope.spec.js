const { test, expect } = require('@playwright/test');
const path = require('node:path');

const tasks = [
  {id:'a-run', status:'completed', has_file:true, file_name:'a.collapsed', created_at:'2027-01-01T12:00:00Z',
    config:{cluster:'qa', namespace:'ns', pod:'pod-a', mode:'profiler', event:'cpu', duration:30}},
  {id:'b-run', status:'completed', has_file:true, file_name:'b.collapsed', created_at:'2027-01-01T12:01:00Z',
    config:{cluster:'qa', namespace:'ns', pod:'pod-b', mode:'profiler', event:'cpu', duration:30}},
];
async function setup(page) {
  await page.setContent('<div data-history-host="workspace"><span data-history-role="count-profiler">0</span><div id="history"></div></div>');
  await page.evaluate(() => {
    window.API = '/api';
    window._connections = [
      {id:'a',cluster_name:'qa',namespace:'ns',pod_name:'pod-a'},
      {id:'b',cluster_name:'qa',namespace:'ns',pod_name:'pod-b'},
    ];
    window.requests = [];
    window.fetch = (url, options) => new Promise(resolve => {
      window.requests.push({url, signal:options.signal, finish:(payload, status) => {
        resolve({ok:status>=200&&status<300, status, json:async()=>payload});
      }});
    });
  });
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/components/sampling-history.js')});
}
async function mount(page, id) {
  await page.evaluate(id => { SamplingHistory.mount(document.querySelector('#history'), {mode:'inline',connectionId:id}); }, id);
}
async function finish(page, index, payload=tasks, status=200) {
  await page.evaluate(({index,payload,status}) => window.requests[index].finish(payload,status),{index,payload,status});
}
const rows = page => page.locator('.sh-row');
test('switching Pod clears old rows immediately, even before next response',async ({page})=>{
  await setup(page); await mount(page,'a'); await finish(page,0);
  await expect(rows(page)).toHaveCount(1);
  await expect(rows(page)).toContainText('pod-a');
  await mount(page,'b');
  await expect(rows(page)).toHaveCount(0,{timeout:1200});
  await finish(page,1);
  await expect(rows(page)).toContainText('pod-b');
});
test('old response cannot replace a newer result or count',async ({page})=>{
  await setup(page); await mount(page,'a'); await mount(page,'b');
  await finish(page,1);
  await expect(rows(page)).toContainText('pod-b');
  await finish(page,0,[]);
  await page.waitForTimeout(75);
  await expect(rows(page)).toContainText('pod-b',{timeout:1200});
  await expect(page.locator('[data-history-role="count-profiler"]')).toHaveText('1');
});
test('unknown connection fails closed rather than displaying global tasks',async ({page})=>{
  await setup(page); await mount(page,'missing');
  if (await page.evaluate(()=>window.requests.length)) await finish(page,0);
  await expect(rows(page)).toHaveCount(0,{timeout:1200});
  await expect(page.locator('#history')).toContainText('连接已失效');
});
test('HTTP denial cannot be mistaken for task data; retry recovers only current Pod',async ({page})=>{
  await setup(page); await mount(page,'a'); await finish(page,0,tasks,403);
  await expect(rows(page)).toHaveCount(0,{timeout:1200});
  await expect(page.locator('#history')).toContainText('无权查看采样历史');
  await page.getByRole('button',{name:'重试'}).click();
  await finish(page,1);
  await expect(rows(page)).toContainText('pod-a');
});
test('destroy invalidates pending request and a later mount uses its own result',async ({page})=>{
  await setup(page); await mount(page,'a');
  await page.evaluate(()=>SamplingHistory.destroy());
  await mount(page,'b'); await finish(page,1);
  await expect(rows(page)).toContainText('pod-b');
  await finish(page,0,[]);
  await page.waitForTimeout(75);
  await expect(rows(page)).toContainText('pod-b',{timeout:1200});
});
test('global view remains available when explicitly chosen',async ({page})=>{
  await setup(page);
  await page.evaluate(()=>{SamplingHistory.mount('#history',{mode:'global'});});
  await finish(page,0);
  await expect(rows(page)).toHaveCount(2);
});
test('connection removed during fetch does not expose global results',async ({page})=>{
  await setup(page); await mount(page,'a');
  await page.evaluate(()=>window._connections=[]);
  await finish(page,0);
  await expect(rows(page)).toHaveCount(0,{timeout:1200});
  await expect(page.locator('#history')).toContainText('连接已失效');
});
test('late failure is ignored and previous requests are aborted',async ({page})=>{
  await setup(page); await mount(page,'a'); await mount(page,'b');
  await finish(page,1);
  await expect(rows(page)).toContainText('pod-b');
  await finish(page,0,{},403);
  await page.waitForTimeout(75);
  await expect(rows(page)).toContainText('pod-b',{timeout:1200});
  expect(await page.evaluate(()=>window.requests[0].signal?.aborted)).toBe(true);
});
test('workspace store notifications keep the checked scope and refresh on target change',async ({page})=>{
  await setup(page);
  await page.setContent('<div id="wsEmpty"></div><div id="wsContent"><div id="wsTabs"></div><div id="wsBody"></div></div>');
  await page.evaluate(()=>{
    let focus = {id:'a',cluster:'qa',namespace:'ns',pod:'pod-a',container:'app',
      level:'pod',state:'connected',tab:'history'};
    let callback;
    window._currentConnId='a';
    window.ConnectionStore={
      subscribe:fn=>{callback=fn;},
      getFocusId:()=>focus.id,getFocusConnection:()=>focus,
      getState:()=>({currentConnId:focus.id,connState:'pod_connected'}),
      setState:()=>{},
      updateConnection:(_,fields)=>Object.assign(focus,fields),
    };
    window.setWorkspaceHistoryHost=host=>{window.__workspaceHistoryHost=host;};
    window.clearWorkspaceHistoryHost=()=>{
      if(window.__workspaceHistoryHost) SamplingHistory.destroy();
      window.__workspaceHistoryHost=null;
    };
    window.loadPfHistory=()=>{
      const host=window.__workspaceHistoryHost;
      const checked=host.querySelector('[data-history-role="filter-checkbox"]').checked;
      return SamplingHistory.mount(host.querySelector('[data-history-role="panel-profiler"]'),{
        mode:checked?'inline':'global',connectionId:checked?window._currentConnId:null,
      });
    };
    window.loadHistory=()=>{window.updateHistoryFilterLabel();return window.loadPfHistory();};
    window.toggleHistoryConnFilter=window.loadPfHistory;
    window.updateHistoryFilterLabel=()=>{window.__workspaceHistoryHost.querySelector('[data-history-role="filter-label"]').style.display='flex';};
    window.notifyStore=()=>callback();
    window.switchFixtureTarget=()=>{
      focus={...focus,id:'b',pod:'pod-b'};
      window._currentConnId='b';
      callback();
    };
  });
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/components/connection-workspace.js')});
  await page.evaluate(()=>ConnectionWorkspace.init());
  await finish(page,0);
  await expect(rows(page)).toHaveCount(2);
  const checkbox=page.locator('[data-history-role="filter-checkbox"]');
  await checkbox.check({force:true});
  await finish(page,1);
  await expect(rows(page)).toContainText('pod-a');
  await page.evaluate(()=>window.notifyStore());
  await expect(checkbox).toBeChecked();
  expect(await page.evaluate(()=>window.requests.length)).toBe(2);
  await page.evaluate(()=>window.switchFixtureTarget());
  await expect(checkbox).toBeChecked();
  await finish(page,2);
  await expect(rows(page)).toContainText('pod-b');
});
