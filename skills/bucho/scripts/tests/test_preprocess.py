from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import preprocess  # noqa: E402
import synthetic  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fx(name):
    return os.path.join(FIXTURES, name)


def line(**record):
    return json.dumps(record, ensure_ascii=False) + "\n"


def signals(session, kind):
    return [s for s in session["meta"]["signals"] if s["kind"] == kind]


def mark_line(session, signal_id):
    for x in session["text"].split("\n"):
        if x.startswith("【シグナル %s " % signal_id):
            return x
    return None


def heading_of(session, number):
    for x in session["text"].split("\n"):
        if x.startswith("### E%d " % number):
            return x[len("### E%d " % number):]
    return None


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
            with open(os.path.join(out, s["meta"]), encoding="utf-8") as f:
                meta = json.load(f)
            parts = []
            for p in s["parts"]:
                with open(os.path.join(out, p), encoding="utf-8") as f:
                    parts.append(f.read())
            sessions[s["session_id"]] = {"meta": meta, "parts": parts, "text": "".join(parts)}
        return index, sessions

    def one(self, fixture, *argv):
        return self.run_pp("--path", fx(fixture), *argv)

    def synth(self, name, *argv):
        return self.run_pp("--path", synthetic.build(name, self.tmp), *argv)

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
                m = sessions[sid]["meta"]["migiude"]
                self.assertTrue(m["loaded"])
                self.assertEqual({x["via"] for x in m["loads"]}, vias)
                self.assertTrue(index["sessions"][0]["migiude_loaded"])

    def test_args_kept(self):
        _, sessions = self.one("migiude_with_args.jsonl")
        loads = sessions["s-args"]["meta"]["migiude"]["loads"]
        self.assertEqual(loads[0]["args"], "通知の設定を足す\n期限は来週")
        _, plain = self.one("migiude_skill_tool.jsonl")
        self.assertEqual(sessions["s-args"]["meta"]["migiude"]["text_sha256"],
                         plain["s-skill"]["meta"]["migiude"]["text_sha256"])

    def test_not_loaded(self):
        _, sessions = self.one("basic.jsonl")
        self.assertFalse(sessions["s-basic"]["meta"]["migiude"]["loaded"])
        self.assertIsNone(sessions["s-basic"]["meta"]["migiude"]["version"])
        _, sessions = self.one("noise_types.jsonl", "--session", "s-noise")
        s = sessions["s-noise"]
        self.assertFalse(s["meta"]["migiude"]["loaded"])
        self.assertEqual(s["meta"]["stats"]["user_turns"], 1)
        self.assertEqual(s["meta"]["stats"]["tool_calls"], 0)
        self.assertEqual(s["meta"]["title"], "migiude の設計の相談")
        self.assertEqual(s["meta"]["parse"]["unknown_types"],
                         {"attachment": 1, "api-request-blob": 1, "queue-operation": 1, "custom-title": 1})

    def test_only_migiude(self):
        index, sessions = self.run_pp("--path", fx("basic.jsonl"), "--path", fx("migiude_skill_tool.jsonl"),
                                      "--only-migiude")
        self.assertEqual(set(sessions), {"s-skill"})
        self.assertEqual(index["totals"]["sessions"], 2)
        self.assertEqual(index["totals"]["migiude_sessions"], 1)


class InterruptRejectTest(Base):
    def test_signals(self):
        _, sessions = self.one("interrupt_reject.jsonl")
        s = sessions["s-ir"]
        interrupts = signals(s, "interrupt")
        self.assertEqual([x["detail"] for x in interrupts], ["tool_use", "request"])
        self.assertEqual(mark_line(s, interrupts[0]["id"]),
                         "【シグナル S1 中断】ツールの実行中に中断。止められたツール呼び出し: E2。直後のユーザー発言: E4")
        self.assertIn("直後のユーザー発言: E7", mark_line(s, interrupts[1]["id"]))
        rejections = signals(s, "rejection")
        self.assertEqual(len(rejections), 2)
        self.assertIn("拒否されたツール呼び出し: E8。直後のユーザー発言: E10", mark_line(s, rejections[0]["id"]))
        self.assertIn("拒否されたツール呼び出し: E11。直後のユーザー発言: なし", mark_line(s, rejections[1]["id"]))
        self.assertIn("メモのファイルは作らず", s["text"])
        with open(fx("interrupt_reject.jsonl"), encoding="utf-8") as f:
            reason = f.readlines()[-1]
        tail = json.loads(reason)["message"]["content"][0]["content"][-50:]
        self.assertIn(tail + "\n```", s["text"])
        self.assertEqual(s["meta"]["stats"]["user_turns"], 4)
        self.assertEqual(s["meta"]["stats"]["tool_errors"], 0)
        self.assertEqual(signals(s, "repeated_failure"), [])
        lines = s["text"].split("\n")
        idx = lines.index("### E3 中断")
        self.assertEqual(lines[idx + 3], mark_line(s, "S1"))

    def test_hook_and_auto_mode_are_errors(self):
        _, sessions = self.one("denied_by_hook.jsonl")
        s = sessions["s-hook"]
        self.assertEqual(signals(s, "rejection"), [])
        self.assertEqual(s["meta"]["stats"]["tool_errors"], 2)
        self.assertEqual(s["meta"]["stats"]["tool_error_rate"], round(2 / 3, 3))


class RepeatedFailureTest(Base):
    def test_groups(self):
        _, sessions = self.one("repeated_failure.jsonl")
        s = sessions["s-rf"]
        marks = signals(s, "repeated_failure")
        self.assertEqual([(m["group"]) for m in marks], ["F1", "F1", "F2"])
        self.assertEqual(s["meta"]["signal_counts"]["repeated_failures"], 2)
        self.assertIn("F1 の 2 回目の失敗", mark_line(s, marks[0]["id"]))
        self.assertIn("F1 の 3 回目の失敗", mark_line(s, marks[1]["id"]))
        self.assertTrue(heading_of(s, marks[2]["entry"]).startswith("結果（E"))


class RollbackTest(Base):
    def test_kinds(self):
        _, sessions = self.one("rollback.jsonl")
        details = [x["detail"] for x in signals(sessions["s-rb"], "rollback")]
        counts = {k: details.count(k) for k in set(details)}
        self.assertEqual(counts, {
            "git_revert": 1, "git_reset_hard": 1, "git_restore": 1, "git_checkout_discard": 2,
            "branch_recreate": 4, "reverse_edit": 2, "rewind": 1,
        })
        reverse = [x for x in signals(sessions["s-rb"], "rollback") if x["detail"] == "reverse_edit"]
        self.assertIn("戻された編集: E", mark_line(sessions["s-rb"], reverse[0]["id"]))


class ConfigEditTest(Base):
    def test_categories(self):
        _, sessions = self.one("config_edit.jsonl")
        s = sessions["s-ce"]
        edits = signals(s, "config_edit")
        self.assertEqual([e["detail"] for e in edits],
                         ["claude_md", "claude_md", "agents_md", "memory", "rules", "claude_md"])
        self.assertIn("直前のユーザー発言: E1", mark_line(s, edits[0]["id"]))
        self.assertTrue(mark_line(s, edits[5]["id"]).endswith("。失敗"))
        self.assertFalse(mark_line(s, edits[0]["id"]).endswith("。失敗"))
        self.assertIn("- 作業前にブランチを切る", s["text"])
        self.assertIn("edits[1].old_string:", s["text"])
        self.assertEqual(heading_of(s, edits[4]["entry"]), "ツール呼び出し: MultiEdit")
        self.assertNotIn("docs/memory", "".join(mark_line(s, e["id"]) for e in edits))


class StatsTest(Base):
    def test_basic(self):
        _, sessions = self.one("basic.jsonl")
        st = sessions["s-basic"]["meta"]["stats"]
        self.assertEqual(st["user_turns"], 3)
        self.assertEqual(st["turns_to_first_edit"], 1)
        self.assertEqual(st["duration_seconds"], 1800)
        self.assertEqual(st["tool_calls"], 2)
        self.assertEqual(st["tool_error_rate"], 0.0)
        self.assertEqual(st["assistant_messages"], 3)

    def test_image_and_no_edit(self):
        _, sessions = self.one("user_image.jsonl")
        s = sessions["s-image"]
        self.assertEqual(s["meta"]["stats"]["user_turns"], 3)
        self.assertIn("この画面のずれを直して\n```\n[画像]", s["text"])
        self.assertIn("### E3 ユーザー\n[画像のみ]", s["text"])
        self.assertIsNone(s["meta"]["stats"]["turns_to_first_edit"])
        self.assertIsNone(s["meta"]["stats"]["tool_error_rate"])

    def test_split_messages(self):
        _, sessions = self.one("assistant_split.jsonl")
        self.assertEqual(sessions["s-split"]["meta"]["stats"]["assistant_messages"], 2)
        self.assertEqual(sessions["s-split"]["meta"]["stats"]["tool_calls"], 2)

    def test_compact_and_meta(self):
        _, sessions = self.one("compact_meta.jsonl")
        s = sessions["s-compact"]
        self.assertEqual(s["meta"]["stats"]["user_turns"], 1)
        self.assertEqual(s["text"].count("会話の圧縮"), 1)


class RobustnessTest(Base):
    def test_broken(self):
        index, sessions = self.one("broken.jsonl")
        s = sessions["s-broken"]
        self.assertEqual(s["meta"]["parse"]["bad_json_count"], 1)
        self.assertEqual(s["meta"]["parse"]["bad_json_lines"], [2])
        self.assertEqual(s["meta"]["parse"]["unknown_types"], {"mystery-type": 1})
        for text in ("始める", "続ける", "終わり"):
            self.assertIn(text, s["text"])
        self.assertIn("壊れた行 1、巨大な行 0", s["parts"][0])
        self.assertEqual(s["meta"]["stats"]["duration_seconds"], 600)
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
        self.assertEqual(s["meta"]["parse"]["oversized_count"], 2)
        self.assertEqual(s["meta"]["parse"]["oversized_lines"], [2, 3])
        self.assertIn("巨大な行 2", s["parts"][0])
        self.assertLess(s["text"].index("前"), s["text"].index("後"))
        self.assertIn("�", s["text"])

    def test_sidechain_skipped(self):
        _, sessions = self.one("sidechain.jsonl")
        s = sessions["s-side"]
        self.assertEqual(s["meta"]["stats"]["user_turns"], 1)
        self.assertEqual(s["meta"]["stats"]["tool_calls"], 0)


class EmptyAndReminderTest(Base):
    def test_reminder_and_origin(self):
        index, sessions = self.one("system_reminder.jsonl")
        s = sessions["s-reminder"]
        users = re.findall(r"### E\d+ ユーザー\n```text\n(.*?)\n```", s["text"])
        self.assertEqual(users, ["設定画面を直して", "人が打った発言", "キーの無い発言"])
        self.assertNotIn("注記", s["text"])
        self.assertNotIn("side-sessions-event", s["text"])
        self.assertEqual(s["meta"]["parse"]["non_human_user_lines"],
                         {"turnOrigin=host_synthetic": 2, "turnOrigin=mystery_origin": 1})
        self.assertEqual(index["totals"]["non_human_user_lines"]["turnOrigin=host_synthetic"], 2)
        unknown = [w for w in index["warnings"] if "unknown turnOrigin" in w]
        self.assertEqual(len(unknown), 1)
        self.assertIn("mystery_origin (1 lines)", unknown[0])

    def test_empty_session(self):
        index, sessions = self.one("local_session.jsonl")
        self.assertEqual(set(sessions), {"s-real"})
        self.assertEqual(index["totals"]["empty_sessions"], 1)
        self.assertEqual(index["totals"]["sessions"], 1)
        # 版のキーを持たない行だけの local_ のセッションは、版が無くても数えない（s-real だけ）。
        self.assertEqual(index["totals"]["unverified_version_sessions"], 1)
        self.assertEqual(index["totals"]["unverified_version_sessions_not_written"], 0)
        index, _ = self.one("local_session.jsonl", "--session", "local_0001")
        self.assertIn("session has no conversation: local_0001", index["warnings"])


class SessionGroupingTest(Base):
    def test_multi_session_file(self):
        _, sessions = self.one("multi_session.jsonl")
        self.assertEqual(set(sessions), {"s-multi-1", "s-multi-2"})
        self.assertIn("一つ目の続き", sessions["s-multi-1"]["text"])
        self.assertNotIn("二つ目", sessions["s-multi-1"]["text"])

    def test_resumed_files(self):
        _, sessions = self.run_pp("--path", fx("resumed_a.jsonl"), "--path", fx("resumed_b.jsonl"))
        s = sessions["s-resumed"]
        self.assertEqual(len(s["meta"]["files"]), 2)
        users = re.findall(r"### E\d+ ユーザー\n```text\n(.*?)\n```", s["text"])
        self.assertEqual(users, ["最初の発言", "二つ目の発言", "再開した後の発言"])
        self.assertEqual(s["meta"]["parse"]["duplicate_lines"], 2)

    def test_file_order_by_first_time(self):
        with open(fx("resumed_b.jsonl"), encoding="utf-8") as f:
            b_lines = f.readlines()[1:]
        with open(fx("resumed_a.jsonl"), encoding="utf-8") as f:
            a_text = f.read()
        later = self.write("order/0_later.jsonl", "".join(b_lines))
        earlier = self.write("order/1_earlier.jsonl", a_text)
        _, sessions = self.run_pp("--path", later, "--path", earlier)
        s = sessions["s-resumed"]
        self.assertEqual(s["meta"]["entry_uuids"], [None, "rs-01", "rs-02", "rs-03", "rs-04", "rs-05"])
        self.assertEqual(s["meta"]["parse"]["duplicate_lines"], 1)

    def test_mtime_skip_is_completed(self):
        proj = os.path.join(self.tmp, "root", "proj")
        os.makedirs(proj)
        a = shutil.copy(fx("resumed_a.jsonl"), proj)
        b = shutil.copy(fx("resumed_b.jsonl"), proj)
        other = shutil.copy(fx("multi_session.jsonl"), proj)
        mention = os.path.join(proj, "mention.jsonl")
        with open(mention, "w", encoding="utf-8") as f:
            f.write(line(type="user", uuid="o1", sessionId="s-other", timestamp="2026-11-19T08:00:00Z",
                         message={"role": "user", "content": "s-resumed の続きについて"}))
        old = datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp()
        new = datetime(2026, 11, 26, tzinfo=timezone.utc).timestamp()
        for p in (a, other, mention):
            os.utime(p, (old, old))
        os.utime(b, (new, new))
        _, sessions = self.run_pp("--root", os.path.join(self.tmp, "root"), "--since", "2026-11-24T00:00:00Z")
        self.assertEqual(set(sessions), {"s-resumed"})
        s = sessions["s-resumed"]
        self.assertEqual(sorted(s["meta"]["files"]), ["proj/resumed_a.jsonl", "proj/resumed_b.jsonl"])
        self.assertEqual(s["meta"]["parse"]["duplicate_lines"], 2)
        self.assertEqual(s["meta"]["started_at"], "2026-11-19T09:00:00+00:00")


class RangeTest(Base):
    def test_session_and_path(self):
        _, sessions = self.run_pp("--path", FIXTURES, "--session", "s-basic")
        self.assertEqual(set(sessions), {"s-basic"})
        _, sessions = self.run_pp("--path", fx("multi_session.jsonl"))
        self.assertEqual(set(sessions), {"s-multi-1", "s-multi-2"})
        _, sessions = self.run_pp("--path", FIXTURES)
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

    def test_bad_values(self):
        self.run_pp("--path", fx("basic.jsonl"), "--max-line-bytes", "0", expect=2)
        self.run_pp("--path", fx("basic.jsonl"), "--part-chars", "100", expect=2)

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
        self.assertEqual(sessions["s-basic"]["meta"]["stats"]["subagent_files"], 1)
        self.assertEqual(sessions["s-basic"]["meta"]["files"], ["proj/s-basic.jsonl"])

    def test_include_subagents(self):
        _, sessions = self.run_pp("--root", self.root, "--since", "2026-01-01", "--include-subagents")
        self.assertEqual(set(sessions), {"s-basic", "agent-1"})
        self.assertEqual(sessions["agent-1"]["meta"]["stats"]["user_turns"], 1)
        self.assertEqual(sessions["s-basic"]["meta"]["stats"]["user_turns"], 3)


class OutputTest(Base):
    def test_keys(self):
        index, sessions = self.one("interrupt_reject.jsonl")
        self.assertEqual(index["schema_version"], 2)
        for key in ("schema_version", "generated_at", "args", "warnings", "totals", "sessions"):
            self.assertIn(key, index)
        for key in ("files", "unreadable_files", "sessions", "empty_sessions", "migiude_sessions",
                    "bad_json_lines", "oversized_lines", "transcript_chars", "parts"):
            self.assertIn(key, index["totals"])
        entry = index["sessions"][0]
        for key in ("session_id", "title", "meta", "parts", "transcript_chars", "project_cwd", "started_at",
                    "ended_at", "migiude_loaded", "migiude_version", "signal_counts", "stats"):
            self.assertIn(key, entry)
        self.assertEqual(entry["signal_counts"]["rejections"], 2)
        s = sessions["s-ir"]
        for key in ("schema_version", "session_id", "title", "files", "project_cwd", "cwds", "git_branches",
                    "claude_code_versions", "started_at", "ended_at", "migiude", "parts", "entry_uuids",
                    "signals", "signal_counts", "stats", "parse"):
            self.assertIn(key, s["meta"])
        self.assertEqual(entry["transcript_chars"], sum(len(p) for p in s["parts"]))
        self.assertEqual(index["totals"]["transcript_chars"], entry["transcript_chars"])
        self.assertEqual(s["meta"]["entry_uuids"][1], "ir-01")


class TranscriptTest(Base):
    def setUp(self):
        super().setUp()
        _, sessions = self.synth("transcript.jsonl")
        self.s = sessions["s-transcript"]

    def test_order_and_merge(self):
        text = self.s["text"]
        self.assertIn("前半の発言。\n\n後半の発言。", text)
        a = text.index("### E2 エージェント")
        b = text.index("ツール呼び出し: Bash")
        c = text.index("結果（E3 Bash）")
        self.assertLess(a, b)
        self.assertLess(b, c)
        self.assertIn("description: ログを読む", text)

    def test_truncation(self):
        text = self.s["text"]
        self.assertIn("結果（E3 Bash）: 切り詰め（全 3000 文字）", text)
        self.assertIn("…（中略 ", text)
        self.assertEqual(heading_of(self.s, 6), "結果（E5 Bash）")
        self.assertEqual(heading_of(self.s, 8), "結果（E7 Bash）: エラー")
        for marker in ("ERRORRESULT の合成の本文。0\n", "AGENTRESULT の合成の本文。0\n"):
            self.assertIn(marker, text)
        self.assertEqual(text.count("ERRORRESULT"), synthetic.long_text("ERRORRESULT", 5000).count("ERRORRESULT"))
        self.assertEqual(text.count("AGENTRESULT"), synthetic.long_text("AGENTRESULT", 3000).count("AGENTRESULT"))
        for prefix in ("WRITECONTENT", "OLDSTRING", "NEWSTRING", "AGENTPROMPT"):
            self.assertEqual(text.count(prefix), synthetic.long_text(prefix, 3000).count(prefix))

    def test_excluded(self):
        text = self.s["text"]
        for absent in ("REMINDER_SHOULD_NOT_APPEAR", "THINKING_SHOULD_NOT_APPEAR", "BLOB_SHOULD_NOT_APPEAR",
                       "ATTACHMENT_SHOULD_NOT_APPEAR", "SKILLBODY_SHOULD_NOT_APPEAR"):
            self.assertNotIn(absent, text)
        self.assertIn("スキルの読み込み: migiude", text)
        self.assertEqual(len(re.findall(r"^### E\d+ 会話の圧縮$", text, re.M)), 1)

    def test_fence(self):
        text = self.s["text"]
        self.assertIn("````text\n\\# 見出しを含む依頼", text)
        numbers = set(int(n) for n in re.findall(r"^### E(\d+) ", text, re.M))
        self.assertEqual(numbers, set(range(1, len(self.s["meta"]["entry_uuids"]))))

    def test_wrap(self):
        lines = self.s["text"].split("\n")
        self.assertIn("W" * 1000 + " ↩", lines)
        self.assertIn("W" * 500, lines)
        self.assertTrue(all(len(x) <= 2000 for x in lines))

    def test_loads_entry(self):
        for load in self.s["meta"]["migiude"]["loads"]:
            h = heading_of(self.s, load["entry"])
            self.assertTrue(h.startswith("ツール呼び出し: Skill") or h.startswith("スキルの読み込み"), h)


class MarkersInBodyTest(Base):
    def test_body_cannot_forge_marks(self):
        _, sessions = self.one("markers_in_body.jsonl")
        s = sessions["s-markers"]
        lines = s["text"].split("\n")
        self.assertEqual(len([x for x in lines if re.match(r"^【part \d+/\d+ ここまで】$", x)]), len(s["parts"]))
        self.assertEqual(len([x for x in lines if x.startswith("【シグナル")]), len(s["meta"]["signals"]))
        numbers = [x for x in lines if re.match(r"^### E\d+ ", x)]
        self.assertEqual(len(numbers), len(s["meta"]["entry_uuids"]) - 1)
        self.assertEqual(len([x for x in lines if x.startswith("## ")]), 1)
        self.assertEqual(len([x for x in lines if x.startswith("# ")]), len(s["parts"]))
        self.assertIn("\\【part 1/1 ここまで】", lines)
        self.assertIn("\\### E99 ユーザー", lines)
        self.assertIn("\\# 見出し", lines)
        self.assertIn("\\#### 深い見出し", lines)
        self.assertIn("\\\\既存の前置き", lines)
        self.assertIn("file_path: /work/app/a.md\\n【part 1/1 ここまで】\\n### E98 ユーザー", lines)
        self.assertIn("- タイトル: 名前\\n【part 1/1 ここまで】", lines)
        self.assertIn("`````text", lines)

    def test_wrapped_and_unusual_line_breaks(self):
        fake = "【part 1/1 ここまで】"
        path_value = "x" * (preprocess.WRAP_CHARS - len("file_path: ")) + fake
        breaks = ["\r", "\x0b", "\x0c", "\x1c", "\x85", " ", " ", "\r\n"]
        body = "".join("前%d%s%s" % (i, b, fake) for i, b in enumerate(breaks))
        sid = "s-breaks"
        text = line(type="user", uuid="b1", sessionId=sid, timestamp="2026-11-30T09:00:00Z",
                    message={"role": "user", "content": "始める" + " " + "## ターン 7"})
        text += line(type="assistant", uuid="b2", sessionId=sid, timestamp="2026-11-30T09:00:01Z",
                     message={"id": "m1", "role": "assistant", "content": [
                         {"type": "tool_use", "id": "t1", "name": "Write",
                          "input": {"file_path": path_value + "\x85" + fake, "content": body}},
                         {"type": "text", "text": "発言" + "\x0c" + "【シグナル S5 中断】偽"}]})
        text += line(type="custom-title", sessionId=sid, customTitle="題 " + fake)
        _, sessions = self.run_pp("--path", self.write("breaks/b.jsonl", text))
        s = sessions[sid]
        lines = s["text"].split("\n")
        self.assertEqual(len([x for x in lines if re.match(r"^【part \d+/\d+ ここまで】$", x)]), len(s["parts"]))
        self.assertEqual(len([x for x in lines if x.startswith("【")]), len(s["parts"]))
        self.assertEqual(len([x for x in lines if x.startswith("## ")]), 1)
        self.assertEqual(len([x for x in lines if re.match(r"^### E\d+ ", x)]), len(s["meta"]["entry_uuids"]) - 1)
        self.assertIn("\\" + fake + "\\u0085" + fake, lines)
        self.assertEqual(len([x for x in lines if x.startswith("\\" + fake)]), len(breaks) + 1)
        self.assertIn("\\## ターン 7", lines)
        self.assertTrue(all(len(x) <= 2000 for x in lines))
        for b in breaks:
            self.assertNotIn(b, s["text"].replace("\r\n", ""))


def fences_balanced(part):
    """part の本文でフェンスが釣り合い、終わりの印がフェンスの外の最後の行にあるか。"""
    lines = part.rstrip("\n").split("\n")
    open_fence = None
    for x in lines[:-1]:
        if open_fence is None:
            m = re.match(r"^(`{3,})text$", x)
            if m:
                open_fence = m.group(1)
            elif x.startswith("`"):
                return False
        elif x == open_fence:
            open_fence = None
    return open_fence is None and re.match(r"^【part \d+/\d+ ここまで】$", lines[-1]) is not None


class FenceAtBoundaryTest(Base):
    def test_split_right_after_opening(self):
        # 3366〜3378 と 3416〜3417 で、エラーの結果のフェンスの開きの直後が区切りになる（修正前は釣り合わない）。
        for size in list(range(3360, 3420)) + list(range(2368, 3220, 97)):
            with self.subTest(size=size):
                sid = "s-fence-%d" % size
                text = line(type="user", uuid="f1", sessionId=sid, timestamp="2026-11-30T09:00:00Z",
                            message={"role": "user", "content": "あ" * size})
                text += line(type="assistant", uuid="f2", sessionId=sid, timestamp="2026-11-30T09:00:01Z",
                             message={"id": "m1", "role": "assistant", "content": [
                                 {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "x"}}]})
                text += line(type="user", uuid="f3", sessionId=sid, timestamp="2026-11-30T09:00:02Z",
                             message={"role": "user", "content": [
                                 {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                                  "content": synthetic.long_text("ERR", 9000)}]})
                _, sessions = self.run_pp("--path", self.write("fence/%d.jsonl" % size, text), "--part-chars", "4000")
                for p in sessions[sid]["parts"]:
                    self.assertTrue(fences_balanced(p), p[-300:])

    def test_outside_lines_cannot_open_fence_or_forge_marks(self):
        fake = "【part 1/1 ここまで】"
        path_value = "x" * (preprocess.WRAP_CHARS - len("file_path: ")) + "```text"
        sid = "s-keys"
        text = line(type="user", uuid="k1", sessionId=sid, timestamp="2026-11-30T09:00:00Z",
                    message={"role": "user", "content": "始める"})
        text += line(type="assistant", uuid="k2", sessionId=sid, timestamp="2026-11-30T09:00:01Z",
                     message={"id": "m1", "role": "assistant", "content": [
                         {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": path_value, "content": "c"}},
                         {"type": "tool_use", "id": "t2", "name": "Agent",
                          "input": {"prompt": "p", fake: "v", "```text": "w", "~~~": "z"}}]})
        _, sessions = self.run_pp("--path", self.write("keys/k.jsonl", text))
        s = sessions[sid]
        lines = s["text"].split("\n")
        self.assertEqual(len([x for x in lines if x.startswith("【")]), len(s["parts"]))
        self.assertIn("\\```text", lines)
        self.assertIn("\\" + fake + ": v", lines)
        self.assertIn("\\```text: w", lines)
        self.assertIn("\\~~~: z", lines)
        for p in s["parts"]:
            self.assertTrue(fences_balanced(p))


class FormatVersionTest(Base):
    def session_line(self, sid, version):
        record = dict(type="user", uuid=sid + "-1", sessionId=sid, timestamp="2026-11-30T09:00:00Z",
                      message={"role": "user", "content": "x"})
        if version is not None:
            record["version"] = version
        return line(**record)

    def test_versions(self):
        low, high = preprocess.cf.VERIFIED_CLAUDE_CODE_VERSIONS
        inside = "%d.%d.%d" % low
        upper = "%d.%d.%d" % high
        outside = "%d.%d.%d" % (high[0], high[1], high[2] + 1)
        text = (self.session_line("s-in", inside) + self.session_line("s-upper", upper)
                + self.session_line("s-out", outside) + self.session_line("s-none", None)
                + self.session_line("s-bad", "nightly"))
        index, sessions = self.run_pp("--path", self.write("ver/v.jsonl", text))
        checks = {sid: s["meta"]["format_check"] for sid, s in sessions.items()}
        self.assertTrue(checks["s-in"]["verified"])
        self.assertTrue(checks["s-upper"]["verified"])
        self.assertEqual((checks["s-out"]["verified"], checks["s-out"]["reason"]), (False, "out_of_range"))
        self.assertEqual(checks["s-out"]["unverified_versions"], [outside])
        self.assertEqual((checks["s-none"]["verified"], checks["s-none"]["reason"]), (False, "missing"))
        self.assertEqual((checks["s-bad"]["verified"], checks["s-bad"]["reason"]), (False, "unparseable"))
        self.assertEqual(index["totals"]["unverified_version_sessions"], 3)
        flags = {s["session_id"]: s["format_verified"] for s in index["sessions"]}
        self.assertEqual(flags, {"s-in": True, "s-upper": True, "s-out": False, "s-none": False, "s-bad": False})
        warning = [w for w in index["warnings"] if "not verified" in w]
        self.assertEqual(len(warning), 1)
        self.assertIn("3 sessions", warning[0])
        self.assertIn(outside + ": 1", warning[0])

    def test_numeric_comparison(self):
        from unittest import mock
        cf = preprocess.cf
        self.assertEqual(cf.parse_version("2.1.345"), (2, 1, 345))
        self.assertIsNone(cf.parse_version("x.y"))
        self.assertIsNone(cf.parse_version(None))
        self.assertIsNone(cf.parse_version("2.1.345-beta"))
        with mock.patch.object(cf, "VERIFIED_CLAUDE_CODE_VERSIONS", ((2, 1, 335), (2, 1, 345))):
            # 文字列で比べると "2.1.34" と "2.1.1000" は範囲に入る・入らないを誤る。
            self.assertFalse(cf.is_verified_version("2.1.34"))
            self.assertFalse(cf.is_verified_version("2.1.1000"))
            self.assertFalse(cf.is_verified_version("2.1.334"))
            self.assertFalse(cf.is_verified_version("2.1.346"))
            self.assertFalse(cf.is_verified_version("2.1.345-beta"))
            self.assertTrue(cf.is_verified_version("2.1.335"))
            self.assertTrue(cf.is_verified_version("2.1.340"))
            self.assertTrue(cf.is_verified_version("2.1.345"))

    def test_multiple_versions_reason(self):
        low, high = preprocess.cf.VERIFIED_CLAUDE_CODE_VERSIONS
        inside = "%d.%d.%d" % low
        outside = "%d.%d.%d" % (high[0], high[1], high[2] + 1)
        below = "%d.%d.%d" % (low[0], low[1], low[2] - 1)
        self.assertEqual(preprocess.format_check([inside, outside])["reason"], "out_of_range")
        self.assertEqual(preprocess.format_check([inside, outside])["unverified_versions"], [outside])
        self.assertEqual(preprocess.format_check([outside, "nightly"])["reason"], "unparseable")
        self.assertEqual(preprocess.format_check([below])["reason"], "out_of_range")
        self.assertTrue(preprocess.format_check([inside])["verified"])

    def test_sessions_not_written_are_checked(self):
        low, high = preprocess.cf.VERIFIED_CLAUDE_CODE_VERSIONS
        inside = "%d.%d.%d" % low
        outside = "%d.%d.%d" % (high[0], high[1], high[2] + 1)
        text = self.session_line("s-plain", outside)
        text += line(type="pr-link", sessionId="s-empty", version=outside, timestamp="2026-11-30T09:00:00Z")
        text += line(type="brand-new-type", sessionId="s-empty", timestamp="2026-11-30T09:00:01Z")
        text += line(type="assistant", uuid="m1", sessionId="s-mig", version=inside, timestamp="2026-11-30T09:00:00Z",
                     message={"id": "m1", "role": "assistant", "content": [
                         {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "migiude"}}]})
        index, sessions = self.run_pp("--path", self.write("ver/w.jsonl", text), "--only-migiude")
        self.assertEqual(set(sessions), {"s-mig"})
        totals = index["totals"]
        self.assertEqual(totals["unverified_version_sessions"], 2)
        self.assertEqual(totals["unverified_version_sessions_not_written"], 2)
        warning = [w for w in index["warnings"] if "not verified" in w][0]
        self.assertIn("2 sessions, 0 written, 2 not written", warning)
        self.assertIn(outside + ": 2", warning)
        self.assertEqual(totals["unrecognized_types"], {"brand-new-type": 1})
        self.assertTrue(any("unrecognized types" in w and "brand-new-type: 1" in w for w in index["warnings"]))

    def test_unrecognized_types_in_meta(self):
        low = preprocess.cf.VERIFIED_CLAUDE_CODE_VERSIONS[0]
        text = self.session_line("s-t", "%d.%d.%d" % low)
        text += line(type="custom-title", sessionId="s-t", customTitle="名前")
        text += line(type="future-thing", sessionId="s-t")
        index, sessions = self.run_pp("--path", self.write("ver/t.jsonl", text))
        parse = sessions["s-t"]["meta"]["parse"]
        self.assertEqual(parse["unknown_types"], {"custom-title": 1, "future-thing": 1})
        self.assertEqual(parse["unrecognized_types"], {"future-thing": 1})
        self.assertEqual(index["totals"]["unrecognized_types"], {"future-thing": 1})


class WriteFailureTest(Base):
    def test_write_failure_removes_partial_output(self):
        from unittest import mock
        out = os.path.join(self.tmp, "out-fail")
        stderr = io.StringIO()
        with mock.patch.object(preprocess, "write_json", side_effect=preprocess.OutputError("No space left on device")):
            with contextlib.redirect_stderr(stderr):
                code = preprocess.run(["--path", fx("basic.jsonl"), "--out-dir", out])
        self.assertEqual(code, 2)
        self.assertIn("error: cannot write out-dir: No space left on device", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertFalse(os.path.exists(out))
        existing = os.path.join(self.tmp, "out-existing")
        os.makedirs(existing)
        with mock.patch.object(preprocess, "write_json", side_effect=preprocess.OutputError("disk full")):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(preprocess.run(["--path", fx("basic.jsonl"), "--out-dir", existing]), 2)
        self.assertEqual(os.listdir(existing), [])


class PartitionTest(Base):
    def setUp(self):
        super().setUp()
        _, sessions = self.synth("long_session.jsonl", "--part-chars", "4000")
        self.s = sessions["s-long"]

    def test_limits_and_end_marks(self):
        parts = self.s["parts"]
        self.assertGreater(len(parts), 3)
        for i, p in enumerate(parts, 1):
            self.assertLessEqual(len(p), 4000)
            self.assertLessEqual(len(p.split("\n")), 1000)
            self.assertEqual(p.rstrip("\n").split("\n")[-1], "【part %d/%d ここまで】" % (i, len(parts)))
            self.assertIn("part %d/%d\n" % (i, len(parts)), p.split("\n")[0] + "\n")

    def test_boundaries(self):
        parts = self.s["parts"]
        meta_parts = self.s["meta"]["parts"]
        self.assertTrue(any(p.split("\n## ターン 2")[0] != p for p in parts))
        for p in parts:
            for m in re.finditer(r"### E(\d+) ツール呼び出し: Bash\ncommand:\n```text\nstep (\d)\n", p):
                self.assertIn("結果（E%s Bash）" % m.group(1), p)
        conts = [p for p in parts if "の続き）\n### E" in p]
        self.assertGreaterEqual(len(conts), 2)
        joined = ""
        for p in parts:
            body = p.split("\n")
            joined += "\n".join(x for x in body if x.startswith("BIGWRITE")) + "\n"
        self.assertEqual(joined.count("BIGWRITE"), synthetic.long_text("BIGWRITE", 9000).count("BIGWRITE"))
        last_entry = 0
        for p, m in zip(parts, meta_parts):
            numbers = [int(n) for n in re.findall(r"^### E(\d+) ", p, re.M)]
            self.assertEqual(m["entries"], [min(numbers), max(numbers)])
            self.assertGreaterEqual(min(numbers), last_entry)
            last_entry = max(numbers)
        for s in self.s["meta"]["signals"]:
            self.assertIn("### E%d " % s["entry"], parts[s["part"] - 1])


class QueuedHumanTest(Base):
    def test_queued(self):
        _, sessions = self.synth("queued_human.jsonl")
        s = sessions["s-queued"]
        self.assertEqual(s["text"].count("ユーザー（作業中の発言）"), 2)
        self.assertEqual(s["meta"]["stats"]["user_turns"], 3)
        self.assertIn("直後のユーザー発言: E4", mark_line(s, signals(s, "rejection")[0]["id"]))
        self.assertIn("### E6 完了の通知", s["text"])
        self.assertNotIn("HOOK_SHOULD_NOT_APPEAR", s["text"])


class PeerReportTest(Base):
    def test_links(self):
        _, sessions = self.synth("peer_report.jsonl")
        s = sessions["s-peer"]
        text = s["text"]
        self.assertEqual(heading_of(s, 4), "サブエージェントの報告（a1）（E2 の Agent への返事）")
        self.assertEqual(text.count("REPORTA1"), synthetic.long_text("REPORTA1", 3000).count("REPORTA1"))
        self.assertEqual(heading_of(s, 5), "完了の通知（E2 の Agent）")
        self.assertEqual(text.count("完了の通知（E2 の Agent）"), 1)
        self.assertEqual(heading_of(s, 8), "サブエージェントの報告（a1）（E6 の SendMessage への返事）")
        self.assertEqual(heading_of(s, 9), "完了の通知（E6 の SendMessage）")
        self.assertEqual(heading_of(s, 14), "サブエージェントの報告（a2）（E10 の Agent への返事）")
        self.assertEqual(heading_of(s, 18), "サブエージェントの報告（a3）（E16 の SendMessage への返事）")
        self.assertEqual(heading_of(s, 19), "サブエージェントの報告（zz）")
        self.assertEqual(s["meta"]["stats"]["user_turns"], 1)
        self.assertIn("KEEP_NOTIFICATION", text)
        self.assertNotIn("DROP_REMINDER", text)


class ShellTest(Base):
    def test_shell(self):
        _, sessions = self.synth("shell_tags.jsonl")
        s = sessions["s-shell"]
        self.assertEqual(heading_of(s, 1), "シェル（ユーザー）")
        self.assertEqual(heading_of(s, 2), "シェルの出力（E1）")
        self.assertIn("stderr:\nwarning: 合成の警告", s["text"])
        self.assertIn("…（中略 ", s["text"])
        self.assertEqual(heading_of(s, 3), "シェル（ユーザー）")
        self.assertEqual(heading_of(s, 4), "シェルの出力（E3）")
        self.assertEqual(heading_of(s, 5), "ユーザー")
        self.assertEqual(s["meta"]["stats"]["user_turns"], 3)


class TimeSkewTest(Base):
    def test_line_order(self):
        _, sessions = self.synth("time_skew.jsonl")
        s = sessions["s-skew"]
        self.assertEqual(heading_of(s, 3), "結果（E2 Bash）")
        self.assertEqual(heading_of(s, 4), "完了の通知（E2 の Bash）")
        self.assertEqual(heading_of(s, 7), "サブエージェントの報告（s1）（E5 の Agent への返事）")
        self.assertEqual(heading_of(s, 9), "会話の圧縮")
        self.assertEqual(s["text"].count("会話の圧縮"), 1)
        self.assertEqual(s["meta"]["started_at"], "2026-11-25T09:01:40+00:00")
        self.assertEqual(s["meta"]["ended_at"], "2026-11-25T17:20:10+00:00")


class AskUserTest(Base):
    def test_answers(self):
        _, sessions = self.synth("ask_user.jsonl")
        s = sessions["s-ask"]
        self.assertEqual(heading_of(s, 5), "結果（E4 AskUserQuestion）: ユーザーの回答")
        self.assertEqual(s["text"].count("ANSWER の合成"), synthetic.long_text("ANSWER", 3000).count("ANSWER"))
        rej = signals(s, "rejection")
        self.assertIn("直後のユーザー発言: E5", mark_line(s, rej[0]["id"]))
        self.assertIn("直前のユーザー発言: E5", mark_line(s, signals(s, "config_edit")[0]["id"]))
        self.assertEqual(s["meta"]["stats"]["user_turns"], 1)
        self.assertEqual(heading_of(s, 9), "結果（E8 AskUserQuestion）: 拒否")
        self.assertEqual(len(rej), 2)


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
            return sessions[sid]["meta"]["migiude"]["version"]

        self.assertEqual((v("v1")["tag"], v("v1")["method"], v("v1")["approximate"]), ("v0.1.1", "content_time", True))
        self.assertEqual(v("v1")["candidates"], ["v0.1.0", "v0.1.1"])
        self.assertEqual((v("v2")["tag"], v("v2")["method"], v("v2")["approximate"]), ("v0.1.2", "content", False))
        self.assertEqual((v("v3")["tag"], v("v3")["method"]), ("v0.1.2", "content"))
        self.assertEqual((v("v4")["tag"], v("v4")["method"], v("v4")["approximate"]), ("v0.1.1", "time", True))
        self.assertEqual((v("v5")["tag"], v("v5")["method"]), (None, "unknown"))
        self.assertEqual((v("v6")["tag"], v("v6")["method"]), ("v0.1.1", "time"))
        entry = [s for s in index["sessions"] if s["session_id"] == "v1"][0]
        self.assertEqual(entry["migiude_version"]["approximate"], True)
        self.assertIn("migiude: 読み込みあり（版 v0.1.2、content）", sessions["v2"]["parts"][0])

    def test_without_repo(self):
        self.session("v1", "2026-10-15T00:00:00Z", BODY_A)
        _, sessions = self.run_pp("--path", os.path.join(self.tmp, "sessions"))
        self.assertEqual(sessions["v1"]["meta"]["migiude"]["version"]["method"], "unknown")


if __name__ == "__main__":
    unittest.main()
