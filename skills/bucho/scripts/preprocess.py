"""Claude Code のセッション履歴（JSONL）を、監査のための要約にする。

標準ライブラリだけで動く。Python 3.9 以降。

使い方:
    python3 preprocess.py [範囲] [オプション] --out-dir DIR

範囲（組み合わせると AND で絞る。どれも無ければ終了コード 2）:
    --session ID   セッション ID（複数回指定できる）
    --path PATH    JSONL ファイル、またはそれを含むディレクトリ（複数回指定できる）
    --project P    `/` か `~` を含めばパス（cwd が一致するかその下）、含まなければ cwd の部分一致
    --since T      セッションの最後の行の時刻が T 以降
    --until T      セッションの最初の行の時刻が T より前（日付だけならその日を含む）

出力（--out-dir の下）:
    index.json
        schema_version, generated_at, args, warnings,
        totals {files, unreadable_files, sessions, empty_sessions, migiude_sessions, bad_json_lines, oversized_lines},
        sessions[] {session_id, detail, detail_bytes, project_cwd, started_at, ended_at,
                    migiude_loaded, migiude_version, signal_counts, stats}
    sessions/<sessionId>.json
        schema_version, session_id, title, files, project_cwd, cwds, git_branches,
        claude_code_versions, started_at, ended_at,
        migiude {loaded, loads[], text_sha256, version},
        turns[] {turn, timestamp, kind (prompt | command), text, truncated, attachments},
        interrupts[] {turn, timestamp, variant, pending_tool, next_user},
        rejections[] {turn, timestamp, tool, message_excerpt, user_feedback,
                      user_feedback_truncated, next_user},
        repeated_failures[] {tool, target, count, turns, first_at, last_at, error_excerpts},
        rollbacks[] {turn, timestamp, kind, detail},
        config_edits[] {turn, timestamp, tool, path, category, old_excerpt, new_excerpt,
                        is_error, preceding_user},
        stats {user_turns, assistant_messages, tool_calls, tool_errors, tool_error_rate,
               turns_to_first_edit, duration_seconds, subagent_files},
        parse {lines, duplicate_lines, bad_json_count, bad_json_lines, oversized_count,
               oversized_lines, unknown_types}

    turn は、その時点までのユーザー発言（turns）の番号で、最初の発言の前は 0。
    files は --root の下ならそこからの相対パス、それ以外は絶対パス。
    bad_json_lines と oversized_lines は files の各ファイルでの行番号（先頭の 20 件）。
    migiude が読み込まれていないセッションの migiude.version は null。

終了コード:
    0  正常（警告や、選ばれたセッションが 0 件でも 0。開けないファイルが一部にあっても、1 つ以上開ければ 0）
    2  引数の誤り、--root が無い、出力先が空でない、出力先を作れない・書けない（index.json を書かない）
    3  読む対象のファイルを 1 つも開けなかった。候補のファイルが無いときも含む（index.json は書く）
    1  想定外の例外
"""

from __future__ import annotations

import argparse
import glob
import itertools
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, Iterator, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import claude_format as cf  # noqa: E402

SCHEMA_VERSION = 1
MAX_LINE_NUMBERS = 20
MAX_ERROR_EXCERPTS = 3
MIGIUDE = "migiude"
POSITIVE_ARGS = ("max_text", "max_excerpt", "max_line_bytes")
# 会話のエントリになるイベント。これが 1 つも無いセッションは出力しない。
CONVERSATION_KINDS = ("user_prompt", "command", "interrupt", "tool_use", "tool_result", "assistant_message")
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

RE_GIT_REVERT = re.compile(r"\bgit\s+revert\b")
RE_GIT_RESET_HARD = re.compile(r"\bgit\s+reset\b[^;&|]*--hard\b")
RE_GIT_RESTORE = re.compile(r"\bgit\s+restore\b([^;&|]*)")
RE_GIT_CHECKOUT_DD = re.compile(r"\bgit\s+checkout\b[^;&|]*\s--\s")
RE_GIT_CHECKOUT_DOT = re.compile(r"\bgit\s+checkout\s+\.(?=\s|$|[;&|])")
RE_BRANCH_FORCE = re.compile(r"\bgit\s+(?:checkout\b[^;&|]*\s-B|switch\b[^;&|]*\s-C)\s+(\S+)")
RE_BRANCH_DELETE = re.compile(r"\bgit\s+branch\b[^;&|]*\s-[dD]\s+(\S+)")
RE_BRANCH_CREATE = re.compile(
    r"\bgit\s+(?:checkout\b[^;&|]*\s-b|switch\b[^;&|]*\s-c|worktree\s+add\b[^;&|]*\s-b)\s+(\S+)")


class UsageError(Exception):
    pass


def iter_lines(path: str, limit: int) -> Iterator[Tuple[int, Optional[bytes]]]:
    """行番号と行のバイト列を返す。limit を超える行は None にし、行全体をメモリに載せない。"""
    with open(path, "rb") as f:
        line_no = 0
        while True:
            line = f.readline(limit + 1)
            if not line:
                return
            line_no += 1
            body = line.rstrip(b"\r\n")
            if len(body) > limit:
                while line and not line.endswith(b"\n"):
                    line = f.readline(1 << 20)
                yield line_no, None
                continue
            yield line_no, body


def parse_range_time(value: str, end_of_day: bool) -> datetime:
    """--since / --until の値を読む。日付だけの --until はその翌日の 0 時にする。"""
    text = value.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        day = datetime.strptime(text, "%Y-%m-%d")
        if end_of_day:
            day = day + timedelta(days=1)
        return day.astimezone()
    dt = cf.parse_timestamp(text)
    if dt is None:
        raise UsageError("cannot parse time: %s" % value)
    return dt


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def uniq(values: List[Any]) -> List[Any]:
    seen = set()
    out = []
    for v in values:
        if v is None or v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def safe_name(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", session_id) or "_"


# ---------------------------------------------------------------- files


class FileInfo:
    def __init__(self, path: str, index: int, subagent: bool, display: str):
        self.path = path
        self.index = index
        self.subagent = subagent
        self.display = display
        self.stem = os.path.splitext(os.path.basename(path))[0]


def collect_files(args, warnings: List[str]) -> List[FileInfo]:
    paths: List[Tuple[str, bool]] = []
    root = os.path.abspath(os.path.expanduser(args.root))
    if args.path:
        for p in args.path:
            ap = os.path.abspath(os.path.expanduser(p))
            if os.path.isdir(ap):
                for f in sorted(glob.glob(os.path.join(ap, "*.jsonl"))):
                    paths.append((f, False))
                if args.include_subagents:
                    for f in sorted(glob.glob(os.path.join(ap, "*", cf.SUBAGENT_DIR, "*.jsonl"))):
                        paths.append((f, True))
            elif os.path.isfile(ap):
                paths.append((ap, False))
            else:
                warnings.append("path not found: %s" % p)
    else:
        if not os.path.isdir(root):
            raise UsageError("root not found: %s" % args.root)
        for f in sorted(glob.glob(os.path.join(root, "*", "*.jsonl"))):
            paths.append((f, False))
        if args.include_subagents:
            for f in sorted(glob.glob(os.path.join(root, "*", "*", cf.SUBAGENT_DIR, "*.jsonl"))):
                paths.append((f, True))
    seen = set()
    files: List[FileInfo] = []
    for p, sub in paths:
        if p in seen:
            continue
        seen.add(p)
        rel = os.path.relpath(p, root)
        display = rel if not args.path and not rel.startswith("..") else p
        files.append(FileInfo(p, len(files), sub, display))
    return files


# ---------------------------------------------------------------- scan


class ScanInfo:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.files: List[int] = []
        self.first: Optional[datetime] = None
        self.last: Optional[datetime] = None
        self.cwd: Optional[str] = None
        self.cwd_time: Optional[datetime] = None

    def add(self, file_index: int, ts: Optional[datetime], cwd: Optional[str]) -> None:
        if file_index not in self.files:
            self.files.append(file_index)
        if ts is not None:
            if self.first is None or ts < self.first:
                self.first = ts
            if self.last is None or ts > self.last:
                self.last = ts
        if cwd is not None:
            if self.cwd is None or (ts is not None and (self.cwd_time is None or ts < self.cwd_time)):
                self.cwd = cwd
                self.cwd_time = ts


class Reads:
    """開けたファイルと開けなかったファイル。同じファイルは 1 回だけ数える。"""

    def __init__(self, warnings: List[str]):
        self.warnings = warnings
        self.opened: set = set()
        self.unreadable: set = set()

    def ok(self, path: str) -> None:
        self.opened.add(path)

    def fail(self, path: str, error: Exception) -> None:
        if path not in self.unreadable:
            self.unreadable.add(path)
            self.warnings.append("cannot open %s: %s" % (path, getattr(error, "strerror", None) or error))


def scan_file(info: FileInfo, limit: int, sessions: Dict[str, ScanInfo], only: Optional[set],
              reads: Reads) -> None:
    try:
        lines = iter_lines(info.path, limit)
        first = next(lines, None)
        reads.ok(info.path)
        if first is None:
            return
        for _, line in itertools.chain([first], lines):
            if line is None:
                continue
            sid, ts, cwd = cf.scan_line(line)
            key = session_key(info, sid)
            if only is not None and key not in only:
                continue
            if key not in sessions:
                if only is not None:
                    continue
                sessions[key] = ScanInfo(key)
            sessions[key].add(info.index, cf.parse_timestamp(ts), cwd)
    except OSError as e:
        reads.fail(info.path, e)


def session_key(info: FileInfo, sid: Optional[str]) -> str:
    # サブエージェントの記録は親のセッション ID を持ちうるが、親とは別のセッションとして扱う。
    if info.subagent:
        return info.stem
    return sid or info.stem


# ---------------------------------------------------------------- range


class Range:
    def __init__(self, args):
        self.sessions = list(args.session or [])
        self.project = args.project
        self.since = parse_range_time(args.since, False) if args.since else None
        self.until = parse_range_time(args.until, True) if args.until else None
        self.project_path = None
        if self.project and ("/" in self.project or "~" in self.project):
            self.project_path = os.path.normpath(os.path.abspath(os.path.expanduser(self.project)))

    def match(self, session_id: str, stems: List[str], cwd: Optional[str],
              first: Optional[datetime], last: Optional[datetime]) -> bool:
        if self.sessions and session_id not in self.sessions and not any(s in self.sessions for s in stems):
            return False
        if self.project:
            if cwd is None:
                return False
            if self.project_path:
                norm = os.path.normpath(cwd)
                if norm != self.project_path and not norm.startswith(self.project_path.rstrip("/") + "/"):
                    return False
            elif self.project not in cwd:
                return False
        if self.since is not None:
            if last is None or last < self.since:
                return False
        if self.until is not None:
            if first is None or first >= self.until:
                return False
        return True


# ---------------------------------------------------------------- versions


class TagInfo:
    def __init__(self, name: str, created: datetime, body_sha: Optional[str], tree: Optional[str]):
        self.name = name
        self.created = created
        self.body_sha = body_sha
        self.tree = tree


def _git(repo: str, *argv: str) -> str:
    out = subprocess.run(["git", "-C", repo] + list(argv), stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, check=True)
    return out.stdout.decode("utf-8", "replace")


def load_tags(repo: str, warnings: List[str]) -> Optional[List[TagInfo]]:
    try:
        listing = _git(repo, "for-each-ref", "refs/tags", "--format=%(refname:short) %(creatordate:unix)")
    except (OSError, subprocess.CalledProcessError) as e:
        warnings.append("git for-each-ref failed: %s" % _git_error(e))
        return None
    tags: List[TagInfo] = []
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) != 2 or not TAG_RE.match(parts[0]):
            continue
        try:
            created = datetime.fromtimestamp(int(parts[1])).astimezone()
        except ValueError:
            continue
        body_sha = tree = None
        try:
            body = _git(repo, "show", "%s:skills/%s/SKILL.md" % (parts[0], MIGIUDE))
            body_sha = cf.sha256_text(cf.skill_body(body))
            tree = _git(repo, "rev-parse", "%s:skills/%s" % (parts[0], MIGIUDE)).strip()
        except (OSError, subprocess.CalledProcessError) as e:
            warnings.append("git show failed for %s: %s" % (parts[0], _git_error(e)))
        tags.append(TagInfo(parts[0], created, body_sha, tree))
    tags.sort(key=lambda t: (t.created, tuple(int(x) for x in TAG_RE.match(t.name).groups())))
    return tags


def _git_error(e: Exception) -> str:
    if isinstance(e, subprocess.CalledProcessError) and e.stderr:
        return e.stderr.decode("utf-8", "replace").strip()
    return str(e)


def identify_version(tags: Optional[List[TagInfo]], body_sha: Optional[str],
                     t: Optional[datetime]) -> Dict[str, Any]:
    def result(tag, method, approximate, candidates, note):
        return {"tag": tag, "method": method, "approximate": approximate,
                "candidates": candidates, "note": note}

    if not tags:
        return result(None, "unknown", False, [], "tag が無い、または git が使えない")
    if t is None:
        return result(None, "unknown", False, [], "基準の時刻が無い")
    if t < tags[0].created:
        return result(None, "unknown", False, [], "最初の tag より前に読み込まれた")
    candidates = [tag for tag in tags if body_sha is not None and tag.body_sha == body_sha]
    names = [c.name for c in candidates]
    eligible = [c for c in candidates if c.created <= t]
    if eligible:
        chosen = eligible[-1]
        if len(set(c.tree for c in candidates)) <= 1:
            return result(chosen.name, "content", False, names, "本文が一致した")
        return result(chosen.name, "content_time", True, names,
                      "本文の一致が %d 件、references が違うため時刻で選んだ" % len(candidates))
    before = [tag for tag in tags if tag.created <= t]
    if candidates:
        note = "本文が一致した tag が読み込みより後だけのため時刻で選んだ"
    elif body_sha is None:
        note = "本文の行が無いため時刻で選んだ"
    else:
        note = "本文が一致する tag が無いため時刻で選んだ"
    return result(before[-1].name, "time", True, names, note)


# ---------------------------------------------------------------- summarize


def turn_ref(turn: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if turn is None:
        return None
    return {"turn": turn["turn"], "text": turn["text"]}


def is_migiude_name(name: Optional[str]) -> bool:
    return bool(name) and (name == MIGIUDE or name.endswith(":" + MIGIUDE))


def detect_command_rollbacks(command: str) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    if RE_GIT_REVERT.search(command):
        found.append(("git_revert", ""))
    if RE_GIT_RESET_HARD.search(command):
        found.append(("git_reset_hard", ""))
    for m in RE_GIT_RESTORE.finditer(command):
        opts = m.group(1).split()
        staged_only = ("--staged" in opts or "-S" in opts) and not ("--worktree" in opts or "-W" in opts)
        if not staged_only:
            found.append(("git_restore", ""))
            break
    if RE_GIT_CHECKOUT_DD.search(command) or RE_GIT_CHECKOUT_DOT.search(command):
        found.append(("git_checkout_discard", ""))
    return found


def summarize(session_id: str, events: List[cf.Event], ctx: Dict[str, Any]) -> Dict[str, Any]:
    turns: List[Dict[str, Any]] = []
    loads: List[Dict[str, Any]] = []
    interrupts: List[Dict[str, Any]] = []
    rejections: List[Dict[str, Any]] = []
    rollbacks: List[Dict[str, Any]] = []
    config_edits: List[Dict[str, Any]] = []
    waiting_next: List[Dict[str, Any]] = []
    tool_uses: Dict[str, Tuple[cf.Event, int]] = {}
    tool_use_order: List[Tuple[cf.Event, int]] = []
    results: Dict[str, cf.Event] = {}
    error_groups: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    message_ids = set()
    anonymous_messages = 0
    tool_results = 0
    tool_errors = 0
    first_edit_turn: Optional[int] = None
    skill_sha: Optional[str] = None
    deleted_branches: set = set()
    turn = 0
    last_prompt: Optional[Dict[str, Any]] = None

    for ev in events:
        ts = iso(ev.timestamp)
        d = ev.data
        if ev.kind in ("user_prompt", "command"):
            turn += 1
            if ev.kind == "user_prompt":
                entry = {"turn": turn, "timestamp": ts, "kind": "prompt", "text": d["text"],
                         "truncated": d["truncated"], "attachments": d["attachments"]}
                turns.append(entry)
                last_prompt = entry
                for item in waiting_next:
                    item["next_user"] = turn_ref(entry)
                waiting_next = []
            else:
                text = "/" + d["name"] + ((" " + d["args"]) if d["args"] else "")
                turns.append({"turn": turn, "timestamp": ts, "kind": "command", "text": text,
                              "truncated": False, "attachments": []})
                if is_migiude_name(d["name"]):
                    loads.append({"turn": turn, "timestamp": ts, "via": "slash_command",
                                  "name": d["name"], "args": d["args"]})
                if d["name"] == "rewind":
                    rollbacks.append({"turn": turn, "timestamp": ts, "kind": "rewind", "detail": text})
        elif ev.kind == "interrupt":
            pending = None
            if d["variant"] == "tool_use":
                for use, _ in reversed(tool_use_order):
                    res = results.get(use.data["id"]) if use.data["id"] else None
                    if res is None or res.data["rejected"]:
                        pending = {"name": use.data["name"], "input_excerpt": use.data["input_excerpt"]}
                        break
            item = {"turn": turn, "timestamp": ts, "variant": d["variant"], "pending_tool": pending,
                    "next_user": None}
            interrupts.append(item)
            waiting_next.append(item)
        elif ev.kind == "tool_use":
            tool_use_order.append((ev, turn))
            if d["id"]:
                tool_uses[d["id"]] = (ev, turn)
            if d["name"] in cf.EDIT_TOOL_NAMES and first_edit_turn is None:
                first_edit_turn = turn
            if d["name"] in cf.SKILL_TOOL_NAMES and is_migiude_name(d["skill_name"]):
                loads.append({"turn": turn, "timestamp": ts, "via": "skill_tool",
                              "name": d["skill_name"], "args": d["skill_args"]})
            if d["name"] in cf.BASH_TOOL_NAMES and d["command_head"]:
                command = d["command_head"]
                for kind, _ in detect_command_rollbacks(command):
                    rollbacks.append({"turn": turn, "timestamp": ts, "kind": kind, "detail": d["input_excerpt"]})
                ops = []
                for m in RE_BRANCH_FORCE.finditer(command):
                    ops.append((m.start(), "force", m.group(1)))
                for m in RE_BRANCH_DELETE.finditer(command):
                    ops.append((m.start(), "delete", m.group(1)))
                for m in RE_BRANCH_CREATE.finditer(command):
                    ops.append((m.start(), "create", m.group(1)))
                recreated = []
                for _, op, branch in sorted(ops):
                    if op == "delete":
                        deleted_branches.add(branch)
                    elif op == "force" or branch in deleted_branches:
                        recreated.append(branch)
                        deleted_branches.discard(branch)
                if recreated:
                    rollbacks.append({"turn": turn, "timestamp": ts, "kind": "branch_recreate",
                                      "detail": ", ".join(recreated)})
            if d["name"] in cf.EDIT_TOOL_NAMES:
                category = cf.config_category(d["file_path"])
                if category:
                    edits = d["edits"] or []
                    old = [e["old_excerpt"] for e in edits if e["old_excerpt"] is not None]
                    new = [e["new_excerpt"] for e in edits if e["new_excerpt"] is not None]
                    config_edits.append({
                        "turn": turn, "timestamp": ts, "tool": d["name"], "path": d["file_path"],
                        "category": category,
                        "old_excerpt": cf.truncate("\n".join(old), ctx["max_excerpt"])[0] if old else None,
                        "new_excerpt": cf.truncate("\n".join(new), ctx["max_excerpt"])[0] if new else None,
                        "is_error": False, "preceding_user": turn_ref(last_prompt),
                        "_tool_use_id": d["id"],
                    })
        elif ev.kind == "tool_result":
            tool_results += 1
            if d["tool_use_id"]:
                results[d["tool_use_id"]] = ev
            use_turn = tool_uses.get(d["tool_use_id"]) if d["tool_use_id"] else None
            use = use_turn[0] if use_turn else None
            if d["rejected"]:
                item = {
                    "turn": turn, "timestamp": ts,
                    "tool": {"name": use.data["name"], "input_excerpt": use.data["input_excerpt"]} if use else None,
                    "message_excerpt": d["excerpt"], "user_feedback": d["user_feedback"],
                    "user_feedback_truncated": d["user_feedback_truncated"], "next_user": None,
                }
                rejections.append(item)
                waiting_next.append(item)
            elif d["is_error"]:
                tool_errors += 1
                if use is not None:
                    key, target = failure_key(use)
                    group = error_groups.get(key)
                    if group is None:
                        group = {"tool": use.data["name"], "target": target, "count": 0, "turns": [],
                                 "first_at": ts, "last_at": ts, "error_excerpts": []}
                        error_groups[key] = group
                    group["count"] += 1
                    group["turns"].append(use_turn[1])
                    group["last_at"] = ts
                    if len(group["error_excerpts"]) < MAX_ERROR_EXCERPTS:
                        group["error_excerpts"].append(d["excerpt"])
        elif ev.kind == "skill_text":
            if os.path.basename(d["skill_dir"].rstrip("/\\").replace("\\", "/")) == MIGIUDE:
                loads.append({"turn": turn, "timestamp": ts, "via": "skill_text", "name": MIGIUDE, "args": None})
                if skill_sha is None:
                    skill_sha = d["body_sha256"]
        elif ev.kind == "assistant_message":
            if d["message_id"]:
                message_ids.add(d["message_id"])
            else:
                anonymous_messages += 1

    for edit in config_edits:
        res = results.get(edit.pop("_tool_use_id") or "")
        edit["is_error"] = bool(res and res.data["is_error"])

    seen_edits: set = set()
    for use, use_turn in tool_use_order:
        if use.data["name"] not in ("Edit", "MultiEdit") or not use.data["edits"]:
            continue
        res = results.get(use.data["id"] or "")
        if res is not None and res.data["is_error"]:
            continue
        path = use.data["file_path"]
        for e in use.data["edits"]:
            if e["old_sha"] is None or e["new_sha"] is None:
                continue
            if (path, e["new_sha"], e["old_sha"]) in seen_edits:
                rollbacks.append({"turn": use_turn, "timestamp": iso(use.timestamp), "kind": "reverse_edit",
                                  "detail": path})
            seen_edits.add((path, e["old_sha"], e["new_sha"]))
    rollbacks.sort(key=lambda r: (r["timestamp"] or "", r["turn"]))

    repeated = [g for g in error_groups.values() if g["count"] >= 2]
    first_load_ts = cf.parse_timestamp(loads[0]["timestamp"]) if loads else None
    stats = {
        "user_turns": turn,
        "assistant_messages": len(message_ids) + anonymous_messages,
        "tool_calls": len(tool_use_order),
        "tool_errors": tool_errors,
        "tool_error_rate": round(tool_errors / tool_results, 3) if tool_results else None,
        "turns_to_first_edit": first_edit_turn,
    }
    return {
        "turns": turns, "loads": loads, "interrupts": interrupts, "rejections": rejections,
        "repeated_failures": repeated, "rollbacks": rollbacks, "config_edits": config_edits,
        "stats": stats, "skill_sha": skill_sha, "first_load": first_load_ts,
    }


def failure_key(use: cf.Event) -> Tuple[Tuple[Any, ...], Optional[str]]:
    d = use.data
    name = d["name"]
    if name in cf.BASH_TOOL_NAMES:
        return ("bash", d["command_key"]), d["input_excerpt"]
    if name in cf.EDIT_TOOL_NAMES:
        olds = ""
        if name in ("Edit", "MultiEdit"):
            olds = "".join(e["old_sha"] or "" for e in (d["edits"] or []))
        return ("edit", d["file_path"], olds), d["file_path"]
    return ("other", name, d["command_key"]), "%s %s" % (name, d["input_excerpt"])


class SessionData:
    def __init__(self):
        self.events: List[Tuple[Tuple[float, int, int], cf.Event]] = []
        self.first: Optional[datetime] = None
        self.last: Optional[datetime] = None
        self.first_cwd: Optional[Tuple[Tuple[float, int, int], str]] = None
        self.cwds: List[Tuple[Tuple[float, int, int], str]] = []
        self.branches: List[Tuple[Tuple[float, int, int], str]] = []
        self.versions: List[Tuple[Tuple[float, int, int], str]] = []
        self.title: Optional[Tuple[Tuple[float, int, int], str]] = None
        self.dedupe: set = set()
        self.lines = 0
        self.duplicates = 0
        self.bad: List[int] = []
        self.oversized: List[int] = []
        self.unknown_types: Dict[str, int] = {}


def read_session(session_id: str, files: List[FileInfo], args, reads: Reads) -> SessionData:
    data = SessionData()
    for info in files:
        prev_ts: Optional[datetime] = None
        try:
            for line_no, line in iter_lines(info.path, args.max_line_bytes):
                if line is None:
                    data.oversized.append(line_no)
                    continue
                try:
                    record = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    data.bad.append(line_no)
                    continue
                if not isinstance(record, dict):
                    data.bad.append(line_no)
                    continue
                meta = cf.record_meta(record)
                if session_key(info, meta["session_id"]) != session_id:
                    continue
                if not info.subagent and cf.is_sidechain(record):
                    continue
                key = cf.dedupe_key(record)
                if key is not None:
                    if key in data.dedupe:
                        data.duplicates += 1
                        continue
                    data.dedupe.add(key)
                data.lines += 1
                ts = meta["timestamp"]
                if ts is not None:
                    prev_ts = ts
                    if data.first is None or ts < data.first:
                        data.first = ts
                    if data.last is None or ts > data.last:
                        data.last = ts
                sort_ts = prev_ts.timestamp() if prev_ts else float("-inf")
                order = (sort_ts, info.index, line_no)
                if meta["cwd"]:
                    data.cwds.append((order, meta["cwd"]))
                if meta["git_branch"]:
                    data.branches.append((order, meta["git_branch"]))
                if meta["version"]:
                    data.versions.append((order, meta["version"]))
                rtype = cf.record_type(record)
                if rtype not in cf.EVENT_LINE_TYPES:
                    name = rtype or "(none)"
                    data.unknown_types[name] = data.unknown_types.get(name, 0) + 1
                    title = cf.custom_title(record)
                    if title is not None and (data.title is None or order >= data.title[0]):
                        data.title = (order, title)
                    continue
                for ev in cf.record_to_events(record, info.index, line_no, args.max_text, args.max_excerpt):
                    data.events.append((order, ev))
        except OSError as e:
            reads.fail(info.path, e)
            continue
    data.events.sort(key=lambda x: x[0])
    data.cwds.sort(key=lambda x: x[0])
    data.branches.sort(key=lambda x: x[0])
    data.versions.sort(key=lambda x: x[0])
    return data


def count_subagent_files(session_id: str, files: List[FileInfo]) -> int:
    dirs = uniq([os.path.dirname(f.path) for f in files if not f.subagent])
    total = 0
    for d in dirs:
        total += len(glob.glob(os.path.join(d, glob.escape(session_id), cf.SUBAGENT_DIR, "*.jsonl")))
    return total


# ---------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Claude Code のセッション履歴を監査用に要約する。")
    p.add_argument("--session", action="append", help="セッション ID（複数回指定できる）")
    p.add_argument("--path", action="append", help="JSONL ファイルまたはディレクトリ（複数回指定できる）")
    p.add_argument("--project", help="プロジェクト（パスなら cwd の前方一致、それ以外は部分一致）")
    p.add_argument("--since", help="この時刻以降に動いていたセッション（YYYY-MM-DD か ISO 8601）")
    p.add_argument("--until", help="この時刻より前に始まったセッション（日付だけならその日を含む）")
    p.add_argument("--root", default="~/.claude/projects", help="探す場所（既定: ~/.claude/projects）")
    p.add_argument("--repo", help="skills リポジトリ。指定すると migiude の版を特定する")
    p.add_argument("--only-migiude", action="store_true", help="migiude が読み込まれたセッションだけを出力する")
    p.add_argument("--include-subagents", action="store_true", help="サブエージェントの記録も別のセッションとして読む")
    p.add_argument("--max-text", type=int, default=2000, help="発言などの本文を切る文字数（既定: 2000）")
    p.add_argument("--max-excerpt", type=int, default=300, help="ツールの入力・エラーの抜粋を切る文字数（既定: 300）")
    p.add_argument("--max-line-bytes", type=int, default=8388608, help="これを超える行は読まない（既定: 8388608）")
    p.add_argument("--out-dir", required=True, help="出力先（空のディレクトリか、存在しないパス）")
    return p


def run(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        return _run(args)
    except UsageError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    except OutputError as e:
        print("error: cannot write out-dir: %s" % e, file=sys.stderr)
        return 2


class OutputError(Exception):
    pass


def check_positive(args) -> None:
    for name in POSITIVE_ARGS:
        if getattr(args, name) <= 0:
            raise UsageError("--%s must be positive" % name.replace("_", "-"))


def _run(args) -> int:
    if not (args.session or args.path or args.project or args.since or args.until):
        raise UsageError("no range given: use --session, --path, --project, --since or --until")
    check_positive(args)
    out_dir = os.path.abspath(os.path.expanduser(args.out_dir))
    if os.path.exists(out_dir) and (not os.path.isdir(out_dir) or os.listdir(out_dir)):
        raise UsageError("out-dir is not empty: %s" % args.out_dir)
    rng = Range(args)
    warnings: List[str] = []
    files = collect_files(args, warnings)
    root = os.path.abspath(os.path.expanduser(args.root))
    try:
        os.makedirs(os.path.join(out_dir, "sessions"), exist_ok=True)
    except OSError as e:
        raise OutputError(e.strerror or str(e))
    try:
        return _process(args, out_dir, rng, warnings, files, root)
    except OSError as e:
        if getattr(e, "filename", None) and str(e.filename).startswith(out_dir):
            raise OutputError(e.strerror or str(e))
        raise


def _process(args, out_dir: str, rng: "Range", warnings: List[str], files: List[FileInfo], root: str) -> int:
    reads = Reads(warnings)

    # 1. 選別（軽い走査）。--since より前に更新されたファイルは走査しない。
    scans: Dict[str, ScanInfo] = {}
    skipped: List[FileInfo] = []
    for info in files:
        if rng.since is not None:
            try:
                if os.path.getmtime(info.path) < rng.since.timestamp():
                    skipped.append(info)
                    continue
            except OSError:
                pass
        scan_file(info, args.max_line_bytes, scans, None, reads)

    def stems_of(s: ScanInfo) -> List[str]:
        return [files[i].stem for i in s.files]

    selected = {k for k, s in scans.items() if rng.match(k, stems_of(s), s.cwd, s.first, s.last)}

    # 2. 飛ばしたファイルに、選ばれたセッションの行があれば補完する。
    if skipped and selected:
        for info in skipped:
            scan_file(info, args.max_line_bytes, scans, selected, reads)

    for sid in rng.sessions:
        if not any(sid == k or sid in stems_of(scans[k]) for k in scans):
            warnings.append("session not found: %s" % sid)

    tags = None
    if args.repo:
        tags = load_tags(os.path.abspath(os.path.expanduser(args.repo)), warnings)

    ctx = {"max_excerpt": args.max_excerpt}
    index_sessions: List[Dict[str, Any]] = []
    totals = {"files": len(files), "unreadable_files": 0, "sessions": 0, "empty_sessions": 0,
              "migiude_sessions": 0, "bad_json_lines": 0, "oversized_lines": 0}
    used_names: set = set()

    # 3. 要約（セッションごとに読み、書き出したら捨てる）。
    for sid in sorted(selected, key=lambda k: (scans[k].first.timestamp() if scans[k].first else 0, k)):
        sfiles = [files[i] for i in sorted(scans[sid].files)]
        data = read_session(sid, sfiles, args, reads)
        project_cwd = data.cwds[0][1] if data.cwds else None
        if not rng.match(sid, [f.stem for f in sfiles], project_cwd, data.first, data.last):
            continue
        if not any(e.kind in CONVERSATION_KINDS for _, e in data.events):
            totals["empty_sessions"] += 1
            if sid in rng.sessions or any(f.stem in rng.sessions for f in sfiles):
                warnings.append("session has no conversation: %s" % sid)
            continue
        summary = summarize(sid, [e for _, e in data.events], ctx)
        loaded = bool(summary["loads"])
        totals["sessions"] += 1
        if loaded:
            totals["migiude_sessions"] += 1
        if args.only_migiude and not loaded:
            continue
        version = None
        if loaded:
            version = identify_version(tags, summary["skill_sha"], summary["first_load"] or data.first)
        stats = dict(summary["stats"])
        stats["duration_seconds"] = (data.last - data.first).total_seconds() if data.first and data.last else None
        stats["subagent_files"] = count_subagent_files(sid, sfiles)
        detail = {
            "schema_version": SCHEMA_VERSION,
            "session_id": sid,
            "title": data.title[1] if data.title else None,
            "files": [f.display for f in sfiles],
            "project_cwd": project_cwd,
            "cwds": uniq([c for _, c in data.cwds]),
            "git_branches": uniq([b for _, b in data.branches]),
            "claude_code_versions": uniq([v for _, v in data.versions]),
            "started_at": iso(data.first),
            "ended_at": iso(data.last),
            "migiude": {"loaded": loaded, "loads": summary["loads"], "text_sha256": summary["skill_sha"],
                        "version": version},
            "turns": summary["turns"],
            "interrupts": summary["interrupts"],
            "rejections": summary["rejections"],
            "repeated_failures": summary["repeated_failures"],
            "rollbacks": summary["rollbacks"],
            "config_edits": summary["config_edits"],
            "stats": stats,
            "parse": {
                "lines": data.lines + len(data.bad) + len(data.oversized),
                "duplicate_lines": data.duplicates,
                "bad_json_count": len(data.bad),
                "bad_json_lines": data.bad[:MAX_LINE_NUMBERS],
                "oversized_count": len(data.oversized),
                "oversized_lines": data.oversized[:MAX_LINE_NUMBERS],
                "unknown_types": data.unknown_types,
            },
        }
        totals["bad_json_lines"] += len(data.bad)
        totals["oversized_lines"] += len(data.oversized)
        name = safe_name(sid)
        while name in used_names:
            name += "_"
        used_names.add(name)
        rel = "sessions/%s.json" % name
        path = os.path.join(out_dir, rel)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(detail, f, indent=1, ensure_ascii=False)
        index_sessions.append({
            "session_id": sid,
            "detail": rel,
            "detail_bytes": os.path.getsize(path),
            "project_cwd": project_cwd,
            "started_at": detail["started_at"],
            "ended_at": detail["ended_at"],
            "migiude_loaded": loaded,
            "migiude_version": version,
            "signal_counts": {
                "interrupts": len(summary["interrupts"]),
                "rejections": len(summary["rejections"]),
                "repeated_failures": len(summary["repeated_failures"]),
                "rollbacks": len(summary["rollbacks"]),
                "config_edits": len(summary["config_edits"]),
            },
            "stats": stats,
        })

    totals["unreadable_files"] = len(reads.unreadable)
    attempted = reads.opened | reads.unreadable
    nothing_opened = not files or (bool(attempted) and not reads.opened)
    index = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(),
        "args": {
            "since": args.since, "until": args.until, "project": args.project,
            "session": args.session or [], "path": args.path or [], "only_migiude": args.only_migiude,
            "root": None if args.path else root, "repo": args.repo,
            "include_subagents": args.include_subagents,
        },
        "warnings": warnings,
        "totals": totals,
        "sessions": index_sessions,
    }
    with open(os.path.join(out_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1, ensure_ascii=False)
    for w in warnings:
        print("warning: %s" % w, file=sys.stderr)
    if nothing_opened:
        print("error: no input file could be opened", file=sys.stderr)
        return 3
    if not index_sessions:
        print("no sessions selected", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(run())
