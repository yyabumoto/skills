"""Claude Code のセッション履歴（JSONL）から、監査のためのセッションごとの会話の記録を作る。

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
        totals {files, unreadable_files, sessions, empty_sessions, migiude_sessions, bad_json_lines,
                oversized_lines, transcript_chars, parts, non_human_user_lines, unverified_version_sessions,
                unverified_version_sessions_not_written, unrecognized_types},
        totals の non_human_user_lines、unverified_version_sessions、unrecognized_types は、範囲に入った
        すべてのセッション（中身が無い、--only-migiude で外したものを含む）で数える。
        sessions[] {session_id, title, meta, parts, transcript_chars, project_cwd, started_at, ended_at,
                    migiude_loaded, migiude_version, format_verified, signal_counts, stats}
    sessions/<名前>/meta.json
        schema_version, session_id, title, files, project_cwd, cwds, git_branches,
        claude_code_versions, format_check {verified, verified_range, unverified_versions, reason},
        started_at, ended_at,
        migiude {loaded, loads[] {turn, entry, timestamp, via, name, args}, text_sha256, version},
        parts[] {file, chars, entries [最初, 最後], turns [最初, 最後]},
        entry_uuids（E 番号を添え字にした元の行の uuid。添え字 0 は使わない）,
        signals[] {id, kind, detail, group, turn, entry, part},
        signal_counts, stats {user_turns, assistant_messages, tool_calls, tool_errors, tool_error_rate,
                              turns_to_first_edit, duration_seconds, subagent_files},
        parse {lines, duplicate_lines, bad_json_count, bad_json_lines, oversized_count, oversized_lines,
               unknown_types（イベントにしなかった行の種類）, unrecognized_types（そのうち形を確かめていない種類）,
               non_human_user_lines}
    sessions/<名前>/part-001.md, part-002.md, …
        会話の記録。読む順はファイル名の数字の順。

part の書式:
    先頭に「# 会話の記録 <session_id> part <n>/<総数>」と、タイトル、プロジェクト、期間、migiude、
    この part の E 番号とターンの範囲の箇条書き（part 1 は読めなかった行の件数も）。
    ターンの見出し「## ターン <n>（<時刻>）」の下に、エントリ「### E<n> <種類>」を置き、本文は
    中身のバッククォートより長いフェンスで囲む。1,000 文字を超える行は折り返し、末尾に「 ↩」を付ける。
    シグナルの印「【シグナル S<n> <種類>】<説明>」は、きっかけのエントリの直後に置く。
    最後の行は「【part <n>/<総数> ここまで】」。
    本文から印や見出しを作れないよう、フェンスの中の本文の行やツールの入力のキー名が「【」「\\」「#（見出しの形）」
    「`」「~」で始まるときは先頭に「\\」を付け、フェンスの外に書く本文由来の値（file_path、タイトルなど）は
    改行を「\\n」にエスケープする（折り返した続きの行にも同じ前置きを付ける）。改行は
    str.splitlines() と同じ文字（\\r、\\x85、\\u2028 なども）で判定する。印として扱うのはフェンスの外の行だけ。

    entry はセッションで通しの E 番号。turn は、その時点までのユーザー発言（作業中の発言、画像だけの
    発言を含む）、コマンド、ユーザーのシェルの入力の数で、最初の発言の前は 0。
    ツールの結果とユーザーのシェルの出力は --max-result を超えると先頭と末尾だけを残す（エラー、拒否、
    Agent / Task の結果、AskUserQuestion への回答は全文）。それ以外は切り詰めない。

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
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, Iterator, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import claude_format as cf  # noqa: E402

SCHEMA_VERSION = 2
MAX_LINE_NUMBERS = 20
MIGIUDE = "migiude"
POSITIVE_ARGS = ("max_result", "part_chars", "max_line_bytes")
# 1 行は WRAP_CHARS で折り返すので、part の上限はそれより十分に大きくなければならない。
MIN_PART_CHARS = 3000
PART_MAX_LINES = 1000
WRAP_CHARS = 1000
WRAP_MARK = " ↩"
BODY_HEADING_RE = re.compile(r"#+(\s|$)")
# str.splitlines() と同じ行の区切り。Read やエディタで行が分かれる文字を、前処理でも行の区切りにする。
LINE_BREAK_RE = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85  ]")
# part の先頭の箇条書きの値は折り返さないので、長さを抑える。
HEADER_VALUE_CHARS = 300
# 会話のエントリになるイベント。これが 1 つも無いセッションは出力しない。
CONVERSATION_KINDS = ("user_prompt", "command", "shell_input", "interrupt", "assistant_text", "tool_use",
                      "tool_result", "subagent_report")
TURN_KINDS = ("user_prompt", "command", "shell_input")
SIGNAL_LABELS = {"interrupt": "中断", "rejection": "拒否", "repeated_failure": "繰り返しの失敗",
                 "rollback": "巻き戻し", "config_edit": "設定ファイルの編集"}
SIGNAL_COUNT_KEYS = (("interrupt", "interrupts"), ("rejection", "rejections"),
                     ("repeated_failure", "repeated_failures"), ("rollback", "rollbacks"),
                     ("config_edit", "config_edits"))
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


class OutputError(Exception):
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


def open_lines(info: FileInfo, limit: int, reads: Reads) -> Iterator[Tuple[int, Optional[bytes]]]:
    """ファイルの行を返す。開けなければ reads に記録して何も返さない。"""
    try:
        lines = iter_lines(info.path, limit)
        first = next(lines, None)
        reads.ok(info.path)
        if first is None:
            return
        for item in itertools.chain([first], lines):
            yield item
    except OSError as e:
        reads.fail(info.path, e)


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


def scan_file(info: FileInfo, limit: int, sessions: Dict[str, ScanInfo], only: Optional[set],
              reads: Reads) -> None:
    for _, line in open_lines(info, limit, reads):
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


def session_key(info: FileInfo, sid: Optional[str]) -> str:
    # サブエージェントの記録は親のセッション ID を持ちうるが、親とは別のセッションとして扱う。
    if info.subagent:
        return info.stem
    return sid or info.stem


def first_time_in_file(info: FileInfo, session_id: str, limit: int, reads: Reads) -> Optional[datetime]:
    for _, line in open_lines(info, limit, reads):
        if line is None:
            continue
        sid, ts, _ = cf.scan_line(line)
        if session_key(info, sid) == session_id:
            parsed = cf.parse_timestamp(ts)
            if parsed is not None:
                return parsed
    return None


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


def _git_error(e: Exception) -> str:
    if isinstance(e, subprocess.CalledProcessError) and e.stderr:
        return e.stderr.decode("utf-8", "replace").strip()
    return str(e)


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


# ---------------------------------------------------------------- reading a session


class SessionData:
    def __init__(self):
        self.events: List[cf.Event] = []
        self.uuids: List[Optional[str]] = []
        self.first: Optional[datetime] = None
        self.last: Optional[datetime] = None
        self.cwds: List[str] = []
        self.branches: List[str] = []
        self.versions: List[str] = []
        self.title: Optional[str] = None
        self.lines = 0
        self.duplicates = 0
        self.bad: List[int] = []
        self.oversized: List[int] = []
        self.unknown_types: Dict[str, int] = {}
        self.unrecognized_types: Dict[str, int] = {}
        self.non_human: Dict[str, int] = {}


def read_session(session_id: str, files: List[FileInfo], args, reads: Reads) -> SessionData:
    """セッションの行をイベントにする。

    ファイルの中は行の順を正とし、時刻で並べ替えない（実データでは行の時刻がファイルの順に
    並ばない）。複数のファイルは、そのセッションの最初の時刻の順につなぎ、uuid で重複を除く。
    """
    def file_order(f: FileInfo) -> Tuple[float, int]:
        t = first_time_in_file(f, session_id, args.max_line_bytes, reads)
        return (t.timestamp() if t else float("inf"), f.index)

    order = sorted(files, key=file_order) if len(files) > 1 else list(files)
    data = SessionData()
    seen: set = set()
    tool_names: Dict[str, str] = {}
    for info in order:
        for line_no, line in open_lines(info, args.max_line_bytes, reads):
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
                if key in seen:
                    data.duplicates += 1
                    continue
                seen.add(key)
            data.lines += 1
            ts = meta["timestamp"]
            if ts is not None:
                if data.first is None or ts < data.first:
                    data.first = ts
                if data.last is None or ts > data.last:
                    data.last = ts
            if meta["cwd"]:
                data.cwds.append(meta["cwd"])
            if meta["git_branch"]:
                data.branches.append(meta["git_branch"])
            if meta["version"]:
                data.versions.append(meta["version"])
            if not cf.is_event_line(record):
                name = cf.record_type(record) or "(none)"
                data.unknown_types[name] = data.unknown_types.get(name, 0) + 1
                if not cf.is_known_non_event_type(cf.record_type(record)):
                    data.unrecognized_types[name] = data.unrecognized_types.get(name, 0) + 1
                title = cf.custom_title(record)
                if title is not None:
                    data.title = title
                continue
            for ev in cf.record_to_events(record, info.index, line_no, args.max_result, tool_names):
                if ev.kind == "non_human":
                    k = "%s=%s" % (ev.data["key"], ev.data["value"])
                    data.non_human[k] = data.non_human.get(k, 0) + 1
                    continue
                data.events.append(ev)
                data.uuids.append(key)
    return data


def count_subagent_files(session_id: str, files: List[FileInfo]) -> int:
    dirs = uniq([os.path.dirname(f.path) for f in files if not f.subagent])
    total = 0
    for d in dirs:
        total += len(glob.glob(os.path.join(d, glob.escape(session_id), cf.SUBAGENT_DIR, "*.jsonl")))
    return total


# ---------------------------------------------------------------- entries and signals


class Entry:
    def __init__(self, number: int, kind: str, ev: cf.Event, turn: int, uuid: Optional[str]):
        self.number = number
        self.kind = kind
        self.ev = ev
        self.turn = turn
        self.uuid = uuid
        self.texts: List[str] = []
        self.ref: Optional[int] = None
        self.ref_name: Optional[str] = None
        self.marks: List[Dict[str, Any]] = []


def is_migiude_name(name: Optional[str]) -> bool:
    return bool(name) and (name == MIGIUDE or name.endswith(":" + MIGIUDE))


def detect_command_rollbacks(command: str) -> List[str]:
    found: List[str] = []
    if RE_GIT_REVERT.search(command):
        found.append("git_revert")
    if RE_GIT_RESET_HARD.search(command):
        found.append("git_reset_hard")
    for m in RE_GIT_RESTORE.finditer(command):
        opts = m.group(1).split()
        staged_only = ("--staged" in opts or "-S" in opts) and not ("--worktree" in opts or "-W" in opts)
        if not staged_only:
            found.append("git_restore")
            break
    if RE_GIT_CHECKOUT_DD.search(command) or RE_GIT_CHECKOUT_DOT.search(command):
        found.append("git_checkout_discard")
    return found


def failure_key(use: cf.Event) -> Tuple[Any, ...]:
    d = use.data
    name = d["name"]
    if name in cf.BASH_TOOL_NAMES:
        return ("bash", d["command_key"])
    if name in cf.EDIT_TOOL_NAMES:
        olds = ""
        if name in ("Edit", "MultiEdit"):
            olds = "".join(e["old_sha"] or "" for e in (d["edits"] or []))
        return ("edit", d["file_path"], olds)
    return ("other", name, d["command_key"])


def e_ref(entry: Optional[Entry]) -> str:
    return "E%d" % entry.number if entry else "なし"


class Conversation:
    """1 セッションのイベントを、エントリ、シグナル、統計にする。"""

    def __init__(self, events: List[cf.Event], uuids: List[Optional[str]]):
        self.entries: List[Entry] = []
        self.loads: List[Dict[str, Any]] = []
        self.signals: List[Dict[str, Any]] = []
        self.skill_sha: Optional[str] = None
        self.turns = 0
        self.message_ids: set = set()
        self.anonymous_messages = 0
        self.tool_results = 0
        self.tool_errors = 0
        self.first_edit_turn: Optional[int] = None
        self._build(events, uuids)
        self._link_subagents()
        self._detect_signals()

    def _add(self, kind: str, ev: cf.Event, uuid: Optional[str]) -> Entry:
        entry = Entry(len(self.entries) + 1, kind, ev, self.turns, uuid)
        self.entries.append(entry)
        return entry

    def _build(self, events: List[cf.Event], uuids: List[Optional[str]]) -> None:
        seen_notifications: set = set()
        last_shell: Optional[Entry] = None
        prev_kind: Optional[str] = None
        for ev, uuid in zip(events, uuids):
            kind = ev.kind
            d = ev.data
            if kind == "assistant_message":
                if d["message_id"]:
                    self.message_ids.add(d["message_id"])
                else:
                    self.anonymous_messages += 1
                continue
            if kind == "compact" and prev_kind == "compact":
                continue
            prev_kind = kind
            if kind == "task_notification":
                key = (d["tool_use_id"], d["task_id"])
                if d["tool_use_id"] or d["task_id"]:
                    if key in seen_notifications:
                        continue
                    seen_notifications.add(key)
            if kind in TURN_KINDS:
                self.turns += 1
            if kind == "assistant_text" and self.entries:
                last = self.entries[-1]
                if last.kind == "assistant_text" and last.ev.data["message_id"] and \
                        last.ev.data["message_id"] == d["message_id"]:
                    last.texts.append(d["text"])
                    continue
            entry = self._add(kind, ev, uuid)
            if kind == "assistant_text":
                entry.texts.append(d["text"])
            elif kind == "shell_input":
                last_shell = entry
            elif kind == "shell_output":
                entry.ref = last_shell.number if last_shell else None
            elif kind == "tool_use":
                if d["name"] in cf.EDIT_TOOL_NAMES and self.first_edit_turn is None:
                    self.first_edit_turn = self.turns
                if d["name"] in cf.SKILL_TOOL_NAMES and is_migiude_name(d["skill_name"]):
                    self.loads.append({"turn": self.turns, "entry": entry.number, "timestamp": iso(ev.timestamp),
                                       "via": "skill_tool", "name": d["skill_name"], "args": d["skill_args"]})
            elif kind == "command":
                if is_migiude_name(d["name"]):
                    self.loads.append({"turn": self.turns, "entry": entry.number, "timestamp": iso(ev.timestamp),
                                       "via": "slash_command", "name": d["name"], "args": d["args"]})
            elif kind == "skill_text":
                if os.path.basename(d["skill_dir"].replace("\\", "/").rstrip("/")) == MIGIUDE:
                    self.loads.append({"turn": self.turns, "entry": entry.number, "timestamp": iso(ev.timestamp),
                                       "via": "skill_text", "name": MIGIUDE, "args": None})
                    if self.skill_sha is None:
                        self.skill_sha = d["body_sha256"]
            elif kind == "tool_result":
                self.tool_results += 1
                if d["is_error"] and not d["rejected"] and not d["interrupted"]:
                    self.tool_errors += 1

    def _calls(self) -> Dict[str, Entry]:
        return {e.ev.data["id"]: e for e in self.entries if e.kind == "tool_use" and e.ev.data["id"]}

    def _link_subagents(self) -> None:
        calls = self._calls()
        targets: Dict[int, str] = {}
        for e in self.entries:
            if e.kind == "tool_use" and e.ev.data["name"] in cf.SEND_MESSAGE_TOOL_NAMES and e.ev.data["send_to"]:
                targets[e.number] = e.ev.data["send_to"]
            if e.kind == "tool_result":
                call = calls.get(e.ev.data["tool_use_id"] or "")
                if call and call.ev.data["name"] in cf.FULL_TOOL_NAMES:
                    m = cf.AGENT_ID_RE.search(e.ev.data["text"])
                    if m:
                        targets[call.number] = m.group(1)
        for e in self.entries:
            if e.kind == "task_notification":
                call = calls.get(e.ev.data["tool_use_id"] or "")
                if call:
                    e.ref, e.ref_name = call.number, call.ev.data["name"]
                    if e.ev.data["task_id"] and call.ev.data["name"] in cf.FULL_TOOL_NAMES:
                        targets.setdefault(call.number, e.ev.data["task_id"])
        for i, e in enumerate(self.entries):
            if e.kind != "subagent_report" or not e.ev.data["from"]:
                continue
            sender = e.ev.data["from"]
            for later in self.entries[i + 1:]:
                if later.kind == "task_notification" and later.ev.data["task_id"] == sender and later.ref:
                    e.ref, e.ref_name = later.ref, later.ref_name
                    break
            if e.ref is None:
                for earlier in reversed(self.entries[:i]):
                    if earlier.kind == "tool_use" and targets.get(earlier.number) == sender:
                        e.ref, e.ref_name = earlier.number, earlier.ev.data["name"]
                        break

    def _signal(self, kind: str, at: Entry, detail: str, text: str, group: Optional[str] = None) -> None:
        mark = {"kind": kind, "detail": detail, "group": group, "turn": at.turn, "entry": at.number,
                "text": text, "order": len(self.signals)}
        self.signals.append(mark)
        at.marks.append(mark)

    def _detect_signals(self) -> None:
        reactions = [e for e in self.entries
                     if e.kind == "user_prompt" or (e.kind == "tool_result" and e.ev.data["user_answer"])]

        def next_reaction(after: Entry) -> Optional[Entry]:
            for r in reactions:
                if r.number > after.number:
                    return r
            return None

        def prev_reaction(before: Entry) -> Optional[Entry]:
            found = None
            for r in reactions:
                if r.number < before.number:
                    found = r
            return found

        calls = self._calls()
        results: Dict[str, Entry] = {}
        failures: Dict[Tuple[Any, ...], List[Entry]] = {}
        groups: Dict[Tuple[Any, ...], str] = {}
        deleted: set = set()
        seen_edits: Dict[Tuple[Any, ...], Entry] = {}
        for e in self.entries:
            d = e.ev.data
            if e.kind == "tool_result" and d["tool_use_id"]:
                results[d["tool_use_id"]] = e
        for e in self.entries:
            d = e.ev.data
            if e.kind == "interrupt":
                stopped = None
                if d["variant"] == "tool_use":
                    for c in reversed([x for x in self.entries if x.kind == "tool_use" and x.number < e.number]):
                        res = results.get(c.ev.data["id"] or "")
                        if res is None or res.number > e.number or res.ev.data["rejected"]:
                            stopped = c
                            break
                if d["variant"] == "tool_use":
                    text = "ツールの実行中に中断。止められたツール呼び出し: %s。直後のユーザー発言: %s" % (
                        e_ref(stopped), e_ref(next_reaction(e)))
                else:
                    text = "応答の途中で中断。直後のユーザー発言: %s" % e_ref(next_reaction(e))
                self._signal("interrupt", e, d["variant"], text)
            elif e.kind == "command" and d["name"] == "rewind":
                self._signal("rollback", e, "rewind", "rewind")
            elif e.kind == "tool_result":
                call = calls.get(d["tool_use_id"] or "")
                if d["rejected"]:
                    self._signal("rejection", e, "rejection", "拒否されたツール呼び出し: %s。直後のユーザー発言: %s" % (
                        e_ref(call), e_ref(next_reaction(e))))
                elif d["is_error"] and not d["interrupted"] and call is not None:
                    key = failure_key(call.ev)
                    prev = failures.setdefault(key, [])
                    prev.append(e)
                    if len(prev) >= 2:
                        if key not in groups:
                            groups[key] = "F%d" % (len(groups) + 1)
                        gid = groups[key]
                        self._signal("repeated_failure", e, "repeated_failure",
                                     "%s の %d 回目の失敗。%s と同じキーの呼び出し（前の失敗: %s）" % (
                                         gid, len(prev), e_ref(call), e_ref(prev[-2])), group=gid)
            elif e.kind == "tool_use":
                name = d["name"]
                if name in cf.BASH_TOOL_NAMES and d["command_head"]:
                    command = d["command_head"]
                    for kind in detect_command_rollbacks(command):
                        self._signal("rollback", e, kind, kind)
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
                            deleted.add(branch)
                        elif op == "force" or branch in deleted:
                            recreated.append(branch)
                            deleted.discard(branch)
                    if recreated:
                        self._signal("rollback", e, "branch_recreate",
                                     "branch_recreate。ブランチ: %s" % ", ".join(recreated))
                res = results.get(d["id"] or "")
                failed = bool(res and res.ev.data["is_error"])
                if name in ("Edit", "MultiEdit") and d["edits"] and not failed:
                    for el in d["edits"]:
                        if el["old_sha"] is None or el["new_sha"] is None:
                            continue
                        undone = seen_edits.get((d["file_path"], el["new_sha"], el["old_sha"]))
                        if undone is not None:
                            self._signal("rollback", e, "reverse_edit",
                                         "reverse_edit。戻された編集: %s" % e_ref(undone))
                        seen_edits[(d["file_path"], el["old_sha"], el["new_sha"])] = e
                if name in cf.EDIT_TOOL_NAMES:
                    category = cf.config_category(d["file_path"])
                    if category:
                        text = "%s。直前のユーザー発言: %s" % (category, e_ref(prev_reaction(e)))
                        if failed:
                            text += "。失敗"
                        self._signal("config_edit", e, category, text)
        self.signals.sort(key=lambda s: (s["entry"], s["order"]))
        for i, s in enumerate(self.signals, 1):
            s["id"] = "S%d" % i

    def stats(self) -> Dict[str, Any]:
        return {
            "user_turns": self.turns,
            "assistant_messages": len(self.message_ids) + self.anonymous_messages,
            "tool_calls": sum(1 for e in self.entries if e.kind == "tool_use"),
            "tool_errors": self.tool_errors,
            "tool_error_rate": round(self.tool_errors / self.tool_results, 3) if self.tool_results else None,
            "turns_to_first_edit": self.first_edit_turn,
        }

    def signal_counts(self) -> Dict[str, int]:
        counts = {}
        for kind, key in SIGNAL_COUNT_KEYS:
            if kind == "repeated_failure":
                counts[key] = len({s["group"] for s in self.signals if s["kind"] == kind})
            else:
                counts[key] = sum(1 for s in self.signals if s["kind"] == kind)
        return counts


# ---------------------------------------------------------------- rendering


class Line:
    __slots__ = ("text", "entry", "turn", "fence", "heading_of")

    def __init__(self, text: str, entry: Optional[int], turn: int, fence: Optional[str] = None,
                 heading_of: Optional[int] = None):
        self.text = text
        self.entry = entry
        self.turn = turn
        self.fence = fence
        self.heading_of = heading_of


def wrap(text: str) -> List[str]:
    out: List[str] = []
    for line in LINE_BREAK_RE.split(text):
        while len(line) > WRAP_CHARS:
            out.append(line[:WRAP_CHARS] + WRAP_MARK)
            line = line[WRAP_CHARS:]
        out.append(line)
    return out


def wrap_outside(text: str) -> List[str]:
    """フェンスの外の 1 行を折り返す。続きの行は本文の一部なので、印や見出しの形にならないよう前置きを付ける。"""
    lines = wrap(text)
    return lines[:1] + [escape_body_line(x) for x in lines[1:]]


def _escape_break(m: "re.Match[str]") -> str:
    ch = m.group(0)
    if ch == "\r\n" or ch == "\n":
        return "\\n"
    if ch == "\r":
        return "\\r"
    return "\\u%04x" % ord(ch)


def one_line(text: str) -> str:
    """フェンスの外に書く本文由来の値の改行をエスケープし、前処理の印や見出しの行を作れないようにする。

    str.splitlines() が行の区切りとみなす文字はすべて改行として扱う。
    """
    return LINE_BREAK_RE.sub(_escape_break, text.replace("\\", "\\\\"))


def clip(text: str, limit: int = HEADER_VALUE_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def escape_body_line(line: str) -> str:
    """本文の行が、前処理の印（【…】）、見出し（#）、フェンス（` や ~）と同じ形にならないよう前置きを付ける。

    前置きは「\\」。もともと「\\」で始まる行にも付けるので、先頭の「\\」を 1 つ外せば元に戻る。
    """
    if line.startswith(("【", "\\", "`", "~")) or BODY_HEADING_RE.match(line):
        return "\\" + line
    return line


def fence_for(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def heading(entry: Entry, calls: Dict[str, Entry]) -> str:
    d = entry.ev.data
    k = entry.kind
    if k == "user_prompt":
        return "ユーザー（作業中の発言）" if d["queued"] else "ユーザー"
    if k == "command":
        return "コマンド"
    if k == "shell_input":
        return "シェル（ユーザー）"
    if k == "shell_output":
        return "シェルの出力（E%d）" % entry.ref if entry.ref else "シェルの出力"
    if k == "subagent_report":
        h = "サブエージェントの報告（%s）" % (d["from"] or "不明")
        if entry.ref:
            h += "（E%d の %s への返事）" % (entry.ref, entry.ref_name)
        return h
    if k == "task_notification":
        return "完了の通知（E%d の %s）" % (entry.ref, entry.ref_name) if entry.ref else "完了の通知"
    if k == "interrupt":
        return "中断"
    if k == "assistant_text":
        return "エージェント"
    if k == "tool_use":
        return "ツール呼び出し: %s" % d["name"]
    if k == "tool_result":
        call = calls.get(d["tool_use_id"] or "")
        where = "E%d %s" % (call.number, call.ev.data["name"]) if call else "呼び出し不明"
        if d["user_answer"]:
            return "結果（%s）: ユーザーの回答" % where
        h = "結果（%s）" % where
        if d["rejected"]:
            h += ": 拒否"
        elif d["is_error"]:
            h += ": エラー"
        if d["truncated"]:
            h += ": 切り詰め（全 %d 文字）" % d["full_chars"]
        return h
    if k == "skill_text":
        return "スキルの読み込み: %s" % os.path.basename(d["skill_dir"].replace("\\", "/").rstrip("/"))
    if k == "compact":
        return "会話の圧縮"
    return k


def body_parts(entry: Entry) -> List[Tuple[Optional[str], str, bool]]:
    """エントリの本文を (ラベル, 値, フェンスで囲むか) の並びにする。ラベルが None の値はラベルを書かない。"""
    d = entry.ev.data
    k = entry.kind
    if k == "user_prompt":
        out: List[Tuple[Optional[str], str, bool]] = []
        if d["text"]:
            out.append((None, d["text"], True))
        if not d["text"] and d["attachments"]:
            out.append((None, "[画像のみ]" if "image" in d["attachments"] else "[%s のみ]" % d["attachments"][0], False))
        else:
            for a in d["attachments"]:
                out.append((None, "[画像]" if a == "image" else "[%s]" % a, False))
        return out
    if k == "command":
        return [(None, "/%s%s" % (d["name"], (" " + d["args"]) if d["args"] else ""), True)]
    if k == "shell_input":
        return [(None, d["command"], True)]
    if k in ("shell_output",):
        return [(None, d["text"], True)]
    if k in ("subagent_report", "task_notification"):
        return [(None, d["text"], True)]
    if k == "interrupt":
        return [(None, "ツールの実行中に中断" if d["variant"] == "tool_use" else "応答の途中で中断", False)]
    if k == "assistant_text":
        return [(None, "\n\n".join(entry.texts), True)]
    if k == "tool_use":
        return [(label, value, fenced) for label, value, fenced in d["input_view"]]
    if k == "tool_result":
        out = [(None, d["text"], True)]
        for a in d["attachments"]:
            out.append((None, "[画像]" if a == "image" else "[%s]" % a, False))
        return out
    if k == "skill_text":
        return [(None, "本文は省略（%s）" % d["skill_dir"], False)]
    if k == "compact":
        return [(None, "ここで会話が圧縮された", False)]
    return []


def render_entry(entry: Entry, calls: Dict[str, Entry]) -> List[Line]:
    n, t = entry.number, entry.turn
    lines = [Line("### E%d %s" % (n, clip(one_line(heading(entry, calls)))), n, t, heading_of=n)]
    for label, value, fenced in body_parts(entry):
        if fenced:
            if label is not None:
                lines.extend(Line(x, n, t) for x in wrap_outside("%s:" % escape_body_line(one_line(label))))
            f = fence_for(value)
            lines.append(Line(f + "text", n, t))
            lines.extend(Line(escape_body_line(x), n, t, fence=f) for x in wrap(value))
            lines.append(Line(f, n, t))
        else:
            # ラベルは Agent の input のキーなど本文由来のことがあるので、行頭に来ても印の形にしない。
            text = one_line(value) if label is None else "%s: %s" % (escape_body_line(one_line(label)),
                                                                     one_line(value))
            lines.extend(Line(x, n, t) for x in wrap_outside(text))
    lines.append(Line("", n, t))
    for mark in entry.marks:
        lines.extend(Line(x, n, t) for x in wrap_outside("【シグナル %s %s】%s" % (
            mark["id"], SIGNAL_LABELS[mark["kind"]], mark["text"])))
        lines.append(Line("", n, t))
    return lines


def entry_groups(entries: List[Entry]) -> List[List[Entry]]:
    """ターンの中で、ツール呼び出しとその結果（間に挟まるエントリを含む）を離さない組に分ける。"""
    groups: List[List[Entry]] = []
    i = 0
    result_pos: Dict[str, int] = {}
    for idx, e in enumerate(entries):
        if e.kind == "tool_result" and e.ev.data["tool_use_id"]:
            result_pos.setdefault(e.ev.data["tool_use_id"], idx)
    while i < len(entries):
        end = i
        j = i
        while j <= end:
            e = entries[j]
            if e.kind == "tool_use" and e.ev.data["id"] in result_pos:
                end = max(end, result_pos[e.ev.data["id"]])
            j += 1
        groups.append(entries[i:end + 1])
        i = end + 1
    return groups


class Partitioner:
    """会話の記録の行を、文字数と行数の上限に収まる part に区切る。"""

    def __init__(self, budget_chars: int, budget_lines: int):
        self.budget_chars = budget_chars
        self.budget_lines = budget_lines
        self.parts: List[List[Line]] = []
        self.cur: List[Line] = []
        self.chars = 0

    @staticmethod
    def size(lines: List[Line]) -> int:
        return sum(len(x.text) + 1 for x in lines)

    def fits(self, lines: List[Line], empty: bool = False) -> bool:
        chars = 0 if empty else self.chars
        count = 0 if empty else len(self.cur)
        return chars + self.size(lines) <= self.budget_chars and count + len(lines) <= self.budget_lines

    def add(self, lines: List[Line]) -> None:
        self.cur.extend(lines)
        self.chars += self.size(lines)

    def close(self) -> None:
        if self.cur:
            self.parts.append(self.cur)
        self.cur = []
        self.chars = 0

    def place(self, lines: List[Line]) -> bool:
        if self.fits(lines):
            self.add(lines)
            return True
        if self.fits(lines, empty=True):
            self.close()
            self.add(lines)
            return True
        return False

    def split(self, lines: List[Line], headings: Dict[int, str]) -> None:
        # 行の境目で分ける。フェンスの中で切るときは閉じて、次の part で見出しとともに開き直す。
        margin_lines, margin_chars = 4, 200
        for line in lines:
            prev_fence = self.cur[-1].fence if self.cur else None
            if prev_fence and line.fence is None and line.text == prev_fence:
                self.add([line])
                continue
            closing = [Line(prev_fence, None, line.turn)] if prev_fence else []
            need = len(line.text) + 1 + self.size(closing) + margin_chars
            if self.cur and (self.chars + need > self.budget_chars or
                             len(self.cur) + 1 + len(closing) + margin_lines > self.budget_lines):
                prev = self.cur[-1]
                # 直前の行がこの行のフェンスの開きなら、開きだけを残して閉じることになるので、次の part に回す。
                opening = line.fence is not None and prev.fence is None and prev.text == line.fence + "text"
                if opening:
                    self.cur.pop()
                    self.chars -= len(prev.text) + 1
                    closing = []
                self.add(closing)
                self.close()
                if line.entry is not None and line.heading_of is None:
                    self.add([Line("（E%d の続き）" % line.entry, line.entry, line.turn),
                              Line(headings[line.entry], line.entry, line.turn, heading_of=line.entry)])
                    if opening or (prev.fence and line.fence == prev.fence):
                        self.add([Line(line.fence + "text", line.entry, line.turn)])
                elif opening:
                    self.add([prev])
            self.add([line])


def partition(turn_blocks: List[Tuple[int, List[Line], List[List[Line]]]], budget_chars: int,
              budget_lines: int, headings: Dict[int, str]) -> List[List[Line]]:
    p = Partitioner(budget_chars, budget_lines)
    for _, all_lines, groups in turn_blocks:
        if p.place(all_lines):
            continue
        for group in groups:
            if not p.place(group):
                p.split(group, headings)
    p.close()
    return p.parts


def render_session(sid: str, conv: Conversation, header: Dict[str, Any], part_chars: int,
                   bad: int, oversized: int) -> List[Tuple[str, Dict[str, Any]]]:
    """エントリを書式にして part に区切り、(本文, part の情報) の並びを返す。"""
    calls = conv._calls()
    turn_start: Dict[int, Optional[Entry]] = {}
    by_turn: Dict[int, List[Entry]] = {}
    for e in conv.entries:
        by_turn.setdefault(e.turn, []).append(e)
        if e.turn not in turn_start:
            turn_start[e.turn] = e if e.kind in TURN_KINDS else None
    turn_blocks = []
    headings: Dict[int, str] = {}
    for turn in sorted(by_turn):
        entries = by_turn[turn]
        first = entries[0]
        ts = iso(first.ev.timestamp) if first.kind in TURN_KINDS else None
        title = "## ターン %d（%s）" % (turn, ts) if ts else "## ターン %d" % turn
        head = [Line(title, None, turn), Line("", None, turn)]
        groups = []
        for group in entry_groups(entries):
            lines: List[Line] = []
            for e in group:
                rendered = render_entry(e, calls)
                headings[e.number] = rendered[0].text
                lines.extend(rendered)
            groups.append(lines)
        groups[0] = head + groups[0]
        turn_blocks.append((turn, [x for g in groups for x in g], groups))

    max_e = len(conv.entries)
    max_t = conv.turns
    worst = header_lines(sid, header, 999999, 999999, (max_e, max_e), (max_t, max_t), True, True, bad, oversized)
    worst += ["（ターン %d の続き。ターン %d のユーザー発言は E%d、part %d）" % (max_t, max_t, max_e, 999999), "",
              "【part %d/%d ここまで】" % (999999, 999999)]
    reserve_chars = sum(len(x) + 1 for x in worst) + 20
    reserve_lines = len(worst) + 2
    parts = partition(turn_blocks, part_chars - reserve_chars, PART_MAX_LINES - reserve_lines, headings)

    entry_part: Dict[int, int] = {}
    for i, lines in enumerate(parts, 1):
        for x in lines:
            if x.entry is not None:
                entry_part.setdefault(x.entry, i)
    out = []
    total = len(parts)
    for i, lines in enumerate(parts, 1):
        entries = [x.entry for x in lines if x.entry is not None]
        turns = [x.turn for x in lines]
        e_range = (min(entries), max(entries)) if entries else (None, None)
        t_range = (min(turns), max(turns)) if turns else (0, 0)
        first = lines[0] if lines else None
        mid_start = bool(first and not first.text.startswith("## ターン"))
        last_turn = t_range[1]
        nxt = parts[i] if i < total else None
        mid_end = bool(nxt and nxt[0].turn == last_turn and not nxt[0].text.startswith("## ターン"))
        text_lines = header_lines(sid, header, i, total, e_range, t_range, mid_start, mid_end, bad, oversized)
        if mid_start and first is not None:
            start = turn_start.get(first.turn)
            if start is not None:
                text_lines.append("（ターン %d の続き。ターン %d のユーザー発言は E%d、part %d）" % (
                    first.turn, first.turn, start.number, entry_part.get(start.number, i)))
            else:
                text_lines.append("（ターン %d の続き）" % first.turn)
            text_lines.append("")
        text_lines.extend(x.text for x in lines)
        text_lines.append("【part %d/%d ここまで】" % (i, total))
        body = "\n".join(text_lines) + "\n"
        out.append((body, {"entries": list(e_range), "turns": list(t_range)}))
    for s in conv.signals:
        s["part"] = entry_part.get(s["entry"])
    return out


def header_lines(sid: str, header: Dict[str, Any], n: int, total: int, e_range, t_range,
                 mid_start: bool, mid_end: bool, bad: int, oversized: int) -> List[str]:
    lines = ["# 会話の記録 %s part %d/%d" % (clip(one_line(sid)), n, total), "",
             "- タイトル: %s" % clip(one_line(header["title"] or "なし")),
             "- プロジェクト: %s（ブランチ: %s）" % (clip(one_line(header["project_cwd"] or "不明")),
                                              clip(one_line("、".join(header["git_branches"]) or "不明"))),
             "- 期間: %s 〜 %s" % (header["started_at"] or "不明", header["ended_at"] or "不明"),
             "- migiude: %s" % one_line(header["migiude"])]
    if e_range[0] is not None:
        start = "ターン %d の途中から" % t_range[0] if mid_start else "ターン %d から" % t_range[0]
        end = "ターン %d の途中まで" % t_range[1] if mid_end else "ターン %d まで" % t_range[1]
        lines.append("- この part: E%d〜E%d（%s%s）" % (e_range[0], e_range[1], start, end))
    if n == 1:
        lines.append("- 読めなかった行: 壊れた行 %d、巨大な行 %d（ファイルと行番号は meta.json の parse）" % (
            bad, oversized))
    lines.append("")
    return lines


def format_check(versions: List[str]) -> Dict[str, Any]:
    """セッションを記録した Claude Code の版が、形式を確かめた範囲に入っているか。

    版が 1 つも無い、読めない、範囲の外のどれかがあれば verified を偽にする。
    """
    unverified = [v for v in versions if not cf.is_verified_version(v)]
    if not versions:
        reason = "missing"
    elif any(cf.parse_version(v) is None for v in unverified):
        reason = "unparseable"
    elif unverified:
        reason = "out_of_range"
    else:
        reason = None
    return {"verified": reason is None, "verified_range": cf.verified_range_text(),
            "unverified_versions": unverified, "reason": reason}


def migiude_label(loaded: bool, version: Optional[Dict[str, Any]]) -> str:
    if not loaded:
        return "読み込みなし"
    if not version or not version.get("tag"):
        return "読み込みあり（版は特定できず）"
    approx = "、近似" if version.get("approximate") else ""
    return "読み込みあり（版 %s、%s%s）" % (version["tag"], version["method"], approx)


# ---------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Claude Code のセッション履歴から、監査用の会話の記録を作る。")
    p.add_argument("--session", action="append", help="セッション ID（複数回指定できる）")
    p.add_argument("--path", action="append", help="JSONL ファイルまたはディレクトリ（複数回指定できる）")
    p.add_argument("--project", help="プロジェクト（パスなら cwd の前方一致、それ以外は部分一致）")
    p.add_argument("--since", help="この時刻以降に動いていたセッション（YYYY-MM-DD か ISO 8601）")
    p.add_argument("--until", help="この時刻より前に始まったセッション（日付だけならその日を含む）")
    p.add_argument("--root", default="~/.claude/projects", help="探す場所（既定: ~/.claude/projects）")
    p.add_argument("--repo", help="skills リポジトリ。指定すると migiude の版を特定する")
    p.add_argument("--only-migiude", action="store_true", help="migiude が読み込まれたセッションだけを出力する")
    p.add_argument("--include-subagents", action="store_true", help="サブエージェントの記録も別のセッションとして読む")
    p.add_argument("--max-result", type=int, default=2000,
                   help="ツールの結果を先頭と末尾だけにする文字数（既定: 2000）。ツールの入力は切り詰めない")
    p.add_argument("--part-chars", type=int, default=16000,
                   help="会話の記録の 1 つの part の文字数の上限（既定: 16000、%d 以上）" % MIN_PART_CHARS)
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


def check_values(args) -> None:
    for name in POSITIVE_ARGS:
        if getattr(args, name) <= 0:
            raise UsageError("--%s must be positive" % name.replace("_", "-"))
    if args.part_chars < MIN_PART_CHARS:
        raise UsageError("--part-chars must be at least %d" % MIN_PART_CHARS)


def _run(args) -> int:
    if not (args.session or args.path or args.project or args.since or args.until):
        raise UsageError("no range given: use --session, --path, --project, --since or --until")
    check_values(args)
    out_dir = os.path.abspath(os.path.expanduser(args.out_dir))
    if os.path.exists(out_dir) and (not os.path.isdir(out_dir) or os.listdir(out_dir)):
        raise UsageError("out-dir is not empty: %s" % args.out_dir)
    rng = Range(args)
    warnings: List[str] = []
    files = collect_files(args, warnings)
    root = os.path.abspath(os.path.expanduser(args.root))
    created = not os.path.exists(out_dir)
    try:
        os.makedirs(os.path.join(out_dir, "sessions"), exist_ok=True)
        return _process(args, out_dir, rng, warnings, files, root)
    except OutputError:
        remove_output(out_dir, created)
        raise
    except OSError as e:
        if getattr(e, "filename", None) and str(e.filename).startswith(out_dir):
            remove_output(out_dir, created)
            raise OutputError(e.strerror or str(e))
        raise


def remove_output(out_dir: str, created: bool) -> None:
    """書きかけの出力を残さない。出力先を作ったのがこの実行なら出力先ごと消す。"""
    if created:
        shutil.rmtree(out_dir, ignore_errors=True)
        return
    for name in os.listdir(out_dir) if os.path.isdir(out_dir) else []:
        path = os.path.join(out_dir, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def write_text(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        raise OutputError(e.strerror or str(e))


def write_json(path: str, value: Any) -> None:
    write_text(path, json.dumps(value, indent=1, ensure_ascii=False))


def _process(args, out_dir: str, rng: Range, warnings: List[str], files: List[FileInfo], root: str) -> int:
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

    # 2. 飛ばしたファイルに、選ばれたセッションの行があれば補完する。1 回の走査で済ませる。
    if skipped and selected:
        for info in skipped:
            scan_file(info, args.max_line_bytes, scans, selected, reads)

    for sid in rng.sessions:
        if not any(sid == k or sid in stems_of(scans[k]) for k in scans):
            warnings.append("session not found: %s" % sid)

    tags = None
    if args.repo:
        tags = load_tags(os.path.abspath(os.path.expanduser(args.repo)), warnings)

    index_sessions: List[Dict[str, Any]] = []
    totals: Dict[str, Any] = {"files": len(files), "unreadable_files": 0, "sessions": 0, "empty_sessions": 0,
                              "migiude_sessions": 0, "bad_json_lines": 0, "oversized_lines": 0,
                              "transcript_chars": 0, "parts": 0, "non_human_user_lines": {},
                              "unverified_version_sessions": 0, "unverified_version_sessions_not_written": 0,
                              "unrecognized_types": {}}
    unverified_versions: Dict[str, int] = {}
    used_names: set = set()

    # 3. 会話の記録（セッションごとに読み、書き出したら捨てる）。
    for sid in sorted(selected, key=lambda k: (scans[k].first.timestamp() if scans[k].first else 0, k)):
        sfiles = [files[i] for i in sorted(scans[sid].files)]
        data = read_session(sid, sfiles, args, reads)
        project_cwd = data.cwds[0] if data.cwds else None
        if not rng.match(sid, [f.stem for f in sfiles], project_cwd, data.first, data.last):
            continue
        for k, v in data.non_human.items():
            totals["non_human_user_lines"][k] = totals["non_human_user_lines"].get(k, 0) + v
        for k, v in data.unrecognized_types.items():
            totals["unrecognized_types"][k] = totals["unrecognized_types"].get(k, 0) + v
        # 形式が変わると、migiude の読み込みやイベントを検出できずに下で外れうるので、外す前に確かめる。
        check = format_check(uniq(data.versions))
        # 版のキーを持たない種類の行（queue-operation など）だけのセッションは、版が無くて当然なので数えない。
        # 行の種類が変わったことは unrecognized_types で分かる。
        if not data.versions and not data.events:
            check["verified"] = True
            check["reason"] = None
        if not check["verified"]:
            totals["unverified_version_sessions"] += 1
            for v in check["unverified_versions"] or ["(none)"]:
                unverified_versions[v] = unverified_versions.get(v, 0) + 1
        if not any(e.kind in CONVERSATION_KINDS for e in data.events):
            totals["empty_sessions"] += 1
            if not check["verified"]:
                totals["unverified_version_sessions_not_written"] += 1
            if sid in rng.sessions or any(f.stem in rng.sessions for f in sfiles):
                warnings.append("session has no conversation: %s" % sid)
            continue
        conv = Conversation(data.events, data.uuids)
        loaded = bool(conv.loads)
        totals["sessions"] += 1
        if loaded:
            totals["migiude_sessions"] += 1
        if args.only_migiude and not loaded:
            if not check["verified"]:
                totals["unverified_version_sessions_not_written"] += 1
            continue
        version = None
        if loaded:
            first_load = cf.parse_timestamp(conv.loads[0]["timestamp"])
            version = identify_version(tags, conv.skill_sha, first_load or data.first)
        stats = conv.stats()
        stats["duration_seconds"] = (data.last - data.first).total_seconds() if data.first and data.last else None
        stats["subagent_files"] = count_subagent_files(sid, sfiles)
        header = {
            "title": data.title, "project_cwd": project_cwd, "git_branches": uniq(data.branches),
            "started_at": iso(data.first), "ended_at": iso(data.last), "migiude": migiude_label(loaded, version),
        }
        rendered = render_session(sid, conv, header, args.part_chars, len(data.bad), len(data.oversized))
        name = safe_name(sid)
        while name in used_names:
            name += "_"
        used_names.add(name)
        sdir = os.path.join(out_dir, "sessions", name)
        try:
            os.makedirs(sdir, exist_ok=True)
        except OSError as e:
            raise OutputError(e.strerror or str(e))
        width = max(3, len(str(len(rendered))))
        parts_meta = []
        part_paths = []
        chars = 0
        for i, (body, info) in enumerate(rendered, 1):
            fname = "part-%0*d.md" % (width, i)
            write_text(os.path.join(sdir, fname), body)
            parts_meta.append({"file": fname, "chars": len(body), "entries": info["entries"], "turns": info["turns"]})
            part_paths.append("sessions/%s/%s" % (name, fname))
            chars += len(body)
        signals = [{"id": s["id"], "kind": s["kind"], "detail": s["detail"], "group": s["group"],
                    "turn": s["turn"], "entry": s["entry"], "part": s.get("part")} for s in conv.signals]
        counts = conv.signal_counts()
        meta = {
            "schema_version": SCHEMA_VERSION,
            "session_id": sid,
            "title": data.title,
            "files": [f.display for f in sfiles],
            "project_cwd": project_cwd,
            "cwds": uniq(data.cwds),
            "git_branches": uniq(data.branches),
            "claude_code_versions": uniq(data.versions),
            "format_check": check,
            "started_at": iso(data.first),
            "ended_at": iso(data.last),
            "migiude": {"loaded": loaded, "loads": conv.loads, "text_sha256": conv.skill_sha, "version": version},
            "parts": parts_meta,
            "entry_uuids": [None] + [e.uuid for e in conv.entries],
            "signals": signals,
            "signal_counts": counts,
            "stats": stats,
            "parse": {
                "lines": data.lines + len(data.bad) + len(data.oversized),
                "duplicate_lines": data.duplicates,
                "bad_json_count": len(data.bad),
                "bad_json_lines": data.bad[:MAX_LINE_NUMBERS],
                "oversized_count": len(data.oversized),
                "oversized_lines": data.oversized[:MAX_LINE_NUMBERS],
                "unknown_types": data.unknown_types,
                "unrecognized_types": data.unrecognized_types,
                "non_human_user_lines": data.non_human,
            },
        }
        write_json(os.path.join(sdir, "meta.json"), meta)
        totals["bad_json_lines"] += len(data.bad)
        totals["oversized_lines"] += len(data.oversized)
        totals["transcript_chars"] += chars
        totals["parts"] += len(rendered)
        index_sessions.append({
            "session_id": sid,
            "title": data.title,
            "meta": "sessions/%s/meta.json" % name,
            "parts": part_paths,
            "transcript_chars": chars,
            "project_cwd": project_cwd,
            "started_at": meta["started_at"],
            "ended_at": meta["ended_at"],
            "migiude_loaded": loaded,
            "migiude_version": version,
            "format_verified": check["verified"],
            "signal_counts": counts,
            "stats": stats,
        })

    if totals["unverified_version_sessions"]:
        detail = ", ".join("%s: %d" % (v, n) for v, n in sorted(unverified_versions.items()))
        not_written = totals["unverified_version_sessions_not_written"]
        warnings.append("sessions recorded by Claude Code versions whose format is not verified "
                        "(verified %s): %d sessions, %d written, %d not written (%s)" % (
                            cf.verified_range_text(), totals["unverified_version_sessions"],
                            totals["unverified_version_sessions"] - not_written, not_written, detail))
    if totals["unrecognized_types"]:
        detail = ", ".join("%s: %d" % (k, n) for k, n in sorted(totals["unrecognized_types"].items()))
        warnings.append("lines of unrecognized types were not read (%s)" % detail)

    for k in sorted(totals["non_human_user_lines"]):
        key, _, value = k.partition("=")
        known = cf.KNOWN_TURN_ORIGINS if key == "turnOrigin" else cf.KNOWN_ORIGIN_KINDS
        if value not in known:
            warnings.append("user lines with unknown %s were not treated as utterances: %s (%d lines)" % (
                key, value, totals["non_human_user_lines"][k]))
    totals["unreadable_files"] = len(reads.unreadable)
    attempted = reads.opened | reads.unreadable
    nothing_opened = not files or (bool(attempted) and not reads.opened)
    index = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(),
        "args": {
            "since": args.since, "until": args.until, "project": args.project,
            "session": args.session or [], "path": args.path or [], "only_migiude": args.only_migiude,
            "max_result": args.max_result, "part_chars": args.part_chars,
            "root": None if args.path else root, "repo": args.repo,
            "include_subagents": args.include_subagents,
        },
        "warnings": warnings,
        "totals": totals,
        "sessions": index_sessions,
    }
    write_json(os.path.join(out_dir, "index.json"), index)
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
