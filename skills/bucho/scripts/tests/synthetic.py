"""長い本文を含む合成のセッション履歴を、テストの中で一時ファイルに書く。中身はすべて架空。

数千文字の本文を fixtures のファイルに手で書く代わりに、同じ形の行をここで組み立てる。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, List

REJECT = ("The user doesn't want to proceed with this tool use. The tool use was rejected "
          "(eg. if it was a file edit, the new_string was NOT written to the file).")


def long_text(prefix: str, n: int) -> str:
    out: List[str] = []
    size = 0
    i = 0
    while size < n:
        line = "%s の合成の本文。%d\n" % (prefix, i)
        out.append(line)
        size += len(line)
        i += 1
    return "".join(out)[:n]


class Writer:
    def __init__(self, sid: str, day: int):
        self.sid = sid
        self.day = day
        self.n = 0
        self.lines: List[str] = []

    def ts(self, sec: int, ms: int = 0) -> str:
        return "2026-11-%02dT%02d:%02d:%02d.%03dZ" % (self.day, 9 + sec // 3600, (sec // 60) % 60, sec % 60, ms)

    def add(self, rec: Dict[str, Any], sec: int, ms: int = 0) -> None:
        self.n += 1
        base = {"type": rec.pop("type"), "uuid": "%s-%03d" % (self.sid, self.n), "sessionId": self.sid,
                "timestamp": self.ts(sec, ms), "cwd": "/work/app"}
        base.update(rec)
        self.lines.append(json.dumps(base, ensure_ascii=False))

    def user(self, content: Any, sec: int, ms: int = 0, **kw: Any) -> None:
        self.add(dict(type="user", message={"role": "user", "content": content}, **kw), sec, ms)

    def asst(self, blocks: List[Dict[str, Any]], sec: int, mid: str) -> None:
        self.add(dict(type="assistant", message={"id": mid, "role": "assistant", "content": blocks}), sec)

    def use(self, tid: str, name: str, inp: Dict[str, Any], sec: int, mid: str) -> None:
        self.asst([{"type": "tool_use", "id": tid, "name": name, "input": inp}], sec, mid)

    def result(self, tid: str, content: Any, sec: int, is_error: bool = False, **kw: Any) -> None:
        block: Dict[str, Any] = {"type": "tool_result", "tool_use_id": tid, "content": content}
        if is_error:
            block["is_error"] = True
        self.user([block], sec, **kw)

    def attachment(self, att: Dict[str, Any], sec: int) -> None:
        self.add(dict(type="attachment", attachment=att), sec)

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


def notification(tool_use_id: str, task_id: str) -> str:
    return ("<task-notification><tool-use-id>%s</tool-use-id><task-id>%s</task-id>"
            "<result>完了</result></task-notification>" % (tool_use_id, task_id))


def transcript() -> str:
    w = Writer("s-transcript", 24)
    w.user("# 見出しを含む依頼\n\n次のコードを直して:\n```python\nprint(1)\n```", 0)
    w.asst([{"type": "thinking", "thinking": "THINKING_SHOULD_NOT_APPEAR", "signature": "x"}], 1, "m1")
    w.asst([{"type": "text", "text": "前半の発言。"}], 2, "m1")
    w.asst([{"type": "text", "text": "後半の発言。"}], 3, "m1")
    w.asst([{"type": "text", "text": "   "}], 4, "m2")
    w.use("tb1", "Bash", {"command": "cat big.log", "description": "ログを読む"}, 5, "m3")
    w.result("tb1", long_text("BASHRESULT", 3000), 6)
    w.use("tb2", "Bash", {"command": "cat exact.log"}, 7, "m4")
    w.result("tb2", "E" * 2000, 8)
    w.use("tb3", "Bash", {"command": "npm test"}, 9, "m5")
    w.result("tb3", long_text("ERRORRESULT", 5000), 10, is_error=True)
    w.use("tr1", "Read", {"file_path": "/work/app/a.md"}, 11, "m6")
    w.result("tr1", [{"type": "text", "text": "ファイルの中身\n<system-reminder>REMINDER_SHOULD_NOT_APPEAR</system-reminder>"}], 12)
    w.use("tw1", "Write", {"file_path": "/work/app/b.md", "content": long_text("WRITECONTENT", 3000)}, 13, "m7")
    w.result("tw1", "File created.", 14)
    w.use("te1", "Edit", {"file_path": "/work/app/b.md", "old_string": long_text("OLDSTRING", 3000),
                          "new_string": long_text("NEWSTRING", 3000)}, 15, "m8")
    w.result("te1", "The file has been updated.", 16)
    w.use("ta1", "Agent", {"description": "調べる", "prompt": long_text("AGENTPROMPT", 3000),
                           "subagent_type": "general-purpose"}, 17, "m9")
    w.result("ta1", [{"type": "text", "text": long_text("AGENTRESULT", 3000)}], 18)
    w.use("tb4", "Bash", {"command": "cat wide.txt"}, 19, "m10")
    w.result("tb4", "W" * 1500, 20)
    w.add(dict(type="api-request-blob", message={"content": [{"type": "text", "text": "BLOB_SHOULD_NOT_APPEAR"}]}), 21)
    w.attachment({"type": "hook_additional_context", "content": "ATTACHMENT_SHOULD_NOT_APPEAR"}, 21)
    w.add(dict(type="system", subtype="compact_boundary", content="Conversation compacted"), 22)
    w.user("This session is being continued.", 23, isCompactSummary=True)
    w.use("tk1", "Skill", {"skill": "migiude"}, 24, "m11")
    w.result("tk1", "Launching skill: migiude", 25)
    w.user([{"type": "text", "text": "Base directory for this skill: /x/skills/migiude\n\n# migiude\n\nSKILLBODY_SHOULD_NOT_APPEAR\n"}],
           26, isMeta=True, sourceToolUseID="tk1")
    return w.text()


def shell_tags() -> str:
    w = Writer("s-shell", 23)
    w.user("<bash-input>git status</bash-input>", 0)
    w.user("<bash-stdout>%s</bash-stdout><bash-stderr>warning: 合成の警告</bash-stderr>" % long_text("SHELLOUT", 3000), 1)
    w.user("<bash-input>ls</bash-input><bash-stdout>a.txt</bash-stdout>", 2)
    w.user("状態を見て", 3)
    return w.text()


def time_skew() -> str:
    w = Writer("s-skew", 25)
    w.user("テストを流して", 100)
    w.use("tb1", "Bash", {"command": "npm test", "run_in_background": True}, 101, "m1")
    w.result("tb1", "started", 160)
    w.attachment({"type": "queued_command", "origin": {"kind": "task-notification"},
                  "prompt": notification("tb1", "bash-1")}, 104)
    w.use("ta1", "Agent", {"prompt": "調べて", "run_in_background": True}, 170, "m2")
    w.result("ta1", "Async agent launched successfully. agentId: s1 (合成の定型文)", 171)
    w.user([{"type": "text", "text": "報告: 調べた"}], 200, isMeta=True, origin={"kind": "peer", "from": "s1"})
    w.user(notification("ta1", "s1"), 199, ms=990)
    w.add(dict(type="system", subtype="compact_boundary", content="Conversation compacted"), 30000)
    w.user("This session is being continued.", 8400, isCompactSummary=True)
    w.user("続けて", 30010)
    return w.text()


def ask_user() -> str:
    w = Writer("s-ask", 26)
    w.user("設定を整えて", 0)
    w.use("tw1", "Write", {"file_path": "/work/app/x.md", "content": "x"}, 1, "m1")
    w.result("tw1", REJECT, 2, is_error=True, toolUseResult="User rejected tool use")
    w.use("tq1", "AskUserQuestion", {"questions": [{"question": "どこに書く？"}]}, 3, "m2")
    w.result("tq1", "User has answered: " + long_text("ANSWER", 3000), 4,
             toolUseResult={"questions": [{"question": "どこに書く？"}], "answers": {"どこに書く？": "README"}})
    w.use("te1", "Edit", {"file_path": "/work/app/CLAUDE.md", "old_string": "a", "new_string": "b"}, 5, "m3")
    w.result("te1", "The file has been updated.", 6)
    w.use("tq2", "AskUserQuestion", {"questions": [{"question": "続ける？"}]}, 7, "m4")
    w.result("tq2", REJECT, 8, is_error=True, toolUseResult="User rejected tool use")
    return w.text()


def queued_human() -> str:
    w = Writer("s-queued", 27)
    w.user("デプロイの準備をして", 0)
    w.use("tb1", "Bash", {"command": "make deploy"}, 1, "m1")
    w.result("tb1", REJECT, 2, is_error=True, toolUseResult="User rejected tool use")
    w.attachment({"type": "queued_command", "origin": {"kind": "human"}, "humanTurn": True,
                  "prompt": "deploy はまだしないで"}, 3)
    w.attachment({"type": "queued_command", "origin": {"kind": "human"}, "humanTurn": True,
                  "prompt": [{"type": "text", "text": "先にテストだけ"}]}, 4)
    w.attachment({"type": "queued_command", "origin": {"kind": "task-notification"},
                  "prompt": notification("tx", "t9")}, 5)
    w.attachment({"type": "hook_additional_context", "content": "HOOK_SHOULD_NOT_APPEAR"}, 5)
    w.use("tb2", "Bash", {"command": "make test"}, 6, "m2")
    w.result("tb2", "ok", 7)
    w.asst([{"type": "text", "text": "テストだけ流した。"}], 8, "m3")
    return w.text()


def peer_report() -> str:
    w = Writer("s-peer", 28)
    w.user("調査を任せて", 0)
    w.use("ta1", "Agent", {"prompt": "A を調べて", "run_in_background": True}, 1, "m1")
    w.result("ta1", "Async agent launched successfully. agentId: a1 (合成の定型文)", 2)
    w.user([{"type": "text", "text": long_text("REPORTA1", 3000)}], 3, isMeta=True, origin={"kind": "peer", "from": "a1"})
    w.user(notification("ta1", "a1"), 4)
    w.attachment({"type": "queued_command", "origin": {"kind": "task-notification"},
                  "prompt": notification("ta1", "a1")}, 4)
    w.use("ts1", "SendMessage", {"to": "a1", "message": "続きを調べて"}, 5, "m2")
    w.result("ts1", "sent", 6)
    w.user([{"type": "text", "text": "続きの報告"}], 7, isMeta=True, origin={"kind": "peer", "from": "a1"})
    w.user(notification("ts1", "a1"), 8)
    w.use("ta2", "Agent", {"prompt": "B を調べて", "run_in_background": True}, 9, "m3")
    w.result("ta2", "Async agent launched successfully. agentId: a2 (合成の定型文)", 10)
    w.use("ts2", "SendMessage", {"to": "a2", "message": "ついでに C も"}, 11, "m4")
    w.result("ts2", "sent", 12)
    w.user([{"type": "text", "text": "a2 の報告"}], 13, isMeta=True, origin={"kind": "peer", "from": "a2"})
    w.user(notification("ta2", "a2"), 14)
    w.use("ts3", "SendMessage", {"to": "a3", "message": "D を"}, 15, "m5")
    w.result("ts3", "sent", 16)
    w.user([{"type": "text", "text": "a3 の報告"}], 17, isMeta=True, origin={"kind": "peer", "from": "a3"})
    w.user([{"type": "text", "text": "誰でもない報告"}], 18, isMeta=True, origin={"kind": "peer", "from": "zz"})
    w.use("tr1", "Read", {"file_path": "/work/app/doc.md"}, 19, "m6")
    w.result("tr1", "例: <task-notification>KEEP_NOTIFICATION</task-notification>\n"
                    "<system-reminder>DROP_REMINDER</system-reminder>", 20)
    return w.text()


def long_session() -> str:
    """--part-chars を小さくして区切りを確かめるためのセッション。"""
    w = Writer("s-long", 29)
    w.user("ターン 1 の発言", 0)
    w.asst([{"type": "text", "text": "短い返事 1"}], 1, "m1")
    w.user("ターン 2 の発言", 2)
    for i in range(6):
        w.use("tl%d" % i, "Bash", {"command": "step %d" % i}, 3 + i * 2, "m2-%d" % i)
        w.result("tl%d" % i, long_text("STEP%d" % i, 900), 4 + i * 2)
    w.user("ターン 3 の発言", 20)
    w.use("terr", "Bash", {"command": "big failure"}, 21, "m3")
    w.result("terr", long_text("BIGERROR", 9000), 22, is_error=True)
    w.user("ターン 4 の発言", 23)
    w.use("twr", "Write", {"file_path": "/work/app/big.md", "content": long_text("BIGWRITE", 9000)}, 24, "m4")
    w.result("twr", "File created.", 25)
    w.user("ターン 5 の発言", 26)
    w.asst([{"type": "text", "text": "最後の返事"}], 27, "m5")
    return w.text()


BUILDERS: Dict[str, Callable[[], str]] = {
    "transcript.jsonl": transcript, "shell_tags.jsonl": shell_tags, "time_skew.jsonl": time_skew,
    "ask_user.jsonl": ask_user, "queued_human.jsonl": queued_human, "peer_report.jsonl": peer_report,
    "long_session.jsonl": long_session,
}


def build(name: str, directory: str) -> str:
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(BUILDERS[name]())
    return path
