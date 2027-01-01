const {test, expect}=require('@playwright/test');
const path=require('node:path');

async function setup(page){
  await page.setContent('<div id="wsBody"></div><div id="panel-monitor"></div>');
  await page.evaluate(()=>{
    window.conn={id:'a',pod_conn_id:'a',cluster:'qa',namespace:'ns',pod:'pod-a',
      container:'app',state:'connected',level:'pod',tab:'monitor'};
    window.calls=[];window.left=0;
    window.ConnectionStore={getFocusId:()=>conn.id,getFocusConnection:()=>conn,
      getState:()=>({currentConnId:conn.id,connState:conn.state==='connected'?'pod_connected':'disconnected'}),
      setState:()=>{},updateConnection:()=>{}};
    window.loadSnap=()=>window.calls.push(conn.container);
    window.leaveMonitorView=()=>window.left++;
  });
  await page.addScriptTag({path:process.env.WORKSPACE_SCRIPT || path.resolve(__dirname,'../../static/js/components/connection-workspace.js')});
}
test('same connection ID reconnect invalidates old monitor and schedules a new snapshot immediately',async({page})=>{
  await setup(page);
  await page.evaluate(()=>ConnectionWorkspace.render());
  await expect.poll(()=>page.evaluate(()=>window.calls.length)).toBe(1);
  await page.evaluate(()=>{conn.state='connecting';ConnectionWorkspace.render();});
  await expect.poll(()=>page.evaluate(()=>window.left)).toBeGreaterThan(0);
  await page.evaluate(()=>{conn.state='connected';ConnectionWorkspace.render();});
  await expect.poll(()=>page.evaluate(()=>window.calls.length)).toBe(2);
});
test('same id but a different configured container schedules new target',async({page})=>{
  await setup(page);
  await page.evaluate(()=>ConnectionWorkspace.render());
  await expect.poll(()=>page.evaluate(()=>window.calls)).toEqual(['app']);
  await page.evaluate(()=>{conn.container='sidecar';ConnectionWorkspace.render();});
  await expect.poll(()=>page.evaluate(()=>window.calls)).toEqual(['app','sidecar']);
});
test('disconnect before scheduled callback does not load old target',async({page})=>{
  await setup(page);
  await page.evaluate(()=>{ConnectionWorkspace.render();conn.state='disconnected';ConnectionWorkspace.render();});
  await page.waitForTimeout(200);
  expect(await page.evaluate(()=>window.calls)).toEqual([]);
});
