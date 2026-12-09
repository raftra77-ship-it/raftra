import { useCallback, useEffect, useState } from 'react';
import { Users2, CreditCard, Cpu, RefreshCw, Tag, Activity, Mail, ShieldCheck } from 'lucide-react';
import { SPECIALIST_PACKAGES } from '../data/specialistPackages';
import '../App.css';

/* Admin console.

   The previous page fetched /api/auth/users (a route that does not exist, so the list was always
   empty), let anyone type an email into "Add User" and appended a row that was never created,
   counted "active subscriptions" from a hardcoded 'pending', and approved payouts with a message
   claiming a Razorpay disbursal had been triggered.

   Everything here is read from /api/admin and /api/payouts, and all of it requires the admin
   role, which is granted only with backend/scripts/grant_admin.py. */

/* These requests carry the token themselves.

   main.tsx patches window.fetch to attach it, but installs that patch inside a
   useEffect on AuthInterceptor - and React runs a child's effects before its
   parent's. So every request this page fired on mount left before the patch
   existed: /api/admin/me came back 401, the page concluded the user was signed
   out, and nothing retried. The console was unreachable on a fresh load while
   the session was perfectly valid, and reachable only if something re-fetched
   later. App.tsx never hit this because it has always passed the header
   explicitly, which is all this does.

   Fixed here rather than by moving the patch earlier in main.tsx, because that
   would start attaching the token to requests that currently go out without one
   - including public endpoints - and this page is the only mount-time caller
   that depends on it. */
const authHeaders = (extra?: Record<string, string>): Record<string, string> => {
  const token = localStorage.getItem('token');
  return { ...(extra || {}), ...(token ? { Authorization: `Bearer ${token}` } : {}) };
};

const readJson = async (r: Response) => {
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(d.detail || `Request failed (${r.status})`), { status: r.status });
  return d;
};

const inr = (n?: number | null) => (n == null ? '—' : `₹${Number(n).toLocaleString('en-IN')}`);
const when = (v?: string | null) => {
  if (!v) return '—';
  const d = new Date(/Z$|[+-]\d{2}:?\d{2}$/.test(v) ? v : `${v}Z`);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString();
};

const panel = { background: 'var(--bg-secondary)', borderRadius: '12px', border: '1px solid var(--border)', padding: '20px' } as const;

/* Rendered only for someone the server has already allowed in: AdminRoute in main.tsx
   asks /api/admin/me first and draws the landing page instead for anyone else, so this
   component no longer carries its own 'signed out' and 'access denied' states.

   Removing them was the point rather than a tidy-up. The denied state used to read
   "This account is not an admin. The role is granted on the server with python
   scripts/grant_admin.py <email>" above a header reading ADMIN CONTROL PANEL - so any
   signed-in user who typed /admin was told that an operator console exists, what it is
   called, and the exact mechanism that opens it. */
export function AdminDashboard() {
  return (
    <div className="dashboard-container" style={{ background: 'transparent', minHeight: '100vh', color: 'white', display: 'flex', flexDirection: 'column' }}>
      <header className="dashboard-header" style={{ padding: '16px 24px', borderBottom: '1px solid var(--border)' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
          <Cpu className="logo-icon" size={20} />
          <span style={{ fontWeight: 800, fontSize: '15px', fontFamily: 'var(--font-heading)' }}>ADMIN CONTROL PANEL</span>
        </div>
      </header>

      <main style={{ padding: '24px', maxWidth: '1100px', margin: '0 auto', width: '100%', boxSizing: 'border-box' }}>
        <>
            <h1 style={{ fontSize: '28px', fontFamily: 'var(--font-heading)', marginBottom: '24px' }}>System administration</h1>
            <Summary />
            <div style={{ ...panel, marginTop: '24px' }}>
              <h2 style={{ fontSize: '18px', margin: '0 0 6px', fontFamily: 'var(--font-heading)', display: 'flex', alignItems: 'center', gap: '8px' }}>
                <Activity size={18} color="#00C4CC" /> Signups and sign-ins
              </h2>
              <p style={{ margin: '0 0 16px', fontSize: '12.5px', color: 'var(--text-secondary)', lineHeight: 1.6 }}>
                Read from the authentication audit log, which is the only record of when an
                account appeared &mdash; the users table has no created date.
              </p>
              <ActivityPanel />
            </div>
            <div style={{ ...panel, marginTop: '24px' }}>
              <h2 style={{ fontSize: '18px', margin: '0 0 16px', fontFamily: 'var(--font-heading)', color: '#00E676', display: 'flex', alignItems: 'center', gap: '8px' }}>
                <CreditCard size={18} /> Creator payout desk
              </h2>
              <PayoutDesk />
            </div>
            <div style={{ ...panel, marginTop: '24px' }}>
              <h2 style={{ fontSize: '18px', margin: '0 0 6px', fontFamily: 'var(--font-heading)', display: 'flex', alignItems: 'center', gap: '8px' }}>
                <Tag size={18} color="#8B85FF" /> Specialist package prices
              </h2>
              <p style={{ margin: '0 0 16px', fontSize: '12.5px', color: 'var(--text-secondary)', lineHeight: 1.6 }}>
                What prospects are quoted in Social Hub. Saving takes effect on the next page
                load &mdash; no deploy. Clearing an override puts the built-in figure back.
              </p>
              <SpecialistPrices />
            </div>
            <div style={{ ...panel, marginTop: '24px' }}>
              <h2 style={{ fontSize: '18px', margin: '0 0 6px', fontFamily: 'var(--font-heading)', display: 'flex', alignItems: 'center', gap: '8px' }}>
                <Mail size={18} color="#FFB300" /> Expert advice enquiries
              </h2>
              <p style={{ margin: '0 0 16px', fontSize: '12.5px', color: 'var(--text-secondary)', lineHeight: 1.6 }}>
                From the Creator Marketplace form. These are stored as well as emailed, so an
                enquiry survives a mail failure &mdash; a row marked <b>not emailed</b> is one
                nobody received, and this is the only record that someone asked.
              </p>
              <ExpertInquiries />
            </div>
            <div style={{ ...panel, marginTop: '24px' }}>
              <h2 style={{ fontSize: '18px', margin: '0 0 16px', fontFamily: 'var(--font-heading)', display: 'flex', alignItems: 'center', gap: '8px' }}>
                <Users2 size={18} /> Registered users
              </h2>
              <UserList />
            </div>
          </>
      </main>
    </div>
  );
}

/* Signups, sign-ins and failed sign-ins over time.

   Hand-drawn bars rather than recharts, which this project already depends on: main.tsx
   imports AdminDashboard eagerly, so anything imported here lands in the bundle every
   visitor downloads - including the signed-out ones who can never open this page. A
   chart library for one admin sparkline is not worth that on every page load. */
const ACTIVITY_RANGES = [7, 30, 90] as const;

function ActivityPanel() {
  const [days, setDays] = useState<number>(30);
  const [data, setData] = useState<any>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setData(null);
    setError(null);
    fetch(`/api/admin/activity?days=${days}`, { headers: authHeaders() })
      .then(readJson)
      .then(d => { if (!cancelled) setData(d); })
      .catch(e => { if (!cancelled) setError(e.message); });
    return () => { cancelled = true; };
  }, [days]);

  const ranges = (
    <div style={{ display: 'flex', gap: '6px' }}>
      {ACTIVITY_RANGES.map(r => (
        <button key={r} onClick={() => setDays(r)}
          style={{ padding: '5px 12px', borderRadius: '100px', cursor: 'pointer',
                   fontSize: '11.5px', fontWeight: 700,
                   background: days === r ? 'rgba(0,196,204,0.15)' : 'transparent',
                   border: `1px solid ${days === r ? '#00C4CC' : 'var(--border)'}`,
                   color: days === r ? '#00C4CC' : 'var(--text-secondary)' }}>
          {r}d
        </button>
      ))}
    </div>
  );

  if (error) {
    return (
      <>
        {ranges}
        <div style={{ marginTop: '12px', fontSize: '13px', color: '#ff6b7a' }}>{error}</div>
      </>
    );
  }
  if (!data) {
    return (
      <>
        {ranges}
        <div style={{ marginTop: '12px', fontSize: '13px', color: 'var(--text-secondary)' }}>
          Loading activity&hellip;
        </div>
      </>
    );
  }

  const w = data.window_totals || {};
  const daily: any[] = Array.isArray(data.daily) ? data.daily : [];
  // One scale for both series so the two bars in a column are comparable.
  const peak = Math.max(1, ...daily.map(d => Math.max(d.login || 0, d.register || 0)));
  // Accounts that predate the audit log have no register event. Saying "14 signups" when
  // the users table holds 19 would under-report by five and look like a bug in the chart.
  const unlogged = (data.users_total || 0) - (data.users_with_register_event || 0);

  const tiles = [
    { label: 'NEW SIGNUPS', value: w.register || 0, sub: `in the last ${data.days} days` },
    { label: 'SIGN-INS', value: w.login || 0, sub: `${data.returning_users?.last_7_days || 0} people in the last 7 days` },
    { label: 'RETURNING (30D)', value: data.returning_users?.last_30_days || 0, sub: `of ${data.users_total || 0} accounts` },
    { label: 'FAILED SIGN-INS', value: w.login_failed || 0, sub: (w.password_reset_requested || 0) + ' password resets asked for' },
  ];

  return (
    <>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '12px', flexWrap: 'wrap' }}>
        {ranges}
        <div style={{ fontSize: '11.5px', color: 'var(--text-muted)' }}>
          log starts {data.history_starts || '—'}
        </div>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: '12px', margin: '16px 0' }}>
        {tiles.map(t => (
          <div key={t.label} style={{ background: 'rgba(255,255,255,0.02)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 14px' }}>
            <div style={{ fontSize: '10.5px', color: 'var(--text-secondary)', fontWeight: 700, letterSpacing: '0.05em' }}>{t.label}</div>
            <div style={{ fontSize: '24px', fontWeight: 800, margin: '4px 0 2px' }}>{t.value}</div>
            <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{t.sub}</div>
          </div>
        ))}
      </div>

      <div style={{ display: 'flex', gap: '16px', fontSize: '11.5px', color: 'var(--text-secondary)', marginBottom: '8px' }}>
        <span><span style={{ display: 'inline-block', width: '9px', height: '9px', borderRadius: '2px', background: '#00E676', marginRight: '6px' }} />signups</span>
        <span><span style={{ display: 'inline-block', width: '9px', height: '9px', borderRadius: '2px', background: '#5A52FF', marginRight: '6px' }} />sign-ins</span>
      </div>

      <div style={{ display: 'flex', alignItems: 'flex-end', gap: '2px', height: '110px', padding: '0 2px 6px', borderBottom: '1px solid var(--border)', overflowX: 'auto' }}>
        {daily.map(d => (
          <div key={d.date} title={`${d.date}  ·  ${d.register} signup(s), ${d.login} sign-in(s), ${d.login_failed} failed`}
               style={{ flex: '1 1 0', minWidth: '5px', display: 'flex', alignItems: 'flex-end', justifyContent: 'center', gap: '1px', height: '100%' }}>
            <div style={{ width: '45%', height: `${((d.register || 0) / peak) * 100}%`, background: '#00E676', borderRadius: '2px 2px 0 0', minHeight: d.register ? '2px' : '0' }} />
            <div style={{ width: '45%', height: `${((d.login || 0) / peak) * 100}%`, background: '#5A52FF', borderRadius: '2px 2px 0 0', minHeight: d.login ? '2px' : '0' }} />
          </div>
        ))}
      </div>
      <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '10.5px', color: 'var(--text-muted)', marginTop: '6px' }}>
        <span>{data.since}</span><span>today</span>
      </div>

      {unlogged > 0 && (
        <div style={{ marginTop: '14px', fontSize: '11.5px', color: 'var(--text-muted)', lineHeight: 1.6 }}>
          {data.users_total} accounts exist but only {data.users_with_register_event}{' '}
          {data.users_with_register_event === 1 ? 'has' : 'have'} a recorded signup &mdash;{' '}
          {unlogged} {unlogged === 1 ? 'predates' : 'predate'} the audit log, so the signup
          bars do not reach back to the very beginning.
        </div>
      )}

      <details style={{ marginTop: '16px' }}>
        <summary style={{ cursor: 'pointer', fontSize: '12.5px', color: 'var(--text-secondary)', fontWeight: 700 }}>
          Latest {(data.recent || []).length} events
        </summary>
        <div style={{ maxHeight: '260px', overflowY: 'auto', marginTop: '10px' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '12px' }}>
            <tbody>
              {(data.recent || []).map((e: any) => (
                <tr key={e.id} style={{ borderTop: '1px solid var(--border)' }}>
                  <td style={{ padding: '6px 8px', color: 'var(--text-muted)', whiteSpace: 'nowrap' }}>{when(e.created_at)}</td>
                  <td style={{ padding: '6px 8px', color: e.event_type === 'login_failed' ? '#ff6b7a' : '#fff', whiteSpace: 'nowrap' }}>{e.event_type}</td>
                  <td style={{ padding: '6px 8px', color: 'var(--text-secondary)' }}>{e.email || '—'}</td>
                  <td style={{ padding: '6px 8px', color: 'var(--text-muted)' }}>{e.detail || ''}</td>
                  <td style={{ padding: '6px 8px', color: 'var(--text-muted)', whiteSpace: 'nowrap' }}>{e.ip_address || ''}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </>
  );
}


/* Configuration health, from the four blocks /api/admin/summary has always returned and
   nothing ever rendered: payments_config, auth_config, rls_config and admin_access.

   Each exists because the state it reports is otherwise visible only in a boot log nobody
   tails - a deployment taking money with no webhook secret, one signing tokens with the
   key from this repository, one where ENABLE_RLS reads true while every scope attempt
   fails. The `detail` strings are the server's own words, shown rather than re-worded, so
   this panel cannot drift from what the server actually decided. */
type HealthState = 'ok' | 'warn' | 'bad';
const HEALTH_COLOUR: Record<HealthState, string> = { ok: '#00E676', warn: '#FFB300', bad: '#ff6b7a' };

function healthRows(data: any): { label: string; state: HealthState; detail: string }[] {
  const p = data.payments_config || {};
  const a = data.auth_config || {};
  const r = data.rls_config || {};
  const ad = data.admin_access || {};

  const payments: HealthState = p.at_risk ? 'bad' : p.checkout_configured && p.webhook_configured ? 'ok' : 'warn';
  /* Not a judgement of our own: `enabled` is the switch, `silently_unenforced` is the
     server's name for switched-on-and-failing-every-time, which reads identical to
     working from outside. */
  const rls: HealthState = r.silently_unenforced ? 'bad' : r.enabled ? 'ok' : 'warn';

  const rows = [
    { label: 'Payments', state: payments, detail: p.detail || '—' },
    { label: 'Token signing key', state: (a.jwt_key_ok ? 'ok' : 'bad') as HealthState, detail: a.detail || '—' },
    { label: 'Tenant isolation', state: rls, detail: r.detail || '—' },
    { label: 'Operator access', state: (ad.configured ? 'ok' : 'bad') as HealthState, detail: ad.detail || '—' },
  ];

  /* The one that decides whether anything else on this page can be believed. Every panel
     below reads platform-wide tables, and an authenticated request arrives inside its own
     RLS tenant scope; the admin guards step back out of it. When that step fails the
     console still renders, filtered to this operator's own rows, with no other sign. */
  if ((r.operator_unscope_failed || 0) > 0) {
    rows.push({
      label: 'Console read scope',
      state: 'bad' as HealthState,
      detail: `${r.operator_unscope_failed} operator request(s) could not leave tenant scope, so the `
            + `panels below are showing one tenant's slice rather than the whole platform. `
            + `${r.last_error ? 'Last error: ' + r.last_error : ''}`,
    });
  }
  return rows;
}

function Summary() {
  const [data, setData] = useState<any>(null);
  useEffect(() => { fetch('/api/admin/summary', { headers: authHeaders() }).then(readJson).then(setData).catch(() => setData(null)); }, []);
  if (!data) return null;
  const sum = (o: Record<string, number> = {}) => Object.values(o).reduce((a, b) => a + b, 0);
  const tiles = [
    { label: 'USERS', value: sum(data.users_by_role), sub: Object.entries(data.users_by_role || {}).map(([k, v]) => `${v} ${k}`).join(' · ') },
    { label: 'PAYOUTS TO REVIEW', value: (data.payouts_by_status?.submitted || 0) + (data.payouts_by_status?.under_review || 0), sub: `${data.payouts_by_status?.approved || 0} approved, awaiting transfer` },
    { label: 'PAYOUTS PAID', value: data.payouts_by_status?.paid || 0, sub: `${data.payouts_by_status?.rejected || 0} rejected` },
    { label: 'DIRECT DEALS', value: sum(data.direct_deals_by_status), sub: Object.entries(data.direct_deals_by_status || {}).map(([k, v]) => `${v} ${k}`).join(' · ') || 'none yet' },
    /* Both were computed by /summary and shown nowhere. Posted deals are the marketplace
       side of the same desk as DIRECT DEALS, and a cashout request is a creator waiting
       on money. */
    { label: 'POSTED DEALS', value: sum(data.posted_deals_by_status), sub: Object.entries(data.posted_deals_by_status || {}).map(([k, v]) => `${v} ${String(k).toLowerCase()}`).join(' · ') || 'none yet' },
    { label: 'CASHOUT REQUESTS', value: data.collab_payment_requests || 0, sub: 'collab applications asking to be paid' },
  ];
  return (
    <>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '16px' }}>
        {tiles.map(t => (
          <div key={t.label} style={panel}>
            <div style={{ fontSize: '11px', color: 'var(--text-secondary)', fontWeight: 700, letterSpacing: '0.05em' }}>{t.label}</div>
            <div style={{ fontSize: '28px', fontWeight: 800, margin: '6px 0 4px' }}>{t.value}</div>
            <div style={{ fontSize: '11.5px', color: 'var(--text-muted)' }}>{t.sub}</div>
          </div>
        ))}
      </div>

      <div style={{ ...panel, marginTop: '24px' }}>
        <h2 style={{ fontSize: '18px', margin: '0 0 6px', fontFamily: 'var(--font-heading)', display: 'flex', alignItems: 'center', gap: '8px' }}>
          <ShieldCheck size={18} color="#00C4CC" /> System health
        </h2>
        <p style={{ margin: '0 0 16px', fontSize: '12.5px', color: 'var(--text-secondary)', lineHeight: 1.6 }}>
          Configuration, not counts. These states were already reported by the server and
          shown nowhere &mdash; a half-configured deployment looks completely normal from
          outside.
        </p>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
          {healthRows(data).map(h => (
            <div key={h.label} style={{ display: 'flex', gap: '10px', alignItems: 'flex-start' }}>
              <span style={{ width: '9px', height: '9px', borderRadius: '50%', background: HEALTH_COLOUR[h.state], marginTop: '5px', flexShrink: 0 }} />
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: '13px', fontWeight: 700 }}>{h.label}</div>
                <div style={{ fontSize: '12px', color: 'var(--text-secondary)', lineHeight: 1.6 }}>{h.detail}</div>
              </div>
            </div>
          ))}
        </div>
      </div>
    </>
  );
}

const PAYOUT_TABS = [
  { id: 'open', label: 'To review', match: (s: string) => s === 'submitted' || s === 'under_review' },
  { id: 'approved', label: 'Approved — transfer pending', match: (s: string) => s === 'approved' },
  { id: 'paid', label: 'Paid', match: (s: string) => s === 'paid' },
  { id: 'rejected', label: 'Rejected', match: (s: string) => s === 'rejected' },
] as const;

function PayoutDesk() {
  const [payouts, setPayouts] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [tab, setTab] = useState<(typeof PAYOUT_TABS)[number]['id']>('open');
  const [busy, setBusy] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    fetch('/api/payouts/admin/all', { headers: authHeaders() }).then(readJson)
      .then(d => { setPayouts(Array.isArray(d) ? d : []); setError(null); })
      .catch(e => setError(e.message))
      .finally(() => setLoading(false));
  }, []);
  useEffect(() => { load(); }, [load]);

  const act = async (p: any, action: 'approve' | 'reject' | 'mark-paid') => {
    let body: any = {};
    if (action === 'approve') {
      if (!window.confirm(`Approve ${inr(p.amount)} for @${p.creator_handle}?\n\n${p.context?.title || ''}\n\nNothing is transferred by this step.`)) return;
      body = { admin_note: 'Approved for transfer.' };
    } else if (action === 'reject') {
      const note = window.prompt('Reason for rejecting (shown to the creator):');
      if (!note || !note.trim()) return;
      body = { admin_note: note.trim() };
    } else {
      const ref = window.prompt(`Transfer reference for ${inr(p.amount)} to @${p.creator_handle} (UTR or UPI transaction id):`);
      if (!ref || !ref.trim()) return;
      body = { payout_ref: ref.trim() };
    }
    setBusy(p.id);
    try {
      await fetch(`/api/payouts/${p.id}/${action}`, { method: 'POST', headers: authHeaders({ 'Content-Type': 'application/json' }), body: JSON.stringify(body) }).then(readJson);
      load();
    } catch (e: any) {
      setError(e.message);
    }
    setBusy(null);
  };

  const current = PAYOUT_TABS.find(t => t.id === tab)!;
  const rows = payouts.filter(p => current.match(p.status));

  return (
    <div>
      <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', marginBottom: '14px', alignItems: 'center' }}>
        {PAYOUT_TABS.map(t => {
          const n = payouts.filter(p => t.match(p.status)).length;
          return (
            <button key={t.id} onClick={() => setTab(t.id)}
              style={{ padding: '6px 14px', borderRadius: '100px', border: '1px solid var(--border)', background: tab === t.id ? 'rgba(90,82,255,0.25)' : 'transparent', color: '#fff', fontSize: '12px', cursor: 'pointer' }}>
              {t.label} ({n})
            </button>
          );
        })}
        <button onClick={load} style={{ marginLeft: 'auto', background: 'none', border: 'none', color: 'var(--text-secondary)', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '4px', fontSize: '12px' }}>
          <RefreshCw size={13} /> Refresh
        </button>
      </div>

      {error && <div style={{ color: '#ff6b7a', fontSize: '12.5px', marginBottom: '10px' }}>{error}</div>}
      {loading ? (
        <div style={{ color: 'var(--text-secondary)', fontSize: '13px' }}>Loading payout requests…</div>
      ) : rows.length === 0 ? (
        <div style={{ color: 'var(--text-secondary)', fontSize: '13px', padding: '8px 0' }}>Nothing here.</div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
          {rows.map(p => (
            <div key={p.id} style={{ padding: '16px', background: 'var(--bg-tertiary)', borderRadius: '10px', border: '1px solid var(--border)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', flexWrap: 'wrap' }}>
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontWeight: 700, fontSize: '14px' }}>
                    #{p.id} · @{p.creator_handle} ({p.creator_name || 'Creator'}) · <span style={{ color: '#00E676' }}>{inr(p.amount)}</span>
                  </div>
                  <div style={{ fontSize: '12.5px', color: 'var(--text-secondary)', marginTop: '4px' }}>
                    {p.context?.title}{p.context?.work_status ? ` · work status: ${p.context.work_status}` : ''}
                  </div>
                  {p.context?.kind === 'unlinked' && (
                    <div style={{ fontSize: '12px', color: '#FFB300', marginTop: '4px' }}>Not linked to a deal — check before paying.</div>
                  )}
                  {p.context?.token_matches === false && (
                    <div style={{ fontSize: '12px', color: '#ff6b7a', marginTop: '4px' }}>Verification code does not match the brand's approval.</div>
                  )}
                </div>
                <div style={{ fontSize: '11.5px', color: 'var(--text-muted)', textAlign: 'right' }}>
                  Requested {when(p.created_at)}{p.reviewed_at ? <><br />Reviewed {when(p.reviewed_at)}</> : null}
                </div>
              </div>

              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '6px 16px', marginTop: '12px', fontSize: '12.5px', fontFamily: 'var(--font-mono)' }}>
                <div>UPI: {p.upi_id || '—'}</div>
                <div>Account: {p.account_number || '—'}</div>
                <div>IFSC: {p.ifsc_code || '—'}</div>
                <div>Holder: {p.bank_account_holder || '—'}</div>
                <div>Bank: {p.bank_name || '—'}</div>
                <div>Code: {p.token_submitted || '—'}</div>
              </div>

              {p.screenshot_url && (
                <a href={p.screenshot_url} target="_blank" rel="noreferrer" style={{ fontSize: '12px', color: '#00C4CC', display: 'inline-block', marginTop: '8px' }}>View proof screenshot ↗</a>
              )}
              {p.admin_note && <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '8px' }}>Note: {p.admin_note}</div>}
              {p.payout_ref && <div style={{ fontSize: '12px', color: '#00E676', marginTop: '4px' }}>Transfer reference: {p.payout_ref}</div>}

              {(p.status === 'submitted' || p.status === 'under_review' || p.status === 'approved') && (
                <div style={{ display: 'flex', gap: '8px', marginTop: '12px', flexWrap: 'wrap' }}>
                  {p.status !== 'approved' && (
                    <button disabled={busy === p.id} onClick={() => act(p, 'approve')} style={{ padding: '7px 14px', background: '#00E676', color: '#000', border: 'none', borderRadius: '6px', fontSize: '12px', fontWeight: 700, cursor: 'pointer' }}>Approve</button>
                  )}
                  {p.status === 'approved' && (
                    <button disabled={busy === p.id} onClick={() => act(p, 'mark-paid')} style={{ padding: '7px 14px', background: '#00C4CC', color: '#000', border: 'none', borderRadius: '6px', fontSize: '12px', fontWeight: 700, cursor: 'pointer' }}>Mark paid…</button>
                  )}
                  <button disabled={busy === p.id} onClick={() => act(p, 'reject')} style={{ padding: '7px 14px', background: 'rgba(239,68,68,0.15)', color: '#EF4444', border: '1px solid #EF4444', borderRadius: '6px', fontSize: '12px', fontWeight: 700, cursor: 'pointer' }}>Reject…</button>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

/* Enquiries from the marketplace's "Request Expert Advice" form.

   They used to be emailed and nothing else, and mail failures there are swallowed on
   purpose - the visitor is told "our team will be in touch" either way - so a lost
   enquiry was invisible from both ends. The `emailed` column is the point of this table:
   false means the row is the only copy. */
function ExpertInquiries() {
  const [rows, setRows] = useState<any[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<number | null>(null);

  const load = useCallback(() => {
    fetch('/api/admin/expert-inquiries', { headers: authHeaders() })
      .then(readJson)
      .then(d => { setRows(Array.isArray(d) ? d : []); setError(null); })
      .catch(e => setError(e.message));
  }, []);
  useEffect(() => { load(); }, [load]);

  const setStatus = async (id: number, status: string) => {
    setBusy(id);
    try {
      const r = await fetch(`/api/admin/expert-inquiries/${id}/status`, {
        method: 'POST',
        headers: { ...authHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ status }),
      });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `Failed (${r.status})`);
      setRows(prev => (prev || []).map(x => (x.id === id ? { ...x, status } : x)));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    setBusy(null);
  };

  if (error) return <div style={{ color: '#ff6b7a', fontSize: '13px' }}>{error}</div>;
  if (!rows) return <div style={{ color: 'var(--text-secondary)', fontSize: '13px' }}>Loading enquiries…</div>;
  if (rows.length === 0) return <div style={{ color: 'var(--text-secondary)', fontSize: '13px' }}>No enquiries yet.</div>;

  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
        <thead>
          <tr style={{ color: 'var(--text-secondary)', textAlign: 'left', borderBottom: '1px solid var(--border)' }}>
            <th style={{ padding: '8px' }}>When</th><th style={{ padding: '8px' }}>Who</th><th style={{ padding: '8px' }}>Contact</th><th style={{ padding: '8px' }}>Goal / budget</th><th style={{ padding: '8px' }}>Email</th><th style={{ padding: '8px' }}>Status</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.id} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)', verticalAlign: 'top' }}>
              <td style={{ padding: '8px', color: 'var(--text-muted)', whiteSpace: 'nowrap' }}>
                {r.created_at ? new Date(r.created_at + 'Z').toLocaleString() : '—'}
              </td>
              <td style={{ padding: '8px' }}>
                <div style={{ color: '#fff', fontWeight: 600 }}>{r.name}</div>
                <div style={{ color: 'var(--text-secondary)', fontSize: '12px' }}>{r.user_role || '—'}</div>
                {r.notes && <div style={{ color: 'var(--text-secondary)', fontSize: '12px', marginTop: '4px', maxWidth: '320px' }}>{r.notes}</div>}
              </td>
              <td style={{ padding: '8px', fontFamily: 'var(--font-mono)', fontSize: '12px' }}>
                <div>{r.email}</div>
                {r.phone && <div style={{ color: 'var(--text-secondary)' }}>{r.phone}</div>}
                {r.website_url && <div style={{ color: 'var(--text-secondary)' }}>{r.website_url}</div>}
                {r.insta_page && <div style={{ color: 'var(--text-secondary)' }}>{r.insta_page}</div>}
              </td>
              <td style={{ padding: '8px', color: 'var(--text-secondary)' }}>
                <div>{r.campaign_goal || '—'}</div>
                <div style={{ color: '#00E676' }}>{r.budget || '—'}</div>
              </td>
              <td style={{ padding: '8px', whiteSpace: 'nowrap' }}>
                {r.emailed
                  ? <span style={{ color: '#00E676' }}>sent</span>
                  : <span style={{ color: '#FFB300', fontWeight: 700 }}>not emailed</span>}
              </td>
              <td style={{ padding: '8px' }}>
                <select
                  value={r.status || 'new'}
                  disabled={busy === r.id}
                  onChange={e => setStatus(r.id, e.target.value)}
                  style={{ background: 'rgba(255,255,255,0.04)', color: '#fff', border: '1px solid var(--border)', borderRadius: '8px', padding: '5px 8px', fontSize: '12.5px' }}
                >
                  <option value="new">new</option>
                  <option value="contacted">contacted</option>
                  <option value="closed">closed</option>
                </select>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function UserList() {
  const [users, setUsers] = useState<any[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { fetch('/api/admin/users', { headers: authHeaders() }).then(readJson).then(d => setUsers(Array.isArray(d) ? d : [])).catch(e => setError(e.message)); }, []);
  if (error) return <div style={{ color: '#ff6b7a', fontSize: '13px' }}>{error}</div>;
  if (!users) return <div style={{ color: 'var(--text-secondary)', fontSize: '13px' }}>Loading users…</div>;
  if (users.length === 0) return <div style={{ color: 'var(--text-secondary)', fontSize: '13px' }}>No registered users.</div>;
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
        <thead>
          <tr style={{ color: 'var(--text-secondary)', textAlign: 'left', borderBottom: '1px solid var(--border)' }}>
            <th style={{ padding: '8px' }}>ID</th><th style={{ padding: '8px' }}>Email</th><th style={{ padding: '8px' }}>Name</th><th style={{ padding: '8px' }}>Role</th><th style={{ padding: '8px' }}>Status</th><th style={{ padding: '8px' }}>Billing</th>
          </tr>
        </thead>
        <tbody>
          {users.map(u => (
            <tr key={u.id} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)' }}>
              <td style={{ padding: '8px', color: 'var(--text-muted)' }}>{u.id}</td>
              <td style={{ padding: '8px', fontFamily: 'var(--font-mono)' }}>{u.email}</td>
              <td style={{ padding: '8px' }}>{u.name || '—'}</td>
              <td style={{ padding: '8px' }}>{u.role}</td>
              <td style={{ padding: '8px', color: u.is_active ? '#00E676' : 'var(--text-muted)' }}>{u.is_active ? 'active' : 'inactive'}</td>
              <td style={{ padding: '8px', color: 'var(--text-secondary)' }}>{u.payment_status || '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
/* Price editor for the Social Hub packages.

   The API for this already existed - PUT and DELETE /api/admin/specialist-packages/{slug}
   - with nothing calling them, so changing a quoted price meant hand-rolling a request
   with an admin cookie. Hence this.

   Two values per package, because the page uses them for different things: price_label is
   the string a customer reads ("Starting from Rs 25,000/month"), and base_price is the
   number attached to the enquiry that reaches the inbox. A label alone is allowed - the
   card then falls back to the built-in number - so base_price may be blank.

   Deliberately only the five slugs in SPECIALIST_PACKAGES: the backend accepts any string,
   and a free-text slug box would let an admin create an override no card reads and then
   wonder why the price never changed. */
function SpecialistPrices() {
  type Override = { price_label: string; base_price: number | null };
  const [overrides, setOverrides] = useState<Record<string, Override> | null>(null);
  const [draft, setDraft] = useState<Record<string, { label: string; base: string }>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  /* Read through the same public endpoint the Social Hub card reads, not an admin-only
     one, so this screen cannot show a price the page would not show. */
  const load = useCallback(() => {
    fetch('/api/deals/specialist-packages')
      .then(readJson)
      .then(d => {
        const map: Record<string, Override> = {};
        for (const p of Array.isArray(d.packages) ? d.packages : []) {
          if (p && p.slug) map[p.slug] = { price_label: p.price_label, base_price: p.base_price ?? null };
        }
        setOverrides(map);
        setDraft({});
      })
      .catch(e => { setError(e.message); setOverrides({}); });
  }, []);

  useEffect(() => { load(); }, [load]);

  const save = async (slug: string) => {
    const pkg = SPECIALIST_PACKAGES.find(p => p.slug === slug);
    if (!pkg || !overrides) return;
    const live = overrides[slug];
    const d = draft[slug] || {
      label: live?.price_label ?? pkg.defaultPriceLabel,
      base: live?.base_price != null ? String(live.base_price) : String(pkg.defaultBasePrice),
    };
    const label = d.label.trim();
    if (!label) { setError('The quoted price cannot be empty.'); return; }
    /* Checked here rather than sent: the API types base_price as an int, so a non-numeric
       entry comes back as a 422 whose body says nothing an admin can act on. */
    const baseRaw = d.base.trim();
    if (baseRaw && !/^[0-9]+$/.test(baseRaw)) {
      setError('Base price must be a whole number of rupees, or blank.');
      return;
    }
    setBusy(slug); setError(null); setNote(null);
    try {
      await fetch(`/api/admin/specialist-packages/${encodeURIComponent(slug)}`, {
        method: 'PUT',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ price_label: label, base_price: baseRaw ? Number(baseRaw) : null }),
      }).then(readJson);
      setNote(`${pkg.title}: prospects now see "${label}".`);
      load();
    } catch (e: any) {
      setError(e.message);
    } finally {
      setBusy(null);
    }
  };

  const clear = async (slug: string) => {
    const pkg = SPECIALIST_PACKAGES.find(p => p.slug === slug);
    if (!pkg) return;
    setBusy(slug); setError(null); setNote(null);
    try {
      await fetch(`/api/admin/specialist-packages/${encodeURIComponent(slug)}`, { method: 'DELETE', headers: authHeaders() })
        .then(readJson);
      setNote(`${pkg.title}: back to the built-in ${pkg.defaultPriceLabel}.`);
      load();
    } catch (e: any) {
      setError(e.message);
    } finally {
      setBusy(null);
    }
  };

  if (overrides === null) {
    return <div style={{ color: 'var(--text-secondary)', fontSize: '13px' }}>Loading prices&hellip;</div>;
  }

  const field = {
    width: '100%', boxSizing: 'border-box' as const, background: 'rgba(255,255,255,0.04)',
    border: '1px solid var(--border)', borderRadius: '8px', padding: '7px 9px',
    color: '#fff', fontSize: '12.5px',
  };
  const btn = {
    padding: '7px 12px', borderRadius: '8px', border: '1px solid var(--border)',
    fontSize: '12px', cursor: 'pointer', color: '#fff', whiteSpace: 'nowrap' as const,
  };

  return (
    <div>
      {error && <div style={{ color: '#ff6b7a', fontSize: '12.5px', marginBottom: '10px' }}>{error}</div>}
      {note && <div style={{ color: '#00E676', fontSize: '12.5px', marginBottom: '10px' }}>{note}</div>}

      <div style={{ overflowX: 'auto' }}>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
          <thead>
            <tr style={{ color: 'var(--text-secondary)', textAlign: 'left', borderBottom: '1px solid var(--border)' }}>
              <th style={{ padding: '8px', minWidth: '150px' }}>Package</th>
              <th style={{ padding: '8px', minWidth: '210px' }}>Quoted price</th>
              <th style={{ padding: '8px', minWidth: '110px' }}>Base (&#8377;)</th>
              <th style={{ padding: '8px' }}>Source</th>
              <th style={{ padding: '8px' }}></th>
            </tr>
          </thead>
          <tbody>
            {SPECIALIST_PACKAGES.map(pkg => {
              const live = overrides[pkg.slug];
              const isOverride = !!live;
              const d = draft[pkg.slug] || {
                label: live?.price_label ?? pkg.defaultPriceLabel,
                base: live?.base_price != null ? String(live.base_price) : String(pkg.defaultBasePrice),
              };
              const dirty = !!draft[pkg.slug];
              const working = busy === pkg.slug;
              return (
                <tr key={pkg.slug} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)' }}>
                  <td style={{ padding: '8px', verticalAlign: 'top' }}>
                    <div style={{ fontWeight: 600 }}>{pkg.title}</div>
                    <div style={{ fontSize: '11px', color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>{pkg.slug}</div>
                  </td>
                  <td style={{ padding: '8px', verticalAlign: 'top' }}>
                    <input
                      style={field} value={d.label} disabled={working}
                      onChange={e => setDraft(s => ({ ...s, [pkg.slug]: { ...d, label: e.target.value } }))} />
                  </td>
                  <td style={{ padding: '8px', verticalAlign: 'top' }}>
                    <input
                      style={field} value={d.base} disabled={working} inputMode="numeric"
                      placeholder="blank = none"
                      onChange={e => setDraft(s => ({ ...s, [pkg.slug]: { ...d, base: e.target.value } }))} />
                  </td>
                  <td style={{ padding: '8px', verticalAlign: 'top', color: isOverride ? '#8B85FF' : 'var(--text-muted)', fontSize: '12px' }}>
                    {isOverride ? 'Admin-set' : 'Built-in'}
                    {!isOverride && (
                      <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{pkg.defaultPriceLabel}</div>
                    )}
                  </td>
                  <td style={{ padding: '8px', verticalAlign: 'top' }}>
                    <div style={{ display: 'flex', gap: '6px' }}>
                      <button
                        onClick={() => save(pkg.slug)} disabled={working || !dirty}
                        title={dirty ? 'Save this price' : 'Change a value first'}
                        style={{ ...btn, background: dirty ? 'rgba(90,82,255,0.3)' : 'transparent', opacity: working || !dirty ? 0.5 : 1 }}>
                        {working ? 'Saving…' : 'Save'}
                      </button>
                      {isOverride && (
                        <button
                          onClick={() => clear(pkg.slug)} disabled={working}
                          title="Remove the override and use the built-in price"
                          style={{ ...btn, background: 'transparent', opacity: working ? 0.5 : 1 }}>
                          Reset
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      <button
        onClick={load}
        style={{ ...btn, background: 'transparent', marginTop: '12px', display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
        <RefreshCw size={13} /> Reload
      </button>
    </div>
  );
}
