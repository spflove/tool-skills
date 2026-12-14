#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从表1（得分表）只读评测结果，按规则回填表2（写入表）。

概念：
  表1 = 得分表（只读），默认 wiki 评测得分
  表2 = 写入表（可写），按表1 子表名在云盘自动定位

  -sh1 / --sheet1 N  → 得分表第 N 个子表（默认 1）
  -sh2 / --sheet2 N  → 写入表第 N 个子表；不传则优先按批次日期匹配，否则默认 2

筛选（至少其一）：
  --test-person / -tps
  --models / -ms
  --series / -ss
可选二次过滤：
  --hardware / -h   （别名对齐 HARDWARE_SPECS）

默认 dry-run；加 -do 才写入表2。
"""
from __future__ import print_function

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

ssl._create_default_https_context = ssl._create_unverified_context

FEISHU_BASE = "https://open.feishu.cn/open-apis"
CREDS_FILE = os.path.expanduser("~/.dcu_nodes_creds")

# 表1 得分表（只读）
DEFAULT_SCORE_URL = (
    "https://kcnm6g5dkw5p.feishu.cn/wiki/"
    "FTy6w31rRi2042kkD7BcTgeZnfp"
)
DEFAULT_SCORE_SHEET_INDEX = 1  # -sh1 默认第 1 个子表

# 表2 写入表：云盘根目录自动找「框架」文件夹 →「框架-版本」表格
DEFAULT_WRITE_FOLDER = (
    "https://kcnm6g5dkw5p.feishu.cn/drive/folder/"
    "AhsxfUWBalRmGIdJPpTcxUQRnee"
)
DEFAULT_WRITE_SHEET_INDEX = 2  # -sh2 未指定且日期匹配失败时的默认子表序号

# 列映射改为运行时按表头动态解析（数据集列可增减）：
#   写入表：硬件列=「硬件」；数据集=「是否开kvcache」之后到「log时间戳」之前；ts=「log时间戳」
#   得分表：节点=B；数据集=C 起到「log时间戳」之前（次表头取真实数据集名）；ts=「log时间戳」
# 按规范化表头名对齐得分→写入；不写死 H/N 等列字母。
FETCH_END_COL = "Z"  # 预读足够宽，避免新增数据集列读不到

# 写入表左侧保留列（不参与数据集匹配）
_WRITE_RESERVED_HEADERS = (
    "模型",
    "数据类型",
    "测试人员",
    "研发人员",
    "卡数",
    "硬件",
    "是否开kvcache",
    "是否支持",
    "kvcache",
    "数据集",
    "log时间戳",
    "备注",
    "测试状态",
    "研发状态",
)
# 得分/写入数据集名别名（规范化后）：表头笔误等
_DATASET_KEY_ALIASES = {
    "realwordqa": "realworldqa",
}

HARDWARE_SPECS = (
    ("BW1100", ("nmz", "bw1100")),
    ("BW1000", ("bw", "bw1000")),
    ("811_BW1000", ("811-bw1000", "811_bw1000")),
    ("BW100", ("bw100",)),
    ("BW150", ("bw150",)),
    ("YY", ("yy",)),
    ("K100_AI", ("k100", "kme", "k100_ai", "k100ai")),
    ("H20", ("h20",)),
    ("L20", ("l20",)),
    ("A100", ("a100",)),
)

HARDWARE_ALIASES = {}  # type: Dict[str, str]
_CANONICAL_HARDWARES = []  # type: List[str]
for _canon, _aliases in HARDWARE_SPECS:
    _CANONICAL_HARDWARES.append(_canon)
    HARDWARE_ALIASES[_canon.lower().replace("-", "_").replace(" ", "")] = _canon
    for _alias in _aliases:
        _key = str(_alias).lower().replace("-", "_").replace(" ", "")
        HARDWARE_ALIASES[_key] = _canon
# 表1 历史写法
HARDWARE_ALIASES["nmz"] = "BW1100"
_CANONICAL_HARDWARES = tuple(_CANONICAL_HARDWARES)

_HARDWARE_ALIAS_HELP = "，".join(
    "{0}→{1}".format("/".join(aliases), canon)
    for canon, aliases in HARDWARE_SPECS
)

# 模型别名：归一化 key → 规范基名（去分隔符后）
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

# -tps 测试人员简称 → 写入表 C 列全名（大小写不敏感）
TEST_PERSON_ALIASES = {
    "shipf": "石鹏飞",
    "yx": "石鹏飞",
    "mss": "马赛赛",
    "gbj": "郭冰洁",
    "zhumc": "朱明翠",
    "huyq": "胡雅晴",
    "zhaozg": "赵自广",
    "wenrh": "温瑞华",
    "shantf": "单腾飞",
    "guoy": "郭祎",
    "lijh": "李嘉昊",
    "chenfd": "陈飞达",
}
# all / 全部 → 写入表全部非空测试人员
TEST_PERSON_ALL_TOKENS = frozenset({"all", "全部"})
# 展开 all 时排除的非人名占位
TEST_PERSON_SKIP_LABELS = frozenset({"测试人员", "人名", "姓名"})

_DTYPE_TOKENS = (
    "bf16",
    "fp16",
    "fp8",
    "int8",
    "int4",
    "w8a8",
    "w4a8",
    "w4a16",
)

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
_NODE_811_RE = re.compile(r"^[mg]\d{2}r\d{1,2}n\d{2}$", re.IGNORECASE)
_TS_RE = re.compile(r"^(\d{8})_(\d{6})$")
# 表1（得分表）子表名：vllm0.28.1 -（1114） / sglang0.5.18-YY-（1108 | …）
_FW_VER_RE = re.compile(
    r"(?i)^\s*(vllm|sglang)\s*[-_]?\s*([0-9]+(?:\.[0-9]+)*)"
)
_BATCH_DATE_RE = re.compile(r"[（(]\s*(\d{3,4})\b")
# 表2 得分：98.2% / 90%
_SCORE_CELL_RE = re.compile(r"^-?\d+(?:\.\d+)?\s*%$")
# 日志路径
_LOG_PATH_RE = re.compile(
    r"(^/|^~|[\\/].*\.log$|/yx_dockerspace/|/team_run_docker_logs/)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Feishu HTTP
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


# 优先直连（避开坏代理 Tunnel 403）；失败再回退系统默认 opener
_FEISHU_DIRECT = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(),
)
_FEISHU_DEFAULT = urllib.request.build_opener()


def _http_request(method, url, headers=None, body=None, timeout=20):
    # type: (str, str, Optional[dict], Optional[dict], int) -> dict
    data = None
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
                # 直连 DNS/代理类失败 → 立刻试下一 opener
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
                raise RuntimeError(
                    "飞书 HTTP 请求失败: {0}".format(exc)
                ) from exc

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
        '    "app_secret": "xxx"\n'
        '  }\n'
        '}'
    )
    if not os.path.isfile(path):
        raise RuntimeError(
            "未找到凭据文件 {0}，请写入：\n{1}".format(path, example)
        )
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
        feishu = data.get("feishu") or {}
        app_id = str(feishu.get("app_id") or "").strip()
        app_secret = str(feishu.get("app_secret") or "").strip()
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
    return {"app_id": app_id, "app_secret": app_secret, "source": path}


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


def list_drive_files(folder_token, access_token):
    # type: (str, str) -> List[dict]
    """列出云盘文件夹下文件（单页最多 200，够用）。"""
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


def get_sheet_title(spreadsheet_token, sheet_id, access_token):
    # type: (str, str, str) -> str
    for sheet in list_spreadsheet_sheets(spreadsheet_token, access_token):
        if str(sheet.get("sheet_id") or "").strip() == sheet_id:
            return str(sheet.get("title") or "").strip()
    raise RuntimeError(
        "未找到子表 sheet_id={0}".format(sheet_id)
    )


def parse_framework_version(sheet_title):
    # type: (str) -> Tuple[str, str]
    """从表1（得分表）子表名解析框架与版本，如 vllm0.28.1 -（1114）→ (vllm, 0.28.1)。"""
    text = (sheet_title or "").strip()
    compact = re.sub(r"\s+", "", text)
    m = _FW_VER_RE.match(compact) or _FW_VER_RE.match(text)
    if not m:
        raise RuntimeError(
            "无法从表1 子表名解析框架/版本: {0!r}（期望如 vllm0.28.1 / sglang0.5.18）".format(
                sheet_title
            )
        )
    return m.group(1).lower(), m.group(2)


def extract_batch_date(sheet_title):
    # type: (str) -> str
    """从表1 子表名取批次日期，如 （1114）→ 1114；多日期取第一个。"""
    m = _BATCH_DATE_RE.search(sheet_title or "")
    return m.group(1) if m else ""


def _norm_name(text):
    # type: (str) -> str
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def find_framework_folder(root_folder_token, framework, access_token):
    # type: (str, str, str) -> dict
    """在根目录下找名称包含框架名的文件夹（如 Vllm发版精度）。"""
    fw = (framework or "").lower()
    files = list_drive_files(root_folder_token, access_token)
    folders = [f for f in files if str(f.get("type") or "") == "folder"]
    hits = []
    for f in folders:
        name = str(f.get("name") or "")
        if fw and fw in name.lower():
            hits.append(f)
    if not hits:
        names = [str(f.get("name") or "") for f in folders]
        raise RuntimeError(
            "云盘根目录下未找到框架文件夹（含 {0!r}）；现有: {1}".format(
                framework, names or "无"
            )
        )
    if len(hits) > 1:
        # 优先名称更短/更像「Xxx发版精度」
        hits.sort(key=lambda f: len(str(f.get("name") or "")))
    return hits[0]


def find_framework_version_sheet(folder_token, framework, version, access_token):
    # type: (str, str, str, str) -> dict
    """在框架文件夹下找「框架-版本」电子表，如 vllm-0.28.1。"""
    files = list_drive_files(folder_token, access_token)
    sheets = [f for f in files if str(f.get("type") or "") == "sheet"]
    want = _norm_name("{0}{1}".format(framework, version))
    hits = []
    for f in sheets:
        name = str(f.get("name") or "")
        if _norm_name(name) == want or _norm_name(name).startswith(want):
            hits.append(f)
            continue
        # 宽松：同时包含框架与版本数字串
        n = _norm_name(name)
        if framework.lower() in n and _norm_name(version) in n:
            hits.append(f)
    if not hits:
        names = [str(f.get("name") or "") for f in sheets]
        raise RuntimeError(
            "框架文件夹下未找到表格 {0}-{1}；现有: {2}".format(
                framework, version, names or "无"
            )
        )
    if len(hits) > 1:
        # 精确归一化优先
        exact = [f for f in hits if _norm_name(str(f.get("name") or "")) == want]
        hits = exact or hits
    return hits[0]


def pick_sheet_by_index(sheets, index):
    # type: (List[dict], int) -> Tuple[str, str]
    """按 1-based 序号取子表，返回 (sheet_id, title)。"""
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


def pick_write_tab(sheets, batch_date, sheet_index=None, default_index=None):
    # type: (List[dict], str, Optional[int], Optional[int]) -> Tuple[str, str]
    """选表2（写入表）子表。

    - 若指定 sheet_index（-sh2）：直接用第 N 个
    - 否则优先标题含批次日期；再否则 default_index（默认 2）
    """
    if sheet_index is not None:
        return pick_sheet_by_index(sheets, int(sheet_index))
    if not sheets:
        raise RuntimeError("写入表无子表")
    date = (batch_date or "").strip()
    if date:
        hits = []
        for s in sheets:
            title = str(s.get("title") or "")
            if date in title:
                hits.append(s)
        if len(hits) == 1:
            sid = str(hits[0].get("sheet_id") or "").strip()
            return sid, str(hits[0].get("title") or "")
        if len(hits) > 1:
            hits.sort(key=lambda s: (len(str(s.get("title") or "")), sheets.index(s)))
            sid = str(hits[0].get("sheet_id") or "").strip()
            return sid, str(hits[0].get("title") or "")
    idx = DEFAULT_WRITE_SHEET_INDEX if default_index is None else int(default_index)
    return pick_sheet_by_index(sheets, idx)


def resolve_write_sheet_auto(
    folder_link, score_sheet_title, access_token, write_sheet_index=None
):
    # type: (str, str, str, Optional[int]) -> Tuple[str, str, str]
    """按表1 子表名自动定位表2：返回 (spreadsheet_token, sheet_id, 描述)。"""
    root = extract_folder_token(folder_link)
    fw, ver = parse_framework_version(score_sheet_title)
    batch = extract_batch_date(score_sheet_title)
    fw_folder = find_framework_folder(root, fw, access_token)
    fw_folder_token = str(fw_folder.get("token") or "").strip()
    fw_folder_name = str(fw_folder.get("name") or "").strip()
    sheet_file = find_framework_version_sheet(
        fw_folder_token, fw, ver, access_token
    )
    ss_token = str(sheet_file.get("token") or "").strip()
    sheet_file_name = str(sheet_file.get("name") or "").strip()
    if not ss_token:
        raise RuntimeError("定位到的写入表缺少 token")
    sheets = list_spreadsheet_sheets(ss_token, access_token)
    sid, tab_title = pick_write_tab(
        sheets, batch, sheet_index=write_sheet_index
    )
    desc = "{0}/{1} ! {2} (sheet={3})".format(
        fw_folder_name, sheet_file_name, tab_title or sid, sid
    )
    return ss_token, sid, desc


def fetch_sheet_range(spreadsheet_token, sheet_id, access_token, end_col="O"):
    # type: (str, str, str, str) -> List[List]
    end = (end_col or "O").strip().upper()
    range_name = "{0}!A:{1}".format(sheet_id, end)
    url = (
        "{0}/sheets/v2/spreadsheets/{1}/values/{2}"
        "?valueRenderOption=ToString".format(
            FEISHU_BASE, spreadsheet_token, range_name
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
    """写入值统一为纯文本字符串（避免被表格解析成百分比/数字）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        # 去掉无意义尾零，但仍是文本语义由 formatter=@ 保证
        text = ("{0:.10f}".format(value)).rstrip("0").rstrip(".")
        return text
    return str(value)


def set_ranges_plain_text_style(spreadsheet_token, ranges, access_token):
    # type: (str, List[str], str) -> None
    """批量把单元格数字格式设为纯文本 formatter=@。仅用于表2（写入表）。"""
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
    # styles_batch_update 单次 ranges 不宜过大，分批
    batch = 80
    url = "{0}/sheets/v2/spreadsheets/{1}/styles_batch_update".format(
        FEISHU_BASE, spreadsheet_token
    )
    for i in range(0, len(uniq), batch):
        chunk = uniq[i : i + batch]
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
    """仅用于表2（写入表）。先设纯文本格式，再写字符串值。表1（得分表）禁止调用。"""
    if not value_ranges:
        return 0
    # 强制 values 为纯文本字符串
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
    body = {"valueRanges": normalized}
    result = _http_request(
        "POST",
        url,
        headers={"Authorization": "Bearer {0}".format(access_token)},
        body=body,
    )
    if result.get("code", -1) != 0:
        raise RuntimeError(
            "批量写入表格失败 code={0} msg={1}".format(
                result.get("code"), result.get("msg")
            )
        )
    data = result.get("data") or {}
    return int(data.get("totalUpdatedRows") or len(normalized))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def cell_text(row, index):
    # type: (list, int) -> str
    if index >= len(row) or row[index] is None:
        return ""
    val = row[index]
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("name") or ""))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    return str(val).strip()


def index_to_col_letter(index):
    # type: (int) -> str
    """0→A, 25→Z, 26→AA …"""
    if index < 0:
        raise ValueError("column index must be >= 0")
    n = index + 1
    letters = []
    while n:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def normalize_dataset_key(name):
    # type: (str) -> str
    """数据集表头规范化：去括号说明、非字母数字，再套别名。"""
    text = (name or "").strip().lower()
    if not text:
        return ""
    text = re.sub(r"[（(][^）)]*[）)]", "", text)
    text = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text)
    if not text:
        return ""
    return _DATASET_KEY_ALIASES.get(text, text)


def _is_meta_header(name):
    # type: (str) -> bool
    t = (name or "").strip()
    if not t:
        return True
    low = t.lower()
    if t in ("数据集", "kvcache", "是否开kvcache"):
        return True
    if "nv基线" in low or low.startswith("nv"):
        return True
    return False


def _merge_header_name(row1_name, row2_name):
    # type: (str, str) -> str
    a = (row1_name or "").strip()
    b = (row2_name or "").strip()
    if _is_meta_header(a) and b and not _is_meta_header(b):
        return b
    if a and not _is_meta_header(a):
        return a
    if b and not _is_meta_header(b):
        return b
    return a or b


def _find_header_index(headers, *needles):
    # type: (Sequence[str], *str) -> int
    """返回第一个表头包含 needle 的列下标；找不到 -1。"""
    for i, h in enumerate(headers):
        text = (h or "").strip()
        if not text:
            continue
        for needle in needles:
            if needle and needle in text:
                return i
    return -1


def _header_is_reserved_write(name):
    # type: (str) -> bool
    t = (name or "").strip()
    if not t:
        return True
    if t in _WRITE_RESERVED_HEADERS:
        return True
    low = t.lower()
    if "时间戳" in t:
        return True
    if "bug" in low or t.startswith("备注"):
        return True
    if "状态" in t:
        return True
    if "nv基线" in low or low.startswith("nv"):
        return True
    return False


def detect_write_layout(values):
    # type: (List[List]) -> dict
    """解析写入表布局：按表头定位硬件 / 数据集列 / log时间戳。"""
    if not values:
        raise RuntimeError("写入表为空，无法解析表头")
    row1 = values[0]
    row2 = values[1] if len(values) > 1 else []
    width = max(len(row1), len(row2), 16)
    merged = []
    for i in range(width):
        merged.append(
            _merge_header_name(cell_text(row1, i), cell_text(row2, i))
        )

    ts_idx = _find_header_index(merged, "log时间戳", "时间戳")
    if ts_idx < 0:
        # 回退看原始两行
        ts_idx = _find_header_index(
            [cell_text(row1, i) for i in range(width)], "log时间戳", "时间戳"
        )
    if ts_idx < 0:
        raise RuntimeError("写入表未找到「log时间戳」列，请检查表头")

    hw_idx = _find_header_index(merged, "硬件")
    if hw_idx < 0:
        hw_idx = 5  # 兼容旧默认 F

    kv_idx = _find_header_index(
        [cell_text(row1, i) for i in range(width)], "是否开kvcache", "kvcache"
    )
    if kv_idx < 0:
        kv_idx = _find_header_index(merged, "是否开kvcache", "kvcache")
    start = kv_idx + 1 if kv_idx >= 0 else (hw_idx + 1 if hw_idx >= 0 else 7)
    if start >= ts_idx:
        start = max(0, ts_idx - 1)

    dataset_cols = []  # type: List[dict]
    for i in range(start, ts_idx):
        name = merged[i]
        if _header_is_reserved_write(name):
            continue
        key = normalize_dataset_key(name)
        if not key:
            continue
        dataset_cols.append(
            {
                "name": name,
                "key": key,
                "index": i,
                "letter": index_to_col_letter(i),
            }
        )
    if not dataset_cols:
        raise RuntimeError(
            "写入表在「log时间戳」前未解析到任何数据集列，请检查表头"
        )

    # 次表头行：row2 含 数据集/kvcache 等 → 数据从第 3 行起
    data_start = 2
    if len(values) > 1:
        r2_join = " ".join(cell_text(row2, i) for i in range(width))
        if any(
            x in r2_join
            for x in ("数据集", "kvcache", "NV基线", "humaneval", "gpqa")
        ):
            # 仅当 A 列不像模型名时认定次表头
            a2 = cell_text(row2, 0)
            if not a2 or a2 in ("模型",):
                data_start = 3

    return {
        "kind": "write",
        "hw_index": hw_idx,
        "hw_letter": index_to_col_letter(hw_idx),
        "ts_index": ts_idx,
        "ts_letter": index_to_col_letter(ts_idx),
        "dataset_cols": dataset_cols,
        "data_start_row": data_start,
        "merged_headers": merged,
    }


def detect_score_layout(values):
    # type: (List[List]) -> dict
    """解析得分表布局：按表头定位数据集列 / log时间戳。"""
    if not values:
        raise RuntimeError("得分表为空，无法解析表头")
    row1 = values[0]
    row2 = values[1] if len(values) > 1 else []
    width = max(len(row1), len(row2), 12)
    merged = []
    for i in range(width):
        merged.append(
            _merge_header_name(cell_text(row1, i), cell_text(row2, i))
        )

    ts_idx = _find_header_index(merged, "log时间戳", "时间戳")
    if ts_idx < 0:
        ts_idx = _find_header_index(
            [cell_text(row1, i) for i in range(width)], "log时间戳", "时间戳"
        )
    if ts_idx < 0:
        raise RuntimeError("得分表未找到「log时间戳」列，请检查表头")

    start = 2  # C
    dataset_cols = []  # type: List[dict]
    for i in range(start, ts_idx):
        name = merged[i]
        if not name or name == "数据集":
            continue
        if "时间戳" in name:
            continue
        key = normalize_dataset_key(name)
        if not key:
            continue
        dataset_cols.append(
            {
                "name": name,
                "key": key,
                "index": i,
                "letter": index_to_col_letter(i),
            }
        )
    if not dataset_cols:
        raise RuntimeError("得分表未解析到任何数据集列，请检查表头")

    data_start = 2
    if len(values) > 1:
        a2 = cell_text(row2, 0)
        c2 = cell_text(row2, 2)
        if (not a2 or a2 == "模型") and (
            c2 in ("humaneval", "数据集") or normalize_dataset_key(c2)
        ):
            data_start = 3

    return {
        "kind": "score",
        "node_index": 1,
        "ts_index": ts_idx,
        "ts_letter": index_to_col_letter(ts_idx),
        "dataset_cols": dataset_cols,
        "data_start_row": data_start,
        "merged_headers": merged,
    }


def match_dataset_key(target_key, available_keys):
    # type: (str, Sequence[str]) -> Optional[str]
    """将写入表数据集 key 对齐到得分表 key。"""
    if not target_key:
        return None
    keys = list(available_keys)
    if target_key in keys:
        return target_key
    # 互相包含（唯一时）
    hits = [k for k in keys if target_key in k or k in target_key]
    if len(hits) == 1:
        return hits[0]
    return None


def project_score_to_write(score_by_key, write_layout):
    # type: (Dict[str, str], dict) -> List[str]
    """按写入表数据集列顺序，投影得分表同名列的值。"""
    out = []
    avail = list(score_by_key.keys())
    for col in write_layout["dataset_cols"]:
        src = match_dataset_key(col["key"], avail)
        out.append(score_by_key.get(src, "") if src else "")
    return out


def format_layout_summary(layout):
    # type: (dict) -> str
    ds = ",".join(
        "{0}({1})".format(c["letter"], c["name"])
        for c in layout.get("dataset_cols") or []
    )
    if layout.get("kind") == "write":
        return "hw={0} datasets=[{1}] ts={2}".format(
            layout.get("hw_letter"), ds, layout.get("ts_letter")
        )
    return "datasets=[{0}] ts={1}".format(ds, layout.get("ts_letter"))


def parse_multi_values(raw_list):
    # type: (Optional[Sequence[str]]) -> List[str]
    """展开重复 flag + 逗号分隔，去空白去重保序。"""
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


def resolve_test_persons(raw_list):
    # type: (Optional[Sequence[str]]) -> Tuple[List[str], bool]
    """解析 -tps：简称→全名；返回 (人名列表, want_all)。

    want_all=True 表示 all/全部，稍后按表1 实际非空人员展开。
    """
    raw_items = parse_multi_values(raw_list)
    want_all = False
    out = []  # type: List[str]
    seen = set()  # type: set
    for item in raw_items:
        key = item.strip().lower()
        if key in TEST_PERSON_ALL_TOKENS or item.strip() in TEST_PERSON_ALL_TOKENS:
            want_all = True
            continue
        # 简称优先；否则保留原样（支持直接写中文全名）
        canon = TEST_PERSON_ALIASES.get(key, item.strip())
        if not canon or canon in seen:
            continue
        seen.add(canon)
        out.append(canon)
    return out, want_all


def collect_all_test_persons(sheet1_rows):
    # type: (List[dict]) -> List[str]
    """表1 全部非空测试人员（排除表头占位），去重保序。"""
    out = []  # type: List[str]
    seen = set()  # type: set
    for r in sheet1_rows:
        name = (r.get("person") or "").strip()
        if not name or name in TEST_PERSON_SKIP_LABELS:
            continue
        if name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def normalize_model_key(name):
    # type: (str) -> str
    raw = (name or "").strip().lower()
    key = re.sub(r"[^a-z0-9]+", "", raw)
    return MODEL_ALIASES.get(key, key)


def boundary_prefix_ok(base_key, cand_key):
    # type: (str, str) -> bool
    """cand 以 base 为前缀，且下一字符不是继续同一词干的字母数字延续误伤。

    因 key 已去掉分隔符，用：精确相等，或 cand 更长且后续不像无意吞并。
    禁止 DeepSeek-R1 命中 DeepSeek-R1-Distill（归一化后 deepseekr1 vs deepseekr1distill）。
    允许 DeepSeek-V4-Flash 命中 DeepSeek-V4-Flash-0731-Channel-...（后续是数字/已知后缀）。
    """
    if not base_key or not cand_key:
        return False
    if cand_key == base_key:
        return True
    if not cand_key.startswith(base_key):
        return False
    rest = cand_key[len(base_key) :]
    if not rest:
        return True
    # 仅允许 dtype / channel / mixed / quantized 后缀；禁止 0813/Distill 等变体吞并
    # （DeepSeek-V4-Flash 不匹配 *-0731*；dpsk-v4-pro 不匹配 *-0813*）
    # Mixed-w4a8 与 Channel-INT8 同类：表2 常写裸名+dtype=int4，得分表写 *-Mixed-w4a8
    allow_starts = (
        "bf16",
        "fp16",
        "fp8",
        "int8",
        "int4",
        "w8a8",
        "w4a8",
        "w4a16",
        "channel",
        "mixed",
        "quantized",
    )
    for prefix in allow_starts:
        if rest.startswith(prefix):
            return True
    return False


def normalize_hardware(value, require=True):
    # type: (str, bool) -> str
    raw = (value or "").strip()
    if not raw:
        if require:
            raise ValueError("hardware 不能为空")
        return ""
    key = raw.lower().replace("-", "_").replace(" ", "")
    if key in HARDWARE_ALIASES:
        return HARDWARE_ALIASES[key]
    upper = raw.upper().replace("-", "_")
    for canon in _CANONICAL_HARDWARES:
        if upper == canon or upper.replace("_", "") == canon.replace("_", ""):
            return canon
    if not require:
        return upper
    raise ValueError(
        "不支持的硬件: {0}；可用: {1}".format(value, _HARDWARE_ALIAS_HELP)
    )


def hardware_equal(a, b):
    # type: (str, str) -> bool
    try:
        left = normalize_hardware(a, require=True)
    except ValueError:
        left = (a or "").strip().upper().replace("-", "_")
    try:
        right = normalize_hardware(b, require=True)
    except ValueError:
        right = (b or "").strip().upper().replace("-", "_")
    if not left or not right:
        return False
    return left == right


def node_to_hardware(node):
    # type: (str) -> str
    n = (node or "").strip().lower()
    if not n:
        return ""
    if _NODE_811_RE.match(n):
        return "811_BW1000"
    if n.startswith("bw150"):
        return "BW100"
    if n.startswith("nmz"):
        return "BW1100"
    if n.startswith("kme"):
        return "K100_AI"
    if n.startswith("bw"):
        return "BW1000"
    return ""


def parse_timestamp(raw):
    # type: (str) -> Optional[int]
    text = (raw or "").strip()
    m = _TS_RE.match(text)
    if not m:
        # 尝试抽出 YYYYMMDD_HHMMSS
        m2 = re.search(r"(\d{8})_(\d{6})", text)
        if not m2:
            return None
        m = m2
    try:
        return int(m.group(1) + m.group(2))
    except ValueError:
        return None


def filled_dataset_count(values):
    # type: (Sequence[str]) -> int
    return sum(1 for v in values if (v or "").strip())


def is_score_cell(value):
    # type: (str) -> bool
    return bool(_SCORE_CELL_RE.match((value or "").strip()))


def is_log_path_cell(value):
    # type: (str) -> bool
    text = (value or "").strip()
    if not text:
        return False
    return bool(_LOG_PATH_RE.search(text))


def is_long_log_line(value):
    # type: (str) -> bool
    """表2 里整行错误日志（非短标识、非路径、非得分）。

    短文案如 ``hit an exception`` / ``OUT OF MEMORY`` 视为报错标识，不算长日志。
    """
    text = (value or "").strip()
    if not text or is_score_cell(text) or is_log_path_cell(text):
        return False
    if len(text) > 80:
        return True
    # 短文本：仅当明显是 worker dump 行才当长日志
    if re.search(r"\bpid\s*=\s*\d+", text, re.IGNORECASE):
        return True
    if "traceback" in text.lower():
        return True
    if re.search(r"ERROR\s+\d{2}-\d{2}", text):
        return True
    return False


def classify_sheet2_row(row):
    # type: (dict) -> str
    """返回 score / error / other。"""
    datasets = row.get("datasets") or []
    if any(is_score_cell(x) for x in datasets):
        return "score"
    if any(is_log_path_cell(x) or is_long_log_line(x) for x in datasets):
        return "error"
    first = (datasets[0] if datasets else "") or ""
    if first.strip() and not is_score_cell(first):
        return "error"
    return "other"


def extract_error_tag(row):
    # type: (dict) -> str
    """只取报错短标识（通常 C 列），丢弃一行日志与日志路径。"""
    for cell in row.get("datasets") or []:
        text = (cell or "").strip()
        if not text:
            continue
        if is_score_cell(text) or is_log_path_cell(text) or is_long_log_line(text):
            continue
        return text
    return ""


def extract_score_by_key(row):
    # type: (dict) -> Dict[str, str]
    """只保留百分比得分格，按规范化数据集名返回。"""
    out = {}  # type: Dict[str, str]
    by_key = row.get("scores_by_key") or {}
    if by_key:
        for key, cell in by_key.items():
            text = (cell or "").strip()
            if is_score_cell(text):
                out[key] = text
        return out
    # 兼容旧结构：datasets 列表 + dataset_keys
    keys = row.get("dataset_keys") or []
    for i, cell in enumerate(row.get("datasets") or []):
        text = (cell or "").strip()
        if not is_score_cell(text):
            continue
        key = keys[i] if i < len(keys) else "col{0}".format(i)
        out[key] = text
    return out


def merge_scores_with_error_tag(score_datasets, error_tag):
    # type: (List[str], str) -> List[str]
    """有得分的列保留得分；报错标识填进第一个无得分数据集格。"""
    merged = list(score_datasets)
    tag = (error_tag or "").strip()
    if not tag:
        return merged
    for i, val in enumerate(merged):
        if not (val or "").strip():
            merged[i] = tag
            break
    return merged


def infer_w8_family_dtype(sheet2_name):
    # type: (str) -> Optional[str]
    """从得分表模型名推断 W8 族量化类型（fp8 / int8）。

    规则：
    - 名中有 fp8（含同时有 w8a8，如 Channel-FP8-w8a8）→ fp8
    - 名中有 int8（如 Channel-INT8-w8a8）→ int8
    - 仅有 w8a8（无 fp8 / int8，如 *-W8A8）→ int8
    - 否则 → None
    """
    nlow = (sheet2_name or "").lower()
    if "fp8" in nlow:
        return "fp8"
    if "int8" in nlow:
        return "int8"
    if "w8a8" in nlow:
        return "int8"
    return None


def dtype_compatible(sheet2_name, dtype):
    # type: (str, str) -> bool
    nlow = (sheet2_name or "").lower()
    dtype = (dtype or "").strip().lower()
    has_token = any(t in nlow for t in _DTYPE_TOKENS)
    if not dtype:
        return True
    if dtype == "bf16":
        return ("bf16" in nlow) or (not has_token)
    if dtype == "fp16":
        return ("fp16" in nlow) or (not has_token)
    if dtype == "fp8":
        # FP8+W8A8 优先归 FP8；裸 W8A8 / INT8 不配 fp8
        return infer_w8_family_dtype(sheet2_name) == "fp8"
    if dtype == "int8":
        # INT8 优先；仅 W8A8（无 fp8）→ INT8；含 fp8 的 W8A8 不配 int8
        return infer_w8_family_dtype(sheet2_name) == "int8"
    if dtype == "int4":
        return ("int4" in nlow) or ("w4a8" in nlow) or ("w4a16" in nlow)
    if dtype == "w4a16":
        return "w4a16" in nlow
    if dtype == "w4a8":
        return ("w4a8" in nlow) and ("w4a16" not in nlow)
    # 未知 dtype：要求名字里出现该串，或表2无 dtype token（裸名）
    return (dtype in nlow) or (not has_token)


def score_sheet2_candidate(sheet1_model, dtype, sheet2_name):
    # type: (str, str, str) -> Optional[float]
    base = normalize_model_key(sheet1_model)
    cand = normalize_model_key(sheet2_name)
    if not base or not cand:
        return None
    score = None  # type: Optional[float]
    if cand == base:
        score = 100.0
    elif boundary_prefix_ok(base, cand):
        score = 80.0
    elif boundary_prefix_ok(cand, base) and len(cand) >= 6:
        # 表1 名字更长（少见）
        score = 60.0
    else:
        return None
    if not dtype_compatible(sheet2_name, dtype):
        return None
    score += 20.0 if (dtype or "").strip() else 0.0
    # W8 族精确对齐加分：避免长度更长的错误候选压过正确量化名
    inferred = infer_w8_family_dtype(sheet2_name)
    want = (dtype or "").strip().lower()
    if want in ("fp8", "int8") and inferred == want:
        score += 5.0
    score += min(len(sheet2_name), 50) / 50.0
    return score


def model_filter_match(sheet_model, wanted_models):
    # type: (str, Sequence[str]) -> bool
    if not wanted_models:
        return True
    skey = normalize_model_key(sheet_model)
    for w in wanted_models:
        wkey = normalize_model_key(w)
        if skey == wkey:
            return True
        # 边界：wanted 是完整名时不吞子系列；若 sheet 以 wanted 为安全前缀也不行（精确筛）
        # --models 要求精确/归一化精确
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
        # 别名：dpsk → deepseek
        if ser_raw in ("dpsk", "deepseek") and (
            s_norm.startswith("deepseek") or s_norm.startswith("dpsk")
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Core sync
# ---------------------------------------------------------------------------


def load_sheet1_rows(values, layout=None):
    # type: (List[List], Optional[dict]) -> List[dict]
    """加载写入表行；数据集/时间戳列由 layout 动态决定。"""
    layout = layout or detect_write_layout(values)
    rows = []  # type: List[dict]
    last_a = ""
    start_row = int(layout.get("data_start_row") or 2)
    for idx, raw in enumerate(values[start_row - 1 :], start=start_row):
        a = cell_text(raw, 0)
        b = cell_text(raw, 1)
        c = cell_text(raw, 2)
        if a in ("模型",):
            continue
        if a:
            last_a = a
        elif last_a:
            a = last_a
        if not a:
            continue
        datasets = [
            cell_text(raw, col["index"]) for col in layout["dataset_cols"]
        ]
        ts = cell_text(raw, layout["ts_index"])
        hw = cell_text(raw, layout["hw_index"])
        rows.append(
            {
                "row": idx,
                "model": a,
                "dtype": b,
                "person": c,
                "hardware": hw,
                "datasets": datasets,
                "dataset_keys": [col["key"] for col in layout["dataset_cols"]],
                "ts": ts,
            }
        )
    return rows


def load_sheet2_rows(values, layout=None):
    # type: (List[List], Optional[dict]) -> List[dict]
    """加载得分表行；数据集/时间戳列由 layout 动态决定。"""
    layout = layout or detect_score_layout(values)
    rows = []  # type: List[dict]
    start_row = int(layout.get("data_start_row") or 2)
    node_idx = int(layout.get("node_index") or 1)
    for idx, raw in enumerate(values[start_row - 1 :], start=start_row):
        a = cell_text(raw, 0)
        if not a or a == "模型":
            continue
        node = cell_text(raw, node_idx)
        # 跳过次表头残留
        if not node and cell_text(raw, layout["dataset_cols"][0]["index"]) in (
            "humaneval",
            "数据集",
        ):
            continue
        scores_by_key = {}  # type: Dict[str, str]
        datasets = []
        for col in layout["dataset_cols"]:
            val = cell_text(raw, col["index"])
            datasets.append(val)
            scores_by_key[col["key"]] = val
        ts = cell_text(raw, layout["ts_index"])
        hw = node_to_hardware(node)
        rows.append(
            {
                "row": idx,
                "model": a,
                "node": node,
                "hardware": hw,
                "datasets": datasets,
                "dataset_keys": [col["key"] for col in layout["dataset_cols"]],
                "scores_by_key": scores_by_key,
                "ts": ts,
                "ts_num": parse_timestamp(ts) or 0,
            }
        )
    return rows


def filter_sheet1_rows(rows, persons, models, series, hardwares):
    # type: (List[dict], List[str], List[str], List[str], List[str]) -> List[dict]
    out = []
    for r in rows:
        if persons and r["person"] not in persons:
            continue
        if models and not model_filter_match(r["model"], models):
            continue
        if series and not series_filter_match(r["model"], series):
            continue
        if hardwares:
            if not r["hardware"]:
                continue
            if not any(hardware_equal(h, r["hardware"]) for h in hardwares):
                continue
        out.append(r)
    return out


def _candidate_pool_for_sheet1(sheet1_row, sheet2_rows):
    # type: (dict, List[dict]) -> Optional[List[dict]]
    """模型匹配 + 硬件过滤后的表2候选池；多模型歧义返回 None。"""
    scored = []  # type: List[Tuple[float, dict]]
    for s2 in sheet2_rows:
        sc = score_sheet2_candidate(
            sheet1_row["model"], sheet1_row["dtype"], s2["model"]
        )
        if sc is None:
            continue
        scored.append((sc, s2))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    top_score = scored[0][0]
    top = [s2 for sc, s2 in scored if abs(sc - top_score) < 1e-6]
    uniq_models = sorted({x["model"] for x in top})
    if len(uniq_models) != 1:
        return None
    model_name = uniq_models[0]
    pool = [s2 for s2 in sheet2_rows if s2["model"] == model_name]
    if not pool:
        pool = [x for x in top if x["model"] == model_name]

    s1_hw = (sheet1_row.get("hardware") or "").strip()
    if s1_hw:
        hw_matched = [
            x for x in pool if x["hardware"] and hardware_equal(s1_hw, x["hardware"])
        ]
        if hw_matched:
            pool = hw_matched
        elif not any(x["hardware"] for x in pool):
            pass
        else:
            return None
    return pool


def _adjacent_error_for_score(score_row, error_rows):
    # type: (dict, List[dict]) -> Optional[dict]
    """仅当 |Δrow|==1 时返回相邻报错行（多条取时间戳最新）。"""
    if not error_rows:
        return None
    srow = int(score_row.get("row") or 0)
    adjacent = [e for e in error_rows if abs(int(e.get("row") or 0) - srow) == 1]
    if not adjacent:
        return None
    adjacent.sort(key=lambda x: x.get("ts_num") or 0, reverse=True)
    return adjacent[0]


def _adjacent_score_for_error(error_row, score_rows):
    # type: (dict, List[dict]) -> Optional[dict]
    """仅当 |Δrow|==1 时返回相邻得分行（多条取时间戳最新）。"""
    if not score_rows:
        return None
    erow = int(error_row.get("row") or 0)
    adjacent = [s for s in score_rows if abs(int(s.get("row") or 0) - erow) == 1]
    if not adjacent:
        return None
    adjacent.sort(key=lambda x: x.get("ts_num") or 0, reverse=True)
    return adjacent[0]


def _mixed_score_error_payload(score_row, error_row, write_layout):
    # type: (dict, dict, dict) -> dict
    payload = _payload_from_score_row(
        score_row,
        write_layout,
        error_tag=extract_error_tag(error_row),
        error_row=error_row.get("row"),
        kind="mixed",
    )
    if not payload.get("hardware"):
        payload["hardware"] = error_row.get("hardware") or ""
    return payload


def _payload_from_score_row(
    score_row, write_layout, error_tag="", error_row=None, kind="score"
):
    # type: (dict, dict, str, Optional[int], str) -> dict
    tag = (error_tag or "").strip()
    score_by_key = extract_score_by_key(score_row)
    datasets = project_score_to_write(score_by_key, write_layout)
    if tag:
        datasets = merge_scores_with_error_tag(datasets, tag)
        kind = "mixed"
    return {
        "row": score_row.get("row"),
        "model": score_row.get("model"),
        "node": score_row.get("node"),
        "hardware": score_row.get("hardware"),
        "datasets": datasets,
        "ts": score_row.get("ts") or "",
        "ts_num": score_row.get("ts_num") or 0,
        "kind": kind,
        "error_tag": tag,
        "error_row": error_row,
    }


def _payload_from_error_row(error_row, write_layout):
    # type: (dict, dict) -> Optional[dict]
    tag = extract_error_tag(error_row)
    if not tag:
        return None
    n = len(write_layout.get("dataset_cols") or []) or 1
    datasets = [tag] + [""] * (n - 1)
    return {
        "row": error_row.get("row"),
        "model": error_row.get("model"),
        "node": error_row.get("node"),
        "hardware": error_row.get("hardware"),
        "datasets": datasets,
        "ts": error_row.get("ts") or "",
        "ts_num": error_row.get("ts_num") or 0,
        "kind": "error",
        "error_tag": tag,
        "error_row": error_row.get("row"),
    }


def _pair_adjacent_score_errors(score_rows, error_rows):
    # type: (List[dict], List[dict]) -> Tuple[Dict[int, dict], Set[int]]
    """每个报错最多配对一个相邻得分行（|Δrow|==1，取时间戳最新的得分）。

    返回 (score_row_num -> error_row, paired_error_row_nums)。
    """
    score_to_error = {}  # type: Dict[int, dict]
    paired_errors = set()  # type: Set[int]
    for err in error_rows:
        erow = int(err.get("row") or 0)
        adj_scores = [
            s
            for s in score_rows
            if abs(int(s.get("row") or 0) - erow) == 1
        ]
        if not adj_scores:
            continue
        best = max(
            adj_scores,
            key=lambda s: (s.get("ts_num") or 0, int(s.get("row") or 0)),
        )
        srow = int(best.get("row") or 0)
        prev = score_to_error.get(srow)
        if prev is not None and (prev.get("ts_num") or 0) >= (err.get("ts_num") or 0):
            continue
        if prev is not None:
            paired_errors.discard(int(prev.get("row") or 0))
        score_to_error[srow] = err
        paired_errors.add(erow)
    return score_to_error, paired_errors


def _timeline_updates_from_pool(score_rows, error_rows, write_layout):
    # type: (List[dict], List[dict], dict) -> List[dict]
    """把同组得分/报错行编成按时间可合并的更新事件。"""
    score_to_error, paired_errors = _pair_adjacent_score_errors(
        score_rows, error_rows
    )
    updates = []  # type: List[dict]

    for score in score_rows:
        score_by_key = extract_score_by_key(score)
        datasets = project_score_to_write(score_by_key, write_layout)
        if filled_dataset_count(datasets) == 0:
            continue
        srow = int(score.get("row") or 0)
        err = score_to_error.get(srow)
        tag = extract_error_tag(err) if err is not None else ""
        ts_num = score.get("ts_num") or 0
        ts = score.get("ts") or ""
        err_row_num = None  # type: Optional[int]
        if err is not None:
            err_row_num = int(err.get("row") or 0)
            err_ts = err.get("ts_num") or 0
            if err_ts >= ts_num:
                ts_num = err_ts
                ts = err.get("ts") or ts
        updates.append(
            {
                "kind": "mixed" if tag else "score",
                "ts_num": ts_num,
                "ts": ts,
                "row": srow,
                "model": score.get("model"),
                "node": score.get("node"),
                "hardware": score.get("hardware"),
                "datasets": datasets,
                "error_tag": tag,
                "error_row": err_row_num,
                "error_obj": err,
                "score_obj": score,
            }
        )

    for err in error_rows:
        erow = int(err.get("row") or 0)
        if erow in paired_errors:
            continue
        tag = extract_error_tag(err)
        if not tag:
            continue
        updates.append(
            {
                "kind": "error",
                "ts_num": err.get("ts_num") or 0,
                "ts": err.get("ts") or "",
                "row": erow,
                "model": err.get("model"),
                "node": err.get("node"),
                "hardware": err.get("hardware"),
                "datasets": None,
                "error_tag": tag,
                "error_row": erow,
                "error_obj": err,
                "score_obj": None,
            }
        )

    updates.sort(
        key=lambda u: (u.get("ts_num") or 0, int(u.get("row") or 0))
    )
    return updates


def resolve_sheet2_payload(sheet1_row, sheet2_rows, write_layout):
    # type: (dict, List[dict], dict) -> Optional[dict]
    """从候选得分表行合成回填载荷（datasets 已按写入表表头对齐）：

    同组（表2 行模型匹配含 dtype + 同硬件）多行时按时间线合并：

    - 各数据集列独立：有值则用更新的覆盖，缺测列保留更早结果
    - 得分行可带相邻报错（|Δrow|==1）：有得分数据集才写入，报错进首个空列
    - 中间纯报错（无得分）跳过；**最新**是纯报错则整行覆盖写报错
    - 更晚纯得分无报错 → 清掉先前报错标识；时间戳取最新有效更新
    """
    pool = _candidate_pool_for_sheet1(sheet1_row, sheet2_rows)
    if not pool:
        return None

    score_rows = [r for r in pool if classify_sheet2_row(r) == "score"]
    error_rows = [r for r in pool if classify_sheet2_row(r) == "error"]
    updates = _timeline_updates_from_pool(score_rows, error_rows, write_layout)
    if not updates:
        return None

    latest = max(
        updates,
        key=lambda u: (u.get("ts_num") or 0, int(u.get("row") or 0)),
    )
    # 最新是纯报错 → 覆盖写报错（中间纯报错才跳过）
    if latest.get("kind") == "error":
        err_obj = latest.get("error_obj")
        if err_obj is None:
            return None
        return _payload_from_error_row(err_obj, write_layout)

    n = len(write_layout.get("dataset_cols") or [])
    merged = [""] * n
    error_tag = ""
    last_u = None  # type: Optional[dict]

    for u in updates:
        if u.get("kind") == "error":
            # 中间纯报错：跳过
            continue
        ds = u.get("datasets") or []
        for i, val in enumerate(ds):
            if i >= n:
                break
            if (val or "").strip():
                merged[i] = val
        if u.get("kind") == "mixed" and (u.get("error_tag") or "").strip():
            error_tag = (u.get("error_tag") or "").strip()
        else:
            # 更晚纯得分 → 清掉先前报错标识
            error_tag = ""
        last_u = u

    if last_u is None:
        return None

    kind = "score"
    if error_tag:
        merged = merge_scores_with_error_tag(merged, error_tag)
        kind = "mixed"

    return {
        "row": last_u.get("row"),
        "model": last_u.get("model"),
        "node": last_u.get("node"),
        "hardware": last_u.get("hardware"),
        "datasets": merged,
        "ts": last_u.get("ts") or "",
        "ts_num": last_u.get("ts_num") or 0,
        "kind": kind,
        "error_tag": error_tag,
        "error_row": last_u.get("error_row") if error_tag else None,
    }


def plan_row_writes(sheet1_row, sheet2_row, sheet1_id, write_layout):
    # type: (dict, dict, str, dict) -> Tuple[str, List[Dict[str, Any]]]
    """返回 (action, value_ranges)。action: overwrite|partial|fill_new|skip_stale|skip_noop。"""
    row = sheet1_row["row"]
    s1_ds = list(sheet1_row["datasets"])
    s2_ds = list(sheet2_row["datasets"])
    # 对齐长度（表头动态时以写入列为准）
    n = len(write_layout.get("dataset_cols") or [])
    if n:
        s1_ds = (s1_ds + [""] * n)[:n]
        s2_ds = (s2_ds + [""] * n)[:n]
    s1_ts = sheet1_row["ts"]
    s2_ts = sheet2_row["ts"]
    s1_ts_n = parse_timestamp(s1_ts)
    s2_ts_n = parse_timestamp(s2_ts)
    s2_hw = sheet2_row["hardware"]
    hw_col = write_layout["hw_letter"]
    ts_col = write_layout["ts_letter"]
    ds_cols = [c["letter"] for c in write_layout["dataset_cols"]]

    def cell_range(col):
        # type: (str) -> str
        return "{0}!{1}{2}:{1}{2}".format(sheet1_id, col, row)

    writes = []  # type: List[Dict[str, Any]]

    def add_write(col, value):
        # type: (str, Any) -> None
        writes.append(
            {
                "range": cell_range(col),
                "values": [[as_plain_text(value)]],
            }
        )

    # 写入表 log时间戳 空 → 写硬件 + 全部数据集列 + 时间戳
    if not (s1_ts or "").strip():
        if s2_hw:
            add_write(hw_col, s2_hw)
        for col, val in zip(ds_cols, s2_ds):
            add_write(col, val)
        add_write(ts_col, s2_ts)
        return "fill_new", writes

    # 写入表有时间戳：仅当得分表更新才考虑
    if s2_ts_n is None:
        return "skip_stale", []
    if s1_ts_n is not None and s2_ts_n <= s1_ts_n:
        return "skip_stale", []

    s1_filled = filled_dataset_count(s1_ds)
    s2_filled = filled_dataset_count(s2_ds)

    if s2_filled >= s1_filled:
        if s2_hw:
            add_write(hw_col, s2_hw)
        for col, val in zip(ds_cols, s2_ds):
            add_write(col, val)
        add_write(ts_col, s2_ts)
        return "overwrite", writes

    # 只补空数据集；不改时间戳；硬件若空则可写
    changed = False
    for col, old, new in zip(ds_cols, s1_ds, s2_ds):
        if (old or "").strip():
            continue
        if not (new or "").strip():
            continue
        add_write(col, new)
        changed = True
    if s2_hw and not (sheet1_row.get("hardware") or "").strip():
        add_write(hw_col, s2_hw)
        changed = True
    if not changed:
        return "skip_noop", []
    return "partial", writes


def run_sync(args):
    # type: (argparse.Namespace) -> int
    persons, want_all_persons = resolve_test_persons(args.test_person)
    models = parse_multi_values(args.models)
    series = parse_multi_values(args.series)
    hardwares_raw = parse_multi_values(args.hardware)
    hardwares = []  # type: List[str]
    for h in hardwares_raw:
        hardwares.append(normalize_hardware(h, require=True))

    if not persons and not want_all_persons and not models and not series:
        print(
            "错误: 必须提供 --test-person/-tps、--models/-ms、--series/-ss 至少其一",
            file=sys.stderr,
        )
        return 2

    creds = load_feishu_creds(args.creds)
    token = get_feishu_token(creds["app_id"], creds["app_secret"])

    # 表1 = 得分表（只读）；表2 = 写入表（可写）
    score_url = (args.score_url or DEFAULT_SCORE_URL).strip()
    ss_score = resolve_spreadsheet_token(score_url, token)
    score_sheets = list_spreadsheet_sheets(ss_score, token)
    sh1 = int(args.sheet1) if args.sheet1 is not None else DEFAULT_SCORE_SHEET_INDEX
    sid_score, score_title = pick_sheet_by_index(score_sheets, sh1)
    print(
        "读取表1(得分) {0} -sh1={1} sheet={2} title={3!r}（只读）…".format(
            ss_score, sh1, sid_score, score_title
        ),
        file=sys.stderr,
    )
    v_score = fetch_sheet_range(
        ss_score, sid_score, token, end_col=FETCH_END_COL
    )
    score_layout = detect_score_layout(v_score)
    print(
        "表1表头 {0}".format(format_layout_summary(score_layout)),
        file=sys.stderr,
    )

    write_folder = (args.write_folder or DEFAULT_WRITE_FOLDER).strip()
    sh2 = int(args.sheet2) if args.sheet2 is not None else None
    ss_write, sid_write, write_desc = resolve_write_sheet_auto(
        write_folder, score_title, token, write_sheet_index=sh2
    )
    print(
        "定位表2(写入) {0}{1} …".format(
            write_desc,
            " (-sh2={0})".format(sh2) if sh2 is not None else "",
        ),
        file=sys.stderr,
    )
    print(
        "读取表2(写入) {0} sheet={1} …".format(ss_write, sid_write),
        file=sys.stderr,
    )
    v_write = fetch_sheet_range(
        ss_write, sid_write, token, end_col=FETCH_END_COL
    )
    write_layout = detect_write_layout(v_write)
    print(
        "表2表头 {0}".format(format_layout_summary(write_layout)),
        file=sys.stderr,
    )

    # 变量名沿用：rows1=写入表行，rows2=得分表行（匹配载荷仍叫 resolve_sheet2_payload）
    all_write_rows = load_sheet1_rows(v_write, write_layout)
    if want_all_persons:
        persons = collect_all_test_persons(all_write_rows)
        print(
            "tps=all → 测试人员({0}): {1}".format(len(persons), ",".join(persons)),
            file=sys.stderr,
        )
    rows1 = filter_sheet1_rows(
        all_write_rows, persons, models, series, hardwares
    )
    rows2 = load_sheet2_rows(v_score, score_layout)
    ss1 = ss_write
    sid1 = sid_write

    stats = {
        "selected": len(rows1),
        "fill_new": 0,
        "overwrite": 0,
        "partial": 0,
        "skipped_no_model": 0,
        "skipped_stale": 0,
        "skipped_noop": 0,
        "skipped_ambiguous": 0,
    }
    unmatched = []  # type: List[str]
    all_writes = []  # type: List[Dict[str, Any]]
    actions_log = []  # type: List[str]

    for r1 in rows1:
        s2 = resolve_sheet2_payload(r1, rows2, write_layout)
        if s2 is None:
            # 区分歧义与无命中：再查是否有多模型 top
            scored = []
            for cand in rows2:
                sc = score_sheet2_candidate(r1["model"], r1["dtype"], cand["model"])
                if sc is not None:
                    scored.append((sc, cand))
            if scored:
                scored.sort(key=lambda x: -x[0])
                top_score = scored[0][0]
                uniq = {
                    x["model"]
                    for sc, x in scored
                    if abs(sc - top_score) < 1e-6
                }
                if len(uniq) > 1:
                    stats["skipped_ambiguous"] += 1
                    actions_log.append(
                        "SKIP_AMBIG row={0} model={1} dtype={2} cands={3}".format(
                            r1["row"], r1["model"], r1["dtype"], sorted(uniq)[:5]
                        )
                    )
                    continue
            stats["skipped_no_model"] += 1
            key = "{0}|{1}".format(r1["model"], r1["dtype"])
            if key not in unmatched:
                unmatched.append(key)
            actions_log.append(
                "SKIP_NO_MODEL row={0} model={1} dtype={2} person={3}".format(
                    r1["row"], r1["model"], r1["dtype"], r1["person"]
                )
            )
            continue

        action, writes = plan_row_writes(r1, s2, sid1, write_layout)
        if action == "skip_stale":
            stats["skipped_stale"] += 1
        elif action == "skip_noop":
            stats["skipped_noop"] += 1
        elif action in ("fill_new", "overwrite", "partial"):
            stats[action] += 1
            all_writes.extend(writes)
        else:
            stats["skipped_noop"] += 1

        kind = s2.get("kind") or ""
        if action.startswith("skip"):
            actions_log.append(
                "{0} row={1} model={2} → s2={3} kind={4} node={5} hw={6}".format(
                    action.upper(),
                    r1["row"],
                    r1["model"],
                    s2["model"],
                    kind,
                    s2["node"],
                    s2["hardware"],
                )
            )
            continue

        actions_log.append(
            "{0} row={1} model={2} dtype={3} → s2={4} kind={5} node={6} "
            "hw={7} ts={8} tag={9} ds={10} writes={11}".format(
                action.upper(),
                r1["row"],
                r1["model"],
                r1["dtype"],
                s2["model"],
                kind,
                s2["node"],
                s2["hardware"],
                s2["ts"],
                s2.get("error_tag") or "-",
                s2.get("datasets"),
                len(writes),
            )
        )

    mode = "APPLY" if args.do else "DRY-RUN"
    print("=== {0} ===".format(mode))
    print(
        "filters: tps={0} ms={1} ss={2} h={3}".format(
            persons or "-", models or "-", series or "-", hardwares or "-"
        )
    )
    print(
        "selected={selected} fill_new={fill_new} overwrite={overwrite} "
        "partial={partial} skipped_no_model={skipped_no_model} "
        "skipped_ambiguous={skipped_ambiguous} skipped_stale={skipped_stale} "
        "skipped_noop={skipped_noop} write_cells={wc}".format(
            wc=len(all_writes), **stats
        )
    )
    if unmatched:
        print("unmatched models ({0}):".format(len(unmatched)))
        for u in unmatched[:50]:
            print("  - {0}".format(u))
        if len(unmatched) > 50:
            print("  … +{0} more".format(len(unmatched) - 50))

    if args.verbose:
        for line in actions_log:
            print(line)

    if args.do:
        if all_writes:
            # 分批写入，避免单次过大
            batch = 50
            total = 0
            for i in range(0, len(all_writes), batch):
                chunk = all_writes[i : i + batch]
                total += write_sheet_values_batch(ss1, chunk, token)
            print("wrote batches, ranges={0}".format(len(all_writes)))
        else:
            print("no cells to write")
    else:
        print("dry-run only; pass -do to write 表2 (表1 得分表只读)")

    return 0


def build_parser():
    # type: () -> argparse.ArgumentParser
    parser = argparse.ArgumentParser(
        description=(
            "只读飞书表1（得分表），按规则回填表2（写入表）。"
            "未匹配不改表2；表1永不写入。"
        ),
        add_help=False,
    )
    parser.add_argument(
        "--help",
        action="help",
        help="显示帮助",
    )
    parser.add_argument(
        "--test-person",
        "-tps",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "写入表 C 列测试人员，可重复或逗号分隔；"
            "简称: shipf/yx=石鹏飞,mss=马赛赛,gbj=郭冰洁,zhumc=朱明翠,"
            "huyq=胡雅晴,zhaozg=赵自广,wenrh=温瑞华,shantf=单腾飞,"
            "guoy=郭祎,lijh=李嘉昊,chenfd=陈飞达；all/全部=所有非空人员"
        ),
    )
    parser.add_argument(
        "--models",
        "-ms",
        action="append",
        default=[],
        metavar="MODEL",
        help="写入表 A 列模型精确筛，可重复或逗号分隔",
    )
    parser.add_argument(
        "--series",
        "-ss",
        action="append",
        default=[],
        metavar="SERIES",
        help="写入表 A 列系列前缀/包含，可重复或逗号分隔",
    )
    parser.add_argument(
        "--hardware",
        "-h",
        action="append",
        default=[],
        metavar="HW",
        help="可选：写入表 F 硬件二次过滤，别名同 HARDWARE_SPECS",
    )
    parser.add_argument(
        "--sheet1",
        "-sh1",
        type=int,
        default=DEFAULT_SCORE_SHEET_INDEX,
        metavar="N",
        help="得分表（表1）第 N 个子表，默认 1",
    )
    parser.add_argument(
        "--sheet2",
        "-sh2",
        type=int,
        default=None,
        metavar="N",
        help="写入表（表2）第 N 个子表；不传则按批次日期匹配，否则默认 2",
    )
    parser.add_argument(
        "--score-url",
        default=DEFAULT_SCORE_URL,
        help="得分表（表1）链接，默认 wiki 评测得分",
    )
    parser.add_argument(
        "--write-folder",
        default=DEFAULT_WRITE_FOLDER,
        help="写入表（表2）云盘根目录，用于自动定位框架/版本表",
    )
    parser.add_argument(
        "--creds",
        default=None,
        help="飞书凭据 JSON，默认 ~/.dcu_nodes_creds",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="只打印计划（默认）",
    )
    parser.add_argument(
        "-do",
        dest="do",
        action="store_true",
        help="真正写入表2",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="打印每行 action",
    )
    return parser


def main(argv=None):
    # type: (Optional[List[str]]) -> int
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.do:
        args.dry_run = False
    try:
        return run_sync(args)
    except Exception as exc:
        print("ERROR: {0}".format(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
