#!/bin/bash
# #56 arm TB: arm T's settings (time cost, 3,072 decisions) with the table baseline instead of the critic, on the code
# arm T2 ran (src, configs and bridge of 9dc7d8d plus the --baseline option). Then its heads on the same fixed states
# and the same 30 slots, as tools/exp/queue_T2.sh. $1 = training seed. One game server at a time.
set -euo pipefail  # a failed step stops the queue: `| tail -2` used to hide the runner's exit status
cd "$(dirname "$0")/../.." || exit 1
export PYTHONPATH=$PWD/src PATH=/home/sion/Documents/projects/RL_projects/Minecraft_learning/.venv/bin:$PATH
seed=$1
T=artifacts/exp/T-train-stone_pick R=artifacts/exp/T2-train-stone_pick N=artifacts/exp/TB-train-stone_pick-s$seed
stamp() { echo "$(date +%FT%T%:z) $*"; }
stamp "commit $(git rev-parse --short HEAD) dirty: $(git status --porcelain -- src configs bridge | wc -l)"
run() {
  name=$1; shift
  stamp "$name start"
  python -m mc_diamond.exp "$@" --output artifacts/exp/$name 2> artifacts/exp/$name.stderr | tail -2
  stamp "$name end"
  python3 tools/exp/summarize.py artifacts/exp/$name
}
run TB-train-stone_pick-s$seed --config configs/exp/stone_pick_time.yaml --train 3072 --eval-after 10 --baseline table --seed $seed
stamp "probe start"
python tools/exp/fixed_probe.py --traces "$T/before-*.jsonl.gz" --output artifacts/exp/probe-fixed-before-TB-s$seed.json \
  --heads $T/initial.safetensors $R/update-08.safetensors $R/update-16.safetensors $R/final.safetensors \
  $N/update-08.safetensors $N/update-16.safetensors $N/update-20.safetensors $N/final.safetensors 2> artifacts/exp/probe-fixed-before-TB-s$seed.stderr
stamp "probe end $?"
run TB-eval-stone_pick-s$seed-s11-30 --config configs/exp/stone_pick_time.yaml --heads $N/final.safetensors --eval-before 20 --eval-offset 10
python tools/exp/baseline_ev.py $N/summary.json
python3 tools/exp/paired.py
stamp "queue done"
