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


def events(record, max_text=2000, max_excerpt=300):
    return cf.record_to_events(record, 0, 1, max_text, max_excerpt)


def kinds(record):
    return [e.kind for e in events(record)]


class UserPromptTest(unittest.TestCase):
    def test_string_and_text_blocks(self):
        ev = events(user("こんにちは"))
        self.assertEqual([e.kind for e in ev], ["user_prompt"])
        self.assertEqual(ev[0].data["text"], "こんにちは")
        ev = events(user([{"type": "text", "text": "ブロック"}]))
        self.assertEqual(ev[0].data["text"], "ブロック")
        self.assertEqual(ev[0].data["attachments"], [])

    def test_image_with_text(self):
        ev = events(user([{"type": "image", "source": {}}, {"type": "text", "text": "見て"}]))
        self.assertEqual([e.kind for e in ev], ["user_prompt"])
        self.assertEqual(ev[0].data["attachments"], ["image"])

    def test_image_only_is_not_prompt(self):
        self.assertEqual(kinds(user([{"type": "image", "source": {}}])), [])

    def test_truncated(self):
        ev = events(user("あ" * 50), max_text=10)
        self.assertEqual(ev[0].data["text"], "あ" * 10)
        self.assertTrue(ev[0].data["truncated"])

    def test_not_prompts(self):
        self.assertNotIn("user_prompt", kinds(user([{"type": "tool_result", "tool_use_id": "t", "content": "x"}])))
        self.assertEqual(kinds(user("meta", isMeta=True)), [])
        self.assertEqual(kinds(user("summary", isCompactSummary=True)), [])
        self.assertEqual(kinds(user("<local-command-stdout>ok</local-command-stdout>")), [])
        self.assertEqual(kinds(user("<command-name>/clear</command-name>")), ["command"])
        self.assertEqual(kinds(user("<system-reminder>\n注記\n</system-reminder>")), [])
        self.assertEqual(kinds(user([{"type": "text", "text": "<system-reminder>注記</system-reminder>\n"}])), [])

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
    def result(self, content, tool_use_result=None, is_error=True, max_text=2000, max_excerpt=300):
        extra = {}
        if tool_use_result is not None:
            extra["toolUseResult"] = tool_use_result
        rec = user([{"type": "tool_result", "tool_use_id": "t1", "is_error": is_error, "content": content}], **extra)
        ev = events(rec, max_text=max_text, max_excerpt=max_excerpt)
        self.assertEqual(len(ev), 1)
        return ev[0].data

    def test_string_and_list_content(self):
        d = self.result("x" * 500, is_error=False, max_excerpt=20)
        self.assertEqual(d["excerpt"], "x" * 20)
        d = self.result([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], is_error=False)
        self.assertEqual(d["excerpt"], "a\nb")
        self.assertFalse(d["rejected"])

    def test_rejected_by_body_or_tool_use_result(self):
        self.assertTrue(self.result(REJECT)["rejected"])
        self.assertTrue(self.result("Error", tool_use_result="User rejected tool use")["rejected"])

    def test_feedback(self):
        reason = "い" * 500
        d = self.result(REJECT + " To tell you how to proceed, the user said:\n" + reason, max_text=100)
        self.assertTrue(d["rejected"])
        self.assertEqual(d["user_feedback"], "い" * 100)
        self.assertTrue(d["user_feedback_truncated"])
        self.assertNotIn("い", d["excerpt"])

    def test_not_rejected(self):
        hook = "PreToolUse:Bash hook error: blocked"
        self.assertFalse(self.result(hook, tool_use_result=hook)["rejected"])
        auto = "Permission for this action was denied by the Claude Code auto mode classifier."
        self.assertFalse(self.result(auto, tool_use_result=auto)["rejected"])
        self.assertFalse(self.result("# memo\n" + REJECT, is_error=False)["rejected"])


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
        self.assertEqual(events({"type": "attachment", "attachment": {"content": "migiude"}}), [])
        title = {"type": "custom-title", "customTitle": "名前"}
        self.assertEqual(events(title), [])
        self.assertEqual(cf.custom_title(title), "名前")
        self.assertIsNone(cf.custom_title(user("x")))

    def test_system_command(self):
        rec = {"type": "system", "content": "<command-name>/migiude</command-name><command-args>a</command-args>"}
        ev = events(rec)
        self.assertEqual(ev[0].kind, "command")
        self.assertEqual(ev[0].data, {"name": "migiude", "args": "a"})
        self.assertEqual(events({"type": "system", "subtype": "compact_boundary", "content": "x"}), [])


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
        f = cf.tool_use_fields("Bash", {"command": command}, 50)
        self.assertEqual(len(f["command_head"]), cf.BASH_COMMAND_HEAD)
        self.assertEqual(f["command_key"], cf.sha256_text(command)[:12])
        self.assertEqual(len(f["input_excerpt"]), 50)
        g = cf.tool_use_fields("Bash", {"command": "echo   " + "a" * 30000 + "\n"}, 50)
        self.assertEqual(f["command_key"], g["command_key"])

    def test_edits(self):
        f = cf.tool_use_fields("MultiEdit", {"file_path": "/p", "edits": [
            {"old_string": "a" * 1000, "new_string": "b"}, {"old_string": "c", "new_string": "d"}]}, 10)
        self.assertEqual(len(f["edits"]), 2)
        self.assertEqual(f["edits"][0]["old_excerpt"], "a" * 10)
        self.assertEqual(f["edits"][0]["old_sha"], cf.sha256_text("a" * 1000))
        w = cf.tool_use_fields("Write", {"file_path": "/p", "content": "z" * 1000}, 10)
        self.assertIsNone(w["edits"][0]["old_sha"])
        self.assertEqual(w["edits"][0]["new_excerpt"], "z" * 10)
        n = cf.tool_use_fields("NotebookEdit", {"notebook_path": "/n.ipynb", "new_source": "x"}, 10)
        self.assertEqual(n["file_path"], "/n.ipynb")
        self.assertIsNone(cf.tool_use_fields("Bash", "not a dict", 10))

    def test_event_keeps_no_full_text(self):
        rec = assistant([{"type": "tool_use", "id": "t", "name": "Write",
                          "input": {"file_path": "/p", "content": "秘" * 5000}}])
        ev = events(rec, max_excerpt=20)
        self.assertNotIn("秘" * 21, repr(ev))

    def test_skill(self):
        f = cf.tool_use_fields("Skill", {"skill": "migiude", "args": "x"}, 300)
        self.assertEqual(f["skill_name"], "migiude")
        self.assertEqual(f["skill_args"], "x")


if __name__ == "__main__":
    unittest.main()
