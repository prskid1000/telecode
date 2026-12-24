# Real-work tests: Claude Code sessions through the proxy

Synthetic benches (knob_bench, cache_scenario) measure one thing at a time. These scripts run real `claude -p`
sessions, 5 at once, through the running Telecode (proxy on :1235, llama-server loaded on demand), to find what only
real traffic shows: cache breaks, proxy bugs, server stalls, and the model's actual accuracy. Not a speed bench: the
sessions differ run to run, so compare speed only between back-to-back runs in the same power mode.

Setup (once): a scratch dir `WORK` (default `D:/Projects/tcreal`) with `ws1`..`ws5` (git clones of this repo, origin
removed), optionally `hm/` (another repo, used read-only) with its prompts in `hm_task.txt`, `hm_followup.txt` and
`hm_task2.txt` (kept out of this repo), and `.claude-cfg/settings.json` (an isolated `CLAUDE_CONFIG_DIR`:
acceptEdits, telemetry off). `npm install` in `scorer/` (puppeteer-core; Chrome at the default path).

| Script | What it does |
|---|---|
| `run_round.sh` | rounds A (5 new tasks), B (each resumed with a follow-up: `--resume`), C (5 new tasks) on the clones; writes `<OUT>/<label>.json`, `sessions.jsonl`, `rounds.txt` (log byte offsets per round), and copies of `llama.log`, `proxy.log` and `llama_prefix.jsonl` |
| `build_round.sh` | `REPS` reps of 5 parallel build tasks in `WORK/build/<rep>/<task>`: falling sand, an original voxel sandbox (WebGL), a dungeon crawler, a particle simulation, and an `IntervalSet` class; each scored 0-10 into `<OUT>/scores.jsonl` |
| `scorer/score_page.js <index.html> <task>` | headless Chrome, network blocked: 2 no page errors (input included), 2 something drawn, 2 alive (moves on its own, or runs a frame loop for sand / voxel / particles, or keeps responding turn after turn for the dungeon), 2 reacts to mouse / keys, 2 task check. About +-1 point of timing noise. **Scorer 2 (2026-12-24, `"scorer": 2` in every result) does not compare with older scores** (no `scorer` field): it compares decoded pixels instead of PNG bytes, reads WebGL from a screenshot (the old one gave every WebGL page 1 of 2 for "drawn"), checks a page that is always in motion for a reaction with two repeatable runs (same random numbers and frame clock, with and without the input), reads HUD text drawn on a canvas, and counts errors thrown by the input. Score both sides of a comparison with the same scorer: older pages kept under `<OUT>/work/` can be scored again |
| `full_round.sh` | `N` parallel sessions of ONE build task (`TASK`, default voxel) with the full Claude Code toolset (every tool, `--permission-mode bypassPermissions`, the chrome-devtools MCP connected with `--wsEndpoint` to a headless Chrome per session from `scorer/devtools_chrome.js`) and `check_page.js` named in the prompt; `TURNS` (100), `LIMIT` seconds per session (3000; 900 for a speed A/B); logs the machine load every 30 s to `<OUT>/load.txt`; scored by `score_page.js` so the scores compare with `build_round.sh` (whose games get only Read / Write / Edit / Glob / Grep); each session's files are copied to `<OUT>/work/<n>/` (the next round empties the work folder; before 2026-12-17 14:00 only the last round's code survived) |
| `scorer/devtools_chrome.js <endpoint-file> [profile-dir]` | a headless Chrome for one session's DevTools MCP with the fake pointer lock (`scorer/fake_pointer_lock.js`, shared with the checkers) in every page: a second CDP client auto-attaches to each new target paused (`waitForDebuggerOnStart`), registers the stub (`Page.enable` first, or it does not survive a navigation) and lets it go. A real pointer lock in headless Chrome on Windows moves the desktop cursor (also with chrome-headless-shell, and Chrome's pointerLock site setting does not stop it under automation; 2026-12-17). Stop it with `taskkill /T` |
| `scorer/check_page.js <index.html> [png]` | the developer check the model under test may run: page errors with stack, console output, canvases, frame loop, whether the picture changes on its own and after mouse / keys, and a screenshot. No score |
| `speed_report.py LABEL=LOG[@BYTE][:MIN] ...` | speed of a round from llama.log: prompt ms/token by size, decode tok/s (3 s windows) and per request. Compare rounds over the same first N minutes |
| `scorer/hidden_test_intervals.py` | 18 hidden pytest cases for the generated `intervals.py` (`INTERVALS_PY=...`); `ref/intervals.py` passes all 18 |
| `analyze.py <OUT>` | per round: conversations, requests, cached %, tokens re-read after a pure append (should be 0), break kinds, prompt-share copies, LMCache restores, asserts. It reads the log copies in `<OUT>`; rounds without them (before 2026-12-24 only `llama.log` was kept) fall back to the live logs, so run it right after those |

Usage: `OUT=data/realtest/<name> REPS=3 bash tools/realwork/build_round.sh`, then
`python -X utf8 tools/realwork/analyze.py data/realtest/<name>`. For a drafter / knob A/B: change the setting,
restart Telecode (settings are cached in memory, an unload alone keeps the old value), run, restore, restart, run the
base straight after. Stop a run by killing `build_round.sh` and its `claude -p` children, not only the wrapper shell.

Results: docs/llama-patch-series.md "2026-12-17 real-work tests".
