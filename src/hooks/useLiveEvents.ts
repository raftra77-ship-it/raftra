import { useEffect, useRef, useState } from 'react';

import { liveSocketUrl } from '../utils/liveSocket';

export interface LiveEvent {
  type: string;
  [key: string]: any;
}

export interface LiveStatus {
  /**
   * Whether live events are actually in hand.
   *
   * False only when this screen wants them and is not getting them - the socket is
   * closed, or between reconnect attempts. That is the case worth knowing about,
   * because it is the moment a screen's fallback poll stops being a safety net and
   * becomes the only way a message can arrive at all.
   *
   * True while the socket is open, and also true when `enabled` is false: a screen that
   * deliberately switched the socket off is not missing anything to make up for.
   */
  live: boolean;
}

// The address rule, and the warning when it is wrong, live in utils/liveSocket.ts - this
// and BrandDashboard.tsx used to hold separate copies of it.
const liveUrl = liveSocketUrl;

// How often the client pings. Short enough to stay under the idle timeouts proxies and
// CDNs apply to a silent connection, long enough that it costs nothing: two tiny frames
// a minute per open screen.
const PING_MS = 25000;

/**
 * Subscribe to the authenticated /ws socket: chat messages, deal updates and payout updates
 * addressed to the signed-in user. The server closes the socket unless the first frame carries
 * a valid token, and only ever sends a user their own events.
 *
 * Reconnects with backoff. Screens using this should still poll occasionally - a socket can
 * be down (sleeping host, network change) and the database is the source of truth.
 *
 * Returns whether the socket is currently carrying events, so those screens can poll at a
 * rate that suits: slowly while this is live and the poll is only a backstop, quickly when
 * it is not and the poll is the delivery path. A deployment with VITE_WS_URL unset never
 * connects at all (see utils/liveSocket.ts), and there a fixed slow poll is the whole of
 * the user's experience of chat.
 */
export function useLiveEvents(onEvent: (event: LiveEvent) => void, enabled = true): LiveStatus {
  const handler = useRef(onEvent);
  handler.current = onEvent;
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!enabled) { setOpen(false); return; }
    let socket: WebSocket | null = null;
    let stopped = false;
    let attempt = 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let beat: ReturnType<typeof setInterval> | undefined;
    // Every connection gets a number, and a callback that is not the current number does
    // nothing. Without it a socket still closing while its replacement opens would call
    // setOpen(false) over the live one and schedule a second, competing reconnect.
    let generation = 0;

    const stopBeat = () => { if (beat) { clearInterval(beat); beat = undefined; } };

    const connect = () => {
      const token = localStorage.getItem('token');
      if (!token || stopped) return;
      const mine = ++generation;
      const ws = new WebSocket(liveUrl());
      socket = ws;
      ws.onopen = () => {
        if (mine !== generation) { try { ws.close(); } catch { /* already closed */ } return; }
        attempt = 0;
        ws.send(JSON.stringify({ type: 'auth', token }));
        setOpen(true);
        // Keep the connection warm. After this auth frame the socket would otherwise say
        // nothing for its whole life, and a silent connection is the one that gets closed.
        stopBeat();
        beat = setInterval(() => {
          if (ws.readyState !== WebSocket.OPEN) return;
          try { ws.send(JSON.stringify({ type: 'ping' })); } catch { /* closing */ }
        }, PING_MS);
      };
      ws.onmessage = event => {
        if (mine !== generation) return;
        let data: LiveEvent;
        try { data = JSON.parse(event.data); } catch { return; /* not ours */ }
        // The heartbeat's reply is plumbing, not something a screen should see.
        if (data && data.type === 'pong') return;
        try { handler.current(data); } catch { /* a screen's handler threw; keep the socket */ }
      };
      ws.onclose = () => {
        if (mine !== generation) return;
        stopBeat();
        setOpen(false);
        if (stopped) return;
        attempt += 1;
        retry = setTimeout(connect, Math.min(30000, 1000 * 2 ** Math.min(attempt, 5)));
      };
      ws.onerror = () => { try { ws.close(); } catch { /* already closed */ } };
    };

    // Backing off is right while a server is down, and wrong once the cause has plainly
    // gone away. A closed laptop or a changed network leaves the socket dead with the next
    // attempt up to 30s out, and the user spends that time on the fallback poll. Coming
    // back online, or back to the tab, is evidence worth acting on immediately.
    const reconnectNow = () => {
      if (stopped) return;
      if (socket && (socket.readyState === WebSocket.OPEN
                     || socket.readyState === WebSocket.CONNECTING)) return;
      if (retry) { clearTimeout(retry); retry = undefined; }
      attempt = 0;
      connect();
    };
    const onVisible = () => { if (document.visibilityState === 'visible') reconnectNow(); };

    connect();
    window.addEventListener('online', reconnectNow);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      stopped = true;
      window.removeEventListener('online', reconnectNow);
      document.removeEventListener('visibilitychange', onVisible);
      stopBeat();
      if (retry) clearTimeout(retry);
      try { socket?.close(); } catch { /* already closed */ }
    };
  }, [enabled]);

  // No token means connect() never ran, so `open` stays false and callers poll at the
  // faster rate - which is right: a signed-out screen has no socket either.
  return { live: open || !enabled };
}
