<h1 align="center">SAFARI: Target-Adaptive Search over Functional Regions for Zero-Shot Object Navigation</h1>

<p align="center">
  <strong><em>AAAI 2027 · Main Technical Track</em></strong><br>
  <a href="https://github.com/Kaibooo">Kaibo&nbsp;Jin</a><sup>1*</sup>,
  Yun&nbsp;Pei<sup>2*</sup>,
  <a href="https://reckozmh.github.io/">Minghang&nbsp;Zhu</a><sup>1*</sup>,
  Yuxin&nbsp;Guo<sup>1</sup>,
  Qibin&nbsp;Hu<sup>2</sup>,
  <a href="https://minglin-chen.github.io/">Minglin&nbsp;Chen</a><sup>2</sup>,
  <a href="https://aosheng1996.github.io/">Sheng&nbsp;Ao</a><sup>1†</sup><br>
  <sup>1</sup>&nbsp;Xiamen&nbsp;University &nbsp; <sup>2</sup>&nbsp;Sun&nbsp;Yat&#8209;sen&nbsp;University<br>
  <sub>* Equal contribution &nbsp; · &nbsp; † Corresponding author</sub>
</p>

<p align="center">
  <a href="https://kaibooo.github.io/SAFARI/"><img alt="SAFARI project page" src="https://img.shields.io/badge/Project-SAFARI-1868ad"></a>
  <a href="https://arxiv.org/abs/2612.18237"><img alt="Paper on arXiv" src="https://img.shields.io/badge/Paper-arXiv-b33537"></a>
  <a href="https://kaibooo.github.io/SAFARI/#video"><img alt="Demo video" src="https://img.shields.io/badge/Video-Demo-147563"></a>
</p>

[![A robot searches a home for a bed. The rooms light up as it sees them.](https://kaibooo.github.io/SAFARI/media/share.jpg)](https://kaibooo.github.io/SAFARI/)

Follow whole searches in 3D on the project page: what the robot sees, what the model answers, and which frontiers it rules out.

---

## Overview

Object-goal navigation (ObjectNav) requires an agent to find a target object in an unknown environment. Existing zero-shot methods primarily guide exploration toward unexplored areas, while viewpoint optimization is typically applied only after a target candidate has been detected. Consequently, a target requiring fine-grained observation can be missed even though its surrounding area has been traversed, and existing methods do not bring the search back to recover it.

We propose **SAFARI**, a zero-shot ObjectNav framework for target-adaptive search over functional regions. SAFARI incrementally groups nearby objects that support a shared function into functional regions, yielding a compact representation of local functional context. We further introduce a VLM-guided adaptive search policy with **Region–Frontier Reasoning**, which masks frontiers associated with regions where the target is unlikely to appear and selects objects in target-relevant regions for re-observation from a closer viewpoint.

## Installation

Linux with an NVIDIA GPU. The four environments are created with [micromamba](https://mamba.readthedocs.io/en/latest/installation/micromamba-installation.html); ROS comes from [RoboStack](https://robostack.github.io/), so no system ROS is needed.

```bash
git clone https://github.com/Kaibooo/SAFARI.git
cd SAFARI
bash scripts/setup.sh    # environments: ros, apexnav (Habitat, BLIP-2), sam3, vllm (Qwen3-VL)
bash scripts/build.sh    # the planner, a catkin workspace
```

A minimal Ubuntu, such as a container, also needs `sudo apt install git curl libegl1 libopengl0 libgomp1`. Rendering uses NVIDIA's EGL library, which comes with the full driver; some containers only have the compute part of it.

Everything is kept inside the repository. To put environments, weights or outputs elsewhere, set the variables at the top of [`scripts/env.sh`](scripts/env.sh).

## Data and weights

Two items need access that you request yourself:

- **HM3D scenes**: apply [here](https://matterport.com/habitat-matterport-3d-research-dataset), then create an API token in your Matterport account.
- **SAM 3.1**: accept the terms at [facebook/sam3.1](https://huggingface.co/facebook/sam3.1), then create a Hugging Face token.

```bash
export MATTERPORT_TOKEN_ID=... MATTERPORT_TOKEN_SECRET=... HF_TOKEN=...
bash scripts/download.sh    # or some of: objectnav ovon hm3d sam3 qwen
```

BLIP-2 downloads its weights when its service first starts.

<details>
<summary>Resulting folders</summary>

```
data/
├── datasets/
│   ├── objectnav/hm3d/{v1,v2}/val/
│   └── ovon/hm3d/{val_seen,val_seen_synonyms,val_unseen}/
└── scene_datasets/
    ├── hm3d/val/00800-TEEsavR23oF/ ...
    └── hm3d_v0.2 -> hm3d
models/
├── sam3.1/sam3.1_multiplex.pt
└── Qwen3-VL-8B-Instruct/
```

</details>

## Evaluation

```bash
bash scripts/qwen.sh start    # once; stays up until `bash scripts/qwen.sh stop`

# Three episodes, with videos, maps and the snapshots shown to the model
VIS=1 bash scripts/eval.sh hm3dv2 episodes/hm3dv2_smoke.txt 1 smoke

# A whole benchmark with 8 parallel workers
bash scripts/eval.sh hm3dv2 episodes/hm3dv2_full.txt 8 hm3dv2
bash scripts/eval.sh hm3dv1 episodes/hm3dv1_full.txt 8 hm3dv1
bash scripts/eval.sh ovon_val_unseen episodes/ovon_val_unseen_full.txt 8 ovon

bash scripts/services.sh stop    # SAM 3.1 and BLIP-2, which eval.sh starts itself
```

Results are in `runs/<run name>/`: `summary.txt` has the success rate and SPL, `episodes.jsonl` one line per episode, and `w<i>/out/safari/` the regions, prompts, replies and decisions of every episode. `EVAL_RESUME=1` with the same arguments continues a run that was stopped.

**GPU memory.** With the default services, 8 workers use about 46 GB: Qwen3-VL 21 GB, two SAM 3.1 replicas 7–9 GB each, BLIP-2 4 GB, and 0.5 GB per worker. `SAM3_REPLICAS=1` saves one replica. `QWEN_GPU_MEM` is the share of the GPU given to Qwen3-VL. The default, 0.25, suits an 80 GB card; choose it so that about 20 GB remain, for example 0.45 on 48 GB.

**Speed.** The services share the GPU much better under [NVIDIA MPS](https://docs.nvidia.com/deploy/mps/index.html). Start its daemon before them. With MPS and 8 workers, the 1000 episodes of HM3D-v2 take about 6 hours on one H100.

### Baseline and ablations

Add an override at the end of the command, such as `safari.mode=off`:

| `safari.mode` | |
| --- | --- |
| `full` | SAFARI (default) |
| `off` | the baseline: ApexNav with SAM 3.1 as its detector; does not need Qwen3-VL |
| `no_mask` | never masks a frontier |
| `no_reobserve` | never re-observes an object |
| `proximity` | regions from geometry alone, without a functional label |
| `exhaustive` | re-observes every region that has something to re-observe, without asking the model |

## Code

| | |
| --- | --- |
| [`habitat_evaluation.py`](habitat_evaluation.py) | the evaluation loop |
| [`safari/`](safari) | the method: `instances.py` and `walls.py` (persistent objects, walls), `regions.py` and `labeling.py` (functional regions), `frontiers.py` and `snapshots.py` (what the model is shown), `reasoning.py` (Region–Frontier Reasoning: prompt and reply), `viewpoints.py` (where to re-observe from), `decisions.py` (when to ask and what to do) |
| [`src/planner/`](src/planner) | the planner in C++: mapping, exploration, and carrying out SAFARI's decisions |
| [`vlm/`](vlm), [`llm/`](llm) | the SAM 3.1 and BLIP-2 services; the room and detection threshold of every target |
| [`config/`](config), [`episodes/`](episodes) | benchmark settings and episode lists |
| [`scripts/`](scripts) | setup, services and evaluation |

## Citation

```bibtex
@inproceedings{jin2027safari,
  title     = {SAFARI: Target-Adaptive Search over Functional Regions for Zero-Shot Object Navigation},
  author    = {Jin, Kaibo and Pei, Yun and Zhu, Minghang and Guo, Yuxin and Hu, Qibin and Chen, Minglin and Ao, Sheng},
  booktitle = {Proceedings of the AAAI Conference on Artificial Intelligence (AAAI)},
  year      = {2027}
}
```

## Acknowledgments and license

SAFARI is built on [ApexNav](https://github.com/Robotics-STAR-Lab/ApexNav) (commit `049971b`), whose planner, mapping and evaluation code this repository contains with our changes. We thank its authors, and those of [Habitat](https://github.com/facebookresearch/habitat-lab), [HM3D-OVON](https://github.com/naokiyokoyama/ovon), [SAM 3](https://github.com/facebookresearch/sam3), [LAVIS](https://github.com/salesforce/LAVIS) and [Qwen3-VL](https://github.com/QwenLM/Qwen3-VL).

We thank the [HALO](https://github.com/apple-aiml-research/ml-halo) team for their [project page](https://apple-aiml-research.github.io/ml-halo/), which inspired the design of the SAFARI website.

The code is released under the [GPL-3.0](LICENSE), like ApexNav. An exception is the TSP solver LKH-3 in `src/planner/utils/lkh_mtsp_solver`, included as in ApexNav: according to [its readme](src/planner/utils/lkh_mtsp_solver/LKH/README.txt) it is distributed for research use, and its author, Keld Helsgaun, reserves all rights. Datasets and model weights have licenses of their own.
