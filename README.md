# SNACS

**S**anitization-Aware **N**euro-Symbolic learning for **A**ccess-**C**ontrol vulnerability detection in
**S**olidity smart contracts.

This repository contains the source code and the dataset of SNACS, as described in the paper *SNACS: Sanitization-Aware
Neuro-Symbolic Learning for Access Control Vulnerability Detection in Solidity Smart Contracts*
(M. Kushwaha, H. S. Uppal, M. Ghosh, R. Halder).

## Objective

An access-control vulnerability exists when an unprivileged adversary can reach a security-sensitive operation
under attacker influence without effective authorization. Examples of such operations are asset transfers,
external and delegate calls, contract destruction, and writes to ownership or role state. The presence of a
guard is not enough to establish protection, for two reasons:

- the guard must govern the sensitive operation;
- the authorization state it reads must not be modifiable by an attacker through another, unprotected entry point.

SNACS detects such vulnerabilities at the contract level from Solidity source code. It does this by teaching a
graph neural network which authorization checks are **effective**, and over which operations they apply.

## Approach

1. **Semantic dependence graph (SDG).**
   - Built from SlithIR (Slither) operations.
   - Six typed relations: `contains`, `seq`, `cf`, `dd` (data dependence), `gd` (guard scope) and `sd`
     (cross-function state dependence).
   - Boolean and categorical node attributes for caller/role context, guards, privileged-state access, entry
     points, calls and execution context.
   - Teacher-only semantic annotations: state reads and writes, check kinds, guard scope and sink kinds.
2. **Node feature encoding.**
   - The categorical vocabularies and the attribute encoder are fitted on the training contracts only, without
     labels. The encoder applies z-score normalisation, a low-variance filter, an autoencoder and PCA (32
     dimensions).
   - Each node's Solidity statement is embedded with frozen `microsoft/codebert-base` (64 tokens,
     mean-pooled). A trainable projection maps it to 128 dimensions inside the student.
3. **Sanitization-aware teacher (dual-state dataflow analysis).**
   - Authorization-effectiveness analysis: authorization checks whose condition depends on state that is
     writable through an unprotected public or external entry point are removed iteratively until a fixed point
     is reached.
   - Each node then receives a protection score from the effective checks whose scope (CFG dominance, branch
     conditions, modifier scope) contains it.
   - The teacher maintains two independent states per node:
     - a *taint* state, propagated by relation-weighted transfer and maximum-join rules (at most 8 iterations);
     - a *clean* state, holding the scope-dependent authorization evidence.
   - The node-level **clean states** are the semantic supervision targets. The teacher runs during training only.
4. **Relational GNN student.**
   - Relation-specific message functions, GRU updates, K = 2 message-passing steps and a mean ‖ max graph readout.
   - Trained with a three-stage curriculum:
     - Stage 0: label pretraining;
     - Stage 1: teacher alignment with clean-state supervision and light masking;
     - Stage 2: masked-structure learning (node recovery and link prediction) with clean-state supervision.
   - Every stage keeps the checkpoint with the lowest contract-level BCE on unmasked validation graphs.
5. **Inference.**
   - The trained student scores the encoded SDG of a contract.
   - Five independently seeded students (seeds 201–205) are averaged, and the contract is predicted vulnerable
     when the mean probability exceeds 0.5.
   - Neither the teacher nor transaction history is needed.

## Contributions

- A sanitization-aware neuro-symbolic framework for access-control vulnerability detection, based on an
  access-control-specific dual-state dataflow analysis. The analysis iteratively refines the set of effective
  authorization checks by accounting for potentially attacker-writable state. It then derives scope-dependent
  clean states over the SDG as node-level semantic supervision for vulnerability learning.
- An access-control dataset curated from five sources, combining existing benchmarks with manually validated
  Solidity contracts that cover diverse authorization mechanisms.
- An evaluation against six program-analysis-based and learning-based detectors. It includes ablations of the
  SDG relations and of the teacher supervision, grouped five-fold cross-validation, per-pattern analysis,
  sensitivity analyses and computational cost. The results are reported in the paper.

## Repository layout

```
Dataset/FINAL_CLEAN_DATASET/  753 Solidity contracts, labels, solc versions and the train/val/test split
Step_1_SDG/                 Solidity -> semantic dependence graph (Slither 0.11.5)
  build_sdg.py              pass 1: every contract with its pinned solc version
  compiler_ladder.py        pass 2: retries missing contracts over a fixed ladder of solc versions
  slither_sdg_core.py, slither_sdg_generator.py, *_analysis_module.py, auth_postpass.py
  authorization_facts.py    teacher-only facts: state reads/writes, check kinds, guard scope, sink kinds
Step_2_Preprocessing/
  sdg_encoder.py            attribute encoder (fit on training contracts only; transform all graphs)
  codebert_embed.py         frozen CodeBERT statement embeddings
Step_3_Teacher/
  teacher_taint_engine.py   sanitization-aware dual-state teacher
  build_teacher_cache.py    runs the teacher over every SDG
Step_4_Student/
  train_p3.py               training driver of the final configuration (Stage 0; Stages 1-2)
  predict_ensemble.py       five-model ensemble inference
  config/best_stage0_config.json
  training/                 Stage 0 / 1 / 2 configurations and training code
  utils/                    model, datasets, losses, training utilities
run_snacs.sh                end-to-end pipeline
LICENSE                     MIT License
requirements.txt            main environment (pinned)
requirements-codebert.txt   CodeBERT environment (pinned)
```

Generated graphs, features, teacher outputs and trained checkpoints are not included. `run_snacs.sh` produces them
from the dataset.

## Setup

Two conda environments are used: `snacs` for every step except the CodeBERT features, and `snacs-codebert` for
the CodeBERT features.

```bash
conda create -n snacs python=3.14 -y && conda activate snacs
pip install -r requirements.txt
conda create -n snacs-codebert python=3.8.20 -y && conda activate snacs-codebert
pip install -r requirements-codebert.txt
```

The SDG builder installs the required `solc` versions through `solc-select`.

**GPU requirement for the CodeBERT step.** `Step_2_Preprocessing/codebert_embed.py` runs CodeBERT in half
precision (fp16), as in the paper. It therefore requires a CUDA GPU: in the pinned `snacs-codebert` environment,
half-precision operations are not supported on the CPU. All other steps run on the CPU, and the student is trained
on the CPU.

## Dataset

`Dataset/FINAL_CLEAN_DATASET/` contains 753 flattened Solidity contracts: 394 access-control vulnerable and 359
non-vulnerable. The contracts were collected from five sources. Three are existing datasets: the CVE and
SmartBugs-wild datasets reported in [3], and the access-control benchmark of [4]. The other two were curated by
the authors, from DeFiHackLabs [1] and from an unlabelled public Ethereum contract corpus [2].

The class distribution of the merged dataset before preprocessing (847 records: 446 vulnerable, 401
non-vulnerable):

| Source | Vulnerable | Non-vulnerable |
|---|---|---|
| DeFiHackLabs [1] | 20 | — |
| Public Ethereum contracts [2] | 158 | 189 |
| CVE set [3] | 18 | — |
| SmartBugs-wild [3] | 102 | 212 |
| Access-control benchmark [4] | 148 | — |
| **Total** | **446** | **401** |

**Collection.**
- **DeFiHackLabs:** 25 reported incidents were examined. The 20 vulnerable contracts with documented
  access-control root causes and verified Solidity source code were retained.
- **Public Ethereum corpus:** candidates were selected with Slither detectors for unprotected operations,
  transfers, upgrades and delegate calls, followed by Mythril reports for SWC-105, SWC-106, SWC-112 and SWC-124.
  Two authors inspected each candidate independently:
  - a contract is labelled vulnerable only when both confirm that an unauthorized caller can reach a
    state-changing operation;
  - a contract is labelled non-vulnerable only when both independently inspect its externally reachable
    state-changing operations and identify no unauthorized access.
- **Existing datasets:** only access-control cases with available source code were retained.
- **Cross-source overlap:** two contracts common to the CVE and SmartBugs-wild datasets are counted only in the
  CVE set.

**Preprocessing.** Merging the five sources gives 847 records. The following were then removed:

| Step | Records |
|---|---|
| Merged records | 847 |
| Redundant records of files assigned both labels | −7 |
| Contracts that fail to compile | −16 |
| Duplicate records | −64 |
| Records with unresolved label conflicts (excluded after manual review) | −7 |
| **Final dataset** | **753** (394 vulnerable, 359 non-vulnerable) |

- Conflicting labels were reviewed manually, and the labels of 7 retained contracts were revised.
- A contract is labelled vulnerable when at least one access-control vulnerability is confirmed.
- All retained contracts are flattened into single Solidity files and produce SDGs with SlithIR.
- To reduce overlap between partitions, contracts sharing the same normalised source, contract identity or encoded
  SDG representation are assigned to the same partition.
- The contracts are split 524 / 108 / 121 into training, validation and test (69.6 : 14.3 : 16.1).

```
Dataset/FINAL_CLEAN_DATASET/
  vulnerable/<contract>.sol       394 contracts
  non_vulnerable/<contract>.sol   359 contracts
  labels.csv           contract,label,split,path   (label 1 = access-control vulnerable)
  solc_versions.csv    contract,solc_version       (pinned compiler version per contract)
  split.json           {"train": [524], "val": [108], "test": [121]}  (contract names)
```

The categorical vocabularies and the attribute encoder are fitted on the 524 training contracts only. The
validation contracts are used for checkpoint selection, and the test contracts only for final evaluation. To use
other contracts, follow the same layout.

### Data sources and attribution

The contracts are taken from the sources below. Each remains subject to the terms of its original source; the
labels, partition and curation are contributed by this work. If you use the dataset, please also cite the
original sources.

1. SunWeb3Sec. DeFiHackLabs: Reproduce DeFi hack incidents using Foundry. https://github.com/SunWeb3Sec/DeFiHackLabs;
   and DeFi hack root cause analysis. https://web3sec.notion.site/c582b99cd7a84be48d972ca2126a2a1f
2. Y. Zhuang, Z. Liu, P. Qian, Q. Liu, X. Wang, Q. He. Smart contract vulnerability detection using graph neural
   network. IJCAI 2020, pp. 3283–3290.
3. Y. Liu, Y. Li, S.-W. Lin, C. Artho. Finding permission bugs in smart contracts with role mining. ISSTA 2022,
   pp. 716–727.
4. H. Liu, D. Wu, Y. Sun, S. Wang, Y. Liu. Have we solved access control vulnerability detection in smart
   contracts? A benchmark study. ASE 2025, pp. 1995–2007.

## Running the pipeline

```bash
conda activate snacs
bash run_snacs.sh sdg          # Step 1: SDGs                         -> Step_1_SDG/sdg/
bash run_snacs.sh encode       # Step 2: attribute encoder (training only) -> Step_2_Preprocessing/encoded_pyg/
CODEBERT_PY=$(conda run -n snacs-codebert which python) bash run_snacs.sh codebert
                               # Step 2: CodeBERT embeddings (CUDA GPU) -> Step_2_Preprocessing/codebert_final/
bash run_snacs.sh teacher      # Step 3: teacher clean/taint states  -> Step_3_Teacher/teacher_cache/
bash run_snacs.sh train        # Step 4: five students (seeds 201-205) -> Step_4_Student/runs/
bash run_snacs.sh predict      # five-model ensemble on the test set -> Step_4_Student/test_predictions.csv
```

A single model can also be trained directly:

```bash
cd Step_4_Student
python train_p3.py stage0   --seed 201 --out runs/stage0_s201
python train_p3.py finetune --seed 201 --stage0 runs/stage0_s201 --out runs/P3_s201
```

`train_p3.py --help` lists the data options (`--split`, `--labels`, `--encoded`, `--codebert`, `--sdg`,
`--teacher_cache`). Training only uses the train and validation contracts: the test graphs are never loaded.
`predict_ensemble.py --names <file>` scores any list of encoded contracts.

## Main settings

| Component | Setting |
|---|---|
| Teacher relation weights | dd 1.00, sd 0.70, gd 0.70, cf 0.55, seq 0.30, contains 0.10 |
| Teacher propagation | decay 0.92, control-flow factor 0.75, guard retention 0.20, initial clean score 0.50, at most 8 iterations |
| Student | hidden dimension 256, K = 2, dropout 0.1 |
| Optimisation | AdamW, constant learning rate 1e-3, weight decay 1e-5, batch 16, gradient clipping 5 |
| Curriculum | 60 / 60 / 100 epochs (Stages 0 / 1 / 2), early-stopping patience 10 |
| Supervision | contract BCE and clean-state alignment (beta = 0.5) in Stages 1-2; no taint supervision |
| Ensemble | five seeds (201-205), mean probability, threshold 0.5 |

## Reproducibility note

Training is deterministic for a fixed environment: deterministic PyTorch algorithms on the CPU with 4 threads,
and a fixed seed per stage. Results can still differ when any of the following changes:

- library versions, CPU type or thread count;
- the solc or Slither versions used to build the SDGs;
- whether the attribute encoder is fitted on a CPU or a GPU;
- the dataset partition.

Small datasets amplify these effects. Use the pinned environments for the closest agreement.

## License

The source code, labels, partition and curation in this repository are released under the [MIT License](LICENSE).
The Solidity contracts in `Dataset/FINAL_CLEAN_DATASET/` are not covered by this license. They remain subject to
the terms of their original sources (see "Data sources and attribution").
