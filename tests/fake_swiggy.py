"""Fake Swiggy MCP client for tests: masked sample data, no network, allowlist enforced."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.budget_engine import DEFAULT_TAX_MODEL  # noqa: E402
from src.swiggy_client import check_allowed  # noqa: E402

SAMPLES = ROOT / "docs" / "samples_masked"
ADDRESSES = json.loads((SAMPLES / "01_get_addresses.json").read_text())
SEARCH = {**json.loads((SAMPLES / "02_search_menu_veg_thali.json").read_text()), "hasMore": False}
CART = json.loads((SAMPLES / "05_get_food_cart.json").read_text())
EMPTY_CART = json.loads((SAMPLES / "03b_get_food_cart_empty.json").read_text())
# Model C as fitted on the real samples; pinned so a refit doesn't move tests.
MODEL_C = {**DEFAULT_TAX_MODEL, "platform_fee": 17.98, "packaging": {"1417272": 10.5, "303330": 0.0}}


class FakeSwiggy:
    def __init__(self, to_pay=164, existing_cart=False, closed=(), fail_on=None):
        self.calls, self.to_pay, self.closed, self.fail_on = [], to_pay, set(closed), fail_on
        self.cart = CART["data"]["items"] if existing_cart else None
        self.added = None

    async def call(self, name, **kw):
        check_allowed(name)  # plan must only use allowlisted tools
        self.calls.append(name)
        if name == self.fail_on:
            raise RuntimeError("boom")
        if name == "get_addresses":
            return ADDRESSES
        if name == "search_menu":
            return SEARCH
        if name == "get_restaurant_menu":
            return {"restaurant": {"isOpen": kw["restaurantId"] not in self.closed}}
        if name == "update_food_cart":
            self.added = kw["cartItems"]
            return {"statusMessage": "CART_UPDATED_SUCCESSFULLY"}
        if name == "get_food_cart":
            if self.added is None and self.cart is None:
                return EMPTY_CART
            items = self.cart if self.added is None else [
                {"menu_item_id": int(i["menu_item_id"]), "quantity": i["quantity"]} for i in self.added]
            pricing = {**CART["data"]["pricing"], "to_pay": self.to_pay}
            return {"data": {"items": items, "pricing": pricing}}
        if name == "flush_food_cart":
            self.added = None
            return {"statusMessage": "CART_DELETED_SUCCESSFULLY"}
        raise AssertionError(name)


def dish(mid, name, price, rid, rname, veg=True, rating="4.2", stock=1):
    return {"menu_item_id": mid, "name": name, "price": price, "isVeg": veg, "inStock": stock,
            "restaurant_id": rid, "restaurant_name": rname, "restaurant_rating": rating}


MARKET = [
    dish("11", "Veg Thali", 140, "R1", "Thali House"), dish("12", "Paneer Thali", 160, "R1", "Thali House"),
    dish("13", "Mini Thali", 110, "R1", "Thali House"), dish("14", "Dal Rice", 90, "R1", "Thali House"),
    dish("21", "Veg Thali", 150, "R2", "Campus Dhaba", rating="4.5"),
    dish("22", "Chicken Thali", 170, "R2", "Campus Dhaba", veg=False, rating="4.5"),
    dish("23", "Rajma Chawal", 115, "R2", "Campus Dhaba", rating="4.5"),
]


class FakeMarket(FakeSwiggy):
    """Fake with a priced menu: bills are computed from what's in the cart (5% GST + ₹17.98 platform
    fee, free delivery), plus live coupons. coupons: [(code, discount, applicable)]."""

    def __init__(self, items=MARKET, coupons=(), delivery=0.0, closed=(), refuse=(), price_bump=None,
                 sold_out=(), **kw):
        super().__init__(closed=closed, **kw)
        self.items, self.coupons, self.delivery = list(items), list(coupons), delivery
        self.refuse, self.price_bump, self.sold_out = set(refuse), dict(price_bump or {}), set(sold_out)
        self.price = {i["menu_item_id"]: i["price"] for i in self.items}
        self.applied = None
        self.restaurants = [{"id": "R3", "name": "Late Night Rolls", "availabilityStatus": "OPEN", "avgRating": 4.0}]
        self.menus = {"R3": [{"id": "31", "name": "Paneer Roll", "price": 99, "isVeg": True, "inStock": 1}]}
        for i in self.items:
            self.menus.setdefault(i["restaurant_id"], []).append(
                {"id": i["menu_item_id"], "name": i["name"], "price": i["price"], "isVeg": i["isVeg"],
                 "inStock": i["inStock"]})

    async def call(self, name, **kw):
        check_allowed(name)
        self.calls.append(name)
        if name == self.fail_on:
            raise RuntimeError("boom")
        if name == "search_menu":
            return {"items": self.items, "hasMore": False}
        if name == "search_restaurants":
            return {"restaurants": self.restaurants, "hasMore": False}
        if name == "get_restaurant_menu":
            rid = kw["restaurantId"]
            names = {i["restaurant_id"]: i["restaurant_name"] for i in self.items}
            return {"restaurant": {"id": rid, "name": names.get(rid, "Late Night Rolls"), "isOpen": rid not in self.closed},
                    "categories": [{"title": "All", "items": [
                        {**d, "inStock": 0 if d["id"] in self.sold_out else d["inStock"]}
                        for d in self.menus.get(rid, [])]}]}
        if name == "update_food_cart":
            self.added, self.applied = kw["cartItems"], None
            for d in self.menus.get(kw["restaurantId"], []):
                self.price.setdefault(d["id"], d["price"])
            return {"statusMessage": "CART_UPDATED_SUCCESSFULLY"}
        if name == "fetch_food_coupons":
            return {"coupon_sections": [{"title": "Offers", "coupons": [
                {"coupon_code": c, "discount_amount": d, "is_applicable": ok} for c, d, ok in self.coupons]}]}
        if name == "apply_food_coupon":
            if kw["couponCode"] in self.refuse:
                raise RuntimeError("apply_food_coupon failed: not applicable")
            self.applied = kw["couponCode"]
            return {"statusMessage": "COUPON_APPLIED"}
        if name == "get_food_cart":
            if not self.added:
                return {"data": {"items": self.cart}} if self.cart else EMPTY_CART
            lines = []
            for i in self.added:
                mid = str(i["menu_item_id"])
                unit = self.price[mid] + self.price_bump.get(mid, 0)
                lines.append({"menu_item_id": int(mid) if mid.isdigit() else mid, "name": mid, "quantity": i["quantity"],
                              "final_price": unit * i["quantity"], "in_stock": 0 if mid in self.sold_out else 1})
            item_total = sum(l["final_price"] for l in lines)
            taxes = round(item_total * 0.05 + 17.98, 2)
            disc = next((d for c, d, _ in self.coupons if c == self.applied), 0)
            to_pay = int(item_total + taxes + self.delivery - disc + 0.5)
            return {"data": {"items": lines, "pricing": {"item_total": item_total, "delivery_charge": self.delivery,
                                                         "taxes_and_charges": taxes, "to_pay": to_pay},
                             "offers": {"coupon_applied": self.applied, "coupon_discount": disc}}}
        if name == "flush_food_cart":
            self.added, self.applied = None, None
            return {"statusMessage": "CART_DELETED_SUCCESSFULLY"}
        if name == "get_addresses":
            return ADDRESSES
        raise AssertionError(name)
