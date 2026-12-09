from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preprocess  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fx(name):
    return os.path.join(FIXTURES, name)


def line(**record):
    return json.dumps(record, ensure_ascii=False) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.count = 0

    def run_pp(self, *argv, expect=0):
        self.count += 1
        out = os.path.join(self.tmp, "out%d" % self.count)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = preprocess.run(list(argv) + ["--out-dir", out])
        self.assertEqual(code, expect, stderr.getvalue())
        self.last_stderr = stderr.getvalue()
        if code not in (0, 3):
            return None, {}
        with open(os.path.join(out, "index.json"), encoding="utf-8") as f:
            index = json.load(f)
        sessions = {}
        for s in index["sessions"]:
            with open(os.path.join(out, s["detail"]), encoding="utf-8") as f:
                sessions[s["session_id"]] = json.load(f)
        return index, sessions

    def one(self, fixture, *argv):
        index, sessions = self.run_pp("--path", fx(fixture), *argv)
        return index, sessions

    def write(self, rel, text):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path


class MigiudeDetectionTest(Base):
    def test_loaded(self):
        cases = {
            "migiude_skill_tool.jsonl": ("s-skill", {"skill_tool", "skill_text"}),
            "migiude_slash.jsonl": ("s-slash", {"slash_command"}),
            "migiude_plugin.jsonl": ("s-plugin", {"skill_tool"}),
            "migiude_with_args.jsonl": ("s-args", {"skill_tool", "skill_text"}),
        }
        for fixture, (sid, vias) in cases.items():
            with self.subTest(fixture=fixture):
                index, sessions = self.one(fixture)
                m = sessions[sid]["migiude"]
                self.assertTrue(m["loaded"])
                self.assertEqual({x["via"] for x in m["loads"]}, vias)
                self.assertTrue(index["sessions"][0]["migiude_loaded"])

    def test_args_kept(self):
        _, sessions = self.one("migiude_with_args.jsonl")
        loads = sessions["s-args"]["migiude"]["loads"]
        self.assertEqual(loads[0]["args"], "通知の設定を足す\n期限は来週")
        _, plain = self.one("migiude_skill_tool.jsonl")
        self.assertEqual(sessions["s-args"]["migiude"]["text_sha256"], plain["s-skill"]["migiude"]["text_sha256"])

    def test_not_loaded(self):
        _, sessions = self.one("basic.jsonl")
        self.assertFalse(sessions["s-basic"]["migiude"]["loaded"])
        self.assertIsNone(sessions["s-basic"]["migiude"]["version"])
        _, sessions = self.one("noise_types.jsonl", "--session", "s-noise")
        s = sessions["s-noise"]
        self.assertFalse(s["migiude"]["loaded"])
        self.assertEqual(s["stats"]["user_turns"], 1)
        self.assertEqual(s["stats"]["tool_calls"], 0)
        self.assertEqual(s["title"], "migiude の設計の相談")
        self.assertEqual(s["parse"]["unknown_types"],
                         {"attachment": 1, "api-request-blob": 1, "queue-operation": 1, "custom-title": 1})

    def test_only_migiude(self):
        index, sessions = self.run_pp("--path", fx("basic.jsonl"), "--path", fx("migiude_skill_tool.jsonl"),
                                      "--only-migiude")
        self.assertEqual(set(sessions), {"s-skill"})
        self.assertEqual(index["totals"]["sessions"], 2)
        self.assertEqual(index["totals"]["migiude_sessions"], 1)


class InterruptRejectTest(Base):
    def test_signals(self):
        _, sessions = self.one("interrupt_reject.jsonl", "--max-text", "100")
        s = sessions["s-ir"]
        self.assertEqual(len(s["interrupts"]), 2)
        first, second = s["interrupts"]
        self.assertEqual(first["variant"], "tool_use")
        self.assertEqual(first["pending_tool"]["name"], "Bash")
        self.assertEqual(first["pending_tool"]["input_excerpt"], "npm run build")
        self.assertEqual(first["next_user"], {"turn": 2, "text": "先に lint して"})
        self.assertEqual(second["variant"], "request")
        self.assertIsNone(second["pending_tool"])
        self.assertEqual(second["next_user"]["turn"], 3)

        self.assertEqual(len(s["rejections"]), 2)
        r1, r2 = s["rejections"]
        self.assertEqual(r1["tool"], {"name": "Bash", "input_excerpt": "rm -rf dist build"})
        self.assertIsNone(r1["user_feedback"])
        self.assertEqual(r1["next_user"], {"turn": 4, "text": "build は消さないで"})
        self.assertEqual(r2["tool"]["name"], "Write")
        self.assertTrue(r2["user_feedback"].startswith("メモのファイルは作らず"))
        self.assertEqual(len(r2["user_feedback"]), 100)
        self.assertTrue(r2["user_feedback_truncated"])
        self.assertNotIn("メモのファイル", r2["message_excerpt"])
        self.assertIsNone(r2["next_user"])
        self.assertEqual(len(s["turns"]), 4)
        self.assertEqual(s["stats"]["tool_errors"], 0)
        self.assertEqual(s["repeated_failures"], [])

    def test_hook_and_auto_mode_are_errors(self):
        _, sessions = self.one("denied_by_hook.jsonl")
        s = sessions["s-hook"]
        self.assertEqual(s["rejections"], [])
        self.assertEqual(s["stats"]["tool_errors"], 2)
        self.assertEqual(s["stats"]["tool_error_rate"], round(2 / 3, 3))


class RepeatedFailureTest(Base):
    def test_groups(self):
        _, sessions = self.one("repeated_failure.jsonl")
        groups = sessions["s-rf"]["repeated_failures"]
        self.assertEqual(len(groups), 2)
        bash = [g for g in groups if g["tool"] == "Bash"][0]
        self.assertEqual(bash["count"], 3)
        self.assertEqual(bash["target"], "npm test")
        self.assertEqual(bash["turns"], [1, 1, 2])
        self.assertEqual(len(bash["error_excerpts"]), 3)
        edit = [g for g in groups if g["tool"] == "Edit"][0]
        self.assertEqual(edit["count"], 2)
        self.assertEqual(edit["target"], "/work/app/a.py")


class RollbackTest(Base):
    def test_kinds(self):
        _, sessions = self.one("rollback.jsonl")
        kinds = [r["kind"] for r in sessions["s-rb"]["rollbacks"]]
        counts = {k: kinds.count(k) for k in set(kinds)}
        self.assertEqual(counts, {
            "git_revert": 1, "git_reset_hard": 1, "git_restore": 1, "git_checkout_discard": 2,
            "branch_recreate": 4, "reverse_edit": 2, "rewind": 1,
        })
        restore = [r for r in sessions["s-rb"]["rollbacks"] if r["kind"] == "git_restore"]
        self.assertEqual(restore[0]["detail"], "git restore a.py")


class ConfigEditTest(Base):
    def test_categories(self):
        _, sessions = self.one("config_edit.jsonl")
        edits = sessions["s-ce"]["config_edits"]
        self.assertEqual([e["category"] for e in edits],
                         ["claude_md", "claude_md", "agents_md", "memory", "rules", "claude_md"])
        self.assertEqual(edits[0]["preceding_user"]["turn"], 1)
        self.assertIn("ブランチを切る", edits[0]["new_excerpt"])
        self.assertIsNone(edits[1]["old_excerpt"])
        self.assertEqual(edits[4]["tool"], "MultiEdit")
        self.assertEqual(edits[4]["old_excerpt"], "x1\nx2")
        self.assertFalse(edits[0]["is_error"])
        self.assertTrue(edits[5]["is_error"])
        self.assertEqual(edits[5]["preceding_user"], {"turn": 2, "text": "もう一行足して"})
        self.assertNotIn("/work/app/docs/memory/x.md", [e["path"] for e in edits])


class StatsTest(Base):
    def test_basic(self):
        _, sessions = self.one("basic.jsonl")
        st = sessions["s-basic"]["stats"]
        self.assertEqual(st["user_turns"], 3)
        self.assertEqual(st["turns_to_first_edit"], 1)
        self.assertEqual(st["duration_seconds"], 1800)
        self.assertEqual(st["tool_calls"], 2)
        self.assertEqual(st["tool_error_rate"], 0.0)
        self.assertEqual(st["assistant_messages"], 3)

    def test_image_and_no_edit(self):
        _, sessions = self.one("user_image.jsonl")
        s = sessions["s-image"]
        self.assertEqual(s["stats"]["user_turns"], 2)
        self.assertEqual(s["turns"][0]["attachments"], ["image"])
        self.assertIsNone(s["stats"]["turns_to_first_edit"])
        self.assertIsNone(s["stats"]["tool_error_rate"])

    def test_split_messages(self):
        _, sessions = self.one("assistant_split.jsonl")
        self.assertEqual(sessions["s-split"]["stats"]["assistant_messages"], 2)
        self.assertEqual(sessions["s-split"]["stats"]["tool_calls"], 2)

    def test_compact_and_meta(self):
        _, sessions = self.one("compact_meta.jsonl")
        self.assertEqual(sessions["s-compact"]["stats"]["user_turns"], 1)


class RobustnessTest(Base):
    def test_broken(self):
        index, sessions = self.one("broken.jsonl")
        s = sessions["s-broken"]
        self.assertEqual(s["parse"]["bad_json_count"], 1)
        self.assertEqual(s["parse"]["bad_json_lines"], [2])
        self.assertEqual(s["parse"]["unknown_types"], {"mystery-type": 1})
        self.assertEqual([t["text"] for t in s["turns"]], ["始める", "続ける", "終わり"])
        self.assertIsNone(s["turns"][1]["timestamp"])
        self.assertEqual(s["stats"]["duration_seconds"], 600)
        self.assertEqual(index["totals"]["bad_json_lines"], 1)

    def test_oversized_and_invalid_utf8(self):
        head = '{"type":"user","uuid":"%s","sessionId":"s-big","timestamp":"2026-11-20T09:00:0%d.000Z","message":{"role":"user","content":"%s"}}\n'
        path = os.path.join(self.tmp, "big.jsonl")
        with open(path, "wb") as f:
            f.write((head % ("u1", 0, "前")).encode("utf-8"))
            f.write((head % ("u2", 1, "a" * 5000)).encode("utf-8"))
            f.write((head % ("u3", 2, "あ" * 1500)).encode("utf-8"))
            f.write((head % ("u4", 3, "後")).encode("utf-8"))
            f.write(b'{"type":"user","uuid":"u5","sessionId":"s-big","timestamp":"2026-11-20T09:00:04.000Z",'
                    b'"message":{"role":"user","content":"bad \xff\xfe byte"}}\n')
        _, sessions = self.run_pp("--path", path, "--max-line-bytes", "4000")
        s = sessions["s-big"]
        self.assertEqual(s["parse"]["oversized_count"], 2)
        self.assertEqual(s["parse"]["oversized_lines"], [2, 3])
        texts = [t["text"] for t in s["turns"]]
        self.assertEqual(texts[:2], ["前", "後"])
        self.assertIn("�", texts[2])

    def test_sidechain_skipped(self):
        _, sessions = self.one("sidechain.jsonl")
        s = sessions["s-side"]
        self.assertEqual(s["stats"]["user_turns"], 1)
        self.assertEqual(s["stats"]["tool_calls"], 0)


class EmptyAndReminderTest(Base):
    def test_reminder_only_lines(self):
        _, sessions = self.one("system_reminder.jsonl")
        s = sessions["s-reminder"]
        self.assertEqual([t["text"] for t in s["turns"]], ["設定画面を直して"])

    def test_empty_session(self):
        index, sessions = self.one("local_session.jsonl")
        self.assertEqual(set(sessions), {"s-real"})
        self.assertEqual(index["totals"]["empty_sessions"], 1)
        self.assertEqual(index["totals"]["sessions"], 1)
        index, _ = self.one("local_session.jsonl", "--session", "local_0001")
        self.assertIn("session has no conversation: local_0001", index["warnings"])


class SessionGroupingTest(Base):
    def test_multi_session_file(self):
        _, sessions = self.one("multi_session.jsonl")
        self.assertEqual(set(sessions), {"s-multi-1", "s-multi-2"})
        self.assertEqual(len(sessions["s-multi-1"]["turns"]), 2)

    def test_resumed_files(self):
        _, sessions = self.run_pp("--path", fx("resumed_a.jsonl"), "--path", fx("resumed_b.jsonl"))
        s = sessions["s-resumed"]
        self.assertEqual(len(s["files"]), 2)
        self.assertEqual([t["text"] for t in s["turns"]], ["最初の発言", "二つ目の発言", "再開した後の発言"])
        self.assertEqual(s["parse"]["duplicate_lines"], 2)

    def test_mtime_skip_is_completed(self):
        proj = os.path.join(self.tmp, "root", "proj")
        os.makedirs(proj)
        a = shutil.copy(fx("resumed_a.jsonl"), proj)
        b = shutil.copy(fx("resumed_b.jsonl"), proj)
        old = datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp()
        new = datetime(2026, 11, 26, tzinfo=timezone.utc).timestamp()
        other = shutil.copy(fx("multi_session.jsonl"), proj)
        mention = os.path.join(proj, "mention.jsonl")
        with open(mention, "w", encoding="utf-8") as f:
            f.write(line(type="user", uuid="o1", sessionId="s-other", timestamp="2026-11-19T08:00:00Z",
                         message={"role": "user", "content": "s-resumed の続きについて"}))
        for p in (a, other, mention):
            os.utime(p, (old, old))
        os.utime(b, (new, new))
        _, sessions = self.run_pp("--root", os.path.join(self.tmp, "root"), "--since", "2026-11-24T00:00:00Z")
        self.assertEqual(set(sessions), {"s-resumed"})
        s = sessions["s-resumed"]
        self.assertEqual(sorted(s["files"]), ["proj/resumed_a.jsonl", "proj/resumed_b.jsonl"])
        self.assertEqual(s["parse"]["duplicate_lines"], 2)
        self.assertEqual(s["started_at"], "2026-11-19T09:00:00+00:00")


class RangeTest(Base):
    def test_session_and_path(self):
        _, sessions = self.run_pp("--path", FIXTURES, "--session", "s-basic")
        self.assertEqual(set(sessions), {"s-basic"})
        _, sessions = self.run_pp("--path", fx("multi_session.jsonl"))
        self.assertEqual(set(sessions), {"s-multi-1", "s-multi-2"})
        index, sessions = self.run_pp("--path", FIXTURES)
        self.assertIn("s-skill", sessions)
        self.assertIn("s-resumed", sessions)

    def test_project(self):
        _, sessions = self.run_pp("--path", FIXTURES, "--project", "/work/one")
        self.assertEqual(set(sessions), {"s-multi-1"})
        _, sessions = self.run_pp("--path", FIXTURES, "--project", "/work/on")
        self.assertEqual(set(sessions), set())
        _, sessions = self.run_pp("--path", FIXTURES, "--project", "two")
        self.assertEqual(set(sessions), {"s-multi-2"})

    def test_project_tilde(self):
        home = os.path.join(self.tmp, "home")
        path = self.write("tilde/t.jsonl", line(type="user", uuid="t1", sessionId="s-tilde",
                                                timestamp="2026-11-21T00:00:00Z", cwd=home + "/proj/sub",
                                                message={"role": "user", "content": "x"}))
        old = os.environ.get("HOME")
        os.environ["HOME"] = home
        try:
            _, sessions = self.run_pp("--path", path, "--project", "~/proj")
        finally:
            if old is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old
        self.assertEqual(set(sessions), {"s-tilde"})

    def test_time_overlap(self):
        p = fx("multi_session.jsonl")
        _, sessions = self.run_pp("--path", p, "--since", "2026-11-18T09:03:00Z")
        self.assertEqual(set(sessions), {"s-multi-1", "s-multi-2"})
        _, sessions = self.run_pp("--path", p, "--until", "2026-11-18T09:03:00Z")
        self.assertEqual(set(sessions), {"s-multi-1"})
        _, sessions = self.run_pp("--path", p, "--since", "2026-11-18T09:30:00+00:00", "--until", "2026-11-18T11:00:00Z")
        self.assertEqual(set(sessions), {"s-multi-2"})

    def test_local_dates(self):
        path = self.write("local/l.jsonl", line(type="user", uuid="l1", sessionId="s-local",
                                                timestamp="2026-11-02T12:00:00", message={"role": "user", "content": "x"}))
        _, sessions = self.run_pp("--path", path, "--until", "2026-11-02")
        self.assertEqual(set(sessions), {"s-local"})
        _, sessions = self.run_pp("--path", path, "--until", "2026-11-01")
        self.assertEqual(set(sessions), set())
        _, sessions = self.run_pp("--path", path, "--since", "2026-11-02T13:00:00")
        self.assertEqual(set(sessions), set())
        _, sessions = self.run_pp("--path", path, "--since", "2026-11-02T11:00:00")
        self.assertEqual(set(sessions), {"s-local"})


class ExitCodeTest(Base):
    def test_errors(self):
        self.run_pp(expect=2)
        out = os.path.join(self.tmp, "nonempty")
        os.makedirs(out)
        self.write("nonempty/x", "x")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(preprocess.run(["--path", fx("basic.jsonl"), "--out-dir", out]), 2)
            self.assertEqual(preprocess.run(["--since", "2026-01-01", "--root", os.path.join(self.tmp, "none"),
                                             "--out-dir", os.path.join(self.tmp, "o")]), 2)

    def test_out_dir_cannot_be_created(self):
        parent = self.write("afile", "x")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = preprocess.run(["--path", fx("basic.jsonl"), "--out-dir", os.path.join(parent, "out")])
        self.assertEqual(code, 2)
        self.assertIn("error: cannot write out-dir", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_non_positive_value(self):
        self.run_pp("--path", fx("basic.jsonl"), "--max-line-bytes", "0", expect=2)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read any file")
    def test_no_file_opened(self):
        locked = shutil.copy(fx("basic.jsonl"), os.path.join(self.tmp, "locked.jsonl"))
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o644)
        index, _ = self.run_pp("--path", locked, expect=3)
        self.assertEqual(index["totals"]["unreadable_files"], 1)
        self.assertTrue(any(w.startswith("cannot open") for w in index["warnings"]))
        index, sessions = self.run_pp("--path", locked, "--path", fx("basic.jsonl"))
        self.assertEqual(index["totals"]["unreadable_files"], 1)
        self.assertEqual(set(sessions), {"s-basic"})

    def test_no_candidates(self):
        index, _ = self.run_pp("--path", os.path.join(self.tmp, "missing.jsonl"), expect=3)
        self.assertIn("path not found", index["warnings"][0])

    def test_all_skipped_by_mtime(self):
        old = shutil.copy(fx("basic.jsonl"), os.path.join(self.tmp, "old.jsonl"))
        t = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        os.utime(old, (t, t))
        index, sessions = self.run_pp("--path", old, "--since", "2026-11-01")
        self.assertEqual(sessions, {})
        self.assertEqual(index["totals"]["unreadable_files"], 0)

    def test_missing_session(self):
        index, sessions = self.run_pp("--path", fx("basic.jsonl"), "--session", "no-such")
        self.assertEqual(sessions, {})
        self.assertIn("session not found: no-such", index["warnings"])


class RootLayoutTest(Base):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        proj = os.path.join(self.root, "proj")
        os.makedirs(os.path.join(proj, "memory"))
        shutil.copy(fx("basic.jsonl"), os.path.join(proj, "s-basic.jsonl"))
        shutil.copy(fx("multi_session.jsonl"), os.path.join(proj, "memory", "stray.jsonl"))
        with open(os.path.join(proj, "memory", "MEMORY.md"), "w", encoding="utf-8") as f:
            f.write("- memo\n")
        self.write("root/proj/s-basic/subagents/agent-1.jsonl",
                   line(type="user", uuid="sa1", sessionId="s-basic", isSidechain=True,
                        timestamp="2026-11-02T10:01:00Z", message={"role": "user", "content": "ブリーフ"}))

    def test_default(self):
        _, sessions = self.run_pp("--root", self.root, "--since", "2026-01-01")
        self.assertEqual(set(sessions), {"s-basic"})
        self.assertEqual(sessions["s-basic"]["stats"]["subagent_files"], 1)
        self.assertEqual(sessions["s-basic"]["files"], ["proj/s-basic.jsonl"])

    def test_include_subagents(self):
        _, sessions = self.run_pp("--root", self.root, "--since", "2026-01-01", "--include-subagents")
        self.assertEqual(set(sessions), {"s-basic", "agent-1"})
        self.assertEqual(sessions["agent-1"]["stats"]["user_turns"], 1)
        self.assertEqual(sessions["s-basic"]["stats"]["user_turns"], 3)


class OutputTest(Base):
    def test_keys(self):
        index, sessions = self.one("interrupt_reject.jsonl", "--max-text", "5")
        for key in ("schema_version", "generated_at", "args", "warnings", "totals", "sessions"):
            self.assertIn(key, index)
        entry = index["sessions"][0]
        for key in ("session_id", "detail", "detail_bytes", "project_cwd", "started_at", "ended_at",
                    "migiude_loaded", "migiude_version", "signal_counts", "stats"):
            self.assertIn(key, entry)
        self.assertEqual(entry["signal_counts"]["rejections"], 2)
        s = sessions["s-ir"]
        for key in ("schema_version", "session_id", "title", "files", "project_cwd", "cwds", "git_branches",
                    "claude_code_versions", "started_at", "ended_at", "migiude", "turns", "interrupts",
                    "rejections", "repeated_failures", "rollbacks", "config_edits", "stats", "parse"):
            self.assertIn(key, s)
        self.assertEqual(s["turns"][0]["text"], "ビルドして")
        self.assertFalse(s["turns"][0]["truncated"])
        self.assertEqual(s["turns"][2]["text"], "やっぱり ")
        self.assertTrue(s["turns"][2]["truncated"])


FRONTMATTER = "---\nname: migiude\ndescription: test\n---\n\n"
BODY_A = "# migiude\n\nA の本文。\n"
BODY_B = "# migiude\n\nB の本文。\n"


@unittest.skipUnless(shutil.which("git"), "git is not available")
class VersionTest(Base):
    def git(self, *argv, date=None):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        if date:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"] + list(argv),
                       check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def commit_tag(self, skill, ref, tag, date):
        self.write("repo/skills/migiude/SKILL.md", FRONTMATTER + skill)
        self.write("repo/skills/migiude/references/a.md", ref)
        self.git("add", "-A")
        self.git("commit", "-m", tag, date=date)
        self.git("tag", tag, date=date)

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        self.git("init", "-q")
        self.commit_tag(BODY_A, "1", "v0.1.0", "2026-10-01T00:00:00+00:00")
        self.commit_tag(BODY_A, "2", "v0.1.1", "2026-10-10T00:00:00+00:00")
        self.commit_tag(BODY_B, "3", "v0.1.2", "2026-10-20T00:00:00+00:00")

    def session(self, sid, ts, body=None, args=None):
        text = line(type="assistant", uuid=sid + "-1", sessionId=sid, timestamp=ts,
                    message={"id": sid, "role": "assistant", "content": [
                        {"type": "tool_use", "id": "tu-" + sid, "name": "Skill", "input": {"skill": "migiude"}}]})
        if body is not None:
            content = "Base directory for this skill: /x/migiude\n\n" + body
            if args:
                content += "\n\n\nARGUMENTS: " + args
            text += line(type="user", uuid=sid + "-2", sessionId=sid, timestamp=ts, isMeta=True,
                         sourceToolUseID="tu-" + sid, message={"role": "user", "content": [{"type": "text", "text": content}]})
        self.write("sessions/%s.jsonl" % sid, text)

    def test_versions(self):
        self.session("v1", "2026-10-15T00:00:00Z", BODY_A)
        self.session("v2", "2026-10-25T00:00:00Z", BODY_B)
        self.session("v3", "2026-10-25T00:00:00Z", BODY_B, args="引数\n二行目")
        self.session("v4", "2026-10-15T00:00:00Z")
        self.session("v5", "2026-09-01T00:00:00Z", BODY_A)
        self.session("v6", "2026-10-15T00:00:00Z", BODY_B)
        index, sessions = self.run_pp("--path", os.path.join(self.tmp, "sessions"), "--repo", self.repo)

        def v(sid):
            return sessions[sid]["migiude"]["version"]

        self.assertEqual((v("v1")["tag"], v("v1")["method"], v("v1")["approximate"]), ("v0.1.1", "content_time", True))
        self.assertEqual(v("v1")["candidates"], ["v0.1.0", "v0.1.1"])
        self.assertEqual((v("v2")["tag"], v("v2")["method"], v("v2")["approximate"]), ("v0.1.2", "content", False))
        self.assertEqual((v("v3")["tag"], v("v3")["method"]), ("v0.1.2", "content"))
        self.assertEqual((v("v4")["tag"], v("v4")["method"], v("v4")["approximate"]), ("v0.1.1", "time", True))
        self.assertEqual((v("v5")["tag"], v("v5")["method"]), (None, "unknown"))
        self.assertEqual((v("v6")["tag"], v("v6")["method"]), ("v0.1.1", "time"))
        entry = [s for s in index["sessions"] if s["session_id"] == "v1"][0]
        self.assertEqual(entry["migiude_version"]["approximate"], True)

    def test_without_repo(self):
        self.session("v1", "2026-10-15T00:00:00Z", BODY_A)
        _, sessions = self.run_pp("--path", os.path.join(self.tmp, "sessions"))
        self.assertEqual(sessions["v1"]["migiude"]["version"]["method"], "unknown")


if __name__ == "__main__":
    unittest.main()
