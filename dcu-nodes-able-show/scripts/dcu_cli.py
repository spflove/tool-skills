#!/usr/bin/env python3
"""
dcu_cli.py — dcu-nodes-able-show 统一入口

子命令：
  status                           onboarding 状态 + next_step
  doctor                           自检脚本与依赖（python3/expect）
  precheck [SHEET_ID]              预检 / 列 sheet / 列节点分组
  creds [--diagnose | --set-*]     读写 ~/.dcu_nodes_creds
  nodes resolve NAME...            节点名 → IP
  nodes group [PREFIX]             分组 → IP 列表（machine_type / 最大组）
  run [MODE] SHEET_ID NODE_LIST [TOTP]  SSH 检测 + CSV + 飞书（MODE 省略读 defaults）

配套脚本（由 run 自动调用，无需手动执行）：
  check_dcu.py — 远端 hy-smi 检测
  dcu_check.sh — expect SSH（jump/direct）
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional

# ── 常量 ──────────────────────────────────────────────────────────────────────

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CREDS_FILE = os.path.expanduser("~/.dcu_nodes_creds")
_STATE_ROOT = os.environ.get("DCU_STATE_DIR") or os.path.join(tempfile.gettempdir(), "dcu_nodes_skill")


def _ensure_state_root() -> str:
    os.makedirs(_STATE_ROOT, exist_ok=True)
    return _STATE_ROOT


def _state_file(name: str) -> str:
    return os.path.join(_ensure_state_root(), name)


SESSION_ENV = _state_file("dcu_session.sh")
HOST_MAP_FILE = _state_file("dcu_host_map.json")
HOST_MAP_META_FILE = _state_file("dcu_host_map_meta.json")
SHEET_VALUES_FILE = _state_file("dcu_sheet_values.json")
SPREADSHEET_TOKEN = "CSxLwa8c4iI89Zk9PTvcZyvVnsh"
FEISHU_BASE = "https://open.feishu.cn/open-apis"
TEXT_MAX_LEN = 4000
TABLE_PAGE_SIZE = 50
ALLOWED_PREFIX = ("cpu", "nmz", "sglang", "bw", "kme")

# 飞书应用需开通的 scope（与 SKILL.md 一致）
FEISHU_REQUIRED_SCOPES = {
    "sheets": "sheets:spreadsheet:readonly",
    "im": "im:message",
    "im_bot": "im:message:send_as_bot",
    "contact": "contact:user.id:readonly",
}
# 常见无权限 / 鉴权失败 code
FEISHU_PERM_ERROR_CODES = frozenset({99991672, 99991668, 91403, 99991663})
FEISHU_TOKEN_ERROR_CODES = frozenset({99991668, 99991663})


def is_token_error(code) -> bool:
    try:
        return int(code) in FEISHU_TOKEN_ERROR_CODES
    except (TypeError, ValueError):
        return False


def refresh_feishu_token() -> int:
    """用 creds 中的 app 凭据刷新 session 里的 FEISHU_TOKEN。"""
    if not os.path.exists(CREDS_FILE):
        return 1
    creds = load_creds()
    if diagnose_feishu(creds):
        return 1
    feishu = creds["feishu"]
    try:
        token = get_feishu_token(feishu["app_id"], feishu["app_secret"])
    except RuntimeError:
        return 1
    write_session_env(token)
    print("feishu token 已刷新", file=sys.stderr)
    return 0


def feishu_perm_hint(context: str, code=None, msg: str = "") -> None:
    """权限或 API 失败时，输出可操作的飞书开放平台指引。"""
    msg_l = (msg or "").lower()
    scopes: List[str] = []

    if context in ("sheets", "sheet", "spreadsheet"):
        scopes.append(FEISHU_REQUIRED_SCOPES["sheets"])
    elif context in ("contact", "open_id", "lookup"):
        scopes.append(FEISHU_REQUIRED_SCOPES["contact"])
    elif context in ("im", "message", "send"):
        scopes.extend([FEISHU_REQUIRED_SCOPES["im"], FEISHU_REQUIRED_SCOPES["im_bot"]])
    elif code in FEISHU_PERM_ERROR_CODES or "permission" in msg_l or "scope" in msg_l or "access denied" in msg_l:
        scopes = list(FEISHU_REQUIRED_SCOPES.values())

    if "spreadsheet" in msg_l or "sheet" in msg_l:
        if FEISHU_REQUIRED_SCOPES["sheets"] not in scopes:
            scopes.insert(0, FEISHU_REQUIRED_SCOPES["sheets"])
    if "contact" in msg_l or "user_id" in msg_l or "open_id" in msg_l:
        if FEISHU_REQUIRED_SCOPES["contact"] not in scopes:
            scopes.append(FEISHU_REQUIRED_SCOPES["contact"])
    if "im" in msg_l or "message" in msg_l or "bot" in msg_l:
        for s in (FEISHU_REQUIRED_SCOPES["im"], FEISHU_REQUIRED_SCOPES["im_bot"]):
            if s not in scopes:
                scopes.append(s)

    if not scopes:
        scopes = list(FEISHU_REQUIRED_SCOPES.values())

    print("FEISHU-PERM-HINT:", file=sys.stderr)
    print("  1. 打开 https://open.feishu.cn/app → 选择你的自建应用 →「权限管理」", file=sys.stderr)
    print("  2. 搜索并开通以下 scope（缺一不可）：", file=sys.stderr)
    for s in scopes:
        print(f"     · {s}", file=sys.stderr)
    print("  3.「创建版本」→「发布」→ 等待约 1 分钟生效", file=sys.stderr)
    if context in ("im", "message", "send"):
        print("  4. 在飞书客户端搜索该机器人，主动发一条消息（建立私聊会话）", file=sys.stderr)
    if code in (230011, 230013) or "230011" in msg_l or "230013" in msg_l:
        print("  提示：用户尚未与机器人建立会话，请在飞书中打开机器人并发送任意消息", file=sys.stderr)


def format_feishu_api_error(context: str, result: dict) -> str:
    code = result.get("code")
    msg = result.get("msg", "")
    return f"code={code} msg={msg}"


def find_python_bin() -> Optional[str]:
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    return None


def ssh_run_deps_ok() -> bool:
    return bool(shutil.which("expect") and shutil.which("ssh") and shutil.which("scp"))


def platform_run_hint() -> None:
    if sys.platform == "win32":
        print(
            "WIN-HINT: 原生 Windows 无法 run（需 expect+OpenSSH）。"
            "飞书配置/precheck/nodes 可用；SSH 检测请用 WSL2 或 Linux/macOS。",
            file=sys.stderr,
        )
    elif not ssh_run_deps_ok():
        print(
            "HINT: run 需要 expect、ssh、scp 均在 PATH 中。"
            "Linux: sudo apt install expect openssh-client；macOS: brew install expect",
            file=sys.stderr,
        )


# ── creds（原 read_creds.py）──────────────────────────────────────────────────

def sanitize_sheet_id(sheet_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", sheet_id)


def load_creds() -> dict:
    if not os.path.exists(CREDS_FILE):
        return {}
    with open(CREDS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_creds(creds: dict) -> None:
    os.makedirs(os.path.dirname(CREDS_FILE) or ".", exist_ok=True)
    with open(CREDS_FILE, "w", encoding="utf-8") as f:
        json.dump(creds, f, ensure_ascii=False, indent=2)
    os.chmod(CREDS_FILE, 0o600)


def set_jump_entry(cluster_name, sheet_id, host, user, password, port=None):
    creds = load_creds() if os.path.exists(CREDS_FILE) else {}
    creds.setdefault("jumps", {})[cluster_name] = {
        "sheet_id": sheet_id, "host": host, "user": user, "password": password,
    }
    if port is not None:
        creds["jumps"][cluster_name]["port"] = int(port)
    defaults = creds.setdefault("defaults", {})
    defaults["last_sheet_id"] = sheet_id
    defaults["last_cluster_name"] = cluster_name
    defaults["connection_mode"] = "jump"
    if not defaults.get("cluster_name"):
        defaults["cluster_name"] = cluster_name
    save_creds(creds)
    print(f"jumps[{cluster_name}] 已保存到 {CREDS_FILE}", file=sys.stderr)
    print("defaults.connection_mode = jump 已同步", file=sys.stderr)


def set_target_entry(cluster_name, sheet_id, host, user, password, port=None):
    creds = load_creds() if os.path.exists(CREDS_FILE) else {}
    creds.setdefault("targets", {})[cluster_name] = {
        "sheet_id": sheet_id, "host": host, "user": user, "password": password,
        "port": int(port) if port is not None else 22,
    }
    defaults = creds.setdefault("defaults", {})
    defaults["last_sheet_id"] = sheet_id
    defaults["last_cluster_name"] = cluster_name
    defaults["connection_mode"] = "direct"
    if not defaults.get("cluster_name"):
        defaults["cluster_name"] = cluster_name
    save_creds(creds)
    print(f"targets[{cluster_name}] 已保存到 {CREDS_FILE}", file=sys.stderr)
    print("defaults.connection_mode = direct 已同步", file=sys.stderr)


def set_feishu_entry(app_id: str, app_secret: str, user_open_id: str = "") -> None:
    creds = load_creds() if os.path.exists(CREDS_FILE) else {}
    feishu = creds.setdefault("feishu", {})
    feishu["app_id"] = app_id.strip()
    feishu["app_secret"] = app_secret.strip()
    if user_open_id:
        feishu["user_open_id"] = user_open_id.strip()
    save_creds(creds)
    print(f"feishu 凭据已保存到 {CREDS_FILE}", file=sys.stderr)


def set_connection_mode(mode: str) -> None:
    if mode not in ("jump", "direct"):
        raise ValueError("mode 必须是 jump 或 direct")
    creds = load_creds() if os.path.exists(CREDS_FILE) else {}
    creds.setdefault("defaults", {})["connection_mode"] = mode
    save_creds(creds)
    print(f"defaults.connection_mode = {mode} 已保存", file=sys.stderr)


def record_last_cluster(sheet_id: str, cluster_name: str) -> None:
    creds = load_creds() if os.path.exists(CREDS_FILE) else {}
    defaults = creds.setdefault("defaults", {})
    defaults["last_sheet_id"] = sheet_id
    defaults["last_cluster_name"] = cluster_name
    save_creds(creds)


def lookup_open_id_by_email(app_id: str, app_secret: str, email: str) -> str:
    token = get_feishu_token(app_id, app_secret)
    result = _http_request(
        "POST",
        f"{FEISHU_BASE}/contact/v3/users/batch_get_id?user_id_type=open_id",
        headers={"Authorization": f"Bearer {token}"},
        body={"emails": [email.strip()]},
    )
    if result.get("code") != 0:
        err = format_feishu_api_error("contact", result)
        feishu_perm_hint("contact", result.get("code"), result.get("msg", ""))
        raise RuntimeError(f"查 open_id 失败 {err}")
    users = (result.get("data") or {}).get("user_list") or []
    for u in users:
        if u.get("email") == email.strip() and u.get("user_id"):
            return u["user_id"]
    raise RuntimeError(f"未找到邮箱 {email} 对应的 open_id（确认应用已开通 contact:user.id:readonly 且用户在同租户）")


def diagnose_feishu(creds: dict) -> List[str]:
    missing = []
    feishu = creds.get("feishu", {})
    for k in ("app_id", "app_secret", "user_open_id"):
        if not feishu.get(k):
            missing.append(f"feishu.{k}")
    return missing


def diagnose_cluster_creds(creds: dict) -> List[str]:
    missing = []

    jumps = creds.get("jumps", {}) or {}
    targets = creds.get("targets", {}) or {}
    sheet_clusters: Dict[str, dict] = {}
    for name, info in jumps.items():
        sid = info.get("sheet_id", "")
        sheet_clusters.setdefault(sid, {"jumps": [], "targets": []})["jumps"].append((name, info))
    for name, info in targets.items():
        sid = info.get("sheet_id", "")
        sheet_clusters.setdefault(sid, {"jumps": [], "targets": []})["targets"].append((name, info))

    if not sheet_clusters:
        missing.append("jumps 或 targets 段为空（至少需要 1 个集群的连接凭据）")

    for sid, clusters in sheet_clusters.items():
        has_user_pass = any(
            info.get("user") and info.get("password")
            for _, info in clusters["jumps"] + clusters["targets"]
        )
        if not has_user_pass:
            for name, _ in clusters["jumps"]:
                if not jumps[name].get("user"):
                    missing.append(f"jumps[{name}].user（且 targets 中也无对应 user）")
                if not jumps[name].get("password"):
                    missing.append(f"jumps[{name}].password（且 targets 中也无对应 password）")
            for name, _ in clusters["targets"]:
                if not targets[name].get("user") and not any(j.get("user") for j, _ in clusters["jumps"]):
                    missing.append(f"targets[{name}].user（且 jumps 中也无对应 user）")
                if not targets[name].get("password") and not any(j.get("password") for j, _ in clusters["jumps"]):
                    missing.append(f"targets[{name}].password（且 jumps 中也无对应 password）")
        for n, info in clusters["jumps"]:
            if not info.get("host"):
                missing.append(f"jumps[{n}].host")
            if not info.get("sheet_id"):
                missing.append(f"jumps[{n}].sheet_id")
            if "port" in info:
                try:
                    int(info["port"])
                except (ValueError, TypeError):
                    missing.append(f"jumps[{n}].port (not int)")
        for n, info in clusters["targets"]:
            # direct 模式 host 可留空，run 时用 NODE_LIST 第一个 IP
            if not info.get("sheet_id"):
                missing.append(f"targets[{n}].sheet_id")

    return missing


def diagnose_creds(creds: dict) -> int:
    missing = diagnose_feishu(creds) + diagnose_cluster_creds(creds)
    if missing:
        print("MISSING:", file=sys.stderr)
        for m in sorted(set(missing)):
            print(f"  - {m}", file=sys.stderr)
        return 1
    jumps = creds.get("jumps", {}) or {}
    targets = creds.get("targets", {}) or {}
    total = len(jumps) + len(targets)
    print(f"OK: {total} 个集群凭据就绪（jumps={len(jumps)}, targets={len(targets)}）, feishu 凭据齐", file=sys.stderr)
    return 0


def emit_exports(creds: dict) -> None:
    feishu = creds.get("feishu", {})
    for key, env in (("app_id", "FEISHU_APP_ID"), ("app_secret", "FEISHU_APP_SECRET"), ("user_open_id", "FEISHU_USER_OPEN_ID")):
        if key in feishu:
            print(f"export {env}={shlex.quote(str(feishu[key]))}")

    defaults = creds.get("defaults", {}) or {}
    if "cluster_name" in defaults:
        print(f"export DEFAULT_CLUSTER_NAME={shlex.quote(str(defaults['cluster_name']))}")
    if "machine_type" in defaults:
        print(f"export DEFAULT_MACHINE_TYPE={shlex.quote(str(defaults['machine_type']))}")

    jumps = creds.get("jumps", {}) or {}
    targets = creds.get("targets", {}) or {}
    jumps_by_key = {sanitize_sheet_id(i.get("sheet_id", "unknown")): {**i, "_cluster_name": cn} for cn, i in jumps.items()}
    targets_by_key = {sanitize_sheet_id(i.get("sheet_id", "unknown")): {**i, "_cluster_name": cn} for cn, i in targets.items()}

    for key in sorted(set(jumps_by_key) | set(targets_by_key)):
        j_info, t_info = jumps_by_key.get(key, {}), targets_by_key.get(key, {})
        if j_info:
            cn = j_info.get("_cluster_name", "?")
            print(f"export JUMP_{key}_CLUSTER_NAME={shlex.quote(str(cn))}")
            if "host" in j_info:
                print(f"export JUMP_{key}_HOST={shlex.quote(str(j_info['host']))}")
            if j_info.get("port"):
                try:
                    print(f"export JUMP_{key}_PORT={int(j_info['port'])}")
                except (ValueError, TypeError):
                    pass
            user = j_info.get("user") or t_info.get("user")
            if user:
                print(f"export JUMP_{key}_USER={shlex.quote(str(user))}")
            password = j_info.get("password") or t_info.get("password")
            if password:
                print(f"export JUMP_{key}_PASSWORD={shlex.quote(str(password))}")
        if t_info:
            cn = t_info.get("_cluster_name", "?")
            print(f"export TARGET_{key}_CLUSTER_NAME={shlex.quote(str(cn))}")
            if "host" in t_info:
                print(f"export TARGET_{key}_HOST={shlex.quote(str(t_info['host']))}")
            if t_info.get("port"):
                try:
                    print(f"export TARGET_{key}_PORT={int(t_info['port'])}")
                except (ValueError, TypeError):
                    print(f"export TARGET_{key}_PORT=22")
            else:
                print(f"export TARGET_{key}_PORT=22")
            user = t_info.get("user") or j_info.get("user")
            if user:
                print(f"export TARGET_{key}_USER={shlex.quote(str(user))}")
            password = t_info.get("password") or j_info.get("password")
            if password:
                print(f"export TARGET_{key}_PASSWORD={shlex.quote(str(password))}")
        elif j_info:
            cn = j_info.get("_cluster_name", "?")
            print(f"export TARGET_{key}_CLUSTER_NAME={shlex.quote(str(cn))}")
            print(f"export TARGET_{key}_PORT=22")
            if j_info.get("user"):
                print(f"export TARGET_{key}_USER={shlex.quote(str(j_info['user']))}")
            if j_info.get("password"):
                print(f"export TARGET_{key}_PASSWORD={shlex.quote(str(j_info['password']))}")


def cmd_creds(args: argparse.Namespace) -> int:
    set_feishu = getattr(args, 'set_feishu', None)
    set_mode = getattr(args, 'set_mode', None)
    lookup_open_id = getattr(args, 'lookup_open_id', None)
    test_feishu = getattr(args, 'test_feishu', False)
    set_default = getattr(args, 'set_default', None)
    set_jump = getattr(args, 'set_jump', None)
    set_target = getattr(args, 'set_target', None)

    if set_feishu:
        if len(set_feishu) < 2:
            print("ERROR: --set-feishu 需要 app_id app_secret [user_open_id]", file=sys.stderr)
            return 1
        open_id = set_feishu[2] if len(set_feishu) > 2 else ""
        set_feishu_entry(set_feishu[0], set_feishu[1], open_id)
        return 0
    if set_mode:
        try:
            set_connection_mode(set_mode)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        return 0
    if lookup_open_id:
        creds = load_creds() if os.path.exists(CREDS_FILE) else {}
        feishu = creds.get("feishu", {})
        if not feishu.get("app_id") or not feishu.get("app_secret"):
            print("ERROR: 请先 --set-feishu 或至少保存 app_id/app_secret", file=sys.stderr)
            return 1
        try:
            open_id = lookup_open_id_by_email(feishu["app_id"], feishu["app_secret"], lookup_open_id)
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        feishu["user_open_id"] = open_id
        creds["feishu"] = feishu
        save_creds(creds)
        print(f"user_open_id={open_id} 已保存", file=sys.stderr)
        return 0
    if test_feishu:
        return cmd_test_feishu()
    if set_default:
        kv = set_default[0]
        if "=" not in kv:
            print("ERROR: --set-default 需要 key=value 格式", file=sys.stderr)
            return 1
        key, value = kv.split("=", 1)
        creds = load_creds() if os.path.exists(CREDS_FILE) else {}
        creds.setdefault("defaults", {})[key] = value
        save_creds(creds)
        print(f"defaults.{key} = {value} 已保存到 {CREDS_FILE}", file=sys.stderr)
        return 0
    if set_jump:
        if len(set_jump) < 5:
            print("ERROR: --set-jump 需要至少 5 个参数", file=sys.stderr)
            return 1
        set_jump_entry(set_jump[0], set_jump[1], set_jump[2],
                       set_jump[3], set_jump[4],
                       int(set_jump[5]) if len(set_jump) > 5 else None)
        return 0
    if set_target:
        if len(set_target) < 5:
            print("ERROR: --set-target 需要至少 5 个参数", file=sys.stderr)
            return 1
        set_target_entry(set_target[0], set_target[1], set_target[2],
                         set_target[3], set_target[4],
                         int(set_target[5]) if len(set_target) > 5 else None)
        return 0
    if not os.path.exists(CREDS_FILE):
        if args.diagnose:
            print(f"MISSING: {CREDS_FILE} 不存在（首次使用，需初始化）", file=sys.stderr)
            return 2
        print(f"# ERROR: {CREDS_FILE} 不存在，请先初始化", file=sys.stderr)
        return 1
    try:
        creds = load_creds()
    except json.JSONDecodeError as e:
        if args.diagnose:
            print(f"BAD-JSON: {CREDS_FILE} 解析失败: {e}", file=sys.stderr)
            return 3
        print(f"# ERROR: {CREDS_FILE} 不是合法 JSON: {e}", file=sys.stderr)
        return 1
    if args.diagnose:
        return diagnose_creds(creds)
    emit_exports(creds)
    return 0


# ── 飞书 HTTP（原 precheck.sh curl + feishu_send_message.py）────────────────

def _ssl_context():
    """VPN / 公司代理自签证书时设 DCU_INSECURE_TLS=1 跳过校验。"""
    if os.environ.get("DCU_INSECURE_TLS") == "1":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def _http_request(method: str, url: str, headers: dict = None, body: dict = None, timeout: int = 30) -> dict:
    headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    ctx = _ssl_context()

    def _open(context=None):
        kwargs = {"timeout": timeout}
        if context is not None:
            kwargs["context"] = context
        try:
            with urllib.request.urlopen(req, **kwargs) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                raise RuntimeError(f"HTTP {e.code}: {raw[:200]}") from e

    try:
        return _open(ctx)
    except urllib.error.URLError as e:
        # 未预设 insecure 时，遇自签证书再自动降级一次
        if ctx is None and isinstance(e.reason, ssl.SSLCertVerificationError):
            print("WARN: SSL 证书校验失败，自动 DCU_INSECURE_TLS 重试（VPN/代理常见）", file=sys.stderr)
            insecure = ssl.create_default_context()
            insecure.check_hostname = False
            insecure.verify_mode = ssl.CERT_NONE
            return _open(insecure)
        raise


def get_feishu_token(app_id: str, app_secret: str) -> str:
    result = _http_request(
        "POST",
        f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
        body={"app_id": app_id, "app_secret": app_secret},
    )
    if result.get("code") != 0:
        err = format_feishu_api_error("token", result)
        if result.get("code") in FEISHU_PERM_ERROR_CODES:
            feishu_perm_hint("token", result.get("code"), result.get("msg", ""))
        else:
            print("FEISHU-HINT: 请检查 App ID / App Secret 是否正确（开放平台 → 凭证与基础信息）", file=sys.stderr)
        raise RuntimeError(f"token 接口失败 {err}")
    return result["tenant_access_token"]


def mask(s: str) -> str:
    return f"{s[:10]}***" if s else ""


def write_session_env(token: str) -> None:
    with open(SESSION_ENV, "w", encoding="utf-8") as f:
        f.write("# Auto-generated by dcu_cli.py\n")
        f.write(f"# Created at {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n")
        import io as _io
        buf = _io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = buf
        try:
            emit_exports(load_creds())
        finally:
            sys.stdout = old_stdout
        f.write(buf.getvalue())
    with open(SESSION_ENV, "a", encoding="utf-8") as f:
        f.write(f"export FEISHU_TOKEN={shlex.quote(token)}\n")
        f.write(f"export SPREADSHEET_TOKEN={shlex.quote(SPREADSHEET_TOKEN)}\n")
        f.write(f"export SKILL_DIR={shlex.quote(SCRIPT_DIR)}\n")
    os.chmod(SESSION_ENV, 0o600)


def load_session_env() -> dict:
    if not os.path.exists(SESSION_ENV):
        raise FileNotFoundError(f"{SESSION_ENV} 不存在，请先运行 precheck")
    env = {}
    with open(SESSION_ENV, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("export "):
                kv = line[7:].split("=", 1)
                if len(kv) == 2:
                    env[kv[0]] = shlex.split(kv[1])[0]
    return env


def ensure_session() -> int:
    """session 不存在时自动 precheck 刷新飞书 token。"""
    if os.path.exists(SESSION_ENV):
        return 0
    print(f"session 不存在，自动运行 precheck 刷新 token...", file=sys.stderr)
    return cmd_precheck(argparse.Namespace(sheet_id=None))


def apply_exports_to_os(env_lines: str) -> None:
    for line in env_lines.splitlines():
        line = line.strip()
        if line.startswith("export "):
            kv = line[7:].split("=", 1)
            if len(kv) == 2:
                os.environ[kv[0]] = shlex.split(kv[1])[0]


# ── 节点表解析（原 precheck.sh 内嵌 Python）──────────────────────────────────

def fetch_sheet_values(token: str, sheet_id: str, *, _allow_retry: bool = True) -> dict:
    url = (
        f"{FEISHU_BASE}/sheets/v2/spreadsheets/{SPREADSHEET_TOKEN}"
        f"/values/{sheet_id}?valueRenderOption=ToString"
    )
    result = _http_request("GET", url, headers={"Authorization": f"Bearer {token}"})
    if result.get("code", -1) != 0:
        code = result.get("code")
        if _allow_retry and is_token_error(code) and refresh_feishu_token() == 0:
            session = load_session_env()
            new_token = session.get("FEISHU_TOKEN")
            if new_token and new_token != token:
                return fetch_sheet_values(new_token, sheet_id, _allow_retry=False)
        feishu_perm_hint("sheets", code, result.get("msg", ""))
        raise RuntimeError(f"拉子表失败 {format_feishu_api_error('sheets', result)}")
    return result


def load_groups_from_host_map(host_map: dict) -> Dict[str, list]:
    groups: Dict[str, list] = defaultdict(list)
    for host, ip in host_map.items():
        m = re.match(r"^([a-zA-Z]+)", host)
        prefix = m.group(1).lower() if m else host.lower()
        if ip and ip not in groups[prefix]:
            groups[prefix].append(ip)
    return dict(groups)


def parse_sheet_nodes(sheet_id: str, resp: dict) -> int:
    values = resp.get("data", {}).get("valueRange", {}).get("values", [])
    if not values:
        values = resp.get("data", {}).get("values", [])
    if len(values) < 2:
        print(f"ERROR: 子表只有 {len(values)} 行，无数据", file=sys.stderr)
        return 4

    header, rows = values[0], values[1:]

    def col_idx(name, default=-1):
        for i, c in enumerate(header):
            if c and name in str(c):
                return i
        return default

    idx_host, idx_ip, idx_cards = col_idx("主机名称"), col_idx("ip地址"), col_idx("加速卡数量")
    if idx_host < 0 or idx_ip < 0:
        print(f"ERROR: 找不到必要列。表头: {header}", file=sys.stderr)
        return 4

    groups: Dict[str, list] = defaultdict(list)
    host_map = {}
    total = 0
    for row in rows:
        if not any(row):
            continue
        host = str(row[idx_host]).strip() if idx_host < len(row) else ""
        ip = str(row[idx_ip]).strip() if idx_ip < len(row) else ""
        cards_raw = row[idx_cards] if 0 <= idx_cards < len(row) else None
        cards = 0
        if cards_raw is not None:
            m = re.search(r"\d+", str(cards_raw))
            if m:
                cards = int(m.group(0))
        if cards <= 0 or not any(host.startswith(p) for p in ALLOWED_PREFIX) or not ip:
            continue
        host_map[host] = ip
        m = re.match(r"^([a-zA-Z]+)", host)
        prefix = m.group(1).lower() if m else host.lower()
        groups[prefix].append(ip)
        total += 1

    with open(HOST_MAP_FILE, "w", encoding="utf-8") as f:
        json.dump(host_map, f, ensure_ascii=False, indent=2)

    creds = load_creds() if os.path.exists(CREDS_FILE) else {}
    cluster_name = (creds.get("defaults") or {}).get("cluster_name", "")
    with open(HOST_MAP_META_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "sheet_id": sheet_id,
            "cluster_name": cluster_name,
            "node_count": total,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }, f, ensure_ascii=False, indent=2)

    print(f"OK: {len(rows)} 行原始 → 过滤后 {total} 个节点 → {len(groups)} 个分组", file=sys.stderr)
    for prefix, ips in sorted(groups.items()):
        preview = ", ".join(ips[:3]) + ("..." if len(ips) > 3 else "")
        print(f"#   [{prefix}]  {len(ips)} 节点: {preview}", file=sys.stderr)
    for prefix, ips in sorted(groups.items()):
        print(f"{prefix}\t{','.join(ips)}\t{len(ips)}")
    if groups:
        best = max(groups.items(), key=lambda x: len(x[1]))
        print(f"suggest_group={best[0]}", file=sys.stderr)
    return 0


def cmd_precheck(args: argparse.Namespace) -> int:
    sheet_id = args.sheet_id
    if sheet_id:
        rc = ensure_session()
        if rc != 0:
            return rc
        session = load_session_env()
        token = session.get("FEISHU_TOKEN")
        if not token:
            print("ERROR: FEISHU_TOKEN 未设", file=sys.stderr)
            return 1
        try:
            resp = fetch_sheet_values(token, sheet_id)
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 3
        with open(SHEET_VALUES_FILE, "w", encoding="utf-8") as f:
            json.dump(resp, f, ensure_ascii=False)
        return parse_sheet_nodes(sheet_id, resp)

    # preflight：列 sheet 只需飞书凭据（集群 SSH 凭据在选完 sheet 后再收集）
    if not os.path.exists(CREDS_FILE):
        print(f"PRECHECK-FAIL: {CREDS_FILE} 不存在", file=sys.stderr)
        return 1
    try:
        creds = load_creds()
    except json.JSONDecodeError as e:
        print(f"PRECHECK-FAIL: {CREDS_FILE} JSON 损坏: {e}", file=sys.stderr)
        return 1
    feishu_missing = diagnose_feishu(creds)
    if feishu_missing:
        print("PRECHECK-FAIL: 飞书凭据不全", file=sys.stderr)
        for m in feishu_missing:
            print(f"  - {m}", file=sys.stderr)
        return 1

    feishu = creds.get("feishu", {})
    print(f"creds OK  app_id={mask(feishu.get('app_id', ''))}  open_id={mask(feishu.get('user_open_id', ''))}", file=sys.stderr)

    if not shutil.which("expect"):
        print("WARN: expect 未装（run 时需要，可先列 sheet）", file=sys.stderr)
    else:
        print("expect: OK", file=sys.stderr)

    try:
        token = get_feishu_token(feishu["app_id"], feishu["app_secret"])
    except RuntimeError as e:
        print(f"PRECHECK-FAIL: 飞书认证失败 {e}", file=sys.stderr)
        return 3  # get_feishu_token 内已打印 FEISHU-PERM-HINT / FEISHU-HINT
    print(f"feishu_auth: OK  token={mask(token)}", file=sys.stderr)

    result = _http_request(
        "GET",
        f"{FEISHU_BASE}/sheets/v3/spreadsheets/{SPREADSHEET_TOKEN}/sheets/query",
        headers={"Authorization": f"Bearer {token}"},
    )
    if result.get("code", -1) != 0:
        code = result.get("code")
        if is_token_error(code) and refresh_feishu_token() == 0:
            session = load_session_env()
            new_token = session.get("FEISHU_TOKEN")
            if new_token and new_token != token:
                result = _http_request(
                    "GET",
                    f"{FEISHU_BASE}/sheets/v3/spreadsheets/{SPREADSHEET_TOKEN}/sheets/query",
                    headers={"Authorization": f"Bearer {new_token}"},
                )
                token = new_token
        if result.get("code", -1) != 0:
            print(f"PRECHECK-FAIL: 列 sheet 失败 {format_feishu_api_error('sheets', result)}", file=sys.stderr)
            feishu_perm_hint("sheets", result.get("code"), result.get("msg", ""))
            return 4

    write_session_env(token)
    sheets = result.get("data", {}).get("sheets", [])
    visible = [s for s in sheets if not s.get("hidden")]
    default_cluster = (creds.get("defaults") or {}).get("cluster_name", "")
    print(f"sheets OK: {len(visible)} 个集群" + (f", 默认: {default_cluster}" if default_cluster else ""), file=sys.stderr)
    for s in visible:
        title, sid = s.get("title", "?"), s.get("sheet_id", "?")
        tag = " [default]" if title == default_cluster else ""
        print(f"#   [{sid}] {title}{tag}", file=sys.stderr)
        print(f"{sid}\t{title}")
    print(f"count_sheets={len(visible)}", file=sys.stderr)
    print(f"PRECHECK-OK: session env written to {SESSION_ENV}", file=sys.stderr)
    return 0


# ── 结果格式化（原 format_dcu_results.py）────────────────────────────────────

def parse_block(block: str) -> Optional[dict]:
    lines = [l.rstrip() for l in block.strip().split("\n") if l.strip()]
    if not lines:
        return None
    m = re.match(r"^(\S+)\s+(.+)$", lines[0].strip())
    if not m:
        return None
    ip, rest = m.group(1), m.group(2).strip()
    node = {"ip": ip, "total_cards": 0, "idle_cards": 0, "busy_cards": 0,
            "is_idle": False, "error": None, "rest": rest, "cards": []}

    if re.search(r"DCU Status \(\d+ cards?\):", rest) or "DCU Resource Usage:" in rest:
        cards = []
        for line in lines[1:]:
            cm = re.match(r"^\s*HCU\[(\d+)\]\s*\|\s*(.+?)\s*$", line)
            if not cm:
                continue
            card_id, status_text = int(cm.group(1)), cm.group(2).strip()
            is_idle = status_text.lower() == "idle"
            mem, comp = 0, 0.0
            if not is_idle:
                mem_m = re.search(r"Memory:\s*(\d+)\s*%", status_text)
                if mem_m:
                    mem = int(mem_m.group(1))
                comp_m = re.search(r"Compute:\s*([\d.]+)\s*%", status_text)
                if comp_m:
                    comp = float(comp_m.group(1))
            cards.append({"id": card_id, "idle": is_idle, "memory": mem, "compute": comp})
        if not cards:
            node["error"] = "No cards parsed from DCU Status output"
            return node
        node["cards"] = cards
        node["total_cards"] = len(cards)
        node["idle_cards"] = sum(1 for c in cards if c["idle"])
        node["busy_cards"] = sum(1 for c in cards if not c["idle"])
        node["is_idle"] = node["busy_cards"] == 0
        return node

    if rest == "[All resources idle]":
        node["is_idle"] = True
        node["total_unknown"] = True
        return node

    if rest.startswith("["):
        em = re.match(r"^\[([^\]]+)\]\s*(.*)$", rest)
        if em:
            tag, detail = em.group(1).strip(), em.group(2).strip()
            if tag == "All resources idle":
                node["is_idle"] = True
                node["total_unknown"] = True
                return node
            if tag == "Unavailable":
                node["unavailable"] = True
                node["error"] = f"{tag} {detail}".strip() if detail else tag
                return node
            node["error"] = f"{tag} {detail}".strip() if detail else tag
            return node

    node["error"] = f"Unrecognized: {rest[:50]}"
    return node


def sanitize_check_output(text: str) -> str:
    """Strip SSH login noise (TOTP/password prompts) from expect capture buffer."""
    if not text:
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    markers = (
        r"开始检查 \d+ 个节点",
        r"^\d+\.\d+\.\d+\.\d+\s+\|",
        r"^\d+\.\d+\.\d+\.\d+\s+\[",
        r"^Summary:",
    )
    for pat in markers:
        m = re.search(pat, text, re.MULTILINE)
        if m:
            return text[m.start():]
    return text


def parse_check_dcu_output(text: str) -> List[dict]:
    if not text.strip():
        return []
    text = sanitize_check_output(text)
    nodes, seen = [], set()
    for block in re.split(r"\n\s*\n+", text.strip()):
        n = parse_block(block)
        if n and n["ip"] not in seen:
            seen.add(n["ip"])
            nodes.append(n)
    return nodes


def sort_nodes(nodes: List[dict]) -> List[dict]:
    def sort_key(n):
        if n.get("unavailable"):
            return (5, 0)
        if n["error"]:
            return (4, 0)
        if n["is_idle"]:
            return (1, 0) if n.get("total_unknown") else (0, -n["total_cards"])
        if n["idle_cards"] > 0:
            return (2, -n["idle_cards"])
        return (3, 0)
    return sorted(nodes, key=sort_key)


def render_csv(
    nodes: List[dict],
    skipped: int = 0,
    ip_to_host: Optional[Dict[str, str]] = None,
) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["节点名称", "IP", "显卡号", "显存", "计算", "空闲"])
    for n in sort_nodes(nodes):
        ip = n["ip"]
        name = node_display_name(ip, ip_to_host)
        if n.get("unavailable"):
            writer.writerow([name, ip, "-", "-", "-", "不可用"])
        elif n.get("total_unknown"):
            writer.writerow([name, ip, "-", "-", "-", "是"])
        elif not n.get("cards"):
            writer.writerow([name, ip, "-", "-", "-", "-"])
        else:
            for c in sorted(n["cards"], key=lambda x: x["id"]):
                writer.writerow([name, ip, f"HCU[{c['id']}]", f"{c['memory']}%", f"{c['compute']}%",
                                 "是" if c["idle"] else "否"])
    out = buf.getvalue().rstrip("\n")
    if skipped:
        out += f"\n# skipped {skipped} unreachable node(s)"
    return out


def format_check_output(
    text: str,
    skip_errors: bool = True,
    ip_to_host: Optional[Dict[str, str]] = None,
) -> tuple:
    nodes = parse_check_dcu_output(text)
    if not nodes:
        return "", 1
    skipped = 0
    if skip_errors:
        before = len(nodes)
        nodes = [n for n in nodes if n["error"] is None or n.get("unavailable")]
        skipped = before - len(nodes)
    if not nodes:
        if skipped:
            return f"# skipped {skipped} unreachable node(s)", 0
        return "", 1
    return render_csv(nodes, skipped=skipped, ip_to_host=ip_to_host), 0


# ── 节点解析 /  onboarding 状态 ───────────────────────────────────────────────

def load_host_map_meta() -> dict:
    if not os.path.exists(HOST_MAP_META_FILE):
        return {}
    try:
        with open(HOST_MAP_META_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def load_host_map(sheet_id: Optional[str] = None) -> dict:
    """host 名称 → IP，可选校验 sheet_id 与缓存一致。"""
    if not os.path.exists(HOST_MAP_FILE):
        return {}
    if sheet_id:
        meta = load_host_map_meta()
        if meta.get("sheet_id") != sheet_id:
            return {}
    try:
        with open(HOST_MAP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def load_ip_to_host_map(sheet_id: Optional[str] = None) -> Dict[str, str]:
    """IP → host 名称（飞书节点表「主机名称」），用于报告第一列。"""
    ip_to_host: Dict[str, str] = {}
    for host, ip in load_host_map(sheet_id).items():
        if ip and ip not in ip_to_host:
            ip_to_host[ip] = host
    return ip_to_host


def node_display_name(ip: str, ip_to_host: Optional[Dict[str, str]] = None) -> str:
    if ip_to_host and ip in ip_to_host:
        return ip_to_host[ip]
    return "-"


def cluster_name_for_sheet(creds: dict, sheet_id: str) -> str:
    defaults = creds.get("defaults") or {}
    if defaults.get("last_sheet_id") == sheet_id and defaults.get("last_cluster_name"):
        return defaults["last_cluster_name"]
    for section in ("jumps", "targets"):
        for name, info in (creds.get(section) or {}).items():
            if info.get("sheet_id") == sheet_id:
                return name
    return defaults.get("cluster_name", sheet_id)


def resolve_sheet_id(creds: dict, explicit: Optional[str] = None) -> Optional[str]:
    """解析当前应使用的 sheet_id：显式参数 > last_sheet_id > 默认集群 > 唯一集群。"""
    if explicit:
        return explicit
    defaults = creds.get("defaults") or {}
    if defaults.get("last_sheet_id"):
        return defaults["last_sheet_id"]
    cn = defaults.get("cluster_name")
    if cn:
        for section in ("jumps", "targets"):
            info = (creds.get(section) or {}).get(cn)
            if info and info.get("sheet_id"):
                return info["sheet_id"]
    sheet_ids: Dict[str, list] = {}
    for section in ("jumps", "targets"):
        for name, info in (creds.get(section) or {}).items():
            sid = info.get("sheet_id")
            if sid:
                sheet_ids.setdefault(sid, []).append(name)
    if len(sheet_ids) == 1:
        return next(iter(sheet_ids))
    return None


def cmd_status() -> int:
    if not os.path.exists(CREDS_FILE):
        print("onboarded=false")
        print("feishu=missing")
        print("cluster=missing")
        print("next_step=feishu_config")
        return 0
    try:
        creds = load_creds()
    except json.JSONDecodeError:
        print("onboarded=false")
        print("feishu=bad_json")
        print("cluster=bad_json")
        print("next_step=feishu_config")
        return 0
    feishu_missing = diagnose_feishu(creds)
    cluster_missing = diagnose_cluster_creds(creds)
    print(f"onboarded={'true' if not feishu_missing and not cluster_missing else 'false'}")
    print(f"feishu={'ok' if not feishu_missing else 'missing'}")
    print(f"cluster={'ok' if not cluster_missing else 'missing'}")
    if feishu_missing:
        print("next_step=feishu_config")
    elif cluster_missing:
        print("next_step=cluster_config")
    else:
        print("next_step=query_nodes")
    defaults = creds.get("defaults") or {}
    if defaults.get("connection_mode"):
        print(f"connection_mode={defaults['connection_mode']}")
    if defaults.get("last_sheet_id"):
        print(f"last_sheet_id={defaults['last_sheet_id']}")
    if defaults.get("last_cluster_name"):
        print(f"last_cluster_name={defaults['last_cluster_name']}")
    return 0


def cmd_test_feishu() -> int:
    if not os.path.exists(CREDS_FILE):
        print("ERROR: 凭据文件不存在", file=sys.stderr)
        return 1
    creds = load_creds()
    missing = diagnose_feishu(creds)
    if missing:
        print(f"ERROR: 飞书凭据不全: {', '.join(missing)}", file=sys.stderr)
        return 1
    feishu = creds["feishu"]
    os.environ["FEISHU_APP_ID"] = feishu["app_id"]
    os.environ["FEISHU_APP_SECRET"] = feishu["app_secret"]
    os.environ["FEISHU_USER_OPEN_ID"] = feishu["user_open_id"]
    msg = "✅ DCU 节点检测 skill 飞书通知已配置成功。后续查询结果将自动推送到此对话。"
    code = send_feishu_message(msg)
    if code == 0:
        print("TEST-FEISHU-OK", file=sys.stderr)
    return code


def cmd_nodes_group(args: argparse.Namespace) -> int:
    """按分组（nmz/kme/…）输出 IP 列表；无 prefix 时用 defaults.machine_type 或最大组。"""
    rc = ensure_session()
    if rc != 0:
        return rc

    creds = load_creds() if os.path.exists(CREDS_FILE) else {}
    sheet_id = resolve_sheet_id(creds, args.sheet_id)
    if not sheet_id:
        print("NEED_CLUSTER: 无 sheet_id，请先配置集群凭据（--set-jump / --set-target）", file=sys.stderr)
        return 1

    host_map = load_host_map(sheet_id)
    if not host_map:
        rc = cmd_precheck(argparse.Namespace(sheet_id=sheet_id))
        if rc != 0:
            return rc
        host_map = load_host_map(sheet_id)

    groups = load_groups_from_host_map(host_map)
    if not groups:
        print("ERROR: 节点表为空，请先 precheck <SHEET_ID>", file=sys.stderr)
        return 1

    prefix = (args.prefix or "").strip().lower()
    defaults = creds.get("defaults") or {}
    if not prefix:
        prefix = (defaults.get("machine_type") or "").strip().lower()
    if not prefix:
        prefix = max(groups.items(), key=lambda x: len(x[1]))[0]

    if prefix not in groups:
        print(f"ERROR: 未知分组 {prefix!r}，可用: {','.join(sorted(groups))}", file=sys.stderr)
        return 1

    ips = groups[prefix]
    cluster_name = cluster_name_for_sheet(creds, sheet_id)
    print(f"sheet_id={sheet_id}")
    print(f"cluster_name={cluster_name}")
    print(f"group={prefix}")
    print(f"ip_list={','.join(ips)}")
    print(f"node_count={len(ips)}", file=sys.stderr)
    return 0


def cmd_nodes_resolve(args: argparse.Namespace) -> int:
    rc = ensure_session()
    if rc != 0:
        return rc

    sheet_id = args.sheet_id
    creds = load_creds() if os.path.exists(CREDS_FILE) else {}

    sheet_id = resolve_sheet_id(creds, args.sheet_id)
    if not sheet_id:
        print("NEED_CLUSTER: 无 sheet_id，请先配置集群凭据（--set-jump / --set-target）", file=sys.stderr)
        return 1

    host_map = load_host_map(sheet_id)
    if not host_map:
        rc = cmd_precheck(argparse.Namespace(sheet_id=sheet_id))
        if rc != 0:
            return rc
        host_map = load_host_map(sheet_id)

    resolved, unknown, ambiguous = [], [], []
    for name in args.nodes:
        q = name.strip()
        if not q:
            continue
        ql = q.lower()
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", q):
            resolved.append({"query": q, "host": q, "ip": q})
            continue
        exact = [(h, ip) for h, ip in host_map.items() if h.lower() == ql]
        prefix = [(h, ip) for h, ip in host_map.items() if h.lower().startswith(ql)]
        if len(exact) == 1:
            h, ip = exact[0]
            resolved.append({"query": q, "host": h, "ip": ip})
        elif len(prefix) == 1:
            h, ip = prefix[0]
            resolved.append({"query": q, "host": h, "ip": ip})
        elif len(prefix) > 1:
            ambiguous.append({"query": q, "candidates": [h for h, _ in prefix[:5]]})
        else:
            unknown.append(q)

    cluster_name = cluster_name_for_sheet(creds, sheet_id)
    ips = [r["ip"] for r in resolved]

    if unknown or ambiguous:
        print("RESOLVE-PARTIAL", file=sys.stderr)
        if ambiguous:
            for a in ambiguous:
                print(f"ambiguous={a['query']}: {','.join(a['candidates'])}", file=sys.stderr)
            print("NEED_REFINE: 节点名匹配多个候选，请提供更精确的节点名", file=sys.stderr)
        if unknown:
            print(f"unknown_nodes={','.join(unknown)}", file=sys.stderr)
            print("NEED_CLUSTER: 节点不在当前集群节点表中，请重新确认集群、纠正拼写或补 IP", file=sys.stderr)

    print(f"sheet_id={sheet_id}")
    print(f"cluster_name={cluster_name}")
    print(f"ip_list={','.join(ips)}")
    for r in resolved:
        print(f"resolved\t{r['query']}\t{r['host']}\t{r['ip']}")
    if unknown:
        for u in unknown:
            print(f"unknown\t{u}")
    if unknown:
        return 2
    if ambiguous:
        return 3
    return 0 if resolved else 1


# ── 飞书发送（原 feishu_send_message.py）────────────────────────────────────

def parse_csv_rows(text: str) -> list:
    lines = [l for l in text.strip().split("\n") if l.strip() and not l.lstrip().startswith("#")]
    return [line.split(",") for line in lines] if lines else []


def is_csv_format(text: str) -> bool:
    rows = parse_csv_rows(text)
    return bool(rows) and len(rows[0]) >= 2


def build_table_card(rows: list) -> dict:
    if not rows:
        return {"config": {"wide_screen_mode": True}, "elements": [{"tag": "markdown", "content": "（无数据）"}]}
    header, data_rows = rows[0], rows[1:]
    n_cols = len(header)
    columns = [{"name": f"c{i}", "display_name": str(h)} for i, h in enumerate(header)]
    table_rows = []
    for r in data_rows:
        cells = [str(c) for c in r] + [""] * (n_cols - len(r))
        table_rows.append({f"c{i}": v for i, v in enumerate(cells)})
    return {
        "config": {"wide_screen_mode": True},
        "elements": [{"tag": "table", "page_size": TABLE_PAGE_SIZE, "columns": columns, "rows": table_rows}],
    }


def send_feishu_message(text: str) -> int:
    open_id = os.environ.get("FEISHU_USER_OPEN_ID", "").strip()
    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    if not (open_id and app_id and app_secret):
        print("ERROR: 飞书 env 变量未设", file=sys.stderr)
        return 1
    if not text.strip():
        print("ERROR: 消息为空", file=sys.stderr)
        return 2

    try:
        token = get_feishu_token(app_id, app_secret)
    except RuntimeError as e:
        print(f"ERROR: 拿 token 失败: {e}", file=sys.stderr)
        return 3

    masked = open_id[:8] + "***" if len(open_id) > 8 else open_id

    def _send(msg_type: str, content: dict) -> dict:
        url = f"{FEISHU_BASE}/im/v1/messages?receive_id_type=open_id"
        return _http_request(
            "POST", url,
            headers={"Authorization": f"Bearer {token}"},
            body={"receive_id": open_id, "msg_type": msg_type,
                  "content": json.dumps(content, ensure_ascii=False)},
        )

    if is_csv_format(text):
        rows = parse_csv_rows(text)
        card = build_table_card(rows)
        print(f"[send] [interactive-table] → {masked}  rows={len(rows)}", file=sys.stderr)
        result = _send("interactive", card)
        if result.get("code") != 0:
            print(f"WARN: interactive 失败，回退 text: {result.get('msg')}", file=sys.stderr)
            text = text[:TEXT_MAX_LEN - 50] + f"\n...(truncated, len={len(text)})" if len(text) > TEXT_MAX_LEN else text
            result = _send("text", {"text": text})
    else:
        text = text[:TEXT_MAX_LEN - 50] + f"\n...(truncated)" if len(text) > TEXT_MAX_LEN else text
        print(f"[send] → {masked}  text_len={len(text)}", file=sys.stderr)
        result = _send("text", {"text": text})

    if result.get("code") != 0:
        print(f"ERROR: 飞书发送失败 {format_feishu_api_error('im', result)}", file=sys.stderr)
        feishu_perm_hint("im", result.get("code"), result.get("msg", ""))
        return 4
    data = result.get("data", {})
    print(f"[send] ✅ message_id={data.get('message_id')}", file=sys.stderr)
    return 0


# ── run（原 run_and_report.sh）───────────────────────────────────────────────

def cmd_doctor() -> int:
    """自检：脚本齐全 + 运行时依赖（不访问 SSH/飞书业务接口）。"""
    ok = True
    config_ok = True
    run_ok = True

    print(f"platform={sys.platform}")
    print(f"state_dir={_ensure_state_root()}")

    for name in ("dcu_cli.py", "dcu_check.sh", "check_dcu.py"):
        path = os.path.join(SCRIPT_DIR, name)
        exists = os.path.exists(path)
        tag = "OK" if exists else "MISSING"
        print(f"{tag}: {name}")
        if not exists:
            ok = False
            config_ok = False
        elif name.endswith(".sh") and sys.platform != "win32" and not os.access(path, os.X_OK):
            print(f"WARN: {name} 不可执行，尝试 chmod +x", file=sys.stderr)
            try:
                os.chmod(path, 0o755)
            except OSError as e:
                print(f"ERROR: 无法 chmod {name}: {e}", file=sys.stderr)
                ok = False
                config_ok = False

    py = find_python_bin()
    print(f"{'OK' if py else 'MISSING'}: python" + (f" ({py})" if py else ""))
    if not py:
        ok = False
        config_ok = False

    for bin_name in ("ssh", "scp", "expect"):
        found = shutil.which(bin_name)
        print(f"{'OK' if found else 'MISSING'}: {bin_name}" + (f" ({found})" if found else ""))
        if not found:
            ok = False
            run_ok = False

    print(f"config_ready={'true' if config_ok else 'false'}")
    print(f"run_ready={'true' if run_ok else 'false'}")
    if not run_ok:
        platform_run_hint()

    print("--- creds / status ---")
    cmd_status()
    return 0 if ok else 1


def cmd_run(args: argparse.Namespace) -> int:
    mode = args.mode
    sheet_id, node_list, totp = args.sheet_id, args.node_list, args.totp
    if not mode:
        creds = load_creds() if os.path.exists(CREDS_FILE) else {}
        mode = (creds.get("defaults") or {}).get("connection_mode", "jump")
        print(f"run: 使用 defaults.connection_mode={mode}", file=sys.stderr)
    if mode not in ("jump", "direct"):
        print("ERROR: MODE 必须是 jump 或 direct", file=sys.stderr)
        return 1
    if mode == "jump" and not totp:
        print("ERROR: jump 模式必须提供 TOTP", file=sys.stderr)
        return 1

    if not shutil.which("expect"):
        print("ERROR: expect 未装（jump/direct 检测需要）", file=sys.stderr)
        platform_run_hint()
        return 2
    if not shutil.which("ssh") or not shutil.which("scp"):
        print("ERROR: ssh/scp 未装（OpenSSH 客户端，检测需要）", file=sys.stderr)
        platform_run_hint()
        return 2

    rc = ensure_session()
    if rc != 0:
        return rc
    session = load_session_env()

    for k, v in session.items():
        os.environ[k] = v

    buf = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = buf
    try:
        emit_exports(load_creds())
    finally:
        sys.stdout = old_stdout
    apply_exports_to_os(buf.getvalue())

    os.environ.update({"MODE": mode, "SHEET_ID": sheet_id, "NODE_LIST": node_list})
    if totp:
        os.environ["TOTP_CODE"] = totp

    dcu_check = os.path.join(SCRIPT_DIR, "dcu_check.sh")
    expect_bin = shutil.which("expect")
    check_proc = subprocess.run(
        [expect_bin, dcu_check],
        capture_output=True, text=True,
        env=os.environ,
    )
    if check_proc.stderr:
        print(check_proc.stderr, file=sys.stderr, end="")

    raw_output = check_proc.stdout
    if check_proc.returncode != 0 and not raw_output.strip():
        print(f"ERROR: SSH/检测失败，dcu_check.sh 退出码 {check_proc.returncode}", file=sys.stderr)
        return check_proc.returncode if check_proc.returncode > 0 else 1
    if check_proc.returncode != 0:
        print(f"WARN: dcu_check.sh 退出码 {check_proc.returncode}，仍尝试解析已有输出", file=sys.stderr)

    ip_to_host = load_ip_to_host_map(sheet_id)
    if not ip_to_host:
        pre_rc = cmd_precheck(argparse.Namespace(sheet_id=sheet_id))
        if pre_rc == 0:
            ip_to_host = load_ip_to_host_map(sheet_id)
    csv_text, fmt_code = format_check_output(raw_output, skip_errors=True, ip_to_host=ip_to_host)
    if fmt_code != 0 and not csv_text:
        print("⚠️ 没解析到任何节点", file=sys.stderr)
        return check_proc.returncode if check_proc.returncode != 0 else 1

    print(csv_text, file=sys.stderr)
    print(csv_text)

    creds = load_creds()
    cluster_name = cluster_name_for_sheet(creds, sheet_id)
    record_last_cluster(sheet_id, cluster_name)

    return send_feishu_message(csv_text)


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="dcu-nodes-able-show 统一 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_precheck = sub.add_parser("precheck", help="预检 / 列 sheet / 列节点")
    p_precheck.add_argument("sheet_id", nargs="?", default=None)

    p_creds = sub.add_parser("creds", help="读写凭据")
    p_creds.add_argument("--diagnose", action="store_true")
    p_creds.add_argument("--set-feishu", nargs="+", metavar="VAL", help="app_id app_secret [user_open_id]")
    p_creds.add_argument("--set-mode", choices=["jump", "direct"])
    p_creds.add_argument("--lookup-open-id", metavar="EMAIL")
    p_creds.add_argument("--test-feishu", action="store_true")
    p_creds.add_argument("--set-default", nargs=1, metavar="key=value")
    p_creds.add_argument("--set-jump", nargs="+")
    p_creds.add_argument("--set-target", nargs="+")

    sub.add_parser("status", help="onboarding 状态（feishu/集群是否已配置）")
    sub.add_parser("doctor", help="自检脚本与依赖是否齐全")

    p_nodes = sub.add_parser("nodes", help="节点名解析 / 分组")
    p_nodes_sub = p_nodes.add_subparsers(dest="nodes_cmd", required=True)
    p_resolve = p_nodes_sub.add_parser("resolve", help="解析节点名 → IP，并检测是否属于当前集群")
    p_resolve.add_argument("nodes", nargs="+", help="节点名或 IP，如 nmz03 kme07")
    p_resolve.add_argument("--sheet-id", default=None)
    p_group = p_nodes_sub.add_parser("group", help="按分组输出 IP 列表（留空 prefix 用 machine_type 或最大组）")
    p_group.add_argument("prefix", nargs="?", default=None, help="分组前缀，如 nmz、kme")
    p_group.add_argument("--sheet-id", default=None)

    p_run = sub.add_parser("run", help="检测 + 报告 + 飞书")
    p_run.add_argument(
        "mode", nargs="?", choices=["jump", "direct"], default=None,
        help="省略时读 defaults.connection_mode（默认 jump）",
    )
    p_run.add_argument("sheet_id")
    p_run.add_argument("node_list")
    p_run.add_argument("totp", nargs="?", default=None)

    args = parser.parse_args()
    if args.command == "precheck":
        return cmd_precheck(args)
    if args.command == "creds":
        return cmd_creds(args)
    if args.command == "status":
        return cmd_status()
    if args.command == "doctor":
        return cmd_doctor()
    if args.command == "nodes":
        if args.nodes_cmd == "resolve":
            return cmd_nodes_resolve(args)
        if args.nodes_cmd == "group":
            return cmd_nodes_group(args)
    if args.command == "run":
        return cmd_run(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
