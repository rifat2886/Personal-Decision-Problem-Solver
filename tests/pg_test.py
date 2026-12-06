#!/usr/bin/env python3
"""Postgres-mode tests for the C++ server (Route 2, Phase 1).

Runs the C++ server with DATABASE_URL pointing at a TEST database
only (never a production database), then checks, over HTTP:
  - /api/health storage=postgres, /api/info storage=postgres
  - register/login (first user ADMIN, second USER), wrong password 401
  - task/decision/transaction/savings/habit CRUD
  - per-user isolation: Bob cannot see Alice's task, PATCH/DELETE 404
  - legacy record visibility: sole-user sees legacy, hidden with 2 users
  - backup/restore, export txt+csv, daily-summary, error-log (empty)
  - CORS: allowed origin gets Access-Control-Allow-Origin + OPTIONS 204,
    disallowed origin gets no CORS header on API responses
  - 401 sweep: protected endpoints without a token return 401
  - fail-fast: a bad DATABASE_URL makes the server exit, not serve txt
  - AI history save verification (2.1/2.2, Postgres): baseline
    calls return a real history_id; after the ai_history table
    is dropped mid-run both endpoints answer 502, never a
    false 200

The test database is created fresh by the caller: pass
--database-url postgres://... (a test database you control).
The test drops and recreates the pdps tables first, so it must
NEVER be pointed at a database holding real data.

Usage:
    python3 tests/pg_test.py --server-cmd ./cpp_server --port 8190 \
        --database-url postgres://postgres@localhost:5432/pdps_test
    # The test server must be built with libpq (make cpp_server on
    # a machine with libpq-dev, or the Dockerfile build).
"""

import argparse
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error

from gmail_helper import mail_body, mail_count, mail_token, verify_user

CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def req(port, method, path, token=None, body=None, headers=None):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read().decode(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)


class MockGemini(http.server.BaseHTTPRequestHandler):
    # Minimal mock Gemini: every generateContent call gets the same
    # canned reply. No real Gemini API is ever called, and no real
    # API key is used anywhere (the server gets "test-key").
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        body = json.dumps({"candidates": [{"content": {"parts": [
            {"text": "Mocked AI reply."}]}, "finishReason": "STOP"}]}).encode()
        try:
            if self.path.startswith("/v1beta/"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server-cmd", default="./cpp_server")
    ap.add_argument("--port", type=int, default=8190)
    ap.add_argument("--database-url", required=True)
    ap.add_argument("--cors-origin", default="https://example.vercel.app")
    args = ap.parse_args()

    # Fresh schema: drop tables (test database only).
    import psycopg2
    conn = psycopg2.connect(args.database_url)
    conn.autocommit = True
    with conn.cursor() as cur:
        for t in ("study_plan_days", "study_plans", "ai_history", "daily_reports", "error_logs", "habit_log", "savings_goals",
                  "transactions", "tasks", "decisions_backup", "decisions", "users"):
            cur.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.close()

    env = dict(os.environ)
    env["DATABASE_URL"] = args.database_url
    env["CORS_ORIGINS"] = args.cors_origin
    # Gmail batch (2026-12-06): the server writes mail_log.txt
    # (log mode) into its data dir, so the pg server gets a temp
    # data dir instead of the repo root — the Gmail checks below
    # read the verification/reset links from it.
    tmp = tempfile.mkdtemp(prefix="pdps-pg-test-")
    ai_tmp = None
    proc = subprocess.Popen([args.server_cmd, "--port", str(args.port),
                             "--data-dir", tmp],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(100):
            time.sleep(0.2)
            try:
                s, _, _ = req(args.port, "GET", "/api/health")
                if s == 200:
                    break
            except Exception:
                pass
        else:
            check("server starts in postgres mode", False, "no /api/health in 20s")
            return 1

        s, b, _ = req(args.port, "GET", "/api/health")
        check("health storage=postgres", s == 200 and json.loads(b).get("storage") == "postgres", b)
        s, b, _ = req(args.port, "GET", "/api/info")
        check("info unauthenticated is 401 (health is the public check)", s == 401, b)

        # Register Alice (first = ADMIN), Bob (USER)
        # Gmail batch (2026-12-06): registration takes an email
        # and login stays blocked until the verification link is
        # clicked — verify from the mail log (log mode) first.
        s, b, _ = req(args.port, "POST", "/api/register", body={"username": "alice", "password": "Alice1234", "email": "alice@example.com"})
        check("register alice", s == 201 and json.loads(b).get("role") == "ADMIN", b)
        ok, why = verify_user(f"http://127.0.0.1:{args.port}", tmp, "alice", "alice@example.com")
        check("verify alice", ok, why)
        s, b, _ = req(args.port, "POST", "/api/register", body={"username": "bob", "password": "Bob12345", "email": "bob@example.com"})
        check("register bob", s == 201 and json.loads(b).get("role") == "USER", b)
        ok, why = verify_user(f"http://127.0.0.1:{args.port}", tmp, "bob", "bob@example.com")
        check("verify bob", ok, why)
        s, b, _ = req(args.port, "POST", "/api/login", body={"username": "alice", "password": "wrongpass1"})
        check("wrong password 401", s == 401, b)
        s, b, _ = req(args.port, "POST", "/api/login", body={"username": "alice", "password": "Alice1234"})
        tok_a = json.loads(b).get("token") if s == 200 else None
        check("login alice", s == 200 and bool(tok_a), b)
        s, b, _ = req(args.port, "POST", "/api/login", body={"username": "bob", "password": "Bob12345"})
        tok_b = json.loads(b).get("token") if s == 200 else None
        check("login bob", s == 200 and bool(tok_b), b)

        # Gmail auth (2026-12-06, Postgres mode): registration
        # with email verification, the login gate, forgot +
        # reset (expiry set straight in SQL), and the
        # task-complete mail — all against the real users table.
        def pg_exec(sql, params=()):
            conn = psycopg2.connect(args.database_url)
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(sql, params)
                row = cur.fetchone() if cur.description else None
            conn.close()
            return row
        s, b, _ = req(args.port, "POST", "/api/register",
                      body={"username": "pguser", "password": "PgPass123",
                            "email": "pguser@example.com"})
        check("pg gmail register 201", s == 201, b)
        check("pg gmail verification mail sent",
              mail_body(tmp, "pguser@example.com", "Verify your email") is not None)
        s, b, _ = req(args.port, "POST", "/api/register",
                      body={"username": "pguser2", "password": "PgPass123",
                            "email": "pguser@example.com"})
        check("pg gmail duplicate email 409", s == 409, b)
        s, b, _ = req(args.port, "POST", "/api/login",
                      body={"username": "pguser", "password": "PgPass123"})
        check("pg gmail login before verify 403",
              s == 403 and json.loads(b).get("code") == "email_not_verified", b)
        ok, why = verify_user(f"http://127.0.0.1:{args.port}", tmp,
                              "pguser", "pguser@example.com")
        check("pg gmail verify", ok, why)
        row = pg_exec("SELECT email_verified FROM users WHERE username='pguser'")
        check("pg gmail users.email_verified is 1 in the DB",
              row is not None and row[0] == 1, str(row))
        s, b, _ = req(args.port, "POST", "/api/login",
                      body={"username": "pguser", "password": "PgPass123"})
        tok_pg = json.loads(b).get("token") if s == 200 else None
        check("pg gmail login after verify 200", s == 200 and bool(tok_pg), b)
        s, b, _ = req(args.port, "POST", "/api/auth/forgot-password",
                      body={"email": "nobody@example.com"})
        check("pg gmail forgot unknown 200", s == 200, b)
        s, b, _ = req(args.port, "POST", "/api/auth/forgot-password",
                      body={"email": "pguser@example.com"})
        check("pg gmail forgot known 200", s == 200, b)
        reset_tok = mail_token(tmp, "pguser@example.com", "Reset your password", "reset")
        check("pg gmail reset token in mail", bool(reset_tok))
        s, b, _ = req(args.port, "POST", "/api/auth/reset-password",
                      body={"email": "pguser@example.com", "token": "0" * 64,
                            "new_password": "PgNew1234"})
        check("pg gmail reset wrong token 400", s == 400, b)
        s, b, _ = req(args.port, "POST", "/api/auth/reset-password",
                      body={"email": "pguser@example.com", "token": reset_tok,
                            "new_password": "PgNew1234"})
        check("pg gmail reset correct token 200", s == 200, b)
        s, b, _ = req(args.port, "POST", "/api/login",
                      body={"username": "pguser", "password": "PgNew1234"})
        tok_pg = json.loads(b).get("token") if s == 200 else tok_pg
        check("pg gmail login new password 200", s == 200 and bool(tok_pg), b)
        # Expired reset token: a fresh link, then the expiry is
        # pushed into the past directly in SQL.
        s, b, _ = req(args.port, "POST", "/api/auth/forgot-password",
                      body={"email": "pguser@example.com"})
        check("pg gmail forgot again 200", s == 200, b)
        reset_tok2 = mail_token(tmp, "pguser@example.com", "Reset your password", "reset")
        pg_exec("UPDATE users SET password_reset_expires = 1 WHERE username='pguser'")
        s, b, _ = req(args.port, "POST", "/api/auth/reset-password",
                      body={"email": "pguser@example.com", "token": reset_tok2,
                            "new_password": "PgNew1234"})
        check("pg gmail reset expired token 400", s == 400, b)
        # Task-complete mail in pg mode: once per transition.
        s, b, _ = req(args.port, "POST", "/api/tasks", token=tok_pg,
                      body={"title": "PgGmailTask", "urgency": 8, "importance": 8,
                            "deadline": "2026-12-10"})
        pg_task = json.loads(b).get("id") if s in (200, 201) else None
        check("pg gmail task create", s in (200, 201) and bool(pg_task), b)
        if pg_task is not None:
            s, b, _ = req(args.port, "PATCH", f"/api/tasks/{pg_task}", token=tok_pg,
                          body={"status": "Completed"})
            check("pg gmail task Completed mails once", s == 200 and
                  mail_count(tmp, "pguser@example.com", "Task completed") == 1, b)
            s, b, _ = req(args.port, "PATCH", f"/api/tasks/{pg_task}", token=tok_pg,
                          body={"status": "Completed"})
            check("pg gmail task Completed again no new mail", s == 200 and
                  mail_count(tmp, "pguser@example.com", "Task completed") == 1, b)
        # Remove the extra user (and their task): the
        # legacy-visibility check later in this file needs exactly
        # the two users registered above (alice, bob).
        pg_exec("DELETE FROM tasks WHERE owner='pguser'")
        pg_exec("DELETE FROM users WHERE username='pguser'")
        s, b, _ = req(args.port, "GET", "/api/me", token=tok_a)
        check("me alice", s == 200 and json.loads(b).get("username") == "alice", b)
        s, b, _ = req(args.port, "GET", "/api/info", token=tok_a)
        check("info storage=postgres", s == 200 and json.loads(b).get("storage") == "postgres", b)

        # Alice task, decision, transaction, savings, habit
        s, b, _ = req(args.port, "POST", "/api/tasks", token=tok_a,
                      body={"title": "AliceSecretTask", "urgency": 8, "importance": 9, "deadline": "2026-11-20"})
        task_id = json.loads(b).get("id") if s == 201 else None
        check("alice task create", s == 201 and bool(task_id), b)
        s, b, _ = req(args.port, "POST", "/api/decisions", token=tok_a,
                      body={"type": "Daily", "priority": 42, "title": "AliceDecision"})
        check("alice decision create", s == 201, b)
        s, b, _ = req(args.port, "POST", "/api/transactions", token=tok_a,
                      body={"date": "2026-11-05", "type": "income", "category": "Salary", "amount": 5000, "note": "Nov"})
        check("alice transaction create", s == 201, b)
        s, b, _ = req(args.port, "POST", "/api/savings", token=tok_a, body={"name": "Trip", "target": 10000})
        check("alice savings create", s == 201, b)
        s, b, _ = req(args.port, "POST", "/api/habits", token=tok_a, body={"habit": "Reading", "date": "2026-11-05"})
        check("alice habit mark", s == 201, b)

        # Per-user isolation
        s, b, _ = req(args.port, "GET", "/api/tasks", token=tok_b)
        check("bob cannot see alice task", s == 200 and "AliceSecretTask" not in b, b)
        s, b, _ = req(args.port, "PATCH", "/api/tasks/" + str(task_id), token=tok_b, body={"status": "Completed"})
        check("bob patch alice task 404", s == 404, b)
        s, b, _ = req(args.port, "DELETE", "/api/tasks/" + str(task_id), token=tok_b)
        check("bob delete alice task 404", s == 404, b)
        s, b, _ = req(args.port, "GET", "/api/tasks", token=tok_a)
        check("alice still sees her task", s == 200 and "AliceSecretTask" in b, b)
        s, b, _ = req(args.port, "GET", "/api/decisions", token=tok_b)
        check("bob cannot see alice decision", s == 200 and "AliceDecision" not in b, b)
        s, b, _ = req(args.port, "GET", "/api/transactions", token=tok_b)
        check("bob cannot see alice transaction", s == 200 and "Salary" not in b, b)

        # Edit transactions + savings goals (PATCH, Postgres mode).
        s, b, _ = req(args.port, "GET", "/api/transactions", token=tok_a)
        txs = json.loads(b) if s == 200 else []
        alice_tx = next((x for x in txs if x.get("category") == "Salary"), None)
        check("pg tx GET includes id", alice_tx is not None and isinstance(alice_tx.get("id"), int), b)
        tx_id = alice_tx.get("id") if alice_tx else 0
        s, b, _ = req(args.port, "PATCH", f"/api/transactions/{tx_id}", token=tok_a,
                      body={"category": "EditedSalary", "amount": 6000})
        check("pg tx PATCH", s == 200 and json.loads(b).get("category") == "EditedSalary"
              and json.loads(b).get("amount") == 6000, b)
        s, b, _ = req(args.port, "PATCH", f"/api/transactions/{tx_id}", token=tok_a,
                      body={"amount": -5})
        check("pg tx PATCH negative 400", s == 400, b)
        s, b, _ = req(args.port, "PATCH", "/api/transactions/99999", token=tok_a, body={"amount": 1})
        check("pg tx PATCH missing 404", s == 404, b)
        s, b, _ = req(args.port, "PATCH", f"/api/transactions/{tx_id}", token=tok_b, body={"amount": 1})
        check("pg tx PATCH cross-user 404", s == 404, b)
        s, b, _ = req(args.port, "GET", "/api/transactions", token=tok_a)
        txs2 = json.loads(b) if s == 200 else []
        check("pg tx PATCH victim untouched",
              any(x.get("id") == tx_id and x.get("amount") == 6000 for x in txs2), b)
        s, b, _ = req(args.port, "GET", "/api/savings", token=tok_a)
        goals = json.loads(b) if s == 200 else []
        trip = next((x for x in goals if x.get("name") == "Trip"), None)
        check("pg goal GET includes id", trip is not None and isinstance(trip.get("id"), int), b)
        goal_id = trip.get("id") if trip else 0
        s, b, _ = req(args.port, "PATCH", f"/api/savings/{goal_id}", token=tok_a,
                      body={"target": 12000, "saved": 2000})
        check("pg goal PATCH", s == 200 and json.loads(b).get("target") == 12000
              and json.loads(b).get("saved") == 2000, b)
        s, b, _ = req(args.port, "PATCH", f"/api/savings/{goal_id}", token=tok_a,
                      body={"saved": -1})
        check("pg goal PATCH negative 400", s == 400, b)
        s, b, _ = req(args.port, "PATCH", "/api/savings/99999", token=tok_a, body={"target": 1})
        check("pg goal PATCH missing 404", s == 404, b)
        s, b, _ = req(args.port, "PATCH", f"/api/savings/{goal_id}", token=tok_b, body={"target": 1})
        check("pg goal PATCH cross-user 404", s == 404, b)
        s, b, _ = req(args.port, "GET", "/api/savings", token=tok_a)
        goals2 = json.loads(b) if s == 200 else []
        check("pg goal PATCH victim untouched",
              any(x.get("id") == goal_id and x.get("target") == 12000 for x in goals2), b)

        # Study Planner upgrade (Postgres mode): saved plans, countdown,
        # Smart Revision, per-user isolation, delete. Tables are created
        # by the server's pgInit (CREATE TABLE IF NOT EXISTS).
        import datetime as _dt
        _today = _dt.date.today()
        _exam5 = (_today + _dt.timedelta(days=5)).isoformat()
        s, b, _ = req(args.port, "POST", "/api/study-plans", token=tok_a,
                      body={"subject": "PgMaths", "days": 3, "hours": 2})
        pg_plan = json.loads(b).get("id") if s == 201 else None
        pg_day1 = json.loads(b)["schedule"][0]["id"] if s == 201 else None
        check("pg study plan create", s == 201 and bool(pg_plan)
              and json.loads(b).get("totalDays") == 3, b)
        conn_sp = psycopg2.connect(args.database_url)
        conn_sp.autocommit = True
        with conn_sp.cursor() as cur:
            cur.execute("SELECT to_regclass('public.study_plans'), to_regclass('public.study_plan_days')")
            reg = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM study_plans WHERE owner='alice'")
            n_plans = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM study_plan_days WHERE plan_id=%s", (pg_plan,))
            n_days = cur.fetchone()[0]
        conn_sp.close()
        check("pg study plan tables exist", reg[0] is not None and reg[1] is not None, str(reg))
        check("pg study plan rows in db", n_plans == 1 and n_days == 3, f"plans={n_plans} days={n_days}")
        s, b, _ = req(args.port, "POST", "/api/study-plans", token=tok_a,
                      body={"subject": "PgPhysics", "hours": 3, "examDate": _exam5,
                            "topics": ["Waves", "Thermo"]})
        pg_countdown = json.loads(b).get("id") if s == 201 else None
        check("pg study plan countdown", s == 201 and json.loads(b).get("days") == 5
              and json.loads(b).get("examDate") == _exam5, b)
        s, b, _ = req(args.port, "PATCH", f"/api/study-plans/{pg_plan}/days/{pg_day1}", token=tok_a,
                      body={"done": True})
        check("pg study plan tick day", s == 200 and json.loads(b).get("day", {}).get("done") is True, b)
        s, b, _ = req(args.port, "GET", f"/api/study-plans/{pg_plan}", token=tok_a)
        pg_sched = json.loads(b).get("schedule", []) if s == 200 else []
        check("pg study plan tick creates revisions", s == 200
              and len([d for d in pg_sched if d.get("kind") == "revision"]) == 3
              and json.loads(b).get("doneDays") == 1, b)
        s, b, _ = req(args.port, "GET", "/api/study-plans", token=tok_b)
        check("pg bob cannot see alice plan", s == 200 and "PgMaths" not in b, b)
        s, b, _ = req(args.port, "GET", f"/api/study-plans/{pg_plan}", token=tok_b)
        check("pg bob get alice plan 404", s == 404, b)
        s, b, _ = req(args.port, "PATCH", f"/api/study-plans/{pg_plan}/days/{pg_day1}", token=tok_b,
                      body={"done": True})
        check("pg bob patch alice plan day 404", s == 404, b)
        s, b, _ = req(args.port, "DELETE", f"/api/study-plans/{pg_countdown}", token=tok_a)
        check("pg study plan delete", s == 200 and json.loads(b).get("id") == pg_countdown, b)
        conn_sp = psycopg2.connect(args.database_url)
        conn_sp.autocommit = True
        with conn_sp.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM study_plan_days WHERE plan_id=%s", (pg_countdown,))
            n_left = cur.fetchone()[0]
        conn_sp.close()
        check("pg study plan delete removes days", n_left == 0, f"days left={n_left}")

        # AI history (Phase 2.1, Postgres): the server's pgInit must
        # have created the table; owner is NOT NULL (no legacy rows);
        # reads/writes are owner-filtered. Rows are inserted directly
        # in SQL here (the Gemini-call path is covered by
        # tests/ai_endpoints_test.py in txt mode).
        conn_h = psycopg2.connect(args.database_url)
        conn_h.autocommit = True
        with conn_h.cursor() as cur:
            cur.execute("SELECT to_regclass('public.ai_history')")
            check("ai_history table exists", cur.fetchone()[0] is not None)
            try:
                cur.execute("INSERT INTO ai_history (owner, feature, prompt, response, created_at) VALUES (NULL,'daily-decision','x','y','2026-11-08 00:00:00')")
                check("ai_history owner NOT NULL enforced", False, "NULL owner insert succeeded")
            except Exception:
                check("ai_history owner NOT NULL enforced", True)
            cur.execute("INSERT INTO ai_history (owner, feature, prompt, response, created_at) VALUES ('alice','daily-decision','AlicePrompt','AliceReply','2026-11-08 10:00:00') RETURNING id")
            alice_hist_id = cur.fetchone()[0]
            cur.execute("INSERT INTO ai_history (owner, feature, prompt, response, created_at) VALUES ('bob','daily-decision','BobPrompt','BobReply','2026-11-08 10:01:00') RETURNING id")
            bob_hist_id = cur.fetchone()[0]
        conn_h.close()
        s, b, _ = req(args.port, "GET", "/api/ai/history", token=tok_a)
        check("pg alice history only hers",
              s == 200 and "AlicePrompt" in b and "BobPrompt" not in b, b)
        s, b, _ = req(args.port, "GET", "/api/ai/history", token=tok_b)
        check("pg bob history only his",
              s == 200 and "BobPrompt" in b and "AlicePrompt" not in b, b)
        s, b, _ = req(args.port, "GET", "/api/ai/history")
        check("pg ai history without token 401", s == 401, str(s))
        s, b, _ = req(args.port, "DELETE", f"/api/ai/history/{alice_hist_id}", token=tok_b)
        check("pg bob delete alice history 404", s == 404, str(s))
        conn_h = psycopg2.connect(args.database_url)
        conn_h.autocommit = True
        with conn_h.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM ai_history WHERE id=%s", (alice_hist_id,))
            check("pg alice history row still in DB", cur.fetchone()[0] == 1)
        conn_h.close()
        s, b, _ = req(args.port, "DELETE", f"/api/ai/history/{alice_hist_id}", token=tok_a)
        check("pg alice delete own history 200",
              s == 200 and json.loads(b).get("deleted") is True, b)
        conn_h = psycopg2.connect(args.database_url)
        conn_h.autocommit = True
        with conn_h.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM ai_history WHERE id=%s", (alice_hist_id,))
            check("pg alice history row gone from DB", cur.fetchone()[0] == 0)
            cur.execute("SELECT COUNT(*) FROM ai_history WHERE id=%s", (bob_hist_id,))
            check("pg bob history row untouched", cur.fetchone()[0] == 1)
        conn_h.close()

        # AI history save verification (Phase 2.1/2.2, Postgres):
        # daily-decision and task-analyzer verify the saved row
        # (read-back) before returning 200. Baseline calls return
        # a real history_id and the entry is persisted; after the
        # ai_history table is dropped mid-run, both endpoints
        # answer 502 with no history_id instead of a false 200.
        # The table is recreated after so the test database is
        # left tidy. A second server instance (same DATABASE_URL,
        # mock Gemini) is used because the main instance runs
        # without a Gemini key.
        mock = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockGemini)
        mock_port = mock.server_address[1]
        threading.Thread(target=mock.serve_forever, daemon=True).start()
        ai_env = dict(os.environ)
        ai_env["DATABASE_URL"] = args.database_url
        ai_env["GEMINI_API_KEY"] = "test-key"
        ai_env["GEMINI_API_BASE_URL"] = f"http://127.0.0.1:{mock_port}/v1beta"
        ai_port = args.port + 2
        ai_tmp = tempfile.mkdtemp(prefix="pdps-pg-ai-test-")
        ai_proc = subprocess.Popen([args.server_cmd, "--port", str(ai_port),
                                    "--data-dir", ai_tmp],
                                   env=ai_env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
        try:
            ai_up = False
            for _ in range(100):
                time.sleep(0.2)
                try:
                    s, _, _ = req(ai_port, "GET", "/api/health")
                    if s == 200:
                        ai_up = True
                        break
                except Exception:
                    pass
            check("pg ai server starts", ai_up)
            if ai_up:
                s, b, _ = req(ai_port, "POST", "/api/register",
                              body={"username": "carol", "password": "Carol1234",
                                    "email": "carol@example.com"})
                check("pg ai register carol", s == 201, b)
                ok, why = verify_user(f"http://127.0.0.1:{ai_port}", ai_tmp,
                                      "carol", "carol@example.com")
                check("pg ai verify carol", ok, why)
                s, b, _ = req(ai_port, "POST", "/api/login",
                              body={"username": "carol", "password": "Carol1234"})
                tok_c = json.loads(b).get("token") if s == 200 else None
                check("pg ai login carol", s == 200 and bool(tok_c), b)
                s, b, _ = req(ai_port, "POST", "/api/ai/daily-decision",
                              token=tok_c, body={"input": "Should I study now?"})
                dd = json.loads(b) if s == 200 else {}
                dd_id = dd.get("history_id")
                check("pg daily-decision baseline 200", s == 200, b)
                check("pg daily-decision history_id is a real id",
                      isinstance(dd_id, int) and dd_id > 0, b)
                s, b, _ = req(ai_port, "GET", "/api/ai/history", token=tok_c)
                hist = json.loads(b).get("history", []) if s == 200 else []
                check("pg daily-decision entry persisted",
                      any(h.get("id") == dd_id and h.get("feature") == "daily-decision"
                          for h in hist), b)
                s, b, _ = req(ai_port, "POST", "/api/ai/task-analyzer",
                              token=tok_c, body={"description": "Finish the report"})
                ta = json.loads(b) if s == 200 else {}
                ta_id = ta.get("history_id")
                check("pg task-analyzer baseline 200", s == 200, b)
                check("pg task-analyzer history_id is a real id",
                      isinstance(ta_id, int) and ta_id > 0 and ta_id != dd_id, b)
                s, b, _ = req(ai_port, "GET", "/api/ai/history", token=tok_c)
                hist = json.loads(b).get("history", []) if s == 200 else []
                check("pg task-analyzer entry persisted",
                      any(h.get("id") == ta_id and h.get("feature") == "task-analyzer"
                          for h in hist), b)
                conn_d = psycopg2.connect(args.database_url)
                conn_d.autocommit = True
                with conn_d.cursor() as cur:
                    cur.execute("DROP TABLE ai_history CASCADE")
                conn_d.close()
                s, b, _ = req(ai_port, "POST", "/api/ai/daily-decision",
                              token=tok_c, body={"input": "After the drop"})
                check("pg daily-decision save-failure 502",
                      s == 502 and json.loads(b).get("error") == "AI request failed", b)
                check("pg daily-decision save-failure reply has no history_id",
                      "history_id" not in json.loads(b), b)
                s, b, _ = req(ai_port, "POST", "/api/ai/task-analyzer",
                              token=tok_c, body={"description": "After the drop"})
                check("pg task-analyzer save-failure 502",
                      s == 502 and json.loads(b).get("error") == "AI request failed", b)
                check("pg task-analyzer save-failure reply has no history_id",
                      "history_id" not in json.loads(b), b)
                s, b, _ = req(ai_port, "GET", "/api/ai/history", token=tok_c)
                check("pg save-failure history is empty",
                      s == 200 and json.loads(b).get("history") == [], b)
                conn_r = psycopg2.connect(args.database_url)
                conn_r.autocommit = True
                with conn_r.cursor() as cur:
                    cur.execute("""CREATE TABLE ai_history (
                        id SERIAL PRIMARY KEY, owner TEXT NOT NULL,
                        feature TEXT NOT NULL, prompt TEXT NOT NULL,
                        response TEXT NOT NULL, created_at TEXT NOT NULL)""")
                conn_r.close()
                # Remove the extra user: the legacy-visibility
                # check later in this file needs exactly the two
                # users registered above (alice, bob).
                conn_u = psycopg2.connect(args.database_url)
                conn_u.autocommit = True
                with conn_u.cursor() as cur:
                    cur.execute("DELETE FROM users WHERE username='carol'")
                conn_u.close()
        finally:
            ai_proc.terminate()
            try:
                ai_proc.wait(timeout=5)
            except Exception:
                ai_proc.kill()
            try:
                mock.shutdown()
                mock.server_close()
            except Exception:
                pass

        # Backup / restore / export / daily-summary
        s, b, _ = req(args.port, "POST", "/api/backup", token=tok_a, body={})
        check("backup", s == 200 and json.loads(b).get("backedUp") == 1, b)
        s, b, _ = req(args.port, "POST", "/api/decisions", token=tok_a,
                      body={"type": "Daily", "priority": 10, "title": "TempDecision"})
        # Restore now requires explicit confirmation (per-user redesign).
        s, b, _ = req(args.port, "POST", "/api/restore", token=tok_a, body={"confirm": True})
        check("restore", s == 200 and json.loads(b).get("restored") == 1, b)
        s, b, _ = req(args.port, "GET", "/api/decisions", token=tok_a)
        check("after restore only backed-up decision", s == 200 and "AliceDecision" in b and "TempDecision" not in b, b)
        s, b, _ = req(args.port, "GET", "/api/export?format=txt", token=tok_a)
        check("export txt", s == 200 and "Salary" in b, b)
        s, b, _ = req(args.port, "GET", "/api/export?format=csv", token=tok_a)
        check("export csv", s == 200 and "Salary" in b, b)
        s, b, _ = req(args.port, "POST", "/api/daily-summary", token=tok_a,
                      body={"income": 5000, "expenses": 1000, "habitsCompleted": 1, "habitsPlanned": 2})
        check("daily-summary", s == 200, b)
        s, b, _ = req(args.port, "GET", "/api/error-log", token=tok_a)
        check("error-log empty list", s == 200 and b.strip() == "[]", b)

        # CORS
        s, b, h = req(args.port, "GET", "/api/me", token=tok_a, headers={"Origin": args.cors_origin})
        aca = h.get("Access-Control-Allow-Origin") or h.get("access-control-allow-origin")
        check("cors allowed origin header", s == 200 and aca == args.cors_origin, str(h))
        s, b, h = req(args.port, "OPTIONS", "/api/me", headers={"Origin": args.cors_origin, "Access-Control-Request-Method": "GET"})
        check("cors preflight 204", s == 204, str(s))
        s, b, h = req(args.port, "GET", "/api/me", token=tok_a, headers={"Origin": "https://evil.example"})
        aca = h.get("Access-Control-Allow-Origin") or h.get("access-control-allow-origin")
        check("cors disallowed origin no header", s == 200 and not aca, str(h))

        # 401 sweep
        for path in ("/api/overview", "/api/tasks", "/api/decisions", "/api/transactions",
                     "/api/savings", "/api/habits", "/api/reports?month=2026-11", "/api/users"):
            s, _, _ = req(args.port, "GET", path)
            check(f"401 without token {path}", s == 401, str(s))

        # Legacy: insert a NULL-owner decision directly in SQL, check visibility.
        # With 2 users it must be hidden from both; after deleting bob it is
        # visible to sole user alice (mirrors txt legacy rule).
        conn2 = psycopg2.connect(args.database_url)
        conn2.autocommit = True
        with conn2.cursor() as cur:
            cur.execute("INSERT INTO decisions (record_date, type, priority, title, owner) VALUES ('2026-11-01','Daily',5,'LegacyDecision',NULL)")
        conn2.close()
        s, b, _ = req(args.port, "GET", "/api/decisions", token=tok_a)
        check("legacy hidden with 2 users", s == 200 and "LegacyDecision" not in b, b)
        # Delete bob directly in SQL (test-only), then legacy must appear for alice.
        conn3 = psycopg2.connect(args.database_url)
        conn3.autocommit = True
        with conn3.cursor() as cur:
            cur.execute("DELETE FROM users WHERE username='bob'")
        conn3.close()
        s, b, _ = req(args.port, "GET", "/api/decisions", token=tok_a)
        check("legacy visible to sole user", s == 200 and "LegacyDecision" in b, b)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    # Fail-fast: bad DATABASE_URL must exit, not serve txt.
    bad_env = dict(os.environ)
    bad_env["DATABASE_URL"] = "postgres://127.0.0.1:1/nonexistent"
    bad = subprocess.run([args.server_cmd, "--port", str(args.port + 1)],
                         env=bad_env, capture_output=True, text=True, timeout=20)
    check("fail-fast on bad DATABASE_URL", bad.returncode != 0, f"rc={bad.returncode}")

    shutil.rmtree(tmp, ignore_errors=True)
    if ai_tmp:
        shutil.rmtree(ai_tmp, ignore_errors=True)

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} pg checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
