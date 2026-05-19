import lark_oapi as lark
import json
import re
import logging
import pandas as pd
import sys
import os
import time
import traceback
import warnings
import webbrowser
from os import environ
from datetime import datetime
from dotenv import load_dotenv
from lark_oapi.api.task.v2 import *
from lark_oapi.api.contact.v3 import *
from lark_oapi.api.authen.v1 import *
from lark_oapi.api.drive.v1 import *
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager

warnings.filterwarnings("ignore", category=FutureWarning)

# ── Config ─────────────────────────────────────────────────────
if getattr(sys, "frozen", False):
    _base_dir = os.path.dirname(sys.executable)
    env_path = os.path.join(_base_dir, ".env")
else:
    _base_dir = os.getcwd()
    env_path = os.path.join(os.path.dirname(sys.argv[0]), ".env")
load_dotenv(env_path)

APP_ID = environ.get("APP_ID")
APP_SECRET = environ.get("APP_SECRET")
DEFAULT_TASKLIST_GUID = environ.get("TASKLIST_GUID")  # 可选

# Output directory
_OUTPUT_DIR = os.path.join(_base_dir, "output")
_STATE_DIR = os.path.join(_OUTPUT_DIR, ".state")

os.makedirs(_OUTPUT_DIR, exist_ok=True)
os.makedirs(_STATE_DIR, exist_ok=True)
_log_path = os.path.join(_STATE_DIR, "lark.log")
_file_handler = logging.FileHandler(_log_path, encoding="utf-8")
_file_handler.setLevel(logging.DEBUG)
_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
lark.logger.addHandler(_file_handler)
lark.logger.propagate = False

_user_name_cache = {}
_external_user_names = {}
_external_users_path = os.path.join(_base_dir, "external_users.json")
if os.path.isfile(_external_users_path):
    try:
        with open(_external_users_path, "r", encoding="utf-8") as f:
            _external_user_names = json.load(f)
    except Exception:
        pass
_section_name_cache = {}
_option_name_cache = {}  # {tasklist_guid: {field_guid: {opt_guid: opt_name}}}
_image_url_cache = {}  # {file_token: url}
_drive_api_ok = True  # set to False after first failed drive API call

_TOKEN_CACHE = os.path.join(_STATE_DIR, ".token_cache")


# ── OAuth ──────────────────────────────────────────────────────
def _oidc_client():
    return (
        lark.Client.builder()
        .app_id(APP_ID)
        .app_secret(APP_SECRET)
        .log_level(lark.LogLevel.WARNING)
        .build()
    )


@contextmanager
def get_redirect_url():
    redirect_url = (
        f"https://open.feishu.cn/open-apis/authen/v1/index"
        f"?app_id={APP_ID}&redirect_uri=https://open.feishu.cn/app/{APP_ID}/safe&state="
    )
    webbrowser.open(redirect_url)
    redirected_url = input(
        "请复制登陆后的浏览器地址栏中的 URL 并粘贴在这里，然后按 Enter 键继续："
    )
    yield redirected_url


def get_code_from_redirect_url():
    with get_redirect_url() as redirected_url:
        parsed_url = urlparse(redirected_url)
        code = parse_qs(parsed_url.query).get("code")
        if not code:
            raise ValueError("请检查登陆情况和 URL 是否复制正确并重新启动程序")
        return code[0]


def get_user_access_token(code):
    """OAuth login, returns (access_token, refresh_token)."""
    request = (
        CreateOidcAccessTokenRequest.builder()
        .request_body(
            CreateOidcAccessTokenRequestBody.builder()
            .grant_type("authorization_code")
            .code(code)
            .build()
        )
        .build()
    )
    response = _oidc_client().authen.v1.oidc_access_token.create(request)
    if not response.success():
        lark.logger.error(
            f"获取 User Access Token 失败，code: {response.code}, msg: {response.msg}"
        )
        sys.exit(1)
    return response.data.access_token, response.data.refresh_token


def try_refresh_token():
    """Try to get access_token from cached refresh_token. Returns None if unavailable."""
    if not os.path.exists(_TOKEN_CACHE):
        return None
    try:
        with open(_TOKEN_CACHE, "r") as f:
            cached = json.load(f)
            refresh = cached.get("refresh_token")
    except (json.JSONDecodeError, KeyError):
        return None

    if not refresh:
        return None

    request = (
        CreateOidcRefreshAccessTokenRequest.builder()
        .request_body(
            CreateOidcRefreshAccessTokenRequestBody.builder()
            .grant_type("refresh_token")
            .refresh_token(refresh)
            .build()
        )
        .build()
    )
    response = _oidc_client().authen.v1.oidc_refresh_access_token.create(request)
    if not response.success():
        os.remove(_TOKEN_CACHE)
        return None

    # Save rotated refresh_token
    new_refresh = response.data.refresh_token
    if new_refresh:
        with open(_TOKEN_CACHE, "w") as f:
            json.dump({"refresh_token": new_refresh}, f)

    return response.data.access_token


def save_token_cache(refresh_token):
    with open(_TOKEN_CACHE, "w") as f:
        json.dump({"refresh_token": refresh_token}, f)


# ── Client helpers ──────────────────────────────────────────────
def init_client():
    log_level = (
        lark.LogLevel.WARNING
    )
    return lark.Client.builder().enable_set_token(True).log_level(log_level).build()


def make_option(token):
    return lark.RequestOption.builder().user_access_token(token).build()


# ── Time ───────────────────────────────────────────────────────
def time_change(unix_time):
    if not unix_time:
        return None
    ts = int(unix_time) / 1000
    dt = datetime.fromtimestamp(ts)
    return None if dt.strftime("%Y-%m-%d %H:%M:%S") == "1970-01-01 08:00:00" else dt


# ── User name resolution ───────────────────────────────────────
def get_name_by_user_id(client, option, user_id):
    if not user_id:
        return None
    if user_id in _user_name_cache:
        return _user_name_cache[user_id]

    # Try open_id first, then union_id — members from custom fields may use either
    for id_type in ("open_id", "union_id"):
        request = (
            GetUserRequest.builder()
            .user_id(user_id)
            .user_id_type(id_type)
            .department_id_type("open_department_id")
            .build()
        )
        response = client.contact.v3.user.get(request, option)
        if response.success():
            data = json.loads(lark.JSON.marshal(response.data, indent=4))
            name = data.get("user", {}).get("name")
            _user_name_cache[user_id] = name
            return name

    # Last fallback: check external_users.json manual mapping
    if user_id in _external_user_names:
        name = _external_user_names[user_id]
        _user_name_cache[user_id] = name
        return name

    _user_name_cache[user_id] = None
    return None


def get_member_names(client, option, members):
    if not members:
        return None
    names = []
    for m in members:
        if m.role == "assignee":
            # Pre-populated name from Task API (works for external users too)
            if m.name:
                names.append(m.name)
            else:
                n = get_name_by_user_id(client, option, m.id)
                names.append(n if n else m.id or "")
    return "、".join(names) if names else None


# ── Section ────────────────────────────────────────────────────
def get_section_name(client, option, section_guid):
    if not section_guid:
        return None
    if section_guid in _section_name_cache:
        return _section_name_cache[section_guid]
    request = (
        GetSectionRequest.builder()
        .section_guid(section_guid)
        .user_id_type("open_id")
        .build()
    )
    response = client.task.v2.section.get(request, option)
    name = response.data.section.name if response and response.success() else None
    _section_name_cache[section_guid] = name
    return name


def get_section_guid(tasklists):
    if tasklists:
        for tl in tasklists:
            return tl.section_guid
    return None


# ── Custom field value extraction ──────────────────────────────
def _unwrap_i18n(v):
    """Convert I18nText / wrapped objects to plain string."""
    if v is None or isinstance(v, str):
        return v
    if hasattr(v, "zh_cn") and v.zh_cn:
        return v.zh_cn
    if hasattr(v, "en_us") and v.en_us:
        return v.en_us
    if hasattr(v, "name"):
        inner = v.name
        if isinstance(inner, str):
            return inner
        return _unwrap_i18n(inner)
    return str(v)


def _extract_file_tokens(text):
    """Extract Feishu file/image tokens and format links from rich text JSON."""
    if not text:
        return [], text

    tokens = []
    plain_text = text

    # Try JSON rich text format (blocks) — only if looks like JSON
    if not text.lstrip().startswith("{"):
        return tokens, plain_text

    try:
        doc = json.loads(text)
        parts = []
        blocks = doc.get("blocks") or doc.get("content") or []
        if isinstance(blocks, list):
            for block in blocks:
                btype = block.get("type", "")
                if btype == "image":
                    ft = (block.get("file_token") or block.get("image_key")
                          or block.get("token") or "")
                    if ft:
                        tokens.append(ft)
                        parts.append(f"[图片: {ft}]")
                    else:
                        parts.append("[图片]")
                elif btype == "text":
                    els = block.get("elements") or block.get("text") or []
                    for el in els:
                        if isinstance(el, dict):
                            etype = el.get("type", "")
                            if etype == "image":
                                ft = (el.get("file_token") or el.get("image_key")
                                      or el.get("token") or "")
                                if ft:
                                    tokens.append(ft)
                                    parts.append(f"[图片: {ft}]")
                                else:
                                    parts.append("[图片]")
                            elif etype == "link":
                                url = el.get("url") or el.get("href") or ""
                                link_text = el.get("text") or url
                                if url:
                                    parts.append(f"{link_text} ({url})")
                                else:
                                    parts.append(link_text)
                            elif "text" in el:
                                parts.append(el["text"])
                            else:
                                parts.append(str(el))
                        elif isinstance(el, str):
                            parts.append(el)
                elif "text" in block:
                    parts.append(str(block["text"]))
            if parts:
                plain_text = "".join(parts)
    except (ValueError, TypeError, AttributeError):
        pass

    # Regex fallback: find file/image tokens in plain text
    found = re.findall(
        r'(img(?:age)?_v2_[\w-]+|file_v2_[\w-]+|box\w{20,})', plain_text
    )
    for t in found:
        if t not in tokens:
            tokens.append(t)

    return tokens, plain_text


def _resolve_image_urls(file_tokens, client, option):
    """Batch-resolve file tokens to temporary download URLs."""
    global _drive_api_ok
    if not file_tokens:
        return {}

    uncached = [t for t in file_tokens if t not in _image_url_cache]
    if uncached and _drive_api_ok:
        try:
            req = (
                BatchGetTmpDownloadUrlMediaRequest.builder()
                .file_tokens(uncached)
                .build()
            )
            resp = client.drive.v1.media.batch_get_tmp_download_url(req, option)
            if resp.success() and resp.data.tmp_download_urls:
                for item in resp.data.tmp_download_urls:
                    if item.file_token and item.tmp_download_url:
                        _image_url_cache[item.file_token] = item.tmp_download_url
        except Exception:
            _drive_api_ok = False

    # Fallback for uncached tokens: direct download URL
    for t in uncached:
        if t not in _image_url_cache:
            _image_url_cache[t] = (
                f"https://open.feishu.cn/open-apis/drive/v1/medias/{t}/download"
            )

    return {t: _image_url_cache.get(t, "") for t in file_tokens}


def _process_rich_content(text, client, option):
    """Process rich text content: extract images, return text with image URLs."""
    if not text:
        return text

    tokens, plain = _extract_file_tokens(text)
    if not tokens:
        return plain

    urls = _resolve_image_urls(tokens, client, option)
    result = plain
    for t, url in urls.items():
        if url:
            result = result.replace(t, url)
    return result


def fetch_custom_field_settings(client, option, tasklist_guid):
    """Fetch custom field definitions and build {field_guid: {opt_guid: opt_name}}."""
    if tasklist_guid in _option_name_cache:
        return _option_name_cache[tasklist_guid]

    lookup = {}
    page_token = None
    while True:
        req = (
            ListCustomFieldRequest.builder()
            .user_id_type("open_id")
            .resource_type("tasklist")
            .resource_id(tasklist_guid)
            .page_size(100)
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.custom_field.list(req.build(), option)
        if not resp.success():
            lark.logger.error(f"获取自定义字段失败: {resp.code} {resp.msg}")
            break
        for cf in resp.data.items:
            opts = None
            if cf.single_select_setting and cf.single_select_setting.options:
                opts = cf.single_select_setting.options
            elif cf.multi_select_setting and cf.multi_select_setting.options:
                opts = cf.multi_select_setting.options
            if opts:
                lookup[cf.guid] = {o.guid: o.name for o in opts if o.guid}
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token

    _option_name_cache[tasklist_guid] = lookup
    return lookup


def extract_custom_field_value(field, option_lookup=None, client=None, option=None):
    t = field.type
    if t == "text":
        return field.text_value
    elif t == "number":
        return field.number_value
    elif t == "datetime":
        raw = field.datetime_value
        if raw:
            try:
                return datetime.fromtimestamp(int(raw) / 1000)
            except (ValueError, TypeError, OSError):
                return raw
        return None
    elif t == "single_select":
        v = field.single_select_value
        if v is None:
            return None
        if option_lookup and field.guid in option_lookup:
            name = option_lookup[field.guid].get(v)
            if name:
                return name
        return v
    elif t == "multi_select":
        if field.multi_select_value:
            vals = []
            opt_map = option_lookup.get(field.guid, {}) if option_lookup else {}
            for o in field.multi_select_value:
                vals.append(opt_map.get(o, o))
            return "、".join(str(v) for v in vals if v)
        return None
    elif t == "member" and field.member_value:
        def _resolve_name(m):
            # Could be Member object, dict, or plain string
            if isinstance(m, str):
                uid = m
                mtype = None
                mname = None
            elif hasattr(m, "id"):
                uid = m.id
                mtype = getattr(m, "type", None)
                mname = getattr(m, "name", None)
                if mname:
                    return mname
            elif isinstance(m, dict):
                uid = m.get("id", "")
                mtype = m.get("type")
                mname = m.get("name")
                if mname:
                    return mname
            else:
                return str(m)

            if not uid:
                return ""
            # Only resolve user-type members; departments/groups don't have user names
            if client and option and uid and (mtype is None or mtype == "user"):
                name = get_name_by_user_id(client, option, uid)
                return name if name else uid
            return uid

        if isinstance(field.member_value, list):
            return "、".join(_resolve_name(m) for m in field.member_value)
        return _resolve_name(field.member_value)
    return None


# ── Paginated list fetchers ────────────────────────────────────
def fetch_all_tasks(client, option, tasklist_guid):
    items = []
    page_token = None
    while True:
        req = (
            TasksTasklistRequest.builder()
            .tasklist_guid(tasklist_guid)
            .page_size(100)
            .user_id_type("open_id")
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.tasklist.tasks(req.build(), option)
        if not resp.success():
            lark.logger.error(f"获取任务列表失败: {resp.code} {resp.msg}")
            break
        items.extend(resp.data.items)
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token
    return items


def fetch_all_subtasks(client, option, task_guid):
    items = []
    page_token = None
    while True:
        req = (
            ListTaskSubtaskRequest.builder()
            .task_guid(task_guid)
            .page_size(50)
            .user_id_type("open_id")
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.task_subtask.list(req.build(), option)
        if not resp.success():
            lark.logger.error(f"获取子任务失败: {resp.code} {resp.msg}")
            break
        items.extend(resp.data.items)
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token
    return items


def fetch_comments(client, option, task_guid):
    items = []
    page_token = None
    while True:
        req = (
            ListCommentRequest.builder()
            .resource_id(task_guid)
            .resource_type("task")
            .page_size(50)
            .user_id_type("open_id")
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.comment.list(req.build(), option)
        if not resp.success():
            break
        items.extend(resp.data.items)
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token
    return items


def fetch_attachments(client, option, task_guid):
    items = []
    page_token = None
    while True:
        req = (
            ListAttachmentRequest.builder()
            .resource_id(task_guid)
            .resource_type("task")
            .page_size(50)
            .user_id_type("open_id")
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.attachment.list(req.build(), option)
        if not resp.success():
            break
        items.extend(resp.data.items)
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token
    return items


def fetch_all_tasklists(client, option):
    """List all tasklists the user has access to."""
    items = []
    page_token = None
    while True:
        req = (
            ListTasklistRequest.builder()
            .page_size(50)
            .user_id_type("open_id")
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.tasklist.list(req.build(), option)
        if not resp.success():
            lark.logger.error(f"获取任务清单列表失败: {resp.code} {resp.msg}")
            break
        items.extend(resp.data.items)
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token
    return items


def fetch_all_sections(client, option, tasklist_guid):
    """List all sections in the tasklist."""
    items = []
    page_token = None
    while True:
        req = (
            ListSectionRequest.builder()
            .resource_id(tasklist_guid)
            .resource_type("tasklist")
            .page_size(50)
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.section.list(req.build(), option)
        if not resp.success():
            lark.logger.error(f"获取分组列表失败: {resp.code} {resp.msg}")
            break
        items.extend(resp.data.items)
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token
    return items


def fetch_tasks_by_section(client, option, section_guid):
    """Fetch tasks in a specific section (handles pagination)."""
    items = []
    page_token = None
    while True:
        req = (
            TasksSectionRequest.builder()
            .section_guid(section_guid)
            .page_size(100)
            .user_id_type("open_id")
        )
        if page_token:
            req.page_token(page_token)
        resp = client.task.v2.section.tasks(req.build(), option)
        if not resp.success():
            lark.logger.error(f"获取分组任务失败: {resp.code} {resp.msg}")
            break
        items.extend(resp.data.items)
        if not resp.data.has_more:
            break
        page_token = resp.data.page_token
    return items


# ── Manifest / Progress persistence ──────────────────────────────
def _manifest_path(tasklist_guid):
    return os.path.join(_STATE_DIR, f".manifest_{tasklist_guid}")


def load_manifest(tasklist_guid):
    """Return {section_guid: {'name': ..., 'guids': list}} from manifest file."""
    path = _manifest_path(tasklist_guid)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r") as f:
            raw = json.load(f)
        return {
            k: {"name": v["name"], "guids": v["guids"]}
            for k, v in raw.get("sections", {}).items()
        }
    except (json.JSONDecodeError, KeyError):
        return {}


def save_manifest_entry(tasklist_guid, section_guid, section_name, guids):
    """Add/update a section entry in manifest with exported GUIDs."""
    manifest = load_manifest(tasklist_guid)
    manifest[section_guid] = {"name": section_name, "guids": list(guids) if isinstance(guids, set) else guids}
    data = {"sections": manifest}
    with open(_manifest_path(tasklist_guid), "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _progress_path(tasklist_guid, section_key):
    return os.path.join(_STATE_DIR, f".progress_{tasklist_guid}_{section_key}")


def load_progress(tasklist_guid, section_key):
    """Return set of already-processed task GUIDs."""
    path = _progress_path(tasklist_guid, section_key)
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r") as f:
            return set(json.load(f).get("guids", []))
    except (json.JSONDecodeError, KeyError):
        return set()


def save_progress(tasklist_guid, section_key, guids):
    """Save processed GUIDs to progress file."""
    with open(_progress_path(tasklist_guid, section_key), "w") as f:
        json.dump({"guids": list(guids)}, f)


def clear_progress(tasklist_guid, section_key):
    path = _progress_path(tasklist_guid, section_key)
    if os.path.exists(path):
        os.remove(path)


def _write_log(path, lines):
    """Write export operation log to TXT file."""
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except Exception:
        pass


def _obj_to_dict(obj):
    """Convert SDK object to plain dict recursively."""
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, list):
        return [_obj_to_dict(v) for v in obj]
    if hasattr(obj, "__dict__"):
        d = {}
        for k, v in obj.__dict__.items():
            if k.startswith("_"):
                continue
            d[k] = _obj_to_dict(v)
        return d
    return str(obj)


def get_task_detail(client, option, task_guid):
    request = (
        GetTaskRequest.builder()
        .task_guid(task_guid)
        .user_id_type("open_id")
        .build()
    )
    response = client.task.v2.task.get(request, option)
    if not response.success():
        lark.logger.error(
            f"获取任务详情失败 {task_guid}: {response.code} {response.msg}"
        )
        return None
    return response.data.task


# ── Formatting ─────────────────────────────────────────────────
def format_comments_for_cell(comments, client, option):
    lines = []
    for c in comments:
        author = (
            get_name_by_user_id(client, option, c.creator.id) or c.creator.id
            if c.creator
            else "未知"
        )
        ts = time_change(c.created_at)
        lines.append(
            f"[{author}] ({ts}): {_process_rich_content(c.content, client, option)}"
        )
    return "\n---\n".join(lines) if lines else None


def format_attachments_for_cell(attachments, client, option):
    tokens = [a.file_token for a in attachments if a.file_token]
    url_map = _resolve_image_urls(tokens, client, option) if tokens else {}
    lines = []
    for a in attachments:
        url = a.url or url_map.get(a.file_token, "")
        lines.append(f"{a.name} ({url})" if url else a.name)
    return "\n".join(lines) if lines else None


# ── Task processing ────────────────────────────────────────────
def process_task(client, option, option_lookup=None, task_guid=None, task_obj=None, is_subtask=False):
    task = task_obj if task_obj is not None else get_task_detail(client, option, task_guid)
    if task is None:
        return None

    section_guid = get_section_guid(task.tasklists)

    row = {
        "分组": get_section_name(client, option, section_guid),
        "任务项": task.summary or "",
        "任务描述": _process_rich_content(task.description, client, option),
        "任务状态": task.status,
        "创建人": get_name_by_user_id(client, option, task.creator.id) or task.creator.id
        if task.creator
        else None,
        "任务创建时间": time_change(task.created_at),
        "负责人": get_member_names(client, option, task.members),
        "开始时间": time_change(task.start.timestamp) if task.start else None,
        "截止时间": time_change(task.due.timestamp) if task.due else None,
        "完成时间": time_change(task.completed_at),
        "是否为里程碑": "是" if task.is_milestone else None,
        "子任务数": task.subtask_count if task.subtask_count else None,
        "来源平台": task.origin.platform_i18n_name if task.origin else None,
        "任务链接": task.url,
        "父任务GUID": task.parent_task_guid,
        "IsSubtask": is_subtask,
    }

    if task.custom_fields:
        for field in task.custom_fields:
            row[f"自定义字段: {field.name}"] = extract_custom_field_value(
                field, option_lookup, client, option
            )

    return row


# ── Excel ──────────────────────────────────────────────────────
def build_excel(rows):
    df = pd.DataFrame(rows)
    df = df.dropna(how="all", axis=1)

    # Convert datetime columns to formatted strings
    for col in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[col]):
            df[col] = df[col].dt.strftime("%Y-%m-%d %H:%M:%S")

    # None/NaN -> empty string
    df = df.fillna("")

    # Convert SDK objects (I18nText etc.) to plain strings
    def _to_str(v):
        if v is None or v == "":
            return ""
        if isinstance(v, str):
            return v
        if hasattr(v, "zh_cn") and getattr(v, "zh_cn"):
            return v.zh_cn
        if hasattr(v, "en_us") and getattr(v, "en_us"):
            return v.en_us
        return str(v)

    for col in df.columns:
        df[col] = df[col].apply(_to_str)

    static_order = [
        "分组",
        "任务项",
        "任务描述",
        "任务状态",
        "创建人",
        "任务创建时间",
        "负责人",
        "开始时间",
        "截止时间",
        "完成时间",
        "是否为里程碑",
        "子任务数",
        "来源平台",
        "任务链接",
        "父任务GUID",
        "评论",
        "附件",
    ]

    present_static = [c for c in static_order if c in df.columns]
    custom_cols = sorted(
        [c for c in df.columns if c not in static_order and c != "IsSubtask"]
    )
    final_cols = present_static + custom_cols
    if "IsSubtask" in df.columns:
        final_cols.append("IsSubtask")

    return df[final_cols]


def write_to_excel(df, file_path):
    # df is already cleaned (empty strings for missing values)
    writer = pd.ExcelWriter(file_path, engine="xlsxwriter")
    df.to_excel(writer, sheet_name="Sheet1", index=False)

    workbook = writer.book
    worksheet = writer.sheets["Sheet1"]

    # Formats
    header_fmt = workbook.add_format({
        "bold": True,
        "bg_color": "#404040",
        "font_color": "white",
        "font_name": "Calibri",
        "font_size": 10,
        "border": 1,
        "text_wrap": False,
        "valign": "vcenter",
    })

    row_fmt = workbook.add_format({
        "font_name": "Calibri",
        "font_size": 10,
        "valign": "top",
        "text_wrap": True,
        "border": 1,
    })

    zebra_fmt = workbook.add_format({
        "font_name": "Calibri",
        "font_size": 10,
        "valign": "top",
        "text_wrap": True,
        "bg_color": "#F5F5F5",
        "border": 1,
    })

    # Apply header format to each column
    for col_num, col_name in enumerate(df.columns):
        worksheet.write(0, col_num, col_name, header_fmt)

    # Apply row formatting with zebra striping + fixed row height
    data_row_h = 15
    for row_num in range(len(df)):
        fmt = zebra_fmt if row_num % 2 == 0 else row_fmt
        worksheet.set_row(row_num + 1, data_row_h)
        for col_num in range(len(df.columns)):
            val = df.iloc[row_num, col_num]
            worksheet.write(row_num + 1, col_num, val, fmt)

    worksheet.set_row(0, 20)  # header row

    # Auto-fit column widths (cap between 8 and 55)
    for col_num, col_name in enumerate(df.columns):
        max_w = sum(2 if '一' <= c <= '鿿' else 1 for c in str(col_name))
        for row_num in range(len(df)):
            val = str(df.iloc[row_num, col_num])
            if len(val) > 100:
                val = val[:100]
            w = sum(2 if '一' <= c <= '鿿' else 1 for c in val)
            max_w = max(max_w, w)
        worksheet.set_column(col_num, col_num, max(8, min(max_w + 2, 55)))

    # Freeze header row
    worksheet.freeze_panes(1, 0)

    # Hide IsSubtask column
    if "IsSubtask" in df.columns:
        col_idx = df.columns.get_loc("IsSubtask")
        worksheet.set_column(col_idx, col_idx, None, None, {"hidden": True})

    # Auto-filter
    worksheet.autofilter(0, 0, len(df), len(df.columns) - 1)

    writer.close()


# ── Timer ──────────────────────────────────────────────────────
class LoadingTimer:
    def __init__(self):
        self.start_time = None

    def __enter__(self):
        self.start_time = time.time()
        print("正在加载中...\n")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            print("\n加载完成!")

    def update(self, current, total):
        if self.start_time:
            elapsed = int(time.time() - self.start_time)
            sys.stdout.write(f"\r已处理 {current}/{total} 个任务，耗时 {elapsed} 秒")
            sys.stdout.flush()


# ── Main ───────────────────────────────────────────────────────
def _login():
    user_token = try_refresh_token()
    if user_token:
        print("已通过缓存 token 自动登录\n")
        return user_token
    code = get_code_from_redirect_url()
    user_token, refresh_token = get_user_access_token(code)
    if refresh_token:
        save_token_cache(refresh_token)
    return user_token


def _pick_tasklist(client, option):
    """List tasklists, let user pick. Returns (guid, name)."""
    tasklists = fetch_all_tasklists(client, option)
    if not tasklists:
        guid = input("未找到任务清单，请手动输入 TASKLIST_GUID: ").strip()
        if not guid:
            sys.exit(1)
        return guid, guid

    default_idx = None
    if DEFAULT_TASKLIST_GUID:
        for idx, tl in enumerate(tasklists):
            if tl.guid == DEFAULT_TASKLIST_GUID:
                default_idx = idx
                break

    print("可导出的任务清单：")
    for idx, tl in enumerate(tasklists):
        marker = " [默认]" if idx == default_idx else ""
        print(f"  {idx + 1}. {tl.name}{marker}")
    print(f"  {len(tasklists) + 1}. 手动输入 GUID")

    while True:
        if default_idx is not None:
            choice = input(f"\n请选择 [默认 {default_idx + 1}]: ").strip()
            if not choice:
                return tasklists[default_idx].guid, tasklists[default_idx].name
        else:
            choice = input(f"\n请选择 [1-{len(tasklists) + 1}]: ").strip()

        try:
            n = int(choice)
            if 1 <= n <= len(tasklists):
                return tasklists[n - 1].guid, tasklists[n - 1].name
            elif n == len(tasklists) + 1:
                guid = input("请输入 TASKLIST_GUID: ").strip()
                if guid:
                    return guid, guid
        except (ValueError, EOFError):
            pass
        print("输入无效，请重新选择")


def _pick_section(client, option, tasklist_guid):
    """List sections, let user pick. Returns (section_guid, section_name).
    Returns (None, '全部') for export-all."""
    sections = fetch_all_sections(client, option, tasklist_guid)
    if not sections:
        print("未找到分组，将导出全部任务\n")
        return None, "全部"

    print("\n可导出分组：")
    for idx, s in enumerate(sections):
        print(f"  {idx + 1}. {s.name}")
    print(f"  {len(sections) + 1}. 全部（不筛选分组）")

    while True:
        try:
            choice = input(f"\n请选择分组编号 [1-{len(sections) + 1}]: ").strip()
            n = int(choice)
            if 1 <= n <= len(sections):
                s = sections[n - 1]
                return s.guid, s.name
            elif n == len(sections) + 1:
                return None, "全部"
        except (ValueError, EOFError):
            pass
        print("输入无效，请重新选择")


def _pick_mode(tasklist_guid, section_guid):
    """User picks export mode. Returns 'full' or 'incremental'."""
    manifest = load_manifest(tasklist_guid)
    if section_guid and section_guid in manifest:
        print("\n导出模式：")
        print("  1. 完整导出")
        print("  2. 增量导出（仅新增任务）")
        while True:
            choice = input("请选择 [1]: ").strip() or "1"
            if choice == "1":
                return "full"
            elif choice == "2":
                return "incremental"
            print("输入无效")
    return "full"


def _export_tasks(client, option, tasklist_guid, section_key, task_items, progress_done):
    """Core export loop. Returns (rows, exported_guids, interrupted)."""
    option_lookup = fetch_custom_field_settings(client, option, tasklist_guid)
    rows = []
    exported_guids = set()
    total = len(task_items)

    try:
        with LoadingTimer() as timer:
            with ThreadPoolExecutor(max_workers=8) as ex:
                for i, task_item in enumerate(task_items):
                    guid = task_item.guid

                    if guid in progress_done:
                        exported_guids.add(guid)
                        timer.update(i + 1, total)
                        continue

                    task = get_task_detail(client, option, guid)
                    if task is None:
                        continue

                    row_f = ex.submit(process_task, client, option, option_lookup, task_obj=task, is_subtask=False)
                    cmt_f = ex.submit(fetch_comments, client, option, guid)
                    att_f = ex.submit(fetch_attachments, client, option, guid)

                    row = row_f.result()
                    if row is None:
                        continue

                    comments = cmt_f.result()
                    if comments:
                        row["评论"] = format_comments_for_cell(comments, client, option)

                    attachments = att_f.result()
                    if attachments:
                        row["附件"] = format_attachments_for_cell(attachments, client, option)

                    rows.append(row)
                    exported_guids.add(guid)

                    # Subtasks
                    subtask_items = fetch_all_subtasks(client, option, guid)
                    if subtask_items:
                        sub_futures = {
                            ex.submit(get_task_detail, client, option, s.guid): s
                            for s in subtask_items
                        }
                        sub_tasks = {}
                        for f in as_completed(sub_futures):
                            s = sub_futures[f]
                            try:
                                sub_tasks[s.guid] = f.result()
                            except Exception:
                                pass

                        for sub in subtask_items:
                            sub_task = sub_tasks.get(sub.guid)
                            if sub_task is None:
                                continue

                            sr_f = ex.submit(
                                process_task, client, option, option_lookup,
                                task_obj=sub_task, is_subtask=True,
                            )
                            sc_f = ex.submit(fetch_comments, client, option, sub.guid)
                            sa_f = ex.submit(fetch_attachments, client, option, sub.guid)

                            sub_row = sr_f.result()
                            if sub_row is None:
                                continue

                            sub_comments = sc_f.result()
                            if sub_comments:
                                sub_row["评论"] = format_comments_for_cell(
                                    sub_comments, client, option
                                )

                            sub_attachments = sa_f.result()
                            if sub_attachments:
                                sub_row["附件"] = format_attachments_for_cell(sub_attachments, client, option)

                            rows.append(sub_row)
                            exported_guids.add(sub.guid)

                    save_progress(tasklist_guid, section_key, exported_guids)
                    timer.update(i + 1, total)

    except KeyboardInterrupt:
        print("\n用户中断，正在保存已处理的数据...")
        return rows, exported_guids, True
    except Exception as e:
        lark.logger.error(f"导出过程出错: {e}\n{traceback.format_exc()}")
        print(f"\n运行出错: {e}")
        print("正在保存已处理的数据...")
        return rows, exported_guids, True

    return rows, exported_guids, False


def main():
    user_token = _login()
    client = init_client()
    option = make_option(user_token)

    # 1. Pick tasklist
    tasklist_guid, tasklist_name = _pick_tasklist(client, option)

    # 2. Pick section
    section_guid, section_name = _pick_section(client, option, tasklist_guid)
    section_key = section_guid or "__all__"

    # 3. Pick mode
    mode = _pick_mode(tasklist_guid, section_guid)

    # 4. Setup logging
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_tl = tasklist_name.replace("/", "_").replace("\\", "_")
    safe_sec = section_name.replace("/", "_").replace("\\", "_")
    seg = f"{safe_tl}_{safe_sec}" if section_guid else safe_tl
    excel_name = f"{seg}_{ts}.xlsx"
    excel_path = os.path.join(_OUTPUT_DIR, excel_name)
    log_path = os.path.join(_OUTPUT_DIR, f"{seg}_{ts}.txt")

    mode_label = {"full": "完整导出", "incremental": "增量导出"}.get(mode, mode)
    sec_label = section_name if section_guid else "全部"

    log_lines = []
    def _log(line):
        print(line)
        log_lines.append(line)

    _log(f"导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    _log(f"任务清单: {tasklist_name} ({tasklist_guid})")
    _log(f"分组: {sec_label}")
    _log(f"模式: {mode_label}")
    _log("")

    # 5. Get task list
    if section_guid:
        task_items = fetch_tasks_by_section(client, option, section_guid)
    else:
        task_items = fetch_all_tasks(client, option, tasklist_guid)

    # 6. Incremental filter
    manifest = load_manifest(tasklist_guid) if mode == "incremental" else {}
    manifest_entry = manifest.get(section_guid or "__all__", {})
    known_guids = set(manifest_entry.get("guids", [])) if mode == "incremental" else set()
    skipped = 0
    if mode == "incremental" and known_guids:
        new_items = [t for t in task_items if t.guid not in known_guids]
        skipped = len(task_items) - len(new_items)
        task_items = new_items
        _log(f"增量模式: {skipped} 个任务已存在，{len(task_items)} 个待导出\n")

    if not task_items:
        if mode == "incremental":
            _log("没有新增任务，无变化。")
        else:
            _log("该清单/分组下没有任务。")
        _write_log(log_path, log_lines)
        return

    # 7. Resume checkpoint
    progress_done = load_progress(tasklist_guid, section_key)
    if progress_done:
        remain = len([t for t in task_items if t.guid not in progress_done])
        if remain == 0:
            _log("上次导出已完成，将重新导出。")
            progress_done = set()
        else:
            _log(f"检测到未完成的导出：{len(progress_done)} 个已完成，{remain} 个待处理。")
            resume = input("是否续传？[Y/n]: ").strip().lower()
            if resume == "n":
                progress_done = set()
                clear_progress(tasklist_guid, section_key)
            else:
                _log("将从断点继续...\n")

    # 8. Export

    rows, exported_guids, interrupted = [], set(), False
    try:
        rows, exported_guids, interrupted = _export_tasks(
            client, option, tasklist_guid, section_key, task_items, progress_done
        )

        # 9. Build Excel (write even if interrupted)
        if rows:
            df = build_excel(rows)
            write_to_excel(df, excel_path)

            # 10. Summary
            main_count = sum(1 for r in rows if not r.get("IsSubtask"))
            sub_count = sum(1 for r in rows if r.get("IsSubtask"))
            has_comments = sum(1 for r in rows if r.get("评论"))
            has_attachments = sum(1 for r in rows if r.get("附件"))
            _log(
                f"\n'{tasklist_name}' → '{section_name}'"
                f" 共导出 {main_count} 个主任务、{sub_count} 个子任务"
                f"（{has_comments} 条有评论、{has_attachments} 条有附件）"
            )
            if skipped:
                _log(f"（跳过 {skipped} 个已存在任务）")
            if interrupted:
                _log(f"（已中断，进度已保存，下次运行可续传）")
            _log(f"Excel 已生成: {excel_path}")
        elif not interrupted:
            _log("没有数据可写入。")
    except Exception as e:
        lark.logger.error(f"运行异常: {e}\n{traceback.format_exc()}")
        _log(f"\n运行出错: {e}")
        if rows:
            _log("正在尝试保存已处理的数据...")
            try:
                df = build_excel(rows)
                write_to_excel(df, excel_path)
                _log(f"已保存 {len(rows)} 条记录")
            except Exception:
                _log("保存失败，进度已保留，修复问题后重新运行可续传。")
        interrupted = True
    finally:
        _write_log(log_path, log_lines)

    # 11. Save manifest & clear progress (skip on interrupt/error)
    if interrupted:
        return
    all_guids = exported_guids if mode == "full" else (known_guids | exported_guids)
    save_manifest_entry(
        tasklist_guid, section_key, section_name, all_guids
    )
    clear_progress(tasklist_guid, section_key)


if __name__ == "__main__":
    main()
