# HostelPool – Swiggy Food for Thought 2.0 prototype
Product: HostelPool: Meal Pocket + Anchor Pools + Pool Captain AI, built on Swiggy MCP.
Rules:
- NEVER place orders, pay, checkout, or book tables — not from Claude Code, not from the app.
- The app runs in DRY_RUN mode permanently: it builds the real cart and reads the real bill, then returns a simulated order confirmation.
- Read/search/cart tools only. Flush the cart after every test run.
- Always call get_addresses first; take every ID from a previous tool result.
- Parse structuredContent, not content.
- Swiggy holds no money for us: our ledger is a budget envelope, not a wallet.
