#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单份 server log 的报错识别与归类（不含跨模型聚合）。

职责边界:
  - 本模块: 读 1 份 log → category / stage / root_snippet / fingerprint
  - 跨模型按指纹聚合、飞书读写、markdown 外壳: 同目录 sum_common_errors.py
  - 归属 Skill: errors-fingerprint-sum（报错指纹提取）

新增报错类型时，只需在本文件扩展:
  1) CATEGORY_LABELS 加展示名
  2) 写 _match_xxx + 挂到 _ROOT_MATCHERS
  3) 插入 ROOT_RULE_ORDER（注意优先级）
  4) 如需新 stage，补 _STAGE_HINTS / infer_stage
  5) 如需新 family，补 classify_server_log 内 family 映射

用法:
  python3 .claude/skills/errors-fingerprint-sum/scripts/classify_server_log_errors.py path/to/a_server.log
  python3 .../classify_server_log_errors.py --dir /path/to/logs
  python3 .../classify_server_log_errors.py --dir /path/to/logs --json

核心 API（供 sum 调用）:
  classify_server_log(text) -> dict
  classify_server_log_path(path) -> dict
  返回字段含: category / category_label / stage / family /
               root_snippet / fingerprint / signature / full_text / meta
"""
from __future__ import print_function

import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PREVIEW_CHARS = 1200

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

_NODE_RE = re.compile(r"节点:\s*(\S+)")
_IP_RE = re.compile(r"IP:\s*(\S+)")
_MODEL_BANNER_RE = re.compile(r"model\s{3}(\S+)")
_MODEL_ARG_RE = re.compile(r"'model':\s*'([^']+)'")
_MODEL_TAG_RE = re.compile(r"'model_tag':\s*'([^']+)'")

_FREE_MEM_RE = re.compile(
    r"ValueError:\s*Free memory on device[^\n]+",
    re.IGNORECASE,
)
_NO_KV_RE = re.compile(
    r"ValueError:\s*No available memory for the cache blocks[^\n]*",
    re.IGNORECASE,
)
_KV_MAX_LEN_RE = re.compile(
    r"ValueError:\s*To serve at least one request with the model's max seq len[^\n]+",
    re.IGNORECASE,
)
_TORCH_OOM_RE = re.compile(
    r"torch\.OutOfMemoryError:\s*CUDA out of memory\.[^\n]*",
    re.IGNORECASE,
)
_ACCEL_OOM_RE = re.compile(
    r"torch\.AcceleratorError:\s*CUDA error:\s*out of memory",
    re.IGNORECASE,
)
_CUDA_OOM_RE = re.compile(r"CUDA error:\s*out of memory", re.IGNORECASE)
_HIP_OOM_RE = re.compile(r"hipErrorOutOfMemory", re.IGNORECASE)
_GENERIC_OOM_RE = re.compile(
    r"(?:OutOfMemoryError|out of memory)",
    re.IGNORECASE,
)

_ARCH_KERNEL_RE = re.compile(
    r"(?:RuntimeError:\s*)?[^\n]*is not supported on the current GPU architecture[^\n]*",
    re.IGNORECASE,
)
_QUANT_MISMATCH_RE = re.compile(
    r"Quantization method specified in the model config[^\n]+does not match[^\n]+",
    re.IGNORECASE,
)
_VALIDATION_MODELCONFIG_RE = re.compile(
    r"ValidationError:\s*\d+\s+validation error for ModelConfig",
    re.IGNORECASE,
)
_NCCL_ERROR_RE = re.compile(
    r"RuntimeError:\s*NCCL error:[^\n]+",
    re.IGNORECASE,
)
_NCCL_ERROR_LOOSE_RE = re.compile(r"NCCL error:[^\n]+", re.IGNORECASE)
_DIST_NETWORK_ERROR_RE = re.compile(
    r"(?:torch\.distributed\.)?DistNetworkError:\s*[^\n]+",
    re.IGNORECASE,
)
_DIST_NETWORK_RECV_RE = re.compile(
    r"Failed to recv,\s*got 0 bytes\.[^\n]*",
    re.IGNORECASE,
)

_HCU_PATCH_COMPAT_RE = re.compile(
    r"(?:vllm_hcu\.patch[\w.]*\.)?PatchCompatibilityError:\s*[^\n]+",
    re.IGNORECASE,
)
_ENGINE_READY_TIMEOUT_RE = re.compile(
    r"TimeoutError:\s*Timed out waiting for engine core processes to start\.[^\n]*",
    re.IGNORECASE,
)
_RPC_CALL_TIMEOUT_RE = re.compile(
    r"TimeoutError:\s*RPC call to \w+ timed out\.[^\n]*",
    re.IGNORECASE,
)
_ENGINE_DEAD_ERROR_RE = re.compile(
    r"(?:vllm\.v1\.engine\.exceptions\.)?EngineDeadError:\s*[^\n]+",
    re.IGNORECASE,
)
_ENGINE_CORE_FATAL_RE = re.compile(
    r"EngineCore encountered a fatal error\.[^\n]*",
    re.IGNORECASE,
)

_NO_ACCELERATOR_RE = re.compile(
    r"RuntimeError:\s*No accelerator \([^)]+\) or platform plugin is available\.[^\n]*",
    re.IGNORECASE,
)
_HCU_DETECT_FAIL_RE = re.compile(
    r"HCU detection failed[^\n]*",
    re.IGNORECASE,
)
_NO_CUDA_GPUS_RE = re.compile(
    r"No CUDA GPUs are available",
    re.IGNORECASE,
)

_DEEPGEMM_CUS_SET_RE = re.compile(
    r'os\.environ\["DEEPGEMM_GPU_CUS"\]\s*=\s*CUs',
    re.IGNORECASE,
)
_DEEPGEMM_TYPEERROR_RE = re.compile(
    r"TypeError:\s*str expected, not NoneType",
    re.IGNORECASE,
)
_SCHEDULER_DIED_INIT_RE = re.compile(
    r"RuntimeError:\s*Rank\s+\d+\s+scheduler died during initialization[^\n]*",
    re.IGNORECASE,
)

# 兼容 `KERNEL VMFault !!!!` 与尾部常见的 `KERNEL VMFault Analysis END !!!!`
_KERNEL_VMFAULT_RE = re.compile(
    r"KERNEL\s+VMFault(?:\s*!+|\s+Analysis[^\n]*)",
    re.IGNORECASE,
)
_INVALID_ADDR_ACCESS_RE = re.compile(
    r"Invalid address access:\s*[^\n]+",
    re.IGNORECASE,
)
_VMFAULT_HSA_QUEUE_RE = re.compile(
    r"VMFault\s+HSA\s+QUEUE\s+ANALYSIS[^\n]*",
    re.IGNORECASE,
)

# HCU rope JIT：bfloat16 不在允许 dtype 列表（仅 float32）
_HCU_ROPE_BF16_ROOT_RE = re.compile(
    r"(?:- Root cause:\s*)?Dtype value \[bfloat16\] not in the allowed options:\s*\[[^\]]*float32[^\]]*\]",
    re.IGNORECASE,
)
_HCU_ROPE_TVM_RE = re.compile(
    r"tvm\.error\.InternalError:\s*Tensor match failed[^\n]*rope\.cuh[^\n]*",
    re.IGNORECASE,
)

# MoE expert 权重 copy_ 时 shape 与当前 TP/量化布局不一致（常为 2×）
_MOE_WEIGHT_SHAPE_RE = re.compile(
    r"RuntimeError:\s*The size of tensor a \(\d+\) must match the size of tensor b \(\d+\)[^\n]*",
    re.IGNORECASE,
)
_MOE_WEIGHT_SHAPE_LOOSE_RE = re.compile(
    r"The size of tensor a \(\d+\) must match the size of tensor b \(\d+\)[^\n]*",
    re.IGNORECASE,
)

# Cuda graph capture 时 matmul dtype 混用（如 BFloat16 != Half）
_CUDA_GRAPH_DTYPE_RE = re.compile(
    r"(?:Exception:\s*)?Capture cuda graph failed:\s*expected mat1 and mat2 to have the same dtype[^\n]*",
    re.IGNORECASE,
)
_MATMUL_DTYPE_MISMATCH_RE = re.compile(
    r"(?:RuntimeError:\s*)?expected mat1 and mat2 to have the same dtype, but got:[^\n]+",
    re.IGNORECASE,
)

# hcu_mla backend 要求固定 page_size，但构造时仍为 None
_HCU_MLA_PAGE_SIZE_RE = re.compile(
    r"ValueError:\s*hcu_mla backend requires page_size=\d+, but got[^\n]*",
    re.IGNORECASE,
)
_HCU_MLA_PAGE_SIZE_LOOSE_RE = re.compile(
    r"hcu_mla backend requires page_size=\d+, but got[^\n]*",
    re.IGNORECASE,
)

_WORKER_FAILED_RE = re.compile(
    r"WorkerProc (?:failed to start|initialization failed)[^\n]*",
    re.IGNORECASE,
)
_ENGINE_FAILED_RE = re.compile(
    r"(?:EngineCore failed to start|Engine core initialization failed)[^\n]*",
    re.IGNORECASE,
)
# 外部/编排杀进程（shell 报 Killed，或 process manager force kill / SIGTERM）
_SHELL_PROCESS_KILLED_RE = re.compile(
    r"(?:^|\n)\s*\d+\s+Killed\s+(?:vllm|sglang)\b[^\n]*",
    re.IGNORECASE,
)
_SHELL_KILLED_LOOSE_RE = re.compile(
    r"\bKilled\s+(?:vllm|sglang)\b[^\n]*",
    re.IGNORECASE,
)
_FORCE_KILL_PROCESS_RE = re.compile(
    r"(?:force killing remaining process[^\n]*|Process manager: force killing[^\n]*)",
    re.IGNORECASE,
)
_SIGTERM_TRIGGER_RE = re.compile(
    r"(?:trigger received signal=SIGTERM|send sigterm to process[^\n]*)",
    re.IGNORECASE,
)
# sglang/uvicorn 优雅退出常见文案（无更具体根因时归 process_killed）
_SIGTERM_RECEIVED_RE = re.compile(
    r"(?:Received SIGTERM[^\n]*|SIGTERM received[^\n]*)",
    re.IGNORECASE,
)

# 噪音（不当根因，仅作附属标记）
_NOISE_RULES = (
    (
        "hylog_open_failed",
        re.compile(r"Could not open /var/log/hylog"),
    ),
    (
        "cuda_visible_devices_deprecated",
        re.compile(
            r"Using CUDA_VISIBLE_DEVICES on ROCm is deprecated",
            re.IGNORECASE,
        ),
    ),
    (
        "aiter_moe_fallback",
        re.compile(r"AITER MoE has no supported solution", re.IGNORECASE),
    ),
    (
        "mm_warmup_failed",
        re.compile(r"(?:Readonly )?Multi-modal warmup failed", re.IGNORECASE),
    ),
)

# 失败阶段线索（在已定 category 后补充）
_STAGE_HINTS = (
    (
        "init_device_request_memory",
        (
            "request_memory",
            "Free memory on device",
            "desired GPU memory utilization",
        ),
    ),
    (
        "initialize_kv_caches",
        (
            "_initialize_kv_caches",
            "_check_enough_kv_cache_memory",
            "No available memory for the cache blocks",
            "max seq len",
            "available KV cache memory",
        ),
    ),
    (
        "init_device_distributed",
        (
            "init_worker_distributed_environment",
            "ensure_model_parallel_initialized",
            "NCCL error",
            "DistNetworkError",
            "Failed to recv, got 0 bytes",
            "ProcessGroupGloo",
        ),
    ),
    (
        "model_config_validation",
        (
            "ValidationError",
            "ModelConfig",
            "Quantization method specified",
        ),
    ),
    (
        "hcu_patch_warmup",
        (
            "PatchCompatibilityError",
            "GDN prefill kernel warmup",
            "boltops.fla.gdn",
        ),
    ),
    (
        "device_detect",
        (
            "No accelerator",
            "HCU detection failed",
            "No CUDA GPUs are available",
            "get_device",
        ),
    ),
    (
        "deepgemm_init",
        (
            "DEEPGEMM_GPU_CUS",
            "deep_gemm_wrapper",
            "deepgemm",
            "scheduler died during initialization",
        ),
    ),
    (
        "kernel_vmfault",
        (
            "KERNEL VMFault",
            "Invalid address access",
            "VMFault HSA QUEUE",
        ),
    ),
    (
        "cuda_graph_capture",
        (
            "Capture cuda graph failed",
            "capture_cuda_graphs",
            "capture_decode_graph",
            "capture_prefill_graph",
            "init_cuda_graphs",
            "CudaGraphRunner",
        ),
    ),
    (
        "moe_weight_load",
        (
            "expert_data.copy_",
            "_load_w13",
            "_load_w2",
            "fused_moe_triton",
            "do_load_weights",
        ),
    ),
    (
        "init_attention_backends",
        (
            "init_attention_backends",
            "init_all_attention_backends",
            "hcu_mla_backend",
            "create_hcu_mla_backend",
            "build_attention_backends",
        ),
    ),
    (
        "engine_ready_wait",
        (
            "Timed out waiting for engine core",
            "VLLM_ENGINE_READY_TIMEOUT_S",
            "Frontend process failed during engine core",
        ),
    ),
    (
        "engine_rpc_runtime",
        (
            "RPC call to",
            "timed out",
            "EngineDeadError",
            "EngineCore encountered a fatal error",
            "sample_tokens",
        ),
    ),
    (
        "process_killed",
        (
            "Killed vllm",
            "Killed sglang",
            "force killing remaining process",
            "signal=SIGTERM",
            "send sigterm to process",
            "Received SIGTERM",
            "SIGTERM received",
        ),
    ),
    (
        "load_model_pin_memory",
        ("UvaBuffer", "pin_memory=True", "StagedWriteTensor", "get_rope_state"),
    ),
    (
        "load_model_make_layers",
        ("make_layers", "initialize_model", "Loading model from scratch"),
    ),
    (
        "load_model",
        ("load_model", "model_runner.load_model"),
    ),
)

# category -> 展示名
CATEGORY_LABELS = {
    "free_mem_lt_util": "启动时空闲显存 < gpu_memory_utilization",
    "kv_cache_max_len_exceeded": "max_model_len 所需 KV > 可用显存",
    "no_kv_cache_mem": "KV cache 无可用内存",
    "quant_config_mismatch": "量化配置不匹配（config vs 启动参数）",
    "arch_kernel_unsupported": "算子不支持当前 GPU 架构",
    "hcu_patch_compat": "HCU patch/BoltOPs 签名不兼容",
    "no_accelerator": "无可用加速器/GPU（HCU/CUDA 不可用）",
    "deepgemm_cus_none": "DeepGEMM 初始化失败（DEEPGEMM_GPU_CUS=None）",
    "hcu_rope_bf16_unsupported": "HCU RoPE JIT 不支持 bfloat16（仅 float32）",
    "kernel_vmfault": "HCU/HIP KERNEL VMFault（非法地址访问）",
    "moe_weight_shape_mismatch": "MoE expert 权重 shape 与 TP/量化布局不一致",
    "cuda_graph_dtype_mismatch": "Cuda graph 捕获时 matmul dtype 混用",
    "hcu_mla_page_size_none": "hcu_mla backend 要求 page_size 固定值但读到 None",
    "dist_network_error": "分布式网络断连（DistNetworkError/TCPStore）",
    "nccl_error": "NCCL/分布式通信错误",
    "oom_pin_memory": "load_model 后 UvaBuffer/pin_memory OOM",
    "oom_load_model": "load_model / make_layers 权重加载 OOM",
    "oom_generic": "通用 CUDA/HIP OOM",
    "rpc_call_timeout": "Engine RPC 调用超时（如 sample_tokens）",
    "engine_ready_timeout": "等待 EngineCore 就绪超时",
    "worker_init_failed": "WorkerProc 初始化失败（无更具体根因）",
    "engine_init_failed": "EngineCore 初始化失败（无更具体根因）",
    "process_killed": "进程被外部/编排 kill（SIGTERM/Killed）",
    "unknown": "unknown",
}

# family -> 展示名（sum 可复用）
FAMILY_LABELS = {
    "gpu_memory": "GPU 显存/内存不足（各阶段）",
    "config": "模型/量化配置错误",
    "platform_compat": "平台/架构兼容性",
    "distributed": "分布式通信",
    "engine_runtime": "Engine 运行期故障（RPC超时/EngineDead）",
    "engine_startup": "Engine/Worker 启动失败（无更具体根因）",
    "external_kill": "外部/编排杀进程",
    "unknown": "unknown",
}

# 根因规则：按顺序匹配，先命中先定类
ROOT_RULE_ORDER = (
    "free_mem_lt_util",
    "kv_cache_max_len_exceeded",
    "no_kv_cache_mem",
    "quant_config_mismatch",
    "hcu_mla_page_size_none",
    "arch_kernel_unsupported",
    "hcu_patch_compat",
    "no_accelerator",
    "deepgemm_cus_none",
    "hcu_rope_bf16_unsupported",
    "kernel_vmfault",
    "moe_weight_shape_mismatch",
    "cuda_graph_dtype_mismatch",
    "dist_network_error",
    "nccl_error",
    "oom_pin_memory",
    "oom_load_model",
    "oom_generic",
    "rpc_call_timeout",
    "engine_ready_timeout",
    "worker_init_failed",
    "engine_init_failed",
    # 具体根因优先；仅当无更具体报错时才归为外部 kill
    "process_killed",
)


# ---------------------------------------------------------------------------
# Meta / helpers
# ---------------------------------------------------------------------------


def _first_match(pattern, text):
    # type: (re.Pattern, str) -> str
    m = pattern.search(text or "")
    return (m.group(0).strip() if m else "")


def _contains_any(text, needles):
    # type: (str, Sequence[str]) -> bool
    t = text or ""
    return any(n in t for n in needles)


def extract_log_meta(text):
    # type: (str) -> Dict[str, str]
    """从 server log 头信息抽节点/IP/模型。"""
    text = text or ""
    node_m = _NODE_RE.search(text)
    ip_m = _IP_RE.search(text)
    model = ""
    for pat in (_MODEL_BANNER_RE, _MODEL_ARG_RE, _MODEL_TAG_RE):
        m = pat.search(text)
        if m:
            model = m.group(1).strip()
            break
    return {
        "node": node_m.group(1) if node_m else "",
        "ip": ip_m.group(1) if ip_m else "",
        "model": model,
    }


def detect_noise_tags(text):
    # type: (str) -> List[str]
    tags = []  # type: List[str]
    for name, pat in _NOISE_RULES:
        if pat.search(text or ""):
            tags.append(name)
    return tags


def detect_wrappers(text):
    # type: (str) -> List[str]
    """包装层失败信息（非根因）。"""
    text = text or ""
    out = []  # type: List[str]
    seen = set()  # type: set
    for pat in (_WORKER_FAILED_RE, _ENGINE_FAILED_RE):
        for m in pat.finditer(text):
            snip = re.sub(r"\s+", " ", m.group(0)).strip()
            if snip and snip not in seen:
                seen.add(snip)
                out.append(snip)
    return out


def infer_stage(text, category):
    # type: (str, str) -> str
    """根据 category + 栈线索推断失败阶段。"""
    text = text or ""
    if category == "free_mem_lt_util":
        return "init_device_request_memory"
    if category in ("no_kv_cache_mem", "kv_cache_max_len_exceeded"):
        return "initialize_kv_caches"
    if category == "quant_config_mismatch":
        return "model_config_validation"
    if category == "arch_kernel_unsupported":
        return "kernel_unsupported"
    if category == "hcu_patch_compat":
        return "hcu_patch_warmup"
    if category == "no_accelerator":
        return "device_detect"
    if category == "deepgemm_cus_none":
        return "deepgemm_init"
    if category == "hcu_rope_bf16_unsupported":
        return "cuda_graph_capture"
    if category == "kernel_vmfault":
        return "kernel_vmfault"
    if category == "moe_weight_shape_mismatch":
        return "moe_weight_load"
    if category == "cuda_graph_dtype_mismatch":
        return "cuda_graph_capture"
    if category == "hcu_mla_page_size_none":
        return "init_attention_backends"
    if category in ("dist_network_error", "nccl_error"):
        return "init_device_distributed"
    if category == "rpc_call_timeout":
        return "engine_rpc_runtime"
    if category == "process_killed":
        return "process_killed"
    if category == "engine_ready_timeout":
        return "engine_ready_wait"
    if category == "oom_pin_memory":
        return "load_model_pin_memory"
    if category == "oom_load_model":
        if _contains_any(text, ("make_layers", "initialize_model")):
            return "load_model_make_layers"
        return "load_model"
    for stage, needles in _STAGE_HINTS:
        if _contains_any(text, needles):
            return stage
    if category in ("worker_init_failed", "engine_init_failed"):
        return "engine_startup"
    return ""


def resolve_family(category):
    # type: (str) -> str
    """category → family。新增类型时在此补映射即可。"""
    cat = category or "unknown"
    if cat.startswith("oom_") or cat in (
        "free_mem_lt_util",
        "no_kv_cache_mem",
        "kv_cache_max_len_exceeded",
    ):
        return "gpu_memory"
    if cat in (
        "quant_config_mismatch",
        "moe_weight_shape_mismatch",
        "cuda_graph_dtype_mismatch",
        "hcu_mla_page_size_none",
    ):
        return "config"
    if cat in (
        "arch_kernel_unsupported",
        "hcu_patch_compat",
        "no_accelerator",
        "deepgemm_cus_none",
        "hcu_rope_bf16_unsupported",
        "kernel_vmfault",
    ):
        return "platform_compat"
    if cat in ("dist_network_error", "nccl_error"):
        return "distributed"
    if cat == "rpc_call_timeout":
        return "engine_runtime"
    if cat == "process_killed":
        return "external_kill"
    if cat in (
        "engine_ready_timeout",
        "worker_init_failed",
        "engine_init_failed",
    ):
        return "engine_startup"
    return "unknown"


# ---------------------------------------------------------------------------
# Root-cause matchers (priority order)
# ---------------------------------------------------------------------------


def _match_free_mem_lt_util(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_FREE_MEM_RE, text)
    if snip:
        return "free_mem_lt_util", snip
    return None


def _match_kv_cache_max_len_exceeded(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_KV_MAX_LEN_RE, text)
    if snip:
        return "kv_cache_max_len_exceeded", snip
    return None


def _match_no_kv_cache_mem(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_NO_KV_RE, text)
    if snip:
        return "no_kv_cache_mem", snip
    return None


def _match_quant_config_mismatch(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_QUANT_MISMATCH_RE, text)
    if snip:
        return "quant_config_mismatch", snip
    # 仅有 ModelConfig ValidationError 时也归此类（常见就是 quant 冲突）
    if _VALIDATION_MODELCONFIG_RE.search(text or "") and re.search(
        r"quantization", text or "", re.IGNORECASE
    ):
        head = _first_match(_VALIDATION_MODELCONFIG_RE, text)
        return "quant_config_mismatch", snip or head or "ModelConfig ValidationError"
    return None


def _match_arch_kernel_unsupported(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_ARCH_KERNEL_RE, text)
    if snip:
        # 去掉可能过长的前缀，保留关键句
        if "is not supported" in snip.lower():
            idx = snip.lower().find("is not supported")
            # 尽量带上算子名：向前找词边界
            start = max(0, snip.rfind(" ", 0, max(0, idx - 1)))
            snip = snip[start:].strip()
            if not snip.lower().startswith("runtimeerror"):
                # 若截断丢了类型前缀，仍可用
                pass
        return "arch_kernel_unsupported", snip
    return None


def _match_dist_network_error(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_DIST_NETWORK_ERROR_RE, text)
    if snip:
        return "dist_network_error", snip
    # 无完整异常类名时，用 TCPStore/Gloo 断连文案兜底（避免被 worker 包装吃掉）
    snip = _first_match(_DIST_NETWORK_RECV_RE, text)
    if snip and _contains_any(
        text,
        (
            "TCPStore",
            "ProcessGroupGloo",
            "init_distributed_environment",
            "init_worker_distributed_environment",
        ),
    ):
        return "dist_network_error", "DistNetworkError: " + snip
    return None


def _match_nccl_error(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_NCCL_ERROR_RE, text) or _first_match(
        _NCCL_ERROR_LOOSE_RE, text
    )
    if snip:
        if not snip.lower().startswith("runtimeerror"):
            snip = "RuntimeError: " + snip
        return "nccl_error", snip
    return None


def _match_hcu_patch_compat(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_HCU_PATCH_COMPAT_RE, text)
    if snip:
        return "hcu_patch_compat", snip
    return None


def _match_no_accelerator(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_NO_ACCELERATOR_RE, text)
    if snip:
        return "no_accelerator", snip
    # 无完整 RuntimeError 时，用检测失败文案兜底
    snip = _first_match(_HCU_DETECT_FAIL_RE, text)
    if snip and (
        _NO_CUDA_GPUS_RE.search(text or "")
        or "No CUDA GPUs" in snip
        or "not a HCU" in snip
    ):
        return "no_accelerator", snip
    if _NO_CUDA_GPUS_RE.search(text or "") and _contains_any(
        text, ("HCU detection failed", "get_device", "No accelerator")
    ):
        return "no_accelerator", "No CUDA GPUs are available"
    return None


def _match_deepgemm_cus_none(text):
    # type: (str) -> Optional[Tuple[str, str]]
    text = text or ""
    has_deepgemm = bool(
        _DEEPGEMM_CUS_SET_RE.search(text)
        or _contains_any(
            text,
            (
                "DEEPGEMM_GPU_CUS",
                "deep_gemm_wrapper",
                "deepgemm/utils.py",
                "import deepgemm",
            ),
        )
    )
    if not has_deepgemm:
        return None
    snip = _first_match(_DEEPGEMM_TYPEERROR_RE, text)
    if snip:
        return "deepgemm_cus_none", "DEEPGEMM_GPU_CUS: " + snip
    # TypeError 已被截断时，用 scheduler died + deepgemm 栈兜底
    snip = _first_match(_SCHEDULER_DIED_INIT_RE, text)
    if snip:
        return "deepgemm_cus_none", snip
    return None


def _match_kernel_vmfault(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_KERNEL_VMFAULT_RE, text)
    if snip:
        addr = _first_match(_INVALID_ADDR_ACCESS_RE, text)
        if addr:
            return "kernel_vmfault", snip + " | " + addr
        return "kernel_vmfault", snip
    snip = _first_match(_INVALID_ADDR_ACCESS_RE, text)
    if snip and (
        _VMFAULT_HSA_QUEUE_RE.search(text or "")
        or _contains_any(text, ("VMFault", "1stVMFaultAnalysis"))
    ):
        return "kernel_vmfault", snip
    if _VMFAULT_HSA_QUEUE_RE.search(text or "") and _contains_any(
        text, ("FaultAddress", "Error code:")
    ):
        return "kernel_vmfault", _first_match(_VMFAULT_HSA_QUEUE_RE, text)
    return None


def _match_hcu_rope_bf16_unsupported(text):
    # type: (str) -> Optional[Tuple[str, str]]
    """HCU rope.cuh JIT 仅允许 float32，bfloat16 触发 tvm InternalError。"""
    text = text or ""
    snip = _first_match(_HCU_ROPE_BF16_ROOT_RE, text)
    if not snip:
        return None
    if not (
        _HCU_ROPE_TVM_RE.search(text)
        or _contains_any(
            text,
            (
                "rope.cuh",
                "apply_rope_inplace",
                "apply_rope_with_cos_sin_cache_inplace",
                "tvm.error.InternalError",
                "run_rope",
            ),
        )
    ):
        return None
    # 统一展示为 Root cause 正文（去掉前缀）
    snip = re.sub(r"^- Root cause:\s*", "", snip, flags=re.IGNORECASE).strip()
    if "dtype value" not in snip.lower():
        snip = "Dtype value [bfloat16] not in the allowed options: [float32]"
    return "hcu_rope_bf16_unsupported", snip


def _match_moe_weight_shape_mismatch(text):
    # type: (str) -> Optional[Tuple[str, str]]
    """MoE fused_moe weight_loader 中 expert_data.copy_ shape 不一致。"""
    text = text or ""
    snip = _first_match(_MOE_WEIGHT_SHAPE_RE, text) or _first_match(
        _MOE_WEIGHT_SHAPE_LOOSE_RE, text
    )
    if not snip:
        return None
    if not _contains_any(
        text,
        (
            "expert_data.copy_",
            "_load_w13",
            "_load_w2",
            "fused_moe_triton",
            "do_load_weights",
            "weight_loader",
        ),
    ):
        return None
    if not snip.lower().startswith("runtimeerror"):
        snip = "RuntimeError: " + snip
    return "moe_weight_shape_mismatch", snip


def _match_cuda_graph_dtype_mismatch(text):
    # type: (str) -> Optional[Tuple[str, str]]
    """Cuda graph capture 时 mat1/mat2 dtype 不一致（如 BF16 vs Half）。"""
    snip = _first_match(_CUDA_GRAPH_DTYPE_RE, text) or _first_match(
        _MATMUL_DTYPE_MISMATCH_RE, text
    )
    if not snip:
        return None
    # 无 Capture 包装时，要求同 log 有 graph 捕获线索，避免误伤其它 matmul
    if "Capture cuda graph failed" not in snip and not _contains_any(
        text or "",
        (
            "Capture cuda graph failed",
            "capture_cuda_graphs",
            "init_cuda_graphs",
            "CudaGraphRunner",
        ),
    ):
        return None
    return "cuda_graph_dtype_mismatch", snip


def _match_hcu_mla_page_size_none(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_HCU_MLA_PAGE_SIZE_RE, text) or _first_match(
        _HCU_MLA_PAGE_SIZE_LOOSE_RE, text
    )
    if snip:
        if not snip.lower().startswith("valueerror"):
            snip = "ValueError: " + snip
        return "hcu_mla_page_size_none", snip
    return None


def _match_engine_ready_timeout(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_ENGINE_READY_TIMEOUT_RE, text)
    if snip:
        return "engine_ready_timeout", snip
    return None


def _match_rpc_call_timeout(text):
    # type: (str) -> Optional[Tuple[str, str]]
    """运行期 Engine RPC 超时（如 sample_tokens），常伴随 EngineDeadError。"""
    snip = _first_match(_RPC_CALL_TIMEOUT_RE, text)
    if snip:
        return "rpc_call_timeout", snip
    # RPC 文案被截断时：EngineDead + timed out / get_response 超时线索
    if _ENGINE_DEAD_ERROR_RE.search(text or "") or _ENGINE_CORE_FATAL_RE.search(
        text or ""
    ):
        if _contains_any(
            text,
            (
                "RPC call to",
                "timed out",
                "TimeoutError",
                "get_response",
            ),
        ):
            dead = _first_match(_ENGINE_DEAD_ERROR_RE, text) or _first_match(
                _ENGINE_CORE_FATAL_RE, text
            )
            return "rpc_call_timeout", dead or "EngineDeadError: EngineCore RPC timeout"
    return None


def _match_oom_pin_memory(text):
    # type: (str) -> Optional[Tuple[str, str]]
    if not _GENERIC_OOM_RE.search(text or ""):
        return None
    if not _contains_any(
        text, ("UvaBuffer", "pin_memory=True", "StagedWriteTensor")
    ):
        return None
    snip = (
        _first_match(_ACCEL_OOM_RE, text)
        or _first_match(_CUDA_OOM_RE, text)
        or _first_match(_TORCH_OOM_RE, text)
        or "CUDA/HIP out of memory (pin_memory/UvaBuffer)"
    )
    if _HIP_OOM_RE.search(text or "") and "hipError" not in snip:
        snip = snip + " [hipErrorOutOfMemory]"
    return "oom_pin_memory", snip


def _match_oom_load_model(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_TORCH_OOM_RE, text)
    if not snip:
        # AcceleratorError 也可能在 load_model，但 pin_memory 已优先吃掉
        if not (
            _ACCEL_OOM_RE.search(text or "")
            or _CUDA_OOM_RE.search(text or "")
            or _HIP_OOM_RE.search(text or "")
        ):
            return None
        if not _contains_any(
            text, ("load_model", "make_layers", "initialize_model")
        ):
            return None
        snip = (
            _first_match(_ACCEL_OOM_RE, text)
            or _first_match(_CUDA_OOM_RE, text)
            or "CUDA/HIP out of memory during load_model"
        )
    else:
        # torch.OutOfMemoryError 默认归 load_model（当前样本均如此）
        if not _contains_any(
            text,
            (
                "load_model",
                "make_layers",
                "initialize_model",
                "model_loader",
            ),
        ):
            # 仍有 OOM 文本但无栈线索 → 交给 oom_generic
            return None
    return "oom_load_model", snip


def _match_oom_generic(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = (
        _first_match(_TORCH_OOM_RE, text)
        or _first_match(_ACCEL_OOM_RE, text)
        or _first_match(_CUDA_OOM_RE, text)
    )
    if not snip and _HIP_OOM_RE.search(text or ""):
        snip = "hipErrorOutOfMemory"
    if not snip and _GENERIC_OOM_RE.search(text or ""):
        snip = _first_match(_GENERIC_OOM_RE, text) or "out of memory"
    if snip:
        return "oom_generic", snip
    return None


def _match_worker_init_failed(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_WORKER_FAILED_RE, text)
    if snip:
        return "worker_init_failed", snip
    return None


def _match_engine_init_failed(text):
    # type: (str) -> Optional[Tuple[str, str]]
    snip = _first_match(_ENGINE_FAILED_RE, text)
    if snip:
        return "engine_init_failed", snip
    return None


def _match_process_killed(text):
    # type: (str) -> Optional[Tuple[str, str]]
    """外部/编排杀进程：shell Killed、force kill、SIGTERM 收尾。"""
    snip = _first_match(_SHELL_PROCESS_KILLED_RE, text) or _first_match(
        _SHELL_KILLED_LOOSE_RE, text
    )
    if snip:
        snip = re.sub(r"\s+", " ", snip).strip()
        return "process_killed", snip
    snip = _first_match(_FORCE_KILL_PROCESS_RE, text)
    if snip:
        return "process_killed", snip
    # 仅有 SIGTERM 收尾、且无其它已匹配根因时（由规则顺序保证）
    snip = _first_match(_SIGTERM_TRIGGER_RE, text)
    if snip and _contains_any(
        text,
        (
            "[shutdown]",
            "Killed",
            "force killing",
            "send sigterm",
            "signal=SIGTERM",
        ),
    ):
        return "process_killed", snip
    # uvicorn/sglang: Received SIGTERM / SIGTERM received（无更具体根因时）
    snip = _first_match(_SIGTERM_RECEIVED_RE, text)
    if snip:
        snip = re.sub(r"\s+", " ", snip).strip()
        return "process_killed", snip
    return None


_ROOT_MATCHERS = {
    "free_mem_lt_util": _match_free_mem_lt_util,
    "kv_cache_max_len_exceeded": _match_kv_cache_max_len_exceeded,
    "no_kv_cache_mem": _match_no_kv_cache_mem,
    "quant_config_mismatch": _match_quant_config_mismatch,
    "hcu_mla_page_size_none": _match_hcu_mla_page_size_none,
    "arch_kernel_unsupported": _match_arch_kernel_unsupported,
    "hcu_patch_compat": _match_hcu_patch_compat,
    "no_accelerator": _match_no_accelerator,
    "deepgemm_cus_none": _match_deepgemm_cus_none,
    "hcu_rope_bf16_unsupported": _match_hcu_rope_bf16_unsupported,
    "kernel_vmfault": _match_kernel_vmfault,
    "moe_weight_shape_mismatch": _match_moe_weight_shape_mismatch,
    "cuda_graph_dtype_mismatch": _match_cuda_graph_dtype_mismatch,
    "dist_network_error": _match_dist_network_error,
    "nccl_error": _match_nccl_error,
    "oom_pin_memory": _match_oom_pin_memory,
    "oom_load_model": _match_oom_load_model,
    "oom_generic": _match_oom_generic,
    "rpc_call_timeout": _match_rpc_call_timeout,
    "engine_ready_timeout": _match_engine_ready_timeout,
    "worker_init_failed": _match_worker_init_failed,
    "engine_init_failed": _match_engine_init_failed,
    "process_killed": _match_process_killed,
}


def match_root_cause(text):
    # type: (str) -> Tuple[str, str]
    """按 ROOT_RULE_ORDER 匹配根因，返回 (category, root_snippet)。"""
    text = text or ""
    for cat in ROOT_RULE_ORDER:
        fn = _ROOT_MATCHERS[cat]
        hit = fn(text)
        if hit:
            return hit
    return "unknown", ""


# ---------------------------------------------------------------------------
# Fingerprint (after classification)
# ---------------------------------------------------------------------------

_CUDA_DEV_RE = re.compile(r"cuda:\d+", re.IGNORECASE)
_GPU_ID_RE = re.compile(r"\bGPU\s+\d+\b", re.IGNORECASE)
_FLOAT_RE = re.compile(r"\b\d+\.\d+\b")
_INT_RE = re.compile(r"\b\d+\b")
_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_PATH_RE = re.compile(r"(?:/[\w.-]+){2,}")


def normalize_for_fingerprint(text):
    # type: (str) -> str
    """规范化报错文本：抹平设备号/数值/路径，便于同类合并。"""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = _CUDA_DEV_RE.sub("cuda:<ID>", t)
    t = _GPU_ID_RE.sub("GPU <ID>", t)
    t = _HEX_RE.sub("<HEX>", t)
    t = _PATH_RE.sub("<PATH>", t)
    t = _FLOAT_RE.sub("<F>", t)
    t = _INT_RE.sub("<N>", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip().lower()


def fingerprint_of(norm_text):
    # type: (str) -> str
    return hashlib.sha1(
        (norm_text or "").encode("utf-8", errors="replace")
    ).hexdigest()[:16]


def fingerprint_basis(classification):
    # type: (Dict[str, Any]) -> str
    """指纹基底：category|stage（分门归类后的稳定键）。

    同类根因跨模型应落在同一指纹；root_snippet 仅作展示，不进指纹键，
    避免显存数值差异拆散同 category。
    """
    cat = str((classification or {}).get("category") or "unknown")
    stage = str((classification or {}).get("stage") or "")
    return "{0}|{1}".format(cat, stage)


def fingerprint_from_classification(classification):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    """从分类结果提取指纹字段（不修改入参，返回新 dict 片段）。"""
    cls = classification or {}
    cat = str(cls.get("category") or "unknown")
    label = str(cls.get("category_label") or CATEGORY_LABELS.get(cat, cat))
    stage = str(cls.get("stage") or "")
    root = str(cls.get("root_snippet") or "").strip()
    wrappers = cls.get("wrappers") or []
    basis = fingerprint_basis(cls)
    norm = normalize_for_fingerprint(basis)
    fp = fingerprint_of(norm) if cls.get("ok") else ""
    lines = [
        "[{0}]".format(label),
        "category={0}".format(cat),
        "stage={0}".format(stage or "-"),
        "family={0}".format(cls.get("family") or "-"),
    ]
    if root:
        lines.append(root)
    if wrappers:
        lines.append("wrappers: " + " | ".join(str(w) for w in wrappers[:3]))
    full = "\n".join(lines)
    sig = "{0} | stage={1}".format(label, stage or "-")
    return {
        "fingerprint": fp,
        "signature": sig,
        "full_text": full,
        "preview": full[:PREVIEW_CHARS],
        "norm": norm,
        "count_in_log": 1,
        "source": "classify",
        "category": cat,
        "category_label": label,
        "stage": stage,
        "family": cls.get("family") or "",
    }


def attach_fingerprint(classification):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    """就地写入指纹字段，返回同一 dict。"""
    fp = fingerprint_from_classification(classification)
    classification.update(fp)
    return classification


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def classify_server_log(text, path=""):
    # type: (str, str) -> Dict[str, Any]
    """对一份 server log 文本做语义分类，并提取指纹。

    返回:
      ok / path / meta / category / category_label / stage /
      root_snippet / wrappers / noise_tags / family /
      fingerprint / signature / full_text / preview / norm / source
    """
    text = text or ""
    meta = extract_log_meta(text)
    category, root_snippet = match_root_cause(text)
    stage = infer_stage(text, category)
    wrappers = detect_wrappers(text)
    noise = detect_noise_tags(text)

    family = resolve_family(category)

    result = {
        "ok": True,
        "error": "",
        "path": path or "",
        "meta": meta,
        "category": category,
        "category_label": CATEGORY_LABELS.get(category, category),
        "stage": stage,
        "root_snippet": root_snippet,
        "wrappers": wrappers,
        "noise_tags": noise,
        "family": family,
    }  # type: Dict[str, Any]
    return attach_fingerprint(result)


def classify_server_log_path(path):
    # type: (str) -> Dict[str, Any]
    """读路径并分类。失败时 ok=False。"""
    result = {
        "ok": False,
        "error": "",
        "path": path or "",
        "meta": {"node": "", "ip": "", "model": ""},
        "category": "unknown",
        "category_label": CATEGORY_LABELS["unknown"],
        "stage": "",
        "root_snippet": "",
        "wrappers": [],
        "noise_tags": [],
        "family": "unknown",
    }  # type: Dict[str, Any]
    if not path or not os.path.isfile(path):
        result["error"] = "日志不存在: {0}".format(path)
        return attach_fingerprint(result)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError as exc:
        result["error"] = "读日志失败: {0}".format(exc)
        return attach_fingerprint(result)
    if not (raw or "").strip():
        result["error"] = "日志为空"
        return attach_fingerprint(result)
    return classify_server_log(raw, path=path)


def summarize_common_categories(results, min_count=2, by="category"):
    # type: (Sequence[Dict[str, Any]], int, str) -> List[Dict[str, Any]]
    """跨多份分类结果汇总共同 category/family。

    by: "category" | "family"
    每组含: key / label / count / models / nodes / paths / stages / samples
    """
    key_field = "family" if by == "family" else "category"
    buckets = defaultdict(lambda: {
        "key": "",
        "label": "",
        "count": 0,
        "models": [],
        "nodes": [],
        "paths": [],
        "stages": [],
        "samples": [],
    })  # type: Dict[str, dict]

    for item in results or []:
        if not item or not item.get("ok"):
            continue
        key = str(item.get(key_field) or "unknown")
        b = buckets[key]
        b["key"] = key
        if key_field == "family":
            b["label"] = FAMILY_LABELS.get(key, key)
        else:
            b["label"] = item.get("category_label") or CATEGORY_LABELS.get(
                key, key
            )
        b["count"] += 1
        meta = item.get("meta") or {}
        model = (meta.get("model") or "").strip()
        node = (meta.get("node") or "").strip()
        path = (item.get("path") or "").strip()
        stage = (item.get("stage") or "").strip()
        if model and model not in b["models"]:
            b["models"].append(model)
        if node and node not in b["nodes"]:
            b["nodes"].append(node)
        if path and path not in b["paths"]:
            b["paths"].append(path)
        if stage and stage not in b["stages"]:
            b["stages"].append(stage)
        if len(b["samples"]) < 3:
            snip = (item.get("root_snippet") or "").strip()
            if snip:
                b["samples"].append(snip[:300])

    groups = []  # type: List[dict]
    for key, b in buckets.items():
        if int(b["count"]) < int(min_count):
            continue
        # unknown 不作为“共同错误”输出（除非调用方把 min_count 设 1 且只有它）
        if key == "unknown" and int(min_count) >= 2:
            continue
        groups.append(b)

    groups.sort(key=lambda g: (-int(g["count"]), g["key"]))
    return groups


def classify_paths(paths):
    # type: (Iterable[str]) -> List[Dict[str, Any]]
    return [classify_server_log_path(p) for p in paths]


def format_classification_text(result):
    # type: (Dict[str, Any]) -> str
    if not result.get("ok"):
        return "FAIL path={0} error={1}".format(
            result.get("path"), result.get("error")
        )
    meta = result.get("meta") or {}
    return (
        "category={0} ({1})\n"
        "  family={2} stage={3}\n"
        "  node={4} model={5}\n"
        "  root={6}\n"
        "  wrappers={7}\n"
        "  noise={8}\n"
        "  path={9}"
    ).format(
        result.get("category"),
        result.get("category_label"),
        result.get("family"),
        result.get("stage") or "-",
        meta.get("node") or "-",
        meta.get("model") or "-",
        (result.get("root_snippet") or "-")[:200],
        result.get("wrappers") or [],
        result.get("noise_tags") or [],
        result.get("path") or "-",
    )


def format_summary_markdown(category_groups, family_groups=None):
    # type: (Sequence[dict], Optional[Sequence[dict]]) -> str
    """CLI 本地汇总用 markdown；跨模型报表由 sum_common_errors 自行拼装。"""
    lines = []  # type: List[str]
    lines.append("## 语义共同根因（classify_server_log_errors）")
    lines.append("")
    if family_groups:
        lines.append("### 按 family（粗粒度）")
        lines.append("")
        if not family_groups:
            lines.append("> 无")
            lines.append("")
        else:
            for i, g in enumerate(family_groups, 1):
                lines.append(
                    "{0}. **{1}** — 出现 {2} 次".format(
                        i, g.get("label") or g.get("key"), g.get("count")
                    )
                )
                lines.append("   - key: `{0}`".format(g.get("key")))
                if g.get("models"):
                    lines.append(
                        "   - 模型: "
                        + ", ".join("`{0}`".format(m) for m in g["models"])
                    )
                if g.get("nodes"):
                    lines.append(
                        "   - 节点: "
                        + ", ".join("`{0}`".format(n) for n in g["nodes"])
                    )
                lines.append("")
    lines.append("### 按 category（细粒度）")
    lines.append("")
    if not category_groups:
        lines.append("> 未发现跨 log 共同语义根因（category 出现次数 < 阈值）。")
        lines.append("")
        return "\n".join(lines)
    for i, g in enumerate(category_groups, 1):
        lines.append(
            "{0}. **{1}** — 出现 {2} 次".format(
                i, g.get("label") or g.get("key"), g.get("count")
            )
        )
        lines.append("   - category: `{0}`".format(g.get("key")))
        if g.get("stages"):
            lines.append(
                "   - stage: "
                + ", ".join("`{0}`".format(s) for s in g["stages"])
            )
        if g.get("models"):
            lines.append(
                "   - 模型: "
                + ", ".join("`{0}`".format(m) for m in g["models"])
            )
        if g.get("nodes"):
            lines.append(
                "   - 节点: "
                + ", ".join("`{0}`".format(n) for n in g["nodes"])
            )
        if g.get("samples"):
            lines.append("   - 样例:")
            lines.append("")
            lines.append("```")
            lines.append(g["samples"][0])
            lines.append("```")
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _collect_paths(argv_paths, directory):
    # type: (Sequence[str], Optional[str]) -> List[str]
    paths = []  # type: List[str]
    for p in argv_paths or []:
        if p and os.path.isfile(p):
            paths.append(os.path.abspath(p))
    if directory:
        d = os.path.abspath(directory)
        if not os.path.isdir(d):
            raise ValueError("目录不存在: {0}".format(d))
        for name in sorted(os.listdir(d)):
            if not name.endswith(".log"):
                continue
            paths.append(os.path.join(d, name))
    # 去重保序
    seen = set()  # type: set
    out = []  # type: List[str]
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def build_arg_parser():
    # type: () -> argparse.ArgumentParser
    p = argparse.ArgumentParser(
        description="语义分类 server 报错 log，并汇总共同 category"
    )
    p.add_argument("paths", nargs="*", help="server log 路径")
    p.add_argument("--dir", default=None, help="扫描目录下全部 *.log")
    p.add_argument(
        "--min-count",
        type=int,
        default=2,
        help="共同根因最少出现次数，默认 2",
    )
    p.add_argument("--json", action="store_true", help="JSON 输出")
    return p


def main(argv=None):
    # type: (Optional[Sequence[str]]) -> int
    args = build_arg_parser().parse_args(argv)
    try:
        paths = _collect_paths(args.paths, args.dir)
    except ValueError as exc:
        print("错误: {0}".format(exc), file=sys.stderr)
        return 2
    if not paths:
        print("错误: 未指定 log 文件", file=sys.stderr)
        return 2

    results = classify_paths(paths)
    cat_groups = summarize_common_categories(
        results, min_count=int(args.min_count), by="category"
    )
    fam_groups = summarize_common_categories(
        results, min_count=int(args.min_count), by="family"
    )

    if args.json:
        payload = {
            "results": results,
            "common_categories": cat_groups,
            "common_families": fam_groups,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    fail_n = 0
    for r in results:
        if not r.get("ok"):
            fail_n += 1
        print(format_classification_text(r))
        print("-" * 60)
    print(
        "合计 {0} 份，失败 {1}；共同 category {2}；共同 family {3}".format(
            len(results), fail_n, len(cat_groups), len(fam_groups)
        )
    )
    print("")
    print(format_summary_markdown(cat_groups, fam_groups))
    return 0 if fail_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
