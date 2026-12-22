# Blockers

## H6 final LIVE accuracy run: Swiggy MCP returns `-32603 Internal error` on session initialize (2026-12-22)
- Attempt 1: `python -m src.accuracy --runs 5` failed at `session.initialize()` with `MCPError(-32603)`.
- Attempt 2: same command got further: 4 real plans completed (rows appended to `data/cart_samples.jsonl`:
  Pehli Rasoi ₹153 / ₹278 / ₹403 and another restaurant ₹249 for 4), then the process ended during plan 5
  without writing the report.
- Attempt 3: a read-only cart check (`get_addresses` + `get_food_cart`) failed at initialize, same error.
- Per rule 6, stopped here. `docs/accuracy_report.md` is still the earlier live run (3/3 plans, every check
  passing). `run_live` now stops early on a server failure and keeps the finished rows, so a rerun writes a
  partial report instead of nothing.
- **Action for the user:** open the Swiggy app and confirm the cart is empty (plan 5 may have been interrupted
  between `update_food_cart` and `flush_food_cart`), then rerun `.venv/bin/python -m src.accuracy --runs 5`.
