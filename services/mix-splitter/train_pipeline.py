"""Train DJ transition weights from timestamped tracklists in SetCast DB.

Workflow (runs cleanly inside ``mix-splitter-test`` with zero extra pip deps):
  1. Export matched manifest from ``setcast`` DB + ``/mnt/teldrive-music/sets``:
       python3 services/mix-splitter/train_pipeline.py match --out /tmp/manifest.json
  2. Extract compact ~1s separated feature CSVs (resumable, single decode pass):
       docker exec -i mix-splitter-test python3 /app/train_pipeline.py extract \\
         --manifest /data/mix-train/manifest.json --dataset-dir /data/mix-train/features
  3. Cross-validate (GroupKFold by mix) and save ``/data/trained_weights.json``:
       docker exec -i mix-splitter-test python3 /app/train_pipeline.py train \\
         --dataset-dir /data/mix-train/features --out /data/trained_weights.json
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import math
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import numpy as np  # type: ignore

    _HAS_NUMPY = True
except Exception:  # pragma: no cover
    np = None  # type: ignore
    _HAS_NUMPY = False


def _load_splitter():
    here = Path(__file__).resolve().parent / "splitter.py"
    spec = importlib.util.spec_from_file_location("mix_splitter_train_ref", here)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load splitter.py from {here}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mix_splitter_train_ref"] = mod
    spec.loader.exec_module(mod)
    return mod


ms = _load_splitter()

_STOP_WORDS = {
    "mp3", "the", "and", "in", "at", "of", "mix", "radio", "podcast",
    "show", "live", "sets", "arcton", "episode", "ep", "dj", "feat", "ft",
}
_TOK_RE = re.compile(r"[^a-z0-9]+")

CSV_COLUMNS = [
    "t_sec",
    "sub_bass",
    "mid",
    "high",
    "z_mfcc",
    "z_chroma",
    "z_spec",
    "z_bass",
    "z_perc",
    "perc_s3",
    "perc_s5",
    "sub_min5",
    "sub_avg5",
    "bd_mask",
    "z_high",
    "is_trans",
]


def _norm_tokens(text: str) -> set[str]:
    low = _TOK_RE.sub(" ", (text or "").lower())
    return {t for t in low.split() if len(t) > 1 and t not in _STOP_WORDS}


def genre_to_profile(genres: str) -> str:
    """Map 1001Tracklists genre string into one of the splitter profiles."""
    g = (genres or "").lower()
    if any(k in g for k in ("drum & bass", "dnb", "dubstep", "trap", "break", "uk garage", "bassline", "jungle")):
        return "bass_breaks"
    if any(k in g for k in ("techno", "psy-trance", "goa", "minimal", "hardstyle", "melodic house/techno")):
        return "techno_long"
    if any(k in g for k in ("house", "trance", "progressive", "afro house", "indie dance", "electro", "dance", "mainstage")):
        return "four_on_floor"
    return "auto"


def _fetch_db_candidates(container: str = "setcast", db_path: str | None = None) -> list[dict[str, Any]]:
    py_code = (
        "import json, sqlite3; "
        "p=%r; "
        "con=sqlite3.connect(f'file:{p}?mode=ro', uri=True); "
        "m={r[0]:r[1] for r in con.execute('SELECT tracklist_id, cue_status FROM cue_points').fetchall()}; "
        "out=[]; "
        "[out.append({"
        "'tid':tid,"
        "'title':str((d:=json.loads(dj or '{}')).get('title') or ''),"
        "'setTitle':str(d.get('setTitle') or ''),"
        "'genres':str(d.get('genres') or ''),"
        "'cues':[int(t['cueSeconds']) for t in (d.get('tracks') or []) if isinstance(t,dict) and isinstance(t.get('cueSeconds'),(int,float)) and t['cueSeconds']>=0],"
        "'ntr':len(d.get('tracks') or []),"
        "'manual':tid in m"
        "}) for tid,dj in con.execute('SELECT tracklist_id,data FROM tracklist_cache').fetchall()]; "
        "print(json.dumps([x for x in out if len(x['cues'])>=5]))"
    )
    if db_path:
        raw = subprocess.check_output([sys.executable, "-c", py_code % db_path])
    else:
        raw = subprocess.check_output(["docker", "exec", "-i", container, "python3", "-c", py_code % "/app/data/setcast.db"])
    return json.loads(raw.decode("utf-8"))


def cmd_match(args: argparse.Namespace) -> int:
    media_root = Path(args.media_dir).resolve()
    if not media_root.exists():
        print(f"ERROR: media dir not found: {media_root}")
        return 1
    cands = _fetch_db_candidates(container=args.container, db_path=args.db)
    for c in cands:
        c["_toks"] = _norm_tokens(f"{c['title']} {c['setTitle']}")

    mp3s = sorted(media_root.rglob("*.mp3"))
    matched: list[dict[str, Any]] = []
    seen_tids: set[str] = set()
    for p in mp3s:
        mt = _norm_tokens(f"{p.parent.name} {p.stem}")
        if not mt:
            continue
        best: dict[str, Any] | None = None
        best_score = 0.0
        for c in cands:
            ct = c["_toks"]
            if not ct:
                continue
            inter = len(mt & ct)
            score = inter / max(1, min(len(mt), len(ct)))
            if score > best_score:
                best_score = score
                best = c
        if best is None or best_score < args.min_score:
            continue
        tid = best["tid"]
        if tid in seen_tids:
            continue
        cues = sorted(set(int(x) for x in best["cues"] if x >= 0))
        pos_cues = [x for x in cues if x > 0]
        if len(pos_cues) < 4:
            continue
        r60 = sum(1 for x in pos_cues if x % 60 == 0) / float(len(pos_cues))
        if not args.include_rounded and r60 >= args.max_r60:
            continue
        coverage = len(best["cues"]) / float(max(1, best["ntr"]))
        if coverage < args.min_coverage:
            continue
        seen_tids.add(tid)
        rel = str(p.relative_to(media_root))
        matched.append(
            {
                "tid": tid,
                "rel_path": rel,
                "container_path": f"{args.container_media_prefix.rstrip('/')}/{rel}",
                "title": best["title"],
                "genres": best["genres"],
                "profile": genre_to_profile(best["genres"]),
                "manual": bool(best["manual"]),
                "match_score": round(best_score, 3),
                "r60": round(r60, 3),
                "coverage": round(coverage, 3),
                "n_tracks": int(best["ntr"]),
                "cues": pos_cues,
            }
        )

    matched.sort(key=lambda x: (-int(x["manual"]), x["r60"], -x["match_score"], x["tid"]))
    if args.limit > 0:
        matched = matched[: args.limit]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(matched, ensure_ascii=False, indent=2), encoding="utf-8")

    by_prof: dict[str, int] = {}
    for m in matched:
        by_prof[m["profile"]] = by_prof.get(m["profile"], 0) + 1
    total_tr = sum(len(m["cues"]) for m in matched)
    print(f"Matched {len(matched)} clean sets ({total_tr} transitions) from {len(mp3s)} MP3s -> {out_path}")
    print("By profile:", by_prof)
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    items = json.loads(manifest_path.read_text(encoding="utf-8"))
    if args.limit > 0:
        items = items[: args.limit]

    ds_dir = Path(args.dataset_dir)
    ds_dir.mkdir(parents=True, exist_ok=True)
    media_override = Path(args.media_dir) if args.media_dir else None

    done = 0
    skipped = 0
    failed = 0
    t0 = time.monotonic()
    for idx, item in enumerate(items, start=1):
        tid = str(item["tid"])
        out_csv = ds_dir / f"{tid}.csv"
        out_meta = ds_dir / f"{tid}.meta.json"
        if out_csv.exists() and out_meta.exists() and not args.overwrite:
            skipped += 1
            continue
        audio_path = (media_override / item["rel_path"]) if media_override else Path(item["container_path"])
        if not audio_path.exists():
            print(f"[{idx}/{len(items)}] SKIP missing {audio_path}", flush=True)
            failed += 1
            continue
        try:
            dur = ms.probe_duration_sec(audio_path)
            cues = [int(c) for c in item["cues"] if 5 <= int(c) <= int(dur - 5)]
            if len(cues) < 4:
                print(f"[{idx}/{len(items)}] SKIP {tid}: <4 valid cues for dur={dur:.0f}s", flush=True)
                failed += 1
                continue
            print(f"[{idx}/{len(items)}] Extracting {tid} ({dur/60:.1f}m, {len(cues)} cues, {item['profile']}) ...", flush=True)
            s_t = time.monotonic()
            feats = ms._compute_full_mix_features(audio_path, dur)
            table, eff_step = ms.extract_1s_feature_table(feats, item["profile"])
            n = len(table["t_sec"])
            is_trans = [0] * n
            for c in cues:
                ci = int(round(c / max(1e-6, eff_step)))
                for j in range(max(0, ci - args.label_radius), min(n, ci + args.label_radius + 1)):
                    is_trans[j] = 1
            with out_csv.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(CSV_COLUMNS)
                for i in range(n):
                    row = [
                        f"{table['t_sec'][i]:.2f}",
                        *[f"{table[col][i]:.4f}" for col in CSV_COLUMNS[1:-1]],
                        str(is_trans[i]),
                    ]
                    w.writerow(row)
            meta = {
                "tid": tid,
                "title": item.get("title", ""),
                "genres": item.get("genres", ""),
                "profile": item.get("profile", "auto"),
                "duration_sec": round(dur, 2),
                "eff_step": round(eff_step, 4),
                "cues": cues,
                "n_tracks": max(len(cues) + 1, int(item.get("n_tracks") or (len(cues) + 1))),
                "manual": bool(item.get("manual")),
            }
            out_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            done += 1
            elapsed = time.monotonic() - t0
            print(f"    OK in {time.monotonic() - s_t:.1f}s ({n} rows) | total {elapsed/60:.1f}m", flush=True)
        except Exception as exc:
            failed += 1
            print(f"[{idx}/{len(items)}] FAIL {tid}: {exc}", flush=True)

    print(f"Extract done: saved={done}, skipped={skipped}, failed={failed} -> {ds_dir}", flush=True)
    return 0


def _load_dataset(
    ds_dir: Path,
    *,
    max_uniform_mae: float = 150.0,
    min_avg_dur: float = 90.0,
    max_avg_dur: float = 480.0,
    max_tail_ratio: float = 2.2,
    keep_all: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    mixes: list[dict[str, Any]] = []
    stats = {"total": 0, "dropped_tail": 0, "dropped_avg": 0, "dropped_mae": 0, "dropped_short": 0}
    for meta_path in sorted(ds_dir.glob("*.meta.json")):
        tid = meta_path.name[: -len(".meta.json")]
        csv_path = ds_dir / f"{tid}.csv"
        if not csv_path.exists():
            continue
        stats["total"] += 1
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        cues = [float(c) for c in (meta.get("cues") or [])]
        dur = float(meta.get("duration_sec") or 0.0)
        if len(cues) < 4 or dur < 120.0:
            stats["dropped_short"] += 1
            continue
        if not keep_all:
            avg_dur = dur / float(len(cues) + 1)
            tail_gap = dur - cues[-1]
            u_mae = sum(abs(avg_dur * i - c) for i, c in enumerate(cues, 1)) / len(cues)
            if avg_dur < min_avg_dur or avg_dur > max_avg_dur:
                stats["dropped_avg"] += 1
                continue
            if tail_gap > avg_dur * max_tail_ratio:
                stats["dropped_tail"] += 1
                continue
            if u_mae > max_uniform_mae:
                stats["dropped_mae"] += 1
                continue

        table: dict[str, list[float]] = {c: [] for c in CSV_COLUMNS[:-1]}
        labels: list[int] = []
        with csv_path.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                for c in CSV_COLUMNS[:-1]:
                    table[c].append(float(r[c]))
                labels.append(int(r["is_trans"]))
        if len(labels) < 60:
            stats["dropped_short"] += 1
            continue
        x_mat = ms.build_ml_feature_vectors(table)
        mixes.append(
            {
                "tid": tid,
                "profile": str(meta.get("profile") or "auto"),
                "duration_sec": float(meta.get("duration_sec") or len(labels)),
                "eff_step": float(meta.get("eff_step") or 1.0),
                "cues": cues,
                "table": table,
                "X": x_mat,
                "y": labels,
            }
        )
    return mixes, stats


def _fast_auc(scores: list[float], labels: list[int]) -> float:
    pairs = sorted(zip(scores, labels), key=lambda x: x[0])
    n_pos = sum(labels)
    n_neg = len(labels) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5
    rank_sum = 0.0
    for rank, (_, y) in enumerate(pairs, start=1):
        if y == 1:
            rank_sum += rank
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / float(n_pos * n_neg)


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(40.0, x))
        return 1.0 / (1.0 + z)
    z = math.exp(max(-40.0, x))
    return z / (1.0 + z)


def fit_logistic_regression(
    x_rows: list[list[float]],
    y_rows: list[int],
    *,
    l2: float = 2.0,
    lr: float = 0.08,
    epochs: int = 180,
) -> tuple[list[float], float]:
    """Fit class-balanced L2 logistic regression (vectorized with numpy when available)."""
    n = len(y_rows)
    if n == 0:
        return [0.0] * len(ms.ML_FEATURE_NAMES), 0.0
    d = len(x_rows[0])
    pos = sum(y_rows)
    neg = max(1, n - pos)
    pos_w = min(20.0, max(1.0, neg / float(max(1, pos))))

    if _HAS_NUMPY:
        X = np.asarray(x_rows, dtype=np.float64)
        y = np.asarray(y_rows, dtype=np.float64)
        sw = np.where(y > 0.5, pos_w, 1.0)
        sw_sum = float(np.sum(sw))
        w = np.zeros(d, dtype=np.float64)
        b = 0.0
        # Adam optimizer converges fast and reliably even with correlated audio features.
        mw = np.zeros(d, dtype=np.float64)
        vw = np.zeros(d, dtype=np.float64)
        mb = 0.0
        vb = 0.0
        beta1, beta2, eps = 0.9, 0.999, 1e-8
        for ep in range(1, epochs + 1):
            z = np.clip(X @ w + b, -30.0, 30.0)
            p = 1.0 / (1.0 + np.exp(-z))
            err = (p - y) * sw
            gw = (X.T @ err) / sw_sum + (l2 / n) * w
            gb = float(np.sum(err)) / sw_sum
            mw = beta1 * mw + (1.0 - beta1) * gw
            vw = beta2 * vw + (1.0 - beta2) * (gw * gw)
            mb = beta1 * mb + (1.0 - beta1) * gb
            vb = beta2 * vb + (1.0 - beta2) * (gb * gb)
            mwh = mw / (1.0 - beta1 ** ep)
            vwh = vw / (1.0 - beta2 ** ep)
            mbh = mb / (1.0 - beta1 ** ep)
            vbh = vb / (1.0 - beta2 ** ep)
            w -= lr * mwh / (np.sqrt(vwh) + eps)
            b -= lr * mbh / (math.sqrt(vbh) + eps)
        return [round(float(val), 6) for val in w], round(float(b), 6)

    # Pure-Python fallback (for local unit tests without numpy).
    w_py = [0.0] * d
    b_py = 0.0
    sw_sum = pos * pos_w + neg
    for _ in range(min(epochs, 80)):
        gw_py = [0.0] * d
        gb_py = 0.0
        for xr, yr in zip(x_rows, y_rows):
            z = b_py + sum(w_py[j] * xr[j] for j in range(d))
            p = _sigmoid(z)
            wt = pos_w if yr == 1 else 1.0
            err = (p - yr) * wt
            for j in range(d):
                gw_py[j] += err * xr[j]
            gb_py += err
        for j in range(d):
            gw_py[j] = gw_py[j] / sw_sum + (l2 / n) * w_py[j]
            w_py[j] -= lr * gw_py[j]
        b_py -= lr * (gb_py / sw_sum)
    return [round(val, 6) for val in w_py], round(b_py, 6)


def _heuristic_score(table: dict[str, list[float]], profile: str) -> list[float]:
    cfg = ms.PROFILES[ms.normalize_profile(profile)]
    w_mc = float(cfg.get("dp_w_mfcc_chroma", cfg["w_mfcc_chroma"]))
    w_sp = float(cfg.get("dp_w_spectral", cfg["w_spectral"]))
    w_ba = float(cfg.get("dp_w_bass", cfg["w_bass"]))
    w_pe = float(cfg.get("dp_w_perc", cfg["w_perc"]))
    return [
        (
            w_mc * 0.55 * ms._soft_cap(zmf, 3.0)
            + w_mc * 0.45 * ms._soft_cap(zch, 3.0)
            + w_sp * ms._soft_cap(zs, 3.0)
            + w_ba * ms._soft_cap(zb, 3.5)
            + w_pe * ms._soft_cap(zp, 3.5)
        )
        * bm
        for zmf, zch, zs, zb, zp, bm in zip(
            table["z_mfcc"],
            table["z_chroma"],
            table["z_spec"],
            table["z_bass"],
            table["perc_s3"],
            table["bd_mask"],
        )
    ]


def _predict_score(x_mat: list[list[float]], w: list[float], b: float) -> list[float]:
    if _HAS_NUMPY:
        X = np.asarray(x_mat, dtype=np.float64)
        wv = np.asarray(w, dtype=np.float64)
        return (X @ wv + b).tolist()
    return [b + sum(wk * xv for wk, xv in zip(w, row)) for row in x_mat]


def _eval_boundaries(preds: list[float], truth: list[float]) -> list[float]:
    return [abs(p - t) for p, t in zip(preds, truth)]


def _summarize_errs(label: str, errs: list[float]) -> tuple[float, str]:
    if not errs:
        return 1e9, f"{label:28s} (no data)"
    mae = sum(errs) / len(errs)
    med = statistics.median(errs)
    n = len(errs)
    h10 = sum(1 for e in errs if e <= 10.0)
    h20 = sum(1 for e in errs if e <= 20.0)
    h30 = sum(1 for e in errs if e <= 30.0)
    return (
        mae,
        f"{label:28s} MAE={mae:5.1f}s MED={med:5.1f}s <=10:{100*h10/n:4.1f}% <=20:{100*h20/n:4.1f}% <=30:{100*h30/n:4.1f}% (n={n})",
    )


def _eval_dp_on_mixes(
    mixes: list[dict[str, Any]],
    scores_by_tid: dict[str, list[float]],
    prior_lam: float,
    *,
    step_sec: float = 2.0,
) -> list[float]:
    errs: list[float] = []
    for m in mixes:
        truth = m["cues"]
        num_seg = len(truth) + 1
        sc = scores_by_tid[m["tid"]]
        preds = ms.segment_mix_novelty_dp(
            sc,
            m["eff_step"],
            num_seg,
            prior_lam=prior_lam,
            step_sec=step_sec,
        )
        errs.extend(_eval_boundaries(preds, truth))
    return errs


def _group_kfold_indices(n_mixes: int, k: int = 5) -> list[tuple[list[int], list[int]]]:
    n_folds = max(2, min(k, n_mixes))
    folds: list[tuple[list[int], list[int]]] = []
    for f in range(n_folds):
        val = [i for i in range(n_mixes) if i % n_folds == f]
        trn = [i for i in range(n_mixes) if i % n_folds != f]
        if val and trn:
            folds.append((trn, val))
    return folds


def _cross_validate_group(
    mixes: list[dict[str, Any]],
    *,
    n_folds: int = 5,
    l2: float = 4.0,
    lam_grid: tuple[float, ...] = (1.0, 1.6, 2.2, 3.0),
    step_sec: float = 3.0,
    label: str = "global",
) -> dict[str, Any]:
    folds = _group_kfold_indices(len(mixes), k=n_folds)
    oof_scores: dict[str, list[float]] = {}
    all_sc: list[float] = []
    all_y: list[int] = []
    for fi, (trn_idx, val_idx) in enumerate(folds, start=1):
        print(f"  [{label}] fold {fi}/{len(folds)} (train={len(trn_idx)}, val={len(val_idx)}) ...", flush=True)
        x_tr: list[list[float]] = []
        y_tr: list[int] = []
        for i in trn_idx:
            x_tr.extend(mixes[i]["X"])
            y_tr.extend(mixes[i]["y"])
        w, b = fit_logistic_regression(x_tr, y_tr, l2=l2)
        for i in val_idx:
            m = mixes[i]
            sc = _predict_score(m["X"], w, b)
            oof_scores[m["tid"]] = sc
            all_sc.extend(sc)
            all_y.extend(m["y"])

    oof_auc = _fast_auc(all_sc, all_y)
    best_lam = 1.8
    best_mae = 1e9
    best_errs: list[float] = []
    for lam in lam_grid:
        errs = _eval_dp_on_mixes(mixes, oof_scores, lam, step_sec=step_sec)
        mae = sum(errs) / max(1, len(errs))
        if mae < best_mae:
            best_mae = mae
            best_lam = lam
            best_errs = errs

    # Final refit on all mixes in this group.
    x_all: list[list[float]] = []
    y_all: list[int] = []
    for m in mixes:
        x_all.extend(m["X"])
        y_all.extend(m["y"])
    w_all, b_all = fit_logistic_regression(x_all, y_all, l2=l2)
    return {
        "weights": w_all,
        "bias": b_all,
        "prior_lam": best_lam,
        "oof_mae": round(best_mae, 2),
        "oof_auc": round(oof_auc, 4),
        "oof_errs": best_errs,
        "mix_count": len(mixes),
        "transition_count": sum(len(m["cues"]) for m in mixes),
    }


def cmd_train(args: argparse.Namespace) -> int:
    ds_dir = Path(args.dataset_dir)
    mixes, fstats = _load_dataset(
        ds_dir,
        max_uniform_mae=args.max_uniform_mae,
        keep_all=args.keep_all,
    )
    print(
        f"Filter stats: kept={len(mixes)}/{fstats['total']} "
        f"(dropped_avg={fstats['dropped_avg']}, dropped_tail={fstats['dropped_tail']}, "
        f"dropped_mae={fstats['dropped_mae']}, dropped_short={fstats['dropped_short']})",
        flush=True,
    )
    if len(mixes) < 3:
        print(f"ERROR: need at least 3 clean mixes in {ds_dir}, found {len(mixes)}")
        return 1

    total_tr = sum(len(m["cues"]) for m in mixes)
    print(f"Loaded {len(mixes)} clean mixes ({total_tr} transitions) (numpy={_HAS_NUMPY})", flush=True)

    # 1. Uniform & heuristic baselines
    unif_errs: list[float] = []
    heur_scores: dict[str, list[float]] = {}
    h_all_sc: list[float] = []
    h_all_y: list[int] = []
    for m in mixes:
        truth = m["cues"]
        n_seg = len(truth) + 1
        avg = m["duration_sec"] / float(n_seg)
        unif_errs.extend(_eval_boundaries([avg * i for i in range(1, n_seg)], truth))
        hs = _heuristic_score(m["table"], m["profile"])
        heur_scores[m["tid"]] = hs
        h_all_sc.extend(hs)
        h_all_y.extend(m["y"])

    heur_auc = _fast_auc(h_all_sc, h_all_y)
    unif_mae, unif_line = _summarize_errs("UNIFORM (dur/N)", unif_errs)
    heur_errs = _eval_dp_on_mixes(mixes, heur_scores, prior_lam=1.8, step_sec=args.dp_step)
    heur_mae, heur_line = _summarize_errs("HEURISTIC novelty_dp", heur_errs)
    print(unif_line, flush=True)
    print(f"{heur_line}  AUC={heur_auc:.3f}", flush=True)

    # 2. Global GroupKFold model
    g_res = _cross_validate_group(
        mixes, n_folds=args.folds, l2=args.l2, step_sec=args.dp_step, label="global"
    )
    g_mae, g_line = _summarize_errs(f"TRAINED global (lam={g_res['prior_lam']})", g_res["oof_errs"])
    print(f"{g_line}  AUC={g_res['oof_auc']:.3f}", flush=True)

    print("\nLearned global feature weights:", flush=True)
    for name, val in zip(ms.ML_FEATURE_NAMES, g_res["weights"]):
        print(f"  {name:14s}: {val:+.4f}", flush=True)

    models: dict[str, Any] = {}
    if g_mae < heur_mae or args.force:
        models["global"] = {
            "weights": g_res["weights"],
            "bias": g_res["bias"],
            "prior_lam": g_res["prior_lam"],
            "oof_mae": g_res["oof_mae"],
            "oof_auc": g_res["oof_auc"],
            "mix_count": g_res["mix_count"],
            "transition_count": g_res["transition_count"],
        }

    # 3. Per-profile models (only kept if >= min_profile_mixes AND beats heuristic)
    for prof in ("techno_long", "four_on_floor", "bass_breaks"):
        sub = [m for m in mixes if m["profile"] == prof]
        if len(sub) < args.min_profile_mixes:
            print(f"\nProfile {prof}: {len(sub)} mixes (<{args.min_profile_mixes}), using global", flush=True)
            continue
        p_heur = _eval_dp_on_mixes(
            sub,
            heur_scores,
            prior_lam=float(ms.PROFILES[prof]["dp_prior_lam"]),
            step_sec=args.dp_step,
        )
        ph_mae, ph_line = _summarize_errs(f"{prof} HEUR", p_heur)
        p_res = _cross_validate_group(
            sub, n_folds=min(args.folds, len(sub)), l2=args.l2, step_sec=args.dp_step, label=prof
        )
        pm_mae, pm_line = _summarize_errs(f"{prof} TRAINED (lam={p_res['prior_lam']})", p_res["oof_errs"])
        print(f"\n{ph_line}\n{pm_line}  AUC={p_res['oof_auc']:.3f}", flush=True)
        if pm_mae < ph_mae:
            models[prof] = {
                "weights": p_res["weights"],
                "bias": p_res["bias"],
                "prior_lam": p_res["prior_lam"],
                "oof_mae": p_res["oof_mae"],
                "oof_auc": p_res["oof_auc"],
                "mix_count": p_res["mix_count"],
                "transition_count": p_res["transition_count"],
            }

    if not models:
        print("\nSKIP SAVE: trained model did not beat heuristic baseline on out-of-fold CV (use --force to save anyway).")
        return 0

    payload = {
        "feature_names": list(ms.ML_FEATURE_NAMES),
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mix_count": len(mixes),
        "transition_count": total_tr,
        "uniform_mae": round(unif_mae, 2),
        "heuristic_mae": round(heur_mae, 2),
        "heuristic_auc": round(heur_auc, 4),
        "global_oof_mae": round(g_mae, 2),
        "global_oof_auc": g_res["oof_auc"],
        "models": models,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nSaved trained weights ({list(models.keys())}) -> {out_path}", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Train mix-splitter Stage-1 transition weights.")
    sub = p.add_subparsers(dest="cmd", required=True)

    pm = sub.add_parser("match", help="Match SetCast DB cue tracklists against local MP3s")
    pm.add_argument("--media-dir", default="/mnt/teldrive-music/sets")
    pm.add_argument("--container", default="setcast")
    pm.add_argument("--db", default="", help="Optional local path to setcast.db")
    pm.add_argument("--container-media-prefix", default="/media")
    pm.add_argument("--min-score", type=float, default=0.60)
    pm.add_argument("--min-coverage", type=float, default=0.65)
    pm.add_argument("--max-r60", type=float, default=0.40)
    pm.add_argument("--include-rounded", action="store_true")
    pm.add_argument("--limit", type=int, default=0)
    pm.add_argument("--out", default="/tmp/mix-train/manifest.json")
    pm.set_defaults(func=cmd_match)

    pe = sub.add_parser("extract", help="Extract ~1s separated feature CSVs for matched mixes")
    pe.add_argument("--manifest", required=True)
    pe.add_argument("--dataset-dir", default="/data/mix-train/features")
    pe.add_argument("--media-dir", default="", help="Optional override prefix for rel_path")
    pe.add_argument("--label-radius", type=int, default=3, help="Positive label window +/- seconds")
    pe.add_argument("--limit", type=int, default=0)
    pe.add_argument("--overwrite", action="store_true")
    pe.set_defaults(func=cmd_extract)

    pt = sub.add_parser("train", help="Cross-validate Logistic Regression + DP and export weights")
    pt.add_argument("--dataset-dir", default="/data/mix-train/features")
    pt.add_argument("--out", default="/data/trained_weights.json")
    pt.add_argument("--folds", type=int, default=5)
    pt.add_argument("--l2", type=float, default=4.0)
    pt.add_argument("--min-profile-mixes", type=int, default=6)
    pt.add_argument("--max-uniform-mae", type=float, default=150.0)
    pt.add_argument("--dp-step", type=float, default=3.0)
    pt.add_argument("--keep-all", action="store_true")
    pt.add_argument("--force", action="store_true")
    pt.set_defaults(func=cmd_train)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
