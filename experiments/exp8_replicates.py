"""Experiment 8 (supplement) - replicates and verification of the set-point translation.

Three parts, all on the large office and all as paired runs (a faulted run and its fault-free twin share the seed, so
they share every random stream; differences are attributable to the injected fault):

  drift        the thermostat drift of Experiment 2 repeated with N seeds (sensor error, air-flow and HVAC-electricity
               change)
  translation  three sensor faults on loops that EnergyPlus solves internally (supply-air temperature bias, chilled-water
               supply temperature bias, air-flow gain error): the true value must settle at x* = (r - b) / (1 + g)
  ai           the supervisory controller of Experiment 5 repeated with N seeds in three outer spaces

    python experiments/exp8_replicates.py --part drift,translation,ai --seeds 10 --workers 6

Each run is recorded, reduced to a few numbers and deleted, so the experiment needs little disk space.
"""
import argparse
import json
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments"))

WEEK = ("2023-07-10", "2023-07-16")
FAULT_START = "2023-07-11T00:00:00"
SCEN = {
    "none": None,
    "drift": {"type": "sensor_drift", "target": "ZN-Core_mid/ZN-T", "start": FAULT_START,
              "params": {"rate_per_day": 0.5, "max_abs": 4}},
    "sat_bias": {"type": "sensor_bias", "target": "AHU-2/SA-T", "start": FAULT_START, "params": {"bias": 2.0}},
    "chw_bias": {"type": "sensor_bias", "target": "CHW-SYS/CHW-ST", "start": FAULT_START, "params": {"bias": -1.5}},
    "flow_gain": {"type": "sensor_gain", "target": "VAV-Core_mid/DA-F", "start": FAULT_START, "params": {"gain": 0.3}},
}
KEEP = ["ZN-Core_mid/ZN-T", "VAV-Core_mid/DA-F", "AHU-2/SA-T", "CHW-SYS/CHW-ST", "MTR/HVAC-ELEC-KW",
        "AHU-2/CCV-POS", "VAV-Core_mid/DMPR-POS", "CH-1/PLR", "CH-2/PLR"]
KEEP_CMD = ["ZN-Core_mid/OCC-MODE", "ZN-Core_mid/CLG-SP", "VAV-Core_mid/DA-F-SP", "AHU-2/SA-T-SP", "CHW-SYS/CHW-ST-SP",
            "AHU-2/SF-CMD", "AHU-2/SF-STS"]


def run_week(args):
    """One recorded week; returns the KPIs and the few series needed for the metrics (as lists)."""
    seed, name = args
    from virtualbas.bas.historian import load_dataset
    from virtualbas.core import VirtualBAS
    sc = {"start": WEEK[0], "end": WEEK[1], "seed": seed, "realism": 1.0, "occupancy": {"stochastic": True}}
    if SCEN[name]:
        sc["injections"] = [SCEN[name]]
    tmp = Path(tempfile.mkdtemp(prefix="vbas_rep_"))
    try:
        v = VirtualBAS(ROOT / "buildings/large_office", out_dir=tmp, scenario=sc, speed="max")
        res = v.run()
        d = load_dataset(tmp)
        out = {"seed": seed, "scenario": name, "kpi": res["kpi"], "error": res["error"], "time": [str(t) for t in d["truth"].index]}
        for p in KEEP:
            out["truth:" + p] = d["truth"][p].astype(float).round(4).tolist() if p in d["truth"] else None
            out["obs:" + p] = d["observed"][p].astype(float).round(4).tolist() if p in d["observed"] else None
        for p in KEEP_CMD:
            if p in d["commands"]:
                out["cmd:" + p] = d["commands"][p].astype(float).round(4).tolist()
        inst = json.loads((tmp / "sensors.json").read_text())
        out["install"] = {p: inst[p] for p in ("AHU-2/SA-T", "CHW-SYS/CHW-ST", "VAV-Core_mid/DA-F", "ZN-Core_mid/ZN-T")}
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _a(run, key):
    v = run.get(key)
    return None if v is None else np.array(v, dtype=float)


def drift_metrics(base, flt):
    err = _a(flt, "obs:ZN-Core_mid/ZN-T") - _a(flt, "truth:ZN-Core_mid/ZN-T")
    occ_b = _a(base, "cmd:ZN-Core_mid/OCC-MODE") > 0.5
    occ_f = _a(flt, "cmd:ZN-Core_mid/OCC-MODE") > 0.5
    fb = np.nanmean(_a(base, "truth:VAV-Core_mid/DA-F")[occ_b])
    ff = np.nanmean(_a(flt, "truth:VAV-Core_mid/DA-F")[occ_f])
    hb, hf = np.nanmean(_a(base, "truth:MTR/HVAC-ELEC-KW")), np.nanmean(_a(flt, "truth:MTR/HVAC-ELEC-KW"))
    sp = _a(flt, "cmd:ZN-Core_mid/CLG-SP")
    obs = _a(flt, "obs:ZN-Core_mid/ZN-T")
    last = slice(-288, None)
    t = np.array(flt["time"], dtype="datetime64[s]")
    occ_after = occ_f & (t >= np.datetime64(FAULT_START))
    tru = _a(flt, "truth:ZN-Core_mid/ZN-T")
    return {"sensor_error_last_day_K": float(np.nanmean(err[last])),
            "flow_change_occupied_pct": float((ff / fb - 1) * 100),
            "hvac_elec_change_pct": float((hf / hb - 1) * 100),
            "obs_minus_setpoint_occupied_K": float(np.nanmean((obs - sp)[occ_after])),
            "true_minus_setpoint_occupied_K": float(np.nanmean((tru - sp)[occ_after])),
            "comfort_kh_change": flt["kpi"]["comfort_kh"] - base["kpi"]["comfort_kh"]}


def _pct(x):
    """Position or part-load ratio as a percentage, whatever its unit (0-1 or 0-100)."""
    return x * 100.0 if np.nanmax(x) <= 1.5 else x


def translation_metrics(base, flt, kind):
    """Compare the true value under a sensor fault with the translated set point x* = (r - b)/(1 + g).

    b and g are the total deterministic sensor errors: the injected fault plus the installation bias and gain drawn
    for that sensor (the slow installation drift, below 0.01 K per week here, is neglected). A command issued at
    sample k acts during step k and is observed at sample k+1, so x(k+1) is compared with x*(r(k)).
    Used samples: from 2 h after the fault onset, loop active and actuator not saturated in the faulted run
    (fan on and valve or damper between its limits; at least one chiller on and below full load)."""
    t = np.array(flt["time"], dtype="datetime64[s]")
    after = t >= np.datetime64(FAULT_START) + np.timedelta64(2, "h")
    if kind == "sat_bias":
        pid, spid, b_f, g_f = "AHU-2/SA-T", "AHU-2/SA-T-SP", 2.0, 0.0
        pos = _pct(_a(flt, "truth:AHU-2/CCV-POS"))
        active = (_a(flt, "cmd:AHU-2/SF-CMD") > 0.5) & (pos > 2) & (pos < 98)
    elif kind == "chw_bias":
        pid, spid, b_f, g_f = "CHW-SYS/CHW-ST", "CHW-SYS/CHW-ST-SP", -1.5, 0.0
        plr = np.nanmax(np.vstack([_pct(_a(flt, "truth:CH-1/PLR")), _pct(_a(flt, "truth:CH-2/PLR"))]), axis=0)
        active = (plr > 5) & (plr < 98)
    else:
        pid, spid, b_f, g_f = "VAV-Core_mid/DA-F", "VAV-Core_mid/DA-F-SP", 0.0, 0.3
        pos = _pct(_a(flt, "truth:VAV-Core_mid/DMPR-POS"))
        active = (_a(flt, "cmd:AHU-2/SF-CMD") > 0.5) & (pos > 2) & (pos < 98) & (_a(flt, "cmd:" + spid) > 1.0)
    inst = flt["install"][pid]
    b, g = b_f + inst["bias"], g_f + inst["gain"]
    r, x, y = _a(flt, "cmd:" + spid), _a(flt, "truth:" + pid), _a(flt, "obs:" + pid)
    ok = after & active & np.isfinite(x) & np.isfinite(r)
    k = np.where(ok[:-1] & ok[1:])[0]                       # sample k and k+1 both usable
    x_star = (r[k] - b) / (1 + g)
    resid = x[k + 1] - x_star
    out = {"n_samples": int(len(k)), "fault_bias": b_f, "fault_gain": g_f, "install_bias": inst["bias"], "install_gain": inst["gain"],
           "setpoint_mean": float(np.nanmean(r[k])),
           "expected_true_minus_setpoint": float(np.nanmean(x_star - r[k])),
           "true_minus_setpoint_mean": float(np.nanmean(x[k + 1] - r[k])),
           "obs_minus_setpoint_mean": float(np.nanmean(y[k + 1] - r[k])),
           "obs_minus_setpoint_abs_mean": float(np.nanmean(np.abs(y[k + 1] - r[k]))),
           "residual_mean": float(np.nanmean(resid)), "residual_abs_mean": float(np.nanmean(np.abs(resid))),
           "residual_p95_abs": float(np.nanpercentile(np.abs(resid), 95))}
    if g_f:
        # Air-flow loop. Two properties of the emulator are separated from the translation itself:
        # (1) the terminal cannot deliver less than its design minimum flow, so only samples with x* above it count;
        # (2) the delivered volume flow is a constant fraction c of the commanded one (flow fraction defined at design
        #     air density), in the fault-free twin as well. c is estimated from the twin and the faulted run separately.
        vmin = float(np.nanmin(r[r > 1.0]))
        gi = inst["gain"]

        def scale(run, g_tot):
            rr, xx = _a(run, "cmd:" + spid), _a(run, "truth:" + pid)
            fan = _a(run, "cmd:AHU-2/SF-CMD") > 0.5
            xs = rr / (1 + g_tot)
            kk = np.where(after[:-1] & fan[:-1] & fan[1:] & (xs[:-1] > 1.02 * vmin) & np.isfinite(xx[1:]))[0]
            ratio = xx[kk + 1] / xs[kk]
            return float(np.nanmean(ratio)), float(np.nanstd(ratio)), int(len(kk))
        c_f, sd_f, n_f = scale(flt, g)
        c_b, sd_b, n_b = scale(base, gi)
        out.update({"n_samples": n_f, "n_samples_twin": n_b, "scale_faulted": c_f, "scale_faulted_sd": sd_f,
                    "scale_twin": c_b, "scale_twin_sd": sd_b,
                    "scale_ratio_faulted_over_twin": c_f / c_b,
                    "expected_true_over_setpoint": float(1 / (1 + g)),
                    "true_over_setpoint_corrected": float(c_f / c_b / (1 + g)),
                    "residual_rel_pct": float((c_f / c_b - 1) * 100)})
    return out


def run_ai(args):
    seed, season, case, use_agent, cache = args
    cfile = Path(cache) / f"{seed}_{season}_{case}_{int(use_agent)}.json"
    if cfile.exists():                                   # finished in an earlier (interrupted) call
        return json.loads(cfile.read_text())
    import exp6_ai_agents as e6
    from virtualbas.ai.gym_env import VirtualBASEnv
    start, end = {"shoulder": ("2023-05-15", "2023-05-28"), "summer": ("2023-07-10", "2023-07-23")}[season]
    sc = {"start": start, "end": end, "seed": seed, "occupancy": {"stochastic": True}, "realism": 0.0 if case == "ideal" else 1.0}
    if case == "oat_bias":
        sc["injections"] = [{"type": "sensor_bias", "target": "WX/OA-T", "start": start, "params": {"bias": 4.0}}]
    env = VirtualBASEnv(ROOT / "buildings/large_office", scenario=sc, decision_steps=3)
    obs, info = env.reset(seed=seed)
    while True:
        a = e6.sat_reset_policy(env.obs_points, obs) if use_agent else None
        if a is None:
            a = np.array([12.8] * 4 + [6.7], dtype=np.float32)
        obs, r, term, trunc, info = env.step(a)
        if term:
            break
    kpi = dict(env.vbas.kpi) if env.vbas else {}
    env.close()
    out = {"seed": seed, "season": season, "case": case, "agent": use_agent, "kpi": kpi}
    cfile.write_text(json.dumps(out))
    return out


def stats(x):
    x = np.array([v for v in x if v is not None], dtype=float)
    if not len(x):
        return {"n": 0}
    return {"n": int(len(x)), "mean": float(x.mean()), "sd": float(x.std(ddof=1)) if len(x) > 1 else 0.0,
            "min": float(x.min()), "max": float(x.max())}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "results/exp8_replicates"))
    ap.add_argument("--part", default="drift,translation,ai")
    ap.add_argument("--seeds", type=int, default=10, help="number of seeds; the first is the seed used in the paper")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    parts = a.part.split(",")
    summary = json.loads((out / "summary.json").read_text()) if (out / "summary.json").exists() else {}

    if "drift" in parts or "translation" in parts:
        seeds = [11] + [100 + k for k in range(1, a.seeds)]          # 11 = seed of Experiments 2 and 3
        names = ["none"] + (["drift"] if "drift" in parts else []) + (["sat_bias", "chw_bias", "flow_gain"] if "translation" in parts else [])
        jobs = [(s, n) for s in seeds for n in names]
        with ProcessPoolExecutor(max_workers=a.workers) as ex:
            runs = {(r["seed"], r["scenario"]): r for r in ex.map(run_week, jobs)}
        if "drift" in parts:
            rows = [dict(seed=s, **drift_metrics(runs[(s, "none")], runs[(s, "drift")])) for s in seeds]
            summary["drift"] = {"rows": rows, "stats": {k: stats([r[k] for r in rows]) for k in rows[0] if k != "seed"}}
        if "translation" in parts:
            summary["translation"] = {}
            for kind in ("sat_bias", "chw_bias", "flow_gain"):
                rows = [dict(seed=s, **translation_metrics(runs[(s, "none")], runs[(s, kind)], kind)) for s in seeds]
                keys = [k for k in rows[0] if k != "seed"]
                summary["translation"][kind] = {"rows": rows, "stats": {k: stats([r[k] for r in rows]) for k in keys}}
        (out / "summary.json").write_text(json.dumps(summary, indent=1))

    if "ai" in parts:
        seeds = [21] + [200 + k for k in range(1, a.seeds)]          # 21 = seed of Experiment 5
        cache = out / "ai_cache"
        cache.mkdir(exist_ok=True)
        jobs = [(s, season, case, ag, str(cache)) for s in seeds for season in ("shoulder", "summer")
                for case in ("ideal", "realistic", "oat_bias") for ag in (False, True)]
        # one fresh process per run: EnergyPlus states are not fully released inside a process, and with many
        # runs per worker the memory use grows until the engine fails
        with ProcessPoolExecutor(max_workers=a.workers, max_tasks_per_child=1) as ex:
            res = list(ex.map(run_ai, jobs))
        (out / "ai_runs.json").write_text(json.dumps(res, indent=1))
        idx = {(r["seed"], r["season"], r["case"], r["agent"]): r["kpi"] for r in res}
        rows = []
        for s in seeds:
            for season in ("shoulder", "summer"):
                for case in ("ideal", "realistic", "oat_bias"):
                    n, g = idx[(s, season, case, False)], idx[(s, season, case, True)]
                    rows.append({"seed": s, "season": season, "case": case,
                                 "elec_saving_pct": (n["elec_kwh"] - g["elec_kwh"]) / n["elec_kwh"] * 100,
                                 "gas_increase_mwh": (g["gas_kwh"] - n["gas_kwh"]) / 1000,
                                 "site_energy_change_pct": ((g["elec_kwh"] + g["gas_kwh"]) - (n["elec_kwh"] + n["gas_kwh"]))
                                 / (n["elec_kwh"] + n["gas_kwh"]) * 100,
                                 "comfort_kh_change": g["comfort_kh"] - n["comfort_kh"]})
        st = {}
        for season in ("shoulder", "summer"):
            for case in ("ideal", "realistic", "oat_bias"):
                sel = [r for r in rows if r["season"] == season and r["case"] == case]
                st[f"{season}/{case}"] = {k: stats([r[k] for r in sel]) for k in sel[0] if k not in ("seed", "season", "case")}
        # paired difference realistic vs biased sensor (same seed)
        for season in ("shoulder", "summer"):
            d = [next(r["elec_saving_pct"] for r in rows if r["seed"] == s and r["season"] == season and r["case"] == "realistic")
                 - next(r["elec_saving_pct"] for r in rows if r["seed"] == s and r["season"] == season and r["case"] == "oat_bias")
                 for s in seeds]
            st[f"{season}/realistic_minus_bias_elec_saving_pct"] = stats(d)
        summary["ai"] = {"rows": rows, "stats": st}
        (out / "summary.json").write_text(json.dumps(summary, indent=1))

    for part, v in summary.items():
        print("==", part)
        if part == "translation":
            for kind, vv in v.items():
                print("  ", kind, {k: (round(s["mean"], 4), round(s["sd"], 4)) for k, s in vv["stats"].items()})
        else:
            for k, s in v["stats"].items():
                print("  ", k, s if "mean" in s else {kk: (round(ss["mean"], 3), round(ss["sd"], 3)) for kk, ss in s.items()})


if __name__ == "__main__":
    main()
