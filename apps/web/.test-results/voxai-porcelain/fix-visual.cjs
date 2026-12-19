const fs=require('fs'),postcss=require('postcss');
const p='app/porcelain.css';const root=postcss.parse(fs.readFileSync(p,'utf8'));
const obsolete=['.acoustic-ribbon path + path','.jade-sculpture','.jade-sculpture::before','.jade-sculpture::after','.sphere-glint','.ribbon-thread','.ribbon-thread-gold','.ribbon-thread-fine','.ribbon-fill'];
root.walkRules(r=>{if(obsolete.includes(r.selector)&&r.parent.type==='root')r.remove();});
root.walkAtRules('font-face',r=>r.remove());
root.walkAtRules('keyframes',r=>{if(['ribbon-drift','sphere-breathe'].includes(r.params))r.remove();});
root.walkDecls(d=>{
 if(d.value.includes("'Instrument Serif'"))d.value=d.value.replace("'Instrument Serif', Georgia, serif",d.parent.selector.includes('h1')||d.parent.selector.includes('h2')?'Georgia, serif':'var(--font-sans), Arial, sans-serif');
 if(d.parent.selector==='.acoustic-ribbon path'&&['stroke','stroke-width'].includes(d.prop)){d.remove();return;}
 if(d.parent.selector==='.dashboard-page'&&d.prop==='grid-template-areas'&&d.value.includes('welcome welcome'))d.value+=" 'connections connections connections connections connections connections connections connections connections connections connections connections'";
});
fs.writeFileSync(p,root.toString()+`
.dashboard-connections { grid-area:connections; }
.welcome-copy { min-width:0; }
.document-row>.document-icon { flex:0 0 34px; }
.document-row>.document-copy { flex:1; }
.workspace-avatar { background:var(--soft-jade); color:var(--forest); border-radius:10px; }
.agent-orbit { box-shadow:0 0 0 5px #c3a16c14; }
.badge-neutral { background:var(--soft-jade); color:var(--emerald); border-radius:20px; }
.acoustic-ribbon { overflow:visible; }
.acoustic-ribbon.art-visible:not(.art-hidden) { animation:ribbon-flow 10s steps(240,end) infinite alternate; }
@keyframes ribbon-flow { from { translate:0 -2px; } to { translate:0 2px; } }
@media(max-width:1024px) { .app-shell { grid-template-columns:minmax(0,1fr); } .sidebar { position:fixed; visibility:hidden; } .sidebar.sidebar-open { visibility:visible; } }
@media(max-width:760px) { .document-row { flex-wrap:wrap; } .document-row>.document-copy { flex-basis:calc(100% - 60px); } .document-row .badge { margin-left:46px; } .call-distribution { gap:14px; } .call-distribution svg { width:115px; } .topbar-right .profile { flex-shrink:0; } }
@media(prefers-reduced-motion:reduce) { .acoustic-ribbon.art-visible:not(.art-hidden) { animation:none; } }
`);
const script='.test-results/voxai-porcelain/verify.cjs';let s=fs.readFileSync(script,'utf8');
s=s.replace("if(!await button.isVisible())", "if(await page.getByRole('button',{name:'Open navigation',exact:true}).isVisible() && !await page.locator('.sidebar').evaluate(el=>el.classList.contains('sidebar-open')))");
// Refresh shared readiness when changing fixtures, not just module-local records.
s=s.replace("await page.evaluate(s=>window.__fixtureState=s,state);", "await page.evaluate(s=>{window.__fixtureState=s;window.dispatchEvent(new Event('focus'));},state);");
fs.writeFileSync(script,s);
