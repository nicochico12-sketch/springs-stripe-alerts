#!/usr/bin/env python3
"""
Stripe -> Slack enriched payment alerts for Springs Pickleball.

Posts enriched alerts (amount, item/tier, payer, organization, email, receipt) to
the #stripepayment Slack channel for each new SUCCEEDED Stripe payment.

Talks to Stripe and Slack directly (stdlib only — no CLI, no pip installs):
  - STRIPE_API_KEY: a RESTRICTED key, read-only on Charges, Checkout Sessions,
    and Invoices. Nothing else. It cannot move money.
  - SLACK_BOT_TOKEN: the payroll_helper bot. Needs chat:write + groups:history
    and membership in #stripepayment (private channel).

Robustness notes (learned the hard way):
  - FAIL-CLOSED dedup: if the channel can't be read, abort rather than risk duplicates.
  - Charges with no stable key are skipped (never post something we can't dedup).
  - Idempotent: the channel itself is the dedup state (each post embeds "Ref <pi>").
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CHANNEL = "C0B6FENKU2K"          # #stripepayment
LOOKBACK_HOURS = 72
CHARGE_SCAN = 25
HISTORY_SCAN = 60
DEBUG = os.environ.get("ALERTS_DEBUG", "1") == "1"
DRYRUN = os.environ.get("ALERTS_DRYRUN") == "1"

STRIPE_KEY = os.environ.get("STRIPE_API_KEY", "")
# Springs has more than one Stripe account. Each (label, key) pair is scanned;
# the label is shown on the alert so it's clear which account the money landed in.
# The PCOL account is the one Tenniscores league registrations pay into.
ACCOUNTS = [(label, key) for label, key in (
    (None, STRIPE_KEY),
    ("PCOL (Tenniscores)", os.environ.get("STRIPE_API_KEY_PCOL", "")),
) if key]
_active_key = STRIPE_KEY
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")


def diag(*a):
    if DEBUG:
        print("[diag]", *a, file=sys.stderr)


def _http(url, headers, data=None, attempts=3):
    """GET/POST JSON with retries on transient failures (5xx, 429, network)."""
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:400]
            if e.code in (429, 500, 502, 503, 504) and attempt < attempts:
                diag(f"HTTP {e.code} from {url.split('?')[0]}; retry {attempt}/{attempts}")
                time.sleep(5 * attempt)
                continue
            raise RuntimeError(f"HTTP {e.code} {url.split('?')[0]}: {body}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < attempts:
                diag(f"network error {e}; retry {attempt}/{attempts}")
                time.sleep(5 * attempt)
                continue
            raise


def stripe_get(path, **params):
    url = f"https://api.stripe.com/v1/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return _http(url, {"Authorization": f"Bearer {_active_key}"})


def use_account(key):
    """Point stripe_get at one of the ACCOUNTS keys."""
    global _active_key
    _active_key = key


def slack_call(method, payload):
    body = _http(f"https://slack.com/api/{method}",
                 {"Authorization": f"Bearer {SLACK_TOKEN}",
                  "Content-Type": "application/json; charset=utf-8"},
                 data=json.dumps(payload).encode())
    if not body.get("ok"):
        raise RuntimeError(f"slack {method} failed: {body.get('error')}")
    return body


def posted_keys():
    """Payment-intent / charge refs already announced. FAIL-CLOSED on read failure."""
    body = slack_call("conversations.history", {"channel": CHANNEL, "limit": HISTORY_SCAN})
    msgs = body.get("messages")
    if not isinstance(msgs, list) or len(msgs) == 0:
        raise RuntimeError("dedup read returned no messages — aborting to avoid duplicates")
    keys = set()
    for m in msgs:
        text = m.get("text", "") or ""
        for att in (m.get("attachments") or []):
            text += " " + (att.get("text") or att.get("fallback") or "")
        for tok in text.replace("\n", " ").split():
            t = tok.strip(" _*`<>|.,")
            if t.startswith(("pi_", "py_", "ch_")):
                keys.add(t)
    diag(f"dedup: read {len(msgs)} msgs, found {len(keys)} prior refs")
    return keys


def charge_key(charge):
    """Stable dedup key: prefer payment_intent; else the charge id."""
    return charge.get("payment_intent") or charge.get("id")


PLATFORM_NAMES = {"Pickleball OpCo LLC": "PickleballBrackets"}
MODULE_LABELS = {"Tourney": "Tournament registration"}


def enrich_platform(charge, info):
    """Payments routed to us by a Connect platform (PickleballBrackets).

    These have no payment intent, checkout session, invoice, or billing details —
    everything we know is on the charge itself: `description` ("Name - Event") and
    the platform's `metadata` (Name, TourneyTitle, ModuleFor).
    """
    md = charge.get("metadata") or {}
    desc = (charge.get("description") or "").strip()
    name, _, title = desc.partition(" - ")
    if not title:
        name, title = "", desc
    payer = md.get("Name") or name
    title = md.get("TourneyTitle") or title
    kind = MODULE_LABELS.get(md.get("ModuleFor"), md.get("ModuleFor") or "")
    if title:
        info["item"] = f"{kind} — {title}" if kind else title
    if payer:
        info["payer"] = payer
    app = (charge.get("source") or {}).get("application_name") or ""
    info["via"] = PLATFORM_NAMES.get(app, app) or "Partner platform"
    info["fee"] = charge.get("application_fee_amount") or 0
    return info


def invoice_for(charge):
    """Invoice id behind a charge. Newer Stripe API versions dropped `charge.invoice`,
    so fall back to looking the payment intent up in invoice_payments."""
    if charge.get("invoice"):
        return charge["invoice"]
    pi = charge.get("payment_intent")
    if not pi:
        return None
    try:
        rows = stripe_get("invoice_payments", limit=1,
                          **{"payment[type]": "payment_intent",
                             "payment[payment_intent]": pi}).get("data") or []
        return rows[0].get("invoice") if rows else None
    except Exception as e:
        diag(f"invoice lookup {pi}: {e}")
        return None


def enrich_invoice(inv, info):
    """Subscription / invoice charges: item, email, and payer name live on the INVOICE."""
    try:
        iv = stripe_get(f"invoices/{inv}")
        names = [ln.get("description")
                 for ln in ((iv.get("lines") or {}).get("data") or [])
                 if ln.get("description")]
        if names:
            info["item"] = ", ".join(names)
        if iv.get("customer_email"):
            info["email"] = iv["customer_email"]
        cname = iv.get("customer_name")
        if cname:
            if info["payer"] == "—":
                info["payer"] = cname
            elif cname != info["payer"]:
                info["org"] = cname
    except Exception as e:
        diag(f"enrich invoice {inv}: {e}")


def enrich_checkout(pi, info):
    """Checkout / payment-link payments: item from the session's line items.
    Returns False when the payment has no checkout session."""
    sessions = (stripe_get("checkout/sessions", payment_intent=pi, limit=1)
                .get("data") or [])
    if not sessions:
        return False
    s = sessions[0]
    cd = s.get("customer_details", {}) or {}
    if cd.get("individual_name"):
        info["payer"] = cd["individual_name"]
    if cd.get("business_name") and cd["business_name"] != info["payer"]:
        info["org"] = cd["business_name"]
    info["email"] = cd.get("email") or info["email"]
    items = (stripe_get(f"checkout/sessions/{s['id']}/line_items").get("data") or [])
    names = [it.get("description") for it in items if it.get("description")]
    if names:
        info["item"] = ", ".join(names)
    return True


def enrich_customer(charge, info):
    """Fill a blank payer/email from the Stripe customer record. Tenniscores (PCOL)
    puts the player there rather than on the payment. Needs Customers: Read on the
    key; without it this quietly does nothing."""
    cus = charge.get("customer")
    if not cus or (info["payer"] != "—" and info["email"] != "—"):
        return
    try:
        c = stripe_get(f"customers/{cus}")
        if info["payer"] == "—" and c.get("name"):
            info["payer"] = c["name"]
        if info["email"] == "—" and c.get("email"):
            info["email"] = c["email"]
    except Exception as e:
        diag(f"customer lookup {cus}: {e}")


def enrich(charge):
    bd = charge.get("billing_details", {}) or {}
    info = {"item": "—", "payer": bd.get("name") or "—", "org": None,
            "email": bd.get("email") or charge.get("receipt_email") or "—",
            "receipt": charge.get("receipt_url"), "via": None, "fee": 0,
            "account": charge.get("_account"),
            "method": (charge.get("payment_method_details", {}) or {}).get("type") or "—"}

    if info["method"] == "stripe_account":
        return enrich_platform(charge, info)

    pi = charge.get("payment_intent")
    if charge.get("invoice"):
        enrich_invoice(charge["invoice"], info)
    elif pi:
        try:
            if not enrich_checkout(pi, info):
                inv = invoice_for(charge)
                if inv:
                    enrich_invoice(inv, info)
                else:
                    diag(f"enrich {pi}: no checkout session or invoice")
        except Exception as e:
            diag(f"enrich warning {pi}: {e}")

    enrich_customer(charge, info)

    # Last resort: whatever description Stripe has beats a blank "Item: —".
    if info["item"] == "—" and (charge.get("description") or "").strip():
        info["item"] = charge["description"].strip()
    return info


def build_message(charge, info, key):
    amount = (charge.get("amount", 0) or 0) / 100
    cur = (charge.get("currency", "") or "").upper()
    created = charge.get("created", 0)
    method = info["via"] or {"link": "Stripe Link", "card": "Card"}.get(
        info["method"], str(info["method"]).replace("_", " ").title())
    frm = info["payer"] + (f"  ·  _{info['org']}_" if info["org"] else "")
    lines = [f":moneybag: *New payment received — ${amount:,.2f} {cur}*", "",
             f"*Item:* {info['item']}", f"*From:* {frm}"]
    if info["email"] != "—":
        lines.append(f"*Email:* {info['email']}")
    if info["fee"]:
        fee = info["fee"] / 100
        lines.append(f"*Net to us:* ${amount - fee:,.2f} after ${fee:,.2f} {method} fee")
    if info["account"]:
        lines.append(f"*Account:* {info['account']}")
    lines += [f"*Date:* <!date^{created}^{{date_long_pretty}} at {{time}}|payment received>",
              f"*Method:* {method}"]
    if info["receipt"]:
        lines.append(f"*Receipt:* <{info['receipt']}|View Stripe receipt>")
    lines += ["", f"_Ref {key}_"]
    return "\n".join(lines)


def main():
    missing = [n for n, v in (("STRIPE_API_KEY", STRIPE_KEY),
                              ("SLACK_BOT_TOKEN", SLACK_TOKEN)) if not v]
    if missing:
        sys.exit(f"missing env: {', '.join(missing)}")

    cutoff = time.time() - LOOKBACK_HOURS * 3600
    succeeded = []
    for label, key in ACCOUNTS:
        use_account(key)
        charges = stripe_get("charges", limit=CHARGE_SCAN).get("data") or []
        ok = [c for c in charges
              if c.get("status") == "succeeded" and c.get("paid")
              and c.get("created", 0) >= cutoff]
        for c in ok:
            c["_account"], c["_key"] = label, key
        succeeded += ok
        diag(f"[{label or 'main'}] pulled {len(charges)} charges; {len(ok)} succeeded in window")

    if DRYRUN:
        # Scope self-check: probe every endpoint the enrichers need, so a
        # mis-scoped restricted key surfaces here instead of as a degraded
        # post ("Item: —") when the next real payment lands.
        probes = [("slack_history", posted_keys)]
        for acct, key in ACCOUNTS:
            for path in ("checkout/sessions", "invoices", "invoice_payments"):
                probes.append((f"[{acct or 'main'}] {path}",
                               lambda key=key, path=path: (use_account(key), stripe_get(path, limit=1))))
        for label, probe in probes:
            try:
                probe()
                print(f"scope-check {label}: OK")
            except Exception as e:
                print(f"scope-check {label}: FAILED — {e}")
        for acct, key in ACCOUNTS:   # optional: only used to fill a blank payer/email
            use_account(key)
            try:
                stripe_get("customers", limit=1)
                print(f"scope-check [{acct or 'main'}] customers (optional): OK")
            except Exception:
                print(f"scope-check [{acct or 'main'}] customers (optional): not granted")
        for c in succeeded:
            use_account(c["_key"])
            info = enrich(c)
            diag(f"DRYRUN charge: key={charge_key(c)} amount=${(c.get('amount',0) or 0)/100:.2f} "
                 f"account={info['account']!r} payer={'yes' if info['payer'] != '—' else 'MISSING'} "
                 f"email={'yes' if info['email'] != '—' else 'MISSING'} item={info['item']!r}")
        print(f"DRYRUN: {len(succeeded)} succeeded charge(s); no posting")
        return

    keyed = [(c, charge_key(c)) for c in succeeded]
    usable = [(c, k) for c, k in keyed if k]
    if len(usable) != len(succeeded):
        diag(f"WARNING: {len(succeeded) - len(usable)} charge(s) had no stable key; skipped")

    posted = posted_keys()   # fail-closed
    new = [(c, k) for c, k in usable if k not in posted]
    print(f"succeeded={len(succeeded)} usable={len(usable)} "
          f"already_posted={len(usable) - len(new)} new={len(new)}")

    for charge, key in sorted(new, key=lambda ck: ck[0].get("created", 0)):
        use_account(charge["_key"])
        info = enrich(charge)
        slack_call("chat.postMessage", {"channel": CHANNEL,
                                        "text": build_message(charge, info, key),
                                        "unfurl_links": False, "unfurl_media": False})
        # Public repo = public logs: no payer names or emails here.
        print(f"posted ${(charge.get('amount', 0) or 0) / 100:.2f} {key} / {info['item']}")
    if not new:
        print("nothing new to post.")


if __name__ == "__main__":
    main()
