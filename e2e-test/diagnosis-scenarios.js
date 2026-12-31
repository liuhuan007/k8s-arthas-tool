const {chromium,expect} = require('@playwright/test');
async function run() {
  const browser = await chromium.launch({executablePath:process.env.INCIDENT_CHROMIUM});
  try {
    const page = await browser.newPage({viewport:{width:1280,height:900}});
    const errors = [];
    page.on('pageerror',e=>errors.push(e.message));
    await page.setContent('<div id="mount"></div>');
    await page.addStyleTag({path:'static/css/components/diagnosis.css'});
    await page.evaluate(()=>{
      window.submissions = [];
      window.fetch = async (path,options) => {
        if (options?.method==='POST') submissions.push(JSON.parse(options.body));
        return new Response(JSON.stringify({error:'controlled-stop'}),{status:400});
      };
    });
    await page.addScriptTag({path:'static/js/components/agent-chat.js'});
    const mount = name => page.evaluate(name=>window.renderDiagnosisAgentWorkbench('mount',{scope:{
      scope_type:'pod',cluster_name:'qa',namespace:'orders',pod_name:name,container_name:'app',
      runtime_target:{connection_id:name,status:'resolved',source:'connection_pool'}
    }}) && true,name);
    await mount('pod-a');
    const box = page.getByLabel('诊断问题描述');
    const pick = label=>page.getByRole('button',{name:label,exact:true}).click({timeout:3500});
    for(const [name,term] of [['CPU 突增','业务线程热点'],['内存上涨','堆外内存'],['GC 异常','分配速率'],['线程阻塞','等待位置'],['接口变慢','下游调用耗时']]){
      await pick(name);
      expect(await box.inputValue()).toContain(term);
      await expect(page.locator('.diagnosis-scenario-guide strong')).toHaveCount(3);
      await expect(page.locator('.diagnosis-agent-chip[aria-pressed=true]')).toHaveText(name);
    }
    await box.fill('订单查询 10:30 开始超时');
    await pick('线程阻塞');
    await expect(box).toHaveValue('订单查询 10:30 开始超时');
    await pick('将排查要求追加到描述');
    const draft = await box.inputValue();
    expect(draft).toContain('订单查询');
    expect(draft).toContain('等待位置');
    await mount('pod-b');
    await expect(box).toHaveValue('');
    await expect(page.locator('.diagnosis-scenario-guide')).toHaveCount(0);
    await mount('pod-a');
    await expect(box).toHaveValue(draft);
    expect(await page.evaluate(()=>submissions.length)).toBe(0);
    await pick('开始智能诊断');
    const requests = await page.evaluate(()=>submissions);
    expect(requests).toHaveLength(1);
    expect(requests[0].problem).toBe(draft);
    expect(requests[0].scope.pod_name).toBe('pod-a');
    expect(errors).toEqual([]);
    console.log('Five scenarios, draft isolation and explicit submission passed');
  } finally {await browser.close();}
}
run().catch(e=>{console.error(e);process.exitCode=1;});
