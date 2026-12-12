# tools/agent_load_test.sh TASK: five Claude Code agents at once against the local model through telecode's proxy (:1235), each in
# its own empty folder under $ROOT/TASK/aN, each with a different app variant and instruction style; the real-workload check of a tuned profile (n = 5).
# usage: ROOT=D:/scratch/agent-load [MINUTES=50] [TURNS=60] bash tools/agent_load_test.sh dungeon|physics|research
# needs: telecode running (proxy :1235, the model loaded by its supervisor). Writes $ROOT/TASK/aN/{out.json,err.txt,time.txt}.
set -u
TASK=${1:?task: dungeon|physics|research}
ROOT=${ROOT:?set ROOT=<folder outside the repo>}
MINUTES=${MINUTES:-50}
TURNS=${TURNS:-60}

case $TASK in
  # five different apps (VARIANTS) x five instruction styles (STYLES): agent i gets variant i with style i
  dungeon)
    BRIEF="Build a small original browser game in this folder: one index.html plus JavaScript files, no build step and no external libraries, runnable by opening index.html. It needs a start, a win and a loss, health or lives shown on screen. The game:"
    VARIANTS=("a turn-based ASCII roguelike: a generated map of rooms and corridors drawn in characters, arrow-key movement, enemies that act after each player move, potions and a weapon to pick up, stairs to the next level."
              "a real-time top-down dungeon on a canvas: WASD movement, enemies that chase the player, a sword swing on the space bar, keys that open locked doors, an exit room."
              "a card-based dungeon: each room is a hand of cards (monsters, weapons, potions) the player resolves one by one, health and a weapon durability, a run of ten rooms."
              "a grid puzzle dungeon: push blocks onto pressure plates to open doors, traps that move each turn, five hand-made levels with a level select."
              "a dungeon with a party of three heroes (fighter, mage, healer) in turn-based battles against enemy groups between rooms, each hero with two skills and mana.")
    STYLES=("Keep it short and simple." "Write a short design spec in SPEC.md first, then implement it exactly." "Work test-first: write unit tests for the game logic in tests.js runnable with node, then the game, and make the tests pass." "First write PLAN.md with numbered steps, then do the steps in order, checking each one off." "Use as little code as you can while meeting every requirement; no comments that only restate the code.") ;;
  physics)
    BRIEF="Build a small physics simulation in JavaScript in this folder, no external libraries, with a demo.html that shows it on a canvas and runs by opening it. The engine:"
    VARIANTS=("2D rigid bodies: circles and axis-aligned boxes with mass and velocity, semi-implicit Euler with gravity, circle-circle, box-box and circle-box collision detection, impulse response with restitution and friction; the demo drops a few dozen shapes onto a floor."
              "a mass-spring soft body: point masses joined by damped springs, a jelly cube and a jelly ball that fall, bounce and deform; the user can drag points with the mouse."
              "Verlet cloth: a grid of particles with distance constraints solved iteratively, pinned at the top, wind, tearing when a constraint stretches too far, mouse to cut it."
              "a 2D particle fluid with smoothed-particle hydrodynamics: density and pressure, viscosity, gravity and walls, a few hundred particles poured into a box."
              "constraints and joints: ropes, chains and a pendulum built from distance and pin constraints, a Newton's cradle, energy shown on screen so its conservation can be checked.")
    STYLES=("Keep it short and simple." "Write a short design spec in SPEC.md first (data structures, step order, the maths), then implement it exactly." "Work test-first: write tests for the maths and the invariants (conservation, no tunnelling) in tests.js runnable with node, then the engine, and make the tests pass." "First write PLAN.md with numbered steps, then do the steps in order, checking each one off." "Use as little code as you can while meeting every requirement; no comments that only restate the code.") ;;
  research)
    BRIEF="Research this topic on the web with your search tool and write a report to REPORT.md in this folder: sections with headings, every factual claim backed by a numbered source with its URL in a Sources list at the end, and a short section on open questions. Topic:"
    VARIANTS=("black hole information paradox and the current proposed resolutions"
              "Hawking radiation: the theory, analogue experiments and what has been observed"
              "imaging black holes: the Event Horizon Telescope results for M87* and Sgr A* and what they test"
              "the firewall paradox, black hole complementarity and ER=EPR"
              "black hole thermodynamics: the four laws, Bekenstein-Hawking entropy and holography")
    STYLES=("About 800 words, for a general reader." "About 1500 words, for a physics student; include the key equations." "A structured brief: a one-paragraph summary, then bullet points per section, then the sources." "First write OUTLINE.md with the sections and the questions each answers, then research and write the report to it." "As a comparison table of the competing theories (claim, evidence, status, key papers) followed by a short discussion.") ;;
  *) echo "unknown task $TASK"; exit 2 ;;
esac

# the claude-local tool of settings.json: the proxy, the local model, no prompt caching headers, PowerShell tool
export ANTHROPIC_BASE_URL=http://localhost:1235 ANTHROPIC_AUTH_TOKEN=local ANTHROPIC_MODEL=qwen4-35b-a3b
export BASH_DEFAULT_TIMEOUT_MS=1800000 BASH_MAX_TIMEOUT_MS=3600000 DISABLE_PROMPT_CACHING=1
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1 CLAUDE_CODE_ATTRIBUTION_HEADER=0
export CLAUDE_CODE_USE_POWERSHELL_TOOL=1 CLAUDE_CODE_MAX_OUTPUT_TOKENS=8192 ENABLE_TOOL_SEARCH=false

pids=()
for i in 0 1 2 3 4; do
  d="$ROOT/$TASK/a$i"; mkdir -p "$d"
  prompt="$BRIEF ${VARIANTS[$i]} ${STYLES[$i]}"
  printf '%s\n' "$prompt" > "$d/prompt.txt"
  (
    cd "$d" || exit 9
    t0=$(date +%s)
    timeout $((MINUTES * 60)) claude -p "$prompt" --dangerously-skip-permissions --max-turns "$TURNS" --output-format json \
      > out.json 2> err.txt < /dev/null
    rc=$?
    echo "rc=$rc seconds=$(( $(date +%s) - t0 )) start=$t0" > time.txt
  ) &
  pids+=($!)
done
for p in "${pids[@]}"; do wait "$p"; done
for i in 0 1 2 3 4; do echo "a$i $(cat "$ROOT/$TASK/a$i/time.txt")"; done
echo "AGENTS_DONE $TASK"
