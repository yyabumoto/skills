from __future__ import annotations

import os
import sys
import unittest
from datetime import timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import claude_format as cf  # noqa: E402


def user(content, **extra):
    record = {"type": "user", "uuid": "u", "sessionId": "s", "timestamp": "2026-11-01T00:00:00.000Z",
              "message": {"role": "user", "content": content}}
    record.update(extra)
    return record


def assistant(content, msg_id="m1"):
    return {"type": "assistant", "uuid": "a", "sessionId": "s", "timestamp": "2026-11-01T00:00:01.000Z",
            "message": {"id": msg_id, "role": "assistant", "content": content}}


def events(record, max_result=2000, tool_names=None):
    return cf.record_to_events(record, 0, 1, max_result, {} if tool_names is None else tool_names)


def kinds(record):
    return [e.kind for e in events(record)]


class UserPromptTest(unittest.TestCase):
    def test_string_and_text_blocks(self):
        ev = events(user("こんにちは"))
        self.assertEqual([e.kind for e in ev], ["user_prompt"])
        self.assertEqual(ev[0].data["text"], "こんにちは")
        self.assertFalse(ev[0].data["queued"])
        ev = events(user([{"type": "text", "text": "ブロック"}]))
        self.assertEqual(ev[0].data["text"], "ブロック")
        self.assertEqual(ev[0].data["attachments"], [])

    def test_image_with_text(self):
        ev = events(user([{"type": "image", "source": {}}, {"type": "text", "text": "見て"}]))
        self.assertEqual([e.kind for e in ev], ["user_prompt"])
        self.assertEqual(ev[0].data["attachments"], ["image"])

    def test_image_only_is_prompt(self):
        ev = events(user([{"type": "image", "source": {}}]))
        self.assertEqual([e.kind for e in ev], ["user_prompt"])
        self.assertEqual(ev[0].data["text"], "")
        self.assertEqual(ev[0].data["attachments"], ["image"])

    def test_not_truncated(self):
        ev = events(user("あ" * 50000), max_result=10)
        self.assertEqual(ev[0].data["text"], "あ" * 50000)

    def test_not_prompts(self):
        self.assertNotIn("user_prompt", kinds(user([{"type": "tool_result", "tool_use_id": "t", "content": "x"}])))
        self.assertEqual(kinds(user("meta", isMeta=True)), [])
        self.assertEqual(kinds(user("summary", isCompactSummary=True)), ["compact"])
        self.assertEqual(kinds(user("<local-command-stdout>ok</local-command-stdout>")), [])
        self.assertEqual(kinds(user("<command-name>/clear</command-name>")), ["command"])
        self.assertEqual(kinds(user("<system-reminder>\n注記\n</system-reminder>")), [])
        self.assertEqual(kinds(user([{"type": "text", "text": "<system-reminder>注記</system-reminder>\n"}])), [])
        note = "<task-notification><tool-use-id>t1</tool-use-id><task-id>a1</task-id></task-notification>"
        self.assertEqual(kinds(user(note)), ["task_notification"])
        self.assertEqual(kinds(user([{"type": "text", "text": note}])), ["task_notification"])
        self.assertEqual(kinds(user("<bash-input>ls</bash-input>")), ["shell_input"])
        self.assertEqual(kinds(user("<bash-stdout>a</bash-stdout>")), ["shell_output"])
        self.assertEqual(kinds(user("<bash-stderr>e</bash-stderr>")), ["shell_output"])
        side = "<side-sessions-event>x</side-sessions-event>\n<system-reminder>y</system-reminder>"
        self.assertEqual(kinds(user(side, turnOrigin="host_synthetic")), ["non_human"])
        self.assertEqual(kinds(user("タグの無い文", turnOrigin="host_synthetic")), ["non_human"])

    def test_human_origin(self):
        self.assertEqual(kinds(user("打った", turnOrigin="human", origin={"kind": "human"})), ["user_prompt"])
        self.assertEqual(kinds(user("キーなし")), ["user_prompt"])
        ev = events(user("x", turnOrigin="mystery"))
        self.assertEqual(ev[0].data, {"key": "turnOrigin", "value": "mystery"})

    def test_system_reminder_removed(self):
        ev = events(user("<system-reminder>前</system-reminder>\n直して\n<system-reminder>後</system-reminder>"))
        self.assertEqual(ev[0].data["text"], "直して")


class InterruptTest(unittest.TestCase):
    def test_variants(self):
        ev = events(user([{"type": "text", "text": "[Request interrupted by user for tool use]"}]))
        self.assertEqual(ev[0].kind, "interrupt")
        self.assertEqual(ev[0].data["variant"], "tool_use")
        ev = events(user([{"type": "text", "text": "[Request interrupted by user]"}]))
        self.assertEqual(ev[0].data["variant"], "request")


REJECT = ("The user doesn't want to proceed with this tool use. The tool use was rejected "
          "(eg. if it was a file edit, the new_string was NOT written to the file).")


class ToolResultTest(unittest.TestCase):
    def result(self, content, tool_use_result=None, is_error=True, max_result=2000, name=None):
        extra = {}
        if tool_use_result is not None:
            extra["toolUseResult"] = tool_use_result
        rec = user([{"type": "tool_result", "tool_use_id": "t1", "is_error": is_error, "content": content}], **extra)
        ev = events(rec, max_result=max_result, tool_names={"t1": name} if name else {})
        self.assertEqual(len(ev), 1)
        return ev[0].data

    def test_string_and_list_content(self):
        d = self.result("x" * 500, is_error=False, max_result=100)
        self.assertTrue(d["truncated"])
        self.assertEqual(d["full_chars"], 500)
        self.assertIn("中略", d["text"])
        d = self.result([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}, {"type": "image"}], is_error=False)
        self.assertEqual(d["text"], "a\nb")
        self.assertEqual(d["attachments"], ["image"])
        self.assertFalse(d["rejected"])
        self.assertFalse(d["truncated"])

    def test_full_text_kept(self):
        self.assertEqual(self.result("e" * 5000, is_error=True)["text"], "e" * 5000)
        self.assertEqual(self.result("r" * 5000, is_error=False, name="Agent")["text"], "r" * 5000)
        d = self.result("q" * 5000, is_error=False, name="AskUserQuestion")
        self.assertEqual(d["text"], "q" * 5000)
        self.assertTrue(d["user_answer"])
        self.assertFalse(self.result(REJECT, is_error=True, name="AskUserQuestion")["user_answer"])

    def test_system_reminder_removed_from_result(self):
        d = self.result("中身\n<system-reminder>注記</system-reminder><task-notification>残る</task-notification>",
                        is_error=False)
        self.assertNotIn("注記", d["text"])
        self.assertIn("<task-notification>残る</task-notification>", d["text"])

    def test_rejected_by_body_or_tool_use_result(self):
        self.assertTrue(self.result(REJECT)["rejected"])
        self.assertTrue(self.result("Error", tool_use_result="User rejected tool use")["rejected"])

    def test_feedback_kept_in_text(self):
        reason = "い" * 500
        d = self.result(REJECT + " To tell you how to proceed, the user said:\n" + reason, max_result=100)
        self.assertTrue(d["rejected"])
        self.assertTrue(d["text"].endswith(reason))
        self.assertFalse(d["truncated"])

    def test_not_rejected(self):
        hook = "PreToolUse:Bash hook error: blocked"
        self.assertFalse(self.result(hook, tool_use_result=hook)["rejected"])
        auto = "Permission for this action was denied by the Claude Code auto mode classifier."
        self.assertFalse(self.result(auto, tool_use_result=auto)["rejected"])
        self.assertFalse(self.result("# memo\n" + REJECT, is_error=False)["rejected"])

    def test_interrupted(self):
        self.assertTrue(self.result("[Request interrupted by user for tool use]")["interrupted"])


BODY = "# migiude: 本文\n\n1 行目。  \n2 行目。\n"


class SkillTextTest(unittest.TestCase):
    def test_skill_text_event(self):
        text = "Base directory for this skill: /x/skills/migiude\n\n" + BODY
        rec = user([{"type": "text", "text": text}], isMeta=True, sourceToolUseID="tu_1")
        ev = events(rec)
        self.assertEqual([e.kind for e in ev], ["skill_text"])
        self.assertEqual(ev[0].data["skill_dir"], "/x/skills/migiude")
        self.assertEqual(ev[0].data["source_tool_use_id"], "tu_1")
        self.assertEqual(ev[0].data["body_sha256"], cf.sha256_text(cf.skill_body(BODY)))
        self.assertNotIn("text", ev[0].data)

    def test_skill_body_normalization(self):
        session = "Base directory for this skill: /x/migiude\n\n" + BODY
        with_args = session + "\n\n\nARGUMENTS: 一行目\n二行目"
        tag_file = "---\nname: migiude\ndescription: d\n---\n\n" + BODY
        expected = "# migiude: 本文\n\n1 行目。\n2 行目。"
        self.assertEqual(cf.skill_body(session), expected)
        self.assertEqual(cf.skill_body(with_args), expected)
        self.assertEqual(cf.skill_body(tag_file), expected)


class LineTypeTest(unittest.TestCase):
    def test_non_event_types(self):
        blob = {"type": "api-request-blob", "sessionId": "s", "message": {"content": [
            {"type": "text", "text": "x"}, {"type": "tool_use", "id": "t", "name": "Skill", "input": {"skill": "migiude"}}]}}
        self.assertEqual(events(blob), [])
        self.assertEqual(events({"type": "attachment", "attachment": {"type": "hook_additional_context",
                                                                       "content": "migiude"}}), [])
        self.assertFalse(cf.is_event_line({"type": "attachment", "attachment": {"type": "deferred_tools_delta"}}))
        title = {"type": "custom-title", "customTitle": "名前"}
        self.assertEqual(events(title), [])
        self.assertEqual(cf.custom_title(title), "名前")
        self.assertIsNone(cf.custom_title(user("x")))

    def test_system_command_and_compact(self):
        rec = {"type": "system", "content": "<command-name>/migiude</command-name><command-args>a</command-args>"}
        ev = events(rec)
        self.assertEqual(ev[0].kind, "command")
        self.assertEqual(ev[0].data, {"name": "migiude", "args": "a"})
        self.assertEqual(kinds({"type": "system", "subtype": "compact_boundary", "content": "x"}), ["compact"])
        self.assertEqual(kinds({"type": "system", "subtype": "other", "content": "x"}), [])


class SpecialLinesTest(unittest.TestCase):
    def test_queued_command(self):
        human = {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                                                      "prompt": "止めて"}}
        ev = events(human)
        self.assertEqual([e.kind for e in ev], ["user_prompt"])
        self.assertTrue(ev[0].data["queued"])
        blocks = {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                                                       "prompt": [{"type": "text", "text": "ブロック"}]}}
        self.assertEqual(events(blocks)[0].data["text"], "ブロック")
        note = {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "task-notification"},
                "prompt": "<task-notification><tool-use-id>t1</tool-use-id><task-id>a1</task-id></task-notification>"}}
        ev = events(note)
        self.assertEqual([e.kind for e in ev], ["task_notification"])
        self.assertEqual((ev[0].data["tool_use_id"], ev[0].data["task_id"]), ("t1", "a1"))

    def test_peer_report(self):
        rec = user([{"type": "text", "text": "報告" * 3000 + "<system-reminder>x</system-reminder>"}],
                   isMeta=True, origin={"kind": "peer", "from": "a1"})
        ev = events(rec)
        self.assertEqual([e.kind for e in ev], ["subagent_report"])
        self.assertEqual(ev[0].data, {"from": "a1", "text": "報告" * 3000})

    def test_shell(self):
        ev = events(user("<bash-input>ls</bash-input><bash-stdout>%s</bash-stdout><bash-stderr>err</bash-stderr>"
                         % ("o" * 3000)))
        self.assertEqual([e.kind for e in ev], ["shell_input", "shell_output"])
        self.assertEqual(ev[0].data["command"], "ls")
        self.assertTrue(ev[1].data["truncated"])
        self.assertTrue(ev[1].data["text"].rstrip().endswith("err"))


class HeadTailTest(unittest.TestCase):
    def test_head_tail(self):
        self.assertEqual(cf.head_tail("abc", 10), ("abc", False, 3))
        text = "\n".join("行%03d" % i for i in range(1000))
        out, truncated, full = cf.head_tail(text, 2000)
        self.assertTrue(truncated)
        self.assertEqual(full, len(text))
        head, middle, tail = out.split("\n…（中略 ")[0], out, out.split("文字）…\n")[1]
        self.assertTrue(head.endswith("行%03d" % int(head[-3:])))
        self.assertLessEqual(len(head), 1200)
        self.assertLessEqual(len(tail), 600)
        self.assertTrue(text.startswith(head))
        self.assertTrue(text.endswith(tail))
        self.assertTrue(tail.startswith("行"))
        omitted = int(middle.split("中略 ")[1].split(" 文字")[0])
        self.assertEqual(omitted, len(text) - len(head) - len(tail))


class AssistantTest(unittest.TestCase):
    def test_text_and_thinking(self):
        ev = events(assistant([{"type": "thinking", "thinking": "考え"}, {"type": "text", "text": "答え"},
                               {"type": "text", "text": "  "}]))
        self.assertEqual([e.kind for e in ev], ["assistant_message", "assistant_text"])
        self.assertEqual(ev[1].data, {"message_id": "m1", "text": "答え"})


class TimestampTest(unittest.TestCase):
    def test_formats(self):
        a = cf.parse_timestamp("2026-12-08T13:28:07.064Z")
        self.assertEqual(a.tzinfo.utcoffset(a).total_seconds(), 0)
        self.assertEqual(a.microsecond, 64000)
        self.assertEqual(cf.parse_timestamp("2026-12-08T13:28:07Z").second, 7)
        b = cf.parse_timestamp("2026-12-08T22:28:07.1234567+09:00")
        self.assertEqual(b.astimezone(timezone.utc).hour, 13)
        self.assertEqual(b.microsecond, 123456)
        self.assertIsNotNone(cf.parse_timestamp("2026-12-08T13:28:07").tzinfo)
        self.assertIsNone(cf.parse_timestamp("not-a-time"))
        self.assertIsNone(cf.parse_timestamp(None))


class MiscTest(unittest.TestCase):
    def test_dedupe_key(self):
        self.assertEqual(cf.dedupe_key({"uuid": "x"}), "x")
        self.assertIsNone(cf.dedupe_key({}))

    def test_scan_line(self):
        line = b'{"cwd":"/w/\\u3042 x","sessionId":"abc","timestamp":"2026-11-01T00:00:00Z","message":{broken'
        self.assertEqual(cf.scan_line(line), ("abc", "2026-11-01T00:00:00Z", "/w/あ x"))
        self.assertEqual(cf.scan_line(b"{}"), (None, None, None))

    def test_message_id(self):
        ev = events(assistant([{"type": "text", "text": "x"}], msg_id="m9"))
        self.assertEqual(ev[0].data["message_id"], "m9")


class ToolUseFieldsTest(unittest.TestCase):
    def test_bash(self):
        command = "echo " + "a" * 30000
        f = cf.tool_use_fields("Bash", {"command": command, "description": "説明"})
        self.assertEqual(len(f["command_head"]), cf.BASH_COMMAND_HEAD)
        self.assertEqual(f["command_key"], cf.sha256_text(command)[:12])
        self.assertEqual(f["input_view"], [("command", command, True), ("description", "説明", False)])
        g = cf.tool_use_fields("Bash", {"command": "echo   " + "a" * 30000 + "\n"})
        self.assertEqual(f["command_key"], g["command_key"])

    def test_edits(self):
        f = cf.tool_use_fields("MultiEdit", {"file_path": "/p", "edits": [
            {"old_string": "a" * 1000, "new_string": "b"}, {"old_string": "c", "new_string": "d"}]})
        self.assertEqual(len(f["edits"]), 2)
        self.assertEqual(f["edits"][0]["old_sha"], cf.sha256_text("a" * 1000))
        self.assertIn(("edits[0].old_string", "a" * 1000, True), f["input_view"])
        w = cf.tool_use_fields("Write", {"file_path": "/p", "content": "z" * 1000})
        self.assertIsNone(w["edits"][0]["old_sha"])
        self.assertIn(("content", "z" * 1000, True), w["input_view"])
        n = cf.tool_use_fields("NotebookEdit", {"notebook_path": "/n.ipynb", "new_source": "x"})
        self.assertEqual(n["file_path"], "/n.ipynb")
        self.assertIsNone(cf.tool_use_fields("Bash", "not a dict"))

    def test_inputs_are_not_truncated(self):
        big = "秘" * 5000
        for name, inp, label in (("Write", {"file_path": "/p", "content": big}, "content"),
                                 ("Edit", {"file_path": "/p", "old_string": big, "new_string": big}, "new_string"),
                                 ("Agent", {"prompt": big, "description": "d"}, "prompt")):
            f = cf.tool_use_fields(name, inp)
            self.assertIn((label, big, True), f["input_view"])
        other = cf.tool_use_fields("Grep", {"pattern": big})
        self.assertIn(big, other["input_view"][0][1])

    def test_skill_and_send_message(self):
        f = cf.tool_use_fields("Skill", {"skill": "migiude", "args": "x" * 5000})
        self.assertEqual(f["skill_name"], "migiude")
        self.assertEqual(f["skill_args"], "x" * 5000)
        self.assertEqual(cf.tool_use_fields("SendMessage", {"to": "a1", "message": "m"})["send_to"], "a1")


if __name__ == "__main__":
    unittest.main()
