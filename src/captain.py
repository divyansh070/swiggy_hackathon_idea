"""Pool Captain AI: one restaurant, each friend their own dish within their own cap.

Rule-based, no LLM: parse("paneer under 150 non-veg ok") -> {veg, cap, words}. choose() groups
search_menu dishes by restaurant and keeps restaurants where every member gets a dish within
their cap; build_live() prices the best one on Swiggy (real bill + best live coupon), then flushes.
"""
import re

from .budget_engine import estimate_taxes, estimate_to_pay
from .planner import address_for, price_cart

DEFAULT_QUERY = "thali"
MAX_PAGES = 3
MAX_LIVE_TRIES = 3
FALLBACK_RESTAURANTS = 3
STOP = {"veg", "nonveg", "non", "ok", "okay", "fine", "under", "below", "upto", "up", "to", "max", "less",
        "than", "within", "for", "and", "or", "a", "an", "the", "any", "me", "us", "some", "food", "rs", "inr",
        "only", "pure", "please", "each", "per", "person", "head", "people", "friends", "all", "of", "is"}
CAP = re.compile(r"(?:≤|<=|<|under|below|upto|up to|max|within|less than)?\s*(?:₹|rs\.?|inr)?\s*(\d{2,4})",
                 re.IGNORECASE)


class NoRestaurantFits(RuntimeError):
    """No open restaurant has a dish within every member's cap."""


def parse(text: str) -> dict:
    """{veg, cap, words}. 'non-veg ok' / 'nonveg' -> veg False; a bare 'veg' -> veg True."""
    t = text.lower().replace("non-veg", "nonveg").replace("non veg", "nonveg")
    m = CAP.search(t)
    cap = float(m.group(1)) if m else None
    tokens = re.findall(r"[a-z]+", t)
    words = [w for w in tokens if w not in STOP]
    return {"veg": "veg" in tokens and "nonveg" not in tokens, "cap": cap, "words": words,
            "query": " ".join(words) or DEFAULT_QUERY}


def _rating(item):
    for k in ("restaurant_rating", "rating", "avgRating"):
        try:
            return float(item[k])
        except (KeyError, TypeError, ValueError):
            pass
    return None


def _stem(w: str) -> str:
    return w[:-1] if w.endswith("s") and len(w) > 3 else w


def _pick(dishes: list, cap: float | None, words: list):
    """Best dish within cap. If the user named a dish ("paneer"), it must match; with no dish words any
    search result is fair (search already ranks by relevance). Then the fullest meal the cap allows."""
    stems = [_stem(w) for w in words]
    ok = [d for d in dishes if (cap is None or d["price"] <= cap)
          and (not stems or any(s in d["name"].lower() for s in stems))]
    return max(ok, key=lambda d: d["price"]) if ok else None


def choose(items: list, members: list, veg: bool, words: list, same_dish: bool = False,
           model: dict = None, open_pools: dict = None) -> list:
    """Restaurants where every member gets a dish within their cap, best first.

    members: [{id, name, cap}] (cap None = no cap). open_pools: {restaurant_id: pool summary};
    a restaurant with an OPEN pool is ranked first and carries `join_pool`. Otherwise ranked by
    estimated to_pay (fee model C), then rating.
    """
    open_pools = open_pools or {}
    by_rest = {}
    for it in items:
        if not it.get("inStock", 1) or (veg and not it.get("isVeg")):
            continue
        by_rest.setdefault(str(it["restaurant_id"]), []).append(it)
    options = []
    for rid, dishes in by_rest.items():
        if same_dish:
            caps = [m["cap"] for m in members if m["cap"] is not None]
            d = _pick(dishes, min(caps) if caps else None, words)
            picks = [d] * len(members) if d else None
        else:
            picks = [_pick(dishes, m["cap"], words) for m in members]
        if not picks or any(p is None for p in picks):
            continue
        item_total = sum(p["price"] for p in picks)
        est = estimate_to_pay(item_total, model["assumed_delivery"], model, rid, len(picks)) if model else item_total
        options.append({
            "restaurant": {"id": rid, "name": dishes[0].get("restaurant_name"), "rating": _rating(dishes[0])},
            "picks": [{"member_id": m["id"], "name": m["name"], "cap": m["cap"], "menu_item_id": str(p["menu_item_id"]),
                       "dish": p["name"], "price": p["price"]} for m, p in zip(members, picks)],
            "item_total": item_total,
            "est_to_pay": est,
            "join_pool": open_pools.get(rid),
        })
    return sorted(options, key=lambda o: (o["join_pool"] is None, o["est_to_pay"], -(o["restaurant"]["rating"] or 0)))


def cart_items(picks: list) -> list:
    """Same dish for several members -> one cart line with that quantity."""
    qty = {}
    for p in picks:
        qty[p["menu_item_id"]] = qty.get(p["menu_item_id"], 0) + 1
    return [{"menu_item_id": i, "quantity": q} for i, q in qty.items()]


def shares(picks: list, bill: dict, lines: list) -> list:
    """Paise per member: own dish (Swiggy's line price) + equal share of everything else on the bill
    (taxes, charges, delivery, rounding) − the coupon discount pro rata to dish price.
    Sums to to_pay exactly; leftover paise go to the first member (the anchor)."""
    unit = {l["menu_item_id"]: round(l["final_price"] * 100) // l["quantity"] for l in lines}
    price = [unit[p["menu_item_id"]] for p in picks]
    to_pay, disc = round(bill["to_pay"] * 100), round(bill.get("discount", 0) * 100)
    items = sum(price)
    fees = to_pay - items + disc
    n = len(picks)
    out = [pr + fees // n - (disc * pr // items if items else 0) for pr in price]
    out[0] += to_pay - sum(out)
    return out


def solo_cost(price: float, bill: dict, model: dict, restaurant_id) -> float:
    """What one member would pay ordering their dish alone (fee model C + the same delivery charge)."""
    return price + estimate_taxes(price, model, restaurant_id, 1) + bill["delivery_charge"]


async def search(client, query: str, address_id, veg: bool) -> list:
    items, offset = [], 0
    for _ in range(MAX_PAGES):
        args = {"query": query, "addressId": address_id, "offset": offset, **({"vegFilter": 1} if veg else {})}
        page = await client.call("search_menu", **args)
        items += page.get("items", [])
        if not page.get("hasMore"):
            break
        offset = page["nextOffset"]
    return items


async def fallback_items(client, query: str, address_id, skip: set) -> list:
    """search_restaurants -> menus of a few OPEN restaurants we haven't seen, as search_menu-like items."""
    found = await client.call("search_restaurants", query=query, addressId=address_id)
    out = []
    rests = [r for r in found.get("restaurants", [])
             if r.get("availabilityStatus") == "OPEN" and str(r["id"]) not in skip][:FALLBACK_RESTAURANTS]
    for r in rests:
        menu = await client.call("get_restaurant_menu", restaurantId=r["id"], addressId=address_id, pageSize=8)
        for cat in menu.get("categories", []):
            for group in [cat, *cat.get("subcategories", [])]:
                for d in group.get("items", []):
                    out.append({"menu_item_id": d["id"], "name": d["name"], "price": d["price"],
                                "isVeg": d.get("isVeg"), "inStock": d.get("inStock", 1),
                                "restaurant_id": str(r["id"]), "restaurant_name": r["name"],
                                "rating": r.get("avgRating")})
    return out


async def plan_pool(client, text: str, members: list, address_index: int, model: dict,
                    same_dish: bool = False, open_pools: dict = None, log=lambda m: None) -> dict:
    """Parse, search, choose and price the best option live. Returns
    {request, options, live} where live = {option, bill, bill_before, coupon, lines, cart_empty_after_flush}.
    Raises NoRestaurantFits."""
    req = parse(text)
    members = [{**m, "cap": m.get("cap") if m.get("cap") is not None else req["cap"]} for m in members]
    addr = await address_for(client, address_index)
    aid = addr["id"]
    items = await search(client, req["query"], aid, req["veg"])
    options = choose(items, members, req["veg"], req["words"], same_dish, model, open_pools)
    if not options:
        log("No restaurant fits from dish search; trying restaurant search")
        items = await fallback_items(client, req["query"], aid, {str(i["restaurant_id"]) for i in items})
        options = choose(items, members, req["veg"], req["words"], same_dish, model, open_pools)
    if not options:
        raise NoRestaurantFits("No open restaurant has a dish within everyone's cap. Raise a cap or try another dish.")

    for opt in options[:MAX_LIVE_TRIES]:
        rid, name = opt["restaurant"]["id"], opt["restaurant"]["name"]
        menu = await client.call("get_restaurant_menu", restaurantId=rid, addressId=aid, pageSize=1)
        if not menu["restaurant"].get("isOpen"):
            log(f"- {name}: closed, skipping")
            continue
        want = cart_items(opt["picks"])
        live = await price_cart(client, aid, rid, name, want, coupons=True, log=log)
        got = {l["menu_item_id"]: l["quantity"] for l in live["lines"]}
        if not live["bill"] or got != {i["menu_item_id"]: i["quantity"] for i in want}:
            log(f"- {name}: cart didn't match what we added, skipping")
            continue
        return {"request": req, "members": members, "options": options[:5], "live": {"option": opt, **live}}
    raise NoRestaurantFits("The best matches were closed or their carts didn't match. Try again in a bit.")


def estimate(prices: list, model: dict, restaurant_id) -> dict:
    """Fee-model C estimate of the bill and shares for these dish prices (before a live read)."""
    item_total = sum(prices)
    to_pay = estimate_to_pay(item_total, model["assumed_delivery"], model, restaurant_id, len(prices))
    picks = [{"menu_item_id": str(i)} for i in range(len(prices))]
    lines = [{"menu_item_id": str(i), "quantity": 1, "final_price": pr} for i, pr in enumerate(prices)]
    sh = shares(picks, {"to_pay": to_pay, "discount": 0}, lines) if prices else []
    return {"item_total": item_total, "to_pay": to_pay, "shares": [x / 100 for x in sh], "estimate": True}
