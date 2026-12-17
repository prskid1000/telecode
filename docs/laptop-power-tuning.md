# Laptop power tuning for local LLMs (Legion Pro 7 16IAX10H)

Machine: Lenovo Legion Pro 7 16IAX10H (83F5), Core Ultra 9 275HX, RTX 5070 Ti Laptop 12 GB (rated 140 W),
64 GB RAM, BIOS Q7CN83WW. Settings live in Legion Space / Vantage → Custom mode (purple power LED).
Measured 2026-11-24 to 2026-11-26 with `tools/moe_cache_bench.py` and `llama-bench`.

## The finding

Decode speed on this laptop is set by the GPU's power budget, not only by llama.cpp. In Custom mode with every
slider at maximum the GPU was held at **~95 W**: the driver then keeps decode in P4 with the memory at 9001 MHz
instead of 14001. The cause was **GPU to CPU Dynamic Boost = 25 W** — llama-server's CPU threads (busy-polling)
kept claiming those 25 W from the GPU. Temperature was never the limit (67-75 °C at the time).

Check before blaming code: `nvidia-smi --query-gpu=power.draw,clocks.sm,clocks.mem,pstate --format=csv -lms 500`
during a decode. Good: 130-141 W, P0, memory 14001 MHz (+ any offset). Bad: ~95 W, P4, 9001 MHz.

NVIDIA driver profile settings (Prefer maximum performance, CUDA Force P2 Off — `tools/nvidia_profile.py`)
had no measurable effect; the power budget is what matters.

## Custom mode values (AI + CPU builds)

| Slider | Value | Why |
|---|---|---|
| GPU cTGP | 115 W | maximum base GPU power |
| CPU to GPU Dynamic Boost | 25 W | GPU reaches 140 W when the CPU is not busy |
| **GPU to CPU Dynamic Boost** | **0 W** | the 25 W default let the CPU take the GPU's power: GPU stuck at ~95 W |
| CPU Long Term Power Limit (Cross Loading) | 75 W | CPU limit while CPU and GPU are both loaded (MoE: experts on the CPU) |
| CPU/Platform Long Term (PL1) | 165 W | full CPU for builds (GPU idle) |
| CPU/Platform Short Term (PL2) | 210 W | |
| PL1 Tau | 160 | |
| Total Processor Power Target in AC | 140 W | maximum |
| CPU Temperature Limit | **100 °C** | 95 °C throttled the 35B's CPU experts (+5% pp, +7% tg at 100) |
| GPU Temperature Limit | 87 °C | maximum; sustained AI runs reach 86-87 °C |
| Fans | most aggressive curve | cooling sets the sustained clocks |

## Core Ultra 9 275HX (Processor Tuning)

| Setting | Value | Note |
|---|---|---|
| P-core ratio, 1-2 active cores | 55x | +100 MHz over stock 5.4 GHz for light bursts |
| P-core ratio, 3+ active cores | 54x or stock | all-core 55x only adds heat; builds and llama threads are power/thermal bound |
| Processor Cache Ratio | 38x | the ring clock helps memory-bound CPU expert work |
| Cache Voltage Offset | -0.05 V while stable, 0 V at the first crash | outputs stayed byte-identical across many runs |
| AVX2 Ratio Offset | 0x (1x if long builds keep hitting 100 °C) | llama.cpp's CPU code is AVX2-heavy |
| E-core ratios | stock | |

GPU OC (Legion Space): +200 MHz core / +400 MHz VRAM is within Lenovo's range; the VRAM offset only applies in
P0, so it matters only once the power budget above keeps the GPU there.

## GPU interrupt affinity (OS, 2026-12-17)

Windows routed the GPU's one MSI interrupt (MessageNumberLimit 1) to logical CPU 0, a P-core inside llama-server's
`--cpu-mask c03c03`. Under 5 slots core 0 spent 12.9 % in the dxgkrnl ISR and ~4.5 % in nvlddmkm / dxgkrnl DPCs
(~12,500 interrupts/s), stalling one of the 8 decode threads every step. The fix pins the GPU's interrupts to two E-cores:

- Key: `HKLM\SYSTEM\CurrentControlSet\Enum\PCI\VEN_10DE&DEV_2F58&...\<instance>\Device Parameters\Interrupt Management\Affinity Policy`
- `DevicePolicy` = 4 (IrqPolicySpecifiedProcessors), `AssignmentSetOverride` = REG_BINARY `0C 00 00 00 00 00 00 00` (CPUs 2-3, E-cores)
- Needs a reboot. Apply / revert scripts and a `.reg` backup of the original key: `data/irq/` (untracked).

The setting is per device, not per application: every GPU interrupt (llama-server, the desktop compositor, browsers,
games) is now handled on E-cores 2-3. The Intel iGPU (both its device instances) got the same policy the same day
(`data/irq/apply_igpu_irq.cmd` / `revert_igpu_irq.cmd`): in discrete-GPU mode it raises no interrupts, in hybrid (Optimus)
mode it draws the desktop and would otherwise land on core 0. Other devices (NVMe, network) were already spread off core 0 and were left alone.

| | before | after |
|---|---|---|
| core 0 interrupts/s (5 slots) | ~12,500 | ~4,900 |
| core 0 ISR + DPC | 12.9 % + ~4.5 % | 1.9 % + 1.6 % |
| E-core 2 ISR + DPC | ~0 | 7.2 % + 5.9 % |
| decode on real work (steady state) | 21.9 tok/s | 29.0 tok/s (machine also quieter: other load 2.4 vs 4.8 cores) |

A driver reinstall can create a new device instance without the policy: re-check the key after GPU driver updates.

## Measured effect

| | GPU capped (~95 W) | Tuned Custom (134-141 W) |
|---|---|---|
| 27B decode (short) | 31.1 tok/s | 34.6-37.6 tok/s |
| 27B prompt | ~920 tok/s | 1,145 tok/s |
| 35B decode | 62.8 tok/s | 64-67 tok/s |
| 35B prompt | 2,715 tok/s | 2,854-2,911 tok/s |

Speeds only compare inside one session: the GPU drifts from ~134 W to ~100 W as the laptop heats up, and
single llama-bench repetitions swing ~8%. Compare builds with alternating repeated runs.
