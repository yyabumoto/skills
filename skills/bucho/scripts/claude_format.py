"""Claude Code のセッション履歴（JSONL）の形式に依存する部分。

行の振り分け、発言・中断・拒否の判定、システムの注記の除去、スキルの本文の正規化、
ツールの input のキーの読み方、ツールの結果の切り詰め、応答の id、重複の判定のキー、
選別のための軽い走査をここに置く。形式は公式に定められていないので、形式が違っていたら
このファイルだけを直す。preprocess.py は生の JSON のキーを直接読まず、ここで作る Event と
関数だけを使う。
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
SYSTEM_TAG_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# ツールの結果では、ファイルの中身に出るタグを消さないよう、ユーザーの行の本文からだけ除く。
USER_ONLY_SYSTEM_TAG_RE = re.compile(r"<(task-notification|side-sessions-event)>.*?</\1>", re.S)
HUMAN_TURN_ORIGINS = ("human",)
HUMAN_ORIGIN_KINDS = ("human",)
# 発言にしなかった user 行の値のうち、形を確かめたもの。これ以外は warnings で知らせる。
KNOWN_TURN_ORIGINS = ("human", "host_synthetic", "task_notification")
KNOWN_ORIGIN_KINDS = ("human", "peer", "task-notification")
ASK_USER_TOOL_NAMES = ("AskUserQuestion",)
SEND_MESSAGE_TOOL_NAMES = ("SendMessage",)
SEND_MESSAGE_TO_KEYS = ("to",)
FULL_TOOL_NAMES = ("Agent", "Task")
ATTACHMENT_TYPE = "attachment"
QUEUED_COMMAND_TYPES = ("queued_command",)
TASK_NOTIFICATION_ORIGIN_KINDS = ("task-notification",)
PEER_ORIGIN_KINDS = ("peer",)
TASK_NOTIFICATION_RE = re.compile(r"<task-notification>.*?</task-notification>", re.S)
TASK_NOTIFICATION_TOOL_USE_ID_RE = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")
TASK_NOTIFICATION_TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
# 裏で動かした Agent の結果の定型文に出る ID。形は未確認。
AGENT_ID_RE = re.compile(r"agentId:\s*([A-Za-z0-9_-]+)")
SHELL_TAG_PREFIXES = ("<bash-input>", "<bash-stdout>", "<bash-stderr>")
SHELL_INPUT_RE = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)
SHELL_OUTPUT_RES = (re.compile(r"<bash-stdout>(.*?)</bash-stdout>", re.S),
                    re.compile(r"<bash-stderr>(.*?)</bash-stderr>", re.S))
# 公開情報のみが根拠。
COMPACT_BOUNDARY_SUBTYPES = ("compact_boundary",)
HEAD_RATIO, TAIL_RATIO = 0.6, 0.3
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
AGENT_PROMPT_KEYS = ("prompt",)
SUBAGENT_DIR = "subagents"
SCAN_SESSION_ID_RE = re.compile(rb'"sessionId"\s*:\s*"([^"]+)"')
SCAN_TIMESTAMP_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
SCAN_CWD_RE = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')

CONFIG_FILE_NAMES = {"CLAUDE.md": "claude_md", "CLAUDE.local.md": "claude_md", "AGENTS.md": "agents_md"}
CONFIG_PATH_RES = (
    ("memory", re.compile(r"/\.claude/projects/[^/]+/memory/.+\.md$")),
    ("rules", re.compile(r"/\.claude/rules/.+\.md$")),
)

# 行の形式（このファイルの判定）を実データで確かめた Claude Code の版の範囲（両端を含む）。
# 形式は Claude Code の内部形式で版ごとに変わりうるので、範囲の外の版のセッションは警告する。
# 一覧ではなく範囲にするのは、確かめた版の間に飛びがあり（間の版を使っていないだけ）、
# 間の版まで警告すると警告が常に出て効かなくなるため。
VERIFIED_CLAUDE_CODE_VERSIONS = ((2, 1, 335), (2, 1, 345))
# 接尾辞付き（2.1.345-beta など）は形式を確かめていないので、読めない版として扱う。
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# イベントにしない行の種類のうち、実データで形を確かめたもの（会話の本文を持たない、または
# api-request-blob のように会話の写しで、読むと重複する）。これ以外の種類は、形式が変わった
# 印として数える。
KNOWN_NON_EVENT_TYPES = (
    "attachment", "api-request", "api-request-blob", "api-request-route", "api-request-shape",
    "agent-name", "atis-latch", "cost-state", "custom-title", "file-history-delta",
    "file-history-snapshot", "last-prompt", "mode", "pr-link", "queue-operation", "tools-used",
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


def parse_version(value: Any) -> Optional[Tuple[int, int, int]]:
    """「2.1.345」の形の版を数値の組にする。読めなければ None。"""
    if not isinstance(value, str):
        return None
    m = _VERSION_RE.match(value.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def is_verified_version(value: Any) -> bool:
    parsed = parse_version(value)
    low, high = VERIFIED_CLAUDE_CODE_VERSIONS
    return parsed is not None and low <= parsed <= high


def is_known_non_event_type(type_name: Optional[str]) -> bool:
    return type_name in KNOWN_NON_EVENT_TYPES


def verified_range_text() -> str:
    low, high = VERIFIED_CLAUDE_CODE_VERSIONS
    return "%s-%s" % (".".join(map(str, low)), ".".join(map(str, high)))


def strip_system_tags(text: str, user_line: bool) -> str:
    """システムの注記を取り除く。ユーザーの行では通知のタグも取り除く。"""
    text = SYSTEM_TAG_RE.sub("", text)
    if user_line:
        text = USER_ONLY_SYSTEM_TAG_RE.sub("", text)
    return text


def head_tail(text: str, max_result: int) -> Tuple[str, bool, int]:
    """上限を超える本文を、先頭と末尾だけ残して切り詰める。(本文, 切り詰めたか, 元の文字数) を返す。"""
    full = len(text)
    if full <= max_result:
        return text, False, full
    head = text[:int(max_result * HEAD_RATIO)]
    cut = head.rfind("\n")
    if cut > 0:
        head = head[:cut]
    tail = text[full - int(max_result * TAIL_RATIO):]
    cut = tail.find("\n")
    if 0 <= cut < len(tail) - 1:
        tail = tail[cut + 1:]
    omitted = full - len(head) - len(tail)
    return "%s\n…（中略 %d 文字）…\n%s" % (head, omitted, tail), True, full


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


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def record_meta(record: Dict[str, Any]) -> Dict[str, Any]:
    """行の属性（セッション ID、時刻、cwd、ブランチ、Claude Code の版）。"""
    return {
        "session_id": _str_or_none(record.get("sessionId")),
        "timestamp": parse_timestamp(record.get("timestamp")),
        "cwd": _str_or_none(record.get("cwd")),
        "git_branch": _str_or_none(record.get("gitBranch")),
        "version": _str_or_none(record.get("version")),
    }


def is_event_line(record: Dict[str, Any]) -> bool:
    """イベントを作る行か。それ以外の行は種類ごとの件数だけを数える。"""
    rtype = record_type(record)
    if rtype in EVENT_LINE_TYPES:
        return True
    if rtype == ATTACHMENT_TYPE:
        return _dict(record.get("attachment")).get("type") in QUEUED_COMMAND_TYPES
    return False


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


def _edit_element(old: Optional[str], new: Optional[str]) -> Dict[str, Any]:
    return {
        "old_sha": sha256_text(old) if old is not None else None,
        "new_sha": sha256_text(new) if new is not None else None,
    }


def _value_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(value)


def tool_use_fields(name: str, tool_input: Any) -> Optional[Dict[str, Any]]:
    """ツールの input から、会話の記録に書く値の並びと、判定に要る値を取り出す。

    input_view は (ラベル, 値, フェンスで囲むか) の並び。値は切り詰めない。
    input が dict でなければ None。
    """
    if not isinstance(tool_input, dict):
        return None
    view: List[Tuple[str, str, bool]] = []
    fields: Dict[str, Any] = {
        "input_view": view, "command_head": None, "command_key": None, "file_path": None,
        "edits": None, "skill_name": None, "skill_args": None, "send_to": None,
    }

    def s(key: str) -> Optional[str]:
        return _str_or_none(tool_input.get(key))

    if name in BASH_TOOL_NAMES:
        command = s("command") or ""
        view.append(("command", command, True))
        if s("description"):
            view.append(("description", s("description"), False))
        fields["command_head"] = command[:BASH_COMMAND_HEAD]
        fields["command_key"] = sha256_text(_WS_RE.sub(" ", command).strip())[:KEY_LENGTH]
        return fields
    if name in EDIT_TOOL_NAMES:
        if name == "NotebookEdit":
            path = s("notebook_path") or s("file_path")
            view.append(("notebook_path", path or "", False))
            view.append(("new_source", s("new_source") or "", True))
            edits = [_edit_element(None, s("new_source"))]
        elif name == "Write":
            path = s("file_path")
            view.append(("file_path", path or "", False))
            view.append(("content", s("content") or "", True))
            edits = [_edit_element(None, s("content"))]
        elif name == "MultiEdit":
            path = s("file_path")
            view.append(("file_path", path or "", False))
            edits = []
            raw = tool_input.get("edits")
            if isinstance(raw, list):
                for i, item in enumerate(raw):
                    if isinstance(item, dict):
                        old, new = _str_or_none(item.get("old_string")), _str_or_none(item.get("new_string"))
                        view.append(("edits[%d].old_string" % i, old or "", True))
                        view.append(("edits[%d].new_string" % i, new or "", True))
                        edits.append(_edit_element(old, new))
        else:
            path = s("file_path")
            view.append(("file_path", path or "", False))
            view.append(("old_string", s("old_string") or "", True))
            view.append(("new_string", s("new_string") or "", True))
            if tool_input.get("replace_all") is True:
                view.append(("replace_all", "true", False))
            edits = [_edit_element(s("old_string"), s("new_string"))]
        fields["file_path"] = path
        fields["edits"] = edits
        return fields
    try:
        dumped = json.dumps(tool_input, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        dumped = repr(tool_input)
    fields["command_key"] = sha256_text(dumped)[:KEY_LENGTH]
    if name in FULL_TOOL_NAMES:
        for key in AGENT_PROMPT_KEYS:
            if key in tool_input:
                view.append((key, _value_text(tool_input[key]), True))
        for key in sorted(tool_input):
            if key not in AGENT_PROMPT_KEYS:
                view.append((key, _value_text(tool_input[key]), False))
    else:
        try:
            pretty = json.dumps(tool_input, indent=1, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            pretty = dumped
        view.append(("input", pretty, True))
    if name in SKILL_TOOL_NAMES:
        fields["skill_name"] = skill_name_from_input(tool_input)
        for key in SKILL_ARGS_KEYS:
            if isinstance(tool_input.get(key), str):
                fields["skill_args"] = tool_input[key]
                break
    if name in SEND_MESSAGE_TOOL_NAMES:
        for key in SEND_MESSAGE_TO_KEYS:
            if isinstance(tool_input.get(key), str):
                fields["send_to"] = tool_input[key]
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


def _blocks(content: Any) -> Tuple[Optional[str], List[str], bool]:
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
    return ("\n".join(texts) if texts else None), others, has_tool_result


def is_rejection(body: str, tool_use_result: Any) -> bool:
    """ユーザーによる拒否か。本文は「含む」ではなく「始まる」で判定する。

    フックや auto mode の分類器による拒否はユーザーの判断ではないので含めない。
    """
    if body.lstrip().startswith(REJECTION_BODY_PREFIXES):
        return True
    return isinstance(tool_use_result, str) and tool_use_result in REJECTION_TOOL_USE_RESULTS


def _message(record: Dict[str, Any]) -> Dict[str, Any]:
    return _dict(record.get("message"))


def message_id(record: Dict[str, Any]) -> Optional[str]:
    return _str_or_none(_message(record).get("id"))


def _command_event_data(text: str) -> Optional[Dict[str, Any]]:
    m = COMMAND_NAME_RE.search(text)
    if not m:
        return None
    args_m = COMMAND_ARGS_RE.search(text)
    return {"name": m.group(1).strip(), "args": args_m.group(1).strip() if args_m else ""}


def _notifications(text: str) -> List[Dict[str, Any]]:
    out = []
    for m in TASK_NOTIFICATION_RE.finditer(text):
        body = m.group(0)
        tid = TASK_NOTIFICATION_TOOL_USE_ID_RE.search(body)
        task = TASK_NOTIFICATION_TASK_ID_RE.search(body)
        out.append({"tool_use_id": tid.group(1).strip() if tid else None,
                    "task_id": task.group(1).strip() if task else None, "text": body})
    return out


def _non_human_origin(record: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """人が打った行でないと分かるなら (キー, 値) を返す。キーが無い行は None（本文で判定する）。"""
    turn_origin = record.get("turnOrigin")
    if isinstance(turn_origin, str) and turn_origin not in HUMAN_TURN_ORIGINS:
        return "turnOrigin", turn_origin
    kind = _dict(record.get("origin")).get("kind")
    if isinstance(kind, str) and kind not in HUMAN_ORIGIN_KINDS:
        return "origin.kind", kind
    return None


def record_to_events(record: Dict[str, Any], file_index: int, line_no: int,
                     max_result: int, tool_names: Dict[str, str]) -> List[Event]:
    """1 行をイベントの列にする。

    tool_names は、そのセッションで見たツール呼び出しの id → 名前。tool_use を作るたびに
    書き足し、結果を全文で残すツールかを引くのに使う。
    """
    if not is_event_line(record):
        return []
    rtype = record_type(record)
    meta = record_meta(record)

    def make(kind: str, data: Dict[str, Any]) -> Event:
        return Event(kind, meta["timestamp"], meta["session_id"], meta["cwd"], meta["git_branch"],
                     meta["version"], file_index, line_no, data)

    events: List[Event] = []
    msg = _message(record)

    if rtype == ATTACHMENT_TYPE:
        att = _dict(record.get("attachment"))
        kind = _dict(att.get("origin")).get("kind")
        prompt = att.get("prompt")
        text = prompt if isinstance(prompt, str) else (_blocks(prompt)[0] or "")
        if kind in HUMAN_ORIGIN_KINDS:
            body = strip_system_tags(text, user_line=True).strip()
            if body:
                events.append(make("user_prompt", {"text": body, "attachments": [], "queued": True}))
        elif kind in TASK_NOTIFICATION_ORIGIN_KINDS:
            found = _notifications(text)
            if not found and text.strip():
                found = [{"tool_use_id": None, "task_id": None, "text": text.strip()}]
            for n in found:
                events.append(make("task_notification", n))
        return events

    if rtype == "system":
        if record.get("subtype") in COMPACT_BOUNDARY_SUBTYPES:
            return [make("compact", {})]
        content = record.get("content")
        if not isinstance(content, str):
            content = _blocks(msg.get("content"))[0]
        if isinstance(content, str) and content.lstrip().startswith(COMMAND_TAG_PREFIXES):
            data = _command_event_data(content)
            if data:
                events.append(make("command", data))
        return events

    if rtype == "assistant":
        events.append(make("assistant_message", {"message_id": message_id(record)}))
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            events.append(make("assistant_text", {"message_id": message_id(record), "text": content}))
        if not isinstance(content, list):
            return events
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                events.append(make("assistant_text", {"message_id": message_id(record), "text": block["text"]}))
            elif btype == "tool_use" and isinstance(block.get("name"), str):
                fields = tool_use_fields(block["name"], block.get("input"))
                if fields is None:
                    continue
                tid = _str_or_none(block.get("id"))
                if tid:
                    tool_names[tid] = block["name"]
                data = {"id": tid, "name": block["name"]}
                data.update(fields)
                events.append(make("tool_use", data))
        return events

    # user
    if record.get("isCompactSummary") is True:
        return [make("compact", {})]
    content = msg.get("content")
    if isinstance(content, list):
        tool_use_result = record.get("toolUseResult")
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            raw = block.get("content")
            body, others, _ = _blocks(raw)
            body = strip_system_tags(body or "", user_line=False)
            is_error = block.get("is_error") is True
            rejected = is_rejection(body, tool_use_result)
            interrupted = body.lstrip().startswith(INTERRUPT_PREFIXES)
            tid = _str_or_none(block.get("tool_use_id"))
            name = tool_names.get(tid or "")
            user_answer = name in ASK_USER_TOOL_NAMES and not rejected
            if is_error or rejected or name in FULL_TOOL_NAMES or name in ASK_USER_TOOL_NAMES:
                text, truncated, full = body, False, len(body)
            else:
                text, truncated, full = head_tail(body, max_result)
            events.append(make("tool_result", {
                "tool_use_id": tid, "is_error": is_error, "rejected": rejected, "interrupted": interrupted,
                "user_answer": user_answer, "text": text, "full_chars": full, "truncated": truncated,
                "attachments": others,
            }))
    text, others, has_tool_result = _blocks(content)
    if has_tool_result:
        return events
    if record.get("isMeta") is True:
        body = text or ""
        stripped = body.lstrip()
        if stripped.startswith(SKILL_BASE_DIR_PREFIX):
            first_line = stripped.split("\n", 1)[0]
            events.append(make("skill_text", {
                "skill_dir": first_line[len(SKILL_BASE_DIR_PREFIX):].strip(),
                "body_sha256": sha256_text(skill_body(stripped)),
                "source_tool_use_id": _str_or_none(record.get("sourceToolUseID")),
            }))
        elif _dict(record.get("origin")).get("kind") in PEER_ORIGIN_KINDS:
            report = strip_system_tags(body, user_line=False).strip()
            events.append(make("subagent_report", {
                "from": _str_or_none(_dict(record.get("origin")).get("from")), "text": report}))
        elif stripped.startswith(COMMAND_TAG_PREFIXES):
            data = _command_event_data(stripped)
            if data:
                events.append(make("command", data))
        return events
    raw = text or ""
    for n in _notifications(raw):
        events.append(make("task_notification", n))
    body = strip_system_tags(raw, user_line=True)
    stripped = body.strip()
    if stripped.startswith(INTERRUPT_PREFIXES):
        variant = "tool_use" if stripped.startswith(INTERRUPT_TOOL_USE) else "request"
        events.append(make("interrupt", {"variant": variant}))
        return events
    if stripped.startswith(COMMAND_TAG_PREFIXES):
        data = _command_event_data(stripped)
        if data:
            events.append(make("command", data))
        return events
    if stripped.startswith(SHELL_TAG_PREFIXES):
        m = SHELL_INPUT_RE.search(stripped)
        if m:
            events.append(make("shell_input", {"command": m.group(1).strip()}))
        outs = [r.search(stripped) for r in SHELL_OUTPUT_RES]
        if any(outs):
            stdout = outs[0].group(1) if outs[0] else ""
            stderr = outs[1].group(1) if outs[1] else ""
            combined = stdout.rstrip("\n")
            if stderr.strip():
                combined = (combined + "\n" if combined else "") + "stderr:\n" + stderr.rstrip("\n")
            shown, truncated, full = head_tail(combined, max_result)
            events.append(make("shell_output", {"stdout": stdout, "stderr": stderr, "text": shown,
                                                "truncated": truncated, "full_chars": full}))
        return events
    origin = _non_human_origin(record)
    if origin is not None:
        events.append(make("non_human", {"key": origin[0], "value": origin[1]}))
        return events
    if not stripped and not others:
        return events
    events.append(make("user_prompt", {"text": stripped, "attachments": others, "queued": False}))
    return events
