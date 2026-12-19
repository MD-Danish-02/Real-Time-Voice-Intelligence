const { chromium } = require('@playwright/test');
const fs = require('node:fs');
(async () => {
  const out = process.argv[2];
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  await context.route('**/*', route => new URL(route.request().url()).origin === 'http://127.0.0.1:3100' ? route.continue() : route.abort());
  await context.addInitScript(() => {
    const realFetch = window.fetch.bind(window);
    window.fetch = (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (!url.includes('/api/v1/')) return realFetch(input, init);
      const path = new URL(url).pathname;
      let data = {};
      if (path.endsWith('/auth/refresh')) data = { access_token: 'visual-only-token' };
      else if (path.endsWith('/auth/me')) data = { id: 'preview-user', email: 'preview@voxai.local', full_name: 'VoxAI Preview', role: 'ADMIN', tenant_id: 'preview-tenant' };
      else if (path.endsWith('/tenants/me')) data = { id: 'preview-tenant', name: 'Porcelain Preview Workspace', plan: 'preview' };
      else if (path.endsWith('/tenants/ai-status')) data = { crm_connected: 0, lead_count: 0, knowledge_count: 0, knowledge_ready: false, knowledge_chunk_count: 0, voice_pipeline_ready: false, tts_ready: false, llm_ready: false, agent_active: false, ai_ready: false };
      else if (path.endsWith('/analytics/overview')) data = { calls:{total:0,inbound:0,outbound:0,answered:0,missed:0,failed:0,average_duration_seconds:null},leads:{total:0,new:0,contacted:0,interested:0,not_interested:0,callback:0,meeting_requested:0,converted:0},meetings:{requested:0,booked:0,completed:0,canceled:0},whatsapp:{sent:0,delivered:0,read:0,failed:0},crm_sync:{imported:0,new_detected:0,updated:0,sync_failures:0,last_sync_at:null} };
      else if (/\/meetings(?:\/|$)/.test(path) || /\/(calls|callbacks|leads|knowledge|documents|crm\/connections|api-keys|users)(?:\/|$)/.test(path)) data = (path === '/api/v1/calls' || path === '/api/v1/leads') ? {items:[],total:0,page:1,page_size:25} : [];
      else if (path.endsWith('/integrations')) data = { modes:{google_sheets:'mock',hubspot:'mock',salesforce:'mock',zoho:'mock',pipedrive:'mock',plivo:'mock'}, credentials_configured:{}, connections:{} };
      else if (path.endsWith('/business-rules')) data = { timezone:'UTC',calling_hours_start:'09:00',calling_hours_end:'17:00',calling_days_mask:62,max_attempts:3,retry_interval_minutes:60,auto_call_enabled:false,recording_enabled:false,crm_auto_update_enabled:false,whatsapp_enabled:false,meeting_booking_enabled:false,callback_enabled:true,allowed_crm_statuses:'new,contacted',consent_required:true };
      return Promise.resolve(new Response(JSON.stringify(data), { status:200, headers:{'Content-Type':'application/json'} }));
    };
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.stack));
  const routes = [
    ['Dashboard','dashboard'],['CRM & Leads','crm'],['Knowledge','knowledge'],['Calls','calls'],['Callbacks','callbacks'],['Meetings','meetings'],['Analytics','analytics'],['Integrations','integrations'],['Settings','settings']
  ];
  await page.goto('http://127.0.0.1:3100/');
  await page.getByRole('heading',{name:/Good (morning|afternoon|evening)/}).waitFor({timeout:20000});
  for (const [label,name] of routes) {
    if (label !== 'Dashboard') await page.getByRole('button',{name:label,exact:true}).click();
    await page.waitForTimeout(450);
    await page.screenshot({path:`${out}/${name}-1440x900.png`,fullPage:true,animations:'disabled'});
  }
  await page.goto('http://127.0.0.1:3100/login');
  await page.screenshot({path:`${out}/login-1440x900.png`,fullPage:true,animations:'disabled'});
  await page.goto('http://127.0.0.1:3100/signup');
  await page.screenshot({path:`${out}/signup-1440x900.png`,fullPage:true,animations:'disabled'});
  await page.goto('http://127.0.0.1:3100/forgot-password');
  await page.screenshot({path:`${out}/forgot-password-1440x900.png`,fullPage:true,animations:'disabled'});
  await page.goto('http://127.0.0.1:3100/reset-password');
  await page.screenshot({path:`${out}/reset-password-1440x900.png`,fullPage:true,animations:'disabled'});
  await page.goto('http://127.0.0.1:3100/');
  await page.getByRole('heading',{name:/Good (morning|afternoon|evening)/}).waitFor();
  await page.setViewportSize({width:1366,height:768});
  await page.screenshot({path:`${out}/dashboard-1366x768.png`,fullPage:false,animations:'disabled'});
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:`${out}/dashboard-390x844.png`,fullPage:true,animations:'disabled'});
  const files = fs.readdirSync(out).filter(name=>name.endsWith('.png'));
  console.log(JSON.stringify({count:files.length,files,errors,mobileOverflow:await page.evaluate(()=>document.documentElement.scrollWidth > innerWidth)}));
  await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});


