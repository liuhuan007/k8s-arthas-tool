// Production Pod file browser component; isolated HTTP fixtures, no Kubernetes.
const {test,expect}=require('@playwright/test');
const path=require('node:path');
const crypto=require('node:crypto');
const hash=crypto.createHash('sha256').update('hello').digest('hex');
async function setup(page, fault='ok') {
  const origin=fault==='insecure'?'http://pod-fixture.invalid':'http://127.0.0.1:32123';
  await page.route(origin+'/**', route=>route.fulfill({
    contentType:'text/html',body:'<div id="podFiles"></div>'
  }));
  await page.goto(origin+'/');
  await page.evaluate(({fault,hash})=>{
    window.API='/api';window._currentConnId='qa/ns/pod';
    window.getT=()=>({cluster_name:'qa',namespace:'ns',pod_name:'pod',container:'app'});
    window.collectionTarget=()=>JSON.stringify([_currentConnId,getT()]);
    window.allowed=true;window.validateSelectedNamespace=()=>allowed;
    window.calls=[];window.downloads=0;
    HTMLAnchorElement.prototype.click=function(){downloads++;};
    window.fetch=async(url,opts)=>{
      const payload=JSON.parse(opts.body);calls.push({url,payload});
      const response=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}});
      if (url.endsWith('/roots')) return response({ok:true,token:'signed',roots:['/logs'],
        connection_id:_currentConnId,cluster_name:fault==='wrong-target'?'other':'qa',namespace:'ns',
        pod_name:'pod',container:'app',pod_uid:'uid1'});
      if (url.endsWith('/list')) return response({ok:true,path:payload.path,truncated:false,entries:[
        {directory:false,name:'hello.log',path:fault==='wrong-entry'?'/logs/other.log':'/logs/hello.log'}]});
      if (url.endsWith('/preview')) {
        if (fault==='denied') return response({error:'当前权限已撤销'},403);
        if (fault==='expired') return response({error:'文件页已过期，请刷新',reason_code:'binding_changed'},409);
        return response({ok:fault!=='bad-preview',path:fault==='wrong-preview'?'/logs/other.log':payload.path,
          text:'hello',size:5,truncated:false});
      }
      if (url.endsWith('/download')) {
        if (fault==='delayed') await new Promise(resolve=>window.finishDownload=resolve);
        return new Response('hello',{headers:{'Content-Type':'application/octet-stream','Content-Disposition':'attachment; filename="hello.log"',
          'Content-Length':fault==='wrong-length'?'4':'5','X-Content-SHA256':fault==='wrong-digest'?'0'.repeat(64):hash,
          'X-Pod-File-Path':encodeURIComponent(fault==='wrong-download'?'/logs/other.log':payload.path)}});
      }
      throw Error('unexpected '+url);
    };
  },{fault,hash});
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/components/pod-file-browser.js')});
  await page.evaluate(()=>loadPodFiles());
}
test('roots from another target are rejected before browsing',async({page})=>{
  await setup(page,'wrong-target');
  await expect(page.locator('[role=status]')).toContainText('容器响应无效',{timeout:1200});
  expect(await page.evaluate(()=>calls.filter(c=>c.url.endsWith('/list')).length)).toBe(0);
});
test('directory entry with another path is not actionable',async({page})=>{
  await setup(page,'wrong-entry');
  await expect(page.locator('[role=status]')).toContainText('目录响应无效',{timeout:1200});
  await expect(page.getByText('下载',{exact:true})).toHaveCount(0);
});
for(const fault of ['wrong-preview','bad-preview']){
  test('invalid preview is not displayed: '+fault,async({page})=>{
    await setup(page,fault);
    await page.getByText('文本预览',{exact:true}).click();
    await expect(page.locator('[role=status]')).toContainText('预览响应无效',{timeout:1200});
    await expect(page.locator('pre')).toBeEmpty();
  });
}
for(const fault of ['wrong-download','wrong-length','wrong-digest']){
  test('invalid download cannot trigger save: '+fault,async({page})=>{
    await setup(page,fault);
    await page.getByText('下载',{exact:true}).click();
    await expect(page.locator('[role=status]')).toContainText('下载',{timeout:1200});
    await expect.poll(()=>page.locator('[role=status]').textContent()).not.toBe('正在准备下载…');
    expect(await page.evaluate(()=>downloads)).toBe(0);
    await expect(page.locator('[role=status]')).not.toContainText('下载已准备');
  });
}
for(const fault of ['denied','expired']){
  test('permission or binding loss clears old file list: '+fault,async({page})=>{
    await setup(page,fault);
    await page.getByText('文本预览',{exact:true}).click();
    await expect(page.locator('[role=status]')).toContainText(fault==='denied'?'权限已撤销':'文件页已过期');
    await expect(page.getByText('下载',{exact:true})).toHaveCount(0);
    await expect(page.getByText('hello.log',{exact:false})).toHaveCount(0);
    await expect(page.getByText('刷新连接与目录',{exact:true})).toBeVisible();
  });
}
test('same target with invalid namespace no longer retains old file list',async({page})=>{
  await setup(page);
  await expect(page.getByText('hello.log',{exact:false})).toBeVisible();
  await page.evaluate(()=>{allowed=false;return loadPodFiles();});
  await expect(page.locator('[role=status]')).toContainText('有效的 Pod 连接',{timeout:1200});
  await expect(page.getByText('下载',{exact:true})).toHaveCount(0);
});
test('replacement panel never delivers a detached late download',async({page})=>{
  await setup(page,'delayed');
  await page.getByText('下载',{exact:true}).click();
  await expect.poll(()=>page.evaluate(()=>typeof finishDownload)).toBe('function');
  await page.evaluate(()=>{const old=document.getElementById('podFiles');const next=document.createElement('div');next.id=old.id;old.replaceWith(next);return loadPodFiles();});
  await page.evaluate(()=>finishDownload());
  await expect(page.getByText('hello.log',{exact:false})).toBeVisible({timeout:1200});
  expect(await page.evaluate(()=>downloads)).toBe(0);
});
test('valid matching preview and download are delivered',async({page})=>{
  await setup(page);
  await page.getByText('文本预览',{exact:true}).click();
  await expect(page.locator('pre')).toContainText('hello');
  await page.getByText('下载',{exact:true}).click();
  await expect(page.locator('[role=status]')).toContainText('下载已准备');
  expect(await page.evaluate(()=>downloads)).toBe(1);
});

test('non-secure HTTP reports inability to recompute digest instead of claiming verification',async({page})=>{
  await setup(page,'insecure');
  expect(await page.evaluate(()=>!!globalThis.crypto?.subtle)).toBe(false);
  await page.getByText('下载',{exact:true}).click();
  await expect(page.locator('[role=status]')).toContainText('当前浏览器无法复算 SHA256');
  expect(await page.evaluate(()=>downloads)).toBe(1);
});
