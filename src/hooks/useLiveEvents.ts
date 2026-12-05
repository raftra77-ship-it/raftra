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

    const connect = () => {
      const token = localStorage.getItem('token');
      if (!token || stopped) return;
      socket = new WebSocket(liveUrl());
      socket.onopen = () => {
        attempt = 0;
        socket?.send(JSON.stringify({ type: 'auth', token }));
        setOpen(true);
      };
      socket.onmessage = event => {
        try { handler.current(JSON.parse(event.data)); } catch { /* not ours */ }
      };
      socket.onclose = () => {
        setOpen(false);
        if (stopped) return;
        attempt += 1;
        retry = setTimeout(connect, Math.min(30000, 1000 * 2 ** Math.min(attempt, 5)));
      };
      socket.onerror = () => { try { socket?.close(); } catch { /* already closed */ } };
    };

    connect();
    return () => {
      stopped = true;
      if (retry) clearTimeout(retry);
      try { socket?.close(); } catch { /* already closed */ }
    };
  }, [enabled]);

  // No token means connect() never ran, so `open` stays false and callers poll at the
  // faster rate - which is right: a signed-out screen has no socket either.
  return { live: open || !enabled };
}
