#!/usr/bin/env python3
"""Shared helpers for the Gmail auth batch (2026-12-06).

The C++ server sends mail in log mode when SMTP is not configured:
one JSON line per mail in <data-dir>/mail_log.txt. These helpers
read that file so tests can verify accounts and use reset links
without a real Gmail account. They are for the C++ server runs
only; the Python server has no mailer (501 stubs for the new
endpoints), so callers must gate the verify step on the C++ server.
"""
import json
import os
import re
import urllib.error
import urllib.request


def mail_body(data_dir, to, subject_part):
    """Body of the latest mail to `to` whose subject contains subject_part, or None."""
    path = os.path.join(data_dir, "mail_log.txt")
    if not os.path.exists(path):
        return None
    found = None
    with open(path) as f:
        for line in f:
            try:
                m = json.loads(line)
            except Exception:
                continue
            if m.get("to") == to and subject_part in m.get("subject", ""):
                found = m.get("body", "")
    return found


def mail_count(data_dir, to, subject_part):
    """How many mails to `to` (any recipient when to is None) match the subject part."""
    path = os.path.join(data_dir, "mail_log.txt")
    if not os.path.exists(path):
        return 0
    n = 0
    with open(path) as f:
        for line in f:
            try:
                m = json.loads(line)
            except Exception:
                continue
            if (to is None or m.get("to") == to) and subject_part in m.get("subject", ""):
                n += 1
    return n


def mail_token(data_dir, to, subject_part, param):
    """Token from the latest matching mail's link (?<param>=<64 hex chars>), or ''."""
    body = mail_body(data_dir, to, subject_part)
    if not body:
        return ""
    m = re.search(re.escape(param) + r"=([0-9a-f]{64})", body)
    return m.group(1) if m else ""


def _post(base, path, body):
    url = base.rstrip("/") + path
    data = json.dumps(body).encode()
    r = urllib.request.Request(url, data=data, method="POST")
    r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}


def verify_user(base, data_dir, username, email):
    """Verify a freshly registered user from the verification mail.
    Returns (True, '') on 200, else (False, reason)."""
    token = mail_token(data_dir, email, "Verify your email", "verify")
    if not token:
        return False, "no verification mail found"
    status, body = _post(base, "/api/auth/verify-email",
                         {"username": username, "token": token})
    if status != 200:
        return False, f"verify {status} {body}"
    return True, ""


def register_body(username, password, email=None):
    """Register payload with an email. The email is required by the
    C++ server since the Gmail batch; the Python server ignores the
    extra field, so the same payload works on both."""
    if email is None:
        email = f"{username}@example.com"
    return {"username": username, "password": password,
            "confirm_password": password, "email": email}
