'use client';

import { AcousticMark, AcousticRibbon, JadeSculpture, ProviderLogo, Wordmark, useDialogFocus, SummaryBars } from '@/components/Porcelain';
import { CallDistribution } from '@/components/CallDistribution';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  AlertCircle,
  ArrowRight,
  ArrowUpRight,
  BarChart3,
  Bell,
  BookOpen,
  Bot,
  CalendarDays,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CircleHelp,
  CloudUpload,
  Database,
  FileSpreadsheet,
  FileText,
  LayoutDashboard,
  Link2,
  Loader2,
  LogOut,
  Menu,
  Phone,
  Plus,
  RefreshCw,
  Search,
  Settings,
  Sparkles,
  Trash2,
  Users,
  X,
  Zap,
} from 'lucide-react';
import {
  crmApi,
  leadApi,
  agentApi,
  providerSlug,
  knowledgeApi,
  analyticsApi,
  meetingsApi,
  callsApi,
} from '@/lib/api';
import { AnalyticsModule, CallbacksModule, CallsModule, IntegrationsModule, MeetingsModule, SettingsModule } from './WorkspaceModules';
import { useAuth } from '@/lib/auth-context';
import { useRouter } from 'next/navigation';
import type {
  AgentStatus,
  CRMConnection,
  ColumnMapping,
  SheetColumnMapping,
  CRMSyncJob,
  ImportConfirmResponse,
  ImportPreviewResponse,
  Lead,
  LeadImportJob,
  KnowledgeDocument,
  SyncSummary,
  AuthUser,
  AnalyticsOverview,
  Meeting,
} from '@/lib/types';

type View = 'Dashboard' | 'CRM' | 'Knowledge' | 'Calls' | 'Callbacks' | 'Meetings' | 'Analytics' | 'Integrations' | 'Settings';

type NavItem = { label: View; icon: typeof LayoutDashboard };

const navItems: NavItem[] = [
  { label: 'Dashboard', icon: LayoutDashboard },
  { label: 'CRM', icon: Users },
  { label: 'Knowledge', icon: BookOpen },
  { label: 'Calls', icon: Phone },
  { label: 'Callbacks', icon: CalendarDays },
  { label: 'Meetings', icon: CalendarDays },
  { label: 'Analytics', icon: BarChart3 },
  { label: 'Integrations', icon: Link2 },
  { label: 'Settings', icon: Settings },
];

const onboardingSteps = [
  { number: '01', title: 'Connect your CRM', description: 'Bring your leads into one calm workspace.', icon: Database },
  { number: '02', title: 'Add your knowledge', description: 'Give your agent the context to be useful.', icon: BookOpen },
  { number: '03', title: 'Check voice readiness', description: 'Confirm Piper and the selected streaming LLM are ready.', icon: Activity },
  { number: '04', title: 'Activate calling', description: 'Enable automatic calls after the workspace is ready.', icon: Zap },
];

type IntegrationDef = {
  name: string;
  description: string;
  color: string;
  type: 'credential' | 'upload' | 'oauth';
};

const integrations: IntegrationDef[] = [
  { name: 'HubSpot', description: 'Sync contacts, lifecycle stages, and activities.', color: '#ff6846', type: 'oauth' },
  { name: 'Salesforce', description: 'Connect leads, contacts, and opportunity context.', color: '#0ea5e9', type: 'oauth' },
  { name: 'Zoho', description: 'Connect leads and customer records from Zoho CRM.', color: '#e85d3f', type: 'oauth' },
  { name: 'Pipedrive', description: 'Keep deal stages and lead activity in step.', color: '#263238', type: 'oauth' },
  { name: 'Google Sheets', description: 'Import a collaborative lead source with Google OAuth.', color: '#16a34a', type: 'oauth' },
  { name: 'Excel', description: 'Upload an Excel workbook and import leads directly.', color: '#10B981', type: 'upload' },
  { name: 'CSV', description: 'Upload a CSV file with your lead data.', color: '#F59E0B', type: 'upload' },
  { name: 'Custom REST API', description: 'Connect a custom endpoint as a lead source.', color: '#195441', type: 'credential' },
];

const fieldOptions = ['name', 'phone', 'email', 'company', 'status', 'notes'] as const;
const sheetFieldOptions: (keyof SheetColumnMapping)[] = [
  'name', 'phone', 'email', 'company', 'status', 'notes', 'external_id',
  'call_status', 'call_outcome', 'call_summary', 'call_timestamp', 'callback_at',
];

function EmptyState({ icon: Icon, title, description, action, onAction }: { icon: typeof FileText; title: string; description: string; action?: string; onAction?: () => void }) {
  return (
    <div className="empty-state">
      <div className="empty-icon"><Icon size={20} /></div>
      <h3>{title}</h3>
      <p>{description}</p>
      {action && <button className="button button-primary" onClick={onAction}>{action}<ArrowUpRight size={15} /></button>}
    </div>
  );
}

function statusBadgeClass(status: string): string {
  if (status === 'connected') return 'badge-emerald';
  if (status === 'failed' || status === 'error') return 'badge-rose';
  return 'badge-amber';
}

function useAgentStatus() {
  const [status, setStatus] = useState<AgentStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const refresh = useCallback(async (silent = false) => {
    if (!silent) { setLoading(true); setError(null); }
    try {
      const result = await agentApi.getStatus();
      if (result.ok) { setStatus(result.data); setError(null); }
      else setError(result.error);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load agent readiness.');
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);
  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(true), 30000);
    return () => window.clearInterval(timer);
  }, [refresh]);
  return { status, loading, error, refresh };
}

function agentLabel(status: AgentStatus | null, loading = false, error: string | null = null): { text: string; color: string } {
  if (loading) return { text: 'Checking readiness', color: '#F59E0B' };
  if (error) return { text: 'Status unavailable', color: '#F59E0B' };
  if (!status) return { text: 'Waiting for setup', color: '#F59E0B' };
  if (status.ai_ready) return { text: status.agent_active ? 'AI Active' : 'AI Ready', color: '#10B981' };
  if (status.crm_connected === 0) return { text: 'Connect CRM', color: '#06B6D4' };
  if (!status.knowledge_ready) return { text: 'Process knowledge', color: '#06B6D4' };
  if (!status.voice_pipeline_ready) return { text: 'Voice setup needed', color: '#F59E0B' };
  if (!status.agent_active) return { text: 'Enable automatic calls', color: '#06B6D4' };
  return { text: 'Waiting for setup', color: '#F59E0B' };
}

function Sidebar({ activeView, onNavigate, isOpen, onClose, agentStatus, agentStatusLoading, agentStatusError, tenantName, initials }: { activeView: View; onNavigate: (view: View) => void; isOpen: boolean; onClose: () => void; agentStatus: AgentStatus | null; agentStatusLoading: boolean; agentStatusError: string | null; tenantName: string; initials: string }) {
  const label = agentLabel(agentStatus, agentStatusLoading, agentStatusError);
  return (
    <aside className={`sidebar ${isOpen ? 'sidebar-open' : ''}`}>
      <div className="brand-row">
        <Wordmark />
        <button className="mobile-close" onClick={onClose} aria-label="Close navigation"><X size={17} /></button>
      </div>
      <div className="workspace-switcher" aria-label="Current workspace">
        <div className="workspace-avatar">{initials}</div>
        <div><strong>{tenantName}</strong><span>Workspace</span></div>
        <ChevronDown size={15} aria-hidden="true" />
      </div>
      <div className="nav-label">Workspace</div>
      <nav className="nav-list">
        {navItems.map(({ label, icon: Icon }) => (
          <button key={label} className={`nav-item ${activeView === label ? 'nav-active' : ''}`} aria-current={activeView === label ? 'page' : undefined} title={label === 'CRM' ? 'CRM & Leads' : label} onClick={() => { onNavigate(label); onClose(); }}>
            <Icon size={17} strokeWidth={activeView === label ? 2.2 : 1.8} />
            <span>{label === 'CRM' ? 'CRM & Leads' : label}</span>
          </button>
        ))}
      </nav>
      <div className="sidebar-spacer" />
      <div className="agent-card">
        <div className="agent-orbit"><AcousticMark size={28} /></div>
        <div className="agent-copy"><strong>AI Agent</strong><span><i className="status-dot" style={{ background: label.color, boxShadow: `0 0 0 3px ${label.color}30` }} /> {label.text}</span></div>
        <button aria-label="View agent readiness" onClick={() => { onNavigate('Knowledge'); onClose(); }}><ArrowUpRight size={15} /></button>
      </div>
      <div className="sidebar-footer"><span>Voice intelligence, refined.</span></div>
    </aside>
  );
}

function Topbar({ onMenu, user, tenantRole, activeView, onSignOut }: { onMenu: () => void; user: AuthUser | null; tenantRole: string; activeView: View; onSignOut: () => void }) {
  const displayName = user?.full_name || user?.email?.split('@')[0] || 'User';
  const email = user?.email ?? '';
  const initials = displayName.split(' ').map((w: string) => w[0]).slice(0, 2).join('').toUpperCase() || 'U';
  return (
    <header className="topbar">
      <button className="mobile-menu" onClick={onMenu} aria-label="Open navigation"><Menu size={20} /></button>
      <div className="breadcrumbs"><span>Workspace</span><span className="slash">/</span><strong>{activeView}</strong></div>
      <div className="topbar-actions">
        <span className="topbar-caption">Voice Intelligence OS</span>

        <div className="profile">
          <div className="profile-avatar">{initials}</div>
          <div className="profile-text"><strong>{displayName}</strong><span>{tenantRole}</span></div>
        </div>
        <button className="quiet-button quiet-small" onClick={onSignOut} aria-label="Sign out" title="Sign out" style={{ marginLeft: 8 }}><LogOut size={14} />Sign out</button>
      </div>
    </header>
  );
}

function Dashboard({ onNavigate, agentStatus, agentStatusLoading, agentStatusError, onRefresh, user }: { onNavigate: (view: View) => void; agentStatus: AgentStatus | null; agentStatusLoading: boolean; agentStatusError: string | null; onRefresh: () => Promise<void>; user: AuthUser | null }) {
  const [analytics, setAnalytics] = useState<AnalyticsOverview | null>(null);
  const [dashboardConnections, setDashboardConnections] = useState<CRMConnection[]>([]);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  useEffect(() => { let active=true; void crmApi.listConnections().then(result => { if(!active)return; if(result.ok)setDashboardConnections(result.data);else setConnectionError(result.error); }).catch(() => { if(active)setConnectionError('Connection status unavailable'); }); return ()=>{active=false;}; }, []);
  const [upcomingMeetings, setUpcomingMeetings] = useState<Meeting[]>([]);
  const [dataLoading, setDataLoading] = useState(true);
  const [dataError, setDataError] = useState<string | null>(null);
  const leadCount = agentStatus?.lead_count ?? 0;
  const crmConnected = agentStatus?.crm_connected ?? 0;
  const setupProgress = useMemo(() => {
    if (!agentStatus) return 0;
    const completed = [crmConnected > 0, Boolean(agentStatus.knowledge_ready), Boolean(agentStatus.voice_pipeline_ready), Boolean(agentStatus.agent_active)].filter(Boolean).length;
    return Math.round((completed / onboardingSteps.length) * 100);
  }, [agentStatus, crmConnected]);
  const label = agentLabel(agentStatus, agentStatusLoading, agentStatusError);
  const firstName = user?.full_name?.split(' ')[0] || user?.email?.split('@')[0] || 'there';
  const now = new Date();
  const today = now.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
  const greeting = now.getHours() < 12 ? 'Good morning' : now.getHours() < 18 ? 'Good afternoon' : 'Good evening';
  const loadDashboardData = useCallback(async (silent = false) => {
    if (!silent) setDataLoading(true);
    setDataError(null);
    try {
      const [stats, meetings] = await Promise.all([analyticsApi.overview(), meetingsApi.list()]);
      if (stats.ok) setAnalytics(stats.data);
      else setDataError(stats.error);
      if (meetings.ok) setUpcomingMeetings(meetings.data.filter((meeting) => meeting.scheduled_at && new Date(meeting.scheduled_at) >= new Date() && meeting.status === 'booked').slice(0, 3));
      else setDataError((current) => current ?? meetings.error);
    } catch (loadError) {
      setDataError(loadError instanceof Error ? loadError.message : 'Could not load dashboard data.');
    } finally {
      if (!silent) setDataLoading(false);
    }
  }, []);
  useEffect(() => {
    void loadDashboardData();
    const timer = window.setInterval(() => void loadDashboardData(true), 30000);
    return () => window.clearInterval(timer);
  }, [loadDashboardData]);
  async function refreshDashboard() { await Promise.all([onRefresh(), loadDashboardData()]); }

  return (
    <div className="page-content dashboard-page">
      <div className="page-heading dashboard-welcome">
        <div className="welcome-copy"><p className="eyebrow">{today}</p><h1>{greeting}, {firstName}</h1><p className="page-subtitle">{agentStatus?.ai_ready ? 'Your AI voice workspace is ready to engage with your leads.' : 'Your voice workspace is taking shape. Continue with the setup steps below.'}</p></div>
        <div className="welcome-art"><AcousticRibbon /></div>
        <div className="heading-actions"><button className="quiet-button" onClick={() => void refreshDashboard()} disabled={agentStatusLoading || dataLoading}><RefreshCw size={14} />Refresh data</button><button className="button button-primary" onClick={() => onNavigate('Calls')}><Phone size={15} />View calls</button></div>
      </div>
      {(agentStatusError || dataError) && <div className="modal-error" role="alert">{agentStatusError ?? dataError} <button className="text-button" onClick={() => void refreshDashboard()}>Retry</button></div>}
      <section className="agent-observatory" aria-label="Agent readiness overview">
        <div className="sculpture-stage"><JadeSculpture /></div>
        <div className="observatory-copy"><p className="eyebrow">Your voice intelligence</p><h2>AI Agent <span className="badge badge-neutral">{label.text}</span></h2><p>Grounded in your knowledge.<br/>Connected to your customer context.</p><div className="observatory-facts"><div><BookOpen size={19}/><span><strong>{agentStatusLoading ? '—' : agentStatusError ? '—' : agentStatus?.knowledge_chunk_count ?? 0}</strong><small>Knowledge chunks</small></span></div><div><Users size={19}/><span><strong>{agentStatusLoading || agentStatusError ? '—' : leadCount}</strong><small>Workspace leads</small></span></div></div></div>
        <div className="observatory-readiness"><p className="eyebrow">System readiness</p><strong>{agentStatusLoading || agentStatusError ? '—' : setupProgress + '%'}</strong><div className="progress-track"><span style={{width: agentStatusError ? '0%' : setupProgress + '%'}} /></div><p>Setup checks only · no live audio activity</p><button className="text-button" onClick={() => onNavigate('Settings')}>Review readiness <ArrowUpRight size={14}/></button></div>
      </section>
      <section className="metrics-grid">
        <div className="metric-card"><div className="metric-top"><span>Total calls</span><span className="metric-icon jade"><Phone size={16} /></span></div><strong>{dataLoading ? '…' : analytics ? analytics.calls.total.toLocaleString() : 'Unavailable'}</strong><p>{analytics ? `${analytics.calls.answered} answered` : dataError ? 'Could not load call totals' : dataLoading ? 'Loading saved call data' : 'No calls yet'}</p></div>
        <div className="metric-card"><div className="metric-top"><span>Total leads</span><span className="metric-icon cyan"><Users size={16} /></span></div><strong>{agentStatusLoading ? '…' : agentStatusError ? 'Unavailable' : leadCount.toLocaleString()}</strong><p>{agentStatusError ? 'Could not load lead totals' : leadCount ? `${leadCount} lead${leadCount !== 1 ? 's' : ''} in this workspace` : 'Connect a CRM or import leads to begin'}</p></div>
        <div className="metric-card"><div className="metric-top"><span>Meetings booked</span><span className="metric-icon amber"><CalendarDays size={16} /></span></div><strong>{dataLoading ? '…' : analytics ? analytics.meetings.booked.toLocaleString() : 'Unavailable'}</strong><p>{analytics ? `${analytics.meetings.requested} request${analytics.meetings.requested === 1 ? '' : 's'} pending` : dataError ? 'Could not load meeting totals' : dataLoading ? 'Loading saved meeting data' : 'No meetings scheduled'}</p></div>
        <div className="metric-card"><div className="metric-top"><span>Agent status</span><span className="metric-icon emerald"><Activity size={16} /></span></div><strong className="status-value"><i className="status-dot" style={{ background: label.color, boxShadow: `0 0 0 3px ${label.color}30` }} />{label.text}</strong><p>{agentStatusError ? 'Readiness could not be verified. Retry before enabling automation.' : agentStatus?.ai_ready ? `Voice pipeline ${agentStatus.agent_active ? 'active' : 'ready'} · ${agentStatus.knowledge_chunk_count ?? 0} knowledge chunks` : 'Waiting for connected CRM, processed knowledge, and a ready voice pipeline'}</p></div>
      </section>
      <section className="dashboard-grid quick-actions-grid" aria-label="Quick actions">
        <div className="card quick-actions-card">
          <div className="card-heading"><div><h3>Quick actions</h3><p>Shortcuts to common workspace tasks.</p></div></div>
          <button className="quick-action-row" onClick={() => onNavigate('CRM')}><span className="quick-action-icon"><CloudUpload size={17} /></span><span><strong>Import leads</strong><small>From CRM, Sheets or file</small></span><ChevronRight size={16} /></button>
          <button className="quick-action-row" onClick={() => onNavigate('Knowledge')}><span className="quick-action-icon"><BookOpen size={17} /></span><span><strong>Add knowledge</strong><small>Websites, documents or text</small></span><ChevronRight size={16} /></button>
          <button className="quick-action-row" onClick={() => onNavigate('Integrations')}><span className="quick-action-icon"><Settings size={17} /></span><span><strong>Configure agent</strong><small>Voice, persona and behavior</small></span><ChevronRight size={16} /></button>
        </div>
      </section>
      <section className="dashboard-grid">
        <div className="card chart-card"><div className="card-heading"><div><h3>Call performance</h3><p>Counts from saved call lifecycle records.</p></div></div>{dataLoading ? <div className="inline-loading">Loading call data…</div> : dataError ? <p className="muted-copy">Call totals are unavailable until the API responds.</p> : analytics?.calls.total ? <CallDistribution inbound={analytics.calls.inbound} outbound={analytics.calls.outbound} /> : <EmptyState icon={BarChart3} title="No calls yet" description="Call activity will appear after your first recorded conversation." />}</div>
        <div className="card insight-card"><div className="card-heading"><div><h3>AI readiness</h3><p>Readiness comes from backend configuration and workspace records.</p></div><Sparkles size={18} className="heading-spark" /></div><div className="readiness-steps">{onboardingSteps.map((step, index) => { const Icon = step.icon; const isDone = index === 0 ? crmConnected > 0 : index === 1 ? Boolean(agentStatus?.knowledge_ready) : index === 2 ? Boolean(agentStatus?.voice_pipeline_ready) : Boolean(agentStatus?.agent_active); return <button className={`readiness-step ${isDone ? 'done' : index === 0 ? 'current' : ''}`} key={step.number} onClick={() => onNavigate(index === 0 ? 'CRM' : index === 1 ? 'Knowledge' : index === 2 ? 'Integrations' : 'Settings')}><span className="step-number">{step.number}</span><span className="step-icon">{isDone ? <CheckCircle2 size={16} /> : <Icon size={16} />}</span><span className="step-copy"><strong>{step.title}</strong><small>{step.description}</small></span>{isDone ? <CheckCircle2 size={15} className="step-check" /> : <ArrowUpRight size={15} />}</button>; })}</div></div>
      </section>
      <section className="dashboard-grid lower-grid"><div className="card"><div className="card-heading"><div><h3>Workspace pulse</h3><p>Saved lead and synchronization totals.</p></div></div>{leadCount > 0 ? <div className="connection-list"><div className="connection-row"><div className="data-icon"><Users size={18}/></div><div className="connection-copy"><strong>{leadCount} lead{leadCount !== 1 ? 's' : ''} in your workspace</strong><span>{analytics?.crm_sync.imported ?? 0} imported through CRM sync</span></div></div></div> : <EmptyState icon={Activity} title="Nothing happening yet" description="Connect your CRM or upload leads to start receiving activity." action="Connect CRM" onAction={() => onNavigate('CRM')} />}</div><div className="card"><div className="card-heading"><div><h3>Upcoming meetings</h3><p>Confirmed meetings only.</p></div></div>{dataLoading ? <div className="inline-loading">Loading meetings…</div> : dataError ? <p className="muted-copy">Meeting data is unavailable until the API responds.</p> : upcomingMeetings.length ? <div className="connection-list">{upcomingMeetings.map((meeting) => <div className="connection-row" key={meeting.id}><div className="integration-mark" style={{ color: '#D97706', background: '#F59E0B14' }}><CalendarDays size={16} /></div><div className="connection-copy"><strong>{meeting.title}</strong><span>{new Date(meeting.scheduled_at!).toLocaleString()}</span></div></div>)}</div> : <EmptyState icon={CalendarDays} title="No meetings scheduled" description="Confirmed meetings will appear here." action="Explore meetings" onAction={() => onNavigate('Meetings')} />}</div></section><section className="card dashboard-connections"><div className="card-heading"><div><h3>Connected integrations</h3><p>Saved CRM connection status</p></div><button className="text-button" onClick={()=>onNavigate('Integrations')}>Manage <ArrowUpRight size={14}/></button></div><div className="integration-strip">{connectionError ? <p className="muted-copy">{connectionError}</p> : dashboardConnections.length ? dashboardConnections.map(connection=><div key={connection.id}><ProviderLogo name={connection.provider}/><span>{connection.provider}</span><span className="badge badge-neutral">{connection.status}</span></div>) : <p className="muted-copy">No CRM sources connected. Connect a provider to bring your customer context into VoxAI.</p>}</div></section>
    </div>
  );
}

function ConnectModal({ provider, onClose, onConnected }: { provider: string; onClose: () => void; onConnected: () => void }) {
  const dialogRef = useDialogFocus(onClose);
  const [baseUrl, setBaseUrl] = useState('');
  const [listPath, setListPath] = useState('/leads');
  const [apiKey, setApiKey] = useState('');
  const [notePath, setNotePath] = useState('');
  const [activityPath, setActivityPath] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const isOAuth = provider !== 'Custom REST API';

  async function submit() {
    if (provider === 'Custom REST API' && !baseUrl.trim()) {
      setError('Enter the base URL for your lead API.');
      return;
    }
    setLoading(true);
    setError(null);
    const config = provider === 'Custom REST API' ? {
      base_url: baseUrl.trim(), list_path: listPath.trim() || '/leads',
      auth_header: 'Authorization', api_key: apiKey.trim(),
      ...(notePath.trim() ? { note_path: notePath.trim() } : {}),
      ...(activityPath.trim() ? { activity_path: activityPath.trim() } : {}),
      field_map: { id: 'id', name: 'name', phone: 'phone', email: 'email', company: 'company', status: 'status' },
    } : undefined;
    const result = await crmApi.connect(provider, config);
    setLoading(false);
    if (!result.ok) { setError(result.error); return; }
    if (result.data.authorization_url) {
      window.location.assign(result.data.authorization_url);
      return;
    }
    if (result.data.connected) onConnected();
    else setError('The provider did not confirm a connection. Check its setup and try again.');
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div ref={dialogRef} className="modal" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header"><div><h2>Connect {provider}</h2><p>{isOAuth ? 'Authorize VoxAI securely with your provider.' : 'Configure the REST endpoint used for lead synchronization.'}</p></div><button className="icon-button" onClick={onClose} aria-label="Close"><X size={18} /></button></div>
        <div className="modal-body">
          {isOAuth ? <div className="modal-note">VoxAI will request provider authorization. Credentials are handled by the backend and are not stored in this browser.</div> : <>
            <label className="field-label">API base URL</label>
            <input className="field-input" type="url" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} placeholder="https://api.example.com" autoFocus />
            <label className="field-label" style={{ marginTop: 14 }}>Leads path</label>
            <input className="field-input" value={listPath} onChange={(e) => setListPath(e.target.value)} placeholder="/leads" />
            <label className="field-label" style={{ marginTop: 14 }}>API token <span className="field-hint">Optional · sent using Authorization</span></label>
            <input className="field-input" type="password" value={apiKey} onChange={(e) => setApiKey(e.target.value)} placeholder="Bearer token or API key" />
            <label className="field-label" style={{ marginTop: 14 }}>Notes endpoint <span className="field-hint">Optional · use {'{lead_id}'} in the path</span></label>
            <input className="field-input" value={notePath} onChange={(e) => setNotePath(e.target.value)} placeholder="/leads/{lead_id}/notes" />
            <label className="field-label" style={{ marginTop: 14 }}>Activities endpoint <span className="field-hint">Optional · use {'{lead_id}'} in the path</span></label>
            <input className="field-input" value={activityPath} onChange={(e) => setActivityPath(e.target.value)} placeholder="/leads/{lead_id}/activities" />
          </>}
          {error && <div className="modal-error">{error}</div>}
          {!isOAuth && <div className="modal-note">Use an HTTPS endpoint you control. The backend stores the token encrypted and will report sync failures clearly.</div>}
        </div>
        <div className="modal-footer"><button className="quiet-button" onClick={onClose}>Cancel</button><button className="button button-primary" onClick={submit} disabled={loading}>{loading ? <><Loader2 size={16} className="spin" />Connecting…</> : <>{isOAuth ? 'Continue to provider' : 'Save connection'} <ArrowUpRight size={15} /></>}</button></div>
      </div>
    </div>
  );
}

function ExternalLinkHint() {
  return <span className="field-hint-icon" />;
}

function GoogleSheetsConfigModal({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const dialogRef = useDialogFocus(onClose);
  const [spreadsheetId, setSpreadsheetId] = useState('');
  const [sheets, setSheets] = useState<string[]>([]);
  const [sheetName, setSheetName] = useState('');
  const [headers, setHeaders] = useState<string[]>([]);
  const [mapping, setMapping] = useState<SheetColumnMapping>({ name: null, phone: null, email: null, company: null, status: null, notes: null, external_id: null, call_status: null, call_outcome: null, call_summary: null, call_timestamp: null, callback_at: null });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function loadSheets() {
    if (!spreadsheetId.trim()) { setError('Enter the spreadsheet ID from its Google Sheets URL.'); return; }
    setLoading(true); setError(null); setHeaders([]);
    const result = await crmApi.googleSheetsListSheets(spreadsheetId.trim());
    setLoading(false);
    if (!result.ok) { setError(result.error); return; }
    setSheets(result.data);
    setSheetName(result.data[0] ?? '');
    if (!result.data.length) setError('No tabs were found in this spreadsheet.');
  }

  async function detectHeaders() {
    if (!spreadsheetId.trim() || !sheetName) { setError('Choose a spreadsheet and a sheet tab first.'); return; }
    setLoading(true); setError(null);
    const result = await crmApi.googleSheetsHeaders(spreadsheetId.trim(), sheetName);
    setLoading(false);
    if (!result.ok) { setError(result.error); return; }
    setHeaders(result.data);
    const find = (patterns: string[]) => result.data.find((header) => patterns.includes(header.trim().toLowerCase())) ?? null;
    setMapping({
      name: find(['name', 'full name', 'full_name', 'contact name', 'lead name']),
      phone: find(['phone', 'phone number', 'mobile', 'mobile number', 'contact number']),
      email: find(['email', 'email address', 'e-mail']),
      company: find(['company', 'company name', 'organization', 'organisation']),
      status: find(['status', 'lead status', 'stage']),
      notes: find(['notes', 'note', 'comments', 'remarks']),
      external_id: find(['id', 'external id', 'external_id', 'lead id', 'contact id']),
      call_status: find(['call status', 'call_status']),
      call_outcome: find(['call outcome', 'call_outcome', 'outcome']),
      call_summary: find(['call summary', 'call_summary', 'last call summary']),
      call_timestamp: find(['call timestamp', 'call_timestamp', 'last call at']),
      callback_at: find(['callback at', 'callback_at', 'callback time']),
    });
  }

  async function save() {
    if (!headers.length || !mapping.name || !mapping.phone) {
      setError('Detect the sheet headers and map both name and phone before saving.'); return;
    }
    setLoading(true); setError(null);
    const fieldByHeader: Record<string, string> = {};
    for (const [field, header] of Object.entries(mapping)) if (header) fieldByHeader[header] = field;
    const columns = headers.map((header) => fieldByHeader[header] ?? `custom:${header}`);
    const quotedSheet = sheetName.replace(/'/g, "''");
    const configResult = await crmApi.saveConfig('Google Sheets', {
      spreadsheet_id: spreadsheetId.trim(), sheet_range: `'${quotedSheet}'!A2:ZZ`, columns,
    });
    if (!configResult.ok) { setLoading(false); setError(configResult.error); return; }
    const syncResult = await crmApi.sync('Google Sheets');
    setLoading(false);
    if (!syncResult.ok) { setError(`Sheet configuration was saved, but the first sync failed: ${syncResult.error}`); return; }
    onSaved();
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div ref={dialogRef} className="modal modal-wide" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header"><div><h2>Configure Google Sheets</h2><p>Choose a sheet tab and map its header row to lead fields.</p></div><button className="icon-button" onClick={onClose} aria-label="Close"><X size={18} /></button></div>
        <div className="modal-body">
          <label className="field-label">Spreadsheet ID</label>
          <div className="search-box" style={{ width: '100%' }}><input value={spreadsheetId} onChange={(e) => setSpreadsheetId(e.target.value)} placeholder="ID from docs.google.com/spreadsheets/d/..." /></div>
          <button className="quiet-button" style={{ marginTop: 12 }} onClick={loadSheets} disabled={loading}>{loading ? <Loader2 size={15} className="spin" /> : <RefreshCw size={15} />} Load sheets</button>
          {sheets.length > 0 && <><label className="field-label" style={{ marginTop: 16 }}>Sheet tab</label><select className="field-input" value={sheetName} onChange={(e) => { setSheetName(e.target.value); setHeaders([]); }}><option value="">Choose a tab</option>{sheets.map((sheet) => <option value={sheet} key={sheet}>{sheet}</option>)}</select><button className="quiet-button" style={{ marginTop: 10 }} onClick={detectHeaders} disabled={loading || !sheetName}>Detect headers</button></>}
          {headers.length > 0 && <div className="mapping-section"><h4>Map lead and call write-back columns</h4><p>VoxAI reads rows below the detected header row. Call status, outcome, summary, timestamp, and callback time are written only when mapped.</p><div className="mapping-grid">{sheetFieldOptions.map((field) => <div className="mapping-row" key={field}><label className={field === 'name' || field === 'phone' ? 'required' : ''}>{field.replaceAll('_', ' ')}{field === 'name' || field === 'phone' ? ' *' : ''}</label><select className="field-input" value={mapping[field] ?? ''} onChange={(e) => setMapping({ ...mapping, [field]: e.target.value || null })}><option value="">— Skip —</option>{headers.map((header) => <option key={header} value={header}>{header}</option>)}</select></div>)}</div></div>}
          {error && <div className="modal-error">{error}</div>}
        </div>
        <div className="modal-footer"><button className="quiet-button" onClick={onClose}>Cancel</button><button className="button button-primary" onClick={save} disabled={loading || !headers.length}>{loading ? <><Loader2 size={16} className="spin" />Saving & syncing…</> : <>Save and sync <ArrowRight size={15} /></>}</button></div>
      </div>
    </div>
  );
}

function LeadDetailModal({ leadId, onClose, onUpdated }: { leadId: string; onClose: () => void; onUpdated: () => void }) {
  const dialogRef = useDialogFocus(onClose);
  const [lead, setLead] = useState<Lead | null>(null);
  const [eligibility, setEligibility] = useState<{ eligible: boolean; reason: string; next_action: string } | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    const [details, eligible] = await Promise.all([leadApi.detail(leadId), leadApi.eligibility(leadId)]);
    if (!details.ok) setError(details.error); else setLead(details.data);
    if (eligible.ok) setEligibility(eligible.data);
    setLoading(false);
  }, [leadId]);
  useEffect(() => { void load(); }, [load]);

  async function setDnc(value: boolean) {
    setBusy(true); setError(null); setMessage(null);
    const result = await leadApi.setDoNotCall(leadId, value);
    setBusy(false);
    if (!result.ok) { setError(result.error); return; }
    setMessage(value ? 'This lead is marked do not call. Any pending call jobs were canceled.' : 'Manual do not call was removed. Eligibility still follows your CRM status and calling rules.');
    await load(); onUpdated();
  }

  async function queueCall() {
    setBusy(true); setError(null); setMessage(null);
    const result = await leadApi.queueCall(leadId);
    setBusy(false);
    if (!result.ok) { setError(result.error); return; }
    setMessage(result.data.queued ? 'Call queued. Final eligibility is checked again before dialing.' : `Call not queued: ${result.data.reason}.`);
    onUpdated();
  }

  const customFields = lead?.custom_fields ?? {};
  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div ref={dialogRef} className="modal modal-wide" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header"><div><p className="eyebrow">Lead record</p><h2>{lead?.name ?? 'Lead details'}</h2><p>{lead?.company ?? 'Company not provided'}</p></div><button className="icon-button" onClick={onClose} aria-label="Close"><X size={18} /></button></div>
        <div className="modal-body">
          {loading ? <div className="inline-loading"><Loader2 size={18} className="spin" />Loading lead…</div> : error && !lead ? <div className="modal-error">{error}</div> : lead && <>
            <div className="lead-detail-grid"><div><span>Email</span><strong>{lead.email ?? '—'}</strong></div><div><span>Phone</span><strong>{lead.phone ?? '—'}</strong></div><div><span>CRM status</span><strong>{lead.crm_status ?? '—'}</strong></div><div><span>Call status</span><strong>{lead.calling_status}</strong></div><div><span>Attempts</span><strong>{lead.attempt_count}</strong></div><div><span>Eligibility</span><strong>{eligibility?.eligible ? 'Eligible' : eligibility?.reason ?? 'Unavailable'}</strong></div></div>
            {eligibility && <p className="modal-note">Eligibility is evaluated from tenant policy, call history, consent and the current DNC state. Next action: {eligibility.next_action}.</p>}
            {Object.keys(customFields).length > 0 && <><h3 className="detail-subheading">Custom fields</h3><div className="lead-detail-grid">{Object.entries(customFields).map(([key, value]) => <div key={key}><span>{key}</span><strong>{String(value)}</strong></div>)}</div></>}
            {message && <div className="sync-result-banner"><CheckCircle2 size={16} />{message}</div>}
            {error && <div className="modal-error">{error}</div>}
          </>}
        </div>
        <div className="modal-footer">
          {lead && <><button className="quiet-button" onClick={() => void setDnc(!lead.do_not_call)} disabled={busy}>{lead.do_not_call ? 'Remove manual DNC' : 'Mark do not call'}</button><button className="button button-primary" onClick={queueCall} disabled={busy || !eligibility?.eligible || lead.do_not_call}>{busy ? <Loader2 size={15} className="spin" /> : <Phone size={15} />} Queue AI call</button></>}
          <button className="quiet-button" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}

type ImportStep = 'upload' | 'sheet' | 'preview' | 'mapping' | 'validating' | 'complete' | 'error';

function ExcelImportModal({ provider, onClose, onCompleted }: { provider: string; onClose: () => void; onCompleted: () => void }) {
  const dialogRef = useDialogFocus(onClose);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [step, setStep] = useState<ImportStep>('upload');
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<ImportPreviewResponse | null>(null);
  const [selectedSheet, setSelectedSheet] = useState<string | null>(null);
  const [mapping, setMapping] = useState<ColumnMapping>({ name: null, phone: null, email: null, company: null, status: null, notes: null });
  const [result, setResult] = useState<ImportConfirmResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const acceptType = provider === 'CSV' ? '.csv' : '.xlsx,.xls';

  async function handleFileSelect(selectedFile: File) {
    setFile(selectedFile);
    setLoading(true);
    setError(null);
    const res = await leadApi.previewExcel(selectedFile);
    setLoading(false);
    if (res.ok) {
      setPreview(res.data);
      setSelectedSheet(res.data.sheets[0] ?? null);
      setMapping(res.data.suggestedMapping);
      setStep(res.data.sheets.length > 1 ? 'sheet' : 'preview');
    } else {
      setError(res.error);
      setStep('error');
    }
  }

  async function continueWithSheet() {
    if (!preview || !selectedSheet) return;
    setLoading(true);
    setError(null);
    const res = await leadApi.selectImportSheet(preview.jobId, selectedSheet);
    setLoading(false);
    if (!res.ok) { setError(res.error); return; }
    setPreview(res.data);
    setMapping(res.data.suggestedMapping);
    setStep('preview');
  }

  function autoDetectMapping(headers: string[]) {
    const lower = headers.map((h) => h.toLowerCase());
    const find = (patterns: string[]): string | null => {
      for (const p of patterns) {
        const idx = lower.findIndex((h) => h.includes(p));
        if (idx >= 0) return headers[idx];
      }
      return null;
    };
    setMapping({
      name: find(['name', 'full name', 'contact', 'first name']),
      phone: find(['phone', 'mobile', 'number', 'tel']),
      email: find(['email', 'mail', 'e-mail']),
      company: find(['company', 'org', 'organization', 'business']),
      status: find(['status', 'stage', 'lifecycle', 'state']),
      notes: find(['notes', 'note', 'comment', 'description']),
    });
  }

  async function handleConfirmImport() {
    if (!file || !preview) return;
    if (!mapping.phone || !mapping.name) {
      setError('Map both a name column and a phone column to continue.');
      return;
    }
    setLoading(true);
    setError(null);
    setStep('validating');
    const res = await leadApi.confirmImport(file, preview.jobId, mapping, selectedSheet ?? undefined);
    setLoading(false);
    if (res.ok) {
      setResult(res.data);
      setStep('complete');
    } else {
      setError(res.error);
      setStep('error');
    }
  }

  function reset() {
    setFile(null);
    setPreview(null);
    setSelectedSheet(null);
    setMapping({ name: null, phone: null, email: null, company: null, status: null, notes: null });
    setResult(null);
    setError(null);
    setStep('upload');
  }

  const steps = ['Upload', 'Select Sheet', 'Preview', 'Map Fields', 'Validate', 'Import', 'Complete'];
  const currentStepIndex = step === 'upload' ? 0 : step === 'sheet' ? 1 : step === 'preview' ? 2 : step === 'mapping' ? 3 : step === 'validating' ? 5 : step === 'complete' ? 6 : 0;

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div ref={dialogRef} className="modal modal-wide" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div><h2>Import leads from {provider}</h2><p>Upload, map columns, and import your leads.</p></div>
          <button className="icon-button" onClick={onClose} aria-label="Close"><X size={18} /></button>
        </div>
        <div className="import-stepper">
          {steps.map((s, i) => (
            <div key={s} className={`stepper-item ${i < currentStepIndex ? 'done' : i === currentStepIndex ? 'active' : ''}`}>
              <span className="stepper-dot">{i < currentStepIndex ? <CheckCircle2 size={12} /> : i + 1}</span>
              <span className="stepper-label">{s}</span>
              {i < steps.length - 1 && <span className="stepper-line" />}
            </div>
          ))}
        </div>
        <div className="modal-body">
          {step === 'upload' && (
            <div className="upload-zone-modal" onClick={() => fileInputRef.current?.click()}>
              <input ref={fileInputRef} type="file" accept={acceptType} style={{ display: 'none' }} onChange={(e) => { const f = e.target.files?.[0]; if (f) void handleFileSelect(f); }} />
              <div className="upload-icon"><CloudUpload size={24} /></div>
              <h3>{file ? file.name : 'Drop file here or browse'}</h3>
              <p>{provider === 'CSV' ? 'CSV files up to 25 MB' : 'Excel files (.xlsx, .xls) up to 25 MB'}</p>
              {loading && <div className="inline-loading"><Loader2 size={18} className="spin" />Parsing file…</div>}
            </div>
          )}
          {step === 'sheet' && preview && (
            <div>
              <label className="field-label">Select sheet</label>
              <div className="sheet-list">
                {preview.sheets.map((s) => (
                  <button key={s} className={`sheet-option ${selectedSheet === s ? 'selected' : ''}`} onClick={() => setSelectedSheet(s)}>
                    <FileSpreadsheet size={18} /><span>{s}</span>{selectedSheet === s && <CheckCircle2 size={16} />}
                  </button>
                ))}
              </div>
            </div>
          )}
          {(step === 'preview' || step === 'mapping') && preview && (
            <>
              <div className="preview-info">
                <span><strong>{preview.totalRows}</strong> rows detected</span>
                <span><strong>{preview.headers.length}</strong> columns</span>
              </div>
              <div className="preview-table-wrapper">
                <table className="preview-table">
                  <thead><tr>{preview.headers.map((h) => <th key={h}>{h}</th>)}</tr></thead>
                  <tbody>{preview.previewRows.map((row, i) => (
                    <tr key={i}>{preview.headers.map((h) => <td key={h}>{row[h]}</td>)}</tr>
                  ))}</tbody>
                </table>
              </div>
              {step === 'mapping' && (
                <div className="mapping-section">
                  <h4>Map columns to lead fields</h4>
                  <p>Name and phone are required. Other fields are optional.</p>
                  <div className="mapping-grid">
                    {fieldOptions.map((field) => (
                      <div className="mapping-row" key={field}>
                        <label className={field === 'phone' ? 'required' : ''}>{field}{field === 'phone' && ' *'}</label>
                        <select className="field-input" value={mapping[field] ?? ''} onChange={(e) => setMapping({ ...mapping, [field]: e.target.value || null })}>
                          <option value="">— Skip —</option>
                          {preview.headers.map((h) => <option key={h} value={h}>{h}</option>)}
                        </select>
                        {mapping[field] && <CheckCircle2 size={16} className="mapping-check" />}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}
          {step === 'validating' && (
            <div className="validating-state">
              <Loader2 size={32} className="spin" />
              <h3>Importing leads…</h3>
              <p>Validating rows, detecting duplicates, and importing valid leads.</p>
            </div>
          )}
          {step === 'complete' && result && (
            <div className="import-complete">
              <div className="complete-icon"><CheckCircle2 size={32} /></div>
              <h3>Import complete</h3>
              <div className="import-stats">
                <div className="stat-item"><span className="stat-label">Total rows</span><strong>{result.totalRows}</strong></div>
                <div className="stat-item"><span className="stat-label">Valid</span><strong>{result.validRows}</strong></div>
                <div className="stat-item"><span className="stat-label">Imported</span><strong className="stat-emerald">{result.importedRows}</strong></div>
                <div className="stat-item"><span className="stat-label">Duplicates</span><strong className="stat-amber">{result.duplicateRows}</strong></div>
                <div className="stat-item"><span className="stat-label">Invalid</span><strong className="stat-rose">{result.invalidRows}</strong></div>
                <div className="stat-item"><span className="stat-label">Skipped</span><strong>{result.skippedRows}</strong></div>
              </div>
            </div>
          )}
          {step === 'error' && (
            <div className="import-error-state">
              <AlertCircle size={32} />
              <h3>Import failed</h3>
              <div className="modal-error">{error}</div>
            </div>
          )}
        </div>
        <div className="modal-footer">
          {step === 'upload' && <button className="quiet-button" onClick={onClose}>Cancel</button>}
          {step === 'sheet' && <><button className="quiet-button" onClick={() => setStep('upload')}>Back</button><button className="button button-primary" onClick={continueWithSheet} disabled={!selectedSheet || loading}>{loading ? <><Loader2 size={16} className="spin" />Loading sheet…</> : <>Continue <ArrowRight size={15} /></>}</button></>}
          {step === 'preview' && <><button className="quiet-button" onClick={() => setStep(preview && preview.sheets.length > 1 ? 'sheet' : 'upload')}>Back</button><button className="button button-primary" onClick={() => setStep('mapping')}>Map columns <ArrowRight size={15} /></button></>}
          {step === 'mapping' && <><button className="quiet-button" onClick={() => setStep('preview')}>Back</button><button className="button button-primary" onClick={handleConfirmImport} disabled={loading || !mapping.phone || !mapping.name}>{loading ? <><Loader2 size={16} className="spin" />Importing…</> : <>Import leads <ArrowRight size={15} /></>}</button></>}
          {step === 'complete' && <button className="button button-primary" onClick={() => { onCompleted(); onClose(); }}>Done <CheckCircle2 size={15} /></button>}
          {step === 'error' && <button className="button button-primary" onClick={reset}>Try again</button>}
        </div>
      </div>
    </div>
  );
}

function ConnectionSyncInfo({ connection, onSync, syncing }: { connection: CRMConnection; onSync: () => void; syncing: boolean }) {
  const lastSync = connection.last_successful_sync_at;
  return (
    <div className="connection-actions">
      {lastSync && <span className="connection-sync-text">Last sync {new Date(lastSync).toLocaleDateString()}</span>}
      <button className="quiet-button quiet-small" onClick={onSync} disabled={syncing} aria-label="Sync now">
        {syncing ? <Loader2 size={13} className="spin" /> : <RefreshCw size={13} />}
        Sync
      </button>
    </div>
  );
}

function CRMView({ onNavigate, onAgentRefresh, oauthProvider }: { onNavigate: (view: View) => void; onAgentRefresh: () => void; oauthProvider: string | null }) {
  const [connections, setConnections] = useState<CRMConnection[]>([]);
  const [leads, setLeads] = useState<Lead[]>([]);
  const [importJobs, setImportJobs] = useState<LeadImportJob[]>([]);
  const [syncJobs, setSyncJobs] = useState<CRMSyncJob[]>([]);
  const [loading, setLoading] = useState(true);
  const [leadsLoading, setLeadsLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [leadsError, setLeadsError] = useState<string | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [pendingProvider, setPendingProvider] = useState<string | null>(null);
  const [pendingUploadProvider, setPendingUploadProvider] = useState<string | null>(null);
  const [disconnectingId, setDisconnectingId] = useState<string | null>(null);
  const [syncingProvider, setSyncingProvider] = useState<string | null>(null);
  const [syncResult, setSyncResult] = useState<string | null>(null);
  const [configuringSheets, setConfiguringSheets] = useState(false);
  const [leadSearch, setLeadSearch] = useState('');
  const [leadQuery, setLeadQuery] = useState('');
  const [leadStatus, setLeadStatus] = useState('');
  const [selectedLeadId, setSelectedLeadId] = useState<string | null>(null);
  const [deletingLeadId, setDeletingLeadId] = useState<string | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(() => setLeadQuery(leadSearch.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [leadSearch]);

  const load = useCallback(async (silent = false) => {
    if (!silent) {
      setLoading(true);
      setLeadsLoading(true);
      setLoadError(null);
      setLeadsError(null);
      setHistoryError(null);
    }
    try {
      const [connResult, leadResult, jobResult, syncResult] = await Promise.all([
        crmApi.listConnections(),
        leadApi.list(20, 0, leadQuery || undefined, leadStatus || undefined),
        leadApi.listImportJobs(),
        crmApi.syncHistory(),
      ]);
      if (connResult.ok) { setConnections(connResult.data); setLoadError(null); }
      else setLoadError(connResult.error);
      if (leadResult.ok) { setLeads(leadResult.data); setLeadsError(null); }
      else setLeadsError(leadResult.error);
      if (jobResult.ok) setImportJobs(jobResult.data);
      if (syncResult.ok) setSyncJobs(syncResult.data);
      setHistoryError(!jobResult.ok ? jobResult.error : !syncResult.ok ? syncResult.error : null);
    } catch (loadError) {
      setLoadError(loadError instanceof Error ? loadError.message : 'Could not refresh CRM and lead data.');
    } finally { if (!silent) { setLoading(false); setLeadsLoading(false); } }
  }, [leadQuery, leadStatus]);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(true), 30000);
    return () => window.clearInterval(timer);
  }, [load]);

  useEffect(() => {
    if (oauthProvider === 'google_sheets') setConfiguringSheets(true);
  }, [oauthProvider]);

  const connectedProviders = new Set(connections.filter((c) => ['connected', 'synced'].includes(c.status)).map((c) => c.provider));

  async function handleDisconnect(provider: string, id: string) {
    if (!window.confirm('Disconnect this lead source? Existing imported leads will be retained.')) return;
    setDisconnectingId(id);
    setLoadError(null);
    try {
      const result = await crmApi.disconnect(provider);
      if (result.ok) { await load(); void onAgentRefresh(); }
      else setLoadError(result.error);
    } catch (disconnectError) {
      setLoadError(disconnectError instanceof Error ? disconnectError.message : 'Could not disconnect this lead source.');
    } finally { setDisconnectingId(null); }
  }

  async function handleDeleteLead(lead: Lead) {
    const label = lead.name?.trim() || lead.phone || 'this lead';
    if (!window.confirm(`Delete ${label}? Historical calls will be kept without the lead link.`)) return;
    setDeletingLeadId(lead.id);
    setLeadsError(null);
    try {
      const result = await leadApi.delete(lead.id);
      if (!result.ok) {
        setLeadsError(result.error);
        return;
      }
      setLeads((current) => current.filter((item) => item.id !== lead.id));
      setSelectedLeadId((current) => current === lead.id ? null : current);
      void onAgentRefresh();
    } catch (deleteError) {
      setLeadsError(deleteError instanceof Error ? deleteError.message : 'Could not delete this lead.');
    } finally {
      setDeletingLeadId(null);
    }
  }

  async function handleSync(providerName: string) {
    setSyncingProvider(providerName);
    setSyncResult(null);
    setLoadError(null);
    try {
      const result = await crmApi.sync(providerName);
      if (result.ok) {
        const s = result.data.sync;
        if (s) setSyncResult(`Sync completed — ${s.imported} imported, ${s.updated} updated, ${s.failed} failed.`);
        else setSyncResult('Sync request accepted. Refresh the sync history for its final status.');
        await load();
        void onAgentRefresh();
      } else setLoadError(result.error);
    } catch (syncError) {
      setLoadError(syncError instanceof Error ? syncError.message : 'Could not start the CRM sync.');
    } finally { setSyncingProvider(null); }
  }

  function handleProviderClick(integration: IntegrationDef) {
    if (integration.type === 'upload') {
      setPendingUploadProvider(integration.name);
    } else {
      setPendingProvider(integration.name);
    }
  }

  return (
    <div className="page-content">
      <div className="page-heading"><div><p className="eyebrow">Lead source</p><h1>CRM &amp; Leads</h1><p className="page-subtitle">Connect sources, map columns, sync records, and manage imported leads.</p></div><button className="quiet-button" onClick={() => void load()} disabled={loading}><RefreshCw size={15} className={loading ? 'spin' : ''} />Refresh</button></div>
      <div className="crm-hero"><div className="crm-orb"><Database size={26} /></div><div><h2>One source of truth for your leads.</h2><p>VVnT SeQuor keeps a local, secure mirror of the customer context your agent needs. Your CRM remains the source of truth.</p></div></div>

      <div className="section-heading"><div><h2>Choose a provider</h2><p>We&apos;ll validate the connection before importing anything.</p></div></div>
      <div className="integration-grid">
        {integrations.map((integration) => {
          const isConnected = connectedProviders.has(integration.name);
          return (
            <div className="integration-card" key={integration.name}>
              <ProviderLogo name={integration.name} />
              <div className="integration-copy"><h3>{integration.name}</h3><p>{integration.description}</p></div>
              <button className={`button ${isConnected ? 'button-success' : 'button-outline'}`} onClick={() => handleProviderClick(integration)}>
                {isConnected ? <><CheckCircle2 size={15} />Connected</> : integration.type === 'upload' ? <>Upload <ArrowUpRight size={15} /></> : <>Connect <ArrowUpRight size={15} /></>}
              </button>
            </div>
          );
        })}
      </div>

      {syncResult && <div className="card sync-result-banner"><CheckCircle2 size={18} className="sync-result-icon" /><span>{syncResult}</span></div>}
      {historyError && <div className="modal-error" role="alert">Import or sync history is unavailable: {historyError}<button className="text-button" onClick={() => void load()}>Retry</button></div>}

      <div className="card connected-card">
        <div className="card-heading"><div><h3>Connected sources</h3><p>Validated connections and synchronization status.</p></div><span className="badge badge-neutral">{connectedProviders.size} connected</span></div>
        {loading ? <div className="inline-loading"><Loader2 size={18} className="spin" />Loading connections…</div>
          : loadError ? <div className="modal-error">{loadError}<button className="text-button" onClick={() => void load()}>Retry <RefreshCw size={14} /></button></div>
          : connections.length === 0 ? <EmptyState icon={Link2} title="No CRM connected" description="Connect your CRM or upload your leads to get started." action="Add knowledge next" onAction={() => onNavigate('Knowledge')} />
          : <div className="connection-list">{connections.map((connection) => {
            const integration = integrations.find((i) => i.name === connection.provider);
            return (
              <div className="connection-row" key={connection.id}>
                <ProviderLogo name={connection.provider} />
                <div className="connection-copy"><strong>{connection.provider}</strong><span>{connection.display_name ?? connection.provider}</span></div>
                <span className={`badge ${statusBadgeClass(connection.status)}`}>{connection.status}</span>
                {connection.last_error && <span className="connection-error-text" title={connection.last_error}><AlertCircle size={14} /></span>}
                {['connected', 'synced'].includes(connection.status) && <ConnectionSyncInfo connection={connection} onSync={() => handleSync(connection.provider)} syncing={syncingProvider === connection.provider} />}
                {providerSlug(connection.provider) === 'google_sheets' && <button className="quiet-button quiet-small" onClick={() => setConfiguringSheets(true)}>Configure sheet</button>}
                <button className="icon-button danger" onClick={() => handleDisconnect(connection.provider, connection.id)} disabled={disconnectingId === connection.id} aria-label="Disconnect">{disconnectingId === connection.id ? <Loader2 size={16} className="spin" /> : <Trash2 size={16} />}</button>
              </div>
            );
          })}</div>}
      </div>

      <div className="section-heading"><div><h2>Imported leads</h2><p>Leads from your connected sources and file uploads.</p></div></div>
      <div className="card">
        <div className="leads-toolbar"><div className="search-box"><Search size={15} /><input aria-label="Search leads" placeholder="Search leads..." value={leadSearch} onChange={(e) => setLeadSearch(e.target.value)} /></div><select className="field-input" aria-label="Filter lead status" value={leadStatus} onChange={(e) => setLeadStatus(e.target.value)}><option value="">All lead statuses</option>{['New', 'Contacted', 'Interested', 'Converted', 'Do Not Call'].map((status) => <option key={status} value={status}>{status}</option>)}</select></div>
        {leadsLoading ? <div className="inline-loading"><Loader2 size={18} className="spin" />Loading leads…</div>
          : leadsError ? <div className="modal-error">{leadsError}</div>
          : leads.length === 0 ? <EmptyState icon={Users} title="No leads yet" description="Connect a CRM or upload an Excel/CSV file to import your first leads." />
          : <div className="leads-table-wrapper">
            <table className="leads-table">
              <thead><tr><th>Contact</th><th>Phone</th><th>Company</th><th>Source</th><th>AI Call Status</th><th>Attempts</th><th>Do not call</th><th>Actions</th></tr></thead>
              <tbody>{leads.map((lead) => (
                <tr key={lead.id}>
                  <td><button className="lead-contact lead-open" onClick={() => setSelectedLeadId(lead.id)}><strong>{lead.name ?? 'Unknown'}</strong>{lead.email && <span>{lead.email}</span>}</button></td>
                  <td>{lead.phone ?? '—'}{lead.phone && lead.phone_valid === false && <span className="connection-error-text" title="This source number needs correction before calling. Update it in the lead source and sync again."> Check number</span>}</td>
                  <td>{lead.company ?? '—'}</td>
                  <td><span className="badge badge-neutral">{lead.source_type ?? 'manual'}</span></td>
                  <td><span className={`badge ${lead.do_not_call ? 'badge-rose' : lead.eligible ? 'badge-emerald' : 'badge-amber'}`}>{lead.calling_status}</span></td>
                  <td>{lead.attempt_count}</td>
                  <td>{lead.do_not_call ? 'Yes' : 'No'}</td>
                  <td><button className="quiet-button quiet-small" onClick={() => void handleDeleteLead(lead)} disabled={deletingLeadId === lead.id} aria-label={`Delete ${lead.name ?? 'lead'}`}>{deletingLeadId === lead.id ? <Loader2 size={13} className="spin" /> : <Trash2 size={13} />}Delete</button></td>
                </tr>
              ))}</tbody>
            </table>
          </div>}
      </div>

      {importJobs.length > 0 && (
        <>
          <div className="section-heading"><div><h2>Import history</h2><p>Recent file uploads and their results.</p></div></div>
          <div className="card">
            <div className="connection-list">{importJobs.map((job) => (
              <div className="connection-row" key={job.id}>
                <div className="integration-mark" style={{ color: '#10B981', background: '#10B98114' }}><FileSpreadsheet size={16} /></div>
                <div className="connection-copy"><strong>{job.filename}</strong><span>{job.source_type} · {job.total_rows} rows</span></div>
                <span className={`badge ${job.status === 'completed' ? 'badge-emerald' : job.status === 'failed' ? 'badge-rose' : 'badge-amber'}`}>{job.status}</span>
                <div className="connection-sync"><span>{job.imported_rows} imported · {job.duplicate_rows} dupes · {job.invalid_rows} invalid</span></div>
              </div>
            ))}</div>
          </div>
        </>
      )}

      {syncJobs.length > 0 && <><div className="section-heading"><div><h2>CRM sync history</h2><p>Recent provider sync results from the backend.</p></div></div><div className="card"><div className="connection-list">{syncJobs.slice(0, 10).map((job) => <div className="connection-row" key={job.id}><div className="integration-mark"><RefreshCw size={15} /></div><div className="connection-copy"><strong>{job.job_type} sync</strong><span>{job.finished_at || job.started_at ? new Date(job.finished_at || job.started_at!).toLocaleString() : 'Not recorded'}</span></div><span className={`badge ${job.status === 'succeeded' ? 'badge-emerald' : job.status === 'failed' ? 'badge-rose' : 'badge-amber'}`}>{job.status}</span><div className="connection-sync"><span>{job.records_created} new · {job.records_updated} updated · {job.records_failed} failed</span></div>{job.error && <span className="connection-error-text" title={job.error}><AlertCircle size={14} /></span>}</div>)}</div></div></>}

      {pendingProvider && <ConnectModal provider={pendingProvider} onClose={() => setPendingProvider(null)} onConnected={() => { setPendingProvider(null); void load(); void onAgentRefresh(); }} />}
      {pendingUploadProvider && <ExcelImportModal provider={pendingUploadProvider} onClose={() => setPendingUploadProvider(null)} onCompleted={() => { void load(); void onAgentRefresh(); }} />}
      {configuringSheets && <GoogleSheetsConfigModal onClose={() => setConfiguringSheets(false)} onSaved={() => { setConfiguringSheets(false); void load(); void onAgentRefresh(); }} />}
      {selectedLeadId && <LeadDetailModal leadId={selectedLeadId} onClose={() => setSelectedLeadId(null)} onUpdated={() => { void load(); void onAgentRefresh(); }} />}
    </div>
  );
}

function KnowledgeView({ onNavigate, onAgentRefresh, agentStatus, agentStatusError }: { onNavigate: (view: View) => void; onAgentRefresh: () => Promise<void>; agentStatus: AgentStatus | null; agentStatusError: string | null }) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [activeTab, setActiveTab] = useState<'Documents' | 'Website' | 'FAQs' | 'Products'>('Documents');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [websiteUrl, setWebsiteUrl] = useState('');
  const [title, setTitle] = useState('');
  const [content, setContent] = useState('');
  const crmReady = (agentStatus?.crm_connected ?? 0) > 0;
  const aiReady = Boolean(agentStatus?.ai_ready);
  const visibleDocuments = documents.filter((doc) => {
    const sourceType = activeTab === 'Documents' ? 'document'
      : activeTab === 'Website' ? 'website'
        : activeTab === 'FAQs' ? 'faq' : 'product';
    return doc.source_type === sourceType;
  });

  const load = useCallback(async (silent = false) => {
    if (!silent) { setLoading(true); setError(null); }
    try {
      const result = await knowledgeApi.list();
      if (result.ok) { setDocuments(result.data); setError(null); } else setError(result.error);
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load the knowledge base.');
    } finally { if (!silent) setLoading(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    if (!documents.some((doc) => doc.status === 'uploaded' || doc.status === 'processing')) return;
    const timer = window.setInterval(() => void load(true), 5000);
    return () => window.clearInterval(timer);
  }, [documents, load]);

  async function addDocument(file: File) {
    if (file.size > 10 * 1024 * 1024) { setError('Knowledge files must be 10 MB or smaller.'); return; }
    setSaving(true); setError(null);
    const result = await knowledgeApi.upload(file);
    setSaving(false);
    if (!result.ok) { setError(result.error); return; }
    setDocuments((items) => [result.data, ...items.filter((item) => item.id !== result.data.id)]);
    await Promise.all([load(), onAgentRefresh()]);
  }

  async function addTextSource() {
    setSaving(true); setError(null);
    const sourceType = activeTab === 'FAQs' ? 'faq' : 'product';
    const result = await knowledgeApi.addText({ source_type: sourceType, title: title.trim(), content: content.trim() });
    setSaving(false);
    if (!result.ok) { setError(result.error); return; }
    setDocuments((items) => [result.data, ...items]); setTitle(''); setContent(''); await Promise.all([load(), onAgentRefresh()]);
  }

  async function addWebsite() {
    setSaving(true); setError(null);
    const result = await knowledgeApi.addWebsite(websiteUrl.trim());
    setSaving(false);
    if (!result.ok) { setError(result.error); return; }
    setDocuments((items) => [result.data, ...items]); setWebsiteUrl(''); await Promise.all([load(), onAgentRefresh()]);
  }

  async function removeDocument(id: string) {
    setSaving(true); setError(null);
    const result = await knowledgeApi.remove(id);
    setSaving(false);
    if (!result.ok) { setError(result.error); return; }
    setDocuments((items) => items.filter((item) => item.id !== id)); await onAgentRefresh();
  }

  function addAction() {
    if (activeTab === 'Documents') fileInputRef.current?.click();
    else document.querySelector<HTMLElement>('.knowledge-form input, .knowledge-form textarea')?.focus();
  }

  return (
    <div className="page-content">
      <div className="page-heading"><div><p className="eyebrow">Agent context</p><h1>Add your knowledge</h1><p className="page-subtitle">Give your AI the language, offers, and answers that make your business yours.</p></div><button className="button button-primary" onClick={addAction} disabled={saving}><CloudUpload size={16} />Add knowledge</button></div>
      <div className="knowledge-layout">
        <div className="card knowledge-library">
          <div className="tabs">{(['Documents', 'Website', 'FAQs', 'Products'] as const).map((tab) => <button key={tab} className={`tab ${activeTab === tab ? 'active' : ''}`} onClick={() => setActiveTab(tab)}>{tab}</button>)}</div>
          {activeTab === 'Documents' && <div className="upload-zone" onDragOver={(event) => event.preventDefault()} onDrop={(event) => { event.preventDefault(); const file = event.dataTransfer.files[0]; if (file) void addDocument(file); }} onClick={() => fileInputRef.current?.click()}>
            <input ref={fileInputRef} type="file" accept=".pdf,.docx,.txt" hidden onChange={(event) => { const file = event.target.files?.[0]; if (file) void addDocument(file); event.currentTarget.value = ''; }} />
            <div className="upload-icon"><CloudUpload size={21} /></div><h3>{saving ? 'Processing your source…' : 'Drop files here or browse'}</h3><p>PDF, DOCX, or TXT up to 10 MB</p><button className="text-button" type="button">Browse files <ArrowUpRight size={15} /></button>
          </div>}
          {activeTab === 'Website' && <div className="knowledge-form"><label className="field-label">Website URL</label><input className="field-input" type="url" value={websiteUrl} onChange={(event) => setWebsiteUrl(event.target.value)} placeholder="https://example.com/about" /><p className="field-hint">Only public HTTP or HTTPS pages can be fetched.</p><button className="button button-primary" onClick={addWebsite} disabled={saving || !websiteUrl.trim()}>{saving ? 'Fetching…' : 'Add website'} <ArrowRight size={15} /></button></div>}
          {(activeTab === 'FAQs' || activeTab === 'Products') && <div className="knowledge-form"><label className="field-label">Title</label><input className="field-input" value={title} onChange={(event) => setTitle(event.target.value)} placeholder={activeTab === 'FAQs' ? 'Returns and exchanges' : 'Product name'} /><label className="field-label" style={{ marginTop: 12 }}>Content</label><textarea className="field-input" rows={5} value={content} onChange={(event) => setContent(event.target.value)} placeholder={activeTab === 'FAQs' ? 'Add the answer your AI should use…' : 'Describe features, pricing, and requirements…'} /><button className="button button-primary" style={{ marginTop: 12 }} onClick={addTextSource} disabled={saving || !title.trim() || !content.trim()}>{saving ? 'Saving…' : `Add ${activeTab === 'FAQs' ? 'FAQ' : 'product details'}`} <ArrowRight size={15} /></button></div>}
          {error && <div className="modal-error" style={{ margin: 14 }}>{error}</div>}
          {loading ? <div className="inline-loading"><Loader2 size={18} className="spin" />Loading knowledge…</div> : visibleDocuments.length === 0 ? <EmptyState icon={FileText} title={`No ${activeTab.toLowerCase()} yet`} description={`Knowledge items added under ${activeTab} will appear here.`} /> : <div className="knowledge-documents">{visibleDocuments.map((doc) => <div className="document-row" key={doc.id}><div className="document-icon"><FileText size={17} /></div><div className="document-copy"><strong>{doc.title}</strong><span>{doc.source_type} · {doc.chunk_count} chunks</span>{doc.error && <span className="connection-error-text">{doc.error}</span>}</div><span className={`badge ${doc.status === 'processed' ? 'badge-emerald' : doc.status === 'failed' ? 'badge-rose' : 'badge-amber'}`}>{doc.status}</span><button className="icon-button danger" aria-label={`Delete ${doc.title}`} onClick={() => void removeDocument(doc.id)} disabled={saving}><Trash2 size={15} /></button></div>)}</div>}
        </div>
        <div className="ai-ready-panel"><div className={`ai-check ${aiReady ? 'ai-check-ready' : ''}`}><Bot size={30} /></div><p className="eyebrow">Agent readiness</p><h2>{agentStatusError ? 'Readiness unavailable' : agentStatus?.agent_active ? 'Agent active' : aiReady ? 'AI Ready' : 'AI is waiting for setup'}</h2><p>{agentStatusError ? 'The backend did not confirm readiness. Retry the status check before enabling automatic calls.' : aiReady ? 'Knowledge retrieval, tenant CRM data, Piper voices, and the selected streaming LLM are ready.' : 'Readiness requires a connected CRM source, processed knowledge, loaded voices, and a valid streaming LLM adapter.'}</p><div className="mini-checks"><span className={Boolean(agentStatus?.knowledge_ready) ? 'complete' : ''}><i />Processed knowledge</span><span className={crmReady ? 'complete' : ''}><i />CRM connection</span><span className={Boolean(agentStatus?.tts_ready) ? 'complete' : ''}><i />Piper voices</span><span className={Boolean(agentStatus?.llm_ready) ? 'complete' : ''}><i />LLM adapter</span></div>{!crmReady && !agentStatusError && <button className="button button-primary" onClick={() => onNavigate('CRM')}>Connect CRM <ArrowUpRight size={15} /></button>}</div>
      </div>
    </div>
  );
}

function EmptyModule({ view, icon: Icon, title, description }: { view: string; icon: typeof Phone; title: string; description: string }) {
  return <div className="page-content"><div className="page-heading"><div><p className="eyebrow">Workspace module</p><h1>{view}</h1><p className="page-subtitle">{description}</p></div><button className="quiet-button"><CircleHelp size={15} />Learn more</button></div><div className="module-empty card"><div className="module-empty-art"><Icon size={26} /></div><h2>{title}</h2><p>This view will populate from your connected workspace data. Nothing is fabricated while your workspace is empty.</p></div></div>;
}

export default function Home() {
  const [activeView, setActiveView] = useState<View>('Dashboard');
  const [mobileOpen, setMobileOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [oauthProvider, setOauthProvider] = useState<string | null>(null);
  const [integrationNotice, setIntegrationNotice] = useState<string | null>(null);
  const { status: agentStatus, loading: agentStatusLoading, error: agentStatusError, refresh: refreshAgent } = useAgentStatus();
  const { user, tenant, loading, signOut } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (!loading && !user) {
      router.push('/login');
    }
  }, [loading, user, router]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const requestedView = params.get('view');
    if (navItems.some((item) => item.label === requestedView)) setActiveView(requestedView as View);
    const connected = params.get('connected');
    if (connected) setOauthProvider(connected);
    if (params.get('calendar_connected')) setIntegrationNotice('Google Calendar connected for this workspace.');
    if (params.get('calendar_error')) setIntegrationNotice(`Google Calendar connection failed: ${params.get('calendar_error')?.replaceAll('_', ' ')}.`);
    if (requestedView || connected) window.history.replaceState({}, '', window.location.pathname);
  }, []);

  useEffect(() => {
    if (!mobileOpen) return;
    const sidebar=document.querySelector<HTMLElement>('.sidebar');
    const content=document.querySelector<HTMLElement>('.main-shell');
    const previous=document.activeElement as HTMLElement | null;
    const overflow=document.body.style.overflow;
    if(content) content.inert=true;
    document.body.style.overflow='hidden';
    sidebar?.querySelector<HTMLButtonElement>('.mobile-close')?.focus();
    const keydown=(event: KeyboardEvent)=>{
      if(event.key==='Escape'){setMobileOpen(false);return;}
      if(event.key!=='Tab'||!sidebar)return;
      const items=Array.from(sidebar.querySelectorAll<HTMLElement>('button,a[href]')).filter(item=>item.getClientRects().length);
      const first=items[0],last=items[items.length-1];
      if(event.shiftKey&&document.activeElement===first){event.preventDefault();last?.focus();}
      else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus();}
    };
    document.addEventListener('keydown',keydown);
    return ()=>{document.removeEventListener('keydown',keydown);document.body.style.overflow=overflow;if(content)content.inert=false;previous?.focus();};
  },[mobileOpen]);

  const tenantName = tenant?.tenantName ?? 'My Workspace';
  const tenantInitials = tenantName.split(' ').map((w) => w[0]).slice(0, 2).join('').toUpperCase() || 'W';

  const view = useMemo(() => {
    if (activeView === 'Dashboard') return <Dashboard onNavigate={setActiveView} agentStatus={agentStatus} agentStatusLoading={agentStatusLoading} agentStatusError={agentStatusError} onRefresh={refreshAgent} user={user} />;
    if (activeView === 'CRM') return <CRMView onNavigate={setActiveView} onAgentRefresh={refreshAgent} oauthProvider={oauthProvider} />;
    if (activeView === 'Knowledge') return <KnowledgeView onNavigate={setActiveView} onAgentRefresh={refreshAgent} agentStatus={agentStatus} agentStatusError={agentStatusError} />;
    if (activeView === 'Calls') return <CallsModule />;
    if (activeView === 'Callbacks') return <CallbacksModule canEdit={tenant?.role?.toLowerCase() === 'admin'} />;
    if (activeView === 'Meetings') return <MeetingsModule onNavigate={setActiveView} />;
    if (activeView === 'Analytics') return <AnalyticsModule />;
    if (activeView === 'Integrations') return <IntegrationsModule onNavigate={setActiveView} notice={integrationNotice} />;
    if (activeView === 'Settings') return <SettingsModule onAgentRefresh={refreshAgent} agentStatus={agentStatus} agentStatusLoading={agentStatusLoading} agentStatusError={agentStatusError} />;
    return null;
  }, [activeView, agentStatus, agentStatusLoading, agentStatusError, refreshAgent, user, tenant?.role, oauthProvider, integrationNotice]);

  if (loading || !user) {
    return (
      <div className="auth-gate">
        <div className="auth-gate-inner">
          <div className="auth-brand-mark"><Bot size={22} /></div>
          <p>Loading your workspace…</p>
        </div>
      </div>
    );
  }

  return (
    <main className={`app-shell ${collapsed ? 'sidebar-collapsed' : ''}`}><a className="skip-link" href="#workspace-content">Skip to workspace</a><button className="sidebar-toggle" aria-label={collapsed ? 'Expand navigation' : 'Collapse navigation'} aria-expanded={!collapsed} onClick={() => setCollapsed(!collapsed)}><Menu size={16}/></button>
      <Sidebar activeView={activeView} onNavigate={setActiveView} isOpen={mobileOpen} onClose={() => setMobileOpen(false)} agentStatus={agentStatus} agentStatusLoading={agentStatusLoading} agentStatusError={agentStatusError} tenantName={tenantName} initials={tenantInitials} />
      <div className="main-shell"><Topbar onMenu={() => setMobileOpen(true)} user={user} tenantRole={tenant?.role ?? 'MEMBER'} activeView={activeView} onSignOut={() => { void signOut(); router.push('/login'); }} /><div id="workspace-content" tabIndex={-1}>{view}</div></div>
      {mobileOpen && <button className="mobile-backdrop show" onClick={() => setMobileOpen(false)} aria-label="Close menu" />}
    </main>
  );
}
