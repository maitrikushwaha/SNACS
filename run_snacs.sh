#!/usr/bin/env bash
# End-to-end SNACS pipeline (final P3 configuration). Run from the repository root.
#
#   bash run_snacs.sh                 # all steps
#   bash run_snacs.sh sdg|encode|codebert|teacher|train|predict    # one step
#
# Expects the dataset in Dataset/FINAL_CLEAN_DATASET/ (see README.md, "Data layout").
# SNACS_PY / CODEBERT_PY: Python interpreters of the snacs and snacs-codebert environments
# (default: python of the active environment for both).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
PY=${SNACS_PY:-python}
CB_PY=${CODEBERT_PY:-python}
DATA=Dataset/FINAL_CLEAN_DATASET
SEEDS=${SEEDS:-"201 202 203 204 205"}
STEP=${1:-all}

run() { [ "$STEP" = all ] || [ "$STEP" = "$1" ]; }

if run sdg; then        # Step 1: semantic dependence graphs (pinned compiler, then the compiler ladder)
  $PY Step_1_SDG/build_sdg.py
  $PY Step_1_SDG/compiler_ladder.py
fi
if run encode; then     # Step 2a: attribute encoder fitted on the training contracts only, applied to all graphs
  $PY Step_2_Preprocessing/sdg_encoder.py --sdg_folder Step_1_SDG/sdg --split_file $DATA/split.json \
      --model_path Step_2_Preprocessing/encoder_train_only.pkl --out_dir Step_2_Preprocessing/encoded_pyg --mode both
fi
if run codebert; then   # Step 2b: frozen CodeBERT statement embeddings (snacs-codebert environment, CUDA GPU required)
  $CB_PY Step_2_Preprocessing/codebert_embed.py
fi
if run teacher; then    # Step 3: sanitization-aware teacher over every SDG (training-time supervision only)
  (cd Step_3_Teacher && SD_EDGE_WEIGHT=0.7 $PY build_teacher_cache.py --sdg_folder ../Step_1_SDG/sdg --cache_dir teacher_cache)
fi
if run train; then      # Step 4: student, one model per seed (Stage 0, then Stages 1-2 with clean-state supervision)
  for s in $SEEDS; do
    $PY Step_4_Student/train_p3.py stage0 --seed $s --out Step_4_Student/runs/stage0_s$s
    $PY Step_4_Student/train_p3.py finetune --seed $s --stage0 Step_4_Student/runs/stage0_s$s --out Step_4_Student/runs/P3_s$s
  done
fi
if run predict; then    # Inference: five-model ensemble on the test contracts (teacher not used)
  $PY Step_4_Student/predict_ensemble.py --runs Step_4_Student/runs --seeds "$(echo $SEEDS | tr ' ' ,)" \
      --part test --out Step_4_Student/test_predictions.csv
fi
