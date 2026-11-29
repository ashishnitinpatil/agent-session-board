#!/usr/bin/env python3
"""Tests for the rules that decide what the Do next strip and Active list show.
Run: python3 -m unittest test_focus   (stdlib only, uses an in-memory DB, touches nothing real)"""
import os, sqlite3, sys, time, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server as S  # noqa: E402

DAY = 86400


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def mem_db():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    S.init_db(c)
    return c


class BackgroundStatus(unittest.TestCase):
    def test_blocked_recently_needs_you(self):
        self.assertEqual(S.bg_status("blocked", 2 * 3600), "waiting")

    def test_blocked_over_a_weekend_still_needs_you(self):
        # a blocked agent writes nothing while it waits: 2 quiet days must NOT hide a real ask
        self.assertEqual(S.bg_status("blocked", 2 * DAY), "waiting")

    def test_blocked_over_a_week_is_stale(self):
        self.assertEqual(S.bg_status("blocked", 8 * DAY), "stale")

    def test_blocked_but_resolved_is_stale(self):
        self.assertEqual(S.bg_status("blocked", 3600, resolved=True), "stale")

    def test_blocked_unknown_age_needs_you(self):
        self.assertEqual(S.bg_status("blocked", None), "waiting")

    def test_other_states(self):
        self.assertEqual(S.bg_status("running", 10), "busy")
        self.assertEqual(S.bg_status("idle", 10), "idle")


class Effective(unittest.TestCase):
    def ai(self, u, i, state="needs_you"):
        return dict(urgent=u, important=i, state=state, reason="r", next_action="n", judged_at=iso(time.time()))

    def test_your_call_beats_ai(self):
        f = S._effective(self.ai("no", "no"), dict(urgent="yes", important="yes", at=iso(time.time())), None)
        self.assertEqual((f["group"], f["urgent_by"], f["important_by"]), ("ui", "you", "you"))

    def test_urgent_call_lapses_when_session_moves_on(self):
        lab = dict(urgent="yes", important="yes", at=iso(time.time() - 3600))
        f = S._effective(self.ai("no", "no"), lab, None, last_msg=iso(time.time()))
        self.assertEqual(f["urgent"], "no")           # back to the AI's call
        self.assertEqual(f["urgent_expired"], "yes")
        self.assertEqual(f["important"], "yes")       # importance sticks
        self.assertEqual(f["group"], "i")

    def test_urgent_call_lapses_after_three_days(self):
        lab = dict(urgent="yes", important=None, at=iso(time.time() - 4 * DAY))
        f = S._effective(self.ai("no", "yes"), lab, None, last_msg=iso(time.time() - 5 * DAY))
        self.assertEqual((f["urgent"], f["urgent_by"]), ("no", "ai"))

    def test_blocked_now_is_urgent(self):
        f = S._effective(self.ai("no", "yes"), None, "waiting")
        self.assertEqual((f["urgent"], f["urgent_by"], f["group"]), ("yes", "live", "ui"))

    def test_one_known_yes_files_under_it_and_asks_the_other(self):
        f = S._effective(self.ai("unsure", "yes"), None, None)
        self.assertEqual((f["group"], f["asks"]), ("i", ["urgent"]))

    def test_nothing_known_is_your_call(self):
        self.assertEqual(S._effective(self.ai("no", "unsure"), None, None)["group"], "ask")
        self.assertEqual(S._effective(self.ai("unsure", "unsure"), None, None)["group"], "ask")

    def test_untriaged_is_pending(self):
        self.assertEqual(S._effective(None, None, None)["group"], "pending")


class Scope(unittest.TestCase):
    def setUp(self):
        self.c = mem_db()
        self.now = time.time()

    def add(self, sid, last_msg_t, resolved_at_t=None, ai=None):
        self.c.execute("INSERT INTO session(session_id, title, last_msg, last_activity) VALUES(?,?,?,?)",
                       (sid, sid, iso(last_msg_t), iso(last_msg_t)))
        if resolved_at_t is not None:
            self.c.execute("INSERT INTO meta(session_id, resolved, resolved_at) VALUES(?,1,?)", (sid, iso(resolved_at_t)))
        if ai:
            self.c.execute("INSERT INTO ai_triage(session_id, urgent, important) VALUES(?,?,?)", (sid, ai[0], ai[1]))

    def test_unresolved_any_age_in(self):
        self.add("old-open", self.now - 90 * DAY)
        self.assertIn("old-open", S.triage_scope(self.c))

    def test_resolved_nothing_new_out(self):
        self.add("closed", self.now - 10 * DAY, resolved_at_t=self.now - 5 * DAY)
        self.assertNotIn("closed", S.triage_scope(self.c))

    def test_reopened_recently_in(self):
        self.add("back", self.now - DAY, resolved_at_t=self.now - 20 * DAY)
        sc = S.triage_scope(self.c)
        self.assertTrue(sc["back"][1])

    def test_old_brief_resume_never_seen_stays_resolved(self):
        self.add("sept", self.now - 60 * DAY, resolved_at_t=self.now - 100 * DAY, ai=("no", "yes"))
        self.assertNotIn("sept", S.triage_scope(self.c))

    def test_reopened_stays_past_window_while_important(self):
        self.add("zoho", self.now - DAY, resolved_at_t=self.now - 20 * DAY, ai=("no", "yes"))
        S.triage_scope(self.c, record=True)                     # the triage run sees it while recent
        self.c.execute("UPDATE session SET last_msg=? WHERE session_id='zoho'", (iso(self.now - 16 * DAY),))
        self.assertIn("zoho", S.triage_scope(self.c))           # quiet 16 days, still important: still shown

    def test_reopened_drops_past_window_once_not_important(self):
        self.add("done", self.now - DAY, resolved_at_t=self.now - 20 * DAY, ai=("no", "no"))
        S.triage_scope(self.c, record=True)
        self.c.execute("UPDATE session SET last_msg=? WHERE session_id='done'", (iso(self.now - 16 * DAY),))
        self.assertNotIn("done", S.triage_scope(self.c))

    def test_your_no_overrides_ai_yes_for_staying(self):
        self.add("x", self.now - DAY, resolved_at_t=self.now - 20 * DAY, ai=("yes", "yes"))
        S.triage_scope(self.c, record=True)
        self.c.execute("UPDATE session SET last_msg=? WHERE session_id='x'", (iso(self.now - 16 * DAY),))
        S.add_label(self.c, "x", urgent="no", important="no")
        self.assertNotIn("x", S.triage_scope(self.c))


if __name__ == "__main__":
    unittest.main()
