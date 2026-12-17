#!/usr/bin/env bash
# N parallel sessions of ONE build task through the Telecode proxy with the full Claude Code toolset (every tool, no
# permission prompts) and a headless page check the model may run itself. Scored by scorer/score_page.js afterwards, so
# the scores compare with build_round.sh (which gives the games only Read / Write / Edit / Glob / Grep).
# usage: OUT=data/realtest/<name> [TASK=voxel] [N=5] [TURNS=100] [WORK=D:/Projects/tcreal] bash tools/realwork/full_round.sh
set -u
export ANTHROPIC_BASE_URL=http://127.0.0.1:1235
export ANTHROPIC_API_KEY=sk-local-test
TC=$(cd "$(dirname "$0")/../.." && pwd -W 2>/dev/null || pwd)
# local Claude Code compacts at the server's per-conversation room (it would assume 1M for its model name)
export CLAUDE_CODE_AUTO_COMPACT_WINDOW=${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-$("$TC/telecode-venv/Scripts/python.exe" -c "import sys; sys.path.insert(0, sys.argv[1]); import llamacpp.config as c; print(c.conversation_window())" "$TC")}
R=${WORK:-D:/Projects/tcreal}
export CLAUDE_CONFIG_DIR=$R/.claude-cfg
SC=$TC/tools/realwork/scorer
OUT=${OUT:?set OUT}; TASK=${TASK:-voxel}; N=${N:-5}; TURNS=${TURNS:-100}; LIMIT=${LIMIT:-3000}   # LIMIT: seconds per session (900 for a speed A/B)
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd -W 2>/dev/null || pwd)
# the Chrome DevTools MCP of a normal session (the chrome-devtools-mcp plugin). Each session gets its own headless Chrome
# from scorer/devtools_chrome.js, with the fake pointer lock in every page (a real one grabs the desktop cursor), and the
# MCP connects to it instead of launching its own.
mcp_for() {  # $1 = session number; prints the MCP config path, leaves the helper's pid in $OUT/chrome$1/pid
  local c="$OUT/chrome$1"; rm -rf "$c"; mkdir -p "$c"
  node "$SC/devtools_chrome.js" "$c/endpoint" "$c/profile" > /dev/null 2> "$c/err" &
  cat /proc/$!/winpid > "$c/pid" 2>/dev/null || echo $! > "$c/pid"
  for _ in $(seq 1 100); do [ -s "$c/endpoint" ] && break; sleep 0.2; done
  echo "{\"mcpServers\":{\"chrome-devtools\":{\"command\":\"npx\",\"args\":[\"-y\",\"chrome-devtools-mcp@1.3.0\",\"--wsEndpoint\",\"$(cat "$c/endpoint")\"]}}}" > "$c/mcp.json"
  echo "$c/mcp.json"
}
mcp_stop() {  # $1 = session number: the helper and its Chrome, then the profile
  local c="$OUT/chrome$1"
  taskkill //PID "$(cat "$c/pid")" //T //F > /dev/null 2>&1
  sleep 1; rm -rf "$c/profile"
}

NOLIB="in one self-contained HTML file (no external libraries, CDNs, fonts or network requests of any kind)"
CHECK="To test it, run: node $SC/check_page.js index.html  (headless Chrome: prints page errors and console output, whether the canvas draws, runs a frame loop and reacts to mouse / keys, and saves a screenshot to check.png). The Chrome DevTools tools can also open it (file:/// URL). Make sure it works before you finish. Test pages only with check_page.js or the Chrome DevTools tools; do not write your own browser scripts that click the page (a real pointer lock in a headless browser grabs the desktop mouse)."
declare -A P
P[voxel]="Create index.html in this folder: an original first-person voxel block-building sandbox $NOLIB, rendering with WebGL directly. Generate a terrain of blocks, let the player walk with WASD, jump with Space and look around with the mouse (pointer lock), remove a block with left click and place one with right click. $CHECK"
P[voxelworld]="Create an original, feature-complete first-person voxel survival sandbox in this folder, playable by opening index.html from disk: no external libraries, CDNs, fonts or network requests of any kind, rendering with WebGL directly. Split the code over index.html and as many local .js files as you like, loaded with classic script tags (ES modules do not load from file://). Your own art and names throughout. Required: (1) an endless world streamed in chunks around the player as they walk, from seeded noise; (2) at least four biomes with their own surface blocks and plants, mountains, caves, ore veins underground, trees, and water at sea level; (3) per-chunk meshes with hidden faces culled, rebuilt only for chunks that change; (4) procedurally drawn pixel-art block textures in one texture atlas; (5) a day and night cycle that changes the sky colour and the lighting, plus distance fog; (6) walking with WASD, mouse look with pointer lock, jump, sprint, gravity and box collision against blocks, and a fly mode toggle; (7) an outline on the targeted block, left click breaks and right click places within reach; (8) broken blocks go into an inventory with counts, a 9-slot hotbar picked with 1-9 and the mouse wheel, and an inventory screen; (9) at least three crafting recipes; (10) at least one wandering creature with simple AI; (11) save and load of the world and player to localStorage; (12) a HUD with FPS, position and biome, and a pause menu. $CHECK"
P[sand]="Create index.html in this folder: a falling-sand physics toy $NOLIB with a canvas. Materials: sand, water, stone and at least one more of your choice. The user draws the selected material with the mouse; sand piles up and slides off slopes, water flows sideways and settles, stone stays put. Keys 1-4 switch material and the selected one is shown on screen. $CHECK"
P[dungeon]="Create index.html in this folder: an original turn-based dungeon crawler $NOLIB with a canvas. Random rooms joined by corridors, arrow keys move the player, monsters chase and fight the player, the player's HP is shown on screen, and stairs lead to the next level with the level number shown. $CHECK"
P[particles]="Create index.html in this folder: a particle physics simulation $NOLIB with a canvas. At least 500 particles with gravity, elastic collisions with the walls and with each other (use a spatial grid so it stays fast), and a mouse click applies an explosion impulse around the cursor. Show the particle count and the FPS on screen. $CHECK"

one() {  # $1 = session number
  local i=$1 d="$R/full/$TASK/$1"
  rm -rf "$d"; mkdir -p "$d"
  local mcp=$(mcp_for "$i")
  local t0=$(date +%s)
  ( cd "$d" && timeout "$LIMIT" claude -p "${P[$TASK]}" --max-turns "$TURNS" --output-format json \
      --permission-mode bypassPermissions --mcp-config "$mcp" > "$OUT/s${i}.json" 2> "$OUT/s${i}.err" )
  local rc=$? s=$(( $(date +%s) - t0 ))
  mcp_stop "$i"
  local sc=$(node "$SC/score_page.js" "$d/index.html" "$TASK" 2>/dev/null | tail -1)
  [ -z "$sc" ] && sc=$(node "$SC/score_page.js" "$d/index.html" "$TASK" 2>/dev/null | tail -1)
  local turns=$(python -X utf8 -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print(d.get('num_turns'), d.get('subtype'))" "$OUT/s${i}.json" 2>/dev/null)
  echo "{\"session\": $i, \"task\": \"$TASK\", \"exit\": $rc, \"s\": $s, \"turns\": \"$turns\", \"result\": ${sc:-null}}" >> "$OUT/scores.jsonl"
  # keep what the session built: the next round starts by emptying $d
  mkdir -p "$OUT/work/$i"; cp -r "$d/." "$OUT/work/$i/" 2>/dev/null
}

echo "start $(date +%T) task=$TASK n=$N turns=$TURNS limit=$LIMIT llama_log_bytes=$(stat -c %s "$TC/data/logs/llama.log" 2>/dev/null || echo 0)" >> "$OUT/rounds.txt"
# machine load every 30 s (real work shares the machine: the load is logged, not waited out)
( while [ ! -f "$OUT/.stop" ]; do
    powershell -NoProfile -Command "\$s=(Get-Counter '\Process(*)\% Processor Time' -ErrorAction SilentlyContinue).CounterSamples | ? { \$_.InstanceName -notin '_total','idle' }; \$t=(Get-Date).ToString('HH:mm:ss'); (\$s | Group-Object { \$_.InstanceName -replace '#\d+\$','' } | % { [pscustomobject]@{n=\$_.Name; c=[math]::Round((\$_.Group | Measure-Object CookedValue -Sum).Sum/100,1)} } | Sort-Object c -Descending | Select-Object -First 6 | % { \$_.n + '=' + \$_.c }) -join ' ' | % { \$t + ' ' + \$_ }" >> "$OUT/load.txt" 2>/dev/null
    sleep 30
  done ) &
LOADPID=$!
for i in $(seq 1 "$N"); do one "$i" & done
wait $(jobs -p | grep -v "^$LOADPID\$")
touch "$OUT/.stop"; wait "$LOADPID" 2>/dev/null; rm -f "$OUT/.stop"
echo "end $(date +%T)" >> "$OUT/rounds.txt"
[ -f "$TC/data/logs/llama.log" ] && cp "$TC/data/logs/llama.log" "$OUT/llama.log"
echo DONE >> "$OUT/rounds.txt"
