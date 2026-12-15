#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读飞书得分表 + 远端/本地取 server log（供 sum_common_errors 汇总落盘）。

职责：飞书读表/筛行、节点路由集群、SSH 拉共享盘 log（或读本地路径）；
      以及 --local-logs 目录模式（不读表、不连集群）。
不负责：classify / 指纹聚合 / 写报告 / 云盘导入（见 sum_common_errors）。

集群 key：net_10_16（nmz*/bw*/kme*）、net_811（^[mg]\\d{2}r\\d{1,2}n\\d{2}$）。
流程：--discover → 用户 --login-host → 直连优先再 jump → 返回 log 文本。
本地：--local-logs DIR → 递归读 *.log。
"""
from __future__ import print_function

import argparse
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

ssl._create_default_https_context = ssl._create_unverified_context

CREDS_FILE = os.path.expanduser("~/.dcu_nodes_creds")
CLUSTER_NET_10_16 = "net_10_16"
CLUSTER_NET_811 = "net_811"
DEFAULT_LOG_TAIL_BYTES = 5_000_000
_NODE_811_RE = re.compile(r"^[mg]\d{2}r\d{1,2}n\d{2}$", re.IGNORECASE)

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_EXPECT_SCRIPT = os.path.join(_SCRIPT_DIR, "remote_log_ssh.expect")


def resolve_cluster(node):
    # type: (str) -> Optional[str]
    """表「节点」列 → 集群 key；无法判定返回 None。"""
    n = (node or "").strip().lower()
    if not n:
        return None
    if _NODE_811_RE.match(n):
        return CLUSTER_NET_811
    if n.startswith("nmz") or n.startswith("bw") or n.startswith("kme"):
        return CLUSTER_NET_10_16
    return None


def load_creds(path=None):
    # type: (Optional[str]) -> dict
    creds_path = os.path.expanduser(path or CREDS_FILE)
    if not os.path.isfile(creds_path):
        raise RuntimeError("凭据文件不存在: {0}".format(creds_path))
    with open(creds_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise RuntimeError("凭据文件格式无效: {0}".format(creds_path))
    return data


def _entry_to_endpoint(entry, cluster_key, source, mode):
    # type: (dict, str, str, str) -> Dict[str, Any]
    host = str((entry or {}).get("host") or "").strip()
    user = str((entry or {}).get("user") or "").strip()
    password = str((entry or {}).get("password") or "")
    if not host:
        raise RuntimeError("{0}[{1}].host 为空".format(source, cluster_key))
    if not user:
        raise RuntimeError("{0}[{1}].user 为空".format(source, cluster_key))
    port = (entry or {}).get("port")
    try:
        port_i = int(port) if port not in (None, "") else 22
    except (TypeError, ValueError):
        port_i = 22
    return {
        "cluster_key": cluster_key,
        "source": source,
        "host": host,
        "user": user,
        "password": password,
        "port": port_i,
        "mode": mode,
        "sheet_id": str((entry or {}).get("sheet_id") or "").strip(),
    }


def parse_login_hosts(raw_list):
    # type: (Optional[Sequence[str]]) -> Dict[str, str]
    """解析 --login-host 列表：CLUSTER=IP 或 CLUSTER:IP。"""
    out = {}  # type: Dict[str, str]
    if not raw_list:
        return out
    for chunk in raw_list:
        for part in re.split(r"[,，;；]", str(chunk or "")):
            item = part.strip()
            if not item:
                continue
            if "=" in item:
                key, host = item.split("=", 1)
            elif ":" in item and not re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", item):
                # net_10_16:10.16.1.1 ；避免把 IP:port 误拆
                key, host = item.split(":", 1)
            else:
                raise ValueError(
                    "login-host 格式无效: {0!r}（期望 CLUSTER=IP，如 net_10_16=10.16.1.8）".format(
                        item
                    )
                )
            key = key.strip()
            host = host.strip()
            if not key or not host:
                raise ValueError(
                    "login-host 格式无效: {0!r}（期望 CLUSTER=IP）".format(item)
                )
            out[key] = host
    return out


def _credential_template(creds, cluster_key):
    # type: (dict, str) -> tuple
    """取 user/password/port 模板：(entry_dict, source_name)。"""
    key = (cluster_key or "").strip()
    jumps = (creds.get("jumps") or {}) if isinstance(creds.get("jumps"), dict) else {}
    targets = (
        (creds.get("targets") or {}) if isinstance(creds.get("targets"), dict) else {}
    )
    if isinstance(targets.get(key), dict) and (
        (targets[key].get("user") or "").strip()
        or (targets[key].get("password") or "")
    ):
        return dict(targets[key]), "targets"
    if isinstance(jumps.get(key), dict) and (
        (jumps[key].get("user") or "").strip()
        or (jumps[key].get("password") or "")
    ):
        return dict(jumps[key]), "jumps"
    # 回退：defaults.last_cluster_name（兼容尚未改名为 net_* 的旧凭据）
    last = str(
        ((creds.get("defaults") or {}).get("last_cluster_name") or "")
    ).strip()
    if last and isinstance(targets.get(last), dict):
        return dict(targets[last]), "targets"
    if last and isinstance(jumps.get(last), dict):
        return dict(jumps[last]), "jumps"
    raise RuntimeError(
        "未找到集群 {0} 的登录账号：请在 ~/.dcu_nodes_creds 的 "
        "targets.{0} / jumps.{0}（或 defaults.last_cluster_name 对应条目）"
        "填写 user/password".format(key)
    )


def list_cluster_connection_candidates(creds, cluster_key, login_hosts=None):
    # type: (dict, str, Optional[Dict[str, str]]) -> List[Dict[str, Any]]
    """连接候选：用户提供的 login IP 直连优先，再 creds targets，再 jump。

    - --login-host / login_hosts[key] → direct（IP 由用户指定）
    - targets[key].host 非空 → direct
    - jumps[key] → jump（及无 login/targets 时对 jumps.host 试 direct）
    """
    key = (cluster_key or "").strip()
    if not key:
        raise RuntimeError("集群 key 为空")
    login_hosts = login_hosts or {}
    jumps = (creds.get("jumps") or {}) if isinstance(creds.get("jumps"), dict) else {}
    targets = (
        (creds.get("targets") or {}) if isinstance(creds.get("targets"), dict) else {}
    )
    t_entry = targets.get(key) if isinstance(targets.get(key), dict) else None
    j_entry = jumps.get(key) if isinstance(jumps.get(key), dict) else None
    user_host = (login_hosts.get(key) or "").strip()

    out = []  # type: List[Dict[str, Any]]
    if user_host:
        tmpl, src = _credential_template(creds, key)
        merged = dict(tmpl)
        merged["host"] = user_host
        out.append(_entry_to_endpoint(merged, key, "login_host+{0}".format(src), "direct"))

    if t_entry and str(t_entry.get("host") or "").strip():
        # 与 login_host 相同则跳过重复
        if str(t_entry.get("host") or "").strip() != user_host:
            out.append(_entry_to_endpoint(t_entry, key, "targets", "direct"))
    elif j_entry and not user_host:
        # 无用户 IP、无 targets.host：可对 jumps.host 试 direct
        try:
            out.append(_entry_to_endpoint(j_entry, key, "jumps", "direct"))
        except RuntimeError:
            pass

    if j_entry:
        try:
            out.append(_entry_to_endpoint(j_entry, key, "jumps", "jump"))
        except RuntimeError:
            pass

    if not out:
        raise RuntimeError(
            "集群 {0} 无可用连接：请用 --login-host {0}=<可登录IP>，"
            "或配置 targets.{0}.host / jumps.{0}".format(key)
        )
    return out


def resolve_cluster_endpoint(creds, cluster_key, mode=None, login_hosts=None):
    # type: (dict, str, Optional[str], Optional[Dict[str, str]]) -> Dict[str, Any]
    """取单个 endpoint；默认返回优先的 direct 候选（兼容旧调用）。"""
    cands = list_cluster_connection_candidates(
        creds, cluster_key, login_hosts=login_hosts
    )
    if mode in ("jump", "direct"):
        for ep in cands:
            if ep.get("mode") == mode:
                return ep
        raise RuntimeError(
            "集群 {0} 无 mode={1} 候选".format(cluster_key, mode)
        )
    return cands[0]


def _remote_tail_cmd(path, max_bytes):
    # type: (str, int) -> str
    """远端安全读文件尾部；文件不存在时非 0 退出并打错误到 stderr。"""
    p = shlex.quote(path)
    n = max(1, int(max_bytes))
    # 用 sh -c 保证路径引号；test -f 后 tail -c
    return (
        "if [ ! -f {0} ]; then echo \"REMOTE_LOG_MISSING:{0}\" >&2; exit 3; fi; "
        "tail -c {1} {0}"
    ).format(p, n)


class RemoteLogFetcher(object):
    """按集群复用 ControlMaster，SSH tail 共享盘 log。"""

    def __init__(
        self,
        creds=None,
        totp=None,
        creds_path=None,
        expect_script=None,
        login_hosts=None,
    ):
        # type: (Optional[dict], Optional[str], Optional[str], Optional[str], Optional[Dict[str, str]]) -> None
        self._creds = creds if creds is not None else None
        self._creds_path = creds_path
        self._totp = (totp or "").strip() or (
            os.environ.get("LOG_FETCH_TOTP")
            or os.environ.get("TOTP_CODE")
            or ""
        ).strip()
        self._expect_script = expect_script or _EXPECT_SCRIPT
        self._login_hosts = dict(login_hosts or {})
        self._ctrl_paths = {}  # type: Dict[str, str]
        self._endpoints = {}  # type: Dict[str, Dict[str, Any]]
        self._tmpdir = tempfile.mkdtemp(prefix="err_fp_ssh_")

    def close(self):
        # type: () -> None
        for cluster_key, ep in list(self._endpoints.items()):
            mode = ep.get("mode") or "direct"
            ctrl = self._ctrl_paths.get(cluster_key) or self._ctrl_paths.get(
                "{0}:{1}".format(cluster_key, mode)
            )
            if ctrl and ep.get("host") and ep.get("user"):
                self._ssh_mux_exit(ep, ctrl)
        self._ctrl_paths.clear()
        self._endpoints.clear()
        try:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _ensure_creds(self):
        # type: () -> dict
        if self._creds is None:
            self._creds = load_creds(self._creds_path)
        return self._creds

    def _endpoint(self, cluster_key):
        # type: (str) -> Dict[str, Any]
        """已成功建连的 endpoint；未建连时返回优先候选（direct）。"""
        if cluster_key in self._endpoints:
            return self._endpoints[cluster_key]
        return resolve_cluster_endpoint(
            self._ensure_creds(),
            cluster_key,
            login_hosts=self._login_hosts,
        )

    def _ctrl_path_for(self, cluster_key, mode=None):
        # type: (str, Optional[str]) -> str
        ep = self._endpoints.get(cluster_key) or {}
        use_mode = (mode or ep.get("mode") or "direct").strip()
        cache_key = "{0}:{1}".format(cluster_key, use_mode)
        if cache_key not in self._ctrl_paths:
            safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", cluster_key)
            self._ctrl_paths[cache_key] = os.path.join(
                self._tmpdir, "mux_{0}_{1}.sock".format(safe, use_mode)
            )
        # 兼容旧逻辑：按 cluster 也挂一份当前成功会话的 path
        path = self._ctrl_paths[cache_key]
        if cluster_key in self._endpoints and self._endpoints[cluster_key].get("mode") == use_mode:
            self._ctrl_paths[cluster_key] = path
        return path

    def _ssh_mux_exit(self, ep, ctrl_path):
        # type: (Dict[str, Any], str) -> None
        if not ctrl_path or not os.path.exists(ctrl_path):
            return
        cmd = [
            "ssh",
            "-o",
            "ControlPath={0}".format(ctrl_path),
            "-O",
            "exit",
            "{0}@{1}".format(ep.get("user"), ep.get("host")),
        ]
        try:
            subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10
            )
        except Exception:
            pass

    def _run_expect(
        self, ep, remote_cmd, ctrl_path, check_alive_only=False, expect_timeout=None
    ):
        # type: (Dict[str, Any], str, str, bool, Optional[int]) -> subprocess.CompletedProcess
        if not shutil.which("expect"):
            raise RuntimeError("需要 expect（brew install expect / apt install expect）")
        if not shutil.which("ssh"):
            raise RuntimeError("需要 ssh 客户端")
        if not os.path.isfile(self._expect_script):
            raise RuntimeError("缺少 expect 脚本: {0}".format(self._expect_script))

        mode = str(ep.get("mode") or "jump")
        if mode == "jump" and not self._totp:
            raise RuntimeError(
                "jump 模式拉取远程 log 需要 TOTP："
                "传 --totp 或设置环境变量 LOG_FETCH_TOTP / TOTP_CODE"
            )

        if expect_timeout is None:
            expect_timeout = int(os.environ.get("LOG_FETCH_EXPECT_TIMEOUT") or "120")
        env = os.environ.copy()
        env.pop("SSH_ASKPASS", None)
        env["SSH_ASKPASS_REQUIRE"] = "never"
        env["DISPLAY"] = ""
        env["LOG_FETCH_EXPECT_TIMEOUT"] = str(int(expect_timeout))
        env.update(
            {
                "MODE": mode,
                "SSH_HOST": str(ep["host"]),
                "SSH_PORT": str(ep.get("port") or 22),
                "SSH_USER": str(ep["user"]),
                "SSH_PASSWORD": str(ep.get("password") or ""),
                "TOTP_CODE": self._totp,
                "CTRL_PATH": ctrl_path,
                "REMOTE_CMD": remote_cmd if not check_alive_only else "true",
                "CHECK_ALIVE": "1" if check_alive_only else "0",
            }
        )
        # subprocess 总超时略大于 expect 内部 timeout
        return subprocess.run(
            [shutil.which("expect"), self._expect_script],
            capture_output=True,
            text=True,
            env=env,
            timeout=int(expect_timeout) + 30,
        )

    def _mux_alive(self, ep, ctrl_path):
        # type: (Dict[str, Any], str) -> bool
        if not ctrl_path or not os.path.exists(ctrl_path):
            return False
        cmd = [
            "ssh",
            "-o",
            "ControlPath={0}".format(ctrl_path),
            "-O",
            "check",
            "{0}@{1}".format(ep["user"], ep["host"]),
        ]
        try:
            r = subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5
            )
            return r.returncode == 0
        except Exception:
            return False

    def _ssh_via_mux(self, ep, ctrl_path, remote_cmd):
        # type: (Dict[str, Any], str, str) -> subprocess.CompletedProcess
        cmd = [
            "ssh",
            "-p",
            str(ep.get("port") or 22),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-o",
            "ControlPath={0}".format(ctrl_path),
            "{0}@{1}".format(ep["user"], ep["host"]),
            remote_cmd,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120)

    def ensure_session(self, cluster_key):
        # type: (str) -> Dict[str, Any]
        """优先 direct 建连，失败再 jump；同集群复用已成功会话。"""
        if cluster_key in self._endpoints:
            ep = self._endpoints[cluster_key]
            ctrl = self._ctrl_path_for(cluster_key, ep.get("mode"))
            if self._mux_alive(ep, ctrl):
                return ep
            # 会话断了：清掉后按候选重试
            self._ssh_mux_exit(ep, ctrl)
            self._endpoints.pop(cluster_key, None)

        candidates = list_cluster_connection_candidates(
            self._ensure_creds(), cluster_key, login_hosts=self._login_hosts
        )
        errors = []  # type: List[str]
        for ep in candidates:
            mode = str(ep.get("mode") or "")
            if mode == "jump" and not self._totp:
                errors.append(
                    "jump@{0}: 跳过（缺 TOTP，可用 --totp / LOG_FETCH_TOTP）".format(
                        ep.get("host")
                    )
                )
                continue
            ctrl = self._ctrl_path_for(cluster_key, mode)
            # 换模式前关掉可能残留的 mux
            self._ssh_mux_exit(ep, ctrl)
            try:
                print(
                    "尝试远程连接: cluster={0} mode={1} host={2}".format(
                        cluster_key, mode, ep.get("host")
                    ),
                    file=sys.stderr,
                )
                # direct 超时缩短，尽快回退 jump
                to = 25 if mode == "direct" else None
                proc = self._run_expect(
                    ep, "true", ctrl, check_alive_only=True, expect_timeout=to
                )

                if proc.returncode == 0 and self._mux_alive(ep, ctrl):
                    self._endpoints[cluster_key] = ep
                    self._ctrl_paths[cluster_key] = ctrl
                    print(
                        "远程会话就绪: cluster={0} host={1} mode={2}".format(
                            cluster_key, ep.get("host"), mode
                        ),
                        file=sys.stderr,
                    )
                    return ep
                err = (proc.stderr or proc.stdout or "").strip()
                errors.append(
                    "{0}@{1}: {2}".format(
                        mode,
                        ep.get("host"),
                        err or ("exit {0}".format(proc.returncode)),
                    )
                )
            except Exception as exc:
                errors.append("{0}@{1}: {2}".format(mode, ep.get("host"), exc))
            self._ssh_mux_exit(ep, ctrl)

        raise RuntimeError(
            "建立 SSH 会话失败 cluster={0}（已试 direct→jump）: {1}".format(
                cluster_key, " | ".join(errors) if errors else "无可用候选"
            )
        )

    def fetch_log_text(self, cluster_key, path, max_bytes=None):
        # type: (str, str, Optional[int]) -> str
        """SSH 到集群登录机，tail 共享路径，返回文本。"""
        log_path = (path or "").strip()
        if not log_path:
            raise RuntimeError("log 路径为空")
        nbytes = int(DEFAULT_LOG_TAIL_BYTES if max_bytes is None else max_bytes)
        if nbytes <= 0:
            nbytes = DEFAULT_LOG_TAIL_BYTES
        ep = self.ensure_session(cluster_key)
        ctrl = self._ctrl_path_for(cluster_key, ep.get("mode"))
        remote_cmd = _remote_tail_cmd(log_path, nbytes)
        proc = self._ssh_via_mux(ep, ctrl, remote_cmd)
        if proc.returncode != 0:
            # mux 可能断了：重建一次再试
            if not self._mux_alive(ep, ctrl):
                ep = self.ensure_session(cluster_key)
                ctrl = self._ctrl_path_for(cluster_key, ep.get("mode"))
                proc = self._ssh_via_mux(ep, ctrl, remote_cmd)
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            if "REMOTE_LOG_MISSING" in stderr or "REMOTE_LOG_MISSING" in (proc.stdout or ""):
                raise RuntimeError("远程日志不存在: {0}".format(log_path))
            raise RuntimeError(
                "远程读 log 失败 path={0}: {1}".format(
                    log_path, stderr or ("exit {0}".format(proc.returncode))
                )
            )
        text = proc.stdout if proc.stdout is not None else ""
        if not (text or "").strip():
            raise RuntimeError("远程日志为空: {0}".format(log_path))
        return text

# ---------------------------------------------------------------------------
# 飞书读表 / 筛行（从 sum 迁入）
# ---------------------------------------------------------------------------

# auto-extracted
FEISHU_BASE = "https://open.feishu.cn/open-apis"




DEFAULT_SCORE_URL = (
    "https://kcnm6g5dkw5p.feishu.cn/wiki/"
    "FTy6w31rRi2042kkD7BcTgeZnfp"
)


DEFAULT_SHEET_INDEX = 1


_WIKI_PATH_RE = re.compile(
    r"(?:feishu\.cn|larksuite\.com)/wiki/([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)


_SHEETS_PATH_RE = re.compile(
    r"(?:feishu\.cn|larksuite\.com)/sheets/([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)


_SHEET_QUERY_RE = re.compile(r"[?&]sheet=([A-Za-z0-9_-]+)")


_TS_FULL_RE = re.compile(r"(\d{8})_(\d{6})")


_TS_MIN_RE = re.compile(r"^(\d{8})_(\d{4})$")


_TS_SEC_RE = re.compile(r"^(\d{8})_(\d{6})$")


_LOG_PATH_RE = re.compile(
    r"(^/|^~|[\\/].*\.log$|/yx_dockerspace/|/team_run_docker_logs/)",
    re.IGNORECASE,
)


MODEL_ALIASES = {
    "dpskv4pro": "deepseekv4pro",
    "dpskv4pro0813": "deepseekv4pro0813",
    "glm47": "glm47",
    "glm4.7": "glm47",
    "glm5": "glm5",
    "glm51": "glm51",
    "glm5.1": "glm51",
    "glm52": "glm52",
    "glm5.2": "glm52",
    "glm53": "glm53",
    "glm5.3": "glm53",
    "glm53flash": "glm53flash",
    "glm5.3flash": "glm53flash",
}


_FEISHU_DIRECT = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(),
)


_FEISHU_DEFAULT = urllib.request.build_opener()


def _is_feishu_ssl_timeout_error(exc):
    # type: (BaseException) -> bool
    text = str(exc).lower()
    needles = (
        "ssl",
        "handshake",
        "timed out",
        "timeout",
        "the read operation timed out",
        "connection reset",
        "temporarily unavailable",
    )
    return any(n in text for n in needles)


def _is_proxy_tunnel_error(exc):
    # type: (BaseException) -> bool
    text = str(exc).lower()
    return "tunnel connection failed" in text or "407 proxy" in text


def _http_request(method, url, headers=None, body=None, timeout=30, raw_body=None):
    # type: (str, str, Optional[dict], Optional[dict], int, Optional[bytes]) -> dict
    data = raw_body
    req_headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")

    last_exc = None  # type: Optional[BaseException]
    openers = (_FEISHU_DIRECT, _FEISHU_DEFAULT)
    for opener_idx, opener in enumerate(openers):
        for attempt in range(2):
            req = urllib.request.Request(
                url, data=data, headers=req_headers, method=method
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                try:
                    return json.loads(raw)
                except ValueError:
                    raise RuntimeError(
                        "HTTP {0}: {1}".format(exc.code, raw[:500])
                    ) from exc
            except (urllib.error.URLError, OSError, ssl.SSLError) as exc:
                last_exc = exc
                if opener_idx == 0 and (
                    _is_proxy_tunnel_error(exc)
                    or "nodename nor servname" in str(exc).lower()
                    or "name or service not known" in str(exc).lower()
                ):
                    break
                if attempt == 0 and _is_feishu_ssl_timeout_error(exc):
                    time.sleep(0.5)
                    continue
                if opener_idx + 1 < len(openers):
                    break
                raise RuntimeError("飞书 HTTP 请求失败: {0}".format(exc)) from exc

    raise RuntimeError("飞书 HTTP 请求失败: {0}".format(last_exc))


def get_feishu_token(app_id, app_secret):
    # type: (str, str) -> str
    result = _http_request(
        "POST",
        "{0}/auth/v3/tenant_access_token/internal".format(FEISHU_BASE),
        body={"app_id": app_id, "app_secret": app_secret},
    )
    if result.get("code") != 0:
        raise RuntimeError(
            "飞书 token 失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    return result["tenant_access_token"]


def load_feishu_creds(creds_path=None):
    # type: (Optional[str]) -> Dict[str, str]
    path = os.path.expanduser(creds_path or CREDS_FILE)
    example = (
        '{\n'
        '  "feishu": {\n'
        '    "app_id": "cli_xxx",\n'
        '    "app_secret": "xxx",\n'
        '    "user_open_id": "ou_xxx"\n'
        '  }\n'
        '}'
    )
    if not os.path.isfile(path):
        raise RuntimeError("未找到凭据文件 {0}，请写入：\n{1}".format(path, example))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
        feishu = data.get("feishu") or {}
        app_id = str(feishu.get("app_id") or "").strip()
        app_secret = str(feishu.get("app_secret") or "").strip()
        user_open_id = str(
            feishu.get("user_open_id")
            or os.environ.get("FEISHU_USER_OPEN_ID")
            or ""
        ).strip()
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError(
            "读取飞书凭据失败 ({0}): {1}".format(path, exc)
        ) from exc
    if not app_id or not app_secret:
        raise RuntimeError(
            "已找到 {0}，但 feishu.app_id / feishu.app_secret 为空或不完整，请写入：\n{1}".format(
                path, example
            )
        )
    return {
        "app_id": app_id,
        "app_secret": app_secret,
        "user_open_id": user_open_id,
        "source": path,
    }


def extract_wiki_or_sheet_token(link):
    # type: (str) -> Tuple[str, str]
    raw = (link or "").strip()
    if not raw:
        raise ValueError("飞书链接不能为空")
    wiki_m = _WIKI_PATH_RE.search(raw)
    if wiki_m:
        return "wiki", wiki_m.group(1)
    sheets_m = _SHEETS_PATH_RE.search(raw)
    if sheets_m:
        return "sheet", sheets_m.group(1)
    if re.match(r"^[a-zA-Z0-9_-]+$", raw):
        return "wiki", raw
    raise ValueError("无法从链接解析 token: {0}".format(link))


def resolve_spreadsheet_token(link, access_token):
    # type: (str, str) -> str
    kind, token = extract_wiki_or_sheet_token(link)
    if kind == "sheet":
        return token
    result = _http_request(
        "GET",
        "{0}/wiki/v2/spaces/get_node?token={1}".format(FEISHU_BASE, token),
        headers={"Authorization": "Bearer {0}".format(access_token)},
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "查询 Wiki 节点失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    node = (result.get("data") or {}).get("node") or {}
    obj_type = str(node.get("obj_type") or "").strip()
    obj_token = str(node.get("obj_token") or "").strip()
    title = str(node.get("title") or token).strip()
    if obj_type != "sheet" or not obj_token:
        raise RuntimeError(
            "Wiki 节点「{0}」类型为 {1}，不是电子表格".format(
                title, obj_type or "unknown"
            )
        )
    return obj_token


def sheet_id_from_url(link, fallback=""):
    # type: (str, str) -> str
    m = _SHEET_QUERY_RE.search(link or "")
    if m:
        return m.group(1)
    return (fallback or "").strip()


def list_spreadsheet_sheets(spreadsheet_token, access_token):
    # type: (str, str) -> List[dict]
    result = _http_request(
        "GET",
        "{0}/sheets/v3/spreadsheets/{1}/sheets/query".format(
            FEISHU_BASE, spreadsheet_token
        ),
        headers={"Authorization": "Bearer {0}".format(access_token)},
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "查询工作表失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    sheets = (result.get("data") or {}).get("sheets") or []
    if not sheets:
        raise RuntimeError("电子表格无可用工作表")
    return sheets


def pick_sheet_by_index(sheets, index):
    # type: (List[dict], int) -> Tuple[str, str]
    if not sheets:
        raise RuntimeError("电子表格无子表")
    if index < 1 or index > len(sheets):
        raise RuntimeError(
            "子表序号 {0} 无效（共 {1} 个）".format(index, len(sheets))
        )
    target = sheets[index - 1]
    sid = str(target.get("sheet_id") or "").strip()
    if not sid:
        raise RuntimeError("无法解析子表 sheet_id")
    return sid, str(target.get("title") or "")


def resolve_sheet_id_and_title(spreadsheet_token, access_token, sheet_index, url):
    # type: (str, str, int, str) -> Tuple[str, str]
    sheets = list_spreadsheet_sheets(spreadsheet_token, access_token)
    hint = sheet_id_from_url(url)
    if hint:
        for sh in sheets:
            if str(sh.get("sheet_id") or "").strip() == hint:
                return hint, str(sh.get("title") or "")
        # hint 存在但不在列表：仍用 hint，标题未知
        return hint, ""
    return pick_sheet_by_index(sheets, int(sheet_index))


def fetch_sheet_range(spreadsheet_token, sheet_id, access_token, end_col="Z"):
    # type: (str, str, str, str) -> List[List]
    # 默认读到 Z：log时间戳列位置不固定，由表头定位，需留足列宽
    end = (end_col or "Z").strip().upper()
    range_name = "{0}!A:{1}".format(sheet_id, end)
    encoded = urllib.parse.quote(range_name, safe="")
    url = (
        "{0}/sheets/v2/spreadsheets/{1}/values/{2}"
        "?valueRenderOption=ToString".format(
            FEISHU_BASE, spreadsheet_token, encoded
        )
    )
    result = _http_request(
        "GET",
        url,
        headers={"Authorization": "Bearer {0}".format(access_token)},
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "读取表格失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    values = (result.get("data") or {}).get("valueRange", {}).get("values") or []
    if not values:
        values = (result.get("data") or {}).get("values") or []
    return values


def cell_text(row, idx):
    # type: (Sequence[Any], int) -> str
    if idx < 0 or idx >= len(row):
        return ""
    val = row[idx]
    if val is None:
        return ""
    return str(val).strip()


def is_log_path_cell(value):
    # type: (str) -> bool
    text = (value or "").strip()
    if not text:
        return False
    return bool(_LOG_PATH_RE.search(text))


def parse_multi_values(raw_list):
    # type: (Optional[Sequence[str]]) -> List[str]
    if not raw_list:
        return []
    out = []  # type: List[str]
    seen = set()  # type: set
    for chunk in raw_list:
        for part in re.split(r"[,，;；]", str(chunk or "")):
            item = part.strip()
            if not item or item in seen:
                continue
            seen.add(item)
            out.append(item)
    return out


def normalize_model_key(name):
    # type: (str) -> str
    raw = (name or "").strip().lower()
    key = re.sub(r"[^a-z0-9]+", "", raw)
    return MODEL_ALIASES.get(key, key)


def model_filter_match(sheet_model, wanted_models):
    # type: (str, Sequence[str]) -> bool
    if not wanted_models:
        return True
    skey = normalize_model_key(sheet_model)
    for w in wanted_models:
        if skey == normalize_model_key(w):
            return True
    return False


def series_filter_match(sheet_model, series_list):
    # type: (str, Sequence[str]) -> bool
    if not series_list:
        return True
    s_norm = normalize_model_key(sheet_model)
    s_raw = (sheet_model or "").lower()
    for ser in series_list:
        ser_n = normalize_model_key(ser)
        ser_raw = (ser or "").strip().lower()
        if not ser_n and not ser_raw:
            continue
        if ser_n and s_norm.startswith(ser_n):
            return True
        if ser_raw and ser_raw in s_raw:
            return True
        if ser_raw in ("dpsk", "deepseek") and (
            s_norm.startswith("deepseek") or s_norm.startswith("dpsk")
        ):
            return True
    return False


def parse_filter_ts(raw, default_sec):
    # type: (str, str) -> Optional[int]
    """解析时间筛选 → int YYYYMMDDHHMMSS；缺段自动补全到秒。

    支持:
      YYYYMMDD           → 起点补 000000，终点(default_sec=59)补 235959
      YYYYMMDD_HHMM      → 秒位用 default_sec（起点 00 / 终点 59）
      YYYYMMDD_HHMMSS    → 原样
    """
    text = (raw or "").strip()
    if not text:
        return None
    m = _TS_SEC_RE.match(text)
    if m:
        return int(m.group(1) + m.group(2))
    m = _TS_MIN_RE.match(text)
    if m:
        return int(m.group(1) + m.group(2) + default_sec)
    # 仅年月日：补全到秒（起点 00:00:00 / 终点 23:59:59）
    m_day = re.match(r"^(\d{8})$", text)
    if m_day:
        day = m_day.group(1)
        if str(default_sec) == "59":
            return int(day + "235959")
        return int(day + "000000")
    # 宽松：从文本抽
    m2 = _TS_FULL_RE.search(text)
    if m2:
        return int(m2.group(1) + m2.group(2))
    m3 = re.search(r"(\d{8})_(\d{4})\b", text)
    if m3:
        return int(m3.group(1) + m3.group(2) + default_sec)
    m4 = re.search(r"\b(\d{8})\b", text)
    if m4:
        day = m4.group(1)
        if str(default_sec) == "59":
            return int(day + "235959")
        return int(day + "000000")
    raise ValueError(
        "时间格式无效: {0!r}（期望 YYYYMMDD / YYYYMMDD_HHMM / YYYYMMDD_HHMMSS）".format(
            raw
        )
    )


def parse_ts_from_text(text):
    # type: (str) -> Optional[int]
    """从文本抽 YYYYMMDD_HHMMSS / YYYYMMDD_HHMM → int YYYYMMDDHHMMSS。"""
    raw = (text or "").strip()
    if not raw:
        return None
    m = _TS_FULL_RE.search(raw)
    if m:
        try:
            return int(m.group(1) + m.group(2))
        except ValueError:
            pass
    m = re.search(r"(\d{8})_(\d{4})\b", raw)
    if m:
        try:
            return int(m.group(1) + m.group(2) + "00")
        except ValueError:
            pass
    return None


def extract_row_timestamp(log_path, one_line, sheet_log_ts=""):
    # type: (str, str, str) -> Optional[int]
    """优先表格 log时间戳（非空），否则回退路径时间戳。

    one_line 仅作最后兜底（无表时间且路径也抽不出时）。
    """
    _ = one_line  # 保留参数兼容；优先序不再依赖一行日志
    if (sheet_log_ts or "").strip():
        ts = parse_ts_from_text(sheet_log_ts)
        if ts is not None:
            return ts
    ts = parse_ts_from_text(log_path)
    if ts is not None:
        return ts
    return parse_ts_from_text(one_line)


def find_log_ts_column(header_row):
    # type: (Sequence) -> Optional[int]
    """按表头名定位 log时间戳列（列号不固定，禁止写死 H）。"""
    for j in range(len(header_row or [])):
        t = cell_text(header_row, j).strip()
        if not t:
            continue
        tl = t.lower().replace(" ", "").replace("_", "")
        # 精确/常见写法
        if t == "log时间戳" or tl in (
            "log时间戳",
            "logtimestamp",
            "日志时间戳",
        ):
            return j
        if "log时间戳" in t or "日志时间戳" in t:
            return j
        if "时间戳" in t and ("log" in tl or "日志" in t):
            return j
    return None


def col_letter(idx):
    # type: (int) -> str
    """0-based 列号 → Excel 列字母（支持超过 Z）。"""
    n = int(idx) + 1
    letters = []
    while n > 0:
        n, r = divmod(n - 1, 26)
        letters.append(chr(65 + r))
    return "".join(reversed(letters)) or "A"


def now_ts_int():
    # type: () -> int
    return int(datetime.now().strftime("%Y%m%d%H%M%S"))


def load_error_rows(values):
    # type: (List[List]) -> Tuple[List[dict], Optional[int]]
    """A=模型 B=节点 C=关键词 D=一行日志 E=日志路径。

    时间戳：先查表头定位 log时间戳列；该行有值用表时间，否则回退路径时间。
    跳过表头/空路径。
    返回 (rows, log_ts_col)；log_ts_col 为 0-based，未找到则为 None。
    """
    rows = []  # type: List[dict]
    log_ts_col = None  # type: Optional[int]
    header_scanned = False
    for i, raw in enumerate(values or []):
        model = cell_text(raw, 0)
        node = cell_text(raw, 1)
        keyword = cell_text(raw, 2)
        one_line = cell_text(raw, 3)
        log_path = cell_text(raw, 4)
        if i == 0 and not header_scanned:
            header_scanned = True
            # 表头：含「模型」/ path / 或能定位到 log时间戳
            headerish = (
                "模型" in model
                or "model" in model.lower()
                or "日志" in log_path
                or "path" in log_path.lower()
                or find_log_ts_column(raw) is not None
            )
            if headerish:
                log_ts_col = find_log_ts_column(raw)
                if log_ts_col is not None:
                    print(
                        "表头定位 log时间戳列: {0} (index={1}, 标题={2!r})".format(
                            col_letter(log_ts_col),
                            log_ts_col,
                            cell_text(raw, log_ts_col),
                        )
                    )
                else:
                    print(
                        "警告: 表头未找到 log时间戳列，时间筛选将回退为路径时间戳"
                    )
                continue
        sheet_log_ts = ""
        if log_ts_col is not None:
            sheet_log_ts = cell_text(raw, log_ts_col).strip()
        if not log_path or not is_log_path_cell(log_path):
            continue
        if not model and not keyword:
            continue
        rows.append(
            {
                "row_idx": i + 1,
                "model": model,
                "node": node,
                "keyword": keyword,
                "one_line": one_line,
                "log_path": log_path,
                "sheet_log_ts": sheet_log_ts,
                "ts": extract_row_timestamp(log_path, one_line, sheet_log_ts),
            }
        )
    return rows, log_ts_col


def filter_rows(rows, models, series, ts_from, ts_to):
    # type: (List[dict], List[str], List[str], Optional[int], Optional[int]) -> List[dict]
    out = []  # type: List[dict]
    for r in rows:
        if models and not model_filter_match(r.get("model") or "", models):
            continue
        if series and not series_filter_match(r.get("model") or "", series):
            continue
        if ts_from is not None or ts_to is not None:
            ts = r.get("ts")
            if ts is None:
                continue
            if ts_from is not None and int(ts) < int(ts_from):
                continue
            if ts_to is not None and int(ts) > int(ts_to):
                continue
        out.append(r)
    return out


def summarize_clusters_from_rows(rows):
    # type: (Sequence[dict]) -> Dict[str, Dict[str, Any]]
    """按集群汇总节点与样例路径（供 --discover / 询问登录 IP）。"""
    by = {}  # type: Dict[str, Dict[str, Any]]
    for r in rows or []:
        node = (r.get("node") or "").strip()
        cluster = resolve_cluster(node) or "UNROUTED"
        bucket = by.setdefault(
            cluster,
            {"cluster": cluster, "nodes": {}, "rows": 0, "sample_paths": []},
        )
        bucket["rows"] = int(bucket["rows"]) + 1
        nodes = bucket["nodes"]
        nodes[node or "(空)"] = int(nodes.get(node or "(空)") or 0) + 1
        path = (r.get("log_path") or "").strip()
        samples = bucket["sample_paths"]
        if path and path not in samples and len(samples) < 3:
            samples.append(path)
    return by


def print_cluster_discover_report(rows):
    # type: (Sequence[dict]) -> None
    """打印发现报告：集群 / 节点 / 样例路径，并提示 --login-host。"""
    summary = summarize_clusters_from_rows(rows)
    print("=== 节点/集群发现（--discover）===")
    print("筛选后报错行: {0}".format(len(list(rows or []))))
    if not summary:
        print("(无行)")
        return
    for cluster in sorted(summary.keys()):
        info = summary[cluster]
        nodes = info.get("nodes") or {}
        node_parts = [
            "{0}×{1}".format(n, c)
            for n, c in sorted(nodes.items(), key=lambda x: (-x[1], x[0]))
        ]
        print(
            "- cluster={0} rows={1} nodes=[{2}]".format(
                cluster, info.get("rows"), ", ".join(node_parts)
            )
        )
        for p in info.get("sample_paths") or []:
            print("    path: {0}".format(p))
    need = [c for c in summary.keys() if c != "UNROUTED"]
    if need:
        print("下一步: 请为每个集群提供可 SSH 登录、且能看见共享盘的 IP，例如:")
        for c in need:
            hint = "10.16.1.x" if c == "net_10_16" else (
                "10.211.9.x" if c == "net_811" else "<IP>"
            )
            print("  --login-host {0}={1}".format(c, hint))
    if "UNROUTED" in summary:
        print("警告: 存在无法路由的节点，这些行远程拉取会失败")


def format_ts_underscore(ts_int):
    # type: (int) -> str
    """YYYYMMDDHHMMSS → YYYYMMDD_HHMMSS。"""
    s = "{0:014d}".format(int(ts_int))
    return "{0}_{1}".format(s[:8], s[8:])


def filters_description(models, series, ts_from, ts_to):
    # type: (List[str], List[str], Optional[int], Optional[int]) -> str
    parts = []  # type: List[str]
    if models:
        parts.append("models=" + ",".join(models))
    if series:
        parts.append("series=" + ",".join(series))
    if ts_from is not None or ts_to is not None:
        left = format_ts_underscore(ts_from) if ts_from is not None else "-"
        right = format_ts_underscore(ts_to) if ts_to is not None else "-"
        parts.append("timestamp {0} - {1}".format(left, right))
    return "; ".join(parts)



# ---------------------------------------------------------------------------
# 统一入口：读表 + 取 log 文本（本地或远程）
# ---------------------------------------------------------------------------


class AcquireError(RuntimeError):
    """拉表/拉 log 失败；可选携带 discover 上下文。"""

    def __init__(self, message, kept_rows=None):
        # type: (str, Optional[List[dict]]) -> None
        super(AcquireError, self).__init__(message)
        self.kept_rows = kept_rows or []


def list_local_log_paths(local_dir, recursive=True):
    # type: (str, bool) -> List[str]
    """列出目录下 *.log（默认递归子目录）；路径不存在或无文件则报错。"""
    raw = (local_dir or "").strip()
    if not raw:
        raise AcquireError("--local-logs 需要目录路径")
    root = os.path.abspath(os.path.expanduser(raw))
    if os.path.isfile(root):
        raise AcquireError("本地 log 路径是文件而非目录: {0}".format(root))
    if not os.path.isdir(root):
        raise AcquireError("本地 log 目录不存在: {0}".format(root))
    paths = []  # type: List[str]
    if recursive:
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in sorted(filenames):
                if name.lower().endswith(".log"):
                    paths.append(os.path.join(dirpath, name))
    else:
        for name in sorted(os.listdir(root)):
            if name.lower().endswith(".log"):
                paths.append(os.path.join(root, name))
    paths.sort()
    if not paths:
        raise AcquireError("目录下未找到 *.log: {0}".format(root))
    return paths


def _local_label_from_dir(local_dir):
    # type: (str) -> str
    base = os.path.basename(os.path.abspath(os.path.expanduser(local_dir)).rstrip(os.sep))
    safe = re.sub(r"[^\w.\-]+", "_", (base or "logs").strip()) or "logs"
    return safe[:64]


def _read_text_tail(path, max_bytes=None):
    # type: (str, Optional[int]) -> str
    """读文本；max_bytes>0 时只取文件末尾（与远程 tail 对齐）。"""
    nbytes = int(max_bytes) if max_bytes is not None else 0
    if nbytes <= 0:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > nbytes:
            fh.seek(-nbytes, os.SEEK_END)
        data = fh.read()
    return data.decode("utf-8", errors="replace")


def acquire_local_dir_logs(local_dir, recursive=True, log_tail_bytes=None):
    # type: (str, bool, Optional[int]) -> Dict[str, Any]
    """本地目录模式：只读路径下 *.log，不读飞书表、不连远端集群。

    仍加载飞书凭据（仅供下游云盘落盘 / 卡片）；返回结构与 acquire_eval_logs 对齐。
    """
    paths = list_local_log_paths(local_dir, recursive=recursive)
    root = os.path.abspath(os.path.expanduser((local_dir or "").strip()))
    label = _local_label_from_dir(root)
    nbytes = int(DEFAULT_LOG_TAIL_BYTES if log_tail_bytes is None else log_tail_bytes)

    print(
        "本地 log 目录: {0}（{1} 个 *.log，tail≤{2}）".format(
            root, len(paths), nbytes
        )
    )
    print("加载飞书凭据（仅云盘/卡片）: {0}".format(CREDS_FILE))
    feishu = load_feishu_creds()
    token = get_feishu_token(feishu["app_id"], feishu["app_secret"])

    items = []  # type: List[dict]
    rows = []  # type: List[dict]
    for i, path in enumerate(paths, 1):
        rel = os.path.relpath(path, root)
        # 相对路径作默认 model，避免同名文件碰撞；classify 解析到 model 时再覆盖
        model_hint = os.path.splitext(rel)[0].replace("\\", "/")
        row = {
            "row_idx": i,
            "model": model_hint,
            "node": "",
            "log_path": path,
            "log_ts": "",
        }
        rows.append(row)
        item = {
            "row": row,
            "ok": False,
            "error": "",
            "log_text": "",
            "path": path,
            "fetch": "local-dir",
            "cluster": "",
        }
        try:
            text = _read_text_tail(path, max_bytes=nbytes)
            if not (text or "").strip():
                item["error"] = "日志为空"
            else:
                item["ok"] = True
                item["log_text"] = text
        except OSError as exc:
            item["error"] = "读日志失败: {0}".format(exc)
        items.append(item)
        if item["ok"]:
            print("  + #{0} fetch=local-dir path={1}".format(i, path))
        else:
            print("  ! 跳过 #{0}: {1}".format(i, item["error"]))

    filt_desc = "local-logs={0}".format(root)
    return {
        "feishu": feishu,
        "access_token": token,
        "spreadsheet_token": "",
        "sheet_id": "",
        "sheet_title": "local_{0}".format(label),
        "sheet_index": 0,
        "values": [],
        "log_ts_col": None,
        "all_rows": rows,
        "kept": rows,
        "filters_desc": filt_desc,
        "url": "",
        "discover": False,
        "items": items,
        "local_mode": True,
        "local_dir": root,
        "local_label": label,
    }


def acquire_eval_logs(
    url=None,
    sheet_index=None,
    models=None,
    series=None,
    ts=None,
    ts_to=None,
    login_hosts=None,
    local_only=False,
    force_remote=False,
    log_tail_bytes=None,
    totp=None,
    discover_only=False,
):
    # type: (...) -> Dict[str, Any]
    """读飞书表并获取每行 log 文本。

    返回:
      discover_only=True 时: {discover:True, kept, sheet_*, filters_desc, ...}
      否则: {items:[{row, ok, error, log_text, path, fetch, cluster}], ...sheet meta...}
    """
    if local_only and force_remote:
        raise AcquireError("--local-only 与 --remote-log 互斥")

    url = (url or DEFAULT_SCORE_URL).strip()
    sheet_index = int(DEFAULT_SHEET_INDEX if sheet_index is None else sheet_index)
    models = list(models or [])
    series = list(series or [])
    if models and series:
        raise AcquireError("-ms/--models 与 -ss/--series 互斥，请只使用其中一个")

    login_hosts = dict(login_hosts or {})
    nbytes = int(DEFAULT_LOG_TAIL_BYTES if log_tail_bytes is None else log_tail_bytes)

    print("加载飞书凭据: {0}".format(CREDS_FILE))
    feishu = load_feishu_creds()
    token = get_feishu_token(feishu["app_id"], feishu["app_secret"])
    spreadsheet_token = resolve_spreadsheet_token(url, token)
    sheet_id, sheet_title = resolve_sheet_id_and_title(
        spreadsheet_token, token, sheet_index, url
    )
    print("表格 token={0}".format(spreadsheet_token))
    print(
        "子表 index={0} id={1} title={2!r}".format(sheet_index, sheet_id, sheet_title)
    )

    values = fetch_sheet_range(spreadsheet_token, sheet_id, token)
    all_rows, log_ts_col = load_error_rows(values)

    ts_from = None  # type: Optional[int]
    ts_to_i = None  # type: Optional[int]
    if ts:
        ts_from = parse_filter_ts(ts, "00")
        if not ts_to:
            ts_to_i = now_ts_int()
    if ts_to:
        ts_to_i = parse_filter_ts(ts_to, "59")
    if ts_from is not None and ts_to_i is not None and ts_from > ts_to_i:
        raise AcquireError("--ts 大于 --ts-to")

    kept = filter_rows(all_rows, models, series, ts_from, ts_to_i)
    filt_desc = filters_description(models, series, ts_from, ts_to_i)
    print(
        "有效报错行 {0}，筛选后 {1}（{2}）".format(
            len(all_rows), len(kept), filt_desc or "无筛选"
        )
    )

    base = {
        "feishu": feishu,
        "access_token": token,
        "spreadsheet_token": spreadsheet_token,
        "sheet_id": sheet_id,
        "sheet_title": sheet_title,
        "sheet_index": sheet_index,
        "values": values,
        "log_ts_col": log_ts_col,
        "all_rows": all_rows,
        "kept": kept,
        "filters_desc": filt_desc,
        "url": url,
    }

    if discover_only:
        print_cluster_discover_report(kept)
        base["discover"] = True
        base["items"] = []
        return base

    need_remote = (not local_only) and (
        bool(force_remote)
        or any(not os.path.isfile((r.get("log_path") or "").strip()) for r in kept)
    )

    fetcher = None  # type: Optional[RemoteLogFetcher]
    clusters_needed = set()  # type: set
    if need_remote:
        for r in kept:
            path = (r.get("log_path") or "").strip()
            if force_remote or not os.path.isfile(path):
                c = resolve_cluster((r.get("node") or "").strip())
                if c:
                    clusters_needed.add(c)
        missing = sorted(c for c in clusters_needed if c not in login_hosts)
        if missing:
            print_cluster_discover_report(kept)
            raise AcquireError(
                "远程拉 log 缺少登录 IP，请先 --discover 并向用户确认后传入 --login-host："
                + ", ".join("--login-host {0}=<IP>".format(c) for c in missing),
                kept_rows=kept,
            )
        fetcher = RemoteLogFetcher(totp=totp, login_hosts=login_hosts)
        print(
            "远程拉 log: login_hosts={0} force_remote={1} tail={2}".format(
                login_hosts, bool(force_remote), nbytes
            )
        )
        try:
            for c in sorted(clusters_needed):
                fetcher.ensure_session(c)
        except Exception:
            if fetcher is not None:
                fetcher.close()
            raise

    items = []  # type: List[dict]
    try:
        for row in kept:
            path = (row.get("log_path") or "").strip()
            node = (row.get("node") or "").strip()
            use_remote = bool(force_remote) or (
                not local_only and path and not os.path.isfile(path)
            )
            item = {
                "row": row,
                "ok": False,
                "error": "",
                "log_text": "",
                "path": path,
                "fetch": "",
                "cluster": "",
            }
            if use_remote:
                cluster = resolve_cluster(node)
                if not cluster:
                    item["error"] = (
                        "无法路由集群（节点={0!r}）；"
                        "需 nmz*/bw*/kme* → net_10_16 或 811 形态 → net_811".format(node)
                    )
                elif fetcher is None:
                    item["error"] = "远程拉取未初始化"
                else:
                    try:
                        text = fetcher.fetch_log_text(
                            cluster, path, max_bytes=nbytes
                        )
                        item["ok"] = True
                        item["log_text"] = text
                        item["fetch"] = "remote"
                        item["cluster"] = cluster
                    except Exception as exc:
                        item["error"] = "远程拉 log 失败 cluster={0}: {1}".format(
                            cluster, exc
                        )
            else:
                if not path or not os.path.isfile(path):
                    item["error"] = "日志不存在: {0}".format(path)
                else:
                    try:
                        with open(path, "r", encoding="utf-8", errors="replace") as fh:
                            text = fh.read()
                        if not (text or "").strip():
                            item["error"] = "日志为空"
                        else:
                            item["ok"] = True
                            item["log_text"] = text
                            item["fetch"] = "local"
                    except OSError as exc:
                        item["error"] = "读日志失败: {0}".format(exc)
            items.append(item)
            if item["ok"]:
                print(
                    "  + row={0} model={1} fetch={2}{3} path={4}".format(
                        row.get("row_idx"),
                        row.get("model"),
                        item["fetch"],
                        (" cluster=" + item["cluster"]) if item["cluster"] else "",
                        path[:80],
                    )
                )
            else:
                print(
                    "  ! 跳过 row={0} model={1}: {2}".format(
                        row.get("row_idx"), row.get("model"), item["error"]
                    )
                )
    finally:
        if fetcher is not None:
            fetcher.close()

    base["discover"] = False
    base["items"] = items
    return base


def build_acquire_arg_parser():
    # type: () -> argparse.ArgumentParser
    p = argparse.ArgumentParser(
        description="读飞书得分表 + 发现节点 / 拉取远端或本地 server log"
    )
    p.add_argument("-sh", "--sheet", type=int, default=DEFAULT_SHEET_INDEX)
    p.add_argument("--url", default=DEFAULT_SCORE_URL)
    p.add_argument("-ms", "--models", action="append", default=None)
    p.add_argument("-ss", "--series", action="append", default=None)
    p.add_argument("--ts", default=None)
    p.add_argument("--ts-to", default=None)
    p.add_argument("--discover", action="store_true")
    p.add_argument("--login-host", action="append", default=None)
    p.add_argument(
        "--local-logs",
        default=None,
        help="本地目录模式：递归读该目录下 *.log（不读表、不连集群）",
    )
    p.add_argument("--local-only", action="store_true")
    p.add_argument("--remote-log", action="store_true")
    p.add_argument("--log-tail-bytes", type=int, default=DEFAULT_LOG_TAIL_BYTES)
    p.add_argument("--totp", default=None)
    return p


def main(argv=None):
    # type: (Optional[Sequence[str]]) -> int
    args = build_acquire_arg_parser().parse_args(argv)
    try:
        if args.local_logs:
            if (
                args.discover
                or args.login_host
                or args.remote_log
                or args.local_only
                or args.models
                or args.series
                or args.ts
                or args.ts_to
            ):
                raise AcquireError(
                    "--local-logs 与 --discover / --login-host / --remote-log / "
                    "--local-only / -ms / -ss / --ts 互斥"
                )
            result = acquire_local_dir_logs(
                args.local_logs, log_tail_bytes=int(args.log_tail_bytes)
            )
        else:
            login_hosts = parse_login_hosts(args.login_host)
            models = parse_multi_values(args.models)
            series = parse_multi_values(args.series)
            result = acquire_eval_logs(
                url=args.url,
                sheet_index=args.sheet,
                models=models,
                series=series,
                ts=args.ts,
                ts_to=args.ts_to,
                login_hosts=login_hosts,
                local_only=bool(args.local_only),
                force_remote=bool(args.remote_log),
                log_tail_bytes=int(args.log_tail_bytes),
                totp=args.totp,
                discover_only=bool(args.discover),
            )
    except AcquireError as exc:
        print("错误: {0}".format(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print("错误: {0}".format(exc), file=sys.stderr)
        return 2
    if result.get("discover"):
        return 0
    ok_n = sum(1 for i in result.get("items") or [] if i.get("ok"))
    print("拉取完成: ok={0} / total={1}".format(ok_n, len(result.get("items") or [])))
    return 0 if ok_n or not (result.get("items") or []) else 1


if __name__ == "__main__":
    sys.exit(main())
