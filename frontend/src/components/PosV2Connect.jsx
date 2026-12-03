import { useEffect, useRef, useState } from "react";
import { LinkSimple, X, CheckCircle, Spinner } from "@phosphor-icons/react";
import { api, formatApiError, getServerConfig } from "@/lib/api";
import { useAuth } from "@/contexts/AuthContext";
import { toast } from "sonner";

export default function PosV2Connect({ merchant, onStateChange }) {
  const { user } = useAuth();
  const [available, setAvailable] = useState(false);
  const [open, setOpen] = useState(false);
  const [restaurantId, setRestaurantId] = useState("");
  const [token, setToken] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const closeButton = useRef(null);
  const managed = merchant.credential_owner === "pos_v2";
  const pending = managed && merchant.pos_link_status !== "connected";

  useEffect(() => {
    let mounted = true;
    getServerConfig().then(config => { if (mounted) setAvailable(Boolean(config.features?.pos_v2_bridge_available)); }).catch(() => {});
    return () => { mounted = false; };
  }, []);

  useEffect(() => {
    if (open) closeButton.current?.focus();
  }, [open]);

  useEffect(() => {
    setToken(""); setRestaurantId(""); setConfirmed(false); setError(""); setOpen(false);
  }, [merchant.id]);

  const close = () => {
    if (busy) return;
    setToken(""); setConfirmed(false); setError(""); setOpen(false);
  };

  const submit = async event => {
    event.preventDefault();
    if (busy) return;
    const id = Number(restaurantId);
    if (!Number.isSafeInteger(id) || id <= 0 || !token.trim() || !confirmed) {
      setError("Restaurant ID, authorized POS token and handover confirmation are required.");
      return;
    }
    setBusy(true); setError("");
    try {
      const { data } = await api.post(`/submerchants/${merchant.id}/connect-pos-v2`, {
        restaurant_id: id, pos_token: token.trim(), handover_confirmed: true
      });
      if (data.status !== true) throw new Error("Connection was not confirmed.");
      toast.success(data.action === "already_connected" ? "Already connected to POS V2" : "Connected to POS V2");
      setOpen(false); setConfirmed(false);
    } catch (failure) {
      setError(formatApiError(failure.response?.data?.detail || "Connection outcome was not confirmed. Check its status before retrying."));
    } finally {
      setToken(""); setBusy(false);
      await onStateChange();
    }
  };

  const trapFocus = event => {
    if (event.key === "Escape") { event.preventDefault(); close(); }
    if (event.key !== "Tab") return;
    const fields = Array.from(event.currentTarget.querySelectorAll("button:not(:disabled),input:not(:disabled)"));
    const first = fields[0]; const last = fields[fields.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
    if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
  };

  if (user?.role !== "owner") return null;
  const disabled = !available || merchant.status !== "active" || !merchant.scopes?.includes("read_write");

  return (
    <section className="border-y border-slate-200 py-4" aria-label="POS V2 connection">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 text-sm">
          <div className="flex items-center gap-2 font-semibold text-slate-800">
            {managed && <CheckCircle size={16} className={pending ? "text-amber-600" : "text-emerald-600"} />}
            {pending ? "POS confirmation pending" : managed ? "Managed by POS V2" : "POS V2 connection"}
          </div>
          {merchant.pos_restaurant_ids?.length > 0 && <div className="mt-1 break-words text-xs text-slate-500">Restaurants: {merchant.pos_restaurant_ids.join(", ")}</div>}
          {managed && !pending && merchant.pos_payment_enabled === false && <div className="mt-1 text-xs text-amber-700">Payments awaiting rollout</div>}
        </div>
        <button type="button" onClick={() => { setError(""); setToken(""); setOpen(true); }} disabled={disabled}
          title={!available ? "POS bridge is not configured" : "Connect an authorized restaurant to this merchant account"}
          className="btn-primary inline-flex min-h-9 shrink-0 items-center gap-2 rounded-md px-3 py-2 text-xs font-medium disabled:opacity-50"
          data-testid="connect-pos-v2-button"><LinkSimple size={14} /> Connect POS V2</button>
      </div>
      {open && (
        <div className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-black/40 px-4 py-6" onClick={event => { if (event.target === event.currentTarget) close(); }}>
          <form onSubmit={submit} onKeyDown={trapFocus} role="dialog" aria-modal="true" aria-labelledby="pos-v2-title"
            className="w-full max-w-md rounded-lg bg-white shadow-xl" data-testid="connect-pos-v2-dialog">
            <div className="flex items-center justify-between gap-3 border-b border-slate-200 px-5 py-4">
              <h2 id="pos-v2-title" className="text-lg font-semibold">Connect POS V2</h2>
              <button ref={closeButton} type="button" disabled={busy} onClick={close} aria-label="Close connection dialog" title="Close"
                className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md hover:bg-slate-100"><X size={18} /></button>
            </div>
            <div className="space-y-4 px-5 py-4">
              <div className="break-all text-xs text-slate-500">{merchant.business_name} / {merchant.razorpay_account_id}</div>
              <div>
                <label htmlFor="pos-v2-restaurant-id" className="mb-1 block text-xs font-medium">Restaurant ID</label>
                <input id="pos-v2-restaurant-id" type="number" inputMode="numeric" min="1" step="1" required disabled={busy}
                  value={restaurantId} onChange={event => setRestaurantId(event.target.value)} data-testid="pos-v2-restaurant-id"
                  className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm" />
              </div>
              <div>
                <label htmlFor="pos-v2-employee-token" className="mb-1 block text-xs font-medium">POS employee token</label>
                <input id="pos-v2-employee-token" type="password" autoComplete="off" spellCheck={false} required disabled={busy}
                  value={token} onChange={event => setToken(event.target.value)} data-testid="pos-v2-employee-token"
                  className="w-full rounded-md border border-slate-300 px-3 py-2 text-sm" />
              </div>
              <label className="flex items-start gap-2 text-xs leading-5 text-slate-700">
                <input type="checkbox" required disabled={busy} checked={confirmed} onChange={event => setConfirmed(event.target.checked)}
                  data-testid="pos-v2-handover-confirmed" className="mt-1 shrink-0" />
                <span>POS V2 will manage token refresh and disconnect for this merchant account, including its shared branches.</span>
              </label>
              {error && <div role="alert" className="break-words text-sm text-red-700" data-testid="pos-v2-error">{error}</div>}
            </div>
            <div className="flex flex-wrap justify-end gap-2 border-t border-slate-200 px-5 py-3">
              <button type="button" disabled={busy} onClick={close} className="rounded-md border border-slate-300 px-3 py-2 text-sm">Cancel</button>
              <button type="submit" disabled={busy || !confirmed || !restaurantId || !token.trim()} className="btn-primary inline-flex min-h-10 items-center gap-2 rounded-md px-3 py-2 text-sm disabled:opacity-50" data-testid="pos-v2-submit">
                {busy ? <Spinner size={15} className="animate-spin" /> : <LinkSimple size={15} />}{busy ? "Connecting..." : "Connect"}
              </button>
            </div>
          </form>
        </div>
      )}
    </section>
  );
}
