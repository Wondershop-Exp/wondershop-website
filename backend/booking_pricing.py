"""
Grand Total for the admin booking page.

2026-09-24, per Shruti (rewrite from scratch): "the earlier logic ... was
good where it was the total of all activities selected minus the discount.
that's how it should be irrespective of the source of lead creation ...
look at the code from scratch and fix this."

WHY THIS WAS REWRITTEN — the previous design (2026-09-21 → 2026-09-23)
priced every admin change as a DIFFERENCE from `leads.builder_snapshot`
(what was booked at checkout), so Grand Total = client_budget + (sum of
deltas). That only works when builder_snapshot faithfully records exactly
what was priced in at checkout — true for website (BAB) orders, but
sales-originated bookings never reliably populate it the same way:
  - Missing entirely -> every admin override looked like a brand new
    addition on top of the checkout total (double-counting, 2026-09-24
    "why is the total so different" — Rs.1,03,500 instead of Rs.86,000).
  - Backfilled from a booking's CURRENT overrides (an attempted one-off
    fix) -> anything added on the admin page after conversion got
    silently treated as if it had already been priced in at checkout, so
    it dropped OUT of the total instead (under-counting, "activities
    should be 67500 ... it's not adding up").
Both failures trace back to the same root cause: using a DIFF against a
snapshot that may not describe the truth. The fix is to stop diffing
against anything and price the booking fresh, every time, from whatever
is actually selected right now.

NEW DESIGN — no more snapshot, no more deltas:

  Total MRP   = sum of the catalogue price of every CURRENTLY selected
                service / add-on / activity / gift (the admin override if
                there is one, otherwise whatever the customer originally
                submitted) — using the exact same catalogue prices the
                public site and this admin page's own dropdowns show.
  Discount    = Total MRP x Discount % (Discount % is just another
                overridable field on the page, unchanged — a website
                order's % comes from the site's own discount slabs at
                checkout, a sales order's % is whatever was negotiated
                and typed in; the formula applying it is identical for
                both, which is the whole point — "that's how it should be
                irrespective of the source of lead creation").
  Grand Total = (Total MRP − Discount) + non-discounted extra fees
                (Gift Packaging / Thank-you Note / Cash Collection Fee —
                these are charged on top at checkout too, never
                discounted, so they stay outside the discountable MRP).

There is nothing left to fall out of sync: change a service on the admin
page and its new catalogue price is simply summed in on the next load, no
matter what (if anything) `builder_snapshot` says.

A field with no catalogue price match at all (legacy free text, a custom
name that doesn't match today's catalogue) is listed in "unpriced" so the
admin page can flag it instead of silently mispricing it, rather than
being guessed at.

`compute_adjustments()` below (the OLD delta-vs-snapshot calculation) is
kept, UNCHANGED, purely to annotate the invoice PDF with "what changed
since checkout" line items — a cosmetic, secondary use that was never the
source of the Grand Total bug (see send_booking_invoice() in admin.py).
It is no longer used to derive Grand Total itself.

Pure functions, no database access, so they can be unit-tested directly.
"""
from typing import Optional

import json
import re
import catalogue_data as cat

# Mirrors builder.html (PACKAGING_UNIT_PRICE / TAG_NOTE_* / add-on prices) —
# keep in sync by hand, same convention as catalogue_data.py.
PACKAGING_UNIT_PRICE = {"paper-bag": 35, "wrap": 30, "both": 60}
TAG_NOTE_UNIT_PRICE = 10
TAG_NOTE_MIN_QTY = 15
DJ_LIGHTS_PRICE = 1500
DJ_SMOKE_PRICE = 2000
# Decor add-ons (2026-10-24, per Shruti) — Rs 1,500 each, offered on the
# tiers that don't include them (builder.html DECOR_ADDONS). (field key,
# name, price). Website orders carry them in builder_snapshot["decor_addons"].
DECOR_ADDONS = [
    ("addon_decor_cake_table", "Cake Table", 1500),
    ("addon_decor_age_light", "Age Light", 1500),
    ("addon_decor_cutouts", "Cutouts", 1500),
    ("addon_decor_welcome", "Welcome Arch + Welcome Board", 3000),   # 2026-11-01 — Science Luxury decor
    ("addon_decor_welcome_board", "Welcome Board", 1000),   # 2026-11-13 — Classic / Premium
    ("addon_decor_welcome_arch", "Welcome Arch", 1750),     # 2026-11-13 — Classic / Premium / Luxury
    # Harry Potter decor add-ons (2026-12-12, per Shruti)
    ("addon_decor_hp_platform", "Platform 9¾ Entrance", 2500),
    ("addon_decor_hp_table", "Harry Potter Table Setup", 5000),   # ₹5,000 up to 16 kids + ₹999 per 4 more
]
DECOR_ADDON_LABEL = "{} (decor add-on)"


def custom_decor_items(cur: dict, removed: set) -> list:
    """Custom decor items typed on the sales panel / booking (2026-11-13, per
    Shruti — e.g. an extra sunboard or buntings): JSON [{"name","price"}] in
    addon_decor_custom. Returns [(name, price)]."""
    try:
        lst = json.loads(_resolved(cur, "addon_decor_custom", removed) or "[]")
    except (TypeError, ValueError):
        lst = []
    out = []
    for c in lst if isinstance(lst, list) else []:
        if isinstance(c, dict) and str(c.get("name") or "").strip():
            out.append((str(c["name"]).strip(), money(c.get("price")) or 0.0))
    return out
# 2026-09-22, per Shruti — Piñata Bags admin dropdown (Add-ons section):
# flat per-bag rate, deliberately no MOQ/tiering ("don't add an MOQ, just
# give per bag pricing"). Not yet priced into Total MRP below — the admin
# field for it is a free-text "Assign..." box with no quantity captured
# anywhere, same as before this rewrite.
PINATA_BAG_PRICE = 15
# Mirrors leads.py's _COLLECTION_FEE (Rs.100 flat surcharge for "Cash
# Collection at Venue") — kept in sync by hand.
COLLECTION_FEE = 100
# 2026-09-24, per Shruti test booking ("so is the invite for Rs. 500") —
# E-Invite pricing is genuinely DB-driven site-side (einvite_master has no
# static price; the real charge comes from a per-order pricing_matrix
# lookup cart.py does live), so there's no catalogue table this pure
# function can look up by design name. This mirrors platform_config's own
# 'einvite_charge' seed value (see migrations/001_initial_schema.sql) — a
# flat charge whenever a design is picked. Good enough to price a normal
# E-Invite selection correctly; a future pass could look the real price up
# from einvite_master/pricing_matrix if Shruti needs per-design accuracy.
EINVITE_FLAT_CHARGE = 500


def einvite_price(name: Optional[str]) -> float:
    """Static designs ₹500; any Video + Reminder invite (sales panel tier,
    or a homepage package's "<Theme> Video + Reminder") ₹2,000."""
    if name and name.strip().lower().startswith("custom"):
        return float(cat.EINVITE_CUSTOM_PRICE)   # website's Custom Design tier
    if name and "video" in name.lower():
        return float(cat.EINVITE_TIER_PRICES["Video Invite"])
    return float(cat.EINVITE_TIER_PRICES.get(name or "", EINVITE_FLAT_CHARGE))

# Admin dropdown label  <->  builder key for Gift Packaging.
PACKAGING_LABEL_TO_KEY = {
    "Paper Gift Bag": "paper-bag",
    "Gift Wrap": "wrap",
    "Gift Wrap + Paper Bag": "both",
    "No packaging": None,
}
PACKAGING_KEY_TO_LABEL = {v: k for k, v in PACKAGING_LABEL_TO_KEY.items() if v}

_STD_DECOR_NAMES = {
    "Classic": "Classic Balloon Arch", "Premium": "Premium Decor",
    "Luxury": "Luxury Decor", "Signature": "Signature Decor",
}


def _decor_prices() -> dict:
    out = {}
    for theme in cat.THEMES:
        overrides = theme.get("tierOverrides") or {}
        for tier in theme["tierPhotos"].keys():
            # A theme+tier can override the shared DECOR_TIER_META price
            # (e.g. Frozen's Classic at ₹9000, Paw Patrol's Classic at
            # ₹4500) — added 2026-09-26, mirrors builder.html's THEME_TIERS
            # price = ov.price ?? tier default logic. Without this, any
            # overridden theme+tier priced here at the plain tier default
            # would silently disagree with what the customer actually paid.
            tier_override = overrides.get(tier) or {}
            price = tier_override.get("price", cat.DECOR_TIER_META[tier]["price"])
            out[f'{theme["n"]} - {tier}'] = price
    for tier, name in _STD_DECOR_NAMES.items():
        out[name] = cat.DECOR_TIER_META[tier]["price"]
    return out


DECOR_PRICES = _decor_prices()
ACTIVITY_PRICES = {n: (p, flat) for _id, n, p, flat in cat.ACTIVITIES}
GIFT_PRICES = {n: p for _id, n, _img, p in cat.GIFTS}


# ─── small helpers ─────────────────────────────────────────────────────────

def money(v) -> Optional[float]:
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(",", "").replace("₹", "").replace("Rs.", "").strip())
    except ValueError:
        return None


def parse_csv(s: Optional[str], with_qty: bool = False) -> list:
    """'A, B x2' -> [(name, qty)] — the same format the admin multi-picker saves."""
    import re
    out = []
    for seg in (s or "").split(","):
        seg = seg.strip()
        if not seg:
            continue
        qty = 1
        if with_qty:
            m = re.match(r"^(.*)\s+x(\d+)$", seg, flags=re.I)
            if m:
                seg, qty = m.group(1).strip(), int(m.group(2)) or 1
        out.append((seg, qty))
    return out


def freebie_activity_names(snap: dict) -> list:
    """Activities the customer got FREE at checkout (the Tattoo Station unlocked
    by the discount slabs is saved in the snapshot with id a15 and price 0)."""
    names = []
    for a in (snap or {}).get("activities") or []:
        if a.get("id") == "a15" and (money(a.get("p")) or 0) == 0 and a.get("n"):
            names.append(a["n"])
    return names


def _swap_delta(paid, orig_cat, cur_cat):
    """Price change for swapping one tiered service for another. Normally
    (customer paid the catalogue price) that is new − old. If the customer got
    a special price at checkout (included in a package, discounted…), only
    count an increase so the swap never refunds money that was never charged."""
    paid = paid or 0.0
    if orig_cat is not None and abs(paid - orig_cat) < 0.5:
        return cur_cat - orig_cat
    return max(0.0, cur_cat - (orig_cat if orig_cat is not None else paid))


# ─── OLD delta-vs-checkout calculation — kept only for the invoice's ──────
# "what changed since checkout" annotations (send_booking_invoice() in
# admin.py). No longer used to derive Grand Total — see module docstring.

def compute_adjustments(lead: dict, snap: dict, cur: dict, removed: set) -> dict:
    """cur: field_key -> current value string (override, else the original);
    removed: field keys the admin marked removed.

    Returns {"sub": [(label, amount)...], "extra": [(label, amount)...],
             "unpriced": [label...]} — sub = changes to the pre-discount
    subtotal, extra = changes to the un-discounted fees (packaging / note)."""
    snap = snap or {}
    sub, extra, unpriced = [], [], []
    kids = int(lead.get("kids_count") or snap.get("kids_count") or 0)

    def add(bucket, label, amount):
        if amount and abs(amount) > 0.001:
            bucket.append((label, round(float(amount), 2)))

    # ── tiered single-choice services ─────────────────────────────────────
    def tiered(key, label, snap_key, orig_name_field, cat_price):
        s = snap.get(snap_key) or None
        orig_name = (s or {}).get(orig_name_field) if s else None
        paid = money((s or {}).get("p")) if s else 0.0
        now = None if key in removed else (cur.get(key) or orig_name)
        if key in removed and orig_name:
            add(sub, f"{label} removed ({orig_name})", -(paid or 0.0))
            return
        if not now or now == orig_name:
            return
        new_p = cat_price(now)
        if new_p is None:
            unpriced.append(f"{label}: {now}")
            return
        if not orig_name:
            add(sub, f"{label} added ({now})", new_p)
        else:
            add(sub, f"{label}: {orig_name} → {now}",
                _swap_delta(paid, cat_price(orig_name), new_p))

    tiered("svc_decor", "Decor", "decor", "n", lambda n: DECOR_PRICES.get(n))
    tiered("svc_host", "Host", "host", "tier", lambda n: cat.HOST_TIER_PRICES.get(n))
    tiered("svc_dj", "Music", "dj", "tier", lambda n: cat.DJ_TIER_PRICES.get(n))
    tiered("svc_photo", "Photography", "photo", "tier", lambda n: cat.PHOTO_TIER_PRICES.get(n))
    tiered("svc_pinata", "Piñata", "pinata", "n", lambda n: cat.PINATA_TIER_PRICES.get(n))

    # ── music add-ons ─────────────────────────────────────────────────────
    addons = snap.get("dj_addons") or {}
    for key, label, was_on, price in (
        ("addon_dj_lights", "Music lights", bool(addons.get("lights")), DJ_LIGHTS_PRICE),
        ("addon_dj_smoke", "Smoke machine", bool(addons.get("smoke")), DJ_SMOKE_PRICE),
    ):
        val = "No" if key in removed else cur.get(key)   # a removed add-on row = switched off
        if val not in ("Yes", "No"):
            continue
        now_on = val == "Yes"
        if now_on and not was_on:
            add(sub, f"{label} added", price)
        elif was_on and not now_on:
            add(sub, f"{label} removed", -price)

    # ── decor add-ons (2026-10-24) ──────────────────────────────────────────
    was_decor = {str(x.get("n")) for x in (snap.get("decor_addons") or []) if isinstance(x, dict)}
    for key, name, price in DECOR_ADDONS:
        val = "No" if key in removed else cur.get(key)
        if val not in ("Yes", "No"):
            continue
        now_on, was_on = val == "Yes", name in was_decor
        if now_on and not was_on:
            add(sub, f"{DECOR_ADDON_LABEL.format(name)} added", price)
        elif was_on and not now_on:
            add(sub, f"{DECOR_ADDON_LABEL.format(name)} removed", -price)
    for name, price in custom_decor_items(cur, removed):
        add(sub, f"{DECOR_ADDON_LABEL.format(name)} added", price)

    # ── activities ────────────────────────────────────────────────────────
    orig_acts = {a["n"]: (money(a.get("p")) or 0.0) for a in (snap.get("activities") or []) if a.get("n")}
    cur_names = [] if "svc_activities" in removed else [n for n, _q in parse_csv(cur.get("svc_activities"))]
    if cur.get("svc_activities") or "svc_activities" in removed:
        for name in cur_names:
            if name not in orig_acts:
                p_flat = ACTIVITY_PRICES.get(name)
                if p_flat is None or not p_flat[0]:  # 0 = price on request
                    unpriced.append(f"Activity: {name}")
                    continue
                p, flat = p_flat
                add(sub, f"Activity added: {name}", cat.banded_activity_price(name, kids) or (p if flat else p * kids))
        for name, paid in orig_acts.items():
            if name not in cur_names:
                add(sub, f"Activity removed: {name}", -paid)

    # ── gifts (+ the fees that follow their quantity) ─────────────────────
    orig_gifts = {g["n"]: (money(g.get("unit")) or 0.0, int(g.get("qty") or 0)) for g in (snap.get("gifts") or []) if g.get("n")}
    orig_qty = sum(q for _u, q in orig_gifts.values())
    if "svc_gifts" in removed:
        cur_gifts = []
    else:
        cur_gifts = parse_csv(cur.get("svc_gifts"), with_qty=True) if cur.get("svc_gifts") else [(n, q) for n, (_u, q) in orig_gifts.items()]
    cur_qty = sum(q for _n, q in cur_gifts)
    gifts_changed = False
    seen = set()
    for name, qty in cur_gifts:
        seen.add(name)
        if name in orig_gifts:
            unit, oq = orig_gifts[name]
            if qty != oq:
                gifts_changed = True
                add(sub, f"Gift {name}: {oq} → {qty}", unit * (qty - oq))
        else:
            unit = GIFT_PRICES.get(name)
            gifts_changed = True
            if unit is None:
                unpriced.append(f"Gift: {name}")
            else:
                add(sub, f"Gift added: {name} × {qty}", unit * qty)
    for name, (unit, oq) in orig_gifts.items():
        if name not in seen:
            gifts_changed = True
            add(sub, f"Gift removed: {name} × {oq}", -unit * oq)

    # packaging fee = per-gift rate × total gift quantity
    orig_pack_key = snap.get("gift_packaging") or None
    orig_pack_cost = money(snap.get("gift_packaging_cost")) or 0.0
    val = "No packaging" if "addon_gift_packaging" in removed else cur.get("addon_gift_packaging")
    pack_key = PACKAGING_LABEL_TO_KEY.get(val, orig_pack_key) if val else orig_pack_key
    if pack_key != orig_pack_key or (gifts_changed and pack_key):
        new_cost = PACKAGING_UNIT_PRICE.get(pack_key, 0) * cur_qty if pack_key else 0.0
        label = "Packaging: " + (cat.PACKAGING_LABELS.get(pack_key) or "none")
        add(extra, label, new_cost - orig_pack_cost)

    # thank-you note fee: 10 per gift, minimum 15 gifts billed
    orig_note_fee = money(snap.get("gift_thank_you_fee")) or 0.0
    orig_note_on = bool(snap.get("gift_thank_you_note"))
    val = "No" if "addon_gift_note" in removed else cur.get("addon_gift_note")
    note_on = (val == "Yes") if val in ("Yes", "No") else orig_note_on
    if note_on != orig_note_on or (gifts_changed and note_on):
        new_fee = max(TAG_NOTE_MIN_QTY, cur_qty) * TAG_NOTE_UNIT_PRICE if (note_on and cur_qty > 0) else 0.0
        add(extra, "Thank-you note" + (" fee" if note_on else " removed"), new_fee - orig_note_fee)

    return {"sub": sub, "extra": extra, "unpriced": unpriced}


# ─── NEW: from-scratch calculation (drives Grand Total everywhere) ───────

# ─── Line-wise sales quote (2026-10-12, per Shruti) ───────────────────────
# "the line break quote feature in sales quote is really nice ... replicate
# the same in bookings." Each Total MRP line gets a stable key; the booking's
# per-line quotes live in the bill_line_quotes override as JSON {key: ₹}.
# The total discount still decides the Grand Total — saving the line quotes
# (admin.py save_line_quotes) sets that discount to the line-wise gap.
_LINE_PREFIX_KEYS = {"decor": "decor", "host": "host", "music": "music", "photography": "photography",
                     "piñata": "pinata", "pinata": "pinata", "e-invite": "einvite", "cake": "cake"}


def line_key(label: str) -> str:
    """Stable key for a Total MRP line, e.g. "Activity: Slime Making (30 kids
    × ₹400)" -> "activity:slime making", "Decor: Premium Decor" -> "decor"."""
    lab = re.sub(r"\s*\(.*$", "", str(label or "")).strip().lower()
    if lab.startswith("activity:"):
        return "activity:" + lab[len("activity:"):].strip()
    if lab.startswith("custom activity:"):
        return "activity:" + lab[len("custom activity:"):].strip()
    if lab == "e-invite: save the date":
        return "save_the_date"
    if ":" in lab:
        pre = lab.split(":", 1)[0].strip()
        if pre in _LINE_PREFIX_KEYS:
            return _LINE_PREFIX_KEYS[pre]
    return lab


# Which booking field a Total MRP line belongs to, so its sales-quote box
# shows on that field's row (2026-10-25, per Shruti).
def field_for_label(label: str) -> Optional[str]:
    l = str(label or "")
    low = l.lower()
    if "(decor add-on)" in low or low.startswith("decor:"):
        return "svc_decor"
    for pre, fk in (("host:", "svc_host"), ("music lights", "addon_dj_lights"), ("smoke machine", "addon_dj_smoke"),
                    ("music:", "svc_dj"), ("photography:", "svc_photo"), ("piñata bags", "addon_pinata_bags"), ("piñata", "svc_pinata"), ("pinata", "svc_pinata"),
                    ("tables & chairs on rent", "addon_rent_price"), ("physical invites", "addon_phys_inv_price"),
                    ("e-invite", "svc_einvite"), ("cake:", "svc_cake"), ("activity:", "svc_activities"),
                    ("custom activity:", "svc_activities"), ("gift:", "svc_gifts"), ("packaging", "addon_gift_packaging"),
                    ("thank-you note", "addon_gift_note"), ("t-shirt printing setup", "addon_tshirt_setup"), ("add-on:", "addon_custom")):
        if low.startswith(pre):
            return fk
    return None


def line_quotes(cur: dict, removed: set) -> dict:
    raw = _resolved(cur, "bill_line_quotes", removed)
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    out = {}
    for k, v in (d.items() if isinstance(d, dict) else []):
        if str(k) == "packaging":   # packaging = no. of gifts × price per gift, no separate quote (2027-01-02)
            continue
        try:
            out[str(k)] = round(float(v), 2)
        except (TypeError, ValueError):
            pass
    return out


def _resolved(cur: dict, key: str, removed: set) -> Optional[str]:
    """The value actually in effect for this field right now — None if the
    admin removed it or nothing is selected."""
    if key in removed:
        return None
    v = cur.get(key)
    return v if v not in (None, "") else None


# ─── TO BE CONFIRMED (2026-10-03, per Shruti) ─────────────────────────────
# Items with no fixed price/design that ops must confirm after the order:
# price-on-request activities (catalogue price 0 — inflatables, play area,
# food stalls...), a Custom Design piñata and a Custom Design e-invite.
POR_ACTIVITY_NAMES = {n for _id, n, p, _f in cat.ACTIVITIES if not p}


def tbc_state(lead: Optional[dict]) -> dict:
    """leads.tbc_items (migration 040) as a dict — {} when unset/missing."""
    raw = (lead or {}).get("tbc_items")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    return raw if isinstance(raw, dict) else {}


def _is_custom(v: Optional[str]) -> bool:
    return bool(v) and v.strip().lower().startswith("custom")


def to_be_confirmed(cur: dict, removed: set, snap: Optional[dict] = None, lead: Optional[dict] = None) -> list:
    """Every item on this booking that still needs ops confirmation, merged
    with whatever ops has saved against it (status/price/note)."""
    state = tbc_state(lead)
    out = []
    for name, _q in parse_csv(_resolved(cur, "svc_activities", removed)):
        if name in POR_ACTIVITY_NAMES:
            out.append({"key": f"act:{name}", "kind": "activity", "name": name,
                        "label": f"Activity: {name}",
                        "why": "Price on request — confirm price & availability with the vendor",
                        "price_editable": True})
    pin = _resolved(cur, "svc_pinata", removed)
    if _is_custom(pin):
        out.append({"key": "pinata", "kind": "pinata", "name": pin, "label": f"Piñata: {pin}",
                    "why": "Custom design — confirm the design, price & production",
                    "price_editable": True})
    ei = _resolved(cur, "svc_einvite", removed)
    if _is_custom(ei):
        theme = ((snap or {}).get("einvite") or {}).get("custom_theme")
        out.append({"key": "einvite", "kind": "einvite", "name": ei, "label": f"E-Invite: {ei}",
                    "why": "Custom design — confirm the design brief with the customer"
                           + (f" (theme: {theme})" if theme else ""),
                    "price_editable": True})
    # Custom activities typed on the sales panel (2026-10-07, per Shruti —
    # "if the price is given - add that to the quote as well to the booking.
    # Shruti can review it later"): not in the catalogue, so they live only
    # here, written on Convert to Booking (admin.py) as "custom:<name>".
    for key, st in state.items():
        if key.startswith("custom:") and isinstance(st, dict) and st.get("custom") and not st.get("removed"):
            name = st.get("name") or key[len("custom:"):]
            out.append({"key": key, "kind": "custom", "name": name,
                        "label": (f"Activity: {name} ({int((lead or {}).get('kids_count') or 0)} kids × ₹{float(st.get('unit')):g}) (custom)"
                                  if st.get("per_child") and st.get("unit") not in (None, "") and int((lead or {}).get("kids_count") or 0) else f"Activity: {name} (custom)"),
                        "per_child": bool(st.get("per_child")), "unit": st.get("unit"),
                        "why": "Custom activity added by sales — review the price & availability",
                        "price_editable": True})
    for it in out:
        st = state.get(it["key"]) or {}
        it["status"] = "confirmed" if st.get("status") == "confirmed" else "pending"
        it["price"] = st.get("price")
        it["note"] = st.get("note")
        it["updated_by"] = st.get("by")
        it["updated_at"] = st.get("at")
        it["photo"] = st.get("photo")   # custom activity's reference photo token (2026-10-08)
    return out


def _price_activities(names_csv: Optional[str], kids: int, kids_by: Optional[dict] = None):
    """Every currently-selected activity, priced off the same catalogue the
    admin's own picker shows (ACTIVITY_PRICES: price + whether it's flat or
    per-child) — exactly what Shruti described: "1500 x 45" for a per-child
    activity, no snapshot involved at all."""
    items, unpriced = [], []
    for name, _qty in parse_csv(names_csv):
        p_flat = ACTIVITY_PRICES.get(name)
        if p_flat is None or not p_flat[0]:  # 0 = price on request
            unpriced.append(f"Activity: {name}")
            continue
        p, flat = p_flat
        # Per-activity kids count set on the booking (2026-10-12), else # Kids.
        n = int((kids_by or {}).get("kids:" + line_key("Activity: " + name)) or kids or 0)
        amount = p if flat else p * max(n, 1)
        detail = "" if flat else f" ({n} kids × ₹{p:g})"
        band = cat.banded_activity_price(name, n)   # Sports Engagement by headcount (2026-10-17)
        if band:
            amount, detail = band, f" ({n} kids)"
        items.append((f"Activity: {name}{detail}", amount))
    return items, unpriced


def _price_gifts(gifts_csv: Optional[str], snap: dict):
    """Prefers the unit price actually billed at checkout (from the
    snapshot, when that exact gift is still selected) so an untouched
    gift's price never drifts if the catalogue price changes later;
    anything else (a gift added here, or no snapshot at all) falls back to
    today's catalogue price."""
    orig_units = {g["n"]: money(g.get("unit")) for g in (snap.get("gifts") or []) if g.get("n")}
    items, unpriced = [], []
    total_qty = 0
    for name, qty in parse_csv(gifts_csv, with_qty=True):
        total_qty += qty
        unit = orig_units.get(name)
        if unit is None:
            unit = GIFT_PRICES.get(name)
        if unit is None:
            unpriced.append(f"Gift: {name}")
            continue
        items.append((f"Gift: {name} × {qty}", unit * qty))
    return items, unpriced, total_qty


_GIFT_LABEL = re.compile(r"^Gift: (.+) × (\d+)$")


def _gift_lines(sep_gift_items, lq: dict) -> list:
    """Separately-billed Return Gift lines with a discounted price per piece
    (2026-10-21, per Shruti: MRP + a discounted price box for every gift).
    The per-piece price lives in bill_line_quotes as "giftunit:<name>"."""
    out = []
    for label, amt in sep_gift_items:
        m = _GIFT_LABEL.match(label)
        if m:
            name, qty = m.group(1), int(m.group(2))
            unit = round(amt / qty, 2) if qty else amt
            q_unit = lq.get("giftunit:" + name.lower(), unit)
            out.append({"label": label, "amount": amt, "name": name, "qty": qty, "unit": unit,
                        "quote_unit": q_unit, "quote": round(q_unit * qty, 2)})
        else:
            # Packaging / thank-you note on the Return Gifts bill: a sales
            # quote of its own, shown on that field's row (2026-10-25).
            k = line_key(label)
            out.append({"label": label, "amount": amt, "key": k, "field": field_for_label(label),
                        "quote": lq.get(k, amt)})
    return out


def gifts_billed_separately(lead: dict, snap: Optional[dict]) -> bool:
    """2026-10-02, per Shruti — Return Gifts are billed separately from the
    event (stock check first, then a separate payment link). True for every
    website booking made under that flow (the checkout flags it in the
    snapshot) and for any booking whose Return Gift order the team is
    tracking (leads.gift_order_status set, e.g. sales-module bookings).
    Older bookings keep gifts inside Grand Total exactly as they were billed."""
    return bool((snap or {}).get("gifts_billed_separately")) or bool(lead.get("gift_order_status"))


def compute_billing(lead: dict, snap: dict, cur: dict, removed: set,
                     discount_pct: Optional[float], discount_type: Optional[str] = None,
                     discount_value: Optional[float] = None) -> Optional[dict]:
    """The whole Billing & Rewards picture, computed fresh from whatever is
    currently selected — no diffing against anything. Returns None only
    when this lead has never reached checkout (no client_budget at all —
    same gate the old code used, kept so plain not-yet-booked leads don't
    show a Grand Total out of nowhere).

    Returns {"total_mrp", "discount_pct", "discount_amt", "extra_total",
    "grand_total", "items": [{"label","amount"}...] (the services that make
    up Total MRP), "extra_items": [...] (non-discounted fees), "unpriced":
    [...], plus "subtotal"/"checkout_total" — legacy-named aliases kept so
    send_booking_invoice() doesn't need its own copy of these numbers}."""
    if money(lead.get("client_budget")) is None:
        return None

    snap = snap or {}
    kids = int(lead.get("kids_count") or snap.get("kids_count") or 0)
    items: list = []
    unpriced: list = []

    def add(label, amount):
        if amount:
            items.append((label, round(float(amount), 2)))

    # ── tiered single-choice services ─────────────────────────────────────
    def tiered(key, label, cat_price):
        val = _resolved(cur, key, removed)
        if not val:
            return
        p = cat_price(val)
        if p is None:
            unpriced.append(f"{label}: {val}")
        else:
            add(f"{label}: {val}", p)

    # A design not in the catalogue (e.g. a website "reference" design,
    # 2026-10-06) is priced at what the customer saw at checkout.
    _snap_decor = snap.get("decor") or {}
    tiered("svc_decor", "Decor", lambda n: DECOR_PRICES.get(n) if DECOR_PRICES.get(n) is not None
           else (money(_snap_decor.get("p")) if _snap_decor.get("n") == n else None))
    # A host quoted above every tier is stored as "Custom (₹18,000)" (see
    # catalogue_data.custom_host_label) — its MRP is that quoted figure.
    def _host_price(n):
        p = cat.HOST_TIER_PRICES.get(n)
        if p is None:
            m = re.search(r"₹\s*([\d,]+(?:\.\d+)?)", n or "")
            if m:
                p = float(m.group(1).replace(",", ""))
        return p
    # 2026-10-05, per Shruti — a spy activity (Spy Treasure Hunt / the Spy
    # package's mission stations) includes a Signature host at no extra cost:
    # with one on the booking, Signature (or no host picked yet) shows as an
    # included ₹0 line; any other tier is charged as usual.
    spy_by = cat.spy_host_included_by(_resolved(cur, "svc_activities", removed))
    host_val = _resolved(cur, "svc_host", removed)
    if spy_by and "svc_host" not in removed and host_val in (None, "", cat.SPY_INCLUDED_HOST_TIER):
        items.append((f"Host: {cat.SPY_INCLUDED_HOST_TIER} (included with {spy_by})", 0.0))
    else:
        tiered("svc_host", "Host", _host_price)
    tiered("svc_dj", "Music", lambda n: cat.DJ_TIER_PRICES.get(n))
    tiered("svc_photo", "Photography", lambda n: cat.PHOTO_TIER_PRICES.get(n))
    tiered("svc_pinata", "Piñata", lambda n: cat.PINATA_TIER_PRICES.get(n))

    if _resolved(cur, "addon_dj_lights", removed) == "Yes":
        add("Music lights", DJ_LIGHTS_PRICE)
    if _resolved(cur, "addon_dj_smoke", removed) == "Yes":
        add("Smoke machine", DJ_SMOKE_PRICE)
    for key, name, price in DECOR_ADDONS:
        if _resolved(cur, key, removed) == "Yes":
            if key == "addon_decor_hp_table":
                price = cat.hp_table_price(_resolved(cur, "kids_count", removed) or lead.get("kids_count"))
            add(DECOR_ADDON_LABEL.format(name), price)
    for name, price in custom_decor_items(cur, removed):   # custom decor items (2026-11-13)
        add(DECOR_ADDON_LABEL.format(name), price)
    # Tables & chairs on rent (2026-10-25) — billed at the quote the team enters.
    rent_price = money(_resolved(cur, "addon_rent_price", removed))
    if rent_price:
        desc = cat.rental_desc({"tables": _resolved(cur, "addon_rent_tables", removed),
                                "chairs": _resolved(cur, "addon_rent_chairs", removed),
                                "kids_chairs": _resolved(cur, "addon_rent_kids_chairs", removed),
                                "cover": _resolved(cur, "addon_rent_table_cover", removed)})
        add("Tables & chairs on rent" + (f" ({desc})" if desc else ""), rent_price)
    # Physical invites (2026-10-25) — billed at the quote the team enters.
    pinv_price = money(_resolved(cur, "addon_phys_inv_price", removed))
    if pinv_price:
        q = _resolved(cur, "addon_phys_inv_qty", removed)
        add("Physical invites" + (f" ({q})" if q else ""), pinv_price)

    einvite = _resolved(cur, "svc_einvite", removed)
    if einvite and einvite != "No selection":
        # 2026-10-05, per Shruti — Video + Reminder is ₹2,000 (the sales
        # panel's and the homepage packages' price), not the flat ₹500.
        add("E-Invite: " + einvite.replace("Video + Reminder", "Video Invite"), einvite_price(einvite))
    # 2026-10-01, per Shruti — Save the Date picked in the sales panel was
    # missing from the booking's Total MRP. Copied across as e.g. "Yes (₹0)"
    # (the sales quote, informational); priced at its list price here.
    std = (_resolved(cur, "einvite_save_the_date", removed) or "").strip().lower()
    if std.startswith("yes"):
        add("E-Invite: Save the Date", cat.SAVE_THE_DATE_PRICE)

    # Cake (2026-10-07, per Shruti) — from the sales panel; priced at the
    # amount entered in "Cake: Price (₹)", else To be confirmed.
    cake = _resolved(cur, "svc_cake", removed)
    if cake:
        try:
            cake_price = float(str(_resolved(cur, "svc_cake_price", removed) or "").replace(",", "").replace("₹", "").strip() or "nan")
        except ValueError:
            cake_price = float("nan")
        # 2026-12-02 (booking #1393): the price typed into the Cake box itself
        # ("6650") — use it, so the cake is in the Grand Total.
        if cake_price != cake_price:
            try:
                cake_price = float(str(cake).replace(",", "").replace("₹", "").replace("Rs.", "").strip())
                cake = "Cake"
            except ValueError:
                pass
        if cake_price == cake_price and cake_price > 0:
            add(f"Cake: {cake}", cake_price)
        else:
            unpriced.append(f"Cake: {cake}")

    act_items, act_unpriced = _price_activities(_resolved(cur, "svc_activities", removed), kids, line_quotes(cur, removed))
    # A custom activity (on the To be confirmed card, priced there) can also
    # sit in an older booking's activity list — never count it twice.
    _customs = {k[len("custom:"):] for k in tbc_state(lead) if k.startswith("custom:")}
    act_unpriced = [u for u in act_unpriced if u[len("Activity: "):] not in _customs]
    for label, amt in act_items:
        add(label, amt)
    unpriced += act_unpriced

    gift_items, gift_unpriced, gift_qty = _price_gifts(_resolved(cur, "svc_gifts", removed), snap)
    gifts_sep = gifts_billed_separately(lead, snap)
    # Separately-billed gifts (and the packaging / note fees that follow
    # their quantity) go on their own Return Gifts bill, not Total MRP.
    sep_gift_items: list = []
    _glq = line_quotes(cur, removed)
    for label, amt in gift_items:
        if gifts_sep:
            # price-on-request gifts (MRP 0, e.g. Live T-shirt Printing) stay
            # on the gift bill so their per-piece price box shows (2026-11-20)
            if amt or _GIFT_LABEL.match(label):
                sep_gift_items.append((label, round(float(amt), 2)))
        elif amt:
            add(label, amt)
        else:
            # Price on request inside Grand Total (2026-11-20, per Shruti): the
            # price typed in its Sales quote box is its price (MRP = quote).
            # Listed at ₹0 until a price is entered, so the box shows.
            _m = _GIFT_LABEL.match(label)
            _q = _glq.get(line_key(label))
            if _q is None and _m:
                _u = _glq.get("giftunit:" + _m.group(1).lower())
                _q = (float(_u) * int(_m.group(2))) if _u is not None else None
            items.append((label, round(float(_q or 0), 2)))
    unpriced += gift_unpriced
    # Live T-shirt printing setup cost (2026-11-20, per Shruti — its own line
    # instead of a custom activity), typed on the booking's T-shirt box.
    # Piñata bags (2026-12-03, per Shruti): Rs 15 a bag × quantity (default:
    # no. of kids); the sales quote box on the row can change the price.
    if str(_resolved(cur, "addon_pinata_bags", removed) or "").strip().lower().startswith("yes"):
        try:
            _pbq = int(float(_resolved(cur, "addon_pinata_bags_qty", removed) or 0)) or int(kids or 0)
        except (TypeError, ValueError):
            _pbq = int(kids or 0)
        if _pbq > 0:
            add(f"Piñata bags ({_pbq} kids × ₹{PINATA_BAG_PRICE})", PINATA_BAG_PRICE * _pbq)
    _ts_setup = money(_resolved(cur, "addon_tshirt_setup", removed))
    # only while T-shirt printing is still on the party (2026-12-14, per Shruti — #127)
    _ts_on = bool(re.search(r"t-?\s?shirt", " ".join(str(_resolved(cur, k, removed) or "") for k in ("svc_activities", "svc_gifts")), re.I)) \
        or any(re.search(r"t-?\s?shirt", str((v or {}).get("name") or ""), re.I) for k, v in tbc_state(lead or {}).items()
               if k.startswith("custom:") and isinstance(v, dict) and not v.get("removed"))
    if not _ts_on:
        _ts_setup = None
    if _ts_setup:
        add("T-shirt printing setup cost", _ts_setup)

    # To-be-confirmed items with a price ops has confirmed (see
    # to_be_confirmed()) replace their unpriced / list-price line.
    _custom_quotes: dict = {}
    _ts_field = _ts_setup
    for t in to_be_confirmed(cur, removed, snap, lead):
        # the T-shirt setup cost field replaces a "… T-shirt … setup …" custom activity (2026-11-20)
        if _ts_field and t["kind"] == "custom" and re.search(r"t-?\s?shirt.*setup", str(t.get("name") or ""), re.I):
            continue
        if t.get("price") in (None, ""):
            if t["kind"] == "custom":
                unpriced.append(t["label"])   # custom activity, no price yet
            continue
        try:
            price = float(t["price"])
        except (TypeError, ValueError):
            continue
        if t["kind"] == "activity":
            drop = (lambda l, n=t["name"]: l == f"Activity: {n}")
        elif t["kind"] == "custom":
            drop = (lambda l: False)   # no catalogue line to replace
        elif t["kind"] == "pinata":
            drop = (lambda l: l.startswith("Piñata:"))
        else:
            drop = (lambda l, n=t["name"]: l == f"E-Invite: {n}")
        unpriced[:] = [u for u in unpriced if not drop(u)]
        items[:] = [(l, a) for l, a in items if not drop(l)]
        lbl = f"{t['label']} ({'confirmed' if t.get('status') == 'confirmed' else 'quoted, to be confirmed'})"
        if t["kind"] == "custom":
            # 2026-11-13, per Shruti (booking #99) — a custom activity's first
            # quoted price (copied into bill_line_quotes at conversion) is its
            # MRP; the price on the To be confirmed card is the negotiated
            # sales quote.
            _first = line_quotes(cur, removed).get(line_key(lbl))
            if _first is not None and float(_first) > price:
                _custom_quotes[line_key(lbl)] = price
                price = float(_first)
            else:
                _custom_quotes[line_key(lbl)] = price
        elif t["kind"] == "activity":
            # Price-on-request activity (2026-11-16, per Shruti — #1299): the
            # price set on its To be confirmed entry is the agreed price, so
            # it replaces any older sales quote for that line.
            _custom_quotes[line_key(lbl)] = price
        add(lbl, price)

    total_mrp = round(sum(a for _l, a in items), 2)

    # ── extra fees: charged on top of the discounted total, never
    # discounted (same as at checkout) ─────────────────────────────────────
    extra_items: list = []

    def add_extra(label, amount):
        if amount:
            extra_items.append((label, round(float(amount), 2)))

    pack_val = _resolved(cur, "addon_gift_packaging", removed)
    pack_key = PACKAGING_LABEL_TO_KEY.get(pack_val) if pack_val else None
    # Customer's own gifts (2026-10-25, per Shruti — "she didn't get return
    # gifts from us, she got them packed"): with no gifts bought from us,
    # packaging / thank-you note are priced on the number of gifts to pack
    # (addon_gift_pack_qty, else # kids) and billed in Grand Total.
    own_gifts = gift_qty == 0
    try:
        _pq = int(float(_resolved(cur, "addon_gift_pack_qty", removed) or 0))
    except ValueError:
        _pq = 0
    # No. of gifts typed on the booking always wins (2027-01-02, per Shruti —
    # "26 kids, 27 gifts: show them we have charged for 27").
    pack_qty = _pq or (gift_qty if not own_gifts else kids)
    own_note = f", {pack_qty} own gifts" if own_gifts else ""
    gift_fee_rows = []
    try:   # price per pack typed on the booking (2027-01-02), else the list price
        _pp = float(str(_resolved(cur, "addon_gift_pack_price", removed) or "").replace(",", "") or 0)
    except ValueError:
        _pp = 0.0
    unit = _pp if _pp > 0 else PACKAGING_UNIT_PRICE.get(pack_key, 0)
    if pack_key and pack_qty:
        gift_fee_rows.append((f"Packaging ({PACKAGING_KEY_TO_LABEL.get(pack_key, pack_key)}: {pack_qty} gifts × ₹{unit:g})", unit * pack_qty))
    if _resolved(cur, "addon_gift_note", removed) == "Yes" and pack_qty > 0:
        gift_fee_rows.append((f"Thank-you note ({max(TAG_NOTE_MIN_QTY, pack_qty)} notes{own_note})" if own_gifts else "Thank-you note",
                              max(TAG_NOTE_MIN_QTY, pack_qty) * TAG_NOTE_UNIT_PRICE))
    for label, amt in gift_fee_rows:
        if gifts_sep and not own_gifts:
            if amt:
                sep_gift_items.append((label, round(float(amt), 2)))
        else:
            add(label, amt)   # an add-on with its own sales quote (2026-10-25)
    # Custom add-ons (2026-10-25, per Shruti): name + price typed on the
    # booking, stored as JSON [{"name","price"}] in addon_custom.
    try:
        _cust = json.loads(_resolved(cur, "addon_custom", removed) or "[]")
    except (TypeError, ValueError):
        _cust = []
    for c in _cust if isinstance(_cust, list) else []:
        if isinstance(c, dict) and str(c.get("name") or "").strip():
            add(f"Add-on: {str(c['name']).strip()}", money(c.get("price")) or 0)
    total_mrp = round(sum(a for _l, a in items), 2)

    if lead.get("payment_method") == "collect":
        add_extra("Cash Collection Fee", COLLECTION_FEE)

    extra_total = round(sum(a for _l, a in extra_items), 2)

    # 2026-09-25, per Shruti — "give an option for a value discount or %
    # discount ... give user option to choose from either." bill_discount_type
    # (admin.py FIELD_CATALOG) picks which of these two the admin is
    # editing; discount_value is a flat rupee amount, discount_pct a
    # percentage of Total MRP — same as before when discount_type is
    # unset (every booking before this feature existed) or still "%".
    # A flat discount is capped at Total MRP so it can never push the
    # Grand Total negative, then back-computed to an equivalent % purely
    # for display/consumers that still read discount_pct (the invoice
    # PDF's "Discount X%" line) — the % shown there is descriptive, not
    # the source of truth, when discount_type is "value".
    if discount_type == "value" and discount_value is not None:
        discount_amt = round(min(max(0.0, discount_value), total_mrp), 2)
        pct = round((discount_amt / total_mrp * 100.0), 2) if total_mrp else 0.0
    else:
        pct = discount_pct if discount_pct is not None else 0.0
        discount_amt = round(total_mrp * pct / 100.0, 2)
    # Sales quote ABOVE the list prices (2026-10-09, per Shruti — travel /
    # hidden costs): the gap is added to Grand Total here, but it is internal
    # only — client documents never show it as its own line.
    try:
        quote_adj = max(0.0, float(str(_resolved(cur, "bill_quote_adjustment", removed) or 0).replace(",", "")))
    except ValueError:
        quote_adj = 0.0
    quote_adj_manual = quote_adj   # typed by hand (travel / hidden costs)
    _lq = line_quotes(cur, removed)
    _lq.update(_custom_quotes)   # custom activity: TBC card price = sales quote
    # 2026-11-04, per Shruti: Grand Total = sum of the sales quotes (minus any
    # special discount on top). The stored discount is "item gap + special";
    # if it's below the item gap (quotes saved without re-syncing it), the
    # gap wins so Grand Total never sits above the sales quote total.
    if _lq:
        _gap = round(sum(a - _lq.get(line_key(l), a) for l, a in items), 2)
        # A line quoted ABOVE its list price raises that line's MRP to the
        # quote (2026-12-12, per Shruti — #1357: decor ₹11k + main-door flex +
        # sunboard, transport for a far venue). The special discount (stored
        # discount minus the old item gap) is kept as it was.
        if any(_lq.get(line_key(l), a) > a + 0.005 for l, a in items):
            # the item gap the booking page shows = the lines quoted BELOW list
            _below = round(sum(max(0.0, a - _lq.get(line_key(l), a)) for l, a in items), 2)
            special = max(0.0, round(discount_amt - _below, 2))
            items = [(l, max(a, _lq.get(line_key(l), a))) for l, a in items]
            total_mrp = round(sum(a for _l, a in items), 2)
            _gap = round(sum(a - _lq.get(line_key(l), a) for l, a in items), 2)
            discount_amt = round(min(_gap + special, total_mrp), 2)
            pct = round((discount_amt / total_mrp * 100.0), 2) if total_mrp else 0.0
        if _gap > discount_amt:
            discount_amt = round(min(_gap, total_mrp), 2)
            pct = round((discount_amt / total_mrp * 100.0), 2) if total_mrp else 0.0
    grand_total = max(0.0, round(total_mrp - discount_amt + extra_total + quote_adj, 2))

    return {
        "total_mrp": total_mrp,
        "discount_pct": pct,
        "discount_amt": discount_amt,
        "extra_total": extra_total,
        "grand_total": grand_total,
        "quote_adjustment": round(quote_adj, 2),
        "quote_adjustment_manual": round(quote_adj_manual, 2),
        "items": [{"label": l, "amount": a, "key": line_key(l), "field": field_for_label(l),
                   "quote": _lq.get(line_key(l), a)} for l, a in items],
        "line_quotes_set": bool(_lq),
        "gift_qty": gift_qty,          # 0 = customer's own gifts (packaging billed on pack_qty)
        "gift_pack_qty": pack_qty,
        "extra_items": [{"label": l, "amount": a} for l, a in extra_items],
        "unpriced": unpriced,
        # Return Gifts billed separately (2026-10-02) — NOT in grand_total.
        "gifts_separate": gifts_sep,
        "gift_items": _gift_lines(sep_gift_items, _lq),
        "gift_total": round(sum(g["quote"] for g in _gift_lines(sep_gift_items, _lq)), 2),
        # legacy-named aliases — send_booking_invoice() in admin.py reads
        # these exact keys, unchanged since before this rewrite.
        "subtotal": total_mrp,
        "checkout_total": money(lead.get("client_budget")),
    }
