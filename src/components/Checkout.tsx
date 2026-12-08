import { useEffect, useState } from 'react';
import { CreditCard, Zap, CheckCircle2 } from 'lucide-react';
import { useRazorpay } from 'react-razorpay';
import '../App.css';

interface CheckoutProps {
  onComplete: () => void;
}

export function Checkout({ onComplete }: CheckoutProps) {
  const [isLoading, setIsLoading] = useState(false);
  const [email, setEmail] = useState('');
  const { Razorpay } = useRazorpay();

  // What a subscription actually costs, from the server. SUBSCRIPTION_PRICE_INR is an
  // environment variable so the figure can change without a deploy; this button had it
  // written in as a string, so lowering the variable to 1 for a test payment left the page
  // saying 'Subscribe - Rs 2000/mo' while Razorpay charged Rs 1. Null until the fetch
  // answers, and the button shows no figure rather than a stale one.
  const [priceInr, setPriceInr] = useState<number | null>(null);
  useEffect(() => {
    let live = true;
    fetch('/api/payments/config')
      .then(r => (r.ok ? r.json() : null))
      .then(d => { if (live && d && typeof d.subscription_price_inr === 'number') setPriceInr(d.subscription_price_inr); })
      .catch(() => { /* the button simply reads 'Subscribe' until this succeeds */ });
    return () => { live = false; };
  }, []);

  const handleSubscribe = async () => {
    setIsLoading(true);
    try {
      const token = localStorage.getItem('token');
      const headers: Record<string, string> = { 'Content-Type': 'application/json' };
      if (token) headers['Authorization'] = `Bearer ${token}`;

      // 1. Create order on backend
      let order;
      try {
        const response = await fetch('/api/payments/create-order', {
          method: 'POST',
          headers,
          body: JSON.stringify({ purpose: 'subscription', email }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.id) throw new Error(data.detail || "Failed to create order");
        order = data;
      } catch (e: any) {
        console.error("Order creation failed:", e);
        alert("Could not start payment: " + (e.message || "Please try again."));
        return;
      }

      // 2. Setup Razorpay options
      // The server returns the key that pairs with its own secret; the env var is a fallback.
      const rzpKey = order.key_id || import.meta.env.VITE_RAZORPAY_KEY_ID;

      if (!rzpKey || rzpKey === 'rzp_test_placeholder') {
        alert("Payment gateway is not configured. Please contact support.");
        return;
      }

      const options = {
        key: rzpKey, // Enter the Key ID generated from the Dashboard
        amount: order.amount, // Amount is in currency subunits. Default currency is INR. Hence, 50000 refers to 50000 paise
        currency: order.currency,
        name: "Raftra Premium",
        description: "Pro Subscription",
        order_id: order.id, //This is a sample Order ID. Pass the `id` obtained in the response of Step 1
        handler: async function (response: any) {
            // 3. Verify payment on backend — only treat the payment as successful
            // once the server confirms the signature, never on the client alone.
            try {
                const verifyRes = await fetch('/api/payments/verify-payment', {
                    method: 'POST',
                    headers,
                    body: JSON.stringify({
                        razorpay_payment_id: response.razorpay_payment_id,
                        razorpay_order_id: response.razorpay_order_id,
                        razorpay_signature: response.razorpay_signature,
                        email: email
                    })
                });
                const result = await verifyRes.json().catch(() => ({}));
                if (!verifyRes.ok || result.status !== 'success') {
                    throw new Error(result.detail || "Payment verification failed");
                }
                alert("Payment Successful!");
                onComplete();
            } catch (e: any) {
                console.error("Payment verification failed:", e);
                alert("We couldn't confirm your payment yet. If money was deducted, it will be credited to your account automatically once Razorpay confirms it (usually within a few minutes). Contact support if it does not appear.");
            }
        },
        prefill: {
            email: email,
        },
        theme: {
            color: "#5A52FF"
        }
      };

      const rzp = new Razorpay(options);
      rzp.on('payment.failed', function (response: any){
          console.error(response.error.description);
          alert("Payment Failed");
      });
      rzp.open();

    } catch (error) {
      console.error("Payment failed to initialize:", error);
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div style={{ background: 'var(--bg-secondary)', padding: '24px', borderRadius: '12px', border: '1px solid var(--border)', maxWidth: '400px', margin: '0 auto', textAlign: 'center' }}>
      <div style={{ display: 'inline-flex', padding: '12px', borderRadius: '50%', background: 'var(--accent-glow)', color: 'var(--accent)', marginBottom: '16px' }}>
        <Zap size={24} />
      </div>
      <h2 style={{ fontSize: '20px', fontFamily: 'var(--font-heading)', marginBottom: '8px' }}>Pro Subscription</h2>
      <p style={{ color: 'var(--text-secondary)', fontSize: '14px', marginBottom: '24px' }}>
        Unlock full agent coordination, advanced analytics, and unlimited projects.
      </p>

      <div style={{ background: 'var(--bg-tertiary)', padding: '16px', borderRadius: '8px', marginBottom: '24px', textAlign: 'left' }}>
        <h3 style={{ fontSize: '14px', marginBottom: '12px', display: 'flex', alignItems: 'center', gap: '8px' }}>
          <CreditCard size={16}/> Secure Payment
        </h3>
        
        <input 
          type="email" 
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          placeholder="Billing Email" 
          aria-describedby="billing-email-hint"
          style={{ width: '100%', padding: '10px', borderRadius: '6px', border: '1px solid var(--border)', background: 'transparent', color: 'white', marginBottom: '0', outline: 'none' }}
        />

        {/* Why Subscribe does nothing until this is filled.
            The button is disabled on an empty email, and the only sign of it was
            opacity 0.7 - which reads as an ordinary button that ignores your click.
            Rendered in both states, not only the empty one, so typing the first
            character does not shift the rest of the card up a line.

            It names the Raftra account rather than just saying "billing email",
            because the next thing that goes wrong is an address with no account
            behind it: the server answers 404 and checkout cannot start. */}
        <p id="billing-email-hint" aria-live="polite"
           style={{ margin: '6px 2px 12px', fontSize: '12px', lineHeight: 1.4, color: 'var(--text-secondary)' }}>
          {email
            ? 'We will find your account from this address and send the receipt here.'
            : 'Enter the email on your Raftra account to enable Subscribe.'}
        </p>
        
        <ul style={{ listStyle: 'none', padding: 0, margin: 0, display: 'flex', flexDirection: 'column', gap: '8px', fontSize: '13px', color: 'var(--text-secondary)' }}>
          <li style={{ display: 'flex', alignItems: 'center', gap: '6px' }}><CheckCircle2 size={14} style={{ color: 'var(--success)' }}/> Unlimited AI Agents</li>
          <li style={{ display: 'flex', alignItems: 'center', gap: '6px' }}><CheckCircle2 size={14} style={{ color: 'var(--success)' }}/> Dedicated Account Manager</li>
          <li style={{ display: 'flex', alignItems: 'center', gap: '6px' }}><CheckCircle2 size={14} style={{ color: 'var(--success)' }}/> Priority Support</li>
        </ul>
      </div>

      <button 
        onClick={handleSubscribe} 
        disabled={isLoading || !email}
        className="glow-button" 
        style={{ width: '100%', padding: '12px', opacity: (isLoading || !email) ? 0.7 : 1 }}
      >
        {isLoading ? 'Processing...' : priceInr === null ? 'Subscribe' : `Subscribe - ₹${priceInr.toLocaleString('en-IN')}`}
      </button>
    </div>
  );
}
