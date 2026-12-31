const {chromium, expect} = require('@playwright/test');
const fs = require('node:fs');
async function run() {
  const browser = await chromium.launch({executablePath:process.env.INCIDENT_CHROMIUM});
  try {
    const page = await browser.newPage({viewport:{width:390,height:800}});
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.setContent('<div id="wsBody"></div><div id="panel-monitor"></div><div id="panel-profiler"></div><span id="pfInfoStatus">采样中</span>');
    await page.addStyleTag({path:'static/css/app.css'});
    await page.evaluate(() => {
      window.conn = {id:'a',cluster:'test',namespace:'qa',pod:'api',container:'app',state:'connected',level:'pod',pod_uid:'uid1'};
      window.ConnectionStore = {getFocusId:()=>conn.id,getFocusConnection:()=>conn,
        updateConnection:(id,value)=>Object.assign(conn,value)};
      window._currentConnId='a';
      window._snap={pod_uid:'uid1',target_container:'app',pod_info:{namespace:'qa',name:'api'},
        processes:[{name:'java',pid:12,threads:384}],top_metrics:{cpu_percent:88,memory_percent:90}};
      window._pfTaskInfo={};
      window.monitorAddress='a';
      window.collectionTarget=()=>conn.id;
      window.switchPm=t=>window.pm=t;
    });
    const ui = fs.readFileSync('static/js/app-ui.js','utf8');
    await page.addScriptTag({content:ui.slice(ui.indexOf('let workspaceSnapshotFailed'),ui.indexOf('function resetMonitor('))});
    await page.addScriptTag({path:'static/js/components/connection-workspace.js'});
    await page.evaluate(()=>ConnectionWorkspace.render());
    const guide=page.locator('#wsInstanceGuide');
    for(const text of ['PID 12','384 个线程','88%','90%','启动 Arthas']) await expect(guide).toContainText(text);
    await page.evaluate(()=>{_snap.processes.push({name:'java',pid:22});ConnectionWorkspace.refreshGuide();});
    await expect(guide).toContainText('发现 2 个 JVM');
    await expect(guide.locator('button',{hasText:'启动 Arthas'})).toHaveCount(0);
    await guide.getByText('查看进程').click();
    expect(await page.evaluate(()=>window.pm)).toBe('pr');
    await page.evaluate(()=>{conn.pid=12;conn.level='arthas';
      window._pfTaskInfo={connectionId:'a',taskId:'1',type:'CPU',status:'running',progress:'42%'};
      ConnectionWorkspace.render();});
    await expect(guide).toContainText('采样中 · 42%');
    await page.evaluate(()=>{conn.pid=77;ConnectionWorkspace.refreshGuide();});
    await expect(guide).toContainText('原 JVM PID 未匹配');
    await expect(guide).toContainText('Arthas 目标待核对');
    await expect(guide).not.toContainText('42%');
    await page.evaluate(()=>{conn.pid=12;_snap.pod_uid='replaced';ConnectionWorkspace.refreshGuide();});
    await expect(guide).toContainText('实例信息不一致');
    await expect(guide.locator('button')).toHaveCount(0);
    await page.evaluate(()=>{conn.id='b';window._currentConnId='b';ConnectionWorkspace.render();});
    await expect(guide).not.toContainText('384 个线程');
    await expect(guide).not.toContainText('42%');
    expect(errors).toEqual([]);
    console.log('workspace browser passed');
  } finally {await browser.close();}
}
run().catch(error=>{console.error(error); process.exitCode=1;});
