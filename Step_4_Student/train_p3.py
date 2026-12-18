#!/usr/bin/env python
"""SNACS student training (final P3 configuration: clean-state supervision).

One model = one seed, trained in two calls:

    # Stage 0: label pretraining
    python train_p3.py stage0   --seed 201 --out runs/stage0_s201 [data options]
    # Stages 1-2: teacher alignment + masked-structure learning with clean-state supervision
    python train_p3.py finetune --seed 201 --stage0 runs/stage0_s201 --out runs/P3_s201 [data options]

Data options (defaults follow the repository layout described in README.md):
    --split          split.json with "train", "val" and "test" contract lists
    --labels         labels.csv with columns contract,label (1 = vulnerable)
    --encoded        encoded graphs from Step_2_Preprocessing/sdg_encoder.py (one <contract>.pt each)
    --codebert       CodeBERT node embeddings from Step_2_Preprocessing/codebert_embed.py
    --sdg            SDGs from Step_1_SDG (needed by finetune)
    --teacher_cache  teacher outputs from Step_3_Teacher/build_teacher_cache.py (needed by finetune)

Protocol:
  * Stage 0 uses config/best_stage0_config.json (K = 2, hidden 256, AdamW, lr 1e-3,
    weight decay 1e-5, batch 16, 60 epochs). Stages 1 and 2 are derived from it by
    build_stage1_config / build_stage2_config (60 and 100 epochs).
  * Clean-state supervision only: the clean head is aligned with the teacher's
    node-level clean states c_v (beta = 0.5) in Stages 1 and 2. Taint supervision,
    graph-level teacher loss and trajectory loss are off.
  * Every stage selects the checkpoint with the lowest contract-level BCE on
    complete (unmasked) validation graphs. Early stopping uses patience 10.
  * The learning rate is constant. The configuration names the scheduler
    "reduce_on_plateau", which create_scheduler does not recognise.
  * Training is deterministic on the CPU (torch.use_deterministic_algorithms,
    4 threads by default, set_seed(seed) at the start of every stage).
  * Training only sees the train and validation contracts. The driver builds a
    train/validation view of --encoded (symbolic links) inside --out, so test
    graphs are never loaded.

The paper's five models use seeds 201-205. predict_ensemble.py averages them.
"""
import argparse
import csv
import json
import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "Dataset", "FINAL_CLEAN_DATASET")
STAGE0_CFG = os.path.join(HERE, "config", "best_stage0_config.json")
EPS = 1e-6

P3 = {"use_teacher_node_loss": True, "use_teacher_clean_loss": True, "use_teacher_taint_loss": False}
OFF = {"use_teacher_graph_loss": False, "use_traj_loss": False, "use_trajectory": False}


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["stage0", "finetune"])
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--out", required=True, help="output directory of this run")
    ap.add_argument("--stage0", help="finetune: output directory of the Stage 0 run of the same seed")
    ap.add_argument("--split", default=os.path.join(DATA, "split.json"))
    ap.add_argument("--labels", default=os.path.join(DATA, "labels.csv"))
    ap.add_argument("--encoded", default=os.path.join(ROOT, "Step_2_Preprocessing", "encoded_pyg"))
    ap.add_argument("--codebert", default=os.path.join(ROOT, "Step_2_Preprocessing", "codebert_final"))
    ap.add_argument("--sdg", default=os.path.join(ROOT, "Step_1_SDG", "sdg"))
    ap.add_argument("--teacher_cache", default=os.path.join(ROOT, "Step_3_Teacher", "teacher_cache"))
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--max_epochs", type=int, default=0,
                    help="debugging only: cap every stage at this many epochs (0 = configured budgets)")
    a = ap.parse_args()
    if a.mode == "finetune" and not a.stage0:
        ap.error("finetune needs --stage0")
    return a


def make_trainval_view(encoded, split_file, out):
    """Symbolic-link view of the train+validation graphs and a split file without test."""
    split = json.load(open(split_file))
    assert not (set(split["train"]) & set(split["val"])), "train and val overlap"
    held = set(split.get("test", []))
    assert not ((set(split["train"]) | set(split["val"])) & held), "train/val overlap the test set"
    view = os.path.join(out, "trainval_view")
    enc_view = os.path.join(view, "encoded")
    os.makedirs(enc_view, exist_ok=True)
    for n in split["train"] + split["val"]:
        src = os.path.join(os.path.abspath(encoded), n + ".pt")
        assert os.path.exists(src), f"missing encoded graph {src}"
        dst = os.path.join(enc_view, n + ".pt")
        if not os.path.lexists(dst):
            os.symlink(src, dst)
    split_view = os.path.join(view, "split_trainval.json")
    json.dump({"train": split["train"], "val": split["val"], "test": []}, open(split_view, "w"), indent=1)
    return enc_view, split_view, len(split["train"]), len(split["val"])


def main():
    a = parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    enc, split_view, n_train, n_val = make_trainval_view(a.encoded, a.split, out)

    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ["V7_CODEBERT_DIR"] = os.path.abspath(a.codebert)
    os.environ["V7_TEXT_PROJ"] = "128"
    os.environ["SPLIT_FILE"] = split_view
    os.environ["SD_EDGE_WEIGHT"] = "0.7"
    os.environ["TAINT_ONLY_TEACHER"] = "0"
    os.environ["ABLATE_LOSS"] = ""
    os.environ["DROP_RELATIONS"] = ""
    os.environ["OMP_NUM_THREADS"] = os.environ["MKL_NUM_THREADS"] = str(a.threads)
    sys.path.insert(0, HERE)
    os.chdir(HERE)

    import torch
    torch.set_num_threads(a.threads)
    torch.use_deterministic_algorithms(True)
    from torch.utils.data import DataLoader
    from training.stage1_teacher_alignment import build_stage1_config
    from training.stage2_masked_structure import build_stage2_config
    from utils.config import get_global_config, get_stage1_config, get_stage2_config
    from utils.dataset import PyGGraphDataset as PlainDataset
    from utils.model import RelationalGNN
    from utils.teacher_dataset import PyGGraphDataset as TeacherDataset, collate_graphs_one_by_one, split_dataset
    from utils.train_utils import (EarlyStopping, create_optimizer, create_scheduler, evaluate,
                                   save_checkpoint, set_seed, train_epoch)

    labs = {row["contract"]: int(row["label"]) for row in csv.DictReader(open(a.labels))}

    def clean_bce(model, loader, cfg):
        """Selection criterion: contract BCE on complete (unmasked) validation graphs."""
        _, preds, labels, metrics, _ = evaluate(model, loader, cfg, corrupt=False)
        p = preds.view(-1).clamp(EPS, 1 - EPS)
        y = labels.view(-1).float()
        bce = float(torch.nn.functional.binary_cross_entropy(p, y))
        pl, yl = p.tolist(), y.tolist()
        pos = [s for s, t in zip(pl, yl) if t == 1]
        neg = [s for s, t in zip(pl, yl) if t == 0]
        auc = sum((i > j) + 0.5 * (i == j) for i in pos for j in neg) / (len(pos) * len(neg))
        return bce, dict(metrics, auc=auc)

    def run_stage(name, model, cfg, train_set, val_set, curves):
        set_seed(a.seed)
        train_loader = DataLoader(train_set, batch_size=cfg["batch_size"], shuffle=True,
                                  collate_fn=collate_graphs_one_by_one)
        val_loader = DataLoader(val_set, batch_size=cfg["batch_size"], shuffle=False,
                                collate_fn=collate_graphs_one_by_one)
        opt = create_optimizer(model, lr=cfg["lr"], weight_decay=cfg["weight_decay"], optimizer_name=cfg["optimizer"])
        sched = create_scheduler(opt, scheduler_name=cfg["scheduler"],
                                 scheduler_params={"factor": cfg["scheduler_factor"],
                                                   "patience": cfg["scheduler_patience"], "min_lr": cfg["min_lr"]})
        stopper = EarlyStopping(patience=cfg["early_stop_patience"], min_delta=cfg["early_stop_min_delta"], mode="min")
        ckpt = os.path.join(out, f"{name}_best.pt")
        best, best_epoch, t0 = math.inf, -1, time.time()
        epochs = min(cfg["epochs"], a.max_epochs) if a.max_epochs else cfg["epochs"]
        for epoch in range(epochs):
            train_loss, train_stats = train_epoch(model, train_loader, opt, cfg)
            bce, m = clean_bce(model, val_loader, cfg)
            if sched is not None:
                sched.step(bce)
            row = {"stage": name, "epoch": epoch + 1, "train_loss": train_loss, "val_clean_bce": bce,
                   "val_precision": m["precision"], "val_recall": m["recall"], "val_f1": m["f1"],
                   "val_accuracy": m["accuracy"], "val_auc": m["auc"], "lr": opt.param_groups[0]["lr"]}
            row.update({f"train_{k}": v for k, v in train_stats.items() if k != "total"})
            if bce < best:
                best, best_epoch = bce, epoch + 1
                save_checkpoint(ckpt, model=model, optimizer=None, epoch=epoch, val_loss=bce, config=cfg, metrics=m)
                row["selected"] = 1
            curves.append(row)
            print(f"[{name}] epoch {epoch + 1}/{cfg['epochs']} train {train_loss:.4f} val_clean_bce {bce:.4f} "
                  f"F1 {m['f1']:.4f} AUC {m['auc']:.4f} lr {row['lr']:.2e}{'  *' if row.get('selected') else ''}",
                  flush=True)
            if stopper.step(bce):
                print(f"[{name}] early stopping at epoch {epoch + 1}", flush=True)
                break
        model.load_state_dict(torch.load(ckpt, map_location="cpu", weights_only=False)["model"])
        return {"best_epoch": best_epoch, "best_val_clean_bce": best, "epochs_run": curves[-1]["epoch"],
                "seconds": round(time.time() - t0, 1)}

    stage0_cfg = json.load(open(STAGE0_CFG))
    summary = {"mode": a.mode, "seed": a.seed, "configuration": "P3 (clean-state supervision)",
               "threads": a.threads, "split": os.path.abspath(a.split), "n_train": n_train, "n_val": n_val,
               "deterministic": torch.are_deterministic_algorithms_enabled(),
               "selection": "min clean-input validation contract BCE"}
    curves = []

    if a.mode == "stage0":
        cfg = dict(stage0_cfg)
        cfg.update(OFF)
        ds = PlainDataset(encoded_folder=enc, labels_dict=labs)
        tr, va, te = split_dataset(ds)
        assert len(te) == 0 and len(tr) == n_train and len(va) == n_val
        set_seed(a.seed)
        model = RelationalGNN(in_dim=ds[0].x.shape[1], hidden_dim=cfg["hidden_dim"], edge_types=ds.edge_type_mapping)
        summary["stage0"] = run_stage("stage0", model, cfg, tr, va, curves)
        json.dump(cfg, open(os.path.join(out, "stage0_config.json"), "w"), indent=1)
    else:
        flags = dict(OFF, **P3)
        ds = TeacherDataset(encoded_folder=enc, labels_dict=labs, sdg_folder=os.path.abspath(a.sdg),
                            teacher_cache_dir=os.path.abspath(a.teacher_cache))
        tr, va, te = split_dataset(ds)
        assert len(te) == 0 and len(tr) == n_train and len(va) == n_val
        cfg1 = build_stage1_config(stage0_cfg, get_global_config(), get_stage1_config())
        cfg1.update(flags)
        cfg2 = build_stage2_config(cfg1, get_global_config(), get_stage2_config())
        cfg2.update(flags)
        set_seed(a.seed)
        model = RelationalGNN(in_dim=ds[0].x.shape[1], hidden_dim=cfg1["hidden_dim"], edge_types=ds.edge_type_mapping)
        s0_path = os.path.join(os.path.abspath(a.stage0), "stage0_best.pt")
        s0 = torch.load(s0_path, map_location="cpu", weights_only=False)
        model.load_state_dict(s0["model"], strict=False)
        summary["stage0_checkpoint"] = s0_path
        summary["stage1"] = run_stage("stage1", model, cfg1, tr, va, curves)
        summary["stage2"] = run_stage("stage2", model, cfg2, tr, va, curves)
        json.dump({"stage1": cfg1, "stage2": cfg2}, open(os.path.join(out, "configs.json"), "w"), indent=1)

    keys = sorted({k for r in curves for k in r}, key=lambda k: (k not in ("stage", "epoch"), k))
    with open(os.path.join(out, "learning_curves.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(curves)
    json.dump(summary, open(os.path.join(out, "summary.json"), "w"), indent=1)
    print("DONE", json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
