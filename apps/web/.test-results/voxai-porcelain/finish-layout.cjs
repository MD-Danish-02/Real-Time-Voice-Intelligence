const fs=require('fs');
let s=fs.readFileSync('app/page.tsx','utf8');
s=s.replace('<AcousticRibbon /></div>\n        <div className="heading-actions">','</div>\n        <div className="welcome-art"><AcousticRibbon /></div>\n        <div className="heading-actions">');
fs.writeFileSync('app/page.tsx',s);
s=fs.readFileSync('app/WorkspaceModules.tsx','utf8');
s=s.replace("import { CallDistribution }", "import { ScheduleStamp } from '@/components/ScheduleStamp';\nimport { CallDistribution }");
s=s.replace('<span className="data-icon"><CalendarDays size={16} /></span><span className="data-copy"><strong>{item.lead_name', '<ScheduleStamp at={item.callback_at} timeZone={item.timezone}/><span className="data-copy"><strong>{item.lead_name');
s=s.replace('<span className="data-icon"><CalendarDays size={16} /></span><span className="data-copy"><strong>{meeting.title}', '<ScheduleStamp at={meeting.scheduled_at}/><span className="data-copy"><strong>{meeting.title}');
fs.writeFileSync('app/WorkspaceModules.tsx',s);
const css=`
/* Responsive data surfaces retain their own scrolling area. */
.page-content,.card,.data-panel,.connected-card { min-width:0; }
.table-wrap,.leads-table-wrapper,.preview-table-wrapper { max-width:100%; overflow-x:auto; overscroll-behavior-inline:contain; }
.schedule-stamp { display:flex; flex:0 0 52px; flex-direction:column; align-items:center; justify-content:center; min-height:60px; border:1px solid #c8d8cb; border-radius:10px; background:var(--soft-jade); color:var(--emerald); }
.schedule-stamp small { font-size:.65rem; letter-spacing:.08em; text-transform:uppercase; }
.schedule-stamp strong { font-size:1.35rem; font-weight:600; font-variant-numeric:tabular-nums; }
.dashboard-welcome { grid-template-columns:minmax(0,1fr) minmax(180px,240px) auto; column-gap:18px; padding:8px 0 16px; }
.dashboard-welcome>div:first-child { padding:0; }
.dashboard-welcome .welcome-art { align-self:center; min-width:0; }
.dashboard-welcome .acoustic-ribbon { position:static; width:100%; height:90px; margin:0; opacity:1; }
.dashboard-welcome .heading-actions { flex-direction:column; align-items:stretch; }
.dashboard-welcome .heading-actions .button,.dashboard-welcome .heading-actions .quiet-button { justify-content:center; }
.dashboard-welcome .page-subtitle { max-width:52ch; }
@media(min-width:1650px) { .dashboard-welcome { grid-template-columns:minmax(0,1fr) minmax(260px,380px) auto; } }
@media(max-width:1100px) { .dashboard-welcome { grid-template-columns:minmax(0,1fr) 170px; } .dashboard-welcome .welcome-art { grid-column:2; grid-row:1; } .dashboard-welcome .heading-actions { grid-column:1/-1; flex-direction:row; justify-content:flex-end; } }
@media(max-width:760px) {
 .dashboard-welcome { grid-template-columns:minmax(0,1fr) 120px; gap:6px 12px; padding:0 0 8px; }
 .dashboard-welcome .welcome-copy { grid-column:1/-1; }
 .dashboard-welcome .welcome-art { grid-column:1; grid-row:2; }
 .dashboard-welcome .acoustic-ribbon { height:48px; }
 .dashboard-welcome .heading-actions { grid-column:2; grid-row:2; width:auto; }
 .dashboard-welcome .heading-actions .button { padding:10px; }
 .connection-row,.data-row { flex-wrap:wrap; gap:12px; }
 .connection-copy { flex:1; min-width:120px; }
 .connection-sync { flex-basis:100%; }
 .connection-sync-text { white-space:normal; }
 .data-copy { flex:1; min-width:170px; }
 .data-row>.badge { margin-left:auto; }
 .leads-toolbar { flex-wrap:wrap; padding:16px; }
 .leads-toolbar .search-box { display:flex; min-width:0; width:100%; }
 .leads-toolbar .search-box input { min-width:0; }
 .leads-toolbar .field-input { max-width:100%; width:100%; }
 .transcript-row { grid-template-columns:1fr auto; }
 .transcript-row p { grid-column:1/-1; grid-row:2; }
}
`;
fs.appendFileSync('app/porcelain.css',css);
const manifest=JSON.parse(fs.readFileSync('public/brands/sources.json','utf8'));
manifest.sources.fullColor='https://github.com/gilbarbara/logos/tree/main/logos (pipedrive, zoho, salesforce, google-icon, google-calendar)';
manifest.assets=fs.readdirSync('public/brands').filter(n=>n.endsWith('.svg')).map(file=>({file,bytes:fs.statSync('public/brands/'+file).size}));
fs.writeFileSync('public/brands/sources.json',JSON.stringify(manifest,null,2)+'\n');
