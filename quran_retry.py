#!/usr/bin/env python3
"""Retry a missed quran-bot slot ~1h after the scheduled run.

Run by cron at :05 of hours 3,9,15,21 SGT (one hour after the main slots
02,08,14,20 SGT). Silent (empty stdout) when the slot already posted
successfully; otherwise re-posts the missing platform(s) and reports it.

Platform split: all four slots (02, 08, 14, 20 SGT) post Threads only.
X posting was disabled on 2026-12-10.

Two safeguards learned the hard way:
  1. Threads success is verified against the Zernio API, not only the local
     state file. A run can create the post and then die on a read timeout,
     leaving no local record — blindly retrying would publish a duplicate.
  2. The slot is the most recent one within LOOKBACK, not strictly "hour - 1",
     so a delayed or catch-up fire still retries instead of silently skipping.

NOTE: the cron scheduler on this box interprets expressions in SGT (+08),
so all slot hours here are SGT.
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "quran_state.json")
ZERNIO_STATE = os.path.join(BASE, "zernio_state.json")
BOT = os.path.join(BASE, "quran_bot.py")

ZERNIO_URL = "https://zernio.com/api/v1/posts"
SGT = timezone(timedelta(hours=8))

# main slot hour (SGT) -> platforms that should have posted
# X posting is disabled as of 2026-12-10 — all four slots are Threads-only.
SLOTS = {2: ["threads"], 8: ["threads"], 14: ["threads"], 20: ["threads"]}

# how late a retry may still run for a slot (covers delayed/catch-up fires)
LOOKBACK = timedelta(hours=3)

# a post counts as landed in any of these states
LIVE_STATES = {"published", "pending", "processing", "publishing", "scheduled"}


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def resolve_slot(now):
    """Most recent slot start within LOOKBACK before now, else None."""
    best = None
    for hour in SLOTS:
        slot_start = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if slot_start <= now and (now - slot_start) <= LOOKBACK:
            if best is None or slot_start > best:
                best = slot_start
    return best


def _parse_iso_aware(value):
    """Parse an ISO-8601 string into a timezone-aware datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def zernio_threads_posts():
    """[(createdAt, post_id, status)] for the Threads account, or None if unavailable."""
    try:
        with open(ZERNIO_STATE) as f:
            st = json.load(f)
        key, acc = st["api_key"], st["account_id"]
    except (OSError, ValueError, KeyError):
        return None

    acc_q = urllib.parse.quote(str(acc), safe="")
    posts_out = []
    for page in (1, 2):
        url = (
            f"{ZERNIO_URL}?limit=100&page={page}"
            f"&platform=threads&accountId={acc_q}&sortBy=created-desc"
        )
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {key}", "User-Agent": "hermes-quran-bot/1.1"},
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.load(resp)
        except Exception:
            return None if not posts_out else posts_out
        posts = data.get("posts") or []
        if not posts:
            break
        for p in posts:
            for plat in p.get("platforms") or []:
                aid = plat.get("accountId")
                if isinstance(aid, dict):
                    aid = aid.get("_id")
                if plat.get("platform") != "threads" or aid != acc:
                    continue
                if (plat.get("status") or p.get("status")) not in LIVE_STATES:
                    continue
                dt = _parse_iso_aware(p.get("createdAt"))
                if dt is None:
                    continue
                posts_out.append((dt, p.get("_id"), plat.get("status") or p.get("status")))
        if len(posts) < 100:
            break
    return posts_out


def verify_threads_on_zernio(slot_start, state):
    """Verify whether Zernio shows a Threads post at/after slot_start.

    Returns True when a live post exists (and heals local state), False when
    Zernio responded cleanly with no matching post, or None when Zernio could
    not be queried (caller must NOT blindly retry on None).
    """
    posts = zernio_threads_posts()
    if posts is None:
        return None
    if not posts:
        return False
    hits = [p for p in posts if p[0] >= slot_start]
    if not hits:
        return False
    newest = max(hits, key=lambda p: p[0])
    have = _parse_iso_aware(state.get("threads_last_ok"))
    if have is None or have < newest[0]:
        state["threads_last_ok"] = newest[0].isoformat()
        state["threads_reconciled_from_zernio"] = newest[1]
        save_state(state)
        print(f"ℹ️  Threads slot {slot_start:%H:%M} already live on Zernio "
              f"(post {newest[1]}) — local state repaired, not reposting.")
    return True


def check_slot(slot_hour, st, slot_start):
    """Return (missing, unverified) platform lists for the given slot."""
    missing = []
    unverified = []
    for p in SLOTS[slot_hour]:
        last_dt = _parse_iso_aware(st.get(f"{p}_last_ok"))
        ok = last_dt is not None and last_dt >= slot_start
        if not ok and p == "threads":
            verified = verify_threads_on_zernio(slot_start, st)
            if verified is True:
                ok = True
            elif verified is None:
                unverified.append(p)
                continue
        if not ok:
            missing.append(p)
    return missing, unverified


def missing_platforms(slot_hour, st, slot_start):
    """Return platforms confirmed missing for the given slot (excluding unverified)."""
    missing, _ = check_slot(slot_hour, st, slot_start)
    return missing


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--slot", type=int, default=None,
                        help="force slot hour in SGT; default: most recent slot within 3h")
    parser.add_argument("--dry-run", action="store_true", help="report without posting")
    args = parser.parse_args()

    now = datetime.now(SGT)
    if args.slot is not None:
        slot_hour = args.slot
        if slot_hour not in SLOTS:
            print(f"❌ Unknown slot hour {slot_hour}; expected one of {sorted(SLOTS)} (SGT)")
            sys.exit(2)
        slot_start = now.replace(hour=slot_hour, minute=0, second=0, microsecond=0)
        if slot_start > now:
            slot_start -= timedelta(days=1)
    else:
        slot_start = resolve_slot(now)
        if slot_start is None:
            return  # no slot in the lookback window — nothing to do
        slot_hour = slot_start.hour

    st = load_state()
    missing, unverified = check_slot(slot_hour, st, slot_start)
    if unverified:
        print(f"⚠️  Cannot verify slot {slot_hour:02d}:00 SGT on {', '.join(unverified)} "
              f"— skipping retry for those platform(s) to avoid duplicates.")
    if not missing:
        if unverified:
            sys.exit(1)
        return  # silent: slot already posted

    platforms = ",".join(missing)
    # quran_bot.py --platforms accepts only "both" | "x" | "threads"
    platforms_arg = "both" if set(missing) == {"x", "threads"} else missing[0]
    if args.dry_run:
        print(f"[dry-run] slot {slot_hour:02d}:00 SGT missed platforms: {platforms} — would retry now")
        return

    cmd = [sys.executable, BOT, "--platforms", platforms_arg]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired:
        print(f"❌ Retry for slot {slot_hour:02d}:00 SGT timed out ({platforms})")
        sys.exit(1)
    if proc.returncode == 0:
        print(f"🔄 Retried missed slot {slot_hour:02d}:00 SGT ({platforms}):\n{proc.stdout.strip()}")
    else:
        print(f"❌ Retry for slot {slot_hour:02d}:00 SGT failed ({platforms}):\n"
              f"{proc.stdout.strip()}\n{proc.stderr.strip()}")
        sys.exit(1)
    if unverified:
        sys.exit(1)


if __name__ == "__main__":
    main()
