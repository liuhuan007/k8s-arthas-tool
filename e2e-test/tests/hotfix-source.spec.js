// Real workbench markup and JavaScript, with controlled HTTP responses (no real JVM).
const {test, expect}=require('@playwright/test');
const path=require('node:path');
const fs=require('node:fs');
const digest='a'.repeat(64), savedDigest='b'.repeat(64), classDigest='c'.repeat(64);
async function setup(page, fault='ok') {
  const root=path.resolve(__dirname,'../..');
  const html=fs.readFileSync(path.join(root,'static/index.html'),'utf8');
  await page.setContent(html.slice(html.indexOf('<div class="panel" id="panel-hotfix">'),
    html.indexOf('<!-- JProfiler -->')).replace('class="panel" id="panel-hotfix"','id="panel-hotfix"'));
  await page.addScriptTag({path:path.join(root,'static/js/components/hotfix.js')});
  await page.evaluate(({fault,digest,savedDigest,classDigest})=>{
    const target={connection_id:'qa/orders/orders-1',cluster_name:'qa',namespace:'orders',
      pod_name:'orders-1',container_name:'app',java_pid:7};
    window.ConnectionWorkspace={getDiagnosisContext:()=>({scope:{runtime_target:target}})};
    window.calls=[];
    window.fetch=async(url,options)=>{
      const payload=options.body instanceof FormData?Object.fromEntries(options.body.entries()):JSON.parse(options.body);
      calls.push({url,payload});
      const reply=data=>({ok:true,json:async()=>data});
      if (url.endsWith('/jad')) {
        const name=payload.class_name.split('.').pop();
        return reply({ok:true,class_name:payload.class_name,source_code:'package qa; class '+name+' {}',
          artifact_path:'r1/'+name+'.java',sha256:fault==='jad-no-digest'?undefined:digest});
      }
      if (url.endsWith('/upload')) {
        const file=payload.file;
        return reply({ok:true,file_path:'upload/'+file.name,file_name:file.name,file_size:file.size,sha256:digest});
      }
      if (url.endsWith('/save-edit')) return reply({ok:true,file_path:fault==='save-same'?'r1/Demo.java':'r2/Demo.java',
        sha256:fault==='save-no-digest'?undefined:savedDigest});
      if (url.endsWith('/compile')) {
        if (fault==='delayed') await new Promise(resolve=>window.finishCompile=resolve);
        return reply({ok:true,class_name:fault==='wrong-class'?'qa.Other':'qa.Demo',class_file:'r3/Demo.class',
          sha256:classDigest,source_sha256:fault==='wrong-digest'?digest:(fault==='upload'?digest:savedDigest),
          java_file_path:fault==='wrong-path'?'r1/Demo.java':(fault==='upload'?'upload/Demo.java':'r2/Demo.java'),
          output:'已编译，尚未执行热更新'});
      }
      throw Error('unexpected '+url);
    };
    syncHotfixTarget(hfContext(),true);
  },{fault,digest,savedDigest,classDigest});
  await page.fill('#hfClassName','qa.Demo');
  await page.click('#btnJad');
}
async function save(page) {
  await page.click('#btnEditJava');
  await page.fill('#hfEditor','package qa; class Demo { int n; }');
  await page.click('#btnSaveEdit');
}
test('selection is locked to loaded source; explicit switch preserves dirty draft on cancellation', async({page})=>{
  await setup(page);
  await expect(page.locator('#hfClassName')).toHaveJSProperty('readOnly',true,{timeout:1200});
  await page.click('#btnEditJava');
  await page.fill('#hfEditor','package qa; class Demo { int n; }');
  page.once('dialog',d=>d.dismiss());
  await page.click('#btnSwitchHotfixClass');
  await expect(page.locator('#hfEditor')).toHaveValue('package qa; class Demo { int n; }');
  page.once('dialog',d=>d.accept());
  await page.click('#btnSwitchHotfixClass');
  await expect(page.locator('#hfClassName')).toHaveJSProperty('readOnly',false);
  await expect(page.locator('#hfEditor')).toHaveValue('');
  await expect(page.locator('#btnCompile')).toBeDisabled();
  await expect(page.locator('#btnRedefine')).toBeDisabled();
  await page.fill('#hfClassName','qa.Other');
  await page.click('#btnJad');
  await expect(page.locator('#hfSourceCode')).toContainText('class Other');
});
test('compile sends the saved revision digest and class and only enables the matching candidate',async({page})=>{
  await setup(page);await save(page);await page.click('#btnCompile');
  const payload=await page.evaluate(()=>calls.find(c=>c.url.endsWith('/compile')).payload);
  expect(payload).toEqual({connection_id:'qa/orders/orders-1',java_file_path:'r2/Demo.java',
    source_sha256:savedDigest,expected_class_name:'qa.Demo'});
  await expect(page.locator('#hfCandidate')).toContainText('qa.Demo');
  await expect(page.locator('#btnBackupClass')).toBeEnabled();
});
for (const fault of ['wrong-class','wrong-digest','wrong-path']) {
  test('candidate from wrong class or saved source is not actionable: '+fault,async({page})=>{
    await setup(page,fault);await save(page);await page.click('#btnCompile');
    await expect(page.locator('#hfCompileOutput')).toContainText('编译失败',{timeout:1200});
    await expect(page.locator('#btnBackupClass')).toBeDisabled();
    await expect(page.locator('#btnRedefine')).toBeDisabled();
  });
}
test('source without revision digest never enables edit or compile',async({page})=>{
  await setup(page,'jad-no-digest');
  await expect(page.locator('#hfUploadStatus')).toContainText('查看失败',{timeout:1200});
  await expect(page.locator('#btnCompile')).toBeDisabled();
  await expect(page.locator('#btnEditJava')).toBeDisabled();
});
for (const fault of ['save-no-digest','save-same']) {
  test('save receipt does not prove new revision: '+fault,async({page})=>{
    await setup(page,fault);await save(page);
    await expect(page.locator('#hfEditStatus')).toContainText('保存失败',{timeout:1200});
    await expect(page.locator('#btnCompile')).toBeDisabled();
    await expect(page.locator('#hfEditor')).toHaveValue('package qa; class Demo { int n; }');
  });
}
test('late compile cannot replace the new explicit selection',async({page})=>{
  await setup(page,'delayed');await save(page);await page.click('#btnCompile');
  await expect.poll(()=>page.evaluate(()=>typeof window.finishCompile)).toBe('function');
  page.once('dialog',d=>d.accept());
  await page.click('#btnSwitchHotfixClass',{timeout:1200});
  await page.fill('#hfClassName','qa.Other');await page.click('#btnJad');
  await page.evaluate(()=>finishCompile());
  await expect(page.locator('#hfSourceCode')).toContainText('class Other');
  await expect(page.locator('#btnRedefine')).toBeDisabled();
  await expect(page.locator('#hfCandidate')).not.toContainText('qa.Demo');
});

test('local Java upload binds exact digest without inventing a class name',async({page})=>{
  await setup(page,'upload');
  await page.setInputFiles('#hfFileUpload',{name:'Demo.java',mimeType:'text/plain',buffer:Buffer.from('package qa; class Demo {}')});
  await expect(page.locator('#hfSourceBinding')).toContainText('Demo.java · 已上传源码');
  await expect(page.locator('#hfClassName')).toHaveJSProperty('readOnly',true);
  await page.click('#btnCompile');
  expect(await page.evaluate(()=>calls.find(c=>c.url.endsWith('/compile')).payload)).toEqual({
    connection_id:'qa/orders/orders-1',java_file_path:'upload/Demo.java',source_sha256:digest,
  });
  await expect(page.locator('#hfCandidate')).toContainText('qa.Demo');
  await expect(page.locator('#btnBackupClass')).toBeEnabled();
});
test('local class upload skips compilation but keeps review and truthful unexecuted status',async({page})=>{
  await setup(page);
  await page.setInputFiles('#hfFileUpload',{name:'Demo.class',mimeType:'application/octet-stream',buffer:Buffer.from('class fixture')});
  await expect(page.locator('#hfSourceBinding')).toContainText('实际类名待检查');
  await expect(page.locator('#btnCompile')).toBeDisabled();
  await expect(page.locator('#hfCandidate')).toContainText('尚未执行');
  await expect(page.locator('#btnBackupClass')).toBeEnabled();
});
