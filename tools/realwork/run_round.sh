#!/usr/bin/env bash
# Real Claude Code sessions through the Telecode proxy, 5 at a time (cache test workload, not a speed bench).
# usage: OUT=data/realtest/<name> [WORK=D:/Projects/tcreal] bash tools/realwork/run_round.sh   (see README.md)
# WORK holds ws1..ws5 (clones of this repo, origin removed) and optionally hm/ (another repo, read-only use) with its
# prompts in hm_task.txt / hm_followup.txt / hm_task2.txt; without hm/ that slot is skipped (4 sessions per round).
set -u
export ANTHROPIC_BASE_URL=http://127.0.0.1:1235
export ANTHROPIC_API_KEY=sk-local-test
TC=$(cd "$(dirname "$0")/../.." && pwd -W 2>/dev/null || pwd)
# local Claude Code compacts at the server's per-conversation room (it would assume 1M for its model name)
export CLAUDE_CODE_AUTO_COMPACT_WINDOW=${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-$("$TC/telecode-venv/Scripts/python.exe" -c "import sys; sys.path.insert(0, sys.argv[1]); import llamacpp.config as c; print(c.conversation_window())" "$TC")}
R=${WORK:-D:/Projects/tcreal}
export CLAUDE_CONFIG_DIR=$R/.claude-cfg
OUT=${OUT:?set OUT}
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd -W 2>/dev/null || pwd)   # absolute: the sessions run in other folders
PY=$TC/telecode-venv/Scripts/python.exe
TOOLS_TC="Read,Grep,Glob,Edit,Write,Bash(git diff:*),Bash(git status:*),Bash($PY -m pytest:*),Bash($PY -m py_compile:*)"
TOOLS_HM="Read,Grep,Glob,Write"
TC_NOTE="Use $PY to run Python (the venv has the dependencies)."

marks() {  # byte offsets of the logs, so the analysis reads only this round
  for f in proxy.log llama.log llama_prefix.jsonl; do
    p=$TC/data/logs/$f; [ -f "$p" ] && echo "$f $(stat -c %s "$p")" || echo "$f 0"
  done
}

session() {  # $1 label, $2 workspace, $3 tools, $4 prompt, [$5 resume id]
  local lbl=$1 ws=$2 tools=$3 prompt=$4 res=${5:-}
  local extra=(); [ -n "$res" ] && extra=(--resume "$res")
  local t0=$(date +%s)
  ( cd "$R/$ws" && timeout 3000 claude -p "$prompt" "${extra[@]}" --max-turns 40 --output-format json \
      --allowedTools "$tools" > "$OUT/$lbl.json" 2> "$OUT/$lbl.err" )
  echo "{\"label\": \"$lbl\", \"ws\": \"$ws\", \"exit\": $?, \"s\": $(( $(date +%s) - t0 ))}" >> "$OUT/sessions.jsonl"
}

sid() { python -X utf8 -c "import json,sys; print(json.load(open(sys.argv[1],encoding='utf-8')).get('session_id',''))" "$OUT/$1.json" 2>/dev/null; }

round() {  # $1 round name; then pairs of label|ws|tools|prompt|resume-label
  local name=$1; shift
  echo "$name start $(date +%T) $(marks | tr '\n' ' ')" >> "$OUT/rounds.txt"
  for spec in "$@"; do
    # the prompt may hold newlines and "|": cut the fixed fields off both ends
    local lbl ws tk prompt rl
    lbl=${spec%%|*}; prompt=${spec#*|}; ws=${prompt%%|*}; prompt=${prompt#*|}; tk=${prompt%%|*}; prompt=${prompt#*|}
    rl=${prompt##*|}; prompt=${prompt%|*}
    local tools=$TOOLS_TC; [ "$tk" = hm ] && tools=$TOOLS_HM
    local rid=""; [ -n "$rl" ] && rid=$(sid "$rl")
    session "$lbl" "$ws" "$tools" "$prompt" "$rid" &
  done
  wait
  echo "$name end $(date +%T) $(marks | tr '\n' ' ')" >> "$OUT/rounds.txt"
}

for w in ws1 ws2 ws3 ws4 ws5; do git -C $R/$w reset -q --hard && git -C $R/$w clean -qfd; done
HM=""; [ -d "$R/hm" ] && [ -f "$R/hm_task.txt" ] && HM=1
if [ -n "$HM" ]; then
  git -C $R/hm reset -q --hard && git -C $R/hm clean -qfd
  HMQ=$(cat "$R/hm_task.txt"); HMF=$(cat "$R/hm_followup.txt" 2>/dev/null || echo "Check your conclusion against the code once more and update NOTES.md.")
  HMQ2=$(cat "$R/hm_task2.txt" 2>/dev/null || echo "List the main data flows of this repository in NOTES2.md.")
fi

round A \
 "a1|ws1|tc|Add unit tests for proxy/media_fetch.py that cover an IPv6 loopback address, a link-local address and a redirect to a private address, in the style of the existing tests in tests/. Run them with pytest. $TC_NOTE|" \
 "a2|ws2|tc|Read llamacpp/auto_cache.py and explain how moe_hybrid_mib is planned in NOTES.md, then add docstrings to the functions in that file that have none. Check the file with py_compile. $TC_NOTE|" \
 "a3|ws3|tc|In tools/bench_analyze.py add a --json flag that prints one JSON object per run with the numbers the text output shows. Keep the text output unchanged. Check with py_compile. $TC_NOTE|" \
 "a4|ws4|tc|Review services/run/budget.py for bugs and edge cases. Fix real bugs only, add tests for them under tests/, and run your new tests with pytest. $TC_NOTE|" \
 ${HM:+"a5|hm|hm|$HMQ Investigate the code in this repository and write your findings and a proposed fix to NOTES.md. Do not change any other file.|"}

round B \
 "b1|ws1|tc|Look over your change once more, fix anything wrong, run the tests again and summarise what you did in three lines.|a1" \
 "b2|ws2|tc|Look over your notes and docstrings once more, correct anything wrong and summarise in three lines.|a2" \
 "b3|ws3|tc|Look over your change once more, fix anything wrong and summarise in three lines.|a3" \
 "b4|ws4|tc|Look over your change once more, fix anything wrong, run the tests again and summarise in three lines.|a4" \
 ${HM:+"b5|hm|hm|$HMF|a5"}

round C \
 "c1|ws1|tc|Find where proxy/conv_state.py stores its state and add a test that a corrupted state file is ignored. Run it with pytest. $TC_NOTE|" \
 "c2|ws2|tc|Explain how services/triggers handles fires missed while the app was down, with file and line references, in NOTES2.md. $TC_NOTE|" \
 "c3|ws3|tc|List functions in tray/qt_bg.py and tray/qt_stall.py that nothing calls, in NOTES.md, with how you checked. Do not delete anything. $TC_NOTE|" \
 "c4|ws4|tc|Add type hints to proxy/prefix_report.py without changing behaviour and run tests/test_proxy_prefix.py with pytest. $TC_NOTE|" \
 ${HM:+"c5|hm|hm|$HMQ2|"}

echo DONE >> "$OUT/rounds.txt"
for f in llama.log proxy.log llama_prefix.jsonl; do [ -f "$TC/data/logs/$f" ] && cp "$TC/data/logs/$f" "$OUT/$f"; done
