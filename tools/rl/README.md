# RL Tooling

This directory contains the SSF2 research-build instrumentation and command-line tools.

## Layout

- `patches/` — ActionScript replacements used to instrument the research SWF.
- `scripts/` — build automation for the instrumented SWF.
- `config/` — research-build configuration copied into the macOS payload.
- `diagnostics/` — bridge connectivity and input-application checks.
- `integration_tests/` — live-game smoke, replay, validation, and profiling commands.

## Prerequisites

- Java, with enough heap available for FFDec (`-Xmx4g`).
- The bundled `FFDec.app` and the baseline `build/SSF2.swf`.
- Python 3.10 or later. Create the project virtual environment and install the Python package with its `dev` extra for pytest; install the `rl` extra for Gymnasium- and Torch-dependent commands.
- A locally running instrumented game with an active match for bridge diagnostics and live integration commands.

## Build the Research SWF

From the repository root, run:

```sh
bash tools/rl/scripts/build_research_swf.sh
bash tools/rl/scripts/build_research_swf.sh --1312 "/path/to/SSF2.app/Contents/Resources"
bash tools/rl/scripts/build_research_swf.sh --hayven "/path/to/Project Hayven"
```

The default build patches the 1.4.0.1 SWF and deploys it with `config/autostart.json` to `.macos/payload/`. Passing `--1312` instruments a standalone 1.3.1.2 macOS `Resources` directory into `.macos/payloads/1.3.1.2/` (defaulting to `$SSF2_1312_HOME` when set). Passing `--hayven` instruments a Project Hayven Beta 1.6 directory into `.macos/payloads/hayven-1.6/` (defaulting to `$SSF2_HAYVEN_HOME` or the local Whisky bottle install) so Hayven `formatVersion = 2` replays run natively under macOS `adl -nodebug` without Wine. Research builds mute Flash master audio (`SoundMixer`) at startup.

## Diagnostics

### Offline Slippi transfer probe

With the `rl` extra and `onnx` installed, run from the repository root:

```sh
PYTHONPATH=tools/rl/scripts .venv/bin/python -m slippi_probe \
    models/marth_d18_ditto_v3.onnx models/exports/ssf2.zip models/slippi-probes/slippi-marth-probe.pt
```

Use a new output path. The importer checks the exact model digest because the
ONNX constants have positional names. The probe freezes three recurrent and
feed-forward blocks, training a new SSF2 state embedding, input projection
and 16-button head. The control freezes randomly initialized blocks with the
same trainable initialization and batch order. Neither uses the Melee input
encoder, controller decoder or 18-frame delay.

Add `--unfreeze-last` to train the last LSTM and its feed-forward layers
in both runs, keeping the first two blocks frozen. The checkpoint records
the flag and the final random control metrics alongside the Slippi results.

`--press-weight 5` weights only off-to-on gameplay bits fivefold during
training (default 1). Holdout BCE and threshold metrics remain unweighted.
For a matched comparison, pass the same `--press-budget K` to both runs:
`holdout/ranked_hits` counts correct presses among the top K logits across
the game for previously released buttons. This is an offline ranking metric,
not a live threshold. Divide hits by K for precision or by actual presses
for recall.

The default archive indices are 94 through 100 (human Marth vs CPU Marth);
override with `--indices TRAIN ... HOLDOUT`. The last replay is held out.
Training uses independent 80-tick windows. Evaluation runs the whole held-out
game with demonstrated previous inputs, predicting the next tick. These are
offline imitation metrics, not match results. The saved probe is **not** a
normal playback checkpoint: load its `weights` into `slippi_probe.policy()`.

### Hayven v2 non-Peach pilot

```sh
.venv/bin/python tools/rl/scripts/hayven_train.py "$REPLAY_DIR" "$HOLDOUT" pilot.pt --epochs 3
.venv/bin/python tools/rl/scripts/behavioral_clone.py play pilot.best.pt --fighter kirby --opponent peach --stage battlefield --temperature 1
```

Use a directory of 30 Hz two-player Hayven v2 recordings with empty CHKP
and complete VERI blocks. Select a whole Peach matchup inside it with one
uninterrupted human non-Peach demonstration for validation. Each eligible
human side is a separate perspective. Peach can be an opponent but is never
a target. Fighter identity is part of the policy context. For playback choose
a trained fighter supported by the AIR roster (Sheik is not selectable there).

The trainer uses the last VERI sample per tick before fighter updates,
the same tick's INPT target, and the previous tick's mask. It omits
transitions touching S_ATTACK or alternate C directions and resets memory
at gaps. Only native settings and buttons are represented. Playback masks
features absent or not equivalent in VERI, including net velocity. This
is a transfer experiment, not a claim of equivalent engine physics.

### Marth mirror self-play (AIR)

For a frozen Waiting Room baseline, pass the same checkpoint twice. To
compare an RL candidate, replace only the first checkpoint. Use a new CSV
path each time. No training occurs during evaluation.

```sh
.venv/bin/python tools/rl/scripts/evaluate_mirrors.py "$CANDIDATE" "$PARENT" \
    waitingroom.csv --stage waitingroom --pairs 10 --seed 100
```

Each pair swaps players (including cross-character checkpoints such as Peach vs.
Marth, resolved from checkpoint metadata or `--candidate-fighter` /
`--parent-fighter`) and their sampling streams together, with fresh memory per
game. Seeds govern policy sampling, not the entire AIR engine. Damage is dealt
by the named seat. Draws and timeouts are separate. Use different seeds for a
final held-out comparison.

```sh
WANDB_MODE=offline .venv/bin/python tools/rl/scripts/self_play.py "$MODEL" \
    marth-self-play.pt --stage battlefield --games 20 --rollout-games 4 --workers 2 \
    --kl-coef 0.05 --wandb-project ssf2-rl
```

Use a fixed-settings supervised GRU or TransformerLike checkpoint and a new
output path. By default (`--algorithm ppo`), `self_play.py` runs chunked
recurrent **PPO + GAE + Value Critic + BC-KL regularization** (`--gamma .99
--gae-lambda .95 --clip-eps .2 --kl-coef .05 --vf-coef .5 --ppo-epochs 4
--lr 3e-5`), keeping an analytic KL anchor to the frozen initial BC policy so
on-policy updates sharpen damage/KO conversion without policy collapse, while
playing `--anchor-opponent-prob 0.25` of games against the frozen BC anchor
(or against a fixed `--opponent-checkpoint`, including cross-character matchups)
and supporting up to 4 parallel AIR rollout workers (`--workers 1..4`). Pass
`--unfreeze-last` to also fine-tune the top recurrent block/layer, or
`--algorithm reinforce` for the legacy single-game head REINFORCE baseline.
Interactive Human-vs-Bot play is demonstrated in
[`notebooks/n6_play_vs_bot.ipynb`](../../notebooks/n6_play_vs_bot.ipynb).

### Model registry, skins, and in-game version tags

Trained BC and RL checkpoints are versioned sequentially (`marth-bc001`,
`marth-bc002`, `marth-bc003`, `samus-bc001`, `marth-rl001`, …) in
`models/registry.json`. Each entry automatically gets a short in-game overhead
and HUD tag (`BC003`, `RL001`) plus a deterministic alternate skin (`costume`
`0..5`, leaving `-1` classic base skin for Human Player 1 and automatically
avoiding skin collisions in ditto matches):

```sh
# List all registered models:
.venv/bin/python tools/rl/scripts/behavioral_clone.py models

# Register a new Colab or local checkpoint with the next sequential ID:
.venv/bin/python tools/rl/scripts/behavioral_clone.py register ~/Downloads/model.best.pt \
    --slug v2-moves-plat --parent marth-bc003 --notes "4,120 replays, embed_moves+platforms+version" --move

# Play, evaluate, or run PPO self-play by registry ID or selector (marth:latest, marth:best):
.venv/bin/python tools/rl/scripts/behavioral_clone.py play marth:latest --visible
.venv/bin/python tools/rl/scripts/evaluate_mirrors.py marth-bc004 marth-bc003 eval.csv --stage battlefield --visible
```

### Replay-backed save points

Rebuild the research SWF and use an unchanged two-human recording:

```python
from pathlib import Path
from contextlib import closing
from ssf2_rl import SSF2Env
from ssf2_rl.env.replay import ReplayPoint

point = ReplayPoint.save(Path("match.ssfrec"), tick=1417)
with closing(SSF2Env()) as env:
    original = point.restore(env, 90, player=2, policy=lambda state: None)
    neutral = point.restore(env, 90, player=2, policy=lambda state: 0)
```

Each restore replays the prefix, then calls the policy with completed state
`t` for input `t+1`. Return a full native mask (including desired settings,
no START) or `None` to use that tick's original input. The other player's
inputs remain recorded. The returned episode includes the prefix; use
`neutral.frames[point.tick:]` for the branch. The horizon must fit in the
recording and the match can end early. The replay file is never edited.
Restore time grows with the tick; this is not an in-memory engine snapshot.
Reset or reconstruct any external policy memory separately per attempt.

### Parallel reactive benchmark (macOS AIR)

Rebuild the research SWF first. With `MODEL` pointing to a GRU checkpoint:

```sh
.venv/bin/python tools/rl/scripts/parallel_checks.py "$MODEL" --workers 1 --separate-writes
.venv/bin/python tools/rl/scripts/parallel_checks.py "$MODEL" --workers 1
.venv/bin/python tools/rl/scripts/parallel_checks.py "$MODEL" --workers 3 --ticks 500
```

Workers use temporary descriptors with the three supported alternate AIR IDs
and loopback ports 4660 through 4662. Leave those instances and ports free.
The initial window is hidden unless `--visible` is given. This is not a
display-free runtime: `StageData.stepResearchFrame` calls `PERFORMALL`, and
`InteractiveSprite` uses timeline frames and platform shape hit tests.
Each match has its own GRU memory and sampling seed. Throughput counts all
worker ticks over wall time after 25 warmup steps, not startup or reset.
Inference is independent per worker, not batched.

`SSF2Env(..., lockstep=True, lockstep_mode="synchronous", coalesce_inputs=True)`
sends all players' input lines and the step command in one socket write. The
benchmark uses this by default. Normal environments retain separate writes.
Both paths wait for one state per tick, without action repeat.

### Timing and replay consistency

After rebuilding and restarting the research game, run either or both:

```sh
.venv/bin/python tools/rl/scripts/simulator_checks.py --checkpoint "$MODEL" --ticks 500
.venv/bin/python tools/rl/scripts/simulator_checks.py --replay "$REPLAY" --batches 256 256 64
```

The benchmark warms up 25 ticks, then measures 50 independent no-step
acknowledgements and synchronous Marth vs CPU Lloyd steps per transport.
Engine time is the AIR millisecond timer from synchronous frame entry to the
tick callback, before reply construction. Policy time excludes observation
building. Other time includes scheduling, serialization, communication and
environment work. The no-step RTT is a separate control, not an additive cost.

Repeat `--replay` for multiple two-player files. Each batch size starts a fresh
native playback. The first is the reference; repeats must match frame count,
tick sequence, pause/end flags and all decoded fighter fields by player ID.
The first mismatch fails the command. This checks recorded precision, not
hidden state. Replay speed includes startup and episode transfer.

Run either command after starting a match in the research build:

```sh
.venv/bin/python tools/rl/diagnostics/wait_for_bridge.py
.venv/bin/python tools/rl/diagnostics/diagnose_bridge.py
```

Only one bridge client can be connected at a time. `diagnose_bridge.py` disconnects any notebook client while it runs.

## Integration Commands

These commands require the appropriate game state described by each CLI:

```sh
.venv/bin/python tools/rl/integration_tests/smoke_test.py
.venv/bin/python tools/rl/integration_tests/profile_step.py --frames 300
.venv/bin/python tools/rl/integration_tests/test_replay.py
.venv/bin/python tools/rl/integration_tests/validate_research_env.py
```

The replay command uses its configured `.ssfrec` path. The other commands require a live bridge connection.

## Bot inputs

`PolicyBot` callbacks return a native integer controls mask, not a preset name
or index. Combine inputs with bitwise OR, for example `RIGHT | JUMP | ATTACK`.
`START` (pause) is not accepted from a policy. Direct Gym actions still use a
22-element binary vector in native bit order; leave the `START` position at
zero when driving it from a learned policy.

## Marth vs. Lloyd behavioral cloning baseline

**Accelerated training.** `train --device auto` (the default) selects CUDA, then
Apple MPS, then CPU. Compare epoch pairs/s after warm-up against `--device cpu
--threads 4` (default: one thread). Small runs may be faster on CPU. The MLP
sanity check stays on CPU. `--batch-size` defaults to 256 MLP frames or 32
recurrent windows. The full dataset must fit on the chosen device.

**Colab.** From the repo root, substitute your replay paths and add your usual
`--extra-train`, architecture and feature flags:

```sh
.venv/bin/python tools/rl/scripts/behavioral_clone.py train TRAIN.ssfrec HOLDOUT.ssfrec ssf2.zip \
    --cache-dir ~/.cache/ssf2-bc --colab-zip --sharded
```

This reuses cached captures, runs the local game for missing captures (recycling
each AIR worker every `--recycle-every 150` replays so Flash heaps stay flat),
then exports the trainer, Python package, and model flags without training.
Adding `--sharded` packs all training sequences into contiguous memory-mapped
`.npy` arrays (`xs.npy` `float16`, bit-packed `ys_packed.npy` / `prevs_packed.npy`
`uint32`) instead of thousands of individual `.ssfrec`/`.npz` files, and
`train MODEL.pt --manifest training.json` loads either sharded or replay-list
archives without hitting CLI argument or RAM limits across 50k+ perspectives
(you can also pack/train locally with `--shard-dir DIR`). Use `--capture-only`
instead to populate just the cache (or cache + `--shard-dir`). Keep the archive
private. Upload `ssf2.zip` to My Drive, open [the notebook](behavioral_clone.ipynb)
in Google Colab, select a GPU runtime and run both code cells. Set epochs, batch
size and AMP in the notebook. Download `model.best.pt` or `model.pt` from
`My Drive/ssf2-checkpoints/run-01` for local playback.

For recurrent training, `--amp` enables CUDA mixed precision (PyTorch 2.3+).
`--eval-every N` spaces out best-checkpoint and W&B evaluations; the final
epoch always runs validation. `--save-latest` writes a separate resumable
snapshot each epoch. To continue, use `--resume model.latest.pt` with the
same inputs, architecture, batch size and AMP setting, increasing `--gru-epochs`
to the desired total. To fine-tune a pretrained `.pt` or `.best.pt` checkpoint on
a new replay split or specialist character (for example pretraining a universal
`--fighter all --match-context` model across 50k+ perspectives and fine-tuning
`--fighter samus --init-from universal.best.pt --lr 1e-4`), `--init-from`
automatically adapts `--match-context` vocabularies (`stages`, `opponents`,
`fighters`, and `--version-context` `versions`) as well as `--embed-moves`
motion embedding rows by label name.
Pass `--player-name TAG` to restrict demonstrations to specific in-file player
tags (case-insensitive), or comma-separate `--fighter peach,marth,sheik,samus`.
In Colab set `resume = True` and reuse the run name.

With the `rl` extra installed and the research build available, pass two
different Marth vs. Lloyd replays from the same stage. The first is for
training; the whole second replay is held out. The script selects the target
fighter's slot (default `--fighter marth`; pass e.g. `--fighter peach`, repeat
`--fighter` or pass `--fighter all` with `--match-context` for multi-fighter
policies), checks replay timing, and trains on 18 next-tick controls (no pause).
`JUMP`, `JUMP2`, and `JUMP3` share the `JUMP` label, and `SHIELD` and `SHIELD2`
share the `SHIELD` label. `TAP_JUMP` stays separate. Existing 19- and 21-output
checkpoints, 38-feature (`v1`) checkpoints, and 19-column `.npz` caches remain
compatible without recapture. New captures (`CACHE_VERSION = 2`) record 60 base
continuous features—adding per-fighter invincibility, intangibility, hitlag,
IASA, remaining jumps, and held-item flags plus nearest incoming and owned
projectile/thrown-item relative coordinates and velocities (`RLB3`/`EPI0`
layout 2). Reusable models, feature builders, and checkpoint loaders live in
`ssf2_rl.bc`.
It prints per-input precision and recall and compares against repeating the
previous saved input, a baseline with access to the demonstrator's last input.
Repeat `--extra-train MATCH.ssfrec` to add more training replays. The report
also scores new presses separately: a bit must be off at the current saved
tick and on at the next tick. A held input does not count as a new press.
Pass `--mixed-opponents` to pool two-player Marth replays across opponents
and stages. Keep a separate Marth vs. Lloyd replay for evaluation; live
playback uses its stage and a Lloyd CPU.
CPU opponents are supported, including Marth mirrors. Each replay must contain
at least one active human Marth; a two-human Marth mirror supplies both player
perspectives. Both perspectives stay in the same replay-level training split.
`TRAIN.ssfrec` and `--extra-train` accept either `.ssfrec` files or directories
(searched recursively for eligible two-player human-Marth replays, excluding
duplicates, AFK streams, and `HOLDOUT.ssfrec`). Uncached replays are grouped by
recorded game version (`1.3.1.2`, `1.4.0.1`, etc.) and captured with the
matching staged payload; pass `--version VERSION` to restrict training versions
or `--capture-workers N` (`1..4`) to capture uncached replays across parallel
hidden AIR workers. Opponents recorded as `random` use the unknown opponent
encoding rather than a guessed character.

```sh
.venv/bin/python tools/rl/scripts/behavioral_clone.py train TRAIN.ssfrec HOLDOUT.ssfrec marth-lloyd.pt
.venv/bin/python tools/rl/scripts/behavioral_clone.py play marth-lloyd.pt --visible
```

Add `--cache-dir ~/.cache/ssf2-bc` to `train` to save validated replay
examples and reuse them across runs. Keep passing the original replay
paths: entries are keyed by file contents (and player slot for two-human
Marth mirrors), and the holdout still cannot appear in training. Cache hits
don't launch the game; misses are captured and saved. Add `--cache-only` to
require all entries to exist and train entirely offline. The cache also reads
the original pooled experiment's
`.npz` captures from the directory you pass.

Use a fresh cache directory when switching game builds if you want to
recapture observations. Omit `--visible` for a synchronous live smoke test.
Live playback and uncached capture take over the single research bridge
connection.

### Sequential imitation

Add `--gru-epochs 8` to the same training command to use a two-layer
256-unit GRU instead of the MLP. It shuffles batches of 32 contiguous
80-tick windows, resets memory at each window, and masks padded tails.
Windows never cross replay boundaries. The input is the observation and
19 controller bits at tick t; the targets are the independent bits at t+1.

```sh
.venv/bin/python tools/rl/scripts/behavioral_clone.py train TRAIN.ssfrec HOLDOUT.ssfrec gru.pt --gru-epochs 8 --cache-dir ~/.cache/ssf2-bc --cache-only
.venv/bin/python tools/rl/scripts/behavioral_clone.py play gru.pt --temperature 1 --seed 0 --visible
```

Offline scores use the human's previous inputs and a 50% threshold. Compare
against repeating those inputs. Live play starts with neutral input and
fresh memory, then feeds back the bot's own buttons throughout the match.
The default temperature of zero thresholds predictions; positive values
sample each button independently. The seed controls sampling, not the CPU.

### Fighter action states

Use `--embed-states` with `--gru-epochs` to learn a shared 59-by-16
embedding table for the engine's `CState` IDs. The GRU receives 38 existing
features, 16 learned values for each fighter (self first), and 19 previous
buttons. These are broad states such as running or attacking, not individual
move names. The controller outputs do not change.

Rebuild with `bash tools/rl/scripts/build_research_swf.sh` and restart the
research game before first capture. The binary bridge stores `state + 1`
above the five status bits; zero in the upper bits indicates a legacy capture.
Run without `--cache-only` once: the old observations lack these IDs.
The new `v1-states/` cache stores raw IDs, not learned vectors, and can be
reused for subsequent runs. Playback selects the observation layout from
the checkpoint. Without `--embed-states`, the original workflow is unchanged.

### Conditional buttons and matchup context

Two optional GRU flags work independently and reuse the same replay caches:

- `--autoregressive` predicts right, left, up, down, dash, jump, then the
  remaining buttons in native bit order. Each logit gets a learned additive
  contribution from earlier pressed buttons. Training uses demonstrated
  choices for the earlier bits only; evaluation and play use the model's
  own choices. All 19 decisions still form one mask per tick. This is not
  a hard constraint against opposing directions.
- `--match-context` adds one-hot stage and opponent IDs (plus fighter IDs in
  multi-fighter runs, and game build versions `1.3.1.2` / `1.4.0.1` / `hayven-1.6`
  when `--version-context` is enabled) from replay metadata.
  The checkpoint stores training-only vocabularies. Unknown IDs give an
  all-zero vector for that field. Live play defaults to the holdout stage
  and Lloyd; `--stage`, `--opponent`, `--fighter`, and `--game-version` set
  both the game and model context.

Two more optional GRU flags can be combined with either of the above:

- `--fixed-settings` keeps `TAP_JUMP`, `DT_DASH` and `AUTO_DASH` as
  conditioning inputs, not targets. Each replay must have constant settings.
  The model predicts 16 gameplay bits. Live play locks the most frequent
  complete profile by training ticks, saved with the checkpoint. Offline
  evaluation uses the demonstrator's profile, not a translated input stream.
- `--stateful` shuffles groups of replays, not individual windows. The GRU
  carries memory forward within each replay, detaching gradients every 80
  ticks. Finished replays drop out of the batch; their memory is never reused.

### Mirroring and ledge awareness

- `--mirror` adds a separate reflected training sequence for each replay on
  a stage in `MIRROR_STAGES`. New recurrent checkpoints record this list
  in `mirror_stages` for comparisons. It reflects both fighters about the
  ledge midpoint, swaps horizontal inputs including C-stick in history and
  labels, and never augments the holdout. Other stages keep their originals.
- `--geometry` adds signed distances from both ledges, height above the hang
  line and a horizontal outside flag for each fighter. These use measured
  static hang positions (with version-aware `draculascastle` ledges when
  `--version-context` is active), not a collision map or a scripted recovery rule.
  Supported stages are listed in `LEDGES` in `scripts/behavioral_clone.py`.
  Unmeasured stages raise an error when geometry is enabled.
- `--platforms` adds 10 features (`5` per fighter: `has_platform`, signed left/right
  platform-edge offsets `dl`/`dr`, surface `dy`, and horizontal alignment flag)
  relative to the nearest static elevated platform in `PLATFORMS` (all zeros on
  platformless stages like `finaldestination` and `waitingroom`).

All three flags require `--gru-epochs`, reuse `-unclipped` caches without
recapture, and derive features on the fly during window fetching and live play.

### Animation and move embeddings

`--embed-moves` requires `--gru-epochs` and includes `--embed-states`.
It adds the animation label, attack label and animation frame number for
each fighter. Both labels use a shared 16-dimensional embedding table;
frame numbers are divided by 60 without clipping. Pass `--max-motion-vocab K`
(e.g. `512` or `1024`) to cap the embedding table to `""` (`1`) plus the top
`K - 1` most frequent training labels, mapping rare tail animations to `<unk>` (`0`).
The checkpoint stores the training vocabulary. Missing labels and unseen labels are distinct.

Rebuild with `bash tools/rl/scripts/build_research_swf.sh` and restart
the research game. Omit `--cache-only` on the first capture. The new
`-moves` cache stores replay-local labels, remapped for each training split.
Playback automatically selects the saved layout. Older captures and
checkpoints still work for models without this option.

### TransformerLike, recurrent size and Weights & Biases

Add `--tx-like --gru-epochs 8 --hidden-size 128 --layers 3 --stateful
--fixed-settings --autoregressive --save-best` to the training command for a
[Slippi-AI TransformerLike](https://github.com/vladfi1/slippi-ai/blob/main/slippi_ai/jax/networks.py)
backbone. Each block adds an LSTM output (not self-attention), then a
pre-normalized 4x GELU feed-forward residual with a zero-initialized output.
Both LSTM states carry across consecutive windows. The controller head is
independent of this choice. Playback and self-play infer the architecture
from the checkpoint; pass the `.best.pt` file to self-play after imitation.

`--residual-head` selects a residual autoregressive controller instead of the
additive `--autoregressive` head. It implies autoregression and keeps the same
button order. Each tick starts with a fresh 128-value projection of the GRU.
Each button reads that vector and its own previous bit. Its demonstrated
(training) or generated (playback) choice adds a learned vector before the
next prediction. Updates start at zero. The game still receives one mask.
Playback reads the head type from the checkpoint.

`--lstm-head` is an alternative to `--residual-head` for either recurrent
backbone. It implies autoregression. Each frame's projected features initialize
both hidden and cell state of a 256-unit controller LSTM. Each button reads
the hidden state and its previous-frame bit. A 32-value embedding of the
button and its demonstrated or sampled outcome updates the LSTM before the
next decision. Only the backbone carries memory between frames.

Defaults are `--hidden-size 256 --layers 2`, including for older checkpoints.
For a wider run add `--gru-epochs 8 --hidden-size 512 --layers 2` to training
(replace any existing epoch option). Playback reads dimensions automatically.

Add `--save-best` to keep the earliest GRU epoch with the lowest teacher-forced
holdout BCE as `model.best.pt` alongside the final `model.pt`. This works
without W&B. That replay is now validation data for checkpoint selection;
use separate games to assess playing strength.

Logging is optional. From the repo root install `pip install -e './python[rl,tracking]'`.
Run `wandb login` for online tracking or set `WANDB_MODE=offline` for local
logging. Add `--wandb-project ssf2-bc` to GRU training; set `WANDB_NAME` to
label the run. Sync a local run later with `wandb sync <offline-run-directory>`.
Each epoch logs train and holdout BCE (teacher-forced), deterministic holdout
exact mask, micro-F1 and new-press counts, precision and recall (undefined
ratios omitted). Decisions use human previous inputs but generated same-tick
buttons. These are not live match metrics. Replay files and checkpoints are
not logged as artifacts.

```sh
.venv/bin/python tools/rl/scripts/behavioral_clone.py train TRAIN.ssfrec HOLDOUT.ssfrec combined.pt \
  --extra-train OTHER.ssfrec --mixed-opponents --gru-epochs 8 --embed-states \
  --autoregressive --match-context --cache-dir ~/.cache/ssf2-bc --cache-only
.venv/bin/python tools/rl/scripts/behavioral_clone.py play combined.pt --stage battlefield --opponent lloyd --temperature 1
```
