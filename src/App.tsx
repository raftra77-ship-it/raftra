import { lazy, Suspense, useEffect, useState } from 'react';
import { Routes, Route, useNavigate, useLocation } from 'react-router-dom';
import { LandingPage } from './components/LandingPage';
import './App.css';

// Everything below is code-split: each page downloads only when its route is visited.
// This keeps the dashboard's heavy deps (recharts is ~9MB of source, used only by
// WorkspaceAnalytics) out of the bundle a landing-page visitor has to download.
const AuthScreen = lazy(() => import('./components/AuthScreen').then(m => ({ default: m.AuthScreen })));
const AuthCallback = lazy(() => import('./components/AuthCallback').then(m => ({ default: m.AuthCallback })));
const ForgotPassword = lazy(() => import('./components/ForgotPassword').then(m => ({ default: m.ForgotPassword })));
const ResetPassword = lazy(() => import('./components/ResetPassword').then(m => ({ default: m.ResetPassword })));
const PricingScreen = lazy(() => import('./components/PricingScreen').then(m => ({ default: m.PricingScreen })));
const Checkout = lazy(() => import('./components/Checkout').then(m => ({ default: m.Checkout })));
const OnboardingWizard = lazy(() => import('./components/OnboardingWizard').then(m => ({ default: m.OnboardingWizard })));
const BrandDashboard = lazy(() => import('./pages/BrandDashboard').then(m => ({ default: m.BrandDashboard })));
const CreatorPortal = lazy(() => import('./components/CreatorPortal').then(m => ({ default: m.CreatorPortal })));
const Security = lazy(() => import('./pages/Security').then(m => ({ default: m.Security })));
const AboutUs = lazy(() => import('./pages/AboutUs').then(m => ({ default: m.AboutUs })));
const FeaturePage = lazy(() => import('./pages/FeaturePage').then(m => ({ default: m.FeaturePage })));
const InfluencerMarketplacePage = lazy(() => import('./pages/InfluencerMarketplacePage').then(m => ({ default: m.InfluencerMarketplacePage })));
// Public legal pages. Meta/Google/Razorpay require these to be reachable before granting
// production API access, so they must stay outside the authenticated routes below.
const PrivacyPolicy = lazy(() => import('./pages/PrivacyPolicy').then(m => ({ default: m.PrivacyPolicy })));
const Terms = lazy(() => import('./pages/Terms').then(m => ({ default: m.Terms })));
const DataDeletion = lazy(() => import('./pages/DataDeletion').then(m => ({ default: m.DataDeletion })));

// Public content pages pulled in from the finaldashboard branch. Lazy like the rest so
// they stay out of the landing-page bundle.
const BlogPage = lazy(() => import('./pages/BlogPage').then(m => ({ default: m.BlogPage })));
const CareersPage = lazy(() => import('./pages/CareersPage').then(m => ({ default: m.CareersPage })));
const UserManualsPage = lazy(() => import('./pages/UserManualsPage').then(m => ({ default: m.UserManualsPage })));

// Deferred so the WebGL shader library never blocks first paint. It's a background at
// z-index -10, so arriving a moment after the content is not noticeable.
const FlowyBackground = lazy(() => import('./components/FlowyBackground').then(m => ({ default: m.FlowyBackground })));

// Shown only while a route chunk is in flight (usually imperceptible on a warm connection).
const RouteFallback = () => (
  <div style={{ minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center', color: 'var(--text-secondary)', fontSize: '14px' }}>
    Loading...
  </div>
);

// Reads the JWT payload without trusting it for anything but routing. The server still
// authorises every request; this only decides which screen to show.
function readToken(): { role?: string; exp?: number } | null {
  const raw = localStorage.getItem('token');
  // A failed restore can leave the literal string "undefined" here, which is not a token.
  if (!raw || raw === 'undefined' || raw === 'null') return null;
  try {
    const payload = JSON.parse(atob(raw.split('.')[1]));
    if (payload.exp && payload.exp * 1000 < Date.now()) return null;   // expired
    return payload;
  } catch {
    return null;
  }
}

// Gate for every screen that shows account data. Previously only /dashboard was protected
// (incidentally, inside a fetch effect) — /creator-dashboard and /onboarding rendered in
// full for anonymous visitors, leaking a complete creator profile.
/** Keeps a brand that has already onboarded out of the wizard.
 *
 *  Onboarding "kept appearing again and again" because nothing ever read the is_onboarded
 *  flag the crawl writes - the wizard was reachable at /onboarding forever, and login
 *  routed on whether a workspace row existed, which is true well before onboarding
 *  finishes. This makes the completed state actually terminal.
 *
 *  Renders nothing until the check resolves rather than flashing the wizard first, and on
 *  any error it lets the wizard through: being shown onboarding you did not need is
 *  recoverable, being locked out of it when you do need it is not. */
function RequireNotOnboarded({ children }: { children: React.ReactElement }) {
  const navigate = useNavigate();
  const [state, setState] = useState<'checking' | 'allow'>('checking');

  useEffect(() => {
    const token = localStorage.getItem('token');
    if (!token) { setState('allow'); return; }
    let cancelled = false;
    fetch('/api/workspaces/onboarding-state', { headers: { Authorization: `Bearer ${token}` } })
      .then(r => (r.ok ? r.json() : null))
      .then(d => {
        if (cancelled) return;
        if (d && d.is_onboarded) navigate('/dashboard', { replace: true });
        else setState('allow');
      })
      .catch(() => { if (!cancelled) setState('allow'); });
    return () => { cancelled = true; };
  }, [navigate]);

  // Was `null` while the check ran. The state call is a round trip to a remote database and
  // routinely takes seconds, so an already-onboarded user clicking through to /onboarding
  // sat on a blank white screen until the redirect fired, which reads as the app hanging.
  return state === 'allow' ? children : <RouteFallback />;
}

function RequireAuth({ children, role }: { children: React.ReactElement; role?: 'brand' | 'creator' }) {
  const navigate = useNavigate();
  const payload = readToken();
  const ok = !!payload && (!role || payload.role === role);

  useEffect(() => {
    if (payload && role && payload.role !== role) {
      // Signed in, wrong side of the product — send them to their own dashboard rather
      // than to a login screen they don't need.
      //
      // Only those two roles have a dashboard. Anything else used to land here too,
      // because the test was `creator ? ... : '/dashboard'` — so an account whose role
      // was neither (role='admin', say, which scripts/grant_admin.py sets) was redirected
      // from /dashboard to /dashboard. `ok` stayed false, the fallback rendered, the
      // effect fired again: the account sat on "Loading..." for ever, on every guarded
      // route, with nothing on screen to say why. The landing page is somewhere it can
      // actually render.
      const home = payload.role === 'creator' ? '/creator-dashboard'
        : payload.role === 'brand' ? '/dashboard'
        : '/';
      navigate(home, { replace: true });
    } else if (!payload) {
      localStorage.removeItem('token'); localStorage.removeItem('raftra_onboarded');   // clears expired/corrupt values
      navigate('/login', { replace: true });
    }
  }, [ok]);

  return ok ? children : <RouteFallback />;
}

export default function App() {
  const navigate = useNavigate();
  const location = useLocation();

  // Someone already signed in who lands on /login has nothing to do there - send them
  // to their own dashboard by role. Scoped to /login only, so it never interferes with
  // the OAuth handoff at /auth/callback or the password-reset routes.
  useEffect(() => {
    const token = localStorage.getItem('token');
    if (!token) return;

    try {
      const decoded = JSON.parse(atob(token.split('.')[1]));
      if (location.pathname.toLowerCase() === '/login') {
        if (decoded.role === 'creator') {
          navigate('/creator-dashboard', { replace: true });
        } else if (decoded.role === 'brand') {
          navigate('/dashboard', { replace: true });
        }
      }
    } catch {
      // Malformed token - clear it rather than leaving the app in a half-authed state.
      localStorage.removeItem('token'); localStorage.removeItem('raftra_onboarded');
    }
  }, []);

  const handleLoginComplete = (hasWorkspace: boolean, isCreator?: boolean) => {
    if (isCreator) {
      navigate('/creator-dashboard');
    } else if (hasWorkspace) {
      navigate('/dashboard');
    } else {
      // No workspace yet — send them to onboarding to create one, not back to
      // the marketing page (which leaves them with no way into the product).
      navigate('/onboarding');
    }
  };

  const handleOnboardingComplete = () => {
    // BrandDashboard will refetch and register the workspace if not yet created.
    navigate('/dashboard');
  };

  /* The homepage CTA sent everyone to /login, so a user who was already signed in but had
     not finished setup had to log in again to reach the wizard. Signed-in users now go
     straight where they belong; anonymous visitors still have to authenticate first,
     because /onboarding is behind RequireAuth and creating a workspace needs an account. */
  const handleStartFree = async () => {
    const token = localStorage.getItem('token');
    if (!token) { navigate('/login'); return; }

    const payload = readToken();
    if (payload?.role === 'creator') { navigate('/creator-dashboard'); return; }

    // Login and the wizard both record this, so the common case navigates immediately
    // instead of blocking on a round trip to a remote database. Being wrong is cheap and
    // self-correcting: RequireNotOnboarded bounces a stale "onboarded" back to the
    // dashboard, and the dashboard's own gate handles the reverse.
    let cached: string | null = null;
    try { cached = localStorage.getItem('raftra_onboarded'); } catch { /* private mode */ }
    if (cached === '1') { navigate('/dashboard'); return; }
    if (cached === '0') { navigate('/onboarding'); return; }

    try {
      const r = await fetch('/api/workspaces/onboarding-state', {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!r.ok) { navigate('/login'); return; }
      const st = await r.json();
      try { localStorage.setItem('raftra_onboarded', st.is_onboarded ? '1' : '0'); } catch { /* ignore */ }
      navigate(st.is_onboarded ? '/dashboard' : '/onboarding');
    } catch {
      // Server unreachable - the wizard is the safe landing: it is idempotent and will not
      // create a second workspace for an account that already has one.
      navigate('/onboarding');
    }
  };

  return (
    <>
      <Suspense fallback={null}>
        <FlowyBackground />
      </Suspense>
      <Suspense fallback={<RouteFallback />}>
        <Routes>
          <Route path="/" element={
            <LandingPage
              onStartFree={handleStartFree}
              onBookDemo={() => alert('Demo booked! Aura integration specialist will contact you.')}
            />
          } />

          <Route path="/security" element={<Security />} />
          <Route path="/about" element={<AboutUs />} />
          <Route path="/features/:featureId" element={<FeaturePage />} />

          <Route path="/privacy-policy" element={<PrivacyPolicy />} />
          <Route path="/terms" element={<Terms />} />
          <Route path="/data-deletion" element={<DataDeletion />} />

          <Route path="/blog" element={<BlogPage />} />
          <Route path="/blogs" element={<BlogPage />} />
          <Route path="/careers" element={<CareersPage />} />
          <Route path="/jobs" element={<CareersPage />} />
          <Route path="/docs" element={<UserManualsPage />} />
          <Route path="/manuals" element={<UserManualsPage />} />
          <Route path="/documentation" element={<UserManualsPage />} />

          <Route path="/login" element={
            <AuthScreen onLoginComplete={handleLoginComplete} />
          } />

          <Route path="/auth/callback" element={
            <AuthCallback onLoginComplete={handleLoginComplete} />
          } />

          <Route path="/forgot-password" element={<ForgotPassword />} />
          <Route path="/reset-password" element={<ResetPassword />} />

          <Route path="/pricing" element={
            <PricingScreen onComplete={() => navigate('/checkout')} />
          } />

          <Route path="/checkout" element={
            <div style={{ minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center', background: 'transparent' }}>
              <Checkout onComplete={() => navigate('/onboarding')} />
            </div>
          } />

          <Route path="/onboarding" element={
            <RequireAuth>
              <RequireNotOnboarded>
                <OnboardingWizard onComplete={handleOnboardingComplete} />
              </RequireNotOnboarded>
            </RequireAuth>
          } />

          <Route path="/dashboard/*" element={
            <RequireAuth role="brand">
              <BrandDashboard />
            </RequireAuth>
          } />

          <Route path="/influencer-marketplace/*" element={
            <InfluencerMarketplacePage />
          } />

          <Route path="/marketplace/*" element={
            <InfluencerMarketplacePage />
          } />

          <Route path="/creator-dashboard/*" element={
            <RequireAuth role="creator">
              <CreatorPortal onLogout={() => {
                localStorage.removeItem('token'); localStorage.removeItem('raftra_onboarded');
                navigate('/');
              }} />
            </RequireAuth>
          } />
          <Route path="*" element={<LandingPage onStartFree={() => navigate('/login')} onBookDemo={() => {}} />} />
        </Routes>
      </Suspense>
    </>
  );
}
