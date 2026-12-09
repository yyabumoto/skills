"""Claude Code のセッション履歴（JSONL）の形式に依存する部分。

行の振り分け、発言・中断・拒否の判定、スキルの本文の正規化、ツールの input のキーの読み方、
応答の id、重複の判定のキー、選別のための軽い走査をここに置く。形式は公式に定められて
いないので、形式が違っていたらこのファイルだけを直す。preprocess.py は生の JSON のキーを
直接読まず、ここで作る Event と関数だけを使う。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

INTERRUPT_PREFIXES = ("[Request interrupted by user for tool use]", "[Request interrupted by user")
INTERRUPT_TOOL_USE = "[Request interrupted by user for tool use]"
REJECTION_BODY_PREFIXES = ("The user doesn't want to proceed with this tool use",)
REJECTION_TOOL_USE_RESULTS = ("User rejected tool use",)
# 拒否の本文で、ユーザーが添えた理由の直前に来る文字列。実データでは未確認。
REJECTION_FEEDBACK_MARKERS = ("the user said:",)
SYSTEM_TAG_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
EVENT_LINE_TYPES = ("user", "assistant", "system")
CUSTOM_TITLE_TYPE = "custom-title"
CUSTOM_TITLE_KEY = "customTitle"
COMMAND_TAG_PREFIXES = ("<command-name>", "<command-message>", "<local-command-stdout>", "<local-command-stderr>")
COMMAND_NAME_RE = re.compile(r"<command-name>/?([^<]+)</command-name>")
COMMAND_ARGS_RE = re.compile(r"<command-args>([^<]*)</command-args>")
SKILL_TOOL_NAMES = ("Skill",)
SKILL_INPUT_KEYS = ("skill", "command", "name")
SKILL_ARGS_KEYS = ("args",)
SKILL_BASE_DIR_PREFIX = "Base directory for this skill:"
SKILL_ARGS_SUFFIX_RE = re.compile(r"\n\n\nARGUMENTS: .*\Z", re.S)
EDIT_TOOL_NAMES = ("Write", "Edit", "MultiEdit", "NotebookEdit")
BASH_TOOL_NAMES = ("Bash",)
SUBAGENT_DIR = "subagents"
SCAN_SESSION_ID_RE = re.compile(rb'"sessionId"\s*:\s*"([^"]+)"')
SCAN_TIMESTAMP_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
SCAN_CWD_RE = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')

CONFIG_FILE_NAMES = {"CLAUDE.md": "claude_md", "CLAUDE.local.md": "claude_md", "AGENTS.md": "agents_md"}
CONFIG_PATH_RES = (
    ("memory", re.compile(r"/\.claude/projects/[^/]+/memory/.+\.md$")),
    ("rules", re.compile(r"/\.claude/rules/.+\.md$")),
)

BASH_COMMAND_HEAD = 20000
KEY_LENGTH = 12

_TS_RE = re.compile(r"^(.*T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$")
_WS_RE = re.compile(r"\s+")


@dataclass
class Event:
    kind: str
    timestamp: Optional[datetime]
    session_id: Optional[str]
    cwd: Optional[str]
    git_branch: Optional[str]
    version: Optional[str]
    file_index: int
    line_no: int
    data: Dict[str, Any] = field(default_factory=dict)


def parse_timestamp(value: Any) -> Optional[datetime]:
    """ISO 8601 の時刻を、タイムゾーン付きの datetime にする。読めなければ None。

    Python 3.9 の fromisoformat は Z と 3・6 桁以外の小数秒を受け付けないので、先に揃える。
    タイムゾーンのない値は実行環境のローカル時刻とみなす。
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    m = _TS_RE.match(text)
    if m:
        frac = m.group(2) or ""
        if frac:
            frac = "." + (frac[1:] + "000000")[:6]
        text = m.group(1) + frac + m.group(3)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def strip_system_tags(text: str) -> str:
    """システムの注記（ユーザーの発言でもツールの出力でもない）を取り除く。"""
    return SYSTEM_TAG_RE.sub("", text)


def truncate(text: Optional[str], limit: int) -> Tuple[Optional[str], bool]:
    if text is None:
        return None, False
    if len(text) > limit:
        return text[:limit], True
    return text, False


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def scan_line(line: bytes) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """行を JSON として解釈せずに sessionId・timestamp・cwd を抜く。行の中で最初に当たったものを使う。"""
    sid = ts = cwd = None
    m = SCAN_SESSION_ID_RE.search(line)
    if m:
        sid = m.group(1).decode("utf-8", "replace")
    m = SCAN_TIMESTAMP_RE.search(line)
    if m:
        ts = m.group(1).decode("utf-8", "replace")
    m = SCAN_CWD_RE.search(line)
    if m:
        raw = m.group(1).decode("utf-8", "replace")
        try:
            cwd = json.loads('"' + raw + '"')
        except ValueError:
            cwd = raw
    return sid, ts, cwd


def record_type(record: Dict[str, Any]) -> Optional[str]:
    t = record.get("type")
    return t if isinstance(t, str) else None


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def record_meta(record: Dict[str, Any]) -> Dict[str, Any]:
    """行の属性（セッション ID、時刻、cwd、ブランチ、Claude Code の版）。"""
    return {
        "session_id": _str_or_none(record.get("sessionId")),
        "timestamp": parse_timestamp(record.get("timestamp")),
        "cwd": _str_or_none(record.get("cwd")),
        "git_branch": _str_or_none(record.get("gitBranch")),
        "version": _str_or_none(record.get("version")),
    }


def is_sidechain(record: Dict[str, Any]) -> bool:
    return record.get("isSidechain") is True


def dedupe_key(record: Dict[str, Any]) -> Optional[str]:
    return _str_or_none(record.get("uuid"))


def custom_title(record: Dict[str, Any]) -> Optional[str]:
    if record_type(record) != CUSTOM_TITLE_TYPE:
        return None
    return _str_or_none(record.get(CUSTOM_TITLE_KEY))


def skill_body(text: str) -> str:
    """スキルの本文を、版の比較のために正規化する。

    セッションの本文（Base directory の行と、引数付きの起動で付く末尾がある）と、
    tag の SKILL.md（frontmatter がある）を同じ形にそろえる。
    """
    text = text.replace("\r\n", "\n")
    text = SKILL_ARGS_SUFFIX_RE.sub("", text)
    lines = text.split("\n")
    if lines and lines[0].startswith(SKILL_BASE_DIR_PREFIX):
        lines = lines[1:]
    while lines and not lines[0].strip():
        lines = lines[1:]
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                lines = lines[i + 1:]
                break
    lines = [line.rstrip() for line in lines]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def skill_name_from_input(tool_input: Dict[str, Any]) -> Optional[str]:
    for key in SKILL_INPUT_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _edit_element(old: Optional[str], new: Optional[str], max_excerpt: int) -> Dict[str, Any]:
    return {
        "old_sha": sha256_text(old) if old is not None else None,
        "new_sha": sha256_text(new) if new is not None else None,
        "old_excerpt": truncate(old, max_excerpt)[0],
        "new_excerpt": truncate(new, max_excerpt)[0],
    }


def _str_field(d: Dict[str, Any], key: str) -> Optional[str]:
    return _str_or_none(d.get(key))


def tool_use_fields(name: str, tool_input: Any, max_excerpt: int) -> Optional[Dict[str, Any]]:
    """ツールの input から判定に要る値だけを取り出す。input が dict でなければ None。

    Write の content や Edit の old_string の全文は持たず、ハッシュと抜粋だけにする。
    """
    if not isinstance(tool_input, dict):
        return None
    fields: Dict[str, Any] = {
        "input_excerpt": None,
        "command_head": None,
        "command_key": None,
        "file_path": None,
        "edits": None,
        "skill_name": None,
        "skill_args": None,
    }
    if name in BASH_TOOL_NAMES:
        command = _str_field(tool_input, "command") or ""
        collapsed = _WS_RE.sub(" ", command).strip()
        fields["command_head"] = command[:BASH_COMMAND_HEAD]
        fields["command_key"] = sha256_text(collapsed)[:KEY_LENGTH]
        fields["input_excerpt"] = truncate(collapsed, max_excerpt)[0]
        return fields
    if name in EDIT_TOOL_NAMES:
        if name == "NotebookEdit":
            path = _str_field(tool_input, "notebook_path") or _str_field(tool_input, "file_path")
            edits = [_edit_element(None, _str_field(tool_input, "new_source"), max_excerpt)]
        elif name == "Write":
            path = _str_field(tool_input, "file_path")
            edits = [_edit_element(None, _str_field(tool_input, "content"), max_excerpt)]
        elif name == "MultiEdit":
            path = _str_field(tool_input, "file_path")
            edits = []
            raw = tool_input.get("edits")
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict):
                        edits.append(_edit_element(_str_field(item, "old_string"), _str_field(item, "new_string"), max_excerpt))
        else:
            path = _str_field(tool_input, "file_path")
            edits = [_edit_element(_str_field(tool_input, "old_string"), _str_field(tool_input, "new_string"), max_excerpt)]
        fields["file_path"] = path
        fields["edits"] = edits
        fields["input_excerpt"] = truncate(path, max_excerpt)[0]
        return fields
    try:
        dumped = json.dumps(tool_input, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        dumped = repr(tool_input)
    fields["input_excerpt"] = truncate(dumped, max_excerpt)[0]
    fields["command_key"] = sha256_text(dumped)[:KEY_LENGTH]
    if name in SKILL_TOOL_NAMES:
        fields["skill_name"] = skill_name_from_input(tool_input)
        for key in SKILL_ARGS_KEYS:
            value = tool_input.get(key)
            if isinstance(value, str):
                fields["skill_args"] = truncate(value, max_excerpt)[0]
                break
    return fields


def config_category(path: Optional[str]) -> Optional[str]:
    """設定ファイル（CLAUDE.md、AGENTS.md、メモリ、rules）なら種類を返す。"""
    if not path:
        return None
    norm = path.replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    if base in CONFIG_FILE_NAMES:
        return CONFIG_FILE_NAMES[base]
    if not norm.startswith("/"):
        norm = "/" + norm
    for category, pattern in CONFIG_PATH_RES:
        if pattern.search(norm):
            return category
    return None


def _content_text(content: Any) -> Tuple[Optional[str], List[str], bool]:
    """content から text ブロックを連結した本文、text 以外のブロックの種類、tool_result を含むかを返す。"""
    if isinstance(content, str):
        return content, [], False
    if not isinstance(content, list):
        return None, [], False
    texts: List[str] = []
    others: List[str] = []
    has_tool_result = False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            if isinstance(block.get("text"), str):
                texts.append(block["text"])
        elif btype == "tool_result":
            has_tool_result = True
        elif isinstance(btype, str):
            others.append(btype)
    if not texts:
        return None, others, has_tool_result
    return "\n".join(texts), others, has_tool_result


def _tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _split_feedback(text: str) -> Tuple[str, Optional[str]]:
    for marker in REJECTION_FEEDBACK_MARKERS:
        idx = text.find(marker)
        if idx >= 0:
            feedback = text[idx + len(marker):].strip()
            return text[:idx + len(marker)], feedback or None
    return text, None


def is_rejection(body: str, tool_use_result: Any) -> bool:
    """ユーザーによる拒否か。本文は「含む」ではなく「始まる」で判定する。

    フックや auto mode の分類器による拒否はユーザーの判断ではないので含めない。
    """
    if body.lstrip().startswith(REJECTION_BODY_PREFIXES):
        return True
    return isinstance(tool_use_result, str) and tool_use_result in REJECTION_TOOL_USE_RESULTS


def _message(record: Dict[str, Any]) -> Dict[str, Any]:
    msg = record.get("message")
    return msg if isinstance(msg, dict) else {}


def message_id(record: Dict[str, Any]) -> Optional[str]:
    return _str_or_none(_message(record).get("id"))


def _command_event_data(text: str, max_excerpt: int) -> Optional[Dict[str, Any]]:
    m = COMMAND_NAME_RE.search(text)
    if not m:
        return None
    args_m = COMMAND_ARGS_RE.search(text)
    args = args_m.group(1).strip() if args_m else ""
    return {"name": m.group(1).strip(), "args": truncate(args, max_excerpt)[0]}


def record_to_events(record: Dict[str, Any], file_index: int, line_no: int,
                     max_text: int, max_excerpt: int) -> List[Event]:
    """1 行をイベントの列にする。user・assistant・system 以外の行からはイベントを作らない。"""
    rtype = record_type(record)
    if rtype not in EVENT_LINE_TYPES:
        return []
    meta = record_meta(record)

    def make(kind: str, data: Dict[str, Any]) -> Event:
        return Event(kind, meta["timestamp"], meta["session_id"], meta["cwd"], meta["git_branch"],
                     meta["version"], file_index, line_no, data)

    events: List[Event] = []
    msg = _message(record)

    if rtype == "system":
        content = record.get("content")
        if not isinstance(content, str):
            content = _content_text(msg.get("content"))[0]
        if isinstance(content, str) and content.lstrip().startswith(COMMAND_TAG_PREFIXES):
            data = _command_event_data(content, max_excerpt)
            if data:
                events.append(make("command", data))
        return events

    if rtype == "assistant":
        events.append(make("assistant_message", {"message_id": message_id(record)}))
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = block.get("name")
                if not isinstance(name, str):
                    continue
                fields = tool_use_fields(name, block.get("input"), max_excerpt)
                if fields is None:
                    continue
                data = {"id": _str_or_none(block.get("id")), "name": name}
                data.update(fields)
                events.append(make("tool_use", data))
        return events

    # user
    if record.get("isCompactSummary") is True:
        return events
    content = msg.get("content")
    if isinstance(content, list):
        tool_use_result = record.get("toolUseResult")
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            body = _tool_result_text(block.get("content"))
            rejected = is_rejection(body, tool_use_result)
            feedback = None
            feedback_truncated = False
            excerpt_src = body
            if rejected:
                excerpt_src, raw_feedback = _split_feedback(body)
                feedback, feedback_truncated = truncate(raw_feedback, max_text)
            events.append(make("tool_result", {
                "tool_use_id": _str_or_none(block.get("tool_use_id")),
                "is_error": block.get("is_error") is True,
                "excerpt": truncate(excerpt_src, max_excerpt)[0],
                "rejected": rejected,
                "user_feedback": feedback,
                "user_feedback_truncated": feedback_truncated,
            }))
    text, others, has_tool_result = _content_text(content)
    if has_tool_result or text is None:
        return events
    if record.get("isMeta") is not True:
        text = strip_system_tags(text)
        if not text.strip():
            return events
    stripped = text.lstrip()
    if record.get("isMeta") is True:
        if stripped.startswith(SKILL_BASE_DIR_PREFIX):
            first_line = stripped.split("\n", 1)[0]
            events.append(make("skill_text", {
                "skill_dir": first_line[len(SKILL_BASE_DIR_PREFIX):].strip(),
                "body_sha256": sha256_text(skill_body(stripped)),
                "source_tool_use_id": _str_or_none(record.get("sourceToolUseID")),
            }))
        elif stripped.startswith(COMMAND_TAG_PREFIXES):
            data = _command_event_data(stripped, max_excerpt)
            if data:
                events.append(make("command", data))
        return events
    if stripped.startswith(INTERRUPT_PREFIXES):
        variant = "tool_use" if stripped.startswith(INTERRUPT_TOOL_USE) else "request"
        events.append(make("interrupt", {"variant": variant}))
        return events
    if stripped.startswith(COMMAND_TAG_PREFIXES):
        data = _command_event_data(stripped, max_excerpt)
        if data:
            events.append(make("command", data))
        return events
    short, truncated = truncate(text.strip(), max_text)
    events.append(make("user_prompt", {"text": short, "truncated": truncated, "attachments": others}))
    return events
