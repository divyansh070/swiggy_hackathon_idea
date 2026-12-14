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
