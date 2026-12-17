# SAFARI: Target-Adaptive Search over Functional Regions for Zero-Shot Object Navigation

**Accepted to AAAI 2027 (Main Technical Track)**

Kaibo Jin\*, Yun Pei\*, Minghang Zhu\*, Yuxin Guo, Qibin Hu, Minglin Chen, Sheng Ao†

*\* Equal contribution · † Corresponding author*

**[Project page](https://kaibooo.github.io/SAFARI/)** · **[Paper](https://arxiv.org/abs/2612.18237)** · **[Video](https://kaibooo.github.io/SAFARI/#video)**

[![A robot searches a home for a bed. The rooms light up as it sees them.](https://kaibooo.github.io/SAFARI/media/share.jpg)](https://kaibooo.github.io/SAFARI/)

Follow whole searches in 3D on the project page: what the robot sees, what the model answers, and which frontiers it rules out.

---

## Status

**Code Coming Soon.** We are currently cleaning up and documenting the codebase. The full implementation, prompts, and evaluation scripts will be released here shortly.

## Overview

Object-goal navigation (ObjectNav) requires an agent to find a target object in an unknown environment. Existing zero-shot methods primarily guide exploration toward unexplored areas, while viewpoint optimization is typically applied only after a target candidate has been detected. Consequently, a target requiring fine-grained observation can be missed even though its surrounding area has been traversed, and existing methods do not bring the search back to recover it.

We propose **SAFARI**, a zero-shot ObjectNav framework for target-adaptive search over functional regions. SAFARI incrementally groups nearby objects that support a shared function into functional regions, yielding a compact representation of local functional context. We further introduce a VLM-guided adaptive search policy with **Region–Frontier Reasoning**, which masks frontiers associated with regions where the target is unlikely to appear and selects objects in target-relevant regions for re-observation from a closer viewpoint.

## Citation

```bibtex
@inproceedings{jin2027safari,
  title     = {SAFARI: Target-Adaptive Search over Functional Regions for Zero-Shot Object Navigation},
  author    = {Jin, Kaibo and Pei, Yun and Zhu, Minghang and Guo, Yuxin and Hu, Qibin and Chen, Minglin and Ao, Sheng},
  booktitle = {Proceedings of the AAAI Conference on Artificial Intelligence (AAAI)},
  year      = {2027}
}
```
