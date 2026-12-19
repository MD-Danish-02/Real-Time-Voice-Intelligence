const fs=require('fs');
const edit=(p,fn)=>fs.writeFileSync(p,fn(fs.readFileSync(p,'utf8')));
edit('apps/web/app/page.tsx',s=>{
 s=s.replace("import { useCallback", "import { CallDistribution } from '@/components/CallDistribution';\nimport { useCallback");
 s=s.replace('  const [upcomingMeetings', '  const [dashboardConnections, setDashboardConnections] = useState<CRMConnection[]>([]);\n  const [connectionError, setConnectionError] = useState<string | null>(null);\n  useEffect(() => { let active=true; void crmApi.listConnections().then(result => { if(!active)return; if(result.ok)setDashboardConnections(result.data);else setConnectionError(result.error); }).catch(() => { if(active)setConnectionError(\'Connection status unavailable\'); }); return ()=>{active=false;}; }, []);\n  const [upcomingMeetings');
 s=s.replace('<SummaryBars items={[{label:"Inbound",value:analytics.calls.inbound},{label:"Outbound",value:analytics.calls.outbound},{label:"Answered",value:analytics.calls.answered,gold:true},{label:"Failed",value:analytics.calls.failed}]} />','<CallDistribution inbound={analytics.calls.inbound} outbound={analytics.calls.outbound} />');
 const marker='<section className="dashboard-grid lower-grid">';
 const position=s.indexOf(marker); const end=s.indexOf('</section>',position)+10;
 s=s.slice(0,end)+`<section className="card dashboard-connections"><div className="card-heading"><div><h3>Connected integrations</h3><p>Saved CRM connection status</p></div><button className="text-button" onClick={()=>onNavigate('Integrations')}>Manage <ArrowUpRight size={14}/></button></div><div className="integration-strip">{connectionError ? <p className="muted-copy">{connectionError}</p> : dashboardConnections.length ? dashboardConnections.map(connection=><div key={connection.id}><ProviderLogo name={connection.provider}/><span>{connection.provider}</span><span className="badge badge-neutral">{connection.status}</span></div>) : <p className="muted-copy">No CRM sources connected. Connect a provider to bring your customer context into VoxAI.</p>}</div></section>`+s.slice(end);
 return s;
});
edit('apps/web/app/WorkspaceModules.tsx',s=>{
 s=s.replace("import { SummaryBars", "import { CallDistribution } from '@/components/CallDistribution';\nimport { SummaryBars");
 const begin=s.indexOf('<div className="data-list">{items.map((call)'); const end=s.indexOf('</div>}',begin)+7;
 if(begin<0||end<7)throw Error('Call list not found');
 s=s.slice(0,begin)+`<div className="table-wrap"><table className="calls-table"><thead><tr><th scope="col">Direction</th><th scope="col">Started</th><th scope="col">Duration</th><th scope="col">Status</th><th scope="col">Provider</th><th scope="col"><span className="sr-only">Details</span></th></tr></thead><tbody>{items.map(call=><tr key={call.id}><td><span className="direction-label"><Phone size={14}/>{call.direction}</span></td><td>{fmtDate(call.started_at)}</td><td>{fmtDuration(call.duration_seconds)}</td><td><span className={\`badge \${call.status==='failed'?'badge-rose':call.status==='completed'?'badge-emerald':'badge-neutral'}\`}>{call.status}</span></td><td>{providerPresentation(call.telephony_provider).label}</td><td><button className="text-button" onClick={()=>void open(call.id)}>Details</button></td></tr>)}</tbody></table></div>}`+s.slice(end);
 s=s.replace('<SummaryBars items={[{label:"Inbound",value:data.calls.inbound},{label:"Outbound",value:data.calls.outbound},{label:"Answered",value:data.calls.answered,gold:true},{label:"Failed",value:data.calls.failed}]} />','<CallDistribution inbound={data.calls.inbound} outbound={data.calls.outbound}/><SummaryBars items={[{label:"Answered",value:data.calls.answered},{label:"Missed",value:data.calls.missed,gold:true},{label:"Failed",value:data.calls.failed}]} />');
 return s;
});
