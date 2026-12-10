import gzip
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import make_cfg, make_doc_and_analysis
from api_log.capture import _fingerprint
from api_log.store import SessionStore, _normalize_message, _user_turn_count


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="api-log-session-store-")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name))
        self.store = SessionStore(self.cfg)
        self.store.initialize()
        self.addCleanup(self.store.close)

    def test_write_creates_messages_and_index(self):
        doc, analysis = make_doc_and_analysis()
        session_id, rel_path = self.store.write_request(doc, analysis)
        self.assertIsNone(rel_path)

        data = self.store.get_session(session_id)
        self.assertIsNotNone(data)
        self.assertEqual(data["session"]["request_count"], 1)
        self.assertEqual(data["session"]["prompt_tokens"], 10)
        self.assertEqual(data["session"]["completion_tokens"], 20)
        self.assertEqual(len(data["requests"]), 1)

        fetched = self.store.get_request("r_test")
        self.assertEqual(fetched["messages"], [{"role": "user", "text": "hi"}])
        self.assertEqual(fetched["replies"][0]["text"], "ok")
        response = self.store.get_response("r_test")
        self.assertEqual(response["replies"][0]["text"], "ok")

    def test_messages_are_deduplicated_and_delta_referenced(self):
        first_messages = [{"role": "user", "content": "q1"}]
        first_doc, first = make_doc_and_analysis(
            request_id="r_1", messages=first_messages
        )
        session_id, _ = self.store.write_request(first_doc, first)
        second_messages = first_messages + [
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ]
        second_doc, second = make_doc_and_analysis(
            request_id="r_2",
            messages=second_messages,
            ts=first["ts"] + 1,
        )
        self.store.write_request(second_doc, second)

        conn = self.store._read_conn()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 4
        )
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM request_messages"
            ).fetchone()[0], 3
        )
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM request_messages WHERE request_id='r_2'"
            ).fetchone()[0], 2
        )
        normalized_first = [
            _normalize_message("chat", item) for item in first_messages
        ]
        normalized_second = [
            _normalize_message("chat", item) for item in second_messages
        ]
        self.assertEqual(
            self.store.get_request("r_1")["messages"], normalized_first
        )
        self.assertEqual(
            self.store.get_request("r_2")["messages"],
            normalized_second[1:],
        )
        self.assertEqual(
            self.store.get_request_context("r_2"), normalized_second
        )

    def test_equivalent_content_forms_are_not_duplicated(self):
        first_messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "停掉 api-log 进程",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ]
        first_doc, first = make_doc_and_analysis(
            request_id="r_form_1", messages=first_messages
        )
        first.update({
            "path": "/v1/messages",
            "protocol": "anthropic",
            "fingerprint": "fp-form",
        })
        self.store.write_request(first_doc, first)

        second_messages = [
            {"role": "user", "content": "停掉 api-log 进程"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "Bash",
                        "input": {"command": "ps"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool_1",
                        "content": "pid 1",
                    }
                ],
            },
        ]
        second_doc, second = make_doc_and_analysis(
            request_id="r_form_2",
            messages=second_messages,
            ts=first["ts"] + 1,
        )
        second.update({
            "path": "/v1/messages",
            "protocol": "anthropic",
            "fingerprint": "fp-form",
        })
        self.store.write_request(second_doc, second)

        fetched = self.store.get_request("r_form_2")["messages"]
        # 同一条用户消息的 list/string 两种写法只算一次，不再作为新增。
        self.assertEqual(len(fetched), 2)
        self.assertEqual(fetched[0]["role"], "assistant")
        self.assertEqual(fetched[0]["tool_calls"][0]["name"], "Bash")
        self.assertEqual(fetched[1]["role"], "user")
        self.assertEqual(fetched[1]["tool_results"][0]["content"], "pid 1")

    def test_first_request_with_long_history_is_fully_recorded(self):
        messages = [
            {"role": "user" if index % 2 == 0 else "assistant",
             "content": f"m{index}"}
            for index in range(200)
        ]
        doc, analysis = make_doc_and_analysis(
            request_id="r_long", messages=messages
        )
        session_id, _ = self.store.write_request(doc, analysis)
        fetched = self.store.get_request("r_long")
        self.assertTrue(fetched["bootstrap"])
        normalized = [
            _normalize_message("chat", item) for item in messages
        ]
        self.assertEqual(fetched["messages"], normalized)
        self.assertEqual(
            self.store.get_request_context("r_long"), normalized
        )
        data = self.store.get_session(session_id)
        self.assertEqual(data["requests"][0]["message_count"], 200)

    def test_usage_fields_are_recorded(self):
        doc, analysis = make_doc_and_analysis(request_id="r_usage")
        analysis.update({
            "prompt_tokens": 123,
            "completion_tokens": 45,
            "cache_read_tokens": 100,
            "cache_creation_tokens": 20,
            "usage_source": "upstream",
        })
        self.store.write_request(doc, analysis)
        usage = self.store.get_request("r_usage")["usage"]
        self.assertEqual(usage["prompt_tokens"], 123)
        self.assertEqual(usage["completion_tokens"], 45)
        self.assertEqual(usage["cache_read_tokens"], 100)
        self.assertEqual(usage["cache_creation_tokens"], 20)
        self.assertEqual(usage["source"], "upstream")

    def test_oversize_request_keeps_metadata_without_messages(self):
        doc, analysis = make_doc_and_analysis(request_id="r_big")
        analysis.update({
            "request_oversize": True,
            "response_oversize": True,
            "oversize": True,
            "messages": [],
            "replies": [],
        })
        self.store.write_request(doc, analysis)
        fetched = self.store.get_request("r_big")
        self.assertTrue(fetched["oversize"])
        self.assertEqual(fetched["messages"], [])
        self.assertEqual(fetched["replies"], [])
        row = self.store._read_conn().execute(
            "SELECT oversize, message_count FROM requests WHERE id='r_big'"
        ).fetchone()
        self.assertEqual((row["oversize"], row["message_count"]), (1, 0))
    def test_stats_reports_recorded_message_bytes(self):
        doc, analysis = make_doc_and_analysis()
        self.store.write_request(doc, analysis)
        stats = self.store.stats()
        self.assertEqual(stats["requests"], 1)
        expected = self.store._read_conn().execute(
            "SELECT COALESCE(SUM(payload_bytes), 0) FROM messages"
        ).fetchone()[0]
        self.assertEqual(stats["recorded_bytes"], expected)
        self.assertGreater(stats["db_bytes"], 0)
    def test_stats_survive_reopen(self):
        doc, analysis = make_doc_and_analysis()
        self.store.write_request(doc, analysis)
        expected = self.store.stats()["recorded_bytes"]
        self.store.close()
        self.store.initialize()
        self.assertEqual(
            self.store.stats()["recorded_bytes"], expected
        )
    def test_close_backs_up_and_restart_restores(self):
        doc, analysis = make_doc_and_analysis(request_id="r_backup")
        session_id, _ = self.store.write_request(doc, analysis)
        self.store.close()
        self.assertTrue(self.store.backup_path.is_file())

        reopened = SessionStore(self.cfg)
        reopened.initialize()
        self.addCleanup(reopened.close)
        data = reopened.get_session(session_id)
        self.assertIsNotNone(data)
        self.assertEqual(data["session"]["request_count"], 1)
        self.assertEqual(
            reopened.get_request("r_backup")["messages"],
            [{"role": "user", "text": "hi"}],
        )

    def test_messages_payload_is_gzip_in_database(self):
        doc, analysis = make_doc_and_analysis(request_id="r_gzip")
        self.store.write_request(doc, analysis)
        row = self.store._read_conn().execute(
            "SELECT payload FROM messages WHERE session_id=("
            "SELECT session_id FROM requests WHERE id='r_gzip')"
        ).fetchone()
        decoded = json.loads(
            gzip.decompress(row["payload"]).decode("utf-8")
        )
        self.assertEqual(decoded["text"], "hi")
    def test_message_prefix_merges_turns_into_one_session(self):
        first_messages = [{"role": "user", "content": "q1"}]
        first_doc, first = make_doc_and_analysis(
            request_id="r_1", messages=first_messages
        )
        session_id, _ = self.store.write_request(first_doc, first)
        second_doc, second = make_doc_and_analysis(
            request_id="r_2",
            messages=first_messages + [
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "q2"},
            ],
            ts=first["ts"] + 1,
        )
        same_session, _ = self.store.write_request(second_doc, second)
        self.assertEqual(session_id, same_session)

        data = self.store.get_session(session_id)
        self.assertEqual(len(data["requests"]), 2)
        self.assertEqual(data["session"]["request_count"], 2)

    def test_same_prompt_on_different_protocols_stays_separate(self):
        doc1, first = make_doc_and_analysis(
            request_id="r_messages",
            user="alice",
            fingerprint=_fingerprint(
                "alice", "你好", "/v1/messages"
            ),
        )
        first["path"] = "/v1/messages"
        session1, _ = self.store.write_request(doc1, first)

        doc2, second = make_doc_and_analysis(
            request_id="r_responses",
            user="alice",
            fingerprint=_fingerprint(
                "alice", "你好", "/v1/responses"
            ),
            ts=first["ts"] + 1,
        )
        second["path"] = "/v1/responses"
        session2, _ = self.store.write_request(doc2, second)
        self.assertNotEqual(session1, session2)

    def test_message_prefix_does_not_merge_different_users(self):
        first_messages = [{"role": "user", "content": "q1"}]
        doc1, first = make_doc_and_analysis(
            request_id="r_1", user="alice", messages=first_messages
        )
        session_id, _ = self.store.write_request(doc1, first)
        doc2, second = make_doc_and_analysis(
            request_id="r_2",
            user="bob",
            messages=first_messages + [
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "q2"},
            ],
            ts=first["ts"] + 1,
        )
        other_session, _ = self.store.write_request(doc2, second)
        self.assertNotEqual(session_id, other_session)

    def test_fingerprint_window_creates_new_session_after_expiry(self):
        first_doc, first = make_doc_and_analysis(
            request_id="r_1", fingerprint="fp-1"
        )
        session_id, _ = self.store.write_request(first_doc, first)
        later_doc, later = make_doc_and_analysis(
            request_id="r_2",
            fingerprint="fp-1",
            ts=first["ts"] + self.cfg.session_window_seconds + 1,
        )
        new_session, _ = self.store.write_request(later_doc, later)
        self.assertNotEqual(session_id, new_session)

    def test_different_explicit_hints_stay_separate(self):
        doc1, first = make_doc_and_analysis(
            request_id="r_claude_hint", session_hint="claude-session-1"
        )
        session1, _ = self.store.write_request(doc1, first)
        doc2, second = make_doc_and_analysis(
            request_id="r_codex_hint",
            session_hint="codex-session-1",
            ts=first["ts"] + 1,
        )
        session2, _ = self.store.write_request(doc2, second)
        self.assertNotEqual(session1, session2)
        self.assertTrue(session1.startswith("h_"))
        self.assertTrue(session2.startswith("h_"))

    def test_explicit_session_hint_is_stable_per_user(self):
        doc1, a1 = make_doc_and_analysis(
            request_id="r_1", session_hint="client-session"
        )
        sid1, _ = self.store.write_request(doc1, a1)
        doc2, a2 = make_doc_and_analysis(
            request_id="r_2",
            session_hint="client-session",
            ts=a1["ts"] + 100,
        )
        sid2, _ = self.store.write_request(doc2, a2)
        self.assertEqual(sid1, sid2)

        doc3, a3 = make_doc_and_analysis(
            request_id="r_3",
            user="bob",
            session_hint="client-session",
            ts=a1["ts"] + 100,
        )
        sid3, _ = self.store.write_request(doc3, a3)
        self.assertNotEqual(sid1, sid3)

    def test_list_filters_and_pagination(self):
        for index in range(3):
            doc, analysis = make_doc_and_analysis(
                request_id=f"r_{index}",
                title=f"title-{index}",
                ts=time.time() + index,
                fingerprint=f"fp-{index}",
            )
            self.store.write_request(doc, analysis)

        page = self.store.list_sessions(limit=2)
        self.assertEqual(len(page["sessions"]), 2)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["total"], 3)
        self.assertIsNotNone(page["next_cursor"])

        page2 = self.store.list_sessions(
            limit=2, cursor=page["next_cursor"]
        )
        self.assertEqual(len(page2["sessions"]), 1)
        self.assertFalse(page2["has_more"])
        self.assertEqual(page2["total"], 3)

        offset_page = self.store.list_sessions(limit=2, offset=2)
        self.assertEqual(len(offset_page["sessions"]), 1)
        self.assertFalse(offset_page["has_more"])
        self.assertEqual(offset_page["total"], 3)

        empty_page = self.store.list_sessions(limit=2, offset=3)
        self.assertEqual(empty_page["sessions"], [])
        self.assertFalse(empty_page["has_more"])

        filtered = self.store.list_sessions(query="title-1")
        self.assertEqual(len(filtered["sessions"]), 1)
        self.assertEqual(filtered["sessions"][0]["title"], "title-1")

    def test_user_turn_count(self):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "content": "ok"}]},
            {"role": "user", "content": [{"type": "text", "text": "next"}]},
        ]
        self.assertEqual(_user_turn_count(messages), 2)
        self.assertEqual(_user_turn_count([
            {"role": "user",
             "content": "The user stepped away and is coming back. Recap."}
        ]), 0)

    def test_user_turn_flags(self):
        doc1, a1 = make_doc_and_analysis(request_id="r_u1", ts=1000)
        a1["user_turns"] = 1
        self.store.write_request(doc1, a1)

        messages2 = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "content": "ok"}]},
        ]
        doc2, a2 = make_doc_and_analysis(
            request_id="r_u2", ts=1001, messages=messages2
        )
        a2["user_turns"] = 1
        self.store.write_request(doc2, a2)

        messages3 = messages2 + [
            {"role": "assistant", "content": [
                {"type": "text", "text": "done"}]},
            {"role": "user", "content": "next"},
        ]
        doc3, a3 = make_doc_and_analysis(
            request_id="r_u3", ts=1002, messages=messages3
        )
        a3["user_turns"] = 2
        self.store.write_request(doc3, a3)

        rows = self.store._read_conn().execute(
            "SELECT id, user_turns, has_user_turn FROM requests ORDER BY ts"
        ).fetchall()
        self.assertEqual(
            [tuple(row) for row in rows],
            [("r_u1", 1, 1), ("r_u2", 1, 0), ("r_u3", 2, 1)],
        )

    def test_user_turn_is_recorded(self):
        doc, analysis = make_doc_and_analysis(request_id="r_b1", ts=3000)
        analysis["user_turns"] = 1
        self.store.write_request(doc, analysis)
        row = self.store._read_conn().execute(
            "SELECT user_turns, has_user_turn FROM requests WHERE id='r_b1'"
        ).fetchone()
        self.assertEqual(
            (row["user_turns"], row["has_user_turn"]), (1, 1)
        )
    def test_export_session(self):
        doc, analysis = make_doc_and_analysis(request_id="r_export")
        session_id, _ = self.store.write_request(doc, analysis)
        generator = self.store.export_session(session_id)
        payload = b"".join(generator).decode("utf-8")
        exported = json.loads(payload)
        self.assertEqual(exported["session"]["id"], session_id)
        self.assertEqual(len(exported["requests"]), 1)
        self.assertEqual(exported["requests"][0]["request_id"], "r_export")

    def test_title_generation_state(self):
        doc, first = make_doc_and_analysis(
            request_id="r_title_1", fingerprint="fp-title", status=200
        )
        session_id, _ = self.store.write_request(doc, first)
        self.assertTrue(self.store.title_needs_generation(session_id))
        self.assertTrue(self.store.set_session_title(session_id, "模型生成标题"))

        data = self.store.get_session(session_id)
        self.assertEqual(data["session"]["title"], "模型生成标题")
        self.assertEqual(data["session"]["title_generated"], 1)
        self.assertFalse(self.store.title_needs_generation(session_id))

    def test_title_generation_requires_a_successful_request(self):
        doc1, first = make_doc_and_analysis(
            request_id="r_title_bad",
            fingerprint="fp-title-bad",
            status=500,
        )
        session_id, _ = self.store.write_request(doc1, first)
        self.assertFalse(self.store.title_needs_generation(session_id))

        doc2, second = make_doc_and_analysis(
            request_id="r_title_ok",
            fingerprint="fp-title-bad",
            status=200,
            ts=first["ts"] + 1,
        )
        self.store.write_request(doc2, second)
        self.assertTrue(self.store.title_needs_generation(session_id))

    def test_request_roundtrip(self):
        doc, analysis = make_doc_and_analysis(request_id="r_round")
        session_id, _ = self.store.write_request(doc, analysis)
        fetched = self.store.get_request("r_round")
        self.assertEqual(fetched["request_id"], "r_round")
        self.assertEqual(fetched["messages"], [{"role": "user", "text": "hi"}])
        self.assertEqual(fetched["replies"][0]["text"], "ok")
    def test_filter_options_are_distinct(self):
        for index, (user, model) in enumerate(
            [("alice", "model-a"), ("bob", "model-b"), ("alice", "model-a")]
        ):
            doc, analysis = make_doc_and_analysis(
                request_id=f"r_option_{index}",
                user=user,
                model=model,
                fingerprint=f"fp-option-{index}",
                ts=time.time() + index,
            )
            self.store.write_request(doc, analysis)
        options = self.store.filter_options()
        self.assertEqual(set(options["users"]), {"alice", "bob"})
        self.assertEqual(set(options["models"]), {"model-a", "model-b"})

    def test_delete_sessions_removes_rows(self):
        doc1, first = make_doc_and_analysis(
            request_id="r_1", fingerprint="fp-1"
        )
        session1, _ = self.store.write_request(doc1, first)
        doc2, second = make_doc_and_analysis(
            request_id="r_2", fingerprint="fp-2", ts=first["ts"] + 1
        )
        session2, _ = self.store.write_request(doc2, second)

        removed = self.store.delete_sessions([session1, session2, "missing"])
        self.assertEqual(removed, 2)
        self.assertEqual(self.store.list_sessions()["sessions"], [])
        conn = self.store._read_conn()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0
        )
    def test_retention_cleanup_removes_rows(self):
        old_ts = time.time() - 20 * 86400
        doc, analysis = make_doc_and_analysis(
            request_id="r_old", ts=old_ts, fingerprint="fp-old"
        )
        session_id, _ = self.store.write_request(doc, analysis)

        result = self.store.cleanup(now=time.time())
        self.assertEqual(result["removed_sessions"], 1)
        self.assertIsNone(self.store.get_session(session_id))
        self.assertEqual(
            self.store._read_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE session_id=?",
                (session_id,),
            ).fetchone()[0], 0
        )
    def test_max_total_bytes_cleanup(self):
        first_doc, first = make_doc_and_analysis(
            request_id="r_1",
            ts=time.time() - 100,
            fingerprint="fp-1",
            messages=[{"role": "user", "content": "x" * 200}],
        )
        self.store.write_request(first_doc, first)
        second_doc, second = make_doc_and_analysis(
            request_id="r_2",
            ts=time.time(),
            fingerprint="fp-2",
            messages=[{"role": "user", "content": "y" * 200}],
        )
        self.store.write_request(second_doc, second)
        self.cfg.max_total_bytes = 300  # 只够保留一次请求
        result = self.store.cleanup(now=time.time())
        self.assertGreaterEqual(result["removed_sessions"], 1)
        remaining = self.store.list_sessions()
        self.assertEqual(len(remaining["sessions"]), 1)


class DirectDirStoreTests(unittest.TestCase):
    def test_no_runtime_dir_writes_directly_to_dir(self):
        with tempfile.TemporaryDirectory(prefix="api-log-direct-") as tmp:
            cfg = make_cfg(Path(tmp), runtime_dir="")
            store = SessionStore(cfg)
            store.initialize()
            self.addCleanup(store.close)
            self.assertFalse(store.backup_enabled)
            self.assertEqual(store.runtime_dir, store.dir)
            self.assertEqual(store.db_path, store.dir / "index.sqlite3")

            doc, analysis = make_doc_and_analysis(request_id="r_direct")
            store.write_request(doc, analysis)
            self.assertFalse(store.backup(force=True))
            store.close()

            reopened = SessionStore(cfg)
            reopened.initialize()
            self.assertEqual(len(reopened.list_sessions()["sessions"]), 1)
            reopened.close()