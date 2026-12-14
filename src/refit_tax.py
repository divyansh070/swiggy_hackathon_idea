"""Refit fee model C from data/cart_samples.jsonl. Prints old vs new; writes only with --save.

python -m src.refit_tax [--save]
"""
import argparse
from pathlib import Path

from .budget_engine import (NUMERIC_KEYS, TAX_MODEL_PATH, estimate_taxes, fit_tax_model,
                            load_tax_model, save_tax_model)
from .plan_meal import SAMPLES_PATH, load_samples


def refit(rows: list, old: dict) -> dict:
    """Fit platform fee + packaging; GST rate, margin, delivery and small-cart settings carry over."""
    return {**old, **fit_tax_model(rows, gst_rate=old["gst_rate"])}


def leave_one_out(rows: list, old: dict) -> list:
    """Each row predicted by a model fitted without it (None if it was the only row)."""
    preds = []
    for i, r in enumerate(rows):
        others = rows[:i] + rows[i + 1:]
        preds.append(estimate_taxes(r["item_total"], refit(others, old), r.get("restaurant_id"))
                     if others else None)
    return preds


def main(argv=None, samples_path: Path = SAMPLES_PATH, model_path: Path = TAX_MODEL_PATH, out=print):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--save", action="store_true", help="write the new model to data/tax_model.json")
    a = ap.parse_args(argv)

    rows = load_samples(samples_path)
    if not rows:
        out(f"No samples yet at {samples_path}. Run plan_meal first.")
        return None
    old = load_tax_model(model_path)
    new = refit(rows, old)
    loo = leave_one_out(rows, old)

    out(f"{len(rows)} cart samples\n")
    for k in NUMERIC_KEYS:
        out(f"  {k:<17} {old[k]:>9.4f} -> {new[k]:.4f}")
    for rid in sorted(set(old["packaging"]) | set(new["packaging"])):
        was, now = old["packaging"].get(rid), new["packaging"].get(rid)
        fmt = lambda v: "-" if v is None else f"{v:.2f}"  # noqa: E731
        out(f"  packaging[{rid}] {fmt(was):>9} -> {fmt(now)}")

    out(f"\n  {'row':<4}{'restaurant':<12}{'item':>8}{'real':>8}{'old':>16}{'new':>16}{'leave-one-out':>18}")
    errs = {"old": [], "new": [], "loo": []}
    for i, (r, lo) in enumerate(zip(rows, loo), 1):
        real, rid = r["taxes_and_charges"], r.get("restaurant_id")
        cells = []
        for name, pred in (("old", estimate_taxes(r["item_total"], old, rid)),
                           ("new", estimate_taxes(r["item_total"], new, rid)), ("loo", lo)):
            if pred is None:
                cells.append(f"{'-':>16}")
                continue
            errs[name].append(abs(pred - real))
            cells.append(f"{pred:>8.2f} ({round(pred - real, 2) + 0.0:+6.2f})")
        out(f"  {i:<4}{rid or '?':<12}{r['item_total']:>8.2f}{real:>8.2f}" + "".join(cells))
    out("\n  mean abs error: " + ", ".join(
        f"{k} ₹{sum(v) / len(v):.2f}" for k, v in errs.items() if v))
    out("  (leave-one-out: a restaurant seen only once is predicted as unknown, i.e. max packaging)")

    if a.save:
        save_tax_model(new, model_path)
        out(f"\nSaved to {model_path}")
    else:
        out("\nNot saved. Rerun with --save to write it.")
    return new


if __name__ == "__main__":
    main()
