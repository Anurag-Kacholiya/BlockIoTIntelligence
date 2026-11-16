# Add-on after final task 1: Time-window features

**Goal:** give the models what one message cannot show: how its device has been sending in the last seconds. The edge
computes per-device statistics over 1, 5, 30 and 60 s windows of real time (ADR §7.2 and §8 step 7), the edge, fog and
cloud models are retrained with them, and the result is compared with the packet-only models of task 1.

Status: **complete (16 Nov 2026)**. The edge computes the features live, exactly as for training (verified on every
message of the test window), and every experiment of §4 was run. **They are not adopted by the deployed models:** on
this dataset they mostly identify the device and the recording, not the attack (§10.10). §2–§9 are the plan, written
before the experiments; §10 is what was built and measured.

---

## 1. What it is and why it matters

### The limitation before this add-on
- Every model classified one message at a time, from its own header fields. A flood, a scan or a brute-force attack
  is a pattern over many messages, which no single message shows.
- The ADR plans "rolling" and rate features at the edge (§7.2) and windowed features of 1/5/30/60 s for fog
  processing (§8 step 7). They had not been built: the edge feature-extraction module was missing (RQ-05 partly met).
- The fog already counted each device's messages over these windows, but only for its rate-based flood alerts, never
  as classifier input. With simulated time (mid-term) any window feature would have been an artefact; since task 1
  every message has its real time.

### What this add-on gives
- `src/edge/feature_extraction.py`: per-device window statistics, computed live by the edge for every verified
  message, and in batch for training, with identical results.
- Models of the edge, fog and cloud retrained with them, compared with task 1's on the same test rows.
- Checks that tell a real gain from a shortcut through the dataset's structure.

### Questions it answers in the final
1. Do time-window features improve attack detection, and attack-type identification?
2. Do the gains hold in another time window, with the attacks placed differently, and on devices never seen in
   training?
3. What does the live extraction cost the edge?

---

## 2. Pre-study: what we measured before building (16 Nov 2026)

| Fact | Consequence |
|---|---|
| The packet size is not stored (task 1 §10.9); the TCP payload length `tcp.len` is, and is an integer from 0 to 1,460 | Sizes are TCP payload bytes; window sums can be kept in exact integers |
| Each device's traffic always goes through the same edge (`crc32(device) % edges`) | An edge sees each of its devices' whole stream: it can keep their windows |
| One device, `dht11_temperature_humidity`, carries its own normal traffic **and all 14 attack captures** (attacks belong to the attacked segment, task 1 §3); each other device has one normal capture | Window statistics could learn *which device* is sending, and that device's identity almost decides the label |
| The realistic replay of tasks 1–3 starts every capture session at replay time 0 | For that device, all 14 attacks would run at once on top of its own traffic, which never happens |
| Per time window, the attacks total 10.2 / 2.1 / 2.3 h (train / validation / test), that device's normal traffic 17.6 / 2.4 / 4.3 h | The attacks can be replayed **one at a time over the victim's own traffic** in every window |
| ADR features without a sound source here: unique destinations (IP addresses are leakage columns), duplicate and verification-failure counts (always 0 on clean traffic), attack-score history (it would feed models' outputs back as inputs) | Not built; the five statistics of §3 cover counts, inter-arrival times and sizes |

---

## 3. Definitions used in this add-on

| Term | Definition |
|---|---|
| **Window features** | For each message, over the same device's messages in the last w ∈ {1, 5, 30, 60} s, the message itself included: `win{w}_count`, `win{w}_iat_mean` and `win{w}_iat_std` (gaps between consecutive messages, s; w when the message is alone), `win{w}_len_mean` and `win{w}_len_std` (TCP payload bytes); plus `last_iat`, seconds since the device's previous message, capped at 60. **21 features** |
| **Derived** | Computed by the edge after it has verified a message (ADR §8 step 7), attached as `event["derived"]`, never written into the device-signed payload |
| **Timeline layout** | Each device's normal sessions back to back; the attacked device's 17 attack sessions one at a time, in a seeded random order, spread evenly over its normal traffic and at least 61 s apart. A window then holds one attack and the victim's own traffic. Placement uses only the session cut points, so it never depends on which packets are replayed |
| **Overlay layout** | Every capture session starts at 0: the realistic replay of tasks 1–3 |

---

## 4. How we will do it

### Step 1: The extractor (`src/edge/feature_extraction.py`)
- `window_features`: a whole stream at once (sorted timestamps, prefix sums, binary search per window).
- `WindowExtractor`: one message at a time (a queue and running sums per device and window), for the edge.
- Both on integer microseconds and bytes, with the same floating-point operations, so they agree exactly.

### Step 2: The timeline (`replay_offsets`)
The timeline and overlay layouts of §3, for any time-split window.

### Step 3: Training data (`scripts/build_window_features.py`)
- For each time-split window, place all its labelled packets on the timeline and compute every device's features on
  that whole traffic, before de-duplication and sampling (like the session cut points).
- Join them to dataset v2's rows: view `real_time_windows` (split B) and the rows of every partition (split C).
- Robustness test sets, the same test rows with recomputed features: the attacks in another order; the overlay layout.
- Check the pipeline's own path: replay the whole test window as the pipeline does and run the live extractor.

### Step 4: Pipeline
- The edge computes the features for every verified message when its model uses them; fog and cloud read them.
- The realistic replay gets a `layout` option (`timeline` / `overlay`); every time-split view may score it.

### Step 5: Experiments
1. Retrain the four layers on `real_time_windows`: same models, settings and 300,000-row sample as task 1.
2. Score both model sets on the same 280,919 test rows; the window models also on the two robustness sets.
3. Compare with the validation scores, class by class.
4. Leave one device out (split C) with window features.
5. Replay the whole test window (3.15 M messages, timeline) through the pipeline with both model sets.

### Step 6: Figures, tables, tests, docs
Analysis tables (`scripts/analyze_window_features.py`), unit and integration tests, this document, README, project
guide, data usage.

---

## 5. Expected results

| # | Expected | Reason |
|---|---|---|
| 1 | Better detection of floods and of fast attacks running over the victim's traffic | They change the device's rate and payload sizes for seconds at a time |
| 2 | Little gain for slow attacks (a few messages per second) | The victim's own traffic (~70 messages/s) dominates their windows |
| 3 | A risk of shortcuts | Window statistics can identify the device (attacks only on one) and the recording (each attack captured separately, at its own rate). Checked by: validation vs test agreement, the attacks in another order, the overlay layout, leave-one-device-out, and how much the models rely on the window features |
| 4 | The live extractor costs the edge tens of microseconds per message | A few queue operations per window, in Python |

---

## 6. Risks and how we handle them

| Risk | Handling |
|---|---|
| Training and live features differ (train/serve skew) | One definition, two implementations proven equal: unit tests on random streams, and every message of the test window replayed through the pipeline's path |
| Windows see the future | Only messages up to the current one count; a unit test checks that later messages never change earlier features |
| The overlay of all attacks shapes the features | Timeline layout for training and testing; the overlay kept as a robustness test |
| A gain on one test window is luck | Validation window, reordered attacks, unseen devices |
| 16 GB of memory | Windows computed per device with prefix sums; replay events built one micro-batch at a time |

---

## 7. Effort and order
Extractor and tests, then training data and parity check, then training and the offline evaluations, then
leave-one-device-out and the pipeline runs, then documentation (1 day).

---

## 8. Definition of done

- [x] `src/edge/feature_extraction.py`: the features of §3, live and in batch, exactly equal. *(unit tests; every one of
  the test window's 3,150,383 messages through the pipeline's replay and the live extractor: identical)*
- [x] The edge computes them for every verified message when its models use them; fog and cloud use them.
  *(integration tests: equal to the batch features on the pipeline's stream; the whole test window replayed live)*
- [x] Models retrained with them and compared with task 1's on the same test rows, per layer and per class.
- [x] Shortcut checks: validation window, reordered attacks, overlay layout, leave-one-device-out, feature reliance.
- [x] Live cost measured.
- [x] A decision on the deployed models, with its evidence. *(not adopted, §10.10)*
- [x] Tests and documentation updated; all tests pass. *(132 tests)*

---

## 9. Note for the final report

Report the window features as **built, verified and rejected on evidence**. The test-split gains (cloud macro-F1
0.802 → 0.876) are not reliable: they come with collapses in another time window, near-total false alarms on an
unseen device, and a near-total reliance on the window features. The cause is the dataset's design, every attack
recorded on its own and on one device, so that a device's window statistics name the device and the recording. Using
window features soundly needs traffic where attacks happen inside normal traffic, on several devices.

---

## 10. Implementation and results (16 Nov 2026)

### 10.1 What was built

| Part | Files | What it does |
|---|---|---|
| Extractor | `src/edge/feature_extraction.py` | `window_features` (batch), `WindowExtractor` (live), `replay_offsets` (timeline / overlay), `feature_names` |
| Edge | `src/edge/service.py` | Computes the features for every verified message, in arrival order, when its model uses them (`event["derived"]`) |
| Models | `src/cloud/model_registry.py` | `DeployedModel.predict` reads the payload plus `derived` |
| Replay | `src/device/simulator.py`, `src/pipeline.py` | `RealtimeReplay(offsets_us=…)`; `run(layout=…)`; replay events built per micro-batch (a whole test window is 3.15 M messages) |
| Data | `scripts/build_window_features.py`, `configs/datasets.yaml` (`window_features`) | Views `real_time_windows` (+ its robustness test sets) and `data/splits/real_windows/canonical.parquet` |
| Evaluation | `scripts/run_realistic_eval.py` (`lodo --view`, `replay --view --layout --rows 0`), `scripts/analyze_window_features.py` | Leave-one-device-out and replays for any time-split view; the analysis tables |
| Tests | `tests/unit/test_feature_extraction.py` (6), `tests/integration/test_window_features.py` (3) | Live = batch exactly; windows by hand; per device and causal; timeline placement; the edge's features on the pipeline's stream; the timeline replay end to end |

### 10.2 Facts found while building
1. **The live and batch features are identical**, not merely close: on random streams with ties and long gaps, and on
   all 3,150,383 messages of the test window, replayed through `RealtimeReplay` and the live extractor.
2. **The device model is byte-identical** to task 1's (`device-decision_tree-c16091d72e51`): it has no window
   features, and its training rows are the same.
3. **Building events per micro-batch changes no result:** a 5,000-message replay still gives cloud macro-F1 0.7531 and
   2,389 alerts, as every task 3 run.
4. **A results-folder bug, fixed:** two separate evaluations with the same models wrote into the same folder, so the
   second overwrote the first. The script now refuses that; both robustness sets were re-scored in one call.

### 10.3 How the experiments were run
16 Nov 2026, all on dataset v2's time split:
- `build_window_features.py`: 88 s (8.1 GB peak): 14,701,691 / 3,150,366 / 3,150,383 packets in the train /
  validation / test windows.
- Training (`train_models.py` on `real_time_windows`): 126 s of fitting and validation scoring; leave-one-device-out:
  14 min (10 folds).
- Two whole-window replays: 4 min (packet features) and 8 min (window features).
- Results: `experiments/results/realistic_windows/`; the replays in `realistic_replay_real_time*_timeline-*.json`.

### 10.4 On the test rows, window features look much better

The same 280,919 test rows (split B). Macro-F1:

| Layer | Packet features (task 1) | Plus window features | Attacks in another order | Every session from 0 (overlay) |
|---|---:|---:|---:|---:|
| Device (binary) | 0.834 | 0.834 (same model) | 0.834 | 0.834 |
| Edge (binary) | 0.938 | **0.993** | 0.994 | 0.907 |
| Fog (15 classes) | 0.814 | **0.886** | 0.862 | **0.229** |
| Cloud (15 classes) | 0.802 | **0.876** | 0.860 | **0.299** |
| Cloud, attack vs normal | 0.941 | 0.984 | 0.986 | 0.833 |

The cloud model with window features is an MLP: validation selected it over the random forest (0.779 vs 0.750).

### 10.5 On the validation window, they are much worse

The models' validation scores, the ones that chose them (macro-F1):

| Layer | Packet features | Plus window features |
|---|---:|---:|
| Edge (binary) | 0.950 | **0.990** |
| Fog (15 classes) | 0.889 | **0.746** |
| Cloud, best candidate (15 classes) | 0.879 (random forest) | **0.779** (MLP) |

The fog, class by class (F1):

| Class | Packet features: validation / test | Plus window features: validation / test |
|---|---:|---:|
| DDoS_ICMP | 1.000 / 1.000 | **0.092** / 1.000 |
| MITM | 0.963 / 0.000 | **0.000** / 0.000 |
| Fingerprinting | 0.759 / 0.732 | **0.179** / 0.697 |
| Ransomware | 0.900 / 0.908 | **0.402** / 0.979 |
| SQL injection | 0.777 / 0.759 | 0.996 / 0.967 |
| XSS | 0.807 / 0.785 | 0.981 / 0.838 |
| DDoS_HTTP | 0.776 / 0.747 | 0.923 / 0.974 |
| Normal | 0.957 / 0.950 | 0.903 / 0.993 |

- With window features, classes **collapse in one window and are fine in the other** (DDoS_ICMP 0.09 / 1.00,
  Ransomware 0.40 / 0.98). Packet features give the same score in both.
- Each attack capture has its own rate and payload pattern, so its window statistics act as its fingerprint. Where a
  capture's pattern shifts between windows, its class fails. The test window happened to match training better.

### 10.6 The edge: real gains on fast attacks, and a device shortcut

Edge (binary), split B:

| | Packet features: validation / test | Plus window features: validation / test |
|---|---:|---:|
| Attacks detected | 90.6% / 91.1% | 98.9% / 99.6% |
| SQL injection, Password, Uploading, DDoS_HTTP detected | 73–76% / 75–78% | 99.3–100% / 99.2–100% |
| MITM / Ransomware detected | 98.6% / 62.5%; 94.4% / 94.7% | **1.4%** / 12.5%; **28.7%** / 98.8% |
| False alarms, the 8 never-attacked sensors | 1.04–1.33% / 1.07–1.37% | **0.00%** / **0.00%** |
| False alarms, the attacked device's own traffic | 0.59% / 1.97% | **8.82%** / **5.03%** |

- **Real:** fast attacks change the victim's rate and payload sizes, so they are caught almost always.
- **Shortcut:** on the 8 sensors that are never attacked, false alarms drop to exactly zero, while the attacked
  device's own messages are flagged more often. The model recognises the device, and only one device is ever attacked.
- **Unstable:** slow attacks depend on the window (MITM, Ransomware).

### 10.7 Unseen devices (split C): the shortcut breaks

False alarms on the held-out sensor's 100,000 normal messages:

| Held-out sensor | Edge: packet / window features | Fog | Cloud |
|---|---:|---:|---:|
| The 8 never-attacked sensors | 3.3–6.2% / **0.00–0.05%** | 0.02–0.85% / 0.00–0.02% | 0.08–0.91% / 0.00–0.97% |
| Temperature & humidity (the attacked device) | 16.6% / **98.4%** | 11.8% / **78.8%** | 12.1% / **54.5%** |
| Modbus | 36.2% / **89.5%** | 18.7% / **79.0%** | 20.2% / 1.6% |

Attacks detected in every fold: edge 99.4–99.8%, fog 99.0–99.7%, cloud 98.2–99.5% (packet features: 90.8–95.1%,
89.9–90.2%, 89.9–90.2%).

When the attacked device's normal traffic is left out of training, window-feature models flag almost all of it as
attack: they learned "traffic in this device's context is an attack", not what an attack looks like.

### 10.8 Where the models look

- **Reliance:** window features take **89.6%** of the edge forest's importance and **87.8%** of the fog's. The 41
  packet fields share the rest.
- **The overlay layout breaks them:** with every session from 0 (§10.4), the fog falls to 0.229 and the cloud to
  0.299. Window values they never saw in training (14 attacks at once) lead them astray; packet-only models are
  unaffected by the layout.
- **Placement matters a little:** with the attacks in another order, the fog loses 2.4 points (0.886 → 0.862).

### 10.9 Live in the pipeline: the whole test window

All 3,150,383 test-window messages (with real repeats), timeline layout, no blockchain, 10 devices, 2 edges, 1 fog:

| | Packet features | Plus window features |
|---|---:|---:|
| Macro-F1: edge / fog / cloud (15 classes) | 0.974 / 0.760 / 0.747 | 0.995 / 0.853 / 0.800 |
| Edge false alarms: the 8 never-attacked sensors | 1.07–1.29% | 0.00% |
| Cloud false alarms on the attacked device | 0.20% | 11.43% |
| Edge time per message | 0.017 ms | 0.057 ms |
| Throughput | 15,302 messages/s | 7,028 messages/s |

- The pipeline reproduces the offline picture, including the device shortcut.
- **Cost:** the live extraction adds ~0.04 ms per message at the edge. The rest of the throughput loss is the window
  run's cloud model, an MLP whose numerical library uses every core: CPU time rose even in the device stage, whose
  model is identical (0.003 → 0.053 ms per message).

### 10.10 Decision: not adopted by the deployed models

- The deployed models stay on packet features (task 1's `real_time` models). Every other experiment is unchanged.
- The evidence that the window features' gains are not trustworthy here:
  - classes collapse in the validation window while the test window looks good (§10.5);
  - an unseen device's normal traffic is flagged 54–98% of the time (§10.7);
  - 88–90% of the forests' importance falls on them, and a different traffic layout breaks the models (§10.8).
- The cause is the data, not the extractor. In Edge-IIoTset every attack was recorded on its own, on one device, so
  a device's window statistics identify the device and the recording. The models cannot learn from it what an
  attack looks like inside a device's normal traffic.
- What stays: the edge extractor (verified, tested), the timeline replay, and the views and scripts, so the features
  can be used as soon as suitable data exists. The fog's rate-based flood alerts are unchanged.

### 10.11 Expected vs measured

| # | Expected (§5) | Measured | Verdict |
|---|---|---|---|
| 1 | Better detection of floods and fast attacks | Edge: fast web attacks 73–78% → 99–100% detected, in both windows | Confirmed |
| 2 | Little gain for slow attacks | Slow attacks become unstable: MITM 98.6% → 1.4% detected on validation | Worse than expected |
| 3 | A risk of shortcuts | Device and recording shortcuts confirmed by every check (§10.5–§10.8) | Confirmed; decisive |
| 4 | Tens of microseconds per message | +0.04 ms per message at the edge | Confirmed |

### 10.12 Limitations and what remains
- **Mixing is ours:** the dataset has no attack inside normal traffic, so any mixture, timeline or overlay, is a
  construction. The timeline is the closer one to a real attack.
- **One seed, one feature set** (counts, gaps, payload sizes). Features relative to a device's own recent baseline
  (bursts, changes) might carry less device identity; testing them soundly needs the same data that is missing.
- **Not run with window features:** the random split (A), the uncapped data, the blockchain modes and device
  scaling (window rates change when a device's stream is split over replicas).
- **Next:** the final-phase plan is complete. What is left is listed in the project guide (§11.6).
