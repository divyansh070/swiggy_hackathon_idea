"""Refit the tax model from data/cart_samples.jsonl. Prints old vs new; writes only with --save.

python -m src.refit_tax [--save]
"""
import argparse
import json
from pathlib import Path

from .budget_engine import TAX_MODEL_PATH, fit_tax_model, load_tax_model, save_tax_model
from .plan_meal import SAMPLES_PATH

MARGIN = 0.1


def main(argv=None, samples_path: Path = SAMPLES_PATH, model_path: Path = TAX_MODEL_PATH, out=print):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--save", action="store_true", help="write the new model to data/tax_model.json")
    a = ap.parse_args(argv)

    if not Path(samples_path).exists():
        out(f"No samples yet at {samples_path}. Run plan_meal first.")
        return None
    rows = [json.loads(line) for line in Path(samples_path).read_text().splitlines() if line.strip()]
    old = load_tax_model(model_path)
    new = {**fit_tax_model([(r["item_total"], r["taxes_and_charges"]) for r in rows]), "margin": MARGIN}

    out(f"{len(rows)} cart samples")
    for k in ("tax_ratio", "fixed_fee", "margin"):
        out(f"  {k:<10} {old[k]:>10.4f} -> {new[k]:.4f}")
    for r in rows:
        def pred(m):
            return r["item_total"] * m["tax_ratio"] + m["fixed_fee"]
        out(f"  item ₹{r['item_total']:>7.2f}: taxes ₹{r['taxes_and_charges']:.2f},"
            f" old predicts ₹{pred(old):.2f}, new ₹{pred(new):.2f}")
    if a.save:
        save_tax_model(new, model_path)
        out(f"Saved to {model_path}")
    else:
        out("Not saved. Rerun with --save to write it.")
    return new


if __name__ == "__main__":
    main()
