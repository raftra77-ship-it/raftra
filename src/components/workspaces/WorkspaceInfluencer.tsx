import React, { useState, useEffect } from 'react';
import { Search, MessageCircle, ShieldAlert, BadgeCheck, Clock, Video, Image as ImageIcon, Star, ExternalLink, Activity, CheckCircle2, ArrowUpDown } from 'lucide-react';
import { GlowButton } from '../GlowButton';
import { BrandChatModal, BrandInboxButton, type ChatCreator } from '../inbox/BrandChatModal';

import parsedCreatorsData from '../../data/influencers_parsed.json';
import { fetchLiveGoogleSheetCreators } from '../../utils/liveSheetSync';
import type { InfluencerItemExtended } from '../../types/influencer';

export type { InfluencerItemExtended };

const INITIAL_CREATORS: InfluencerItemExtended[] = (parsedCreatorsData as any[]).map(item => ({
  ...item,
  fakeFollowerScore: item.fakeFollowerScore || 1,
  // No invented social proof. These used to default to 4.8 / 20 reviews / a past client,
  // which meant a creator nobody had ever booked still presented as well-reviewed.
  rating: item.rating ?? null,
  reviewsCount: item.reviewsCount ?? null,
  recentWorks: item.recentWorks || [],
  topComments: item.topComments || []
}));

import { BrandPostedDealsView } from './PostedDealsWorkflow';

/* workspaceId is nullable because this component is mounted on two routes: inside the
   dashboard, where a workspace is always resolved, and on the public /influencer-marketplace
   page, where a signed-out visitor has none. Every authenticated fetch below must therefore
   check it — see loadCreatorsData, which did not and fired a 401 on every public visit. */
/* brandName is gone with the escrow receipt that was the only thing reading it: a
   "confirmation" naming the brand, stamping a verification code and declaring funds
   locked in a vault, for a payment this screen never took. The authHeaders helper went
   with the two calls that used it; what remains reaches the API through the fetch
   interceptor in main.tsx, which attaches the token to every relative request. */
export const WorkspaceInfluencer: React.FC<{ workspaceId: number | null }> = ({ workspaceId }) => {
  const [mainSubTab, setMainSubTab] = useState<'discover' | 'posted_deals' | 'my_collaborations'>('discover');

  /* Real count for the My Collaborations card badge. It read a literal "3 Active" for every
     brand, so the card claimed three live collaborations while the panel underneath
     correctly said there were none. Fetched here rather than reported up from the
     collaborations view, because the badge has to be right before that tab is opened. */
  const [activeCollabCount, setActiveCollabCount] = useState<number | null>(null);

  useEffect(() => {
    if (!workspaceId) return;
    const token = localStorage.getItem('token');
    if (!token) { setActiveCollabCount(null); return; }
    let cancelled = false;
    fetch(`/api/posted-deals/brand/${workspaceId}/collaborations`,
          { headers: { Authorization: `Bearer ${token}` } })
      .then(r => (r.ok ? r.json() : []))
      .then(d => { if (!cancelled) setActiveCollabCount(Array.isArray(d) ? d.length : 0); })
      .catch(() => { if (!cancelled) setActiveCollabCount(null); });
    return () => { cancelled = true; };
  }, [workspaceId]);
  const [creators, setCreators] = useState<InfluencerItemExtended[]>([]);
  // Which handles have a real Raftra account behind them, kept apart from the creator list
  // on purpose: that list is replaced wholesale by the Google Sheet sync and by the saved
  // custom profile, and anything merged into its rows is lost the next time one of those
  // runs. The badge has to survive them, so it is looked up by handle at render time.
  const [claimedHandles, setClaimedHandles] = useState<Set<string>>(new Set());
  const [filterNiche, setFilterNiche] = useState('All');
  const [filterFollowers, setFilterFollowers] = useState('All');
  const [sortBy, setSortBy] = useState('featured');

  // Set when Negotiate is pressed with no brand workspace to hold the conversation.
  const [signInPromptCreator, setSignInPromptCreator] = useState<InfluencerItemExtended | null>(null);

  const isLoggedIn = Boolean(localStorage.getItem('token'));

  // A creator card is reachable only when somebody has claimed that handle. Anything else
  // is a listing: a brand can still write to it, but nothing is delivered until a person
  // signs up and claims it, so the card says so rather than wearing the same green check.
  const onRaftra = (c: InfluencerItemExtended) =>
    c.onRaftra === true ||
    claimedHandles.has(String(c.handle ?? '').replace('@', '').trim().toLowerCase());

  // State for Expert Advice Inquiry Form
  const [showExpertForm, setShowExpertForm] = useState<boolean>(false);
  const [expertInquiryForm, setExpertInquiryForm] = useState({
    userRole: 'Brand / Business Owner',
    name: '',
    email: '',
    phone: '',
    websiteUrl: '',
    instaPage: '',
    campaignGoal: 'Product Sales & Conversions',
    budget: 'No Idea / Need Advice',
    notes: ''
  });
  const [expertInquirySubmitted, setExpertInquirySubmitted] = useState<boolean>(false);
  const [isSubmittingExpert, setIsSubmittingExpert] = useState<boolean>(false);

  // Posts to /api/deals/expert-inquiry, which emails the team. The thank-you screen now
  // waits for the server to confirm rather than appearing regardless, and there is no
  // mailto: hand-off - that asked the visitor to send the mail themselves, and pointed at
  // "raftra.77mail.com", which has no @ and could never be delivered.
  const [expertInquiryError, setExpertInquiryError] = useState<string>('');

  const handleExpertInquirySubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setIsSubmittingExpert(true);
    setExpertInquiryError('');

    try {
      const r = await fetch('/api/deals/expert-inquiry', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(expertInquiryForm),
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok) {
        setExpertInquirySubmitted(true);
      } else {
        setExpertInquiryError(d.detail || 'We could not send that. Please check your name and email and try again.');
      }
    } catch {
      setExpertInquiryError('Could not reach the server. Please try again in a moment.');
    }

    setIsSubmittingExpert(false);
  };

  /* Negotiate opens the conversation - or says why it cannot be opened yet.

     A visitor with no account used to be sent to a form that invented a "guest brand" in
     localStorage; the sign-in panel further down records why that could never deliver a
     message. */
  const handleNegotiateClick = (creator: InfluencerItemExtended) => {
    if (!isLoggedIn || !workspaceId) {
      setSignInPromptCreator(creator);
      return;
    }
    setActiveChat({
      handle: creator.handle,
      name: creator.name,
      avatar: creator.avatar,
      followers: creator.followers,
      email: creator.email,
      phone: creator.phone,
    });
  };

  const mergeCustomProfile = (list: InfluencerItemExtended[]): InfluencerItemExtended[] => {
    const customCardStr = localStorage.getItem('raftra_creator_card_custom');
    if (!customCardStr) return list;
    try {
      const custom = JSON.parse(customCardStr);
      let matched = false;
      const updatedList = list.map(c => {
        if (c.handle === custom.handle || c.name === custom.name || c.id === custom.id) {
          matched = true;
          const deliverables = Array.from(new Set(['UGC Video', ...(custom.deliverables || c.deliverables || ['Reel', 'Story'])]));
          return { ...c, ...custom, deliverables };
        }
        return c;
      });

      if (!matched && custom.name) {
        // A creator added by hand has no booking history here, so no rating is asserted.
        return [{ id: 'creator_custom', deliverables: ['UGC Video'], rating: null, reviewsCount: null, ...custom }, ...list];
      }
      return updatedList;
    } catch (err) {
      return list;
    }
  };

  const loadCreatorsData = () => {
    const token = localStorage.getItem('token');
    // Both are required: the endpoint is workspace-scoped and token-guarded, so calling it
    // without either is a guaranteed 401. The public marketplace has neither until the
    // visitor signs in, and the browse experience does not depend on this call — it only
    // enriches the listing with this brand's own saved/contacted creators.
    if (!workspaceId || !token) return;
    fetch(`/api/workspaces/${workspaceId}/influencers`, {
      headers: { 'Authorization': `Bearer ${token}` }
    }).then(r => (r.ok ? r.json() : null)).then(data => {
      if (Array.isArray(data) && data.length > 0) {
        // The roster stores handles with the @ ('@whoistanaaa'); the database stores them
        // without ('whoistanaaa'), because clean_handle strips it on the way in. A strict
        // === between the two therefore never matched, so handle matching silently did
        // nothing and only the id/name fallbacks ever enriched a card - which is also why
        // no creator could ever be shown as having an account. Compare them normalised.
        const norm = (h: unknown) => String(h ?? '').replace('@', '').trim().toLowerCase();
        setClaimedHandles(new Set(data.filter((inf: any) => inf.on_raftra && norm(inf.handle))
                                      .map((inf: any) => norm(inf.handle))));
        const enriched = INITIAL_CREATORS.map(c => {
          const matched = data.find((inf: any) => (norm(inf.handle) && norm(inf.handle) === norm(c.handle)) || inf.id?.toString() === c.id || inf.name?.toLowerCase() === c.name?.toLowerCase());
          if (matched) {
            return {
              ...c,
              expectedPrice: matched.base_rate ? `₹${matched.base_rate.toLocaleString('en-IN')}` : c.expectedPrice,
              fakeFollowerScore: matched.success_rate ? Math.max(1, 100 - matched.success_rate) : c.fakeFollowerScore,
              onRaftra: !!matched.on_raftra
            };
          }
          // Unmatched means no row in the marketplace table at all, so certainly not signed
          // up: the card says 'not on Raftra yet' rather than claiming anything.
          return { ...c, onRaftra: false };
        });
        setCreators(mergeCustomProfile(enriched));
      } else {
        setCreators(mergeCustomProfile(INITIAL_CREATORS));
      }
    }).catch(() => {
      setCreators(mergeCustomProfile(INITIAL_CREATORS));
    });
  };

  useEffect(() => {
    let isMounted = true;

    const syncLiveSheet = async () => {
      try {
        const liveSheetCreators = await fetchLiveGoogleSheetCreators();
        if (isMounted && liveSheetCreators && liveSheetCreators.length > 0) {
          setCreators(mergeCustomProfile(liveSheetCreators));
        }
      } catch (err) {
        console.warn('Live sheet sync error:', err);
      }
    };

    loadCreatorsData();
    syncLiveSheet();

    const interval = setInterval(syncLiveSheet, 15000);

    const handleSync = () => {
      setCreators(prev => mergeCustomProfile(prev));
    };

    window.addEventListener('storage', handleSync);
    window.addEventListener('creatorProfileUpdated', handleSync);

    return () => {
      isMounted = false;
      clearInterval(interval);
      window.removeEventListener('storage', handleSync);
      window.removeEventListener('creatorProfileUpdated', handleSync);
    };
  }, [workspaceId]);

  // Modals state
  const [activeChat, setActiveChat] = useState<ChatCreator | null>(null);
  const [viewProfile, setViewProfile] = useState<InfluencerItemExtended | null>(null);

  /* The brand's negotiation chat used to live here: a WebSocket to /ws/chat/{room}, a copy of
     the thread in localStorage, and - on first open - a scripted reply "from the creator"
     quoting their rate, so the brand read an answer nobody had sent.

     Nothing reached the creator. That relay was deleted from the backend: unauthenticated,
     keyed on a guessable ws{workspace}_{handle} room, and storing nothing, so the socket
     failed on every open and each message stayed in the browser that typed it. The thread also
     let the brand press "Accept Deal (as Influencer)" on its own screen and then announced
     "Payment Complete & Vault Funded" for a Razorpay payment that was never taken.

     BrandChatModal is the replacement, and it was already written: messages are rows through
     /api/inbox, a proposal is a real deal the creator answers from their own account, and
     approving the work is a server call that issues the creator's verification code. It was
     simply never mounted, so the broken chat was the one on screen. */

  const filteredCreators = creators.filter(c => {
    let nicheMatch = true;
    if (filterNiche !== 'All') {
      const selected = filterNiche.toLowerCase();
      const primary = (c.niche || '').toLowerCase();
      const all = (c.allNiches || []).map(n => n.toLowerCase());
      nicheMatch = primary.includes(selected) || all.some(n => n.includes(selected));
    }

    let followerMatch = true;
    if (filterFollowers !== 'All') {
      const cat = (c.category || '').toLowerCase();
      const fStr = (c.followers || '').replace(/,/g, '').toLowerCase();

      if (filterFollowers === 'Nano') {
        followerMatch = cat === 'nano' || (!fStr.includes('k') && !fStr.includes('m') && parseFloat(fStr) < 10000) || (fStr.includes('k') && parseFloat(fStr) < 10);
      } else if (filterFollowers === 'Micro') {
        followerMatch = cat === 'micro' || (fStr.includes('k') && parseFloat(fStr) >= 10 && parseFloat(fStr) < 100) || (!fStr.includes('k') && !fStr.includes('m') && parseFloat(fStr) >= 10000 && parseFloat(fStr) < 100000);
      } else if (filterFollowers === 'Macro') {
        followerMatch = cat === 'macro' || fStr.includes('m') || (fStr.includes('k') && parseFloat(fStr) >= 100) || (!fStr.includes('k') && !fStr.includes('m') && parseFloat(fStr) >= 100000);
      }
    }

    return nicheMatch && followerMatch;
  });

  const parseFollowerNum = (str: string): number => {
    if (!str) return 0;
    const clean = str.toLowerCase().replace(/,/g, '').trim();
    if (clean.includes('m')) {
      return parseFloat(clean.replace('m', '')) * 1000000;
    }
    if (clean.includes('k')) {
      return parseFloat(clean.replace('k', '')) * 1000;
    }
    const val = parseFloat(clean);
    return isNaN(val) ? 0 : val;
  };

  const parsePriceNum = (str: string): number => {
    if (!str || str.toLowerCase().includes('discuss')) return 0;
    const digits = str.replace(/[^\d]/g, '');
    const val = parseInt(digits, 10);
    return isNaN(val) ? 0 : val;
  };

  const parseReachNum = (str: string): number => {
    if (!str) return 0;
    const clean = str.toLowerCase().replace(/,/g, '').trim();
    const mMatch = clean.match(/([\d\.]+)\s*m/);
    if (mMatch) return parseFloat(mMatch[1]) * 1000000;
    const kMatch = clean.match(/([\d\.]+)\s*k/);
    if (kMatch) return parseFloat(kMatch[1]) * 1000;
    const digits = clean.replace(/[^\d]/g, '');
    const val = parseFloat(digits);
    return isNaN(val) ? 0 : val;
  };

  const sortedCreators = [...filteredCreators].sort((a, b) => {
    if (sortBy === 'followers_desc') {
      return parseFollowerNum(b.followers) - parseFollowerNum(a.followers);
    }
    if (sortBy === 'followers_asc') {
      return parseFollowerNum(a.followers) - parseFollowerNum(b.followers);
    }
    if (sortBy === 'price_desc') {
      return parsePriceNum(b.expectedPrice) - parsePriceNum(a.expectedPrice);
    }
    if (sortBy === 'price_asc') {
      const pA = parsePriceNum(a.expectedPrice);
      const pB = parsePriceNum(b.expectedPrice);
      if (pA === 0) return 1;
      if (pB === 0) return -1;
      return pA - pB;
    }
    // Recommended default: Sort by total Reach / Avg Views (High to Low)
    return parseReachNum(b.avgViews || '') - parseReachNum(a.avgViews || '');
  });

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '30px', paddingBottom: '40px', position: 'relative' }}>

      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <div>
          <h2 style={{ fontSize: '24px', fontFamily: 'var(--font-heading)', marginBottom: '8px', display: 'flex', alignItems: 'center', gap: '10px' }}>
            <BadgeCheck size={24} color="var(--primary)" /> Influencer Marketplace
          </h2>
          <p style={{ color: 'var(--text-secondary)', fontSize: '14px' }}>
            Discover verified creators, negotiate deals securely, and track campaign ROI.
          </p>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
          {/* Where a creator's reply arrives. Without it a reply could only be found by
              reopening that creator's card, and nothing said one was waiting. */}
          {workspaceId && <BrandInboxButton workspaceId={workspaceId} onOpen={setActiveChat} />}
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px', padding: '8px 14px', background: 'rgba(0, 230, 118, 0.08)', border: '1px solid rgba(0, 230, 118, 0.3)', borderRadius: '100px', fontSize: '12px', color: '#00E676', fontWeight: 600 }}>
            <span style={{ width: '8px', height: '8px', borderRadius: '50%', background: '#00E676', display: 'inline-block', boxShadow: '0 0 8px #00E676' }}></span>
            Google Sheet Live Auto-Synced
          </div>
        </div>
      </div>

      {/* LARGE PROMINENT HERO TAB BUTTONS — DARK THEME NO EMOJI */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(260px, 100%), 1fr))', gap: '16px', margin: '10px 0 10px 0' }}>
        <button
          onClick={() => setMainSubTab('discover')}
          style={{
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'flex-start',
            gap: '8px',
            padding: '20px 24px',
            borderRadius: '16px',
            border: mainSubTab === 'discover' ? '2px solid var(--primary, #5A52FF)' : '1px solid rgba(255,255,255,0.12)',
            background: mainSubTab === 'discover' ? '#12121E' : '#0D0D14',
            boxShadow: mainSubTab === 'discover' ? '0 8px 24px rgba(90,82,255,0.25)' : 'none',
            cursor: 'pointer',
            textAlign: 'left',
            transition: 'all 0.2s ease'
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', width: '100%' }}>
            <span style={{ fontSize: '18px', fontWeight: 800, color: mainSubTab === 'discover' ? '#fff' : 'rgba(255,255,255,0.85)', letterSpacing: '-0.02em' }}>
              Discover Creators
            </span>
            {/* Was the literal "29 Live" regardless of how many creators had loaded. */}
            <span style={{ fontSize: '11px', fontWeight: 700, padding: '3px 10px', borderRadius: '12px', background: 'rgba(0,230,118,0.15)', color: '#00e676' }}>
              {creators.length} Live
            </span>
          </div>
          <span style={{ fontSize: '13px', color: mainSubTab === 'discover' ? 'rgba(255,255,255,0.8)' : 'var(--text-secondary)', lineHeight: 1.4 }}>
            Browse verified profiles, pricing & engagement metrics.
          </span>
        </button>

        <button
          onClick={() => setMainSubTab('posted_deals')}
          style={{
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'flex-start',
            gap: '8px',
            padding: '20px 24px',
            borderRadius: '16px',
            border: mainSubTab === 'posted_deals' ? '2px solid var(--primary, #5A52FF)' : '1px solid rgba(255,255,255,0.12)',
            background: mainSubTab === 'posted_deals' ? '#12121E' : '#0D0D14',
            boxShadow: mainSubTab === 'posted_deals' ? '0 8px 24px rgba(90,82,255,0.25)' : 'none',
            cursor: 'pointer',
            textAlign: 'left',
            transition: 'all 0.2s ease'
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', width: '100%' }}>
            <span style={{ fontSize: '18px', fontWeight: 800, color: mainSubTab === 'posted_deals' ? '#fff' : 'rgba(255,255,255,0.85)', letterSpacing: '-0.02em' }}>
              Posted Deals
            </span>
            {isLoggedIn ? (
              <span style={{ fontSize: '11px', fontWeight: 700, padding: '3px 10px', borderRadius: '12px', background: 'rgba(90,82,255,0.2)', color: '#8B85FF' }}>Broadcast</span>
            ) : (
              <span style={{ fontSize: '11px', fontWeight: 800, padding: '3px 10px', borderRadius: '12px', background: 'rgba(255, 75, 75, 0.2)', color: '#FF4B4B', border: '1px solid rgba(255,75,75,0.3)' }}>🔒 Locked</span>
            )}
          </div>
          <span style={{ fontSize: '13px', color: mainSubTab === 'posted_deals' ? 'rgba(255,255,255,0.8)' : 'var(--text-secondary)', lineHeight: 1.4 }}>
            Post requirements & review creator applications.
          </span>
        </button>

        <button
          onClick={() => setMainSubTab('my_collaborations')}
          style={{
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'flex-start',
            gap: '8px',
            padding: '20px 24px',
            borderRadius: '16px',
            border: mainSubTab === 'my_collaborations' ? '2px solid var(--primary, #5A52FF)' : '1px solid rgba(255,255,255,0.12)',
            background: mainSubTab === 'my_collaborations' ? '#12121E' : '#0D0D14',
            boxShadow: mainSubTab === 'my_collaborations' ? '0 8px 24px rgba(90,82,255,0.25)' : 'none',
            cursor: 'pointer',
            textAlign: 'left',
            transition: 'all 0.2s ease'
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', width: '100%' }}>
            <span style={{ fontSize: '18px', fontWeight: 800, color: mainSubTab === 'my_collaborations' ? '#fff' : 'rgba(255,255,255,0.85)', letterSpacing: '-0.02em' }}>
              My Collaborations
            </span>
            {/* The count is hidden rather than shown as "0 Active" while it is unknown (the
                request failed): a zero the app has not verified is its own wrong answer. */}
            {isLoggedIn ? (
              activeCollabCount !== null ? (
                <span style={{ fontSize: '11px', fontWeight: 700, padding: '3px 10px', borderRadius: '12px', background: 'rgba(0,230,118,0.15)', color: '#00e676' }}>
                  {activeCollabCount} Active
                </span>
              ) : null
            ) : (
              <span style={{ fontSize: '11px', fontWeight: 800, padding: '3px 10px', borderRadius: '12px', background: 'rgba(255, 75, 75, 0.2)', color: '#FF4B4B', border: '1px solid rgba(255,75,75,0.3)' }}>🔒 Locked</span>
            )}
          </div>
          <span style={{ fontSize: '13px', color: mainSubTab === 'my_collaborations' ? 'rgba(255,255,255,0.8)' : 'var(--text-secondary)', lineHeight: 1.4 }}>
            Track active deals, content deliverables & payouts.
          </span>
        </button>
      </div>

      {mainSubTab === 'posted_deals' && (
        isLoggedIn && workspaceId ? (
          <BrandPostedDealsView
            workspaceId={workspaceId}
            onOpenChatWithCreator={(handle) => {
              const found = creators.find(c => c.handle.toLowerCase().includes(handle.toLowerCase()));
              if (found) setActiveChat(found);
            }}
            onViewCreatorProfile={(handle) => {
              const found = creators.find(c => c.handle.toLowerCase().includes(handle.toLowerCase()));
              if (found) setViewProfile(found);
            }}
          />
        ) : (
          <div className="glow-card" style={{ padding: '36px', textAlign: 'center', background: '#0D0D14', border: '1px solid rgba(90,82,255,0.4)', borderRadius: '20px', display: 'flex', flexDirection: 'column', alignItems: 'center', gap: '16px' }}>
            <div style={{ fontSize: '36px' }}>🔒</div>
            <h3 style={{ fontSize: '22px', fontWeight: 800, color: '#fff', margin: 0 }}>Posted Deals — Subscriber Dashboard Feature</h3>
            <p style={{ fontSize: '15px', color: 'var(--text-secondary)', maxWidth: '580px', margin: 0, lineHeight: 1.6 }}>
              Posting campaign briefs and receiving applications from creators is exclusive to <strong>Registered Brand & Creator Members</strong>.
              Sign in to your account or register as a Brand to broadcast requirements or manage your campaigns.
            </p>
            <div style={{ display: 'flex', gap: '12px', marginTop: '8px', flexWrap: 'wrap', justifyContent: 'center' }}>
              <GlowButton variant="glow" onClick={() => window.location.href = '/login'} style={{ fontSize: '14px', padding: '10px 24px' }}>
                Sign In / Register as Brand 🚀
              </GlowButton>
              <GlowButton variant="secondary" onClick={() => setMainSubTab('discover')} style={{ fontSize: '14px', padding: '10px 20px' }}>
                Discover Creators
              </GlowButton>
            </div>
          </div>
        )
      )}

      {mainSubTab === 'my_collaborations' && (
        isLoggedIn && workspaceId ? (
          <BrandPostedDealsView
            workspaceId={workspaceId}
            mode="my_collaborations"
            onOpenChatWithCreator={(handle) => {
              const found = creators.find(c => c.handle.toLowerCase().includes(handle.toLowerCase()));
              if (found) setActiveChat(found);
            }}
            onViewCreatorProfile={(handle) => {
              const found = creators.find(c => c.handle.toLowerCase().includes(handle.toLowerCase()));
              if (found) setViewProfile(found);
            }}
          />
        ) : (
          <div className="glow-card" style={{ padding: '36px', textAlign: 'center', background: '#0D0D14', border: '1px solid rgba(90,82,255,0.4)', borderRadius: '20px', display: 'flex', flexDirection: 'column', alignItems: 'center', gap: '16px' }}>
            <div style={{ fontSize: '36px' }}>🔒</div>
            <h3 style={{ fontSize: '22px', fontWeight: 800, color: '#fff', margin: 0 }}>My Collaborations — Locked Member Feature</h3>
            <p style={{ fontSize: '15px', color: 'var(--text-secondary)', maxWidth: '580px', margin: 0, lineHeight: 1.6 }}>
              Tracking active brand collaborations, content deliverables & escrow payouts is exclusive to <strong>Registered Brand & Creator Members</strong>.
              Sign in to your account or register to manage your active deals.
            </p>
            <div style={{ display: 'flex', gap: '12px', marginTop: '8px', flexWrap: 'wrap', justifyContent: 'center' }}>
              <GlowButton variant="glow" onClick={() => window.location.href = '/login'} style={{ fontSize: '14px', padding: '10px 24px' }}>
                Sign In / Register as Brand 🚀
              </GlowButton>
              <GlowButton variant="secondary" onClick={() => setMainSubTab('discover')} style={{ fontSize: '14px', padding: '10px 20px' }}>
                Discover Creators
              </GlowButton>
            </div>
          </div>
        )
      )}

      {mainSubTab === 'discover' && (
        <>
          {/* EXPERT CONSULTATION & INFLUENCER ADVICE BANNER & FORM */}
          <div style={{
            background: 'linear-gradient(180deg, rgba(16, 22, 34, 0.95) 0%, rgba(9, 13, 22, 0.98) 100%)',
            border: '1.5px solid rgba(0, 230, 118, 0.35)',
            borderRadius: '24px',
            padding: '28px 32px',
            boxShadow: '0 12px 40px rgba(0,0,0,0.6), 0 0 25px rgba(0, 230, 118, 0.08)',
            margin: '0 0 20px 0'
          }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '20px' }}>
              <div style={{ flex: 1, minWidth: '300px' }}>
                <div style={{ display: 'inline-flex', alignItems: 'center', gap: '8px', padding: '5px 16px', background: 'rgba(0, 230, 118, 0.12)', border: '1px solid rgba(0, 230, 118, 0.3)', borderRadius: '100px', color: '#00E676', fontWeight: 800, fontSize: '12px', marginBottom: '10px' }}>
                  🤝 NEED EXPERT ADVICE TO HIRE & NEGOTIATE INFLUENCERS?
                </div>
                <h3 style={{ fontSize: '26px', color: '#ffffff', margin: '0 0 8px 0', fontFamily: 'var(--font-heading)', fontWeight: 800, lineHeight: 1.3 }}>
                  Get Free Expert Advice & Curated Influencer Matching
                </h3>
                <p style={{ fontSize: '14.5px', color: 'rgba(255,255,255,0.85)', margin: 0, maxWidth: '850px', lineHeight: 1.6 }}>
                  Whether you are a Brand, Customer, or Creator — share your website, Instagram page & campaign goals. Our Creator Strategists will curate influencers, negotiate rates & revert back within 24 hours.
                </p>
              </div>

              {/* ACTION BUTTONS — PROMINENT BRAND BUTTONS */}
              <div style={{ display: 'flex', alignItems: 'center', gap: '14px', flexWrap: 'wrap' }}>
                {/* REQUEST EXPERT ADVICE — LOGIN BUTTON GRADIENT CSS */}
                <button
                  onClick={() => setShowExpertForm(!showExpertForm)}
                  style={{
                    backgroundImage: showExpertForm
                      ? 'linear-gradient(to right, #1a1a2e 0%, #2d2d44 100%)'
                      : 'linear-gradient(to right, #12121c 0%, #3c3c4f 51%, #12121c 100%)',
                    backgroundSize: '200% auto',
                    color: '#ffffff',
                    border: '1.5px solid rgba(255, 255, 255, 0.4)',
                    padding: '16px 36px',
                    borderRadius: '100px',
                    fontFamily: 'var(--font-heading, "Plus Jakarta Sans", "Inter", sans-serif)',
                    fontWeight: 800,
                    fontSize: '15px',
                    letterSpacing: '0.02em',
                    cursor: 'pointer',
                    whiteSpace: 'nowrap',
                    boxShadow: '0 8px 24px rgba(0, 0, 0, 0.8), inset 0 1px 0 rgba(255, 255, 255, 0.25)',
                    transition: 'all 0.4s cubic-bezier(0.16, 1, 0.3, 1)',
                    display: 'flex',
                    alignItems: 'center',
                    gap: '10px'
                  }}
                  onMouseEnter={(e) => {
                    e.currentTarget.style.backgroundPosition = 'right center';
                    e.currentTarget.style.borderColor = 'rgba(255, 255, 255, 0.75)';
                    e.currentTarget.style.boxShadow = '0 12px 36px rgba(0, 0, 0, 0.95), 0 0 25px rgba(255, 255, 255, 0.25)';
                    e.currentTarget.style.transform = 'translateY(-2px)';
                  }}
                  onMouseLeave={(e) => {
                    e.currentTarget.style.backgroundPosition = 'left center';
                    e.currentTarget.style.borderColor = 'rgba(255, 255, 255, 0.4)';
                    e.currentTarget.style.boxShadow = '0 8px 24px rgba(0, 0, 0, 0.8), inset 0 1px 0 rgba(255, 255, 255, 0.25)';
                    e.currentTarget.style.transform = 'translateY(0)';
                  }}
                >
                  {showExpertForm ? 'Hide Form ✕' : 'Request Expert Advice 📋'}
                </button>

                {/* EXPLORE & HIRE DIRECTLY — RED CREATOR MARKETPLACE ACCENT */}
                <button
                  onClick={() => {
                    const el = document.getElementById('creators-discovery-grid');
                    if (el) el.scrollIntoView({ behavior: 'smooth' });
                  }}
                  style={{
                    background: 'linear-gradient(135deg, rgba(220, 38, 38, 0.25) 0%, rgba(185, 28, 28, 0.4) 100%)',
                    color: '#ffffff',
                    border: '1.5px solid rgba(239, 68, 68, 0.65)',
                    padding: '16px 32px',
                    borderRadius: '100px',
                    fontFamily: 'var(--font-heading, "Plus Jakarta Sans", "Inter", sans-serif)',
                    fontWeight: 800,
                    fontSize: '15px',
                    letterSpacing: '0.02em',
                    cursor: 'pointer',
                    whiteSpace: 'nowrap',
                    boxShadow: '0 6px 24px rgba(220, 38, 38, 0.35)',
                    transition: 'all 0.3s cubic-bezier(0.16, 1, 0.3, 1)',
                    display: 'flex',
                    alignItems: 'center',
                    gap: '8px'
                  }}
                  onMouseEnter={(e) => {
                    e.currentTarget.style.transform = 'translateY(-2px)';
                    e.currentTarget.style.background = 'linear-gradient(135deg, rgba(220, 38, 38, 0.4) 0%, rgba(225, 29, 72, 0.55) 100%)';
                    e.currentTarget.style.borderColor = 'rgba(239, 68, 68, 0.9)';
                    e.currentTarget.style.boxShadow = '0 10px 30px rgba(220, 38, 38, 0.55)';
                  }}
                  onMouseLeave={(e) => {
                    e.currentTarget.style.transform = 'translateY(0)';
                    e.currentTarget.style.background = 'linear-gradient(135deg, rgba(220, 38, 38, 0.25) 0%, rgba(185, 28, 28, 0.4) 100%)';
                    e.currentTarget.style.borderColor = 'rgba(239, 68, 68, 0.65)';
                    e.currentTarget.style.boxShadow = '0 6px 24px rgba(220, 38, 38, 0.35)';
                  }}
                >
                  Explore & Hire Directly ⬇️
                </button>
              </div>
            </div>

            {showExpertForm && (
              <div style={{ marginTop: '24px', paddingTop: '24px', borderTop: '1px solid rgba(255,255,255,0.12)' }}>
                {expertInquirySubmitted ? (
                  <div style={{ background: 'rgba(0, 230, 118, 0.15)', border: '1.5px solid #00E676', borderRadius: '16px', padding: '24px', textAlign: 'center', color: '#fff' }}>
                    <div style={{ fontSize: '32px', marginBottom: '8px' }}>🎉</div>
                    <h4 style={{ fontSize: '20px', color: '#00E676', margin: '0 0 6px 0', fontWeight: 800 }}>Inquiry Received!</h4>
                    <p style={{ fontSize: '14px', color: 'rgba(255,255,255,0.9)', margin: '0 0 14px 0', lineHeight: 1.5 }}>
                      Thank you! Your details have been sent to our Creator Strategy Team.<br />
                      Our strategist will analyze your brand / handle and revert back with curated creator recommendations within 24 hours.
                    </p>
                    <button onClick={() => setExpertInquirySubmitted(false)} style={{ background: 'rgba(255,255,255,0.1)', border: '1px solid rgba(255,255,255,0.2)', color: '#fff', padding: '8px 20px', borderRadius: '100px', fontSize: '12.5px', cursor: 'pointer' }}>
                      Submit Another Request
                    </button>
                  </div>
                ) : (
                  <form onSubmit={handleExpertInquirySubmit} style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '18px' }}>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>I am a *</label>
                      <select
                        value={expertInquiryForm.userRole}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, userRole: e.target.value })}
                        style={{ background: '#0b0b14', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      >
                        <option value="Brand / Business Owner">Brand / Business Owner</option>
                        <option value="Individual Customer / Client">Individual Customer / Client</option>
                        <option value="Agency / Marketer">Agency / Marketer</option>
                        <option value="Creator / Influencer">Creator / Influencer</option>
                      </select>
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Your Full Name *</label>
                      <input
                        type="text"
                        required
                        placeholder="e.g. Ananya Roy"
                        value={expertInquiryForm.name}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, name: e.target.value })}
                        style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      />
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Email Address *</label>
                      <input
                        type="email"
                        required
                        placeholder="ananya@brand.com"
                        value={expertInquiryForm.email}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, email: e.target.value })}
                        style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      />
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Phone / WhatsApp Number *</label>
                      <input
                        type="tel"
                        required
                        placeholder="+91 98765 43210"
                        value={expertInquiryForm.phone}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, phone: e.target.value })}
                        style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      />
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Website URL / Store Link</label>
                      <input
                        type="text"
                        placeholder="https://yourbrand.com (optional)"
                        value={expertInquiryForm.websiteUrl}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, websiteUrl: e.target.value })}
                        style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      />
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Instagram Page / Social Handle</label>
                      <input
                        type="text"
                        placeholder="@yourbrand_official"
                        value={expertInquiryForm.instaPage}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, instaPage: e.target.value })}
                        style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      />
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Campaign Goal</label>
                      <select
                        value={expertInquiryForm.campaignGoal}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, campaignGoal: e.target.value })}
                        style={{ background: '#0b0b14', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      >
                        <option value="Product Sales & Conversions">Product Sales & Conversions</option>
                        <option value="Brand Awareness & Reach">Brand Awareness & Reach</option>
                        <option value="UGC Video Content & Reels">UGC Video Content & Reels</option>
                        <option value="Product Gifting & Unboxing">Product Gifting & Unboxing</option>
                        <option value="App Installs & Leads">App Installs & Leads</option>
                      </select>
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Influencer Budget (in INR)</label>
                      <select
                        value={expertInquiryForm.budget}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, budget: e.target.value })}
                        style={{ background: '#0b0b14', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none' }}
                      >
                        <option value="No Idea / Need Advice">No Idea / Need Advice</option>
                        <option value="₹10,000 – ₹25,000">₹10,000 – ₹25,000</option>
                        <option value="₹25,000 – ₹50,000">₹25,000 – ₹50,000</option>
                        <option value="₹50,000 – ₹2,00,000">₹50,000 – ₹2,00,000</option>
                        <option value="₹2,00,000+">₹2,00,000+</option>
                      </select>
                    </div>

                    <div style={{ gridColumn: 'span 2', display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <label style={{ fontSize: '13px', color: '#ccc', fontWeight: 600 }}>Campaign Requirements & Target Audience Notes</label>
                      <textarea
                        rows={3}
                        placeholder="e.g. We want 5 fashion micro-creators in Delhi for our new launch."
                        value={expertInquiryForm.notes}
                        onChange={e => setExpertInquiryForm({ ...expertInquiryForm, notes: e.target.value })}
                        style={{ background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: '10px', padding: '12px 14px', color: '#fff', fontSize: '14px', outline: 'none', resize: 'vertical' }}
                      />
                    </div>

                    <div style={{ gridColumn: 'span 2', textAlign: 'center', marginTop: '8px' }}>
                      <GlowButton variant="glow" type="submit" disabled={isSubmittingExpert} style={{ padding: '14px 36px', fontSize: '15px', fontWeight: 800, width: '100%' }}>
                        {isSubmittingExpert ? 'Sending Details...' : 'Submit Request & Get Advice 🚀'}
                      </GlowButton>

                      {/* The submission can fail; it used to show the thank-you screen either way. */}
                      {expertInquiryError && (
                        <div style={{
                          marginTop: '10px', padding: '10px 13px', borderRadius: '8px', fontSize: '12.5px',
                          background: 'rgba(255,71,87,0.08)', border: '1px solid rgba(255,71,87,0.3)', color: '#ff6b7a',
                        }}>
                          {expertInquiryError}
                        </div>
                      )}
                    </div>
                  </form>
                )}
              </div>
            )}
          </div>

          {/* PLATFORM PROTECTION & DISINTERMEDIATION SAFETY BANNER */}
          <div
            style={{
              background: 'linear-gradient(135deg, rgba(255, 179, 0, 0.12) 0%, rgba(220, 38, 38, 0.12) 100%)',
              border: '1.5px solid #FFB300',
              borderRadius: '16px',
              padding: '16px 22px',
              display: 'flex',
              alignItems: 'center',
              gap: '16px',
              boxShadow: '0 4px 20px rgba(255,179,0,0.15)'
            }}
          >
            <div style={{ width: '42px', height: '42px', borderRadius: '12px', background: 'rgba(255, 179, 0, 0.2)', border: '1px solid #FFB300', display: 'flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0 }}>
              <ShieldAlert size={24} color="#FFB300" />
            </div>
            <div style={{ flex: 1 }}>
              <div style={{ fontSize: '14px', fontWeight: 900, color: '#FFB300', letterSpacing: '0.04em', textTransform: 'uppercase', marginBottom: '4px', display: 'flex', alignItems: 'center', gap: '8px' }}>
                <span>🛡️ RAFTRA 100% ESCROW PROTECTION POLICY</span>
                <span style={{ fontSize: '10px', background: '#dc2626', color: '#fff', padding: '2px 8px', borderRadius: '100px', fontWeight: 800 }}>STRICT RULE</span>
              </div>
              <p style={{ fontSize: '13px', color: '#fff', margin: 0, fontWeight: 600, lineHeight: 1.5 }}>
                Pay ONLY via Raftra Web Chat & Escrow Vault. Raftra is <b>NOT responsible</b> for deals taken off-platform (direct wire transfers or IG DMs). Sharing contact info in chat = <b>instant account suspension</b>.
              </p>
            </div>
          </div>

          {/* BRAND WORKFLOW STEPPER (HOW TO USE) */}
          <div
            className="glow-card"
            style={{
              background: 'rgba(255,255,255,0.02)',
              border: '1px solid var(--border)',
              borderRadius: '16px',
              padding: '22px 24px',
              boxShadow: '0 4px 20px rgba(0,0,0,0.3)'
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '18px', flexWrap: 'wrap', gap: '12px' }}>
              <div>
                <h3 style={{ fontSize: '17px', margin: '0 0 2px 0', color: '#fff', display: 'flex', alignItems: 'center', gap: '8px', fontFamily: 'var(--font-heading)', fontWeight: 800 }}>
                  ⚡ HOW BRAND CAMPAIGNS WORK (5 SIMPLE STEPS)
                </h3>
                <p style={{ fontSize: '13px', color: 'var(--text-secondary)', margin: 0, fontWeight: 500 }}>
                  Follow this exact step-by-step process from negotiation to payout release.
                </p>
              </div>
              <span style={{ fontSize: '11px', padding: '6px 12px', background: 'rgba(0,230,118,0.15)', color: '#00E676', border: '1px solid #00E676', borderRadius: '20px', fontWeight: 800 }}>
                BRAND CAMPAIGN FLOW
              </span>
            </div>

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(180px, 100%), 1fr))', gap: '12px' }}>
              {[
                { step: '1', title: 'Message the creator', tag: 'On-platform chat', desc: 'Press Negotiate to open the conversation and agree what you need.' },
                { step: '2', title: 'Send a deal proposal', tag: 'Fee (₹) & deliverables', desc: 'Press Propose deal, enter the fee and the deliverables, and send it.' },
                { step: '3', title: 'The creator answers', tag: 'From their own account', desc: 'They accept or decline in their Raftra dashboard; the deal card shows where it stands.' },
                { step: '4', title: 'Receive and check the work', tag: 'Delivered in this thread', desc: 'The creator sends the content through the same conversation.' },
                { step: '5', title: 'Approve the work', tag: 'Creator can then be paid', desc: 'Approve on the deal card. The creator gets a verification code and requests payment from Raftra.' }
              ].map(item => (
                <div key={item.step} style={{ background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '14px', padding: '16px', position: 'relative', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}>
                  <div>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '8px' }}>
                      <span style={{ fontSize: '11.5px', fontWeight: 900, color: '#00E676', letterSpacing: '0.05em' }}>STEP {item.step}</span>
                      <span style={{ width: '22px', height: '22px', borderRadius: '50%', background: '#00E676', color: '#000', fontWeight: 900, fontSize: '12px', display: 'inline-flex', alignItems: 'center', justifyContent: 'center' }}>{item.step}</span>
                    </div>
                    <div style={{ fontSize: '13.5px', fontWeight: 800, color: '#fff', marginBottom: '6px', lineHeight: 1.3 }}>{item.title}</div>
                    <div style={{ fontSize: '10.5px', color: '#00C4CC', fontWeight: 700, marginBottom: '8px', background: 'rgba(0,196,204,0.1)', padding: '3px 8px', borderRadius: '6px', display: 'inline-block' }}>{item.tag}</div>
                  </div>
                  <div style={{ fontSize: '12px', color: 'rgba(255,255,255,0.85)', lineHeight: 1.4, fontWeight: 500 }}>{item.desc}</div>
                </div>
              ))}
            </div>
          </div>

          {/* Filters row */}
          <div id="creators-discovery-grid" style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
            <div className="glow-card" style={{ padding: '16px', display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
              <span style={{ fontSize: '11.5px', fontFamily: 'var(--font-mono)', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', minWidth: '130px', fontWeight: 700 }}>
                <Search size={14} color="#00E676" /> FILTER BY NICHE:
              </span>
              {['All', 'Local / City-based', 'Fashion', 'Fitness', 'Lifestyle', 'Art', 'Education', 'Tech', 'Food', 'Couple Reels'].map((niche) => (
                <button
                  key={niche}
                  onClick={() => setFilterNiche(niche)}
                  style={{
                    padding: '6px 14px',
                    fontSize: '12px',
                    background: filterNiche === niche ? 'rgba(0, 230, 118, 0.15)' : 'rgba(255,255,255,0.02)',
                    border: '1px solid',
                    borderColor: filterNiche === niche ? '#00E676' : 'var(--border)',
                    borderRadius: '20px',
                    color: filterNiche === niche ? '#00E676' : 'var(--text-secondary)',
                    fontWeight: filterNiche === niche ? 700 : 400,
                    cursor: 'pointer',
                    transition: 'all 0.2s'
                  }}
                >
                  {niche}
                </button>
              ))}
            </div>

            <div className="glow-card" style={{ padding: '12px 16px', display: 'flex', gap: '10px', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap' }}>
              <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', flex: 1 }}>
                <span style={{ fontSize: '11.5px', fontFamily: 'var(--font-mono)', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', minWidth: '110px', fontWeight: 700 }}>
                  ⚡ FOLLOWERS:
                </span>
                {[
                  { id: 'All', label: 'All Creators' },
                  { id: 'Nano', label: 'Nano (< 10k)' },
                  { id: 'Micro', label: 'Micro (10k - 100k)' },
                  { id: 'Macro', label: 'Macro (100k+)' }
                ].map((item) => (
                  <button
                    key={item.id}
                    onClick={() => setFilterFollowers(item.id)}
                    style={{
                      padding: '5px 14px',
                      fontSize: '11.5px',
                      background: filterFollowers === item.id ? 'rgba(90, 82, 255, 0.2)' : 'rgba(255,255,255,0.02)',
                      border: '1px solid',
                      borderColor: filterFollowers === item.id ? '#5A52FF' : 'var(--border)',
                      borderRadius: '20px',
                      color: filterFollowers === item.id ? '#fff' : 'var(--text-secondary)',
                      fontWeight: filterFollowers === item.id ? 700 : 400,
                      cursor: 'pointer',
                      transition: 'all 0.2s'
                    }}
                  >
                    {item.label}
                  </button>
                ))}
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                <span style={{ fontSize: '11px', color: 'var(--text-secondary)', fontWeight: 600, display: 'flex', alignItems: 'center', gap: '4px' }}>
                  <ArrowUpDown size={12} color="#00E676" /> Sort:
                </span>
                <select
                  value={sortBy}
                  onChange={(e) => setSortBy(e.target.value)}
                  style={{
                    background: 'rgba(0, 230, 118, 0.1)',
                    border: '1px solid rgba(0, 230, 118, 0.3)',
                    borderRadius: '6px',
                    color: '#00E676',
                    padding: '4px 10px',
                    fontSize: '11.5px',
                    fontWeight: 600,
                    outline: 'none',
                    cursor: 'pointer'
                  }}
                >
                  <option value="featured" style={{ background: '#121216', color: '#fff' }}>🔥 Top Reach (Recommended)</option>
                  <option value="followers_desc" style={{ background: '#121216', color: '#fff' }}>👥 Followers: High ➔ Low ⬇️</option>
                  <option value="followers_asc" style={{ background: '#121216', color: '#fff' }}>👥 Followers: Low ➔ High ⬆️</option>
                  <option value="price_desc" style={{ background: '#121216', color: '#fff' }}>💰 Price: High ➔ Low ⬇️</option>
                  <option value="price_asc" style={{ background: '#121216', color: '#fff' }}>💰 Price: Low ➔ High ⬆️</option>
                </select>
              </div>
            </div>
          </div>

          {/* Influencers grid */}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(320px, 100%), 1fr))', gap: '22px' }}>
            {sortedCreators.map((creator) => (
              <div key={creator.id} className="glow-card" style={{ padding: '22px', display: 'flex', flexDirection: 'column' }}>

                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', marginBottom: '16px' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '14px' }}>
                    <img
                      src={creator.avatar || ("https://ui-avatars.com/api/?name=" + creator.name.replace(' ', '+') + "&background=random&color=fff&size=56")}
                      alt={creator.name}
                      style={{ width: '56px', height: '56px', borderRadius: '50%', objectFit: 'cover', border: '2px solid rgba(255,255,255,0.2)' }}
                    />
                    <div>
                      <h4 style={{ fontSize: '17px', margin: '0 0 4px 0', display: 'flex', alignItems: 'center', gap: '6px', color: '#fff', fontWeight: 700 }}>
                        {creator.name}
                        {onRaftra(creator)
                          ? <BadgeCheck size={15} color="#00E676" />
                          : <Clock size={14} color="#FFB300" />}
                      </h4>
                      <div style={{ fontSize: '13px', color: '#00E676', fontWeight: 600 }}>{creator.handle}</div>
                      {!onRaftra(creator) && (
                        <div style={{ display: 'inline-flex', alignItems: 'center', gap: '4px', marginTop: '5px', fontSize: '10.5px', fontWeight: 700, color: '#FFB300', background: 'rgba(255,179,0,0.12)', border: '1px solid rgba(255,179,0,0.3)', borderRadius: '20px', padding: '2px 8px' }}>
                          NOT ON RAFTRA YET
                        </div>
                      )}
                      {creator.location && (
                        <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '3px' }}>📍 {creator.location}</div>
                      )}
                    </div>
                  </div>
                  <span style={{ fontSize: '11px', background: 'rgba(255,255,255,0.1)', color: '#fff', padding: '5px 10px', borderRadius: '6px', fontWeight: 700, whiteSpace: 'nowrap' }}>
                    {creator.category.toUpperCase()}
                  </span>
                </div>

                <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', flex: 1, marginBottom: '18px' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '14px' }}>
                    <span style={{ color: 'var(--text-secondary)' }}>Followers</span>
                    {(!creator.followers || creator.followers.toLowerCase().includes('view profile')) ? (
                      <a
                        href={creator.profileLink || '#'}
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{ color: '#60A5FA', textDecoration: 'underline', fontWeight: 600 }}
                        onClick={(e) => e.stopPropagation()}
                      >
                        View Profile ↗
                      </a>
                    ) : (
                      <span style={{ color: '#fff', fontWeight: 700 }}>{creator.followers}</span>
                    )}
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '14px' }}>
                    <span style={{ color: 'var(--text-secondary)' }}>Avg Views / Reach</span>
                    {(!creator.avgViews || creator.avgViews.toLowerCase().includes('view profile')) ? (
                      <a
                        href={creator.profileLink || '#'}
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{ color: '#60A5FA', textDecoration: 'underline', fontWeight: 600 }}
                        onClick={(e) => e.stopPropagation()}
                      >
                        View Profile ↗
                      </a>
                    ) : (
                      <span style={{ color: '#00E676', fontWeight: 700, display: 'flex', alignItems: 'center', gap: '4px' }}>
                        <Activity size={14} /> {creator.avgViews}
                      </span>
                    )}
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '14px' }}>
                    <span style={{ color: 'var(--text-secondary)' }}>Fake Follower Score</span>
                    <span style={{ color: creator.fakeFollowerScore < 5 ? '#00E676' : 'var(--warning)', fontWeight: 600, display: 'flex', alignItems: 'center', gap: '4px' }}>
                      <ShieldAlert size={14} /> {creator.fakeFollowerScore}%
                    </span>
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '14px' }}>
                    <span style={{ color: 'var(--text-secondary)' }}>Collab Price Range</span>
                    <span style={{ color: '#00E676', fontWeight: 700 }}>
                      {creator.expectedPrice}
                    </span>
                  </div>

                  <div style={{ marginTop: '8px' }}>
                    <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '8px', fontWeight: 600, letterSpacing: '0.05em' }}>AVAILABLE FOR:</div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                      {creator.deliverables.map(d => {
                        const isUGC = d.toLowerCase().includes('ugc');
                        return (
                          <span
                            key={d}
                            style={{
                              fontSize: '12px',
                              background: isUGC ? 'rgba(255, 77, 77, 0.15)' : 'rgba(0, 230, 118, 0.1)',
                              color: isUGC ? '#FF4D4D' : '#00E676',
                              padding: '4px 10px',
                              borderRadius: '6px',
                              border: isUGC ? '1px solid rgba(255, 77, 77, 0.4)' : '1px solid rgba(0, 230, 118, 0.2)',
                              display: 'flex',
                              alignItems: 'center',
                              gap: '4px',
                              fontWeight: isUGC ? 700 : 500
                            }}
                          >
                            {isUGC ? <Video size={12} color="#FF4D4D" /> : d.includes('Video') ? <Video size={12} /> : <ImageIcon size={12} />} {d}
                          </span>
                        );
                      })}
                    </div>
                  </div>
                </div>

                <div style={{ display: 'flex', gap: '8px' }}>
                  <GlowButton variant="glow" onClick={() => handleNegotiateClick(creator)} style={{ flex: 1, padding: '10px', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '8px', fontSize: '13px' }}>
                    <MessageCircle size={14} /> Negotiate
                  </GlowButton>
                  {creator.profileLink && (
                    <button
                      onClick={() => window.open(creator.profileLink, '_blank')}
                      style={{ padding: '10px 14px', background: 'rgba(255,255,255,0.05)', border: '1px solid var(--border)', borderRadius: '8px', color: '#fff', cursor: 'pointer', fontSize: '13px', display: 'flex', alignItems: 'center', gap: '6px' }}
                    >
                      <ExternalLink size={14} /> Profile
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        </>
      )}

      {/* A signed-out visitor, or one whose workspace has not loaded, pressed Negotiate.

          This used to be a "guest brand" form: a name, a business and a phone number or email
          typed into the page, saved to localStorage, and then a chat opened on the strength of
          it. No account existed, so there was nothing to store the conversation against and no
          inbox for the creator to answer in - the visitor was typing to themselves. It also
          asked for exactly the contact details the chat policy exists to keep out of a
          thread. */}
      {signInPromptCreator && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.85)', backdropFilter: 'blur(8px)', zIndex: 1000, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '20px' }}>
          <div className="glow-card" style={{ width: '100%', maxWidth: '440px', background: '#0D0D14', border: '1.5px solid rgba(90,82,255,0.5)', borderRadius: '20px', padding: '28px', display: 'flex', flexDirection: 'column', gap: '18px', boxShadow: '0 20px 60px rgba(0,0,0,0.9)' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '12px', borderBottom: '1px solid var(--border)', paddingBottom: '16px' }}>
              <div>
                <h3 style={{ fontSize: '19px', fontWeight: 800, color: '#fff', margin: 0 }}>
                  Message {signInPromptCreator.name}
                </h3>
                <div style={{ fontSize: '12.5px', color: 'var(--text-secondary)', marginTop: '6px', lineHeight: 1.55 }}>
                  {isLoggedIn
                    ? 'Your workspace is still loading. Give it a moment, then press Negotiate again.'
                    : 'Conversations and deals are kept against a brand workspace, so messaging a creator needs a Raftra brand account. Browsing stays open without one.'}
                </div>
              </div>
              <button onClick={() => setSignInPromptCreator(null)} aria-label="Close" style={{ background: 'transparent', border: 'none', color: 'var(--text-secondary)', cursor: 'pointer', fontSize: '22px', padding: '0 4px' }}>&times;</button>
            </div>

            {!isLoggedIn && (
              <GlowButton variant="glow" onClick={() => { window.location.href = '/login'; }} style={{ padding: '13px', fontSize: '14px', fontWeight: 800, display: 'flex', justifyContent: 'center' }}>
                Sign in or register as a brand
              </GlowButton>
            )}
            <button onClick={() => setSignInPromptCreator(null)} style={{ background: 'none', border: 'none', color: 'var(--text-secondary)', fontSize: '12.5px', cursor: 'pointer' }}>
              Keep browsing creators
            </button>
          </div>
        </div>
      )}

      {/* The brand's side of the conversation.

          workspaceId gates it because a message is a row belonging to one workspace and one
          creator: there is nowhere to put it until the brand's workspace is known, so
          Negotiate says as much rather than opening a window that cannot send. */}
      {activeChat && workspaceId && (
        <BrandChatModal
          workspaceId={workspaceId}
          creator={activeChat}
          onClose={() => setActiveChat(null)}
        />
      )}

      {/* View Profile Modal */}
      {viewProfile && (
        <div style={{ position: 'fixed', top: 0, left: 0, right: 0, bottom: 0, background: 'rgba(0,0,0,0.8)', zIndex: 100, display: 'flex', alignItems: 'center', justifyContent: 'center', backdropFilter: 'blur(4px)' }}>
          <div className="glow-card" style={{ width: '600px', maxHeight: '85vh', background: '#0a0a0c', padding: '30px', position: 'relative', overflowY: 'auto' }}>
            <button onClick={() => setViewProfile(null)} style={{ position: 'absolute', top: 16, right: 16, background: 'none', border: 'none', color: 'var(--text-secondary)', cursor: 'pointer', fontSize: '24px' }}>&times;</button>

            {/* Header */}
            <div style={{ display: 'flex', alignItems: 'center', gap: '20px', marginBottom: '30px' }}>
              <img src={"https://ui-avatars.com/api/?name=" + viewProfile.name.replace(' ', '+') + "&background=random&color=fff&size=80"} alt={viewProfile.name} style={{ borderRadius: '50%', border: '2px solid var(--primary)' }} />
              <div>
                <h3 style={{ fontSize: '24px', margin: '0 0 8px 0', color: '#fff', display: 'flex', alignItems: 'center', gap: '8px' }}>
                  {viewProfile.name} <BadgeCheck size={18} color="var(--primary)" />
                </h3>
                <div style={{ color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '16px', fontSize: '14px' }}>
                  <span>{viewProfile.handle}</span>
                  {/* Shown only when a real rating exists. "Not rated yet" is information;
                      a default 4.85 beside it would be a claim about work nobody did. */}
                  {viewProfile.rating ? (
                    <span style={{ display: 'flex', alignItems: 'center', gap: '4px', color: 'var(--warning)' }}>
                      <Star size={14} fill="currentColor" /> {viewProfile.rating}
                      {viewProfile.reviewsCount ? ` (${viewProfile.reviewsCount} reviews)` : ''}
                    </span>
                  ) : (
                    <span style={{ color: 'var(--text-muted)' }}>Not rated yet</span>
                  )}
                </div>
              </div>
            </div>

            {/* ESCROW SAFETY BANNER */}
            <div style={{ background: 'rgba(0, 230, 118, 0.08)', border: '1px solid rgba(0, 230, 118, 0.3)', borderRadius: '12px', padding: '12px 16px', marginBottom: '24px', display: 'flex', alignItems: 'center', gap: '12px' }}>
              <CheckCircle2 size={20} color="#00E676" style={{ flexShrink: 0 }} />
              <div style={{ fontSize: '12px', color: '#00E676', lineHeight: 1.4 }}>
                <b>Raftra Escrow Guarantee</b>: Always negotiate & hire through Raftra Web Chat. Funds remain safe in Escrow until you review & approve final video deliverables. Off-platform deals waive all transparency & refund guarantees.
              </div>
            </div>

            {/* Metrics Grid */}
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: '12px', marginBottom: '30px' }}>
              <div style={{ background: 'rgba(255,255,255,0.03)', padding: '16px', borderRadius: '12px', textAlign: 'center' }}>
                <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '8px' }}>Followers</div>
                {(!viewProfile.followers || viewProfile.followers.toLowerCase().includes('view profile')) ? (
                  <a href={viewProfile.profileLink || '#'} target="_blank" rel="noopener noreferrer" style={{ fontSize: '15px', color: '#60A5FA', textDecoration: 'underline', fontWeight: 600 }}>
                    View Profile ↗
                  </a>
                ) : (
                  <div style={{ fontSize: '20px', color: '#fff', fontWeight: 600 }}>{viewProfile.followers}</div>
                )}
              </div>
              <div style={{ background: 'rgba(255,255,255,0.03)', padding: '16px', borderRadius: '12px', textAlign: 'center' }}>
                <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '8px' }}>Engagement</div>
                <div style={{ fontSize: '20px', color: '#fff', fontWeight: 600, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '4px' }}>
                  <Activity size={16} color="var(--success)" /> 4.2%
                </div>
              </div>
              <div style={{ background: 'rgba(255,255,255,0.03)', padding: '16px', borderRadius: '12px', textAlign: 'center' }}>
                <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '8px' }}>Fake Score</div>
                <div style={{ fontSize: '20px', color: '#fff', fontWeight: 600, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '4px' }}>
                  <ShieldAlert size={16} color={viewProfile.fakeFollowerScore < 5 ? "var(--success)" : "var(--warning)"} /> {viewProfile.fakeFollowerScore}%
                </div>
              </div>
            </div>

            {/* Recent Works */}
            <div style={{ marginBottom: '30px' }}>
              <h4 style={{ fontSize: '14px', color: 'var(--text-secondary)', marginBottom: '12px' }}>RECENT BRAND COLLABORATIONS</h4>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px' }}>
                {!(viewProfile.recentWorks || []).length && (
                  <span style={{ fontSize: '13px', color: 'var(--text-muted)' }}>
                    No collaborations recorded on Raftra yet.
                  </span>
                )}
                {(viewProfile.recentWorks || []).map(work => (
                  <span key={work} style={{ padding: '6px 12px', background: 'rgba(90,82,255,0.1)', color: 'var(--primary)', border: '1px solid rgba(90,82,255,0.2)', borderRadius: '20px', fontSize: '12px' }}>
                    {work}
                  </span>
                ))}
              </div>
            </div>

            {/* Recent Posts */}
            <div style={{ marginBottom: '30px' }}>
              <h4 style={{ fontSize: '14px', color: 'var(--text-secondary)', marginBottom: '12px' }}>RECENT POSTS</h4>
              {viewProfile.recentPosts && viewProfile.recentPosts.length > 0 ? (
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: '12px' }}>
                  {viewProfile.recentPosts.map((post, i) => (
                    <div key={i} style={{ aspectRatio: '1', background: 'rgba(255,255,255,0.05)', borderRadius: '8px', display: 'flex', alignItems: 'center', justifyContent: 'center', border: '1px solid var(--border)', overflow: 'hidden' }}>
                      {post.url ? (
                        <div style={{ width: '100%', height: '100%', padding: '8px', wordBreak: 'break-all', fontSize: '10px', color: 'var(--primary)', textAlign: 'center', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                          <a href={post.url} target="_blank" rel="noreferrer" style={{ color: 'inherit', textDecoration: 'none' }}>View Link</a>
                        </div>
                      ) : (
                        <ImageIcon size={24} color="var(--text-muted)" />
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <div style={{ padding: '20px', background: 'rgba(255,255,255,0.02)', borderRadius: '8px', color: 'var(--text-muted)', textAlign: 'center', fontSize: '12px' }}>No recent posts uploaded.</div>
              )}
            </div>

            {/* Top Reviews */}
            <div>
              <h4 style={{ fontSize: '14px', color: 'var(--text-secondary)', marginBottom: '12px' }}>LATEST REVIEWS</h4>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
                {/* Real reviews only. This used to fall back to a generated five-star
                    testimonial - the creator's own first name and a past client spliced
                    into "was amazing to work with ... converted at 3.5x ROAS" - and since
                    not one of the 42 parsed creators carried a review, every profile in the
                    marketplace showed it. It is a review of work that never happened,
                    attributed to a company that never commissioned it, on a named person's
                    profile, read by brands deciding who to pay. */}
                {!(viewProfile.topComments || []).length && (
                  <div style={{ fontSize: '13px', color: 'var(--text-muted)' }}>
                    No reviews yet. This creator has not been rated on Raftra.
                  </div>
                )}
                {(viewProfile.topComments || []).map((comment, idx) => (
                  <div key={idx} style={{ padding: '16px', background: 'rgba(255,255,255,0.03)', borderRadius: '12px', border: '1px solid var(--border)' }}>
                    {/* Filled to the creator's actual rating rather than always five. */}
                    {!!viewProfile.rating && (
                      <div style={{ display: 'flex', gap: '4px', color: 'var(--warning)', marginBottom: '8px' }}>
                        {[1, 2, 3, 4, 5].map(n => (
                          <Star key={n} size={12}
                                fill={n <= Math.round(viewProfile.rating as number) ? 'currentColor' : 'none'} />
                        ))}
                      </div>
                    )}
                    <p style={{ fontSize: '13px', color: '#fff', lineHeight: 1.5, margin: 0 }}>
                      {comment.text}
                    </p>
                    <div style={{ fontSize: '11px', color: 'var(--text-muted)', marginTop: '8px' }}>- {comment.author}</div>
                  </div>
                ))}
              </div>
            </div>

            <GlowButton variant="glow" onClick={() => {
              const profile = viewProfile;
              setViewProfile(null);
              handleNegotiateClick(profile);
            }} style={{ width: '100%', marginTop: '30px', padding: '14px', display: 'flex', justifyContent: 'center', alignItems: 'center', gap: '8px' }}>
              <MessageCircle size={16} /> Negotiate with {viewProfile.name.split(' ')[0]}
            </GlowButton>
          </div>
        </div>
      )}

      {/* Global Styles for Animations */}
      <style dangerouslySetInnerHTML={{
        __html: `
        @keyframes spin { 100% { transform: rotate(360deg); } }
      `}} />
    </div>
  );
};
