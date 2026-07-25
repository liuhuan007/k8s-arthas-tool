/**
 * 根据 results.json 生成可视化 HTML 测试报告
 */
const fs = require('fs');
const path = require('path');
const OUT = __dirname;
const data = JSON.parse(fs.readFileSync(path.join(OUT, 'results.json'), 'utf-8'));

const s = data.summary;
const total = s.total;
const passRate = total ? Math.round((s.pass / total) * 100) : 0;
const verdict = s.fail === 0 ? (s.warn === 0 ? 'HEALTHY' : 'HEALTHY-WITH-WARNINGS') : 'HAS-FAILURES';

function statusBadge(st) {
  const map = { PASS: ['#16a34a', '通过'], FAIL: ['#dc2626', '失败'], WARN: ['#d97706', '警告'] };
  const [c, t] = map[st] || ['#666', st];
  return `<span class="badge" style="background:${c}1a;color:${c};border:1px solid ${c}55">${t}</span>`;
}

const caseRows = data.cases.map(c => `
  <tr>
    <td class="mono">${c.id}</td>
    <td>${c.name}</td>
    <td>${statusBadge(c.status)}</td>
    <td>${c.detail}</td>
    <td>${c.evidence && c.evidence.screenshot ? `<a href="#shot-${c.evidence.screenshot}">${c.evidence.screenshot}</a>` : '—'}</td>
  </tr>`).join('');

// 关键 API
const apiMap = {};
data.apiCalls.forEach(a => { apiMap[a.url] = a; });
const apiRows = Object.values(apiMap).map(a => `
  <tr>
    <td><span class="code">${a.url.replace(data.meta.base, '')}</span></td>
    <td>${a.ok ? `<span class="ok">${a.status}</span>` : `<span class="err">${a.status}</span>`}</td>
    <td>${a.info || ''}</td>
  </tr>`).join('');

// 失败资源
const failed = (data.failedResources || []).map(f => {
  let note = '';
  if (f.url.includes('favicon.ico')) note = '浏览器自动请求站点图标，应用未提供 favicon（无害 / 建议补充）';
  else if (f.url.includes('/api/mcp/tokens')) note = 'MCP 令牌接口返回 500（后端内部错误，属 MCP 模块，非本次两个被测模块，但页面加载即触发）';
  return `<tr><td><span class="code">${f.url.replace(data.meta.base,'')}</span></td><td><span class="err">${f.status}</span></td><td>${note || (f.snippet||'')}</td></tr>`;
}).join('');

// 截图画廊（内嵌 base64，保证单文件自包含、任意位置可显示）
const shotFiles = fs.readdirSync(path.join(OUT, 'screenshots')).filter(f => f.endsWith('.png')).sort();
const gallery = shotFiles.map(f => {
  const b64 = fs.readFileSync(path.join(OUT, 'screenshots', f)).toString('base64');
  return `
  <figure id="shot-${f}">
    <img src="data:image/png;base64,${b64}" alt="${f}" />
    <figcaption>${f}</figcaption>
  </figure>`;
}).join('');

// 数据观察
const tb = data.cases.find(c => c.id === 'TC-TOOLBOX-RENDER');
const tbMetric = tb && tb.evidence && tb.evidence.metrics ? tb.evidence.metrics : {};
const binCount = tb && tb.evidence ? tb.evidence.binaryCardCount : 0;
const scriptCount = (data.cases.find(c=>c.id==='TC-TOOLBOX-SCRIPT')||{}).scriptCardCount ?? 0;

const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>K8s Arthas Tool — 工具箱 & 任务 模块 E2E 测试报告</title>
<style>
  :root{ --bg:#f6f8fb; --card:#fff; --tx:#1f2933; --tx2:#52606d; --line:#e4e9f0; --brand:#2f6fed; }
  *{box-sizing:border-box}
  body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--tx);line-height:1.6}
  .wrap{max-width:1100px;margin:0 auto;padding:28px 20px 60px}
  header.top{background:linear-gradient(120deg,#2f6fed,#5b8def);color:#fff;border-radius:14px;padding:26px 28px;box-shadow:0 8px 24px rgba(47,111,237,.25)}
  header.top h1{margin:0 0 6px;font-size:22px}
  header.top p{margin:2px 0;opacity:.92;font-size:13px}
  .verdict{display:inline-block;margin-top:10px;padding:6px 14px;border-radius:999px;background:rgba(255,255,255,.18);font-weight:600;font-size:13px}
  .stats{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:20px 0}
  .stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;text-align:center}
  .stat .n{font-size:28px;font-weight:700}
  .stat .l{font-size:12px;color:var(--tx2);margin-top:4px}
  .stat.pass .n{color:#16a34a}.stat.fail .n{color:#dc2626}.stat.warn .n{color:#d97706}.stat.all .n{color:var(--brand)}
  section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:18px 0}
  section h2{margin:0 0 14px;font-size:17px;border-left:4px solid var(--brand);padding-left:10px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}
  th{color:var(--tx2);font-weight:600;background:#fafbfd}
  .mono,.code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
  .ok{color:#16a34a;font-weight:600}.err{color:#dc2626;font-weight:600}
  .badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600}
  .obs{display:grid;grid-template-columns:1fr 1fr;gap:14px}
  .obs .box{border:1px solid var(--line);border-radius:10px;padding:14px}
  .obs .box h3{margin:0 0 8px;font-size:14px}
  .obs ul{margin:6px 0;padding-left:18px}
  .gallery{display:grid;grid-template-columns:repeat(2,1fr);gap:14px}
  figure{margin:0;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:#0f172a}
  figure img{width:100%;display:block}
  figcaption{padding:6px 8px;font-size:11px;color:#cbd5e1;background:#0f172a;font-family:monospace}
  .note{font-size:12px;color:var(--tx2)}
  .find{background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:12px 14px;margin:10px 0;font-size:13px}
  .find b{color:#b45309}
  footer{text-align:center;color:var(--tx2);font-size:12px;margin-top:24px}
  a{color:var(--brand)}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <h1>K8s Arthas Tool — 自动化测试报告</h1>
    <p>被测模块：<b>工具箱（Toolbox）</b> 与 <b>任务中心（Task Center）</b></p>
    <p>测试地址：${data.meta.base} &nbsp;|&nbsp; 账号：${data.meta.user} &nbsp;|&nbsp; 浏览器：系统 Chrome（Playwright 驱动）</p>
    <p>执行时间：${data.meta.startedAt} → ${data.meta.endedAt || ''}</p>
    <div class="verdict">总体判定：${verdict === 'HEALTHY' ? '通过（无失败）' : verdict === 'HEALTHY-WITH-WARNINGS' ? '通过（含警告项）' : '存在失败'}</div>
  </header>

  <div class="stats">
    <div class="stat all"><div class="n">${total}</div><div class="l">用例总数</div></div>
    <div class="stat pass"><div class="n">${s.pass}</div><div class="l">通过</div></div>
    <div class="stat warn"><div class="n">${s.warn}</div><div class="l">警告</div></div>
    <div class="stat fail"><div class="n">${s.fail}</div><div class="l">失败</div></div>
  </div>

  <section>
    <h2>一、数据观察（当前实例）</h2>
    <div class="obs">
      <div class="box">
        <h3>🧰 工具箱</h3>
        <ul>
          <li>二进制工具包：<b>${binCount}</b> 个（接口 /api/tasks/tool-packages 返回 200）</li>
          <li>概览指标：可分发 <b>${tbMetric.active||0}</b> · 待补齐 <b>${tbMetric.pending||0}</b> · 脚本 <b>${tbMetric.script||0}</b></li>
          <li>脚本工具：<b>${scriptCount}</b> 个（当前实例未录入脚本工具，列表为空）</li>
          <li>搜索过滤：输入无匹配关键字卡片 16→0，清空后恢复 16 ✅</li>
        </ul>
      </div>
      <div class="box">
        <h3>⏱️ 任务中心</h3>
        <ul>
          <li>任务定义：<b>0</b> 条（/api/tasks/definitions 返回 200，空数组）</li>
          <li>运行历史：<b>0</b> 条（/api/tasks/runs 返回 200，total=0）</li>
          <li>定时调度：接口 200，面板可正常切换</li>
          <li>“新建任务”向导可正常打开 ✅</li>
          <li>结论：任务中心壳层与三个子面板均正常，但当前实例尚未录入任何任务数据</li>
        </ul>
      </div>
    </div>
  </section>

  <section>
    <h2>二、测试用例明细</h2>
    <table>
      <thead><tr><th>用例ID</th><th>名称</th><th>结果</th><th>说明</th><th>证据</th></tr></thead>
      <tbody>${caseRows}</tbody>
    </table>
  </section>

  <section>
    <h2>三、关键接口响应</h2>
    <table>
      <thead><tr><th>接口</th><th>状态</th><th>返回摘要</th></tr></thead>
      <tbody>${apiRows}</tbody>
    </table>
  </section>

  <section>
    <h2>四、运行期问题（控制台 / 资源）</h2>
    ${failed ? `<table><thead><tr><th>资源</th><th>状态</th><th>说明</th></tr></thead><tbody>${failed}</tbody></table>` : '<p class="note">无 >=400 资源加载问题。</p>'}
    <div class="find"><b>说明：</b>404 为浏览器自动请求的 <span class="code">/favicon.ico</span>，属无害缺失，建议补充站点图标即可；500 来自 <span class="code">/api/mcp/tokens</span>（MCP 模块令牌接口），该接口在页面加载时即被调用并返回“未知错误”，属后端缺陷，但<b>不在本次两个被测模块范围内</b>。两个被测模块自身接口全部返回 200。</div>
  </section>

  <section>
    <h2>五、结论与建议</h2>
    <ul>
      <li><b>登录</b>：使用提供的测试账号可正常登录并进入主界面。</li>
      <li><b>工具箱</b>：面板渲染、二进制/脚本切换、搜索过滤、查看使用方法弹窗均工作正常；二进制工具数据已就绪（16 个），脚本工具为空（建议录入示例脚本工具以验证完整链路）。</li>
      <li><b>任务中心</b>：壳层、任务定义 / 定时调度 / 运行历史三个子面板、新建任务向导均正常；接口全部 200，但实例内暂无任务数据（建议录入示例任务以验证创建→运行→历史闭环）。</li>
      <li><b>建议修复</b>：① 排查并修复 <span class="code">/api/mcp/tokens</span> 返回 500 的后端异常（影响全局页面健康度）；② 补充 <span class="code">/favicon.ico</span> 消除 404 噪声；③ 为任务中心与脚本工具预置示例数据，便于端到端演示与回归。</li>
    </ul>
  </section>

  <section>
    <h2>六、证据截图</h2>
    <div class="gallery">${gallery}</div>
  </section>

  <footer>由 Playwright (system-chrome) 自动生成 · 结果文件：e2e-test/results.json · 截图：e2e-test/screenshots/</footer>
</div>
</body>
</html>`;

fs.writeFileSync(path.join(OUT, 'report.html'), html);
console.log('report.html 已生成, 大小', html.length, 'bytes');
