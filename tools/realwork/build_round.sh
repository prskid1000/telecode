#!/usr/bin/env bash
# 5 parallel build tasks through the Telecode proxy, scored by tools in scorer/ (accuracy + cache workload).
# usage: OUT=data/realtest/<name> REPS=3 [WORK=D:/Projects/tcreal] bash tools/realwork/build_round.sh   (see README.md)
set -u
export ANTHROPIC_BASE_URL=http://127.0.0.1:1235
export ANTHROPIC_API_KEY=sk-local-test
TC=$(cd "$(dirname "$0")/../.." && pwd -W 2>/dev/null || pwd)   # the Telecode checkout
# local Claude Code compacts at the server's per-conversation room (it would assume 1M for its model name)
export CLAUDE_CODE_AUTO_COMPACT_WINDOW=${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-$("$TC/telecode-venv/Scripts/python.exe" -c "import sys; sys.path.insert(0, sys.argv[1]); import llamacpp.config as c; print(c.conversation_window())" "$TC")}
R=${WORK:-D:/Projects/tcreal}                                      # scratch: build/<rep>/<task>, .claude-cfg
export CLAUDE_CONFIG_DIR=$R/.claude-cfg
SC=$TC/tools/realwork/scorer
OUT=${OUT:?set OUT}
REPS=${REPS:-3}
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd -W 2>/dev/null || pwd)   # absolute: the sessions run in other folders
PY=$TC/telecode-venv/Scripts/python.exe
NOLIB="in one self-contained HTML file (no external libraries, CDNs, fonts or network requests of any kind)"

declare -A P
P[sand]="Create index.html in this folder: a falling-sand physics toy $NOLIB with a canvas. Materials: sand, water, stone and at least one more of your choice. The user draws the selected material with the mouse; sand piles up and slides off slopes, water flows sideways and settles, stone stays put. Keys 1-4 switch material and the selected one is shown on screen."
P[voxel]="Create index.html in this folder: an original first-person voxel block-building sandbox $NOLIB, rendering with WebGL directly. Generate a terrain of blocks, let the player walk with WASD, jump with Space and look around with the mouse (pointer lock), remove a block with left click and place one with right click."
P[dungeon]="Create index.html in this folder: an original turn-based dungeon crawler $NOLIB with a canvas. Random rooms joined by corridors, arrow keys move the player, monsters chase and fight the player, the player's HP is shown on screen, and stairs lead to the next level with the level number shown."
P[particles]="Create index.html in this folder: a particle physics simulation $NOLIB with a canvas. At least 500 particles with gravity, elastic collisions with the walls and with each other (use a spatial grid so it stays fast), and a mouse click applies an explosion impulse around the cursor. Show the particle count and the FPS on screen."
P[code]="Write intervals.py in this folder with a class IntervalSet for half-open intervals [start, end): add(start, end) merges overlapping and touching intervals, ignores empty ones and raises ValueError when end < start; remove(start, end) cuts a range out; contains(x); total_length(); and iterating the set yields the merged (start, end) tuples in sorted order. Write your own pytest tests in test_intervals.py and run them with $PY -m pytest."

marks() { for f in proxy.log llama.log llama_prefix.jsonl; do p=$TC/data/logs/$f; [ -f "$p" ] && echo "$f $(stat -c %s "$p")" || echo "$f 0"; done; }

one() {  # $1 rep, $2 task
  local rep=$1 t=$2 d="$R/build/$1/$2"
  rm -rf "$d"; mkdir -p "$d"
  local tools="Read,Glob,Grep,Write,Edit"; [ "$t" = code ] && tools="$tools,Bash($PY -m pytest:*)"
  local t0=$(date +%s)
  ( cd "$d" && timeout 3000 claude -p "${P[$t]}" --max-turns 30 --output-format json --allowedTools "$tools" \
      > "$OUT/r${rep}_$t.json" 2> "$OUT/r${rep}_$t.err" )
  local rc=$? s=$(( $(date +%s) - t0 ))
  local sc
  if [ "$t" = code ]; then
    sc=$(cd "$SC" && INTERVALS_PY="$d/intervals.py" $PY -m pytest -q -p no:cacheprovider hidden_test_intervals.py 2>&1 | tail -1)
    sc=$(python -X utf8 -c "import re,sys; t=sys.argv[1]; p=int((re.search(r'(\d+) passed',t) or [0,0])[1]); f=int((re.search(r'(\d+) failed',t) or [0,0])[1]); e=int((re.search(r'(\d+) error',t) or [0,0])[1]); n=p+f+e or 18; import json; print(json.dumps({'score': round(10*p/18,1), 'passed': p, 'of': 18, 'raw': t}))" "$sc")
  else
    sc=$(node "$SC/score_page.js" "$d/index.html" "$t" 2>/dev/null | tail -1)
    [ -z "$sc" ] && sc=$(node "$SC/score_page.js" "$d/index.html" "$t" 2>/dev/null | tail -1)   # Chrome once gave no output
  fi
  echo "{\"rep\": $rep, \"task\": \"$t\", \"exit\": $rc, \"s\": $s, \"result\": ${sc:-null}}" >> "$OUT/scores.jsonl"
}

for rep in $(seq 1 $REPS); do
  echo "rep$rep start $(date +%T) $(marks | tr '\n' ' ')" >> "$OUT/rounds.txt"
  for t in sand voxel dungeon particles code; do one $rep $t & done
  wait
  echo "rep$rep end $(date +%T) $(marks | tr '\n' ' ')" >> "$OUT/rounds.txt"
done
echo DONE >> "$OUT/rounds.txt"
# llama.log starts again at every server start: keep this run's copy (the rounds.txt offsets refer to it)
for f in llama.log proxy.log llama_prefix.jsonl; do [ -f "$TC/data/logs/$f" ] && cp "$TC/data/logs/$f" "$OUT/$f"; done
