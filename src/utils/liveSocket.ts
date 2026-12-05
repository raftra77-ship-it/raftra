/**
 * The address of the authenticated /ws socket (chat messages, deal and payout updates, the
 * agent activity feed).
 *
 * This cannot ride the relative path the REST calls use. Vercel's rewrites proxy HTTP but
 * not the WebSocket upgrade handshake, so in production the socket has to address the
 * backend host directly, and VITE_WS_URL is what carries it:
 *
 *     VITE_WS_URL = wss://raftra-api.onrender.com/ws
 *
 * Vite inlines that at build time, so changing it needs a redeploy, not a restart.
 *
 * Without it the fallback below points at the frontend's own origin, which only works when
 * the API is served from that same domain. On Vercel it is not, so the upgrade is refused
 * and the socket reconnects forever. Nothing breaks visibly - every screen using this also
 * polls, so chat and the feed keep working on a 20-30 second delay - which is exactly why
 * it is worth a warning. A silent permanent failure that looks like success is only
 * findable by taking apart a deployed bundle.
 */

let warnedAboutFallback = false;

export function liveSocketUrl(): string {
  const configured = import.meta.env.VITE_WS_URL;
  if (configured) return configured;

  if (import.meta.env.DEV) return 'ws://localhost:8005/ws';

  const sameOrigin =
    `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws`;

  // Once per page load: this is called again on every reconnect attempt.
  if (!warnedAboutFallback) {
    warnedAboutFallback = true;
    console.warn(
      `[raftra] VITE_WS_URL is not set, so the live socket is pointed at ${sameOrigin}. ` +
      'If the API is served from another host it will never connect, and live updates ' +
      'will silently fall back to polling. Set VITE_WS_URL to the backend socket ' +
      '(wss://<api-host>/ws) and redeploy - Vite inlines it at build time.'
    );
  }
  return sameOrigin;
}
