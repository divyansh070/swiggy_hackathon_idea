# HostelPool build log

Built milestone by milestone from [HOSTELPOOL_SPEC.md](HOSTELPOOL_SPEC.md). Every live call used
read/search/cart tools only; every cart was flushed and read back empty. No order was placed.

## H0 — Housekeeping
- Renamed to HostelPool (UI header + subtitle, footer, README, CLAUDE.md product line); indigo palette (not Swiggy's colours).
- `config/hostelpool.json`: every proposed-policy number, plus `gates` (gate label → saved-address index).
- `src/accuracy.py`: MCP accuracy matrix (items, item_total, to_pay rounding, split, fee model ±₹2, flushed) → `docs/accuracy_report.md`.
- Re-verify on confirm: `/confirm` rebuilds the cart, compares the bill; changed price or sold-out item → `409 price_changed`, nothing debited.
- `planner.flush_and_verify`: every flush is followed by a `get_food_cart` read-back.
- Allowlist gained `fetch_food_coupons`, `apply_food_coupon`.
- Test guard (`tests/conftest.py`): the suite fails if any test modifies `data/cart_samples.jsonl`,
  `data/tax_model.json` or `config/hostelpool.json`. Added after an early test run appended 2 fake rows to
  the real samples file (removed before commit).
- LIVE: accuracy matrix, 3 plans (thali ×1/×2/×3) → 3/3 on every check, fee-model error ₹0.00.

## H1 — Weekly Meal Pocket
- Ledger moved to `data/hostelpool.db`: `pockets` (balance, weekly_amount, gate), `pocket_topups`,
  `pocket_debits`, `pocket_credits` (starter / refund). Paise integers; every balance change is a row.
- "₹600 left ≈ 4 meals": typical meal = median real to_pay per person across `cart_samples.jsonl`.
- UPI top-up sheet (native `<dialog>`, "UPI · simulated"); "Never expires" shown as Proposed.

## H2 — Pool Captain AI
- `src/captain.py`: rule-based parser (veg flag, cap, dish words), per-friend caps, one restaurant,
  each friend's best dish within their own cap (a named dish must match; then the fullest meal the cap allows),
  "same dish for all", restaurant-search fallback, open pools ranked first.
- Live build: cart with all members' items → real bill → `fetch_food_coupons` → try up to 3 codes with
  `apply_food_coupon`, keep the one whose *cart-reported* discount is highest → bill after → flush → verify empty.
- Shares: own dish + equal part of (taxes + delivery + rounding) − coupon pro rata; exact to the paisa, remainder to the anchor.
- LIVE smoke (4 runs, 1–4 people, "veg thali" / "Veg ≤₹145"): all on Pehli Rasoi; to_pay ₹237 / ₹278 / ₹487 / ₹528;
  every accuracy check green; fee-model error ₹0.00 on all 4; carts flushed and verified empty.
  Ranking estimate ran ₹13–27 high (the model's deliberate 5% margin).
- Coupons: `fetch_food_coupons` returned 0 coupons on every live call (`filter_applied: "COD only"`), so
  the live card says "No live coupon applies". Coupon entry field names are therefore read defensively;
  the apply path is proven against the fake only.
- Refit after the smoke: identical model (all new rows ₹0.00 error), nothing to save.
