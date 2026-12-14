"""Fee analysis for the pitch: what's inside Swiggy's "taxes and charges", and what a group saves.

python -m src.analyze_fees [--dish-price 100]
Reads data/cart_samples.jsonl. Components are inferred (fee model C fitted on the samples):
Swiggy's bill only gives the total.
"""
import argparse
import statistics
from pathlib import Path

from .budget_engine import DEFAULT_TAX_MODEL, estimate_taxes, fit_tax_model, packaging_for, packaging_label
from .planner import SAMPLES_PATH, load_samples


def components_table(rows: list, model: dict) -> list:
    lines = [f"{'restaurant':<12}{'people':>7}{'food':>9}{'GST 5%':>9}{'platform':>10}{'packaging':>11}"
             f"{'unexpl.':>9}{'taxes':>9}{'delivery':>10}{'to pay':>9}"]
    for r in rows:
        rid, food, n = r.get("restaurant_id"), r["item_total"], r.get("item_count", 1)
        gst = food * model["gst_rate"]
        pack = packaging_for(model, rid, n)
        other = r["taxes_and_charges"] - estimate_taxes(food, model, rid, n)
        other = round(other, 2) + 0.0  # no "-0.00"
        lines.append(f"{rid or '?':<12}{r.get('people', '?'):>7}{food:>9.2f}{gst:>9.2f}"
                     f"{model['platform_fee']:>10.2f}{pack:>11.2f}{other:>9.2f}"
                     f"{r['taxes_and_charges']:>9.2f}{r.get('delivery', 0):>10.2f}{r['to_pay']:>9.2f}")
    return lines


def packaging_lines(rows: list, model: dict) -> list:
    """One line per restaurant: fitted packaging and the item counts it was fitted on."""
    lines = []
    for rid, entry in model["packaging"].items():
        counts = sorted({r["item_count"] for r in rows if r.get("restaurant_id") == rid and "item_count" in r})
        lines.append(f"{rid:<12}{packaging_label(entry):<20}item counts seen: "
                     + (", ".join(map(str, counts)) or "?"))
    lines.append(f"{'unseen':<12}{packaging_label(packaging_for(model, 'unseen')):<20}"
                 "median of known restaurants (1-item cart)")
    return lines


def party_table(rows: list) -> list:
    """Measured: fees per person grouped by party size (rows from before `people` was logged: '?')."""
    groups = {}
    for r in rows:
        groups.setdefault(r.get("people"), []).append(r)
    lines = [f"{'party':>6}{'carts':>7}{'avg food':>10}{'avg fees':>10}{'fees/person':>13}{'fees % food':>13}"]
    for n in sorted(groups, key=lambda k: (k is None, k or 0)):
        g = groups[n]
        fees = [r["to_pay"] - r["item_total"] for r in g]
        food = [r["item_total"] for r in g]
        per = f"{statistics.mean(fees) / n:.2f}" if n else "?"
        lines.append(f"{n or '?':>6}{len(g):>7}{statistics.mean(food):>10.2f}{statistics.mean(fees):>10.2f}"
                     f"{per:>13}{100 * sum(fees) / sum(food):>12.1f}%")
    return lines


def projection_table(model: dict, dish_price: float, max_people: int = 6) -> list:
    """Modelled: n people each ordering one dish at dish_price from a no-packaging kitchen."""
    lines = [f"{'party':>6}{'food':>8}{'fees':>8}{'fees/person':>13}{'saved/person vs solo':>22}"]
    solo = None
    for n in range(1, max_people + 1):
        food = n * dish_price
        fees = estimate_taxes(food, {**model, "packaging": {}})
        per = fees / n
        solo = per if solo is None else solo
        lines.append(f"{n:>6}{food:>8.0f}{fees:>8.2f}{per:>13.2f}{solo - per:>22.2f}")
    return lines


def main(argv=None, samples_path: Path = SAMPLES_PATH, out=print):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dish-price", type=float, default=100.0, help="per-person dish price for the projection")
    a = ap.parse_args(argv)
    rows = load_samples(samples_path)
    if not rows:
        out(f"No samples yet at {samples_path}. Run plan_meal first.")
        return None
    model = {**DEFAULT_TAX_MODEL, **fit_tax_model(rows)}

    out(f"Bill components ({len(rows)} real carts; split inferred, totals are Swiggy's)")
    out(f"Fitted: GST {model['gst_rate']:.0%} of food + platform ₹{model['platform_fee']:.2f}/order"
        " + packaging by restaurant:\n")
    for line in packaging_lines(rows, model):
        out("  " + line)
    out("")
    for line in components_table(rows, model):
        out("  " + line)
    out("\nFees per person by party size (measured: to pay - food)\n")
    for line in party_table(rows):
        out("  " + line)
    out(f"\nFees per person by party size (modelled, ₹{a.dish_price:.0f} dish each, no packaging)\n")
    for line in projection_table(model, a.dish_price):
        out("  " + line)
    return model


if __name__ == "__main__":
    main()
