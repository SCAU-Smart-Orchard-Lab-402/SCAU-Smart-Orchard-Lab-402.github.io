# Any Robot Arm, Embodied Intelligence · Platform Guide

<p class="doc-meta">Version 0.4 · 4 December 2026 · SCAU Smart Orchard Lab 402</p>

The platform is not tied to a robot brand or a training recipe: any robot arm that provides URDF, state feedback, control and camera interfaces goes through the same capture → label → train → infer pipeline. Using lychee picking on the lab's own dual-arm robot as the example, this guide follows the data through the pipeline, from robot recording to trained model weights, using one real recording as the running example. Companion video: `Demo_Recording_to_Inference_20261204_EN.mp4` (1080p, 137 s). A Chinese edition of both is also available.

[TOC]

## 1. Pipeline {#pipeline}

<div class="flow">
<div><b>① Record</b><span>Teleoperation<br>3 cameras + 18-D joints</span></div>
<div><b>② MCAP</b><span>Raw recording file</span></div>
<div><b>③ Import & label</b><span>In-house data platform<br>per-arm subtasks</span></div>
<div><b>④ Clean</b><span>Keep valid segments</span></div>
<div><b>⑤ Export LeRobot</b><span>Train / validation</span></div>
<div><b>⑥ Training image</b><span>π0.5 + RTC<br>4 × A100</span></div>
<div><b>⑦ Checkpoint</b><span>Model weights<br>on-robot inference</span></div>
</div>

| Step | Where | Output |
|---|---|---|
| ① Record | Our own dual-arm robot, teleoperation | One recording per pick |
| ② MCAP | Saved and downloaded from the capture platform | `.mcap` file: three camera streams, joint states and commands |
| ③ Import & label | In-house data platform (this platform) | Per-frame subtask for each arm, success / failure, whether it may be learned |
| ④ Clean | This platform | Cleaning report: which frames of each recording can be trained on, and why |
| ⑤ Export LeRobot | This platform | LeRobot v2.1 dataset, with training and validation splits in separate folders |
| ⑥ Load training image | GPU training platform (4 × A100) | Training job |
| ⑦ Checkpoint | GPU training platform → local inference server | Model weights every 5,000 steps, deployed to the robot |

**Running example:** recording `#337 · 2026-12-02 11:54:35`, 955 frames (31.8 s). The left arm misses twice, grasps on the third try and places the lychee in the basket; the right arm holds the branch throughout. Recordings with a failure followed by a recovery are exactly the data that the usual approach throws away and that we can use.

### Any other robot arm works the same way

Lychee picking is only the first case. For a different arm, provide the four interfaces below; labeling, cleaning, export, training and inference stay exactly the same:

| Interface | What to provide |
|---|---|
| Robot description | URDF, degrees of freedom, joint names and frames |
| State and control | Joint-state topics, plus joint, end-effector or velocity commands |
| Vision | Number of cameras, resolution and timestamps |
| Safety | Joint limits, timeouts and emergency stop |

## 2. Step 1: Record on the robot (MCAP) {#record}

The operator teleoperates the dual-arm robot through one pick, starting and ending at the ready pose. After a miss the operator simply tries again without stopping the recording.

Each recording is one MCAP file containing, for the same moments in time:

| Content | Details |
|---|---|
| Three cameras | Head, left wrist, right wrist; 640×480 |
| Joint states and commands | Left arm 7 + left gripper + right arm 7 + right gripper + head 2 = 18 dimensions |
| Timestamps | On every message; used for alignment at import |

![The example recording, same moment on the head, left-wrist and right-wrist cameras](../datecollect/static/manual/img/record_3cam.jpg)

## 3. Step 2: Import into the platform {#import}

Start the platform (`bash 启动标注.sh`), open <http://127.0.0.1:8765>, choose a task and click "Import MCAP into task". Enter the MCAP path, a recording name and the task instruction.

<div class="figure-pair" markdown="1">

![Import dialog](../datecollect/static/manual/img/import_dlg.png)

<div markdown="1">

The import runs in the background. The platform:

- reorders the joints by name into the fixed 18-D layout;
- aligns the three cameras and the joints at 30 fps, using joint data no older than 100 ms and camera frames within 50 ms;
- rejects recordings with gaps instead of **inventing data**;
- records a fingerprint of the source file, so the same recording cannot be imported twice or end up in both the training and validation sets.

Bulk imports (for example the 160 recordings of #337) call the same interface from a script.

</div>
</div>

## 4. Step 3: Label {#label}

![Labeling view: three synced videos with one timeline per arm below](../datecollect/static/manual/img/wsc_2.png)

> **Labeling for the first time?** A step-by-step tutorial (in Chinese, with annotated screenshots) is in [人工标注教程](人工标注教程.md), also linked from the platform's top bar. It covers each screen area, where every subtask starts and ends, how to label missed grasps and retries, perturbation recordings, a pre-save checklist, and confirming AI drafts.

**How to label.** Play the video; when an arm starts a new phase, press the matching number key and a new subtask segment begins at the current frame. Each arm has its own timeline, and segment edges can be dragged to fine-tune.

| Key | Action | Key | Action |
|---|---|---|---|
| `Space` | Play / pause | `A` / `D` | Switch to left / right arm |
| `←` `→` | Previous / next frame | `P` | Perturbation gap start / end |
| `1`–`9` | Start that subtask on the current arm | `Ctrl` + `Z` | Undo |
| `Shift` + number | Start that subtask on the other arm | `Delete` | Delete the selected segment |

**Subtasks.** The Chinese names are used for labeling; the English names go into the training instruction:

| Subtask | English | Subtask | English |
|---|---|---|---|
| 接近 | approach the lychee stem | 调整恢复 | adjust and retry |
| 扶枝 | hold the branch steady | 空闲 | stay still |
| 抓取 | grasp the lychee stem | 复位 | return to the ready pose |
| 观察 | check that the lychee is held | 待确认 | uncertain (never trained on) |
| 放置 | place the lychee into the basket | | |

**Each segment also records** its outcome (success / failure / uncertain), quality, use (learn / analysis only / exclude) and attempt number. When the whole recording is labeled, choose its overall outcome and split (training / validation), tick the human-review box and save.

**Left-arm labels of the example recording:**

| Frames | Subtask | Label | Trained on? |
|---|---|---|---|
| 188–255 | approach | attempt 1 | yes |
| 256–273 | grasp | closed at the wrong spot: failure · excluded | **no** |
| 274–353 | check | pulls back empty, confirms the miss (attempt 2) | yes |
| 354–461 | adjust and retry | opens and re-approaches | yes |
| 462–479 | grasp | wrong spot again: failure · excluded | **no** |
| 480–661 | check, adjust and retry | attempt 3 | yes |
| 662–954 | grasp → check → place → reset | success | yes |

Right arm: approach (27–59) → hold the branch (60–828) → reset (829–954). Labeled this way, the model learns "notice the miss → open → try again" but never learns "close at the wrong spot".

**Perturbation gap (new in v0.4).** In some recordings a person deliberately moves the basket or the branch and the operator redirects, which teaches the model to watch the scene instead of replaying a memorized path. Pressing `P` once when the target starts moving and again when the operator starts redirecting excludes that short reaction gap (orange hatching below); the redirected motion afterwards is learned as usual.

![Perturbation gap](../datecollect/static/manual/img/02_perturbation_timeline.png)

## 5. Step 4: Clean the data {#clean}

Select recordings and click "04 Data cleaning". The platform computes the continuous segments of each recording that may be trained on:

- the recording must be human-reviewed and assigned to the training or validation split;
- a frame is trained on only if it is covered by a "valid + learn + success" segment (a recovery after a failure can be explicitly authorized);
- anything excluded, failed or uncertain cuts the recording; pieces are never spliced together, and pieces shorter than 50 frames are dropped;
- every camera's frame count is verified, and recordings from the same source cannot appear in both the training and validation sets.

<div class="figure-pair" markdown="1">

![Cleaning report for the example recording](../datecollect/static/manual/img/clean_dlg.png)

<div markdown="1">

**Result for the example recording:**

- 955 frames in total, **892 kept**, 63 removed;
- the removed frames are the two closes at the wrong spot (36 frames) and the first 27 frames, where neither arm has started moving;
- the rest is split by attempt into 3 segments: attempt 1 [27, 255], attempt 2 [274, 461], attempt 3 [480, 954].

The report gives the reason for every cut. Editing the labels afterwards invalidates the report, and the data must be cleaned again.

</div>
</div>

## 6. Step 5: Export LeRobot {#export}

Click "05 Export LeRobot" and choose the reviewed training mode. The platform **actually trims the data tables and all three videos** according to the cleaning result, and every segment becomes its own episode.

![Export LeRobot](../datecollect/static/manual/img/export_dlg.png)

| Exported content | Description |
|---|---|
| `dataset/train`, `dataset/validation` | Training and validation sets, each a standalone LeRobot v2.1 dataset |
| Per-frame `subtask_index_left` / `subtask_index_right` | Each arm's subtask, which training can add to the instruction |
| `meta/subtasks.jsonl` | Chinese and English subtask names |
| `meta/datecollect_annotations.json` | Which recording frames each episode came from, plus the full labels |

Current data (v4 export): 369 training episodes with 161,441 frames; 52 validation episodes with 21,809 frames.

## 7. Step 6: Load the VLA training image {#training}

Upload the `dataset/train` folder to the GPU training platform, choose "custom image", load the lab VLA training image `pi05-v6` and train on 4 A100 GPUs.

<div class="figure-pair" markdown="1">

![Training settings](../datecollect/static/manual/img/train_dlg.png)

<div markdown="1">

Click "06 Training image & submission" at the top of the platform:

1. copy the image address and the entrypoint;
2. fill in the experiment name, total steps and checkpoint interval, tick the training options, and copy the generated launch arguments;
3. on the GPU training platform, upload the dataset, create a training job and paste the image address, entrypoint and launch arguments. Ask the administrator for the image registry account.

**What the image contains:** the lab's openpi-based training code (with the 18-D dual-arm adaptation), the π0.5 base weights and the Python environment. About 25 GB, with no data or accounts inside.

</div>
</div>

**Options the lab image adds over a generic trainer:**

| Option | Effect |
|---|---|
| `--rtc-delay 10` | Simulates inference delay during training (RTC), so chunks join smoothly on the robot |
| `--subtask-dropout 0.5` | Adds each arm's current subtask to the instruction; half of the samples get only the overall task |
| `--state-noise 0.1` | Adds noise to the joint state, so the model relies more on the images and less on memorized joint values |
| `--trim-cut-tails` | Does not use the last 49 frames of a cut segment as samples, so the model does not learn to "stop here" |
| `--fsdp-devices 4` | Shards the training state across 4 GPUs, from 50 GiB to 12.5 GiB per GPU |

## 8. Step 7: Get the checkpoints {#checkpoint}

After submission the log shows the image pull, then normalization statistics (about 26 minutes), then `Step 0`, `Step 100` and so on. The loss is printed every 100 steps and a checkpoint (about 12 GB) is saved every 5,000 steps.

![Training loss](../datecollect/static/manual/img/loss_curve.png)

Current run (275 recordings, 160k frames, 30,000 steps): at 13:20 it had reached step 24,300, with the loss down from 0.16 to 0.0016 at about 1 second per step; it is expected to finish around 15:00.

After downloading a checkpoint, start the inference server on the local RTX 4090 and connect the robot client. An operator must be present at the robot with the emergency stop at hand.

## 9. Results and advantages {#advantages}

![Smooth inference: approach the stem → grasp → place into the basket (real time, at 8, 16 and 24 s)](../datecollect/static/manual/img/infer_smooth.jpg)

Seconds 83–107 of the demo video (at 1.5× speed) show one complete pick on the robot, starting from the ready pose so the two arms can be seen working together: the trained checkpoint drives the dual-arm robot with smooth inference, which computes the next chunk while the current one executes, so there is no pause between chunks. The right arm holds the branch; the left arm approaches the stem, grasps, places the lychee into the basket, and both arms return to the ready pose.

| | Usual approach | Our pipeline |
|---|---|---|
| Failed recordings | Whole recording marked failed and dropped | Only the failed close is removed; the recovery after a miss is still learned (example: 892 of 955 frames kept) |
| Dual-arm labels | One timeline | One timeline per arm, split with number keys during playback |
| Subtasks | Training sees only the overall task | Per-arm subtask on every frame, mixed with the overall task |
| Problem moments inside a recording | Cannot remove just a short piece | Mark it "exclude"; the export cuts it out automatically |
| Training | Generic trainer | Lab image: RTC training, joint-state noise, tail trimming, multi-GPU sharding |
| Inference | Chunks run one by one with pauses | Smooth inference, continuous motion |
| Traceability | — | Every export freezes the task, labels and cleaning report used |

## 10. Current data {#data}

| Capture task | Content | Train | Validation |
|---|---|---:|---:|
| #333 | One position, mostly first-try successes | 85 | 9 |
| #335 | Includes misses and recoveries | 27 | 3 |
| #337 | Four different positions, includes misses | 131 | 20 |
| Total | 275 recordings, about 1.9 hours, 3,113 labeled segments | 243 | 32 |

## 11. Next: reinforcement learning and simulation {#next}

Today the model learns only from human demonstrations. Next, a simulation platform and reinforcement learning join the same interfaces, so the model can practise and improve beyond the demonstrations:

| | What | Why |
|---|---|---|
| Simulation platform | Digital twins of the arm and the tree; randomized lighting, leaves and fruit positions | Practice data at scale; risky motions are tried in simulation first |
| Reinforcement learning | Autonomous rollouts with human correction; value / advantage learning | Knows which steps went well and which to fix; failures and recoveries become improvement signals |
| Closed loop | Learn basics from demos → practise in simulation → fine-tune on the robot → new data returns to the data platform | Keeps improving with use; same interfaces for any robot arm |

## 12. Known limitations and near-term plans {#limits}

**Current limitations:** the platform runs on one local machine without user accounts; recordings are imported one at a time in the interface; labeling is fully manual; the recording list has no filters or statistics; training data must be uploaded and jobs submitted by hand, and training progress is not shown in the platform.

**Near-term plans:**

1. Submit training, follow logs and loss curves, and download checkpoints directly from this platform, joining capture, labeling and training into one flow;
2. deploy on a lab server so several people can label at once;
3. automatic pre-labeling (grasp detection from gripper opening and the lychee stem), with people only checking the result;
4. show each checkpoint's validation results in the platform.

## Appendix: file locations {#files}

| Content | Location |
|---|---|
| Data platform code | `wency_project/datecollect` |
| Platform working data (labels, cleaning reports, exports) | `wency_project/datecollect/工作数据` |
| Source of this guide | `datecollect/docs/Platform_Guide_EN.md`; Chinese edition `平台使用介绍.md` |
| Perturbation recording guide (Chinese) | `datecollect/docs/扰动录制规范.md` |
| Training code | Lab VLA repository, branch `VLA_wency` |
| Demo videos | `vlavideo/自己训练/Demo_Recording_to_Inference_20261204_EN.mp4` and the Chinese edition |
