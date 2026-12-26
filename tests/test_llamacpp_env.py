from __future__ import annotations

import pytest
from llamacpp.config import parse_env_text, extra_env
import config as app_config


def test_parse_env_text_dict():
    raw = {
        "GGML_CUDA_REGISTER_HOST": "1",
        "GGML_OP_OFFLOAD_MIN_BATCH": 64,
        "INVALID-NAME": "skip_me",
    }
    parsed = parse_env_text(raw)
    assert parsed == {
        "GGML_CUDA_REGISTER_HOST": "1",
        "GGML_OP_OFFLOAD_MIN_BATCH": "64",
    }


def test_parse_env_text_list():
    raw = [
        ["GGML_CUDA_REGISTER_HOST", "1"],
        ["GGML_OP_OFFLOAD_MIN_BATCH", "64"],
        "LLAMA_ATTN_ROT_DISABLE=1",
        ["INVALID-NAME", "skip"],
    ]
    parsed = parse_env_text(raw)
    assert parsed == {
        "GGML_CUDA_REGISTER_HOST": "1",
        "GGML_OP_OFFLOAD_MIN_BATCH": "64",
        "LLAMA_ATTN_ROT_DISABLE": "1",
    }


def test_parse_env_text_multiline_string():
    raw = """
    # comment
    GGML_CUDA_REGISTER_HOST=1
    GGML_OP_OFFLOAD_MIN_BATCH="64"
    LLAMA_ATTN_ROT_DISABLE='1'
    """
    parsed = parse_env_text(raw)
    assert parsed == {
        "GGML_CUDA_REGISTER_HOST": "1",
        "GGML_OP_OFFLOAD_MIN_BATCH": "64",
        "LLAMA_ATTN_ROT_DISABLE": "1",
    }


def test_parse_env_text_space_separated_string():
    raw = "GGML_CUDA_REGISTER_HOST=1 GGML_OP_OFFLOAD_MIN_BATCH=64"
    parsed = parse_env_text(raw)
    assert parsed == {
        "GGML_CUDA_REGISTER_HOST": "1",
        "GGML_OP_OFFLOAD_MIN_BATCH": "64",
    }


def test_extra_env_merge(monkeypatch):
    import llamacpp.vram as lvram
    import llamacpp.config as lcfg
    monkeypatch.setattr(lvram, "is_blackwell_gpu", lambda: False)
    monkeypatch.setattr(lcfg.sys, "platform", "linux")  # the merge itself; the Windows VMM default has its own test

    test_settings = {
        "llamacpp": {
            "env": {
                "GLOBAL_VAR_1": "global_val_1",
                "SHARED_VAR": "from_global",
            },
            "models": {
                "test-model": {
                    "env": {
                        "MODEL_VAR_1": "model_val_1",
                        "SHARED_VAR": "from_model",
                    }
                },
                "global-only-model": {},
            }
        }
    }

    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["env"] if path == "llamacpp.env"
        else test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))

    # For a model with both global and model env
    merged = extra_env("test-model")
    assert merged == {
        "GLOBAL_VAR_1": "global_val_1",  # inherited from global
        "MODEL_VAR_1": "model_val_1",    # added by model
        "SHARED_VAR": "from_model",      # model overrides global
    }

    # For a model without its own env, inherits global
    global_only = extra_env("global-only-model")
    assert global_only == {
        "GLOBAL_VAR_1": "global_val_1",
        "SHARED_VAR": "from_global",
    }


def test_blackwell_auto_register_host(monkeypatch):
    import llamacpp.vram as lvram
    monkeypatch.setattr(lvram, "is_blackwell_gpu", lambda: True)

    test_settings = {
        "llamacpp": {
            "env": {},
            "models": {
                "default-model": {},
                "opt-out-model": {
                    "env": {"GGML_CUDA_REGISTER_HOST": "0"}
                }
            }
        }
    }

    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["env"] if path == "llamacpp.env"
        else test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))

    # 1. On Blackwell, GGML_CUDA_REGISTER_HOST=1 is automatically added
    env = extra_env("default-model")
    assert env.get("GGML_CUDA_REGISTER_HOST") == "1"

    # 2. User explicit opt-out is respected
    opt_out = extra_env("opt-out-model")
    assert opt_out.get("GGML_CUDA_REGISTER_HOST") == "0" 


def test_inference_for_model_overrides(monkeypatch):
    from llamacpp.config import inference_for

    test_settings = {
        "llamacpp": {
            "inference": {
                "context_overflow": "truncate_middle",
                "drop_prior_thinking": True,
            },
            "models": {
                "custom-model": {
                    "inference_defaults": {
                        "context_overflow": "error",
                        "drop_prior_thinking": False,
                    }
                },
                "default-model": {}
            }
        }
    }

    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["inference"] if path == "llamacpp.inference"
        else test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))

    custom = inference_for("custom-model")
    assert custom["context_overflow"] == "error"
    assert custom["drop_prior_thinking"] is False

    default_inf = inference_for("default-model")
    assert default_inf["context_overflow"] == "truncate_middle"
    assert default_inf["drop_prior_thinking"] is True

def test_head_subset_argv_generation(monkeypatch, tmp_path):
    from llamacpp.argv import build_argv
    from llamacpp import config as lcfg

    dummy_ids = tmp_path / "tokens.txt"
    dummy_ids.write_text("1\n2\n3\n", encoding="utf-8")

    test_settings = {
        "llamacpp": {
            "models": {
                "dense-32b": {
                    "path": "models/qwen2.5-32b.gguf",
                    "head_subset": 32768,
                    "head_subset_ids": str(dummy_ids),
                },
                "mtp-model": {
                    "path": "models/qwen2.5-mtp.gguf",
                    "head_subset": 32768,
                    "spec_draft_head_subset": 16384,
                }
            }
        }
    }

    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))
    monkeypatch.setattr(lcfg, "binary", lambda: "llama-server")

    # 1. Standalone dense model without MTP: produces --head-subset and --head-subset-ids
    argv_dense = build_argv("dense-32b")
    assert "--head-subset" in argv_dense
    idx = argv_dense.index("--head-subset")
    assert argv_dense[idx + 1] == "32768"
    assert "--head-subset-ids" in argv_dense
    idx_ids = argv_dense.index("--head-subset-ids")
    assert argv_dense[idx_ids + 1] == str(dummy_ids)
    assert "--spec-draft-head-subset" not in argv_dense

    # 2. Model with both base head_subset and speculative draft override
    argv_mtp = build_argv("mtp-model")
    assert "--head-subset" in argv_mtp
    assert argv_mtp[argv_mtp.index("--head-subset") + 1] == "32768"
    assert "--spec-draft-head-subset" in argv_mtp
    assert argv_mtp[argv_mtp.index("--spec-draft-head-subset") + 1] == "16384"


def test_moe_threshold_and_layer_prune_env(monkeypatch):
    import llamacpp.vram as lvram
    monkeypatch.setattr(lvram, 'is_blackwell_gpu', lambda: False)

    test_settings = {
        'llamacpp': {
            'env': {},
            'models': {
                'moe-model': {
                    'moe_threshold': 0.02,
                },
                'dense-pruned': {
                    'layer_prune_ratio': 0.75,
                    'layer_drop_range': '16..23',
                },
            }
        }
    }

    def mock_get_nested(path, default=None):
        parts = path.split('.')
        curr = test_settings
        for p in parts:
            if isinstance(curr, dict) and p in curr:
                curr = curr[p]
            else:
                return default
        return curr
    monkeypatch.setattr(app_config, 'get_nested', mock_get_nested)

    env_moe = extra_env('moe-model')
    assert env_moe.get('GGML_CUDA_MOE_THRESHOLD') == '0.02'

    env_pruned = extra_env('dense-pruned')
    assert env_pruned.get('LLAMA_PRUNE_LAYERS') == '16..23'
    assert env_pruned.get('LLAMA_KEEP_RATIO') == '0.7500'

    # Test async decode knob (Patch 0005)
    test_settings['llamacpp']['async_decode'] = True
    assert extra_env('moe-model').get('LLAMA_SERVER_ASYNC_DECODE') == '1'
    test_settings['llamacpp']['async_decode'] = False
    assert extra_env('moe-model').get('LLAMA_SERVER_ASYNC_DECODE') == '0'


def test_moe_hybrid_gpu_only_and_swa_full_argv(monkeypatch, tmp_path):
    from llamacpp.argv import build_argv
    import llamacpp.config as lcfg

    test_settings = {
        "llamacpp": {
            "binary_path": "llama-server",
            "swa_full": False,
            "models": {
                "a3b-hybrid": {
                    "path": str(tmp_path / "model.gguf"),
                    "moe_hybrid": True,
                    "moe_hybrid_mib": 5500,
                    "moe_hybrid_gpu_only": True,
                },
                "qwen-27b": {
                    "path": str(tmp_path / "model27.gguf"),
                    "moe_hybrid": False,
                }
            }
        }
    }

    def mock_get_nested(path, default=None):
        parts = path.split('.')
        curr = test_settings
        for p in parts:
            if isinstance(curr, dict) and p in curr:
                curr = curr[p]
            else:
                return default
        return curr

    monkeypatch.setattr(app_config, "get_nested", mock_get_nested)
    monkeypatch.setattr(lcfg, "binary", lambda: "llama-server")

    # 1. SWA bounded replay flag is emitted when swa_full is false
    argv_a3b = build_argv("a3b-hybrid")
    assert "--no-swa-full" in argv_a3b
    assert "--moe-hybrid-gpu-only" in argv_a3b

    # 2. When moe_hybrid is False, moe_hybrid_gpu_only is suppressed
    argv_27b = build_argv("qwen-27b")
    assert "--moe-hybrid-gpu-only" not in argv_27b



def test_windows_disables_the_vmm_pool_unless_set(monkeypatch):
    """WDDM budget vs the VMM pool (patch 0008): telecode sets GGML_CUDA_DISABLE_VMM=1 on Windows only, and an
    explicit value in the env settings wins."""
    import llamacpp.vram as lvram
    import llamacpp.config as lcfg
    monkeypatch.setattr(lvram, "is_blackwell_gpu", lambda: False)
    env_setting: dict = {}
    settings = {"env": env_setting, "models": {"m": {}}}
    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        settings["env"] if path == "llamacpp.env" else settings["models"] if path == "llamacpp.models"
        else settings if path == "llamacpp" else default))
    monkeypatch.setattr(lcfg.sys, "platform", "win32")
    assert extra_env("m").get("GGML_CUDA_DISABLE_VMM") == "1"
    env_setting["GGML_CUDA_DISABLE_VMM"] = "0"
    assert extra_env("m").get("GGML_CUDA_DISABLE_VMM") == "0"
    env_setting.clear()
    monkeypatch.setattr(lcfg.sys, "platform", "linux")
    assert "GGML_CUDA_DISABLE_VMM" not in extra_env("m")


def test_spec_suffix_hidraft_prefix_argv(monkeypatch):
    from llamacpp.argv import build_argv
    from llamacpp import config as lcfg

    test_settings = {
        "llamacpp": {
            "ctx_checkpoints": 8,
            "ctx_checkpoint_place": True,
            "prefix_log": "data/logs/prefix.jsonl",
            "prompt_share_min": 2048,
            "models": {
                "spec": {
                    "path": "models/m.gguf",
                    "spec_type": "ngram-suffix,draft-dflash2",
                    "spec_suffix_global": 1048576,
                    "spec_suffix_tau": -1.5,
                    "spec_dflash_far_pages": 4,
                },
                "plain": {
                    "path": "models/p.gguf",
                    "spec_suffix_global": 1048576,
                },
            },
        }
    }
    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))
    monkeypatch.setattr(lcfg, "binary", lambda: "llama-server")
    import llamacpp.argv as largv
    monkeypatch.setattr(largv, "_binary_flags", lambda binary: None)  # not the --help of whatever llama-server is installed

    a = build_argv("spec")
    def val(flag):
        return a[a.index(flag) + 1]
    assert val("--spec-suffix-global") == "1048576"
    assert float(val("--spec-suffix-tau")) == -1.5
    assert val("--spec-dflash-far-pages") == "4"
    assert "--ctx-checkpoint-place" in a
    assert val("--prompt-share-min") == "2048"
    assert val("--prefix-log").replace("\\", "/").endswith("data/logs/prefix.jsonl")

    # no drafter / no suffix drafter: the knobs that only mean something with one are left out
    b = build_argv("plain")
    assert "--spec-suffix-global" not in b


def test_lmcache_spill_min_tokens_and_defer_batch_argv(monkeypatch):
    from llamacpp.argv import build_argv
    from llamacpp import config as lcfg
    import llamacpp.argv as largv

    test_settings = {
        "llamacpp": {
            "lmcache": True,
            "lmcache_disk": True,
            "lmcache_min_tokens": 8192,
            "lmcache_disk_spill": True,
            "lmcache_disk_preload_pct": 50,
            "lmcache_idle_flush_sec": 15,
            "models": {
                "m": {
                    "path": "models/m.gguf",
                    "prompt_defer_steps": 12,
                    "prompt_defer_batch": 512,
                },
            },
        }
    }
    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))
    monkeypatch.setattr(lcfg, "binary", lambda: "llama-server")
    monkeypatch.setattr(largv, "_binary_flags", lambda binary: None)

    a = build_argv("m")
    assert a[a.index("--lmcache-min-tokens") + 1] == "8192"
    assert "--lmcache-disk-spill" in a
    assert a[a.index("--lmcache-disk-preload-pct") + 1] == "50"
    assert a[a.index("--lmcache-idle-flush-sec") + 1] == "15"
    assert a[a.index("--prompt-defer-steps") + 1] == "12"
    assert a[a.index("--prompt-defer-batch") + 1] == "512"

    test_settings["llamacpp"]["lmcache_trunk_save"] = False
    test_settings["llamacpp"]["lmcache_async_save"] = False
    test_settings["llamacpp"]["lmcache_compress"] = False
    test_settings["llamacpp"]["lmcache_ram_q8"] = True
    test_settings["llamacpp"]["lmcache_impress"] = True
    c = build_argv("m")
    assert "--no-lmcache-trunk-save" in c
    assert "--no-lmcache-async-save" in c
    assert "--no-lmcache-compress" in c
    assert "--lmcache-ram-q8" in c
    assert "--lmcache-impress" in c

    test_settings["llamacpp"]["lmcache_disk"] = False
    b = build_argv("m")
    assert "--lmcache-disk-spill" not in b
    assert "--lmcache-disk-preload-pct" not in b
    assert "--lmcache-compress" not in b
    assert "--no-lmcache-compress" not in b
    assert "--lmcache-impress" not in b

    test_settings["llamacpp"]["models"]["m"]["moe_hybrid_adaptive"] = True
    test_settings["llamacpp"]["models"]["m"]["cuda_mapped_demand"] = False
    test_settings["llamacpp"]["models"]["m"]["ws_limit_mib"] = 20480
    ev = lcfg.extra_env("m")
    assert ev.get("LLAMA_MOE_HYBRID_ADAPTIVE") == "1"
    assert ev.get("GGML_CUDA_MAPPED_DEMAND") == "0"
    assert ev.get("LLAMA_WS_LIMIT_MIB") == "20480"
    assert "--lmcache-idle-flush-sec" not in b
    assert "--lmcache-min-tokens" in b


def test_cuda_sync_mode_thermal_pace_and_dvfs(monkeypatch):
    import llamacpp.config as lcfg
    import llamacpp.vram as lvram
    from llamacpp import dvfs

    monkeypatch.setattr(lvram, "is_blackwell_gpu", lambda: False)
    monkeypatch.setattr(lcfg.sys, "platform", "linux")

    test_settings = {
        "llamacpp": {
            "cuda_sync_mode": "blocking",
            "thermal_pace": True,
            "async_decode": True,
            "dvfs_decode_max_mhz": 1650,
            "models": {
                "m": {},
                "override": {"cuda_sync_mode": "yield", "thermal_pace": False, "async_decode": False},
            },
        }
    }
    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["cuda_sync_mode"] if path == "llamacpp.cuda_sync_mode"
        else test_settings["llamacpp"]["thermal_pace"] if path == "llamacpp.thermal_pace"
        else test_settings["llamacpp"]["async_decode"] if path == "llamacpp.async_decode"
        else test_settings["llamacpp"]["dvfs_decode_max_mhz"] if path == "llamacpp.dvfs_decode_max_mhz"
        else test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))

    e_def = extra_env("m")
    assert e_def["GGML_CUDA_SYNC_MODE"] == "blocking"
    assert e_def["LLAMA_SERVER_THERMAL_PACE"] == "1"
    assert e_def["LLAMA_SERVER_ASYNC_DECODE"] == "1"

    e_ov = extra_env("override")
    assert e_ov["GGML_CUDA_SYNC_MODE"] == "yield"
    assert e_ov["LLAMA_SERVER_THERMAL_PACE"] == "0"
    assert e_ov["LLAMA_SERVER_ASYNC_DECODE"] == "0"

    calls: list[tuple[str, int]] = []

    class FakeNvml:
        def nvmlDeviceSetGpuLockedClocks(self, dev, lo, hi):
            calls.append(("lock", int(hi.value)))
            return 0

        def nvmlDeviceResetGpuLockedClocks(self, dev):
            calls.append(("reset", 0))
            return 0

    monkeypatch.setattr(lvram, "_nvml_handle", lambda: (FakeNvml(), object()))
    gov = dvfs.PhaseGovernor()
    gov.enter_prefill()
    assert gov.current_phase() == "prefill"
    assert calls == []
    gov.prefill_to_decode()
    assert gov.current_phase() == "decode"
    assert calls[-1] == ("lock", 1650)
    gov.enter_prefill()
    assert gov.current_phase() == "prefill"
    assert calls[-1] == ("reset", 0)
    gov.leave(True)
    assert gov.current_phase() == "decode"
    assert calls[-1] == ("lock", 1650)
    gov.leave(False)
    assert gov.current_phase() == "idle"
    assert calls[-1] == ("reset", 0)

    # Unsupported NVML disables clock writes cleanly without crashing subsequent transitions.
    class FailNvml:
        def nvmlDeviceSetGpuLockedClocks(self, dev, lo, hi):
            return 3
        def nvmlDeviceResetGpuLockedClocks(self, dev):
            return 3

    monkeypatch.setattr(lvram, "_nvml_handle", lambda: (FailNvml(), object()))
    gov2 = dvfs.PhaseGovernor()
    gov2.enter_decode()
    assert gov2._supported is False
    gov2.leave(False)

    # read_gpu_health caches readings cleanly within cache_sec.
    nvml_reads = [0]

    class HealthNvml:
        def nvmlDeviceGetTemperature(self, dev, kind, out_p):
            nvml_reads[0] += 1
            out_p._obj.value = 68
            return 0
        def nvmlDeviceGetClockInfo(self, dev, kind, out_p):
            out_p._obj.value = 1920
            return 0
        def nvmlDeviceGetPowerUsage(self, dev, out_p):
            out_p._obj.value = 84500
            return 0

    dvfs._HEALTH_CACHE = None
    dvfs._HEALTH_TS = 0.0
    monkeypatch.setattr(lvram, "_nvml_handle", lambda: (HealthNvml(), object()))
    h1 = dvfs.read_gpu_health(cache_sec=10.0)
    h2 = dvfs.read_gpu_health(cache_sec=10.0)
    assert h1 == {"temp_c": 68, "sm_mhz": 1920, "power_w": 84.5}
    assert h2 == h1
    assert nvml_reads[0] == 1


def test_tier1_to_tier3_ram_flags_and_env(monkeypatch):
    import llamacpp.config as lcfg
    import llamacpp.vram as lvram
    from llamacpp.argv import build_argv

    monkeypatch.setattr(lvram, "is_blackwell_gpu", lambda: False)
    monkeypatch.setattr(lcfg.sys, "platform", "linux")

    test_settings = {
        "llamacpp": {
            "lmcache": True,
            "lmcache_ram_compress": True,
            "lmcache_ckpt_offload": True,
            "models": {
                "m": {
                    "path": "model.gguf",
                    "kv_prune": "r-kv",
                    "kv_prune_budget": 16384,
                    "kv_host_lowbit": "kivi_q2",
                    "rs_ckpt_quant": "hybrid_q8",
                    "moe_cold_trim": True,
                },
            },
        }
    }
    monkeypatch.setattr(app_config, "get_nested", lambda path, default=None: (
        test_settings["llamacpp"]["models"] if path == "llamacpp.models"
        else test_settings.get("llamacpp") if path == "llamacpp"
        else default
    ))

    argv = build_argv("m")
    assert "--lmcache-ram-compress" in argv
    assert "--lmcache-ckpt-offload" in argv

    env = extra_env("m")
    assert env["LLAMA_KV_PRUNE"] == "r-kv"
    assert env["LLAMA_KV_PRUNE_BUDGET"] == "16384"
    assert env["LLAMA_KV_HOST_LOWBIT"] == "kivi_q2"
    assert env["LLAMA_RS_CKPT_QUANT"] == "hybrid_q8"
    assert env["LLAMA_MOE_COLD_TRIM"] == "1"
