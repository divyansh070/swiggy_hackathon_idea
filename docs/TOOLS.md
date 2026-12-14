# Swiggy MCP tools

Snapshot of `tools/list` for `swiggy-food`, `swiggy-instamart`, `swiggy-dineout` (14 Dec 2026).
Parameters marked * are required. Sample responses from a dry run are in `docs/samples/`.

**Classes**
- **READ**: no side effects. Safe.
- **CART**: changes Swiggy-side cart state. No money moves. Allowed in this project.
- **ACCOUNT**: changes the user's saved data (addresses). Needs explicit user OK.
- **PAYMENT**: starts, settles or confirms a payment/order. **Never call** (CLAUDE.md).
- **DENIED**: places an order / books. Blocked in `.claude/settings.json` `permissions.deny`, so the client hides it from `tools/list`.

## swiggy-food

| Tool | Class | Purpose | Parameters |
|---|---|---|---|
| `get_addresses` | READ | Saved addresses, ranked; returns `defaultAddressId` + whether user must confirm | `page`, `pageSize` (≤10), `explicitAddressId`, `selectedAddressId`, `latitude`+`longitude` (client-supplied hint only) |
| `search_restaurants` | READ | Restaurants for a dish/cuisine/name; each has `availabilityStatus` (OPEN/CLOSED/UNAVAILABLE), `distanceKm`, `availableFilters`, `sorts` | `query`*, `addressId` or `latitude`+`longitude`, `offset`, `filters`, `sortKey` |
| `search_menu` | READ | Dishes across restaurants or within one; returns price, `isVeg`, variants/addons, `nextOffset`. **No price filter** — filter client-side | `query`*, `addressId` or `latitude`+`longitude`, `restaurantIdOfAddedItem`, `vegFilter` (0/1), `offset` |
| `get_restaurant_menu` | READ | Full menu paged by category; restaurant `isOpen` | `restaurantId`*, `addressId`*, `page`, `pageSize` (≤8) |
| `get_food_cart` | READ | Cart + bill (`pricing.item_total`, `delivery_charge`, `taxes_and_charges`, `to_pay`) | `addressId`*, `restaurantName` |
| `fetch_food_coupons` | READ | Coupons/offers for cart | `restaurantId`*, `addressId`*, `couponCode` |
| `get_food_orders` | READ | Order history (all addresses) | `addressId`*, `orderCount` (≤15), `activeOnly` |
| `get_food_order_details` | READ | One order's items/pricing/status | `orderId`* |
| `track_food_order` | READ | Live status/ETA | `orderId` |
| `get_food_delivery_status` | READ | Internal ETA poll for success widget | `orderId`* |
| `update_food_cart` | CART | Add/replace items. **One restaurant per cart — a different `restaurantId` wipes the cart.** Variants: use `variants` *or* `variantsV2`, matching search output; addons as `{choice_id, group_id}` | `restaurantId`*, `cartItems`* `[{menu_item_id*, quantity*, variants?, variantsV2?, addons?}]`, `addressId` or `latitude`+`longitude`, `restaurantName`, `cutleryOptIn` |
| `apply_food_coupon` | CART | Apply coupon to cart | `couponCode`*, `addressId`*, `cartId` |
| `flush_food_cart` | CART | Empty cart | — |
| `create_address` | ACCOUNT | Add address | `fullAddress`*, `addressLine`*, `addressLine2`*, `city`*, `postalCode`*, `addressCategory`*, `userName`*, `userPhone`*, `locality`, `addressTag`, `latitude`, `longitude`, `receiverName`, `receiverPhone` |
| `delete_address` | ACCOUNT | Permanently delete address | `addressId`* |
| `report_error` | READ* | Builds mailto error report; also logs server-side (sends data to Swiggy) | `tool`*, `errorMessage`*, `domain`, `flowDescription`, `toolContext`, `userNotes` |
| `get_payment_options` | PAYMENT | Live payment methods + picker widget; first step of checkout | `addressId`, `cartAmount` (ignored) |
| `check_payment_status` | PAYMENT | Polls UPI txn; **on SUCCESS it confirms the order** | `paasId`*, `orderId`, `addressId`, `cartId`, `lat`, `lng`, `finalize` |
| `confirm_order` | PAYMENT | Moves order PENDING_PAYMENT → PLACED | `orderId`*, `addressId` (food), `cartId`, `paasId`, `transactionId`, `lat`, `lng` |
| `place_food_order` | DENIED | Places the order | — (hidden) |

## swiggy-instamart

| Tool | Class | Purpose | Parameters |
|---|---|---|---|
| `get_addresses` | READ | Same as food | same as food |
| `search_products` | READ | Grocery search with variants (pack sizes) | `query`*, `addressId` or `latitude`+`longitude`, `offset` |
| `your_go_to_items` | READ | Frequently/recently ordered items | `addressId`*, `offset` |
| `get_cart` | READ | Grocery cart + bill | — |
| `get_orders` | READ | Last 15 days of orders | `count`, `activeOnly`, `orderType` (default `DASH`), `cursor` |
| `track_order` | READ | Live tracking | `orderId`*, `lat`*, `lng`* |
| `get_delivery_status` | READ | Internal ETA poll | `orderId`*, `addressId`* |
| `update_cart` | CART | **Replaces** the whole cart with the given list (omit = remove) | `items`* `[{spinId*, quantity*, skuId?}]`, `selectedAddressId` or `latitude`+`longitude` |
| `add_gift_pack_to_cart` | CART | Server picks a pack matching intent, adds to cart | `intent`*, `selectedAddressId` or `latitude`+`longitude`, `people`, `budget` |
| `clear_cart` | CART | Empty cart | — |
| `create_address` / `delete_address` | ACCOUNT | Same as food | same as food |
| `report_error` | READ* | Same as food | same as food |
| `get_payment_options` / `check_payment_status` / `confirm_order` | PAYMENT | Same as food (IM passes `orderId`+`paasId`) | same as food |
| `checkout` | DENIED | Places the order | — (hidden) |

## swiggy-dineout

| Tool | Class | Purpose | Parameters |
|---|---|---|---|
| `search_restaurants_dineout` | READ | Restaurants to book a table at | `query`*, `latitude`*, `longitude`*, `limit` (≤30), `offset`, `filters`, `sortKey`, `entityType` |
| `render_restaurants_dineout` | READ | Renders cards for chosen ids (re-runs searches) | `restaurantIds`*, `searches`* `[{query*, latitude*, longitude*, entityType?, filters?, sortKey?}]` |
| `get_restaurant_details` | READ | Ratings, deals, timings, amenities | `restaurantId`*, `latitude`*, `longitude`* |
| `get_available_slots` | READ | 7 days of slots + free/paid deals | `restaurantId`*, `date`* (YYYY-MM-DD or epoch), `latitude`*, `longitude`* |
| `get_booking_status` | READ | Reservation status | `orderId`* |
| `report_error` | READ* | Same as food | same as food |
| `create_cart` | PAYMENT | Creates a **paid** booking cart (`DEAL_TICKET_PURCHASE`) or bill-payment cart (`DINEOUT`) — precursor to paying | `restaurantId`*, `cartType`*, `latitude`*, `longitude`*, `guestCount`, `itemId`, `slotId`, `reservationTime`, `billAmount`, `source` |
| `get_payment_options` / `check_payment_status` / `confirm_order` | PAYMENT | Same as food | same as food |
| `book_table` | DENIED | Books (free deal) or pays (UPI) | — (hidden) |

\* `report_error` changes nothing in the account but does send data to Swiggy's logs.

## Gotchas seen in the dry run
- Response payload is a single JSON object per call (what the samples hold).
- `get_addresses` with >1 address returns `needsUserClarification: true` — pick explicitly.
- `search_menu` items lack `availabilityStatus`; check `get_restaurant_menu.restaurant.isOpen` before adding.
- `get_food_cart` on an empty cart returns `data: null` with `statusMessage: "CART"`.
- `cart_id` changes between `update_food_cart` and a later `get_food_cart` (645666075 → 645668013) — don't key our ledger on it.
- `addressId` echoed by `get_food_cart` is truncated (prefix before `__`).
- `pricing.to_pay` (164) is rounded; `item_total + delivery + taxes` = 163.93.
