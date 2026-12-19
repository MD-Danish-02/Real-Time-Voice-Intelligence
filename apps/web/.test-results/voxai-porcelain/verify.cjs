const {chromium}=require('@playwright/test');
const fs=require('fs');
const path=require('path');
const out=path.resolve(process.argv[2]||'.test-results/voxai-corrective');
fs.mkdirSync(out,{recursive:true});
const routes=[['Dashboard','dashboard'],['CRM & Leads','crm'],['Knowledge','knowledge'],['Calls','calls'],['Callbacks','callbacks'],['Meetings','meetings'],['Analytics','analytics'],['Integrations','integrations'],['Settings','settings']];
const report={errors:[],failedResources:[],blockedRequests:[],checks:[],timing:[],requests:[]};
(async()=>{
 const browser=await chromium.launch({headless:true,channel:'msedge'});
 try{
 const context=await browser.newContext({viewport:{width:1440,height:900},deviceScaleFactor:1});
 await context.route('**/*',route=>{
   const url=route.request().url();
   if(new URL(url).origin==='http://127.0.0.1:3100')return route.continue();
   report.blockedRequests.push(url);return route.abort();
 });
 await context.addInitScript(()=>{
  const native=window.fetch.bind(window);
  window.__fixtureState=sessionStorage.getItem('visual-fixture')||'empty';window.__fixtureRequests=[];
  window.fetch=async(input,init)=>{
   const url=typeof input==='string'?input:input instanceof URL?input.href:input.url;
   if(!url.includes('/api/v1/'))return native(input,init);
   const p=new URL(url,location.origin).pathname;
   const method=init?.method||'GET';window.__fixtureRequests.push({path:p,method});
   const state=window.__fixtureState;
   const response=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}});
   if(p.endsWith('/auth/refresh'))return response({access_token:'isolated-visual-test'});
   if(p.endsWith('/auth/me'))return response({id:'preview',email:'preview@example.invalid',full_name:'Alex Morgan',role:'ADMIN',tenant_id:'preview'});
   if(p.endsWith('/tenants/me'))return response({id:'preview',name:'Northstar Studio',plan:'Preview'});
   if(p.endsWith('/leads/import/excel/preview'))return response({job_id:'preview-import',sheets:['Contacts'],headers:['Name','Phone','Email'],total_rows:1,sample_rows:[{Name:'Jordan Lee',Phone:'+12025550101',Email:'jordan@example.invalid'}],suggested_mapping:{Name:'name',Phone:'phone',Email:'email'},source_type:'csv'});
   if(method!=='GET')return response({detail:'Mutation blocked in isolated verification'},403);
   if(state==='loading')await new Promise(resolve=>setTimeout(resolve,2500));
   if(state==='error')return response({detail:'Isolated test: service temporarily unavailable'},503);
   const populated=state==='populated';
   const count=n=>populated?n:0;
   if(p.endsWith('/tenants/ai-status'))return response({crm_connected:count(2),lead_count:count(24),knowledge_count:count(3),knowledge_ready:populated,knowledge_chunk_count:count(42),voice_pipeline_ready:false,tts_ready:false,llm_ready:false,agent_active:false,ai_ready:false});
   if(p.endsWith('/analytics/overview'))return response({calls:{total:count(18),inbound:count(6),outbound:count(12),answered:count(13),missed:count(3),failed:count(2),average_duration_seconds:populated?124:null},leads:{total:count(24),new:count(9),contacted:count(7),interested:count(3),not_interested:count(1),callback:count(2),meeting_requested:count(1),converted:count(1)},meetings:{requested:count(3),booked:count(2),completed:count(1),canceled:0},whatsapp:{sent:count(12),delivered:count(10),read:count(7),failed:count(2)},crm_sync:{imported:count(24),new_detected:count(9),updated:count(3),sync_failures:0,last_sync_at:populated?'2026-12-01T08:30:00Z':null}});
   const call={id:'call-preview',lead_id:'lead-preview',direction:'outbound',status:'completed',attempt_number:1,telephony_provider:'plivo',started_at:'2026-12-01T09:00:00Z',duration_seconds:124};
   if(p==='/api/v1/calls')return response({items:populated?[call,{...call,id:'failed-preview',status:'failed',duration_seconds:0,direction:'inbound'}]:[],total:count(2),page:1,page_size:25});
   if(p.startsWith('/api/v1/calls/'))return response({...call,transcript_segments:[{speaker:'agent',text:'Hello, how can I help?',started_at_ms:0},{speaker:'user',text:'Could you explain your service options?',started_at_ms:2400}],analysis:{summary:'Isolated preview conversation about service options.',intent:'product_information',lead_status:'interested',interest_level:'high',sentiment:'positive',next_action:'follow_up'}});
   const lead={id:'lead-preview',name:'Jordan Lee',phone:'+12025550101',email:'jordan@example.invalid',company:'Example Studio',crm_status:'new',calling_status:'not_called',attempt_count:0,do_not_call:false,created_at:'2026-12-01T08:00:00Z'};
   if(p==='/api/v1/leads')return response({items:populated?[lead]:[],total:count(1),page:1,page_size:25});
   if(p==='/api/v1/callbacks')return response(populated?[{id:'callback-preview',lead_id:lead.id,lead_name:lead.name,callback_at:'2026-12-03T10:30:00Z',timezone:'Asia/Kolkata',reason:'Requested service overview',status:'scheduled'}]:[]);
   if(p==='/api/v1/meetings')return response(populated?[{id:'meeting-preview',lead_id:lead.id,title:'Service discovery',scheduled_at:'2026-12-04T10:30:00Z',duration_minutes:30,status:'booked',join_url:null}]:[]);
   if(p==='/api/v1/knowledge')return response(populated?[{id:'doc-1',source_type:'document',title:'Service overview.pdf',status:'processed',chunk_count:32,created_at:'2026-12-01T08:00:00Z'},{id:'doc-2',source_type:'website',title:'Product documentation',status:'processing',chunk_count:0},{id:'doc-3',source_type:'faq',title:'Frequently asked questions',status:'failed',chunk_count:0,error:'Preview: source needs attention'}]:[]);
   if(p==='/api/v1/crm/connections')return response(populated?[{id:'hubspot-preview',provider:'hubspot',status:'connected',external_account_name:'Example CRM',last_successful_sync_at:'2026-12-01T08:30:00Z',created_at:'2026-12-01T08:00:00Z'},{id:'sheets-preview',provider:'google_sheets',status:'disconnected',external_account_name:'Example lead sheet',created_at:'2026-12-01T08:00:00Z'}]:[]);
   if(p==='/api/v1/integrations')return response({modes:{crm:'mock',telephony:'plivo',calendar:'google',whatsapp:'mock',hubspot:'mock',salesforce:'mock',zoho:'mock',pipedrive:'mock',google_sheets:'mock',excel:'mock'},credentials_configured:{plivo:populated,google:populated,hubspot:false},connections:{google_calendar:populated}});
   if(p.endsWith('/business-rules'))return response({timezone:'Asia/Kolkata',calling_hours_start:'09:00',calling_hours_end:'17:00',calling_days_mask:62,max_attempts:3,retry_interval_minutes:60,auto_call_enabled:false,recording_enabled:false,crm_auto_update_enabled:false,whatsapp_enabled:false,meeting_booking_enabled:false,callback_enabled:true,allowed_crm_statuses:'new,contacted',consent_required:true});
   if(p==='/api/v1/users')return response(populated?[{id:'preview',full_name:'Alex Morgan',email:'preview@example.invalid',role:'ADMIN'}]:[]);
   if(/\/(api-keys|sync-history|events)$/.test(p)||p.includes('/import/jobs'))return response([]);
   return response({detail:'Unmapped isolated fixture: '+p},404);
  };
 });
 const page=await context.newPage();
 let current='bootstrap';
 page.on('pageerror',e=>report.errors.push({view:current,message:e.message}));
 page.on('response',r=>{if(r.status()>=400)report.failedResources.push({view:current,status:r.status(),url:r.url()});});
 const capture=async(name,fullPage=false)=>{
   await page.evaluate(async()=>{await document.fonts.ready;await Promise.all([...document.images].map(i=>i.decode().catch(()=>{})));await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));});await page.waitForTimeout(180);
   const check=await page.evaluate(()=>({overflow:document.documentElement.scrollWidth>innerWidth,brokenImages:[...document.images].filter(i=>!i.complete||i.naturalWidth===0).map(i=>i.getAttribute('src')),fonts:document.fonts.status,productionIndicator:!!document.querySelector('nextjs-portal'),width:innerWidth,height:innerHeight}));
   report.checks.push({name,...check});
   if(check.overflow) report.checks[report.checks.length-1].overflowElements=await page.evaluate(()=>[...document.querySelectorAll('.page-content *')].filter(el=>el.getBoundingClientRect().right>innerWidth+1 && !el.closest('.table-wrap,.leads-table-wrapper,.preview-table-wrapper')).slice(0,10).map(el=>({tag:el.tagName,class:el.className,right:el.getBoundingClientRect().right})));
   if(name.startsWith('auth-'))report.checks[report.checks.length-1].editorial=await page.locator('.auth-editorial').evaluate(el=>({display:getComputedStyle(el).display,visibility:getComputedStyle(el).visibility,opacity:getComputedStyle(el).opacity,rect:el.getBoundingClientRect().toJSON(),text:el.textContent.slice(0,50)}));
   await page.screenshot({path:path.join(out,name+'.png'),fullPage,animations:'disabled'});
 };
 const navigate=async(label)=>{
   const button=page.locator('.nav-list').getByRole('button',{name:label,exact:true});
   if(await page.getByRole('button',{name:'Open navigation',exact:true}).isVisible() && !await page.locator('.sidebar').evaluate(el=>el.classList.contains('sidebar-open')))await page.getByRole('button',{name:'Open navigation',exact:true}).click();
   await button.click();
 };
 await page.goto('http://127.0.0.1:3100/');
 await page.getByRole('heading',{name:/Good (morning|afternoon|evening)/}).waitFor();
 if(process.argv.includes('--diagnose')){
   await page.evaluate(()=>window.__fixtureState='populated');await page.setViewportSize({width:360,height:800});await navigate('Calls');await page.waitForTimeout(400);
   console.log(JSON.stringify(await page.evaluate(()=>({width:innerWidth,scroll:document.documentElement.scrollWidth,elements:[...document.querySelectorAll('body *')].filter(el=>el.getBoundingClientRect().right>innerWidth+0.1).slice(0,18).map(el=>({tag:el.tagName,cl:typeof el.className==='string'?el.className:'svg',right:el.getBoundingClientRect().right,overflow:getComputedStyle(el).overflowX,position:getComputedStyle(el).position}))}))));
   await page.setViewportSize({width:1440,height:900});await page.goto('http://127.0.0.1:3100/forgot-password');await page.waitForTimeout(500);
   console.log(JSON.stringify(await page.locator('.auth-editorial').evaluate(el=>({html:el.innerHTML.slice(0,80),children:[...el.children].map(e=>({cl:e.className,rect:e.getBoundingClientRect().toJSON(),visibility:getComputedStyle(e).visibility,opacity:getComputedStyle(e).opacity,color:getComputedStyle(e).color,contentVisibility:getComputedStyle(e).contentVisibility}))}))));
   await capture('auth-diagnostic');return;
 }
 for(const state of ['empty','populated','error','loading']){
  await page.evaluate(s=>sessionStorage.setItem('visual-fixture',s),state);
  await page.reload();
  await page.getByRole('heading',{name:/Good (morning|afternoon|evening)/}).waitFor();
  // Remount every module to use the selected state; data remains inside this browser only.
  for(const [label,key] of routes){
   current=state+'-'+key;
   await navigate(label==='Dashboard'?'Calls':'Dashboard');await navigate(label);
   if(state!=='loading')await page.waitForTimeout(350);
   await capture(current);
   if(state==='populated'||state==='empty')await capture(current+'-full',true);
   if(state==='populated'&&key==='calls'){await page.getByRole('button',{name:'Details',exact:true}).first().click();await page.waitForTimeout(200);await capture('call-details',true);}
   if(state==='populated'&&key==='crm'){
    await page.locator('.integration-card').filter({hasText:'Custom REST API'}).getByRole('button').click();await capture('custom-api-dialog');await page.keyboard.press('Escape');
    await page.locator('.integration-card').filter({hasText:'Salesforce'}).getByRole('button').click();await capture('provider-dialog');await page.keyboard.press('Escape');
    await page.locator('.integration-card').filter({hasText:'CSV'}).getByRole('button').click();await capture('import-dialog');
    await page.locator('[role="dialog"] input[type="file"]').setInputFiles({name:'isolated.csv',mimeType:'text/csv',buffer:Buffer.from('Name,Phone,Email\nJordan Lee,+12025550101,jordan@example.invalid')});await page.waitForTimeout(250);await capture('import-mapping');await page.keyboard.press('Escape');
   }
   if(state==='populated'&&key==='knowledge')for(const tab of ['Website','FAQs','Products']){await page.getByRole('button',{name:tab,exact:true}).click();await capture('knowledge-'+tab.toLowerCase());}
   if(state==='populated'&&key==='meetings'){await page.getByRole('button',{name:'Request meeting',exact:true}).click();await capture('meeting-form');}
  }
 }
 await page.evaluate(()=>sessionStorage.setItem('visual-fixture','populated'));
 await page.reload();
 await page.getByRole('heading',{name:/Good (morning|afternoon|evening)/}).waitFor();
 for(const [width,height] of [[360,800],[390,844],[768,1024],[1366,768],[1440,900],[1920,1080]]){
  await page.setViewportSize({width,height});
  for(const [label,key] of routes){current=`responsive-${key}-${width}x${height}`;await navigate(label);await page.waitForTimeout(220);await capture(current);}
 }
 await page.setViewportSize({width:1440,height:900});
 for(const mobile of [false,true]){
  await page.setViewportSize(mobile?{width:360,height:800}:{width:1440,height:900});
  for(const route of ['login','signup','forgot-password','reset-password']){
   current=route;await page.goto('http://127.0.0.1:3100/'+route);await page.waitForTimeout(350);await capture('auth-'+route+(mobile?'-mobile':''));
  }
 }
 report.requests=await page.evaluate(()=>window.__fixtureRequests);
 await page.goto('http://127.0.0.1:3100/');await page.waitForTimeout(300);
 report.timing=await page.evaluate(()=>({navigation:performance.getEntriesByType('navigation').map(n=>({domContentLoaded:n.domContentLoadedEventEnd,load:n.loadEventEnd,transferSize:n.transferSize})),heap:performance.memory?.usedJSHeapSize}));
 await context.close();
 }finally{await browser.close();fs.writeFileSync(path.join(out,'verification.json'),JSON.stringify(report,null,2));}
 console.log(JSON.stringify({captures:report.checks.length,errors:report.errors,failedResources:report.failedResources,blockedRequests:report.blockedRequests,layoutFailures:report.checks.filter(c=>c.overflow||c.brokenImages.length||c.productionIndicator),timing:report.timing}));
})().catch(e=>{console.error(e.message);process.exitCode=1;});
