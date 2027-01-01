const { test, expect } = require('@playwright/test');
const path = require('node:path');

// The production workspace and artifact component run in Chromium. Only the
// connection store and HTTP transport are test fixtures; no cluster is used.
test('artifact preview survives a workspace refresh and leaving cancels pending download', async ({page}) => {
  await page.setContent(`
    <div id="wsEmpty"></div><div id="wsContent">
      <div id="wsTabs"></div><div id="wsBody"></div>
    </div><div id="legacyPanels"><div id="panel-artifacts"><div id="artifacts"></div></div></div>
  `);
  await page.evaluate(() => {
    const connection = {id:'qa/ns/demo',cluster:'qa',namespace:'ns',pod:'demo',
      container:'app',level:'pod',state:'connected',tab:'artifacts'};
    let callback;
    window.API = '/api';
    window._currentConnId = connection.id;
    window.getT = () => ({cluster_name:'qa',namespace:'ns',pod_name:'demo'});
    window.collectionTarget = () => connection.id + '/app';
    window.validateSelectedNamespace = () => true;
    window.ConnectionStore = {
      subscribe: fn => { callback=fn; },
      getFocusId: () => connection.id,
      getFocusConnection: () => connection,
      getState: () => ({currentConnId:connection.id,connState:'pod_connected'}),
      setState: () => {},
      updateConnection: (_,fields) => Object.assign(connection,fields),
    };
    window.notifyStore = () => callback();
    window.taskRequests=0;
    window.downloadClicks=0;
    window.downloadBlobReads=0;
    window.downloadRequested=false;
    window.downloadSignal=null;
    const respond = (data,headers={}) => ({ok:true,
      json:async()=>data,headers:{get:name=>headers[name]??null}});
    const fixtureTask = {id:'task-1',status:'completed',has_file:true,
      file_name:'cpu.collapsed',created_at:'2027-01-01',
      config:{cluster:'qa',namespace:'ns',pod:'demo',mode:'cpu'}};
    window.fetch = async (url,options) => {
      if (url.includes('/profile/tasks?')) {
        window.taskRequests++;
        return respond([fixtureTask]);
      }
      if (url.endsWith('?preview=1')) {
        return respond({text:'JavaHotspot.work 100'}, {'content-type':'application/json'});
      }
      if (url.endsWith('/download')) {
        window.downloadRequested=true;
        window.downloadSignal=options.signal;
        // Deliberately delay even if the network is aborted, modeling a response
        // already queued at the client. UI generation checks must still reject it.
        return new Promise(resolve => {
          window.finishDownload=()=>resolve({
            ...respond(null,{'content-disposition':'attachment; filename=cpu.collapsed'}),
            blob:async()=>{window.downloadBlobReads++;return new Blob(['fixture']);}
          });
        });
      }
      throw new Error('Unexpected request '+url);
    };
    HTMLAnchorElement.prototype.click = function () { window.downloadClicks++; };
  });
  const componentPath = path.resolve(__dirname, '../../static/js/components');
  await page.addScriptTag({path:path.join(componentPath,'filebrowser.js')});
  await page.addScriptTag({path:path.join(componentPath,'connection-workspace.js')});
  await page.evaluate(() => ConnectionWorkspace.init());
  const panel=page.locator('#artifacts');
  await expect(panel.getByText('cpu.collapsed',{exact:true})).toBeVisible();
  await panel.getByRole('button',{name:'文本预览'}).click();
  await expect(panel.locator('pre')).toContainText('JavaHotspot.work 100');
  await page.evaluate(() => window.notifyStore());
  await expect(panel.locator('pre')).toContainText('JavaHotspot.work 100');
  expect(await page.evaluate(()=>window.taskRequests)).toBe(1);
  await panel.getByRole('button',{name:'刷新采样文件'}).click();
  await expect.poll(()=>page.evaluate(()=>window.taskRequests)).toBe(2);
  await expect(panel.getByText('cpu.collapsed',{exact:true})).toBeVisible();
  await panel.getByRole('button',{name:'下载',exact:true}).click();
  await expect.poll(()=>page.evaluate(()=>window.downloadRequested)).toBe(true);
  await page.getByRole('tab',{name:/历史/}).click();
  expect(await page.evaluate(()=>window.downloadSignal.aborted)).toBe(true);
  await page.evaluate(()=>window.finishDownload());
  await expect.poll(()=>page.evaluate(()=>window.downloadBlobReads)).toBe(1);
  expect(await page.evaluate(()=>window.downloadClicks)).toBe(0);
  await page.evaluate(() => {
    window.__mainShellMode='legacy';
    ConnectionWorkspace.restoreLegacyPanel();
    ConnectionStore.updateConnection('qa/ns/demo',{tab:'artifacts'});
    window.notifyStore();
  });
  expect(await page.evaluate(()=>window.taskRequests)).toBe(2);
  await expect(page.locator('#legacyPanels > #panel-artifacts')).toHaveCount(1);
});
