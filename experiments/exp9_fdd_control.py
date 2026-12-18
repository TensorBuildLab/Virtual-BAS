"""Experiment 4 control - the AHU FDD benchmark with ideal and with realistic sensors, on replicate seeds.

The benchmark of exp3_fdd_benchmark.py (random AHU faults, training April to June, test July and August) is generated
for several seed pairs in two outer spaces that share the fault schedule of each seed:

    realistic   sensor realism 1 (installation errors, noise, drift, data loss)
    ideal       sensor realism 0 (the injected sensor faults remain; everything else is exact)

The same random-forest pipeline is then trained and tested within each outer space and across them
(trained on ideal data, tested on realistic data: a method developed on idealized simulation data and applied to BAS data).

    python experiments/exp9_fdd_control.py [--seeds 5] [--workers 4]
"""
import argparse
import json
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments"))

CASES = {"realistic": 1.0, "ideal": 0.0}
PERIODS = {"train": ("2023-04-03", "2023-06-25", 101), "test": ("2023-07-03", "2023-08-27", 202)}


def generate(case, k, part, out_root, rate):
    from exp3_fdd_benchmark import AHU_MENU
    from virtualbas.core import VirtualBAS
    from virtualbas.realworld.random_faults import RandomInjector
    out = Path(out_root) / case / f"s{k}" / part
    if (out / "DONE").exists():
        return case, k, part
    start, end, seed0 = PERIODS[part]
    seed = seed0 + 10 * k
    sc = {"start": start, "end": end, "seed": seed, "realism": CASES[case], "occupancy": {"stochastic": True}}
    v = VirtualBAS(ROOT / "buildings/large_office", out_dir=out, scenario=sc, speed="max")
    v.random = RandomInjector(rate_per_week=rate, menu=AHU_MENU, seed=seed)
    v.run()
    (out / "DONE").write_text("ok")
    return case, k, part


def evaluate(tr, te):
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.metrics import f1_score
    tr, te = tr.copy(), te.copy()
    feats = [c for c in tr.columns if c not in ("ahu", "label")]
    med = tr[feats].median()
    tr[feats] = tr[feats].fillna(med)
    te[feats] = te[feats].fillna(med)
    res = {}
    for task in ("detection", "diagnosis"):
        ytr = tr["label"] if task == "diagnosis" else (tr["label"] != "normal").astype(int)
        yte = te["label"] if task == "diagnosis" else (te["label"] != "normal").astype(int)
        clf = RandomForestClassifier(n_estimators=400, min_samples_leaf=2, class_weight="balanced", random_state=0, n_jobs=4)
        clf.fit(tr[feats], ytr)
        p = clf.predict(te[feats])
        res[task + "_macro_f1"] = float(f1_score(yte, p, average="macro"))               # as in exp3 (all classes seen)
        present = sorted(set(yte), key=str)
        res[task + "_macro_f1_present"] = float(f1_score(yte, p, average="macro", labels=present, zero_division=0))
        if task == "diagnosis":
            per = f1_score(yte, p, average=None, labels=present, zero_division=0)
            res["diagnosis_f1_per_class"] = dict(zip(map(str, present), map(float, per)))
    res["n_train"], res["n_test"] = int(len(tr)), int(len(te))
    res["test_classes"] = sorted(map(str, set(te["label"])))
    res["train_classes"] = sorted(map(str, set(tr["label"])))
    res["label_counts_test"] = {str(a): int(b) for a, b in te["label"].value_counts().items()}
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "results/exp9_fdd_control"))
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--rate", type=float, default=3.0)
    ap.add_argument("--keep", action="store_true", help="keep the raw datasets of all seeds (default: seed 0 only)")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    jobs = [(c, k, p) for k in range(a.seeds) for c in CASES for p in PERIODS]
    # one EnergyPlus run per worker process: long-lived workers exhausted memory in earlier replicate runs
    with ProcessPoolExecutor(max_workers=a.workers, max_tasks_per_child=1) as ex:
        futs = [ex.submit(generate, c, k, p, a.out, a.rate) for c, k, p in jobs]
        for n, f in enumerate(as_completed(futs), 1):
            print(f"run {n}/{len(jobs)} done:", *f.result(), flush=True)

    from exp3_fdd_benchmark import build_xy
    from virtualbas.bas.historian import load_dataset
    rows = []
    for k in range(a.seeds):
        xy = {(c, p): build_xy(load_dataset(out / c / f"s{k}" / p)) for c in CASES for p in PERIODS}
        same_labels = bool((xy[("realistic", "test")]["label"].value_counts().sort_index()
                            .equals(xy[("ideal", "test")]["label"].value_counts().sort_index())))
        for name, ctr, cte in (("realistic", "realistic", "realistic"), ("ideal", "ideal", "ideal"),
                               ("ideal_to_realistic", "ideal", "realistic")):
            r = evaluate(xy[(ctr, "train")], xy[(cte, "test")])
            r.update(seed_pair=k, case=name, same_fault_labels=same_labels)
            rows.append(r)
            print(k, name, {m: round(v, 3) for m, v in r.items() if isinstance(v, float)}, flush=True)
    stats = {}
    for name in ("realistic", "ideal", "ideal_to_realistic"):
        for m in ("detection_macro_f1", "detection_macro_f1_present", "diagnosis_macro_f1", "diagnosis_macro_f1_present"):
            x = np.array([r[m] for r in rows if r["case"] == name])
            stats[f"{name}/{m}"] = {"n": int(len(x)), "mean": float(x.mean()), "sd": float(x.std(ddof=1)) if len(x) > 1 else 0.0,
                                    "min": float(x.min()), "max": float(x.max())}
    for m in ("detection_macro_f1_present", "diagnosis_macro_f1_present"):
        for b in ("realistic", "ideal_to_realistic"):
            d = np.array([next(r[m] for r in rows if r["case"] == "ideal" and r["seed_pair"] == k)
                          - next(r[m] for r in rows if r["case"] == b and r["seed_pair"] == k) for k in range(a.seeds)])
            stats[f"ideal_minus_{b}/{m}"] = {"n": int(len(d)), "mean": float(d.mean()), "sd": float(d.std(ddof=1)) if len(d) > 1 else 0.0,
                                             "min": float(d.min()), "max": float(d.max())}
    (out / "summary.json").write_text(json.dumps({"seeds": a.seeds, "rows": rows, "stats": stats}, indent=1))
    print(json.dumps(stats, indent=1))
    if not a.keep:
        for k in range(1, a.seeds):
            for c in CASES:
                shutil.rmtree(out / c / f"s{k}", ignore_errors=True)


if __name__ == "__main__":
    main()
