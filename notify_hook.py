#!/usr/bin/env python3
"""Claude Code Notification hook: instant desktop alert when a session is blocked on you
(permission prompt / question), unless you or the triager marked that session NOT important.

Reads the hook JSON on stdin, looks the session up read-only in the board DB, calls notify-send.
Always exits 0 and never prints, so it can't disturb the session."""
import json, os, sqlite3, subprocess, sys

DB = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
                  "claude-session-board", "board.db")
QUIET_TYPES = {"idle_prompt", "auth_success", "agent_completed"}   # "finished, your turn" is the board's job


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")[:200]


def main():
    try:
        ev = json.load(sys.stdin)
    except Exception:
        return
    ntype = ev.get("notification_type") or ""
    msg = ev.get("message") or ""
    if ntype in QUIET_TYPES or (not ntype and "waiting for your input" in msg.lower()):
        return
    sid = ev.get("session_id") or ""
    title, important, resolved = None, None, 0
    try:
        c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=2)
        r = c.execute("SELECT title FROM session WHERE session_id=?", (sid,)).fetchone()
        title = r[0] if r else None
        r = c.execute("SELECT important FROM label_log WHERE session_id=? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        important = r[0] if r else None
        if important is None:
            r = c.execute("SELECT important FROM ai_triage WHERE session_id=?", (sid,)).fetchone()
            important = r[0] if r else None
        r = c.execute("SELECT resolved FROM meta WHERE session_id=?", (sid,)).fetchone()
        resolved = r[0] if r else 0
        c.close()
    except Exception:
        pass
    if important == "no" or resolved:
        return
    title = title or os.path.basename(ev.get("cwd") or "") or "a Claude session"
    head = ("Important session needs you: " if important == "yes" else "Session needs you: ") + title
    subprocess.run(["notify-send", "-a", "Session Board", "-u", "critical" if important == "yes" else "normal",
                    "-i", "dialog-question", esc(head), esc(msg)], timeout=5, capture_output=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
