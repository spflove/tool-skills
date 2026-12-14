#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书 eval 共同报错汇总（外层编排，不含报错类型识别）。

流程:
  读表/筛行 → classify_server_log_path(单 log 归类+指纹)
  → 按指纹跨模型聚合 → 拼 markdown → 写云盘

报错类型识别与归类只在 classify_server_log_errors；新增类型无需改本文件。

用法（推荐经 Skill 入口）:
  .claude/skills/errors-fingerprint-sum/run
  .claude/skills/errors-fingerprint-sum/run -sh 2
  .claude/skills/errors-fingerprint-sum/run -ms DeepSeek-R1 -ss qwen
  .claude/skills/errors-fingerprint-sum/run --ts 20251114_1013
  .claude/skills/errors-fingerprint-sum/run --ts 20251114_0000 --ts-to 20251114_2359
  .claude/skills/errors-fingerprint-sum/run --write-list
  .claude/skills/errors-fingerprint-sum/run -wr-l
  .claude/skills/errors-fingerprint-sum/run --ts 20261116_0110 --ts-to 20261117_0110 -wr-l --send-card

CLI 仅: -sh / --url / --folder / -ms / -ss / --ts / --ts-to / --send-card / --write-list / -wr-l
凭据: ~/.dcu_nodes_creds 的 feishu.app_id / app_secret；发卡片还需 user_open_id
      或环境变量 FEISHU_USER_OPEN_ID
本文件归属 Skill errors-fingerprint-sum；报错类型识别在同目录 classify_server_log_errors.py。

--write-list / -wr-l: 回写得分表（相对 log时间戳列）
  ts_col+3 → category
  ts_col+4 → one_line_snippet(root_snippet)（上限 220，与卡片一致）
"""
from __future__ import print_function

import argparse
import json
import mimetypes
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from classify_server_log_errors import (
        FAMILY_LABELS,
        classify_server_log_path,
    )
except ImportError:  # pragma: no cover - package-style fallback
    from .classify_server_log_errors import (  # type: ignore
        FAMILY_LABELS,
        classify_server_log_path,
    )

ssl._create_default_https_context = ssl._create_unverified_context

FEISHU_BASE = "https://open.feishu.cn/open-apis"
CREDS_FILE = os.path.expanduser("~/.dcu_nodes_creds")

DEFAULT_SCORE_URL = (
    "https://kcnm6g5dkw5p.feishu.cn/wiki/"
    "FTy6w31rRi2042kkD7BcTgeZnfp"
)
DEFAULT_FOLDER_URL = (
    "https://kcnm6g5dkw5p.feishu.cn/drive/folder/"
    "KxpFfR0SxlqH7AderQWcRonFnFc"
)
DEFAULT_SHEET_INDEX = 1
MIN_COMMON_MODELS = 2
# 相对 log时间戳列：+3 category，+4 关键报错（root_snippet 单行）
CATEGORY_COL_OFFSET = 3
KEY_ERROR_COL_OFFSET = 4
HEADER_CATEGORY = "category"
HEADER_KEY_ERROR = "关键报错"
KEY_ERROR_MAX_LEN = 220
_SHEET_WRITE_BATCH = 80

_WIKI_PATH_RE = re.compile(
    r"(?:feishu\.cn|larksuite\.com)/wiki/([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)
_SHEETS_PATH_RE = re.compile(
    r"(?:feishu\.cn|larksuite\.com)/sheets/([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)
_DRIVE_FOLDER_RE = re.compile(
    r"(?:feishu\.cn|larksuite\.com)/drive/folder/([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)
_SHEET_QUERY_RE = re.compile(r"[?&]sheet=([A-Za-z0-9_-]+)")
_FW_VER_RE = re.compile(
    r"(?i)^\s*(vllm|sglang)\s*[-_]?\s*([0-9]+(?:\.[0-9]+)*)"
)
_PAREN_RE = re.compile(r"[（(]([^）)]+)[）)]")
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


# ---------------------------------------------------------------------------
# HTTP / Feishu basics
# ---------------------------------------------------------------------------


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


def extract_folder_token(link_or_token):
    # type: (str) -> str
    raw = (link_or_token or "").strip()
    if not raw:
        raise ValueError("云盘文件夹链接不能为空")
    m = _DRIVE_FOLDER_RE.search(raw)
    if m:
        return m.group(1)
    if re.match(r"^[a-zA-Z0-9_-]+$", raw):
        return raw
    raise ValueError("无法从链接解析文件夹 token: {0}".format(link_or_token))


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


def as_plain_text(value):
    # type: (Any) -> str
    """写入值统一为纯文本字符串。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        text = ("{0:.10f}".format(value)).rstrip("0").rstrip(".")
        return text
    return str(value)


def set_ranges_plain_text_style(spreadsheet_token, ranges, access_token):
    # type: (str, List[str], str) -> None
    """批量设纯文本 formatter=@。"""
    uniq = []  # type: List[str]
    seen = set()  # type: set
    for r in ranges or []:
        key = (r or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        uniq.append(key)
    if not uniq:
        return
    url = "{0}/sheets/v2/spreadsheets/{1}/styles_batch_update".format(
        FEISHU_BASE, spreadsheet_token
    )
    for i in range(0, len(uniq), _SHEET_WRITE_BATCH):
        chunk = uniq[i : i + _SHEET_WRITE_BATCH]
        body = {
            "data": [
                {
                    "ranges": chunk,
                    "style": {"formatter": "@"},
                }
            ]
        }
        result = _http_request(
            "PUT",
            url,
            headers={"Authorization": "Bearer {0}".format(access_token)},
            body=body,
        )
        if result.get("code", -1) != 0:
            raise RuntimeError(
                "设置纯文本格式失败 code={0} msg={1}".format(
                    result.get("code"), result.get("msg")
                )
            )


def write_sheet_values_batch(spreadsheet_token, value_ranges, access_token):
    # type: (str, List[Dict[str, Any]], str) -> int
    """先设纯文本格式，再批量写入。返回写入 range 条数。"""
    if not value_ranges:
        return 0
    normalized = []  # type: List[Dict[str, Any]]
    ranges = []  # type: List[str]
    for item in value_ranges:
        rng = str(item.get("range") or "").strip()
        rows = item.get("values") or []
        new_rows = []
        for row in rows:
            new_rows.append([as_plain_text(c) for c in (row or [])])
        normalized.append({"range": rng, "values": new_rows})
        if rng:
            ranges.append(rng)

    set_ranges_plain_text_style(spreadsheet_token, ranges, access_token)

    url = "{0}/sheets/v2/spreadsheets/{1}/values_batch_update".format(
        FEISHU_BASE, spreadsheet_token
    )
    written = 0
    for i in range(0, len(normalized), _SHEET_WRITE_BATCH):
        chunk = normalized[i : i + _SHEET_WRITE_BATCH]
        result = _http_request(
            "POST",
            url,
            headers={"Authorization": "Bearer {0}".format(access_token)},
            body={"valueRanges": chunk},
        )
        if result.get("code", -1) != 0:
            raise RuntimeError(
                "批量写入表格失败 code={0} msg={1}".format(
                    result.get("code"), result.get("msg")
                )
            )
        written += len(chunk)
    return written


def list_drive_files(folder_token, access_token):
    # type: (str, str) -> List[dict]
    url = (
        "{0}/drive/v1/files?folder_token={1}&page_size=200".format(
            FEISHU_BASE, folder_token
        )
    )
    result = _http_request(
        "GET",
        url,
        headers={"Authorization": "Bearer {0}".format(access_token)},
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "列出云盘文件夹失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    return list((result.get("data") or {}).get("files") or [])


def create_drive_folder(parent_token, name, access_token):
    # type: (str, str, str) -> dict
    result = _http_request(
        "POST",
        "{0}/drive/v1/files/create_folder".format(FEISHU_BASE),
        headers={"Authorization": "Bearer {0}".format(access_token)},
        body={"name": name, "folder_token": parent_token},
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "创建文件夹失败 name={0!r} code={1} msg={2}".format(
                name, result.get("code"), result.get("msg")
            )
        )
    data = (result.get("data") or {}).get("token") or (result.get("data") or {})
    if isinstance(data, str):
        return {"token": data, "name": name, "type": "folder"}
    token = str((result.get("data") or {}).get("token") or "").strip()
    if not token:
        raise RuntimeError("创建文件夹成功但未返回 token: {0}".format(result))
    return {"token": token, "name": name, "type": "folder"}


def ensure_child_folder(parent_token, name, access_token):
    # type: (str, str, str) -> Tuple[str, bool]
    """返回 (folder_token, created)。同名文件夹存在则复用。"""
    want = (name or "").strip()
    if not want:
        raise ValueError("文件夹名不能为空")
    for f in list_drive_files(parent_token, access_token):
        if str(f.get("type") or "") != "folder":
            continue
        if str(f.get("name") or "").strip() == want:
            token = str(f.get("token") or "").strip()
            if token:
                return token, False
    created = create_drive_folder(parent_token, want, access_token)
    return str(created["token"]), True


def _encode_multipart(fields, files):
    # type: (Dict[str, str], Dict[str, Tuple[str, bytes, str]]) -> Tuple[bytes, str]
    boundary = "----SumCommonErrors{0}".format(int(time.time() * 1000))
    lines = []  # type: List[bytes]
    for key, value in fields.items():
        lines.append("--{0}".format(boundary).encode("utf-8"))
        lines.append(
            'Content-Disposition: form-data; name="{0}"'.format(key).encode("utf-8")
        )
        lines.append(b"")
        lines.append(str(value).encode("utf-8"))
    for key, (filename, content, content_type) in files.items():
        lines.append("--{0}".format(boundary).encode("utf-8"))
        lines.append(
            (
                'Content-Disposition: form-data; name="{0}"; filename="{1}"'
            ).format(key, filename).encode("utf-8")
        )
        lines.append(
            "Content-Type: {0}".format(content_type).encode("utf-8")
        )
        lines.append(b"")
        lines.append(content)
    lines.append("--{0}--".format(boundary).encode("utf-8"))
    lines.append(b"")
    body = b"\r\n".join(lines)
    content_type = "multipart/form-data; boundary={0}".format(boundary)
    return body, content_type


def upload_md_for_import(md_bytes, file_name, access_token):
    # type: (bytes, str, str) -> str
    """上传 markdown 素材，返回 file_token。"""
    extra = json.dumps(
        {"obj_type": "docx", "file_extension": "md"},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    fields = {
        "file_name": file_name if file_name.endswith(".md") else file_name + ".md",
        "parent_type": "ccm_import_open",
        "size": str(len(md_bytes)),
        "extra": extra,
    }
    mime = mimetypes.guess_type("x.md")[0] or "text/markdown"
    body, content_type = _encode_multipart(
        fields,
        {"file": (fields["file_name"], md_bytes, mime)},
    )
    result = _http_request(
        "POST",
        "{0}/drive/v1/medias/upload_all".format(FEISHU_BASE),
        headers={
            "Authorization": "Bearer {0}".format(access_token),
            "Content-Type": content_type,
        },
        raw_body=body,
        timeout=60,
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "上传 markdown 失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    file_token = str(((result.get("data") or {}).get("file_token")) or "").strip()
    if not file_token:
        raise RuntimeError("上传 markdown 未返回 file_token: {0}".format(result))
    return file_token


def create_import_task(file_token, folder_token, doc_name, access_token):
    # type: (str, str, str, str) -> str
    result = _http_request(
        "POST",
        "{0}/drive/v1/import_tasks".format(FEISHU_BASE),
        headers={"Authorization": "Bearer {0}".format(access_token)},
        body={
            "file_extension": "md",
            "file_token": file_token,
            "type": "docx",
            "file_name": doc_name,
            "point": {"mount_type": 1, "mount_key": folder_token},
        },
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "创建导入任务失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    ticket = str(((result.get("data") or {}).get("ticket")) or "").strip()
    if not ticket:
        raise RuntimeError("导入任务未返回 ticket: {0}".format(result))
    return ticket


def poll_import_task(ticket, access_token, timeout_sec=120):
    # type: (str, str, int) -> dict
    deadline = time.time() + max(10, int(timeout_sec))
    last = {}  # type: dict
    while time.time() < deadline:
        result = _http_request(
            "GET",
            "{0}/drive/v1/import_tasks/{1}".format(FEISHU_BASE, ticket),
            headers={"Authorization": "Bearer {0}".format(access_token)},
        )
        if result.get("code", -1) != 0:
            raise RuntimeError(
                "查询导入任务失败 code={0} msg={1}".format(
                    result.get("code"), result.get("msg")
                )
            )
        last = (result.get("data") or {}).get("result") or {}
        # job_status: 0 成功；1 初始化；2 处理中；3 失败...
        status = last.get("job_status")
        if status == 0:
            return last
        if status not in (None, 1, 2):
            raise RuntimeError(
                "导入失败 job_status={0} msg={1}".format(
                    status, last.get("job_error_msg") or last
                )
            )
        time.sleep(1.5)
    raise RuntimeError("导入超时 ticket={0} last={1}".format(ticket, last))


def import_markdown_docx(md_text, folder_token, doc_name, access_token):
    # type: (str, str, str, str) -> dict
    md_bytes = md_text.encode("utf-8")
    upload_name = doc_name if doc_name.endswith(".md") else doc_name + ".md"
    file_token = upload_md_for_import(md_bytes, upload_name, access_token)
    ticket = create_import_task(file_token, folder_token, doc_name, access_token)
    result = poll_import_task(ticket, access_token)
    return result


# ---------------------------------------------------------------------------
# Sheet meta / rows / filters
# ---------------------------------------------------------------------------


def cell_text(row, idx):
    # type: (Sequence[Any], int) -> str
    if idx < 0 or idx >= len(row):
        return ""
    val = row[idx]
    if val is None:
        return ""
    return str(val).strip()


def parse_framework_version(sheet_title):
    # type: (str) -> Tuple[str, str]
    text = (sheet_title or "").strip()
    compact = re.sub(r"\s+", "", text)
    m = _FW_VER_RE.match(compact) or _FW_VER_RE.match(text)
    if not m:
        raise RuntimeError(
            "无法从子表名解析框架/版本: {0!r}（期望如 vllm0.28.1 / sglang0.5.18）".format(
                sheet_title
            )
        )
    return m.group(1).lower(), m.group(2)


def extract_image_time(sheet_title):
    # type: (str) -> str
    """取括号内文本，多段用 - 连接。"""
    text = sheet_title or ""
    parts = []  # type: List[str]
    for m in _PAREN_RE.finditer(text):
        inner = m.group(1).strip()
        inner = re.sub(r"[\s|｜,，;；]+", "-", inner)
        inner = re.sub(r"-+", "-", inner).strip("-")
        if inner:
            parts.append(inner)
    if parts:
        return "-".join(parts)
    # 兜底：找 3~4 位数字
    m2 = re.search(r"(\d{3,4}(?:\s*[-–]\s*\d{3,4})?)", text)
    return re.sub(r"\s+", "", m2.group(1)) if m2 else "unknown"


def framework_folder_name(framework):
    # type: (str) -> str
    fw = (framework or "").lower()
    if fw == "vllm":
        return "Vllm框架"
    if fw == "sglang":
        return "Sglang框架"
    return "{0}框架".format(fw.capitalize())


def version_folder_name(framework, version):
    # type: (str, str) -> str
    return "{0}_{1}".format(framework.lower(), version)


def doc_file_name(framework, version, image_time, run_dt):
    # type: (str, str, str, datetime) -> str
    run_ts = run_dt.strftime("%Y%m%d_%H%M%S")
    return "报错汇总_{0}_{1}_{2}_{3}".format(
        framework.lower(), version, image_time or "unknown", run_ts
    )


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
    """解析 YYYYMMDD_HHMM / YYYYMMDD_HHMMSS → int YYYYMMDDHHMMSS。"""
    text = (raw or "").strip()
    if not text:
        return None
    m = _TS_SEC_RE.match(text)
    if m:
        return int(m.group(1) + m.group(2))
    m = _TS_MIN_RE.match(text)
    if m:
        return int(m.group(1) + m.group(2) + default_sec)
    # 宽松：从文本抽
    m2 = _TS_FULL_RE.search(text)
    if m2:
        return int(m2.group(1) + m2.group(2))
    m3 = re.search(r"(\d{8})_(\d{4})\b", text)
    if m3:
        return int(m3.group(1) + m3.group(2) + default_sec)
    raise ValueError(
        "时间格式无效: {0!r}（期望 YYYYMMDD_HHMM 或 YYYYMMDD_HHMMSS）".format(raw)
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


def resolve_category_write_cols(log_ts_col):
    # type: (Optional[int]) -> Tuple[int, int]
    """相对 log时间戳：+3 category，+4 关键报错。"""
    if log_ts_col is None:
        raise RuntimeError(
            "未定位 log时间戳列，无法回写 category / 关键报错（需要 --write-list / -wr-l）"
        )
    ts = int(log_ts_col)
    return ts + int(CATEGORY_COL_OFFSET), ts + int(KEY_ERROR_COL_OFFSET)


def build_classify_sheet_writes(sheet_id, values, log_ts_col, row_results):
    # type: (str, List[List], Optional[int], List[Tuple[dict, dict]]) -> Tuple[List[Dict[str, Any]], int, int]
    """构造回写 ranges：表头（若空）+ 各成功 classify 行的 category / 关键报错。"""
    cat_col, key_col = resolve_category_write_cols(log_ts_col)
    cat_letter = col_letter(cat_col)
    key_letter = col_letter(key_col)
    value_ranges = []  # type: List[Dict[str, Any]]

    header = values[0] if values else []
    header_cat = cell_text(header, cat_col).strip()
    header_key = cell_text(header, key_col).strip()
    if not header_cat or not header_key:
        value_ranges.append(
            {
                "range": "{0}!{1}1:{2}1".format(sheet_id, cat_letter, key_letter),
                "values": [
                    [
                        header_cat or HEADER_CATEGORY,
                        header_key or HEADER_KEY_ERROR,
                    ]
                ],
            }
        )

    for row, cls in row_results or []:
        row_idx = int(row.get("row_idx") or 0)
        if row_idx <= 0:
            continue
        category = str(cls.get("category") or "").strip()
        key_err = one_line_snippet(
            cls.get("root_snippet") or "", max_len=KEY_ERROR_MAX_LEN
        )
        value_ranges.append(
            {
                "range": "{0}!{1}{2}:{3}{2}".format(
                    sheet_id, cat_letter, row_idx, key_letter
                ),
                "values": [[category, key_err]],
            }
        )
    return value_ranges, cat_col, key_col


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


# ---------------------------------------------------------------------------
# 调 classify（单 log）→ 按指纹跨模型聚合（本模块职责）
# ---------------------------------------------------------------------------


def classify_row(row):
    # type: (dict) -> dict
    """对表行对应 log 调用 classify；表侧 model/node 覆盖 log 内 meta。

    返回 classify_server_log_path 的结果 dict（含 ok/error/category/fingerprint...）。
    """
    log_path = row.get("log_path") or ""
    cls = classify_server_log_path(log_path)
    if not cls.get("ok"):
        return cls
    meta = dict(cls.get("meta") or {})
    sheet_model = (row.get("model") or "").strip()
    sheet_node = (row.get("node") or "").strip()
    if sheet_model:
        meta["model"] = sheet_model
    if sheet_node:
        meta["node"] = sheet_node
    cls["meta"] = meta
    return cls


def aggregate_by_fingerprint(row_results, min_models=None, include_unknown=False):
    # type: (List[Tuple[dict, dict]], Optional[int], bool) -> List[dict]
    """按 fingerprint 聚合。

    row_results: [(row, classification), ...]
    min_models: 至少涉及几个不同模型才保留；默认 MIN_COMMON_MODELS。
      指纹详情应传 1（含单模型）；共同组统计再按 models>=2 过滤。
    include_unknown: 是否纳入 category=unknown（根因/指纹全量时 True）。
    """
    need = int(MIN_COMMON_MODELS if min_models is None else min_models)
    by_fp = defaultdict(lambda: {
        "fingerprint": "",
        "signature": "",
        "full_text": "",
        "preview": "",
        "category": "",
        "category_label": "",
        "stage": "",
        "family": "",
        "root_snippet": "",
        "models": [],
        "entries": [],
    })  # type: Dict[str, dict]

    for row, cls in row_results or []:
        if not cls or not cls.get("ok"):
            continue
        cat = str(cls.get("category") or "") or "unknown"
        fp = str(cls.get("fingerprint") or "")
        if not fp:
            continue
        if cat == "unknown" and not include_unknown:
            continue
        model = (row.get("model") or "").strip() or "(unknown)"
        bucket = by_fp[fp]
        bucket["fingerprint"] = fp
        if not bucket["signature"]:
            bucket["signature"] = cls.get("signature") or fp
            bucket["full_text"] = cls.get("full_text") or cls.get("preview") or ""
            bucket["preview"] = cls.get("preview") or ""
            bucket["category"] = cat
            bucket["category_label"] = cls.get("category_label") or ""
            bucket["stage"] = cls.get("stage") or ""
            bucket["family"] = cls.get("family") or ""
            bucket["root_snippet"] = cls.get("root_snippet") or ""
        if model not in bucket["models"]:
            bucket["models"].append(model)
        bucket["entries"].append(
            {
                "model": model,
                "node": row.get("node") or "",
                "log_path": row.get("log_path") or "",
                "keyword": row.get("keyword") or "",
                "row_idx": row.get("row_idx"),
                "category": cat,
                "stage": cls.get("stage") or "",
                "root_snippet": cls.get("root_snippet") or "",
            }
        )

    groups = [b for b in by_fp.values() if len(b["models"]) >= need]
    groups.sort(key=lambda g: (-len(g["models"]), g.get("signature") or ""))
    return groups


def summarize_by_field(
    classifications,
    field,
    min_count=None,
    min_models=None,
    include_unknown=None,
):
    # type: (Sequence[dict], str, Optional[int], Optional[int], Optional[bool]) -> List[dict]
    """按 category / family 粗统计。

    min_models: 按去重模型数过滤（category 共同根因用 >=2）
    min_count: 按行次数过滤；与 min_models 都未传时默认 count>=MIN_COMMON_MODELS
    include_unknown: 是否纳入 unknown；默认仅当门槛为 1 时纳入
    """
    buckets = defaultdict(lambda: {
        "key": "",
        "label": "",
        "count": 0,
        "models": [],
        "nodes": [],
        "samples": [],
    })  # type: Dict[str, dict]

    if include_unknown is None:
        keep_unknown = (
            (min_models is not None and int(min_models) <= 1)
            or (min_models is None and min_count is not None and int(min_count) <= 1)
        )
    else:
        keep_unknown = bool(include_unknown)

    for cls in classifications or []:
        if not cls or not cls.get("ok"):
            continue
        key = str(cls.get(field) or "unknown")
        if key == "unknown" and not keep_unknown:
            continue
        b = buckets[key]
        b["key"] = key
        if field == "family":
            b["label"] = FAMILY_LABELS.get(key, key)
        else:
            b["label"] = cls.get("category_label") or key
        b["count"] += 1
        meta = cls.get("meta") or {}
        model = (meta.get("model") or "").strip()
        node = (meta.get("node") or "").strip()
        if model and model not in b["models"]:
            b["models"].append(model)
        if node and node not in b["nodes"]:
            b["nodes"].append(node)
        snip = (cls.get("root_snippet") or "").strip()
        if snip and len(b["samples"]) < 3:
            b["samples"].append(snip[:300])

    groups = list(buckets.values())
    if min_models is not None:
        need_m = int(min_models)
        groups = [b for b in groups if len(b.get("models") or []) >= need_m]
    elif min_count is not None:
        need_c = int(min_count)
        groups = [b for b in groups if int(b.get("count") or 0) >= need_c]
    else:
        need_c = int(MIN_COMMON_MODELS)
        groups = [b for b in groups if int(b.get("count") or 0) >= need_c]
    groups.sort(key=lambda g: (-int(g["count"]), g["key"]))
    return groups


# 兼容旧名
def aggregate_common(row_results):
    # type: (List[Tuple[dict, dict]]) -> List[dict]
    return aggregate_by_fingerprint(row_results)


def analyze_log_row(row):
    # type: (dict) -> dict
    """兼容旧调用：返回 {ok, error, classification}。"""
    cls = classify_row(row)
    return {
        "ok": bool(cls.get("ok")),
        "error": cls.get("error") or "",
        "classification": cls,
    }


# ---------------------------------------------------------------------------
# Report summary（卡片同源）+ Markdown（摘要 / 详情）
# ---------------------------------------------------------------------------


def model_log_pairs(group):
    # type: (dict) -> List[Tuple[str, str]]
    """指纹组内按模型保序去重，返回 [(model, log_path), ...]。"""
    pairs = []  # type: List[Tuple[str, str]]
    seen = set()  # type: set
    for ent in group.get("entries") or []:
        model = (ent.get("model") or "").strip() or "(unknown)"
        if model in seen:
            continue
        seen.add(model)
        pairs.append((model, (ent.get("log_path") or "").strip()))
    if pairs:
        return pairs
    for model in group.get("models") or []:
        pairs.append(((model or "").strip() or "(unknown)", ""))
    return pairs


def card_doc_title(doc_name):
    # type: (str) -> str
    """云盘文档名 → 卡片标题后缀。

    例: 报错汇总_vllm_0.28.1_1114-1013_20261119_151551
      → vllm_0.28.1_1114-1013_20261119_151551
    """
    name = (doc_name or "").strip()
    if name.endswith(".md"):
        name = name[:-3]
    prefix = "报错汇总_"
    if name.startswith(prefix):
        name = name[len(prefix):]
    return name


def one_line_snippet(text, max_len=None):
    # type: (str, Optional[int]) -> str
    """关键报错压成单行，供根因一览/卡片/表格回写（默认上限 KEY_ERROR_MAX_LEN）。"""
    if max_len is None:
        max_len = KEY_ERROR_MAX_LEN
    snip = re.sub(r"\s+", " ", (text or "").strip())
    if not snip:
        return ""
    if max_len > 0 and len(snip) > max_len:
        return snip[: max_len - 3] + "..."
    return snip


def _category_overview_items(category_groups):
    # type: (Optional[Sequence[dict]]) -> List[dict]
    """共同 category → 根因一览条目（含关键报错一行）。"""
    items = []  # type: List[dict]
    for g in category_groups or []:
        samples = list(g.get("samples") or [])
        key_err = ""
        if samples:
            key_err = one_line_snippet(samples[0])
        elif g.get("key_error"):
            key_err = one_line_snippet(g.get("key_error") or "")
        items.append(
            {
                "key": g.get("key") or "",
                "label": g.get("label") or g.get("key") or "",
                "count": int(g.get("count") or 0),
                "models": list(g.get("models") or []),
                "key_error": key_err,
                "samples": samples[:1],
            }
        )
    return items


def build_report_summary(
    framework,
    version,
    image_time,
    sheet_title,
    sheet_index,
    filters_desc,
    kept_rows,
    fail_rows,
    groups,
    run_dt,
    family_groups=None,
    category_groups=None,
    doc_url="",
    doc_name="",
):
    # type: (...) -> dict
    """结构化摘要：后续飞书卡片与文档头部共用。

    根因一览 = 全部已读 log 的 category 归类摘要（含单模型 / unknown）。
    groups 参数保留兼容，不再作为归类计数来源。
    """
    _ = groups
    _ = family_groups
    categories = _category_overview_items(category_groups)
    return {
        "title": "报错汇总",
        "meta": {
            "framework": framework or "",
            "version": version or "",
            "image_time": image_time or "",
            "sheet_title": sheet_title or "",
            "sheet_index": int(sheet_index or 0),
            "filters": filters_desc or "无",
            "kept_rows": int(kept_rows or 0),
            "fail_rows": int(fail_rows or 0),
            "common_group_count": len(categories),
            "run_at": run_dt.strftime("%Y-%m-%d %H:%M:%S"),
        },
        "categories": categories,
        # 兼容旧字段：卡片/调用方若仍读 families，等同 categories
        "families": categories,
        "doc_url": (doc_url or "").strip(),
        "doc_name": (doc_name or "").strip(),
    }


def render_summary_markdown(summary):
    # type: (dict) -> str
    """文档头部 meta（根因一览在详情区，避免重复）。"""
    summary = summary or {}
    meta = summary.get("meta") or {}
    kept = int(meta.get("kept_rows") or 0)
    fail = int(meta.get("fail_rows") or 0)
    read_ok = max(0, kept - fail)
    lines = []  # type: List[str]
    lines.append("# {0}".format(summary.get("title") or "报错汇总"))
    lines.append("")
    lines.append(
        "- **框架:** {0}  **版本:** {1}  **镜像:** {2}".format(
            meta.get("framework") or "-",
            meta.get("version") or "-",
            meta.get("image_time") or "-",
        )
    )
    lines.append(
        "- 子表: `{0}` (index={1})".format(
            meta.get("sheet_title") or "-", meta.get("sheet_index") or 0
        )
    )
    lines.append("- 执行时间: `{0}`".format(meta.get("run_at") or "-"))
    lines.append(
        "- **报错模型(行):** {0}  **读取log:** {1}  **筛选:** {2}".format(
            kept, read_ok, meta.get("filters") or "无"
        )
    )
    lines.append(
        "- **报错归类:** {0}".format(meta.get("common_group_count") or 0)
    )
    doc_url = (summary.get("doc_url") or "").strip()
    if doc_url:
        lines.append("- 文档: {0}".format(doc_url))
    lines.append("")
    return "\n".join(lines)


def render_root_cause_overview(category_groups):
    # type: (Optional[Sequence[dict]]) -> str
    """根因一览：全部已读 log 的 category 归类摘要（模型 + 关键报错）。"""
    lines = []  # type: List[str]
    lines.append("## 根因一览")
    lines.append("")
    items = _category_overview_items(category_groups)
    if not items:
        lines.append("> 无已读 log 的 category 归类。")
        lines.append("")
        return "\n".join(lines)
    for i, g in enumerate(items, 1):
        lines.append(
            "{0}. **{1}** — {2} 次 / {3} 个模型".format(
                i,
                g.get("label") or g.get("key") or "-",
                g.get("count") or 0,
                len(g.get("models") or []),
            )
        )
        if g.get("key"):
            lines.append("   - category: {0}".format(g["key"]))
        if g.get("models"):
            lines.append(
                "   - 模型: " + ", ".join(str(m) for m in g["models"])
            )
        key_err = one_line_snippet(g.get("key_error") or "")
        if key_err:
            lines.append("   - **关键报错:** {0}".format(key_err))
        lines.append("")
    return "\n".join(lines)


def render_detail_markdown(category_groups, groups):
    # type: (Optional[Sequence[dict]], Sequence[dict]) -> str
    """文档详情：根因一览(全量 category 摘要) + 指纹报错(共性+单模型详情)。"""
    lines = []  # type: List[str]
    lines.append(render_root_cause_overview(category_groups).rstrip())
    lines.append("")

    lines.append("## 指纹报错（共性 + 单模型详情）")
    lines.append("")
    if not groups:
        lines.append("> 无指纹报错。")
        lines.append("")
        return "\n".join(lines)

    for i, g in enumerate(groups, 1):
        n_models = len(model_log_pairs(g))
        common_tag = "共性" if n_models >= MIN_COMMON_MODELS else "单模型"
        lines.append(
            "### {0}. [{1}] {2}".format(
                i,
                common_tag,
                (g.get("signature") or g.get("category_label") or "报错").rstrip(),
            )
        )
        lines.append("")
        lines.append(
            "- category: `{0}` / stage: `{1}` / family: `{2}`".format(
                g.get("category") or "-",
                g.get("stage") or "-",
                g.get("family") or "-",
            )
        )
        lines.append("- fingerprint: `{0}`".format(g.get("fingerprint") or "-"))
        pairs = model_log_pairs(g)
        lines.append("- 模型个数: {0}".format(len(pairs)))
        lines.append("- 模型与日志:")
        for model, log_path in pairs:
            lines.append(
                "  - {0}: {1}".format(model, log_path or "-")
            )
        lines.append("")
        lines.append("**报错信息**:")
        lines.append("")
        lines.append("```")
        full = (g.get("full_text") or g.get("root_snippet") or "").rstrip()
        lines.append(full)
        lines.append("```")
        lines.append("")
    return "\n".join(lines)


def build_markdown(
    framework,
    version,
    image_time,
    sheet_title,
    sheet_index,
    filters_desc,
    total_rows,
    kept_rows,
    fail_rows,
    groups,
    run_dt,
    category_groups=None,
    family_groups=None,
    doc_url="",
    summary=None,
):
    # type: (...) -> str
    """摘要（卡片同源）+ 详情；total_rows 保留兼容，正文不再展示。"""
    _ = total_rows
    if summary is None:
        summary = build_report_summary(
            framework=framework,
            version=version,
            image_time=image_time,
            sheet_title=sheet_title,
            sheet_index=sheet_index,
            filters_desc=filters_desc,
            kept_rows=kept_rows,
            fail_rows=fail_rows,
            groups=groups,
            run_dt=run_dt,
            family_groups=family_groups,
            category_groups=category_groups,
            doc_url=doc_url,
        )
    elif doc_url and not summary.get("doc_url"):
        summary = dict(summary)
        summary["doc_url"] = doc_url
    top = render_summary_markdown(summary).rstrip()
    detail = render_detail_markdown(category_groups, groups).rstrip()
    return top + "\n\n---\n\n" + detail + "\n"


def build_feishu_card(summary):
    # type: (dict) -> dict
    """interactive 卡片：报错汇总 meta + category 根因一览 + 文档按钮。"""
    summary = summary or {}
    meta = summary.get("meta") or {}
    fw = meta.get("framework") or "-"
    ver = meta.get("version") or "-"
    image = meta.get("image_time") or "-"
    kept = int(meta.get("kept_rows") or 0)
    fail = int(meta.get("fail_rows") or 0)
    read_ok = max(0, kept - fail)
    filters = meta.get("filters") or "无"
    doc_label = card_doc_title(summary.get("doc_name") or "")
    if not doc_label:
        # 无文档名时回退：framework_version_image_time
        parts = [
            (meta.get("framework") or "").lower(),
            meta.get("version") or "",
            meta.get("image_time") or "",
        ]
        doc_label = "_".join(p for p in parts if p) or "-"
    title = "报错汇总 · {0}".format(doc_label)
    # 三行摘要：框架/版本/镜像；报错模型+读取log+筛选；报错归类(=根因一览 category 数)
    summary_md = "\n".join(
        [
            "**框架:** {0}  **版本:** {1}  **镜像:** {2}".format(fw, ver, image),
            "**报错模型(行):** {0}  **读取log:** {1}  **筛选:** {2}".format(
                kept, read_ok, filters
            ),
            "**报错归类:** {0}".format(meta.get("common_group_count") or 0),
        ]
    )
    root_lines = ["**根因一览:**"]
    categories = summary.get("categories") or summary.get("families") or []
    if not categories:
        root_lines.append("无已读 log 的 category 归类")
    else:
        for i, g in enumerate(categories, 1):
            models = g.get("models") or []
            root_lines.append(
                "{0}. {1} — **{2}** 次 / **{3}** 个模型".format(
                    i,
                    g.get("label") or g.get("key") or "-",
                    g.get("count") or 0,
                    len(models),
                )
            )
            if g.get("key"):
                root_lines.append("   - category: {0}".format(g["key"]))
            if models:
                shown = models[:8]
                extra = len(models) - len(shown)
                model_txt = ", ".join(str(m) for m in shown)
                if extra > 0:
                    model_txt += " 等{0}个".format(len(models))
                root_lines.append("   - **模型:** {0}".format(model_txt))
            key_err = one_line_snippet(
                g.get("key_error")
                or ((g.get("samples") or [""])[0] if g.get("samples") else ""),
                max_len=180,
            )
            if key_err:
                root_lines.append("   - **关键报错:** {0}".format(key_err))
    elements = [
        {"tag": "markdown", "content": summary_md},
        {"tag": "hr"},
        {"tag": "markdown", "content": "\n".join(root_lines)},
    ]
    doc_url = (summary.get("doc_url") or "").strip()
    if doc_url:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {
                            "tag": "plain_text",
                            "content": "详细汇总报告",
                        },
                        "type": "primary",
                        "url": doc_url,
                    }
                ],
            }
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "orange",
        },
        "elements": elements,
    }


def send_feishu_card(card, access_token, receive_id, receive_id_type="open_id"):
    # type: (dict, str, str, str) -> dict
    """发送 interactive 卡片到 open_id / chat_id。"""
    rid = (receive_id or "").strip()
    if not rid:
        raise RuntimeError(
            "发送飞书卡片需要 user_open_id（creds.feishu.user_open_id "
            "或环境变量 FEISHU_USER_OPEN_ID）"
        )
    url = "{0}/im/v1/messages?receive_id_type={1}".format(
        FEISHU_BASE, receive_id_type or "open_id"
    )
    body = {
        "receive_id": rid,
        "msg_type": "interactive",
        "content": json.dumps(card, ensure_ascii=False),
    }
    result = _http_request(
        "POST",
        url,
        headers={"Authorization": "Bearer {0}".format(access_token)},
        body=body,
        timeout=60,
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "发送飞书卡片失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    return result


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
# Main
# ---------------------------------------------------------------------------


def build_arg_parser():
    # type: () -> argparse.ArgumentParser
    p = argparse.ArgumentParser(
        description=(
            "飞书共同报错汇总：读表 → classify 单 log → 按指纹跨模型聚合 → 写云盘"
        )
    )
    p.add_argument(
        "-sh",
        "--sheet",
        type=int,
        default=DEFAULT_SHEET_INDEX,
        help="子表序号，默认 1",
    )
    p.add_argument(
        "--url",
        default=DEFAULT_SCORE_URL,
        help="飞书 wiki/表格链接",
    )
    p.add_argument(
        "--folder",
        default=DEFAULT_FOLDER_URL,
        help="云盘根目录链接",
    )
    p.add_argument(
        "-ms",
        "--models",
        action="append",
        default=None,
        help="按模型筛选（可重复/逗号分隔）",
    )
    p.add_argument(
        "-ss",
        "--series",
        action="append",
        default=None,
        help="按系列筛选（可重复/逗号分隔）",
    )
    p.add_argument(
        "--ts",
        default=None,
        help="时间起点 YYYYMMDD_HHMM 或 YYYYMMDD_HHMMSS（缺秒=00）；到现在",
    )
    p.add_argument(
        "--ts-to",
        default=None,
        help="时间终点 YYYYMMDD_HHMM 或 YYYYMMDD_HHMMSS（缺秒=59）",
    )
    p.add_argument(
        "--send-card",
        action="store_true",
        help="导入云盘后，向 feishu.user_open_id（或 FEISHU_USER_OPEN_ID）发送报错汇总卡片",
    )
    p.add_argument(
        "-wr-l",
        "--write-list",
        action="store_true",
        help=(
            "回写得分表：log时间戳列+3=category，+4=关键报错"
            "（root_snippet 单行，上限 {0}）".format(KEY_ERROR_MAX_LEN)
        ),
    )
    return p


def main(argv=None):
    # type: (Optional[Sequence[str]]) -> int
    args = build_arg_parser().parse_args(argv)
    run_dt = datetime.now()

    models = parse_multi_values(args.models)
    series = parse_multi_values(args.series)

    ts_from = None  # type: Optional[int]
    ts_to = None  # type: Optional[int]
    try:
        if args.ts:
            ts_from = parse_filter_ts(args.ts, "00")
            # 只传 --ts：上界为现在
            if not args.ts_to:
                ts_to = now_ts_int()
        if args.ts_to:
            ts_to = parse_filter_ts(args.ts_to, "59")
    except ValueError as exc:
        print("错误: {0}".format(exc), file=sys.stderr)
        return 2

    if ts_from is not None and ts_to is not None and ts_from > ts_to:
        print("错误: --ts 大于 --ts-to", file=sys.stderr)
        return 2

    print("加载飞书凭据: {0}".format(CREDS_FILE))
    creds = load_feishu_creds()
    token = get_feishu_token(creds["app_id"], creds["app_secret"])

    url = (args.url or DEFAULT_SCORE_URL).strip()
    spreadsheet_token = resolve_spreadsheet_token(url, token)
    sheet_id, sheet_title = resolve_sheet_id_and_title(
        spreadsheet_token, token, int(args.sheet), url
    )
    print("表格 token={0}".format(spreadsheet_token))
    print("子表 index={0} id={1} title={2!r}".format(args.sheet, sheet_id, sheet_title))

    try:
        framework, version = parse_framework_version(sheet_title)
    except RuntimeError as exc:
        print("错误: {0}".format(exc), file=sys.stderr)
        return 2
    image_time = extract_image_time(sheet_title)
    print("框架={0} 版本={1} 镜像时间={2}".format(framework, version, image_time))

    values = fetch_sheet_range(spreadsheet_token, sheet_id, token)
    all_rows, log_ts_col = load_error_rows(values)
    kept = filter_rows(all_rows, models, series, ts_from, ts_to)
    filt_desc = filters_description(models, series, ts_from, ts_to)
    print(
        "有效报错行 {0}，筛选后 {1}（{2}）".format(
            len(all_rows), len(kept), filt_desc or "无筛选"
        )
    )

    row_results = []  # type: List[Tuple[dict, dict]]
    classifications = []  # type: List[dict]
    fail_n = 0
    for row in kept:
        cls = classify_row(row)
        if not cls.get("ok"):
            fail_n += 1
            print(
                "  ! 跳过 row={0} model={1}: {2}".format(
                    row.get("row_idx"), row.get("model"), cls.get("error")
                )
            )
            continue
        print(
            "  + row={0} model={1} category={2} fingerprint={3}".format(
                row.get("row_idx"),
                row.get("model"),
                cls.get("category") or "-",
                cls.get("fingerprint") or "-",
            )
        )
        row_results.append((row, cls))
        classifications.append(cls)

    if args.write_list:
        try:
            writes, cat_col, key_col = build_classify_sheet_writes(
                sheet_id, values, log_ts_col, row_results
            )
            n = write_sheet_values_batch(spreadsheet_token, writes, token)
            print(
                "回写得分表: {0}+3={1}(category) / +4={2}(关键报错) ranges={3}".format(
                    col_letter(log_ts_col) if log_ts_col is not None else "?",
                    col_letter(cat_col),
                    col_letter(key_col),
                    n,
                )
            )
        except RuntimeError as exc:
            print("错误: {0}".format(exc), file=sys.stderr)
            return 2

    # 根因一览(category)：覆盖全部读成功 log（含单模型 / unknown）
    category_groups = summarize_by_field(
        classifications,
        "category",
        min_count=1,
        include_unknown=True,
    )
    # family 仅调试统计，不再进文档根因一览
    family_groups = summarize_by_field(
        classifications, "family", min_count=1, include_unknown=True
    )
    # 指纹报错：共性(≥2模型) + 单模型详情，含 unknown
    groups = aggregate_by_fingerprint(
        row_results, min_models=1, include_unknown=True
    )
    groups_common = [
        g
        for g in groups
        if len(g.get("models") or []) >= MIN_COMMON_MODELS
    ]
    print(
        "根因一览 category={0} / family={1}".format(
            len(category_groups), len(family_groups)
        )
    )
    print(
        "指纹组: 全部 {0} / 共性(≥2模型) {1}".format(
            len(groups), len(groups_common)
        )
    )

    summary = build_report_summary(
        framework=framework,
        version=version,
        image_time=image_time,
        sheet_title=sheet_title,
        sheet_index=int(args.sheet),
        filters_desc=filt_desc,
        kept_rows=len(kept),
        fail_rows=fail_n,
        groups=groups_common,
        run_dt=run_dt,
        family_groups=family_groups,
        category_groups=category_groups,
    )
    md = build_markdown(
        framework=framework,
        version=version,
        image_time=image_time,
        sheet_title=sheet_title,
        sheet_index=int(args.sheet),
        filters_desc=filt_desc,
        total_rows=len(all_rows),
        kept_rows=len(kept),
        fail_rows=fail_n,
        groups=groups,
        run_dt=run_dt,
        category_groups=category_groups,
        family_groups=family_groups,
        summary=summary,
    )

    root_folder = extract_folder_token(args.folder or DEFAULT_FOLDER_URL)
    fw_folder_name = framework_folder_name(framework)
    ver_folder_name = version_folder_name(framework, version)
    doc_name = doc_file_name(framework, version, image_time, run_dt)

    print("云盘根目录: {0}".format(root_folder))
    fw_token, fw_created = ensure_child_folder(root_folder, fw_folder_name, token)
    print(
        "框架文件夹: {0} ({1})".format(
            fw_folder_name, "新建" if fw_created else "已存在"
        )
    )
    ver_token, ver_created = ensure_child_folder(fw_token, ver_folder_name, token)
    print(
        "版本文件夹: {0} ({1})".format(
            ver_folder_name, "新建" if ver_created else "已存在"
        )
    )
    print("导入文档: {0}".format(doc_name))

    result = import_markdown_docx(md, ver_token, doc_name, token)
    token_out = str(result.get("token") or "").strip()
    url_out = str(result.get("url") or "").strip()
    if not url_out and token_out:
        url_out = "https://kcnm6g5dkw5p.feishu.cn/docx/{0}".format(token_out)
    print("导入完成 job_status={0}".format(result.get("job_status")))
    if url_out:
        print("文档链接: {0}".format(url_out))
    elif token_out:
        print("文档 token: {0}".format(token_out))
    else:
        print("导入结果: {0}".format(result))

    if args.send_card:
        summary["doc_name"] = doc_name
        if url_out:
            summary["doc_url"] = url_out
        receive_id = (
            creds.get("user_open_id")
            or os.environ.get("FEISHU_USER_OPEN_ID")
            or ""
        ).strip()
        card = build_feishu_card(summary)
        print(
            "发送飞书卡片 → open_id={0}***".format(
                receive_id[:6] if receive_id else ""
            )
        )
        send_feishu_card(card, token, receive_id)
        print("飞书卡片已发送")
    return 0


if __name__ == "__main__":
    sys.exit(main())
