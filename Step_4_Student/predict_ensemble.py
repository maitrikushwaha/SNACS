#!/usr/bin/env python
"""Five-model SNACS ensemble prediction (inference only; the teacher is not used).

    python predict_ensemble.py --runs runs --seeds 201,202,203,204,205 --part test --out test_predictions.csv

Each model is the Stage 2 checkpoint <runs>/P3_s<seed>/stage2_best.pt written by train_p3.py.
The contract probability is the mean of the five model probabilities, and a contract is
predicted vulnerable when that mean exceeds 0.5. --part selects the contracts of split.json
("train", "val" or "test"). Use --names instead to score any list of encoded contracts.
When labels are available, precision, recall, F1, accuracy and AUC are printed.
"""
import argparse
import csv
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "Dataset", "FINAL_CLEAN_DATASET")


def metrics(prob, y, thr):
    tp = sum(1 for s, t in zip(prob, y) if s > thr and t == 1)
    fp = sum(1 for s, t in zip(prob, y) if s > thr and t == 0)
    fn = sum(1 for s, t in zip(prob, y) if s <= thr and t == 1)
    tn = sum(1 for s, t in zip(prob, y) if s <= thr and t == 0)
    pr = tp / (tp + fp) if tp + fp else 0.0
    rc = tp / (tp + fn) if tp + fn else 0.0
    pos = [s for s, t in zip(prob, y) if t == 1]
    neg = [s for s, t in zip(prob, y) if t == 0]
    auc = (sum((i > j) + 0.5 * (i == j) for i in pos for j in neg) / (len(pos) * len(neg))
           if pos and neg else float("nan"))
    return {"precision": pr, "recall": rc, "f1": 2 * pr * rc / (pr + rc) if pr + rc else 0.0,
            "accuracy": (tp + tn) / len(y), "auc": auc, "TP": tp, "FP": fp, "FN": fn, "TN": tn}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default=os.path.join(HERE, "runs"), help="directory holding P3_s<seed>/")
    ap.add_argument("--seeds", default="201,202,203,204,205")
    ap.add_argument("--part", choices=["train", "val", "test"], default="test")
    ap.add_argument("--names", help="text file with one contract name per line (overrides --part)")
    ap.add_argument("--split", default=os.path.join(DATA, "split.json"))
    ap.add_argument("--labels", default=os.path.join(DATA, "labels.csv"))
    ap.add_argument("--encoded", default=os.path.join(ROOT, "Step_2_Preprocessing", "encoded_pyg"))
    ap.add_argument("--codebert", default=os.path.join(ROOT, "Step_2_Preprocessing", "codebert_final"))
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--out", default="predictions.csv")
    a = ap.parse_args()

    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
    os.environ["V7_CODEBERT_DIR"] = os.path.abspath(a.codebert)
    os.environ["V7_TEXT_PROJ"] = "128"
    sys.path.insert(0, HERE)
    import torch
    from utils.ablation import pinned_edge_type_mapping
    from utils.model import RelationalGNN
    from utils.text_features import forward_with_text, load_text_emb

    if a.names:
        names = [l.strip() for l in open(a.names) if l.strip()]
    else:
        names = json.load(open(a.split))[a.part]
    labels = {}
    if os.path.exists(a.labels):
        labels = {r["contract"]: int(r["label"]) for r in csv.DictReader(open(a.labels))}

    seeds = [int(s) for s in a.seeds.split(",")]
    probe = torch.load(os.path.join(a.encoded, names[0] + ".pt"), map_location="cpu", weights_only=False)
    emb = load_text_emb(a.codebert, names[0], probe.x.shape[0])
    assert emb is not None and float(emb.abs().sum()) > 0, \
        f"no CodeBERT embeddings in {a.codebert}; run Step_2_Preprocessing/codebert_embed.py first"

    per_seed = {}
    for s in seeds:
        ck = torch.load(os.path.join(a.runs, f"P3_s{s}", "stage2_best.pt"), map_location="cpu", weights_only=False)
        cfg = ck.get("config", {}) or {}
        model = RelationalGNN(in_dim=probe.x.shape[1], hidden_dim=cfg.get("hidden_dim", 256),
                              edge_types=pinned_edge_type_mapping(), text_dim=768, text_proj_dim=128)
        model.load_state_dict(ck["model"])
        model.eval()
        scores = []
        with torch.no_grad():
            for n in names:
                d = torch.load(os.path.join(a.encoded, n + ".pt"), map_location="cpu", weights_only=False)
                h = forward_with_text(model, d, K=cfg["K"], codebert_dir=a.codebert, name=n)
                scores.append(float(model.graph_score(h).item()))
        per_seed[s] = scores
    ens = [sum(per_seed[s][i] for s in seeds) / len(seeds) for i in range(len(names))]

    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["contract"] + ([] if not labels else ["label"]) + [f"prob_s{s}" for s in seeds]
                   + ["prob_ensemble", "predicted_vulnerable"])
        for i, n in enumerate(names):
            w.writerow([n] + ([] if not labels else [labels.get(n, "")])
                       + [f"{per_seed[s][i]:.6f}" for s in seeds]
                       + [f"{ens[i]:.6f}", int(ens[i] > a.threshold)])
    print(f"{len(names)} contracts -> {a.out}")

    if labels and all(n in labels for n in names):
        y = [labels[n] for n in names]
        for s in seeds:
            m = metrics(per_seed[s], y, a.threshold)
            print(f"seed {s}: F1 {m['f1']:.4f}  AUC {m['auc']:.4f}")
        m = metrics(ens, y, a.threshold)
        print("ensemble: " + "  ".join(f"{k} {v:.4f}" if isinstance(v, float) else f"{k} {v}" for k, v in m.items()))


if __name__ == "__main__":
    main()
