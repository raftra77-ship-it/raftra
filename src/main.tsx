import { StrictMode, Suspense, lazy, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter, Routes, Route } from 'react-router-dom'
import './index.css'
import App from './App.tsx'

/* Loaded only once someone has been allowed in.

   It used to be a static import, which put the whole operator console - the user
   list, the payout desk, the activity log - into the bundle every visitor downloads,
   including signed-out ones. Nothing in it is a secret the client could keep, since
   the data lives behind the API, but there is no reason to ship the markup for a page
   almost nobody may open, and a reader of the bundle learns nothing about it now. */
const AdminDashboard = lazy(() =>
  import('./pages/AdminDashboard.tsx').then(m => ({ default: m.AdminDashboard })))

function AuthInterceptor({ children }: { children: React.ReactNode }) {
  useEffect(() => {
    const originalFetch = window.fetch;
    window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      // Don't intercept external API calls if any, but fine for now since all are relative or localhost
      if (typeof input === 'string' && (input.startsWith('/') || input.includes('localhost') || input.includes(window.location.hostname))) {
        const token = localStorage.getItem('token');
        if (token) {
          init = init || {};
          init.headers = {
            ...init.headers,
            Authorization: `Bearer ${token}`
          };
        }
      }
      return originalFetch(input, init);
    };
    return () => { window.fetch = originalFetch; };
  }, []);

  return <>{children}</>;
}

/* /admin, to anyone who may not open it, behaves exactly like a URL that does not exist.

   App.tsx routes `*` to the landing page, so that is what an unknown path shows. This
   renders the same <App />, at the same URL, with no redirect: a visitor who guesses
   /admin sees the marketing site, identical to /asdf. No header, no "admin access
   required", no mention that a console exists or how the role is granted - the previous
   page said all three.

   The decision comes from the server. GET /api/admin/me answers 404 for anyone not on
   ADMIN_EMAILS, so this cannot be talked out of it by editing anything in the browser;
   and even if it could, every route behind it answers 404 as well. This only chooses
   which of two pages to draw. */
function AdminRoute() {
  const [allowed, setAllowed] = useState<boolean | null>(null);

  useEffect(() => {
    const token = localStorage.getItem('token');
    if (!token) { setAllowed(false); return; }
    let cancelled = false;
    fetch('/api/admin/me', { headers: { Authorization: `Bearer ${token}` } })
      .then(r => (r.ok ? r.json() : null))
      .then(d => { if (!cancelled) setAllowed(Boolean(d && d.is_admin)); })
      .catch(() => { if (!cancelled) setAllowed(false); });
    return () => { cancelled = true; };
  }, []);

  // Nothing at all while the server is deciding: a flash of either page would give the
  // answer away before the answer exists.
  if (allowed === null) return null;
  if (!allowed) return <App />;
  return (
    <Suspense fallback={null}>
      <AdminDashboard />
    </Suspense>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <AuthInterceptor>
      <BrowserRouter>
        <Routes>
          <Route path="/admin" element={<AdminRoute />} />
          <Route path="/*" element={<App />} />
        </Routes>
      </BrowserRouter>
    </AuthInterceptor>
  </StrictMode>,
)
