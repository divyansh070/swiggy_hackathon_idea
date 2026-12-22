# HostelPool

**A Food for Thought 2.0 concept for Swiggy** (IIT Roorkee): Meal Pocket + Anchor Pools + Pool Captain AI,
built on Swiggy MCP. Prototype: it builds real Swiggy carts and reads real bills, then empties the cart.
It never places an order or moves money.

Spec: [docs/HOSTELPOOL_SPEC.md](docs/HOSTELPOOL_SPEC.md) · Tools: [docs/TOOLS.md](docs/TOOLS.md) ·
Accuracy: [docs/accuracy_report.md](docs/accuracy_report.md)

## What's real vs simulated

| Part | Status |
|---|---|
| Dish search, menus, restaurant open/closed | **Live from Swiggy** (`search_menu`, `get_restaurant_menu`) |
| Cart contents and the bill (item total, delivery, taxes & charges, to pay) | **Live from Swiggy**: cart built with `update_food_cart`, read with `get_food_cart`, then `flush_food_cart` and read back to verify it is empty |
| Price re-check before debiting (`409 price_changed`) | **Live from Swiggy**: the cart is rebuilt and the bill compared |
| GST / platform / packaging split of "taxes & charges" | Our estimate (fee model C, fitted on real bills) |
| Accuracy matrix (items, totals, rounding, split, fee model, flushed) | **Live** runs, see docs/accuracy_report.md |
| Balances, top-ups, orders, receipts | **Simulated**: our own ledger, no money anywhere |
| Proposed policy numbers (`config/hostelpool.json`) | **Proposed**, not Swiggy charges |
| Placing orders, payments | **Never**: blocked in `.claude/settings.json` and by the app's tool allowlist |

## Run

```bash
.venv/bin/pytest -q
.venv/bin/uvicorn src.api:create_app --factory --workers 1   # http://localhost:8000
.venv/bin/python -m src.accuracy --runs 5                     # LIVE accuracy matrix (≤15 plans)
```
