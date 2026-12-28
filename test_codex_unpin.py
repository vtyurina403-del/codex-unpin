"""Offline regression tests. All chat IDs and content are synthetic."""

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from uuid import UUID

from codex_unpin import PINNED_SECTION_ID, UnpinError, run


A, B, FREE, OTHER, UNKNOWN, CUSTOM_ID = (str(UUID(int=n)) for n in range(1, 7))
PINNED = {"id": PINNED_SECTION_ID, "name": "Pinned", "appearance": None}
CUSTOM = {"id": CUSTOM_ID, "name": "Examples", "appearance": None}


class FakeRPC:
    def __init__(self):
        self.sections = [CUSTOM, PINNED]
        self.chats = {A: PINNED, B: PINNED, FREE: None, OTHER: CUSTOM}
        self.moves = []
        self.ignore_moves = False
        self.stale_index = False

    @staticmethod
    def page(items, params):
        # One result per page forces callers to follow cursors for both lists.
        start = int(params.get("cursor", 0))
        cursor = str(start + 1) if start + 1 < len(items) else None
        return {"data": items[start:start + 1], "nextCursor": cursor}

    def chat(self, tid):
        return {"id": tid, "section": self.chats[tid], "name": "Sample title",
                "preview": "Sample preview", "projectId": None, "cwd": None}

    def __call__(self, method, params):
        if method == "threadSection/list":
            return self.page(self.sections, params)
        if method == "thread/list":
            if params.get("archived") is not False or params.get("currentAccountOnly") is not True:
                raise AssertionError("Expected active, current-account chats only")
            rows = [self.chat(tid) for tid in params.get("includedThreadIds", self.chats)
                    if tid in self.chats]
            if "sectionId" in params:
                if self.stale_index and self.moves:
                    rows = [self.chat(A), self.chat(B)]
                else:
                    rows = [t for t in rows if (t["section"] or {}).get("id") == params["sectionId"]]
            return self.page(rows, params)
        if method == "thread/read":
            if params.get("includeTurns") is not False:
                raise AssertionError("Expected metadata-only read")
            return {"thread": self.chat(params["threadId"])}
        if method == "thread/section/move":
            tid, dest = params["threadId"], params["sectionId"]
            self.moves.append((tid, dest))
            if not self.ignore_moves:
                self.chats[tid] = {None: None, PINNED_SECTION_ID: PINNED}[dest]
            return {}
        raise AssertionError(f"Unexpected method: {method}")


class PinTests(unittest.TestCase):
    def setUp(self):
        self.rpc = FakeRPC()
        self.errors = io.StringIO()

    def invoke(self, action, *ids, **kwargs):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(self.errors):
            run(self.rpc, action, list(ids), **kwargs)
        return output.getvalue()

    def test_list_paginates_and_hides_text_by_default(self):
        output = self.invoke("list")
        for tid in (A, B):
            self.assertIn(tid, output)
        for hidden in (FREE, OTHER, "Sample title", "Sample preview"):
            self.assertNotIn(hidden, output)
        self.assertIn("Sample title", self.invoke("list", titles=True))
        self.assertEqual(self.rpc.moves, [])

    def test_preview_writes_nothing_in_either_direction(self):
        self.assertIn(A, self.invoke("unpin", A))
        self.assertIn(FREE, self.invoke("pin", FREE))
        self.assertEqual(self.rpc.moves, [])

    def test_repeated_cursor_fails_before_writing(self):
        self.rpc.page = lambda items, params: {"data": items, "nextCursor": "stuck"}
        with self.assertRaises(UnpinError):
            self.invoke("unpin", A, apply=True)
        self.assertEqual(self.rpc.moves, [])

    def test_title_fallback_removes_control_characters(self):
        original = self.rpc.chat
        self.rpc.chat = lambda tid: {
            **original(tid), "name": None, "preview": "Example\x1b[31m\r\nSecond\u202e"
        }
        output = self.invoke("list", titles=True)
        self.assertIn("Example", output)
        for character in ("\x1b", "\r", "\u202e"):
            self.assertNotIn(character, output)
        self.assertNotIn("\nSecond", output)

    def test_unpin_and_restore_one_of_two_identical_titles(self):
        original = self.rpc.chats.copy()
        self.invoke("unpin", B, apply=True)
        self.assertEqual(self.rpc.chats, {**original, B: None})
        self.invoke("pin", B, apply=True)
        self.assertEqual(self.rpc.chats, original)
        self.assertEqual(self.rpc.moves, [(B, None), (B, PINNED_SECTION_ID)])

    def test_reject_invalid_or_mixed_batch_before_any_write(self):
        for ids in ([], [A, A], [A, "123"], [A, UNKNOWN], [A, FREE], [A, OTHER]):
            with self.subTest(ids=ids), self.assertRaises(UnpinError):
                self.invoke("unpin", *ids, apply=True)
        self.assertEqual(self.rpc.moves, [])

    def test_pin_cannot_take_chats_from_another_section(self):
        with self.assertRaises(UnpinError):
            self.invoke("pin", FREE, OTHER, apply=True)
        self.assertEqual(self.rpc.moves, [])

    def test_ambiguous_or_missing_pinned_section(self):
        lookalike = {**CUSTOM, "name": "Pinned"}
        for sections in ([CUSTOM], [lookalike], [lookalike, PINNED]):
            self.rpc.sections = sections
            with self.subTest(sections=sections), self.assertRaises(UnpinError):
                self.invoke("unpin", A, apply=True)
        self.assertEqual(self.rpc.moves, [])

    def test_no_change_after_success_response_stops_batch(self):
        self.rpc.ignore_moves = True
        with self.assertRaises(UnpinError):
            self.invoke("unpin", A, B, apply=True)
        self.assertEqual(self.rpc.moves, [(A, None)])
        self.assertIn("0/2", self.errors.getvalue())

    def test_stale_pinned_list_stops_batch_even_if_metadata_changed(self):
        self.rpc.stale_index = True
        with self.assertRaises(UnpinError):
            self.invoke("unpin", A, B, apply=True)
        self.assertIsNone(self.rpc.chats[A])
        self.assertEqual(self.rpc.moves, [(A, None)])

    def test_successful_batch_keeps_other_sections_intact(self):
        self.invoke("unpin", A, B, apply=True)
        self.assertEqual(self.rpc.moves, [(A, None), (B, None)])
        self.assertEqual(self.rpc.chats[OTHER], CUSTOM)


if __name__ == "__main__":
    unittest.main()
