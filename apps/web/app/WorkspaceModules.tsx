'use client';
import { providerPresentation } from '@/lib/providers';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Activity, BarChart3, CalendarDays, CheckCircle2, KeyRound, Loader2, Phone, Plus, RefreshCw, Settings, Users, X } from 'lucide-react';
import { analyticsApi, apiKeysApi, callbacksApi, callsApi, integrationsApi, leadApi, meetingsApi, settingsApi, usersApi } from '@/lib/api';
import type { AgentStatus, AnalyticsOverview, ApiKey, BusinessRules, Call, CallCallback, CallDetail, IntegrationStatus, Lead, Meeting, WorkspaceUser } from '@/lib/types';
import { ScheduleStamp } from '@/components/ScheduleStamp';
import { CallDistribution } from '@/components/CallDistribution';
import { SummaryBars, ProviderLogo } from '@/components/Porcelain';

type View = 'Dashboard' | 'CRM' | 'Knowledge' | 'Calls' | 'Callbacks' | 'Meetings' | 'Analytics' | 'Integrations' | 'Settings';
type Props = { onNavigate: (view: View) => void };

function PageHeading({ title, description, icon: Icon }: { title: string; description: string; icon: typeof Phone }) {
  return <div className="page-heading"><div><p className="eyebrow">Workspace</p><h1>{title}</h1><p className="page-subtitle">{description}</p></div><span className="metric-icon jade"><Icon size={17} /></span></div>;
}

function ErrorNotice({ value }: { value: string | null }) { return value ? <div className="modal-error" role="alert">{value}</div> : null; }
function fmtDate(value: string | null | undefined): string { return value ? new Date(value).toLocaleString() : 'Not recorded'; }
function normalizeBusinessRules(value: BusinessRules): BusinessRules {
  return { ...value, calling_hours_start: value.calling_hours_start.slice(0, 5), calling_hours_end: value.calling_hours_end.slice(0, 5) };
}
function transcriptSpeaker(segmentSpeaker: string, call: CallDetail): { label: string; side: 'caller' | 'agent' | 'other' } {
  const speaker = segmentSpeaker.trim().toLowerCase();
  if (['ai', 'agent', 'assistant', 'bot'].includes(speaker)) return { label: 'AI Agent · Riya', side: 'agent' };
  if (['customer', 'caller', 'lead', 'user'].includes(speaker)) {
    const caller = call.lead_name || call.lead_phone || (call.direction === 'inbound' ? call.from_number : call.to_number);
    return { label: caller ? `Caller · ${caller}` : 'Caller', side: 'caller' };
  }
  return { label: segmentSpeaker || 'Unknown speaker', side: 'other' };
}
function fmtDuration(value: number | null | undefined): string { return value == null ? '—' : `${Math.floor(value / 60)}m ${value % 60}s`; }

export function CallsModule() {
  const [items, setItems] = useState<Call[]>([]);
  const [selected, setSelected] = useState<CallDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const detailRequest = useRef(0);
  const load = useCallback(async (silent = false) => {
    if (!silent) { setLoading(true); setError(null); }
    try {
      const result = await callsApi.list(page, 25);
      if (result.ok) { setItems(result.data.items); setTotal(result.data.total); setError(null); }
      else setError(result.error);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load call history.');
    } finally { if (!silent) setLoading(false); }
  }, [page]);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { if (!document.hidden) void load(true); }, 30000);
    return () => window.clearInterval(timer);
  }, [load]);
  async function open(id: string) {
    const requestId = ++detailRequest.current;
    setDetailLoading(true); setSelected(null); setError(null);
    try {
      const result = await callsApi.detail(id);
      if (requestId !== detailRequest.current) return;
      if (result.ok && result.data.id === id) setSelected(result.data);
      else if (result.ok) setError('The server returned details for a different call. Please try again.');
      else setError(result.error);
    } catch (loadError) {
      if (requestId === detailRequest.current) setError(loadError instanceof Error ? loadError.message : 'Could not load call details.');
    } finally { if (requestId === detailRequest.current) setDetailLoading(false); }
  }
  return <div className="page-content">
    <PageHeading title="Calls" description="Review real call outcomes, transcripts, and post-call analysis." icon={Phone} />
    <ErrorNotice value={error} />
    <section className="card data-panel"><div className="card-heading"><div><h3>Call history</h3><p>{total ? `${total} recorded call${total === 1 ? '' : 's'}` : 'Calls handled by your workspace will appear here.'}</p></div><button className="quiet-button" onClick={() => void load()} disabled={loading}><RefreshCw size={14} />Refresh</button></div>
      {loading ? <div className="inline-loading" role="status"><Loader2 size={18} className="spin" />Loading calls…</div> : items.length === 0 ? <div className="empty-state"><div className="empty-icon"><Phone size={20} /></div><h3>No calls yet</h3><p>Call records will appear after the telephony provider reports a call lifecycle.</p></div> : <div className="table-wrap"><table className="calls-table"><thead><tr><th scope="col">Direction</th><th scope="col">Started</th><th scope="col">Duration</th><th scope="col">Status</th><th scope="col">Provider</th><th scope="col"><span className="sr-only">Details</span></th></tr></thead><tbody>{items.map(call=><tr key={call.id}><td><span className="direction-label"><Phone size={14}/>{call.direction}</span></td><td>{fmtDate(call.started_at)}</td><td>{fmtDuration(call.duration_seconds)}</td><td><span className={`badge ${call.status==='failed'?'badge-rose':call.status==='completed'?'badge-emerald':'badge-neutral'}`}>{call.status}</span></td><td>{providerPresentation(call.telephony_provider).label}</td><td><button className="text-button" onClick={()=>void open(call.id)}>Details</button></td></tr>)}</tbody></table></div>}
      {total > 25 && <div className="pager"><button className="quiet-button" disabled={page <= 1} onClick={() => setPage(page - 1)}>Previous</button><span>Page {page} of {Math.ceil(total / 25)}</span><button className="quiet-button" disabled={page * 25 >= total} onClick={() => setPage(page + 1)}>Next</button></div>}
    </section>
    {detailLoading && <div className="inline-loading" role="status"><Loader2 size={18} className="spin" />Loading call details…</div>}
    {selected && <section className="card detail-panel"><div className="card-heading"><div><h3>Call details</h3><p>{selected.lead_name || selected.lead_phone || (selected.direction === 'inbound' ? selected.from_number : selected.to_number) || 'Caller not identified'} · {selected.direction} · {selected.status} · {fmtDate(selected.started_at)} · {fmtDuration(selected.duration_seconds)}</p><p className="muted-copy">{selected.direction === 'inbound' ? `Caller ${selected.from_number || selected.lead_phone || 'unknown'} spoke with VoxAI` : `VoxAI called ${selected.to_number || selected.lead_phone || selected.lead_name || 'caller'}`}</p></div><button className="icon-button" onClick={() => { ++detailRequest.current; setSelected(null); }} aria-label="Close call details"><X size={16} /></button></div>
      {selected.analysis && <div className="detail-summary"><strong>Summary</strong><p>{selected.analysis.summary || 'Analysis did not produce a summary.'}</p><div className="detail-tags"><span>Intent: {selected.analysis.intent || 'Unknown'}</span><span>Lead status: {selected.analysis.lead_status || 'Unknown'}</span><span>Interest: {selected.analysis.interest_level || 'Unknown'}</span><span>Next: {selected.analysis.next_action || 'None'}</span></div></div>}
      <h4 className="detail-subheading">Transcript</h4>{selected.transcript_segments.length ? <div className="transcript-list" aria-label={`Conversation transcript for call ${selected.id}`}>{[...selected.transcript_segments].sort((a, b) => a.started_at_ms - b.started_at_ms).map((segment, index) => { const speaker = transcriptSpeaker(segment.speaker, selected); return <article className={`transcript-row transcript-row-${speaker.side}`} key={`${selected.id}-${segment.started_at_ms}-${index}`}><span className="transcript-speaker">{speaker.label}</span><p>{segment.text}</p><small>{Math.floor(segment.started_at_ms / 60000)}:{String(Math.floor((segment.started_at_ms % 60000) / 1000)).padStart(2, '0')}</small></article>; })}</div> : <div className="transcript-empty" role="status"><strong>{['queued', 'dialing', 'ringing', 'in_progress', 'answered'].includes(selected.status) ? 'The call is still in progress' : 'No speech captured'}</strong><p>{['queued', 'dialing', 'ringing', 'in_progress', 'answered'].includes(selected.status) ? 'Transcript turns will appear after speech is detected and saved.' : 'No transcript turns are currently saved. If the call just ended, persistence may still be catching up; refresh shortly.'}</p></div>}
    </section>}
  </div>;
}

export function CallbacksModule({ canEdit }: { canEdit: boolean }) {
  const [items, setItems] = useState<CallCallback[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [savingId, setSavingId] = useState<string | null>(null);
  const load = useCallback(async (silent = false) => {
    if (!silent) { setLoading(true); setError(null); }
    try {
      const result = await callbacksApi.list();
      if (result.ok) { setItems(result.data); setError(null); }
      else setError(result.error);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load callbacks.');
    } finally { if (!silent) setLoading(false); }
  }, []);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { if (!document.hidden) void load(true); }, 30000);
    return () => window.clearInterval(timer);
  }, [load]);

  async function setStatus(callback: CallCallback, status: 'completed' | 'canceled') {
    setSavingId(callback.id); setError(null); setNotice(null);
    try {
      const result = await callbacksApi.update(callback.id, { status });
      if (result.ok) { setNotice(`Callback marked ${status}.`); await load(); }
      else setError(result.error);
    } catch (updateError) {
      setError(updateError instanceof Error ? updateError.message : 'Could not update the callback.');
    } finally { setSavingId(null); }
  }

  return <div className="page-content">
    <PageHeading title="Callbacks" description="Review and update callback times requested during real calls." icon={CalendarDays} />
    <ErrorNotice value={error} />
    {notice && <p className="field-hint" role="status">{notice}</p>}
    {!canEdit && <p className="field-hint">Callback status changes are available to workspace admins.</p>}
    <section className="card data-panel"><div className="card-heading"><div><h3>Scheduled follow-ups</h3><p>Synced from call outcomes and the callback scheduler.</p></div><button className="quiet-button" onClick={() => void load()} disabled={loading}><RefreshCw size={14} />Refresh</button></div>
      {loading ? <div className="inline-loading" role="status"><Loader2 size={18} className="spin" />Loading callbacks…</div> : items.length === 0 ? <div className="empty-state"><div className="empty-icon"><CalendarDays size={20} /></div><h3>No callbacks scheduled</h3><p>Callbacks created during calls will appear here.</p></div> : <div className="data-list">{items.map((item) => <div className="data-row" key={item.id}><ScheduleStamp at={item.callback_at} timeZone={item.timezone}/><span className="data-copy"><strong>{item.lead_name || item.lead_phone || 'Lead follow-up'}</strong><small>{new Date(item.callback_at).toLocaleString()} ({item.timezone}){item.reason ? ` · ${item.reason}` : ''}</small></span><span className={`badge ${item.status === 'completed' ? 'badge-emerald' : item.status === 'canceled' ? 'badge-rose' : 'badge-amber'}`}>{item.status}</span>{item.status === 'scheduled' && canEdit && <><button className="quiet-button" disabled={savingId === item.id} onClick={() => void setStatus(item, 'completed')}><CheckCircle2 size={14} />Complete</button><button className="quiet-button danger-text" disabled={savingId === item.id} onClick={() => void setStatus(item, 'canceled')}>Cancel</button></>}</div>)}</div>}
    </section>
  </div>;
}

export function MeetingsModule({ onNavigate }: Props) {
  const [items, setItems] = useState<Meeting[]>([]);
  const [leads, setLeads] = useState<Lead[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  const [saving, setSaving] = useState(false);
  const [leadId, setLeadId] = useState('');
  const [title, setTitle] = useState('Discovery meeting');
  const [scheduledAt, setScheduledAt] = useState('');
  const [duration, setDuration] = useState(30);
  const load = useCallback(async (silent = false) => {
    if (!silent) { setLoading(true); setError(null); }
    try {
      const [meetings, leadRows] = await Promise.all([meetingsApi.list(), leadApi.list(100, 0)]);
      if (meetings.ok) setItems(meetings.data); else setError(meetings.error);
      if (leadRows.ok) setLeads(leadRows.data); else setError((current) => current ?? leadRows.error);
      if (meetings.ok && leadRows.ok) setError(null);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load meetings.');
    } finally { if (!silent) setLoading(false); }
  }, []);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { if (!document.hidden) void load(true); }, 30000);
    return () => window.clearInterval(timer);
  }, [load]);
  async function submit(event: React.FormEvent) {
    event.preventDefault(); if (!leadId || !scheduledAt || saving) return;
    setSaving(true); setError(null); setNotice(null);
    try {
      const result = await meetingsApi.create({ lead_id: leadId, title: title.trim(), scheduled_at: new Date(scheduledAt).toISOString(), duration_minutes: duration });
      if (result.ok) {
        setShowForm(false); setScheduledAt('');
        setNotice(result.data.status === 'booked' ? 'Meeting booked and saved.' : 'Meeting request saved; calendar confirmation is still pending.');
        await load();
      } else setError(result.error);
    } catch (submitError) {
      setError(submitError instanceof Error ? submitError.message : 'Could not save the meeting request.');
    } finally { setSaving(false); }
  }
  return <div className="page-content">
    <PageHeading title="Meetings" description="See meetings persisted by the scheduling and calendar services." icon={CalendarDays} />
    <ErrorNotice value={error} />
    {notice && <p className="field-hint" role="status">{notice}</p>}
    <section className="card data-panel"><div className="card-heading"><div><h3>Meeting schedule</h3><p>Only meetings returned by the backend are shown.</p></div><div className="heading-actions"><button className="quiet-button" onClick={() => onNavigate('CRM')}>View leads</button><button className="button button-primary" onClick={() => { setShowForm(!showForm); setError(null); }}><Plus size={15} />Request meeting</button></div></div>
      {showForm && <form className="meeting-form" onSubmit={(event) => void submit(event)}><label className="field-label">Lead<select className="field-input" required value={leadId} onChange={(event) => setLeadId(event.target.value)}><option value="">Select a lead</option>{leads.map((lead) => <option value={lead.id} key={lead.id}>{lead.name || lead.phone || lead.id}</option>)}</select></label><label className="field-label">Meeting title<input className="field-input" value={title} onChange={(event) => setTitle(event.target.value)} required /></label><label className="field-label">Start time<input className="field-input" type="datetime-local" value={scheduledAt} onChange={(event) => setScheduledAt(event.target.value)} required /></label><label className="field-label">Duration<select className="field-input" value={duration} onChange={(event) => setDuration(Number(event.target.value))}><option value={15}>15 minutes</option><option value={30}>30 minutes</option><option value={45}>45 minutes</option><option value={60}>60 minutes</option></select></label><button className="button button-primary" disabled={saving || !leads.length}>{saving ? 'Saving…' : 'Save meeting request'}</button><p className="field-hint">The backend marks the meeting booked only after the configured calendar provider confirms it.</p></form>}
      {loading ? <div className="inline-loading" role="status"><Loader2 size={18} className="spin" />Loading meetings…</div> : items.length === 0 ? <div className="empty-state"><div className="empty-icon"><CalendarDays size={20} /></div><h3>No meetings scheduled</h3><p>Meetings from calls or manual requests appear here after they are saved.</p></div> : <div className="data-list">{items.map((meeting) => <div className="data-row" key={meeting.id}><ScheduleStamp at={meeting.scheduled_at}/><span className="data-copy"><strong>{meeting.title}</strong><small>{fmtDate(meeting.scheduled_at)} · {meeting.duration_minutes} minutes</small>{meeting.join_url && <a href={meeting.join_url} target="_blank" rel="noreferrer">Open meeting link</a>}</span><span className={`badge ${meeting.status === 'booked' ? 'badge-emerald' : 'badge-amber'}`}>{meeting.status}</span></div>)}</div>}
    </section>
  </div>;
}

export function AnalyticsModule() {
  const [data, setData] = useState<AnalyticsOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const load = useCallback(async (silent = false) => {
    if (!silent) { setLoading(true); setError(null); }
    try {
      const result = await analyticsApi.overview();
      if (result.ok) { setData(result.data); setError(null); } else setError(result.error);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load analytics.');
    } finally { if (!silent) setLoading(false); }
  }, []);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { if (!document.hidden) void load(true); }, 30000);
    return () => window.clearInterval(timer);
  }, [load]);
  const metrics = useMemo(() => data ? [
    ['Calls', data.calls.total, `${data.calls.answered} answered · ${data.calls.missed} missed`],
    ['Leads', data.leads.total, `${data.leads.interested} interested · ${data.leads.converted} converted`],
    ['Meetings', data.meetings.booked, `${data.meetings.requested} requested · ${data.meetings.completed} completed`],
    ['CRM sync', data.crm_sync.imported, `${data.crm_sync.updated} updated · ${data.crm_sync.sync_failures} failed`],
  ] : [], [data]);
  return <div className="page-content"><PageHeading title="Analytics" description="Tenant-scoped totals aggregated from call, lead, meeting, messaging, and CRM records." icon={BarChart3} /><div className="heading-actions"><button className="quiet-button" onClick={() => void load()} disabled={loading}><RefreshCw size={14} />Refresh</button></div><ErrorNotice value={error} />
    {loading ? <div className="inline-loading" role="status"><Loader2 size={18} className="spin" />Loading analytics…</div> : data && <><section className="metrics-grid">{metrics.map(([label, value, hint], i) => <div className="metric-card" key={label as string}><div className="metric-top"><span>{label}</span><span className={`metric-icon ${['jade', 'cyan', 'amber', 'emerald'][i]}`}><Activity size={16} /></span></div><strong>{Number(value).toLocaleString()}</strong><p>{hint}</p></div>)}</section><div className="dashboard-grid analytics-grid"><section className="card"><div className="card-heading"><div><h3>Call outcomes</h3><p>All recorded calls</p></div></div><CallDistribution inbound={data.calls.inbound} outbound={data.calls.outbound}/><SummaryBars items={[{label:"Answered",value:data.calls.answered},{label:"Missed",value:data.calls.missed,gold:true},{label:"Failed",value:data.calls.failed}]} /><p className="muted-copy">Average duration: {data.calls.average_duration_seconds == null ? 'No calls yet' : fmtDuration(Math.round(data.calls.average_duration_seconds))}</p></section><section className="card"><div className="card-heading"><div><h3>Lead outcomes</h3><p>Derived from saved lead state and call analysis</p></div></div><SummaryBars items={[{label:"New",value:data.leads.new},{label:"Contacted",value:data.leads.contacted},{label:"Interested",value:data.leads.interested,gold:true},{label:"Callbacks",value:data.leads.callback},{label:"Meetings",value:data.leads.meeting_requested}]} /></section><section className="card"><div className="card-heading"><div><h3>Channels</h3><p>Persisted provider delivery data</p></div></div><div className="detail-tags"><span>WhatsApp sent: {data.whatsapp.sent}</span><span>Delivered: {data.whatsapp.delivered}</span><span>Read: {data.whatsapp.read}</span><span>Failed: {data.whatsapp.failed}</span></div><p className="muted-copy">Last CRM sync: {fmtDate(data.crm_sync.last_sync_at)}</p></section></div></>}
  </div>;
}

export function IntegrationsModule({ onNavigate, notice }: Props & { notice?: string | null }) {
  const [data, setData] = useState<IntegrationStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [connectingCalendar, setConnectingCalendar] = useState(false);
  const load = useCallback(async () => { setLoading(true); setError(null); try { const result = await integrationsApi.list(); if (result.ok) setData(result.data); else setError(result.error); } catch (loadError) { setError(loadError instanceof Error ? loadError.message : 'Could not load integration status.'); } finally { setLoading(false); } }, []);
  useEffect(() => { void load(); }, [load]);
  async function connectCalendar() {
    setConnectingCalendar(true); setError(null);
    try {
      const result = await integrationsApi.googleCalendarAuthorize();
      if (result.ok) window.location.assign(result.data.authorization_url);
      else setError(result.error);
    } catch (connectError) {
      setError(connectError instanceof Error ? connectError.message : 'Could not start Google Calendar authorization.');
    } finally { setConnectingCalendar(false); }
  }
  return <div className="page-content"><PageHeading title="Integrations" description="Provider modes and credential presence reported by the API." icon={Settings} /><ErrorNotice value={notice ?? error} />
    {loading ? <div className="inline-loading" role="status"><Loader2 size={18} className="spin" />Loading integrations…</div> : data && <><section className="integration-grid">{Object.entries(data.modes).map(([name, mode]) => <div className="card integration-status-card" key={name}><div className="card-heading"><div><h3 className="provider-heading"><ProviderLogo name={mode === 'mock' ? name : mode === 'google' && name === 'calendar' ? 'google_calendar' : mode} />{providerPresentation(name).label}</h3><p>Configured provider mode</p></div><span className={`badge ${mode === 'mock' ? 'badge-amber' : 'badge-emerald'}`}>{mode}</span></div><p className="muted-copy">{mode === 'mock' ? 'Development mock mode. Actions are not live external transactions.' : 'Provider adapter selected; check credentials and provider status before production use.'}</p>{name === 'crm' && <button className="quiet-button" onClick={() => onNavigate('CRM')}>Manage CRM connections</button>}{name === 'calendar' && mode === 'google' && <div className="calendar-connection"><span className={`badge ${data.connections?.google_calendar ? 'badge-emerald' : 'badge-amber'}`}>{data.connections?.google_calendar ? 'Google Calendar connected' : 'Google Calendar not connected'}</span>{!data.connections?.google_calendar && <button className="button button-outline" disabled={connectingCalendar || !data.credentials_configured.google} onClick={() => void connectCalendar()}>{connectingCalendar ? 'Opening Google…' : 'Connect Google Calendar'}</button>}</div>}{name === 'whatsapp' && <div className="calendar-connection"><span className={`badge ${data.whatsapp?.tenant_enabled ? 'badge-emerald' : 'badge-amber'}`}>{data.whatsapp?.tenant_enabled ? 'Tenant notifications enabled' : 'Tenant notifications disabled'}</span><span className={`badge ${data.whatsapp?.provider_ready && data.whatsapp?.templates_configured ? 'badge-emerald' : 'badge-amber'}`}>{mode === 'mock' ? 'Mock sender' : data.whatsapp?.provider_ready && data.whatsapp?.templates_configured ? 'Provider and templates ready' : 'Setup required'}</span><span className={`badge ${data.whatsapp?.webhook_signature_configured ? 'badge-emerald' : 'badge-amber'}`}>{data.whatsapp?.webhook_signature_configured ? 'Signed webhook configured' : 'Webhook secret missing'}</span><p className="muted-copy">Automatic messages require a persisted contact WhatsApp opt-in. Meta mode also requires API credentials and approved event templates. Delivery status is updated from signed provider webhooks.</p>{(!data.whatsapp?.provider_ready || !data.whatsapp?.templates_configured) && <p className="field-hint" role="status">WhatsApp setup: {data.whatsapp?.readiness_reason ?? 'configuration unavailable'}{!data.whatsapp?.templates_configured ? ' · configure both approved templates' : ''}</p>}</div>}</div>)}</section><section className="card data-panel"><div className="card-heading"><div><h3>Credential status</h3><p>Presence only. Secret values are never returned to the browser.</p></div><button className="quiet-button" onClick={() => void load()}><RefreshCw size={14} />Refresh</button></div><div className="credential-grid">{Object.entries(data.credentials_configured).map(([name, configured]) => <div className="credential-row" key={name}><span>{providerPresentation(name).label}</span><span className={`badge ${configured ? 'badge-emerald' : 'badge-amber'}`}>{configured ? 'Configured' : 'Missing'}</span></div>)}</div></section></>}
  </div>;
}

export function SettingsModule({ onAgentRefresh, agentStatus, agentStatusLoading, agentStatusError }: { onAgentRefresh: () => Promise<void>; agentStatus: AgentStatus | null; agentStatusLoading: boolean; agentStatusError: string | null }) {
  const [rules, setRules] = useState<BusinessRules | null>(null);
  const [savedRules, setSavedRules] = useState<BusinessRules | null>(null);
  const [users, setUsers] = useState<WorkspaceUser[]>([]);
  const [keys, setKeys] = useState<ApiKey[]>([]);
  const [keyName, setKeyName] = useState('');
  const [newKey, setNewKey] = useState<string | null>(null);
  const [keySaving, setKeySaving] = useState(false);
  const [revokingKeyId, setRevokingKeyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(true);
  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const [r, u, k] = await Promise.all([settingsApi.businessRules(), usersApi.list(), apiKeysApi.list()]);
      if (r.ok) { const persisted = normalizeBusinessRules(r.data); setRules(persisted); setSavedRules(persisted); } else setError(r.error);
      if (u.ok) setUsers(u.data); else setError((e) => e ?? u.error);
      if (k.ok) setKeys(k.data); else setError((e) => e ?? k.error);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load workspace settings.');
    } finally { setLoading(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  async function saveRules(event: React.FormEvent) {
    event.preventDefault(); if (!rules || saving) return; setSaving(true); setError(null); setSaveNotice(null);
    try {
      const result = await settingsApi.updateBusinessRules({ timezone: rules.timezone, calling_hours_start: rules.calling_hours_start, calling_hours_end: rules.calling_hours_end, max_attempts: rules.max_attempts, retry_interval_minutes: rules.retry_interval_minutes, auto_call_enabled: rules.auto_call_enabled, recording_enabled: rules.recording_enabled, crm_auto_update_enabled: rules.crm_auto_update_enabled, whatsapp_enabled: rules.whatsapp_enabled, meeting_booking_enabled: rules.meeting_booking_enabled, callback_enabled: rules.callback_enabled, consent_required: rules.consent_required, allowed_crm_statuses: rules.allowed_crm_statuses });
      if (!result.ok) { setError(result.error); return; }
      const persisted = normalizeBusinessRules(result.data);
      setRules(persisted); setSavedRules(persisted);
      setSaveNotice(`Settings saved at ${new Date().toLocaleTimeString()}.`);
      try { await onAgentRefresh(); } catch { /* Readiness refresh failure does not undo the save. */ }
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Could not save settings. Please try again.');
    } finally { setSaving(false); }
  }
  async function createKey(event: React.FormEvent) {
    event.preventDefault(); if (!keyName.trim() || keySaving) return;
    setKeySaving(true); setError(null);
    try {
      const result = await apiKeysApi.create(keyName.trim());
      if (result.ok) { setNewKey(result.data.key); setKeyName(''); await load(); }
      else setError(result.error);
    } catch (keyError) { setError(keyError instanceof Error ? keyError.message : 'Could not create the API key.'); }
    finally { setKeySaving(false); }
  }
  async function revokeKey(id: string) {
    if (revokingKeyId || !window.confirm('Revoke this API key? Applications using it will lose access.')) return;
    setRevokingKeyId(id); setError(null);
    try {
      const result = await apiKeysApi.revoke(id);
      if (result.ok) await load(); else setError(result.error);
    } catch (keyError) { setError(keyError instanceof Error ? keyError.message : 'Could not revoke the API key.'); }
    finally { setRevokingKeyId(null); }
  }
  function toggle(field: keyof BusinessRules, value: boolean) { if (rules) setRules({ ...rules, [field]: value }); }
  const hasUnsavedChanges = Boolean(rules && savedRules && JSON.stringify(rules) !== JSON.stringify(savedRules));
  return <div className="page-content"><PageHeading title="Settings" description="Workspace calling policy, team access, and API keys." icon={Settings} /><div className="heading-actions"><button className="quiet-button" onClick={() => void Promise.all([load(), onAgentRefresh()])} disabled={loading || agentStatusLoading}><RefreshCw size={14} />Refresh status</button></div><ErrorNotice value={error} />
    {loading ? <div className="inline-loading" role="status"><Loader2 size={18} className="spin" />Loading workspace settings…</div> : <>
      <section className="card data-panel" aria-live="polite"><div className="card-heading"><div><h3>Agent status</h3><p>{agentStatusLoading ? 'Checking live backend readiness…' : agentStatusError ? 'Readiness could not be verified.' : agentStatus?.agent_active ? 'Automatic calling is active and backend readiness checks passed.' : agentStatus?.auto_call_enabled ? 'Automatic calling is enabled, but the agent is waiting for backend readiness.' : 'Automatic calling is currently disabled.'}</p></div><span className={`badge ${agentStatus?.agent_active ? 'badge-emerald' : 'badge-amber'}`}>{agentStatusLoading ? 'Checking' : agentStatusError ? 'Unavailable' : agentStatus?.agent_active ? 'Active' : agentStatus?.ai_ready ? 'Ready' : 'Not ready'}</span></div>{agentStatusError && <ErrorNotice value={agentStatusError} />}</section>
      {rules && <form className="card settings-form" onSubmit={(event) => void saveRules(event)}><div className="card-heading"><div><h3>Calling and automation rules</h3><p>These controls are enforced by the backend for your tenant.</p></div></div><div className="settings-grid"><label className="field-label">Timezone<input className="field-input" value={rules.timezone} onChange={(e) => setRules({ ...rules, timezone: e.target.value })} /></label><label className="field-label">Calling starts<input className="field-input" type="time" value={rules.calling_hours_start} onChange={(e) => setRules({ ...rules, calling_hours_start: e.target.value })} /></label><label className="field-label">Calling ends<input className="field-input" type="time" value={rules.calling_hours_end} onChange={(e) => setRules({ ...rules, calling_hours_end: e.target.value })} /></label><label className="field-label">Maximum attempts<input className="field-input" type="number" min={1} max={20} value={rules.max_attempts} onChange={(e) => setRules({ ...rules, max_attempts: Number(e.target.value) })} /></label><label className="field-label">Retry interval (minutes)<input className="field-input" type="number" min={1} max={10080} value={rules.retry_interval_minutes} onChange={(e) => setRules({ ...rules, retry_interval_minutes: Number(e.target.value) })} /></label><label className="field-label">Allowed CRM statuses<input className="field-input" value={rules.allowed_crm_statuses} onChange={(e) => setRules({ ...rules, allowed_crm_statuses: e.target.value })} /></label></div><div className="toggle-grid">{([['auto_call_enabled', 'Automatic calls'], ['recording_enabled', 'Call recording'], ['crm_auto_update_enabled', 'CRM write-back'], ['whatsapp_enabled', 'WhatsApp messages'], ['meeting_booking_enabled', 'Meeting booking'], ['callback_enabled', 'Callback scheduling'], ['consent_required', 'Require call consent']] as [keyof BusinessRules, string][]).map(([field, label]) => <label className="toggle-row" key={field}><span>{label}</span><input type="checkbox" checked={Boolean(rules[field])} onChange={(e) => toggle(field, e.target.checked)} /></label>)}</div>{rules.whatsapp_enabled && <p className="field-hint">Automatic WhatsApp notifications are sent only when a contact has an explicit WhatsApp opt-in and the provider/template setup is ready.</p>}{hasUnsavedChanges && <p className="field-hint" role="status">You have unsaved changes.</p>}{!hasUnsavedChanges && saveNotice && <p className="field-hint" role="status">{saveNotice}</p>}<button className="button button-primary" disabled={saving || !hasUnsavedChanges}>{saving ? 'Saving...' : 'Save settings'}</button></form>}
      <section className="dashboard-grid settings-lower"><div className="card"><div className="card-heading"><div><h3>Workspace members</h3><p>{users.length} user{users.length === 1 ? '' : 's'} in this tenant</p></div><Users size={17} /></div>{users.length ? <div className="data-list">{users.map((user) => <div className="data-row" key={user.id}><span className="data-icon"><Users size={15} /></span><span className="data-copy"><strong>{user.full_name || user.email}</strong><small>{user.email}</small></span><span className="badge badge-amber">{user.role}</span></div>)}</div> : <p className="muted-copy">No team members returned.</p>}</div><div className="card"><div className="card-heading"><div><h3>API keys</h3><p>Keys are shown once when created.</p></div><KeyRound size={17} /></div><form className="inline-create" onSubmit={(event) => void createKey(event)}><input className="field-input" aria-label="API key name" value={keyName} onChange={(event) => setKeyName(event.target.value)} placeholder="Key name" /><button className="button button-primary" disabled={!keyName.trim() || keySaving}>{keySaving ? 'Creating...' : <><Plus size={14} />Create</>}</button></form>{newKey && <div className="new-key"><strong>Copy this key now</strong><code>{newKey}</code><button className="quiet-button" onClick={() => setNewKey(null)}>Dismiss</button></div>}<div className="data-list">{keys.filter((key) => !key.revoked).map((key) => <div className="data-row" key={key.id}><span className="data-copy"><strong>{key.name}</strong><small>{key.prefix}••••</small></span><button className="quiet-button danger-text" onClick={() => void revokeKey(key.id)} disabled={revokingKeyId !== null}>{revokingKeyId === key.id ? 'Revoking...' : 'Revoke'}</button></div>)}</div></div></section>
    </>}
  </div>;
}
