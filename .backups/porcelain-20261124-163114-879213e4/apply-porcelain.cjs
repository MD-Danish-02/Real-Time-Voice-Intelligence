const fs = require('fs');
function edit(p, fn) { const s=fs.readFileSync(p,'utf8'); fs.writeFileSync(p,fn(s),'utf8'); }
edit('apps/web/app/layout.tsx', s => s.replace("import './globals.css';", "import './globals.css';\nimport './porcelain.css';").replace("title: 'VoxAI — AI voice automation for your team'", "title: 'VoxAI — Voice Intelligence, Refined'"));
edit('apps/web/app/page.tsx', s => {
s=s.replace("import { useCallback", "import { AcousticMark, AcousticRibbon, JadeSculpture, ProviderLogo, Wordmark } from '@/components/Porcelain';\nimport { useCallback");
s=s.replace('  mark: string;\n','').replace(/, mark: '[A-Z]'/g,'');
s=s.replace('<div className="brand-mark"><Bot size={18} /></div>\n        <span>vox<span className="brand-accent">ai</span></span>', '<Wordmark />');
s=s.replace('<div className="agent-orbit"><Bot size={22} /><span /></div>', '<div className="agent-orbit"><AcousticMark size={28} /></div>');
s=s.replace('<button aria-label="Agent help"><CircleHelp size={15} /></button>', '<button aria-label="View agent readiness" onClick={() => { onNavigate(\'Knowledge\'); onClose(); }}><ArrowUpRight size={15} /></button>');
s=s.replace('<div className="workspace-switcher">', '<div className="workspace-switcher" aria-label="Current workspace">').replace('        <ChevronDown size={14} />\n      </div>\n      <div className="nav-label">', '      </div>\n      <div className="nav-label">');
s=s.replace('<span>VoxAI Cloud</span><span>v0.1</span>', '<span>Voice intelligence, refined.</span>');
s=s.replace('className={`nav-item ${activeView === label ? \'nav-active\' : \'\'}`} onClick=', 'className={`nav-item ${activeView === label ? \'nav-active\' : \'\'}`} aria-current={activeView === label ? \'page\' : undefined} title={label === \'CRM\' ? \'CRM & Leads\' : label} onClick=');
s=s.replace('<span>{label}</span>\n          </button>', '<span>{label === \'CRM\' ? \'CRM & Leads\' : label}</span>\n          </button>');
s=s.replace('<div className="search-box"><Search size={15} /><input aria-label="Search" placeholder="Search anything..." /></div>','<span className="topbar-caption">Voice Intelligence OS</span>');
s=s.replace('<button className="icon-button notification" aria-label="Notifications"><Bell size={17} /><span /></button>', '');
s=s.replace('          <ChevronDown size={14} />\n        </div>\n        <button className="quiet-button quiet-small"', '        </div>\n        <button className="quiet-button quiet-small"');
s=s.replace('<h1>Good morning, {firstName} <span className="wave">✦</span></h1><p className="page-subtitle">Your workspace is ready when you are. Let&apos;s set up your AI agent.</p>', '<h1>A clear voice. <em>A closer connection.</em></h1><p className="page-subtitle">Welcome back, {firstName}. Your voice intelligence workspace, at a glance.</p><AcousticRibbon />');
s=s.replace('<section className="setup-banner">', '<section className="agent-observatory" aria-label="Agent readiness overview">');
const start=s.indexOf('        <div className="setup-glow" />');
const end=s.indexOf('      </section>',start);
if(start<0||end<0) throw Error('Dashboard baseline missing');
s=s.slice(0,start)+`        <div className="sculpture-stage"><JadeSculpture /><span>Acoustic study · decorative</span></div>
        <div className="observatory-copy"><p className="eyebrow">Your voice intelligence</p><h2>AI Agent <span className="badge badge-neutral">{label.text}</span></h2><p>Grounded in your knowledge.<br/>Connected to your customer context.</p><div className="observatory-facts"><div><BookOpen size={19}/><span><strong>{agentStatusLoading ? '—' : agentStatusError ? '—' : agentStatus?.knowledge_chunk_count ?? 0}</strong><small>Knowledge chunks</small></span></div><div><Users size={19}/><span><strong>{agentStatusLoading || agentStatusError ? '—' : leadCount}</strong><small>Workspace leads</small></span></div></div></div>
        <div className="observatory-readiness"><p className="eyebrow">Workspace setup</p><strong>{agentStatusLoading || agentStatusError ? '—' : setupProgress + '%'}</strong><div className="progress-track"><span style={{width: agentStatusError ? '0%' : setupProgress + '%'}} /></div><p>Readiness checks, not live call activity.</p><button className="text-button" onClick={() => onNavigate('Knowledge')}>Review agent readiness <ArrowUpRight size={14}/></button></div>
`+s.slice(end);
s=s.replace('<span>Active leads</span>', '<span>Total leads</span>');
s=s.replace('<h3>Recent activity</h3><p>Latest persisted workspace totals.</p>', '<h3>Workspace pulse</h3><p>Saved lead and synchronization totals.</p>');
s=s.replace('<div className="integration-mark" style={{ color: \'#10B981\', background: \'#10B98114\' }}>L</div>', '<div className="data-icon"><Users size={18}/></div>');
s=s.replace('<div className="integration-mark" style={{ color: integration.color, background: `${integration.color}14` }}>{integration.mark}</div>', '<ProviderLogo name={integration.name} />');
s=s.replace('<div className="integration-mark" style={{ color: integration?.color ?? \'#4F46E5\', background: `${integration?.color ?? \'#4F46E5\'}14` }}>{integration?.mark ?? connection.provider[0]}</div>', '<ProviderLogo name={connection.provider} />');
s=s.replace(/<Bot size={30} \/>/g,'<AcousticMark size={40} />').replace(/<Bot size={22} \/>/g,'<AcousticMark size={28} />');
s=s.replace('    setDisconnectingId(id);','    if (!window.confirm(\'Disconnect this lead source? Existing imported leads will be retained.\')) return;\n    setDisconnectingId(id);');
s=s.replace('const [mobileOpen, setMobileOpen] = useState(false);','const [mobileOpen, setMobileOpen] = useState(false);\n  const [collapsed, setCollapsed] = useState(false);');
s=s.replace('<main className="app-shell">','<main className={`app-shell ${collapsed ? \'sidebar-collapsed\' : \'\'}`}><a className="skip-link" href="#workspace-content">Skip to workspace</a><button className="sidebar-toggle" aria-label={collapsed ? \'Expand navigation\' : \'Collapse navigation\'} aria-expanded={!collapsed} onClick={() => setCollapsed(!collapsed)}><Menu size={16}/></button>');
s=s.replace(' />{view}</div>', ' /><div id="workspace-content" tabIndex={-1}>{view}</div></div>');
s=s.replace('if (syncResult.ok) setSyncJobs(syncResult.data);\n    else setHistoryError((current) => current ?? syncResult.error);','if (syncResult.ok) setSyncJobs(syncResult.data);\n    setHistoryError(!jobResult.ok ? jobResult.error : !syncResult.ok ? syncResult.error : null);');
return s;
});
for (const route of ['login','signup','forgot-password','reset-password']) {
edit('apps/web/app/'+route+'/page.tsx', s => {
s=s.replace("'use client';", "'use client';\n\nimport { AcousticMark, JadeSculpture, Wordmark } from '@/components/Porcelain';");
s=s.replace('<div className="auth-shell">','<div className="auth-shell"><aside className="auth-editorial"><Wordmark /><div><p className="eyebrow">VoxAI Porcelain</p><h2>Every conversation.<br/><em>A little more human.</em></h2><p>Knowledge, conversations and customer relationships. In one considered workspace.</p></div><JadeSculpture /><small>Voice intelligence, refined.</small></aside>');
s=s.replace('<Bot size={22} />','<AcousticMark size={30} />').replace('<span>vox<span className="brand-accent">ai</span></span>','<span className="auth-wordmark">VoxAI</span>');
s=s.replace(/<input className="field-input" type="(email|password|text)" value=\{(\w+)\}/g, (_,type,name)=>'<input id="'+name+'" aria-label="'+name.replace(/([A-Z])/g,' $1')+'" className="field-input" type="'+type+'" value={'+name+'}');
return s;
});
}
edit('apps/web/app/WorkspaceModules.tsx',s=>s.replace('async function revokeKey(id: string) { const result', 'async function revokeKey(id: string) { if (!window.confirm(\'Revoke this API key? Applications using it will lose access.\')) return; const result'));
