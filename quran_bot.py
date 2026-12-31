#!/usr/bin/env python3
"""Quran ayat bot — posts a curated ayah to Threads (@dailyquranic.verses via
Zernio API). X (@DailyQuranTweet) posting is DISABLED as of 2026-12-10 — the
code path is kept intact; use --platforms x or --platforms both to re-enable.

Verses come from the hand-reviewed whitelist in data/quran_pool.json (every
verse fits a single post on both platforms: no truncation, no threading). The
live alquran.cloud API is only a fallback when the pool file is missing.

Each platform is posted independently: an X failure never blocks Threads and
vice versa. Exit code 1 if any platform that should have posted failed.

X:    single tweet when verse fits 280 chars; else a reply-thread (no truncation).
Threads: single post when verse fits 500 chars; else a thread sequence via
Zernio threadItems (root + replies, no truncation).

Both platforms are optional:
  - X runs when the `xurl` CLI is installed and authenticated.
  - Threads runs when zernio_state.json exists with an api_key + account_id.
"""
import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone

API_URL = "https://api.alquran.cloud/v1/ayah/random/editions/quran-uthmani,en.sahih"
XURL = "/usr/local/bin/xurl"
ZERNIO_URL = "https://zernio.com/api/v1/posts"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ZERNIO_STATE = os.path.join(BASE_DIR, "zernio_state.json")
STATE_FILE = os.path.join(BASE_DIR, "quran_state.json")
POOL_FILE = os.path.join(BASE_DIR, "data", "quran_pool.json")
MANIFEST_FILE = os.path.join(BASE_DIR, "data", "quran_pool.manifest.json")
POSTED_LOG = os.path.join(BASE_DIR, "quran_posted.json")
INVISIBLES = "\ufeff\u200b\u200c\u200d"
THREADS_HANDLE = os.environ.get("THREADS_HANDLE", "dailyquranic.verses").lstrip("@")


def record_success(platform):
    """Record that a platform posted successfully (read by the retry cron)."""
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st[f"{platform}_last_ok"] = datetime.now(timezone.utc).isoformat()
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATE_FILE)

MAX_TWEET = 280
THREADS_MAX = 500
CHUNK_MAX = 264  # per-tweet content budget in a thread (leaves room for "…")
MAX_TRIES = 6


def fetch_ayah():
    req = urllib.request.Request(API_URL, headers={"User-Agent": "hermes-quran-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def extract(data):
    editions = data.get("data", [])
    if len(editions) < 2:
        raise RuntimeError("API returned fewer than 2 editions")
    arabic = editions[0]["text"]
    translation = editions[1]["text"]
    surah = editions[0]["surah"]
    return {
        "arabic": arabic,
        "translation": translation,
        "surah_name": surah["englishName"],
        "surah_num": surah["number"],
        "ayah_num": editions[0]["numberInSurah"],
    }


def build_full(ayah):
    ref = f"— {ayah['surah_name']} {ayah['surah_num']}:{ayah['ayah_num']}"
    return f"{ayah['arabic']}\n\n{ayah['translation']}\n\n{ref}", ref


def x_weighted_len(text):
    """Approximate X (twitter-text v3) weighted character length without mutating text.

    Code points in U+0000..U+10FF, U+2000..U+200D, U+2010..U+201F, U+2032..U+2037
    have weight 1; all others (e.g. 'ḥ' U+1E25, 'ṣ' U+1E63, '…' U+2026, emoji) have weight 2.
    """
    total = 0
    for ch in text:
        cp = ord(ch)
        if cp <= 0x10FF or 0x2000 <= cp <= 0x200D or 0x2010 <= cp <= 0x201F or 0x2032 <= cp <= 0x2037:
            total += 1
        else:
            total += 2
    return total


def chunk_text(text, max_len=CHUNK_MAX, len_fn=len):
    """Split text at whitespace into chunks each <= max_len (measured by len_fn)."""
    words = text.split()
    chunks, cur = [], ""
    for w in words:
        if not cur:
            cur = w
        elif len_fn(cur + " " + w) <= max_len:
            cur += " " + w
        else:
            chunks.append(cur)
            cur = w
    if cur:
        chunks.append(cur)
    return chunks


# ----------------------------- X -----------------------------

def xurl_cmd(args):
    proc = subprocess.run([XURL] + args, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"xurl {' '.join(args[:2])} failed: {proc.stdout} {proc.stderr}")
    return proc.stdout


def get_tweet_id(result):
    tid = json.loads(result).get("data", {}).get("id")
    if not tid:
        # never report success without a real tweet id — the retry watchdog
        # keys off record_success(), so a silent "?" would mask a failure.
        raise RuntimeError(f"X returned no tweet id: {str(result)[:200]}")
    return tid


# ---------------------- integrity gate ----------------------

def verse_digest(arabic, translation):
    """sha256 over exactly the bytes that get published."""
    return hashlib.sha256(f"{arabic}\n\n{translation}".encode("utf-8")).hexdigest()


def load_manifest_entries():
    """{verse_key: entry_dict} from the certified manifest, or None if unusable."""
    try:
        with open(MANIFEST_FILE) as f:
            manifest = json.load(f)
        entries = {v["key"]: v for v in manifest["verses"] if v.get("key") and v.get("digest")}
        return entries or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_manifest_digests():
    """{verse_key: sha256} from the certified manifest, or None if unusable."""
    entries = load_manifest_entries()
    if entries is None:
        return None
    return {k: v["digest"] for k, v in entries.items()}


def verify_verse_integrity(ayah):
    """FAIL CLOSED. These are the words of Allah: publish only certified bytes.

    Raises unless the verse's exact Arabic + translation match the sha256
    recorded by verify_quran_pool.py against an independent source (and its
    surah_name matches the manifest entry when present). A missing manifest,
    an unlisted verse, or a single altered character all block the post —
    silently skipping a scheduled post is always better than publishing
    corrupted Quranic text.
    """
    key = f"{ayah['surah_num']}:{ayah['ayah_num']}"

    if any(ch in ayah["arabic"] or ch in ayah["translation"] for ch in INVISIBLES):
        raise RuntimeError(f"{key}: contains an invisible character")

    entries = load_manifest_entries()
    if entries is None:
        raise RuntimeError(
            "no usable integrity manifest (data/quran_pool.manifest.json) — "
            "refusing to publish unverified Quranic text. Run: python3 verify_quran_pool.py"
        )

    entry = entries.get(key)
    if not entry:
        raise RuntimeError(
            f"{key} is not in the certified manifest — refusing to publish it. "
            "New verses must pass verify_quran_pool.py first."
        )

    expected = entry["digest"]
    actual = verse_digest(ayah["arabic"], ayah["translation"])
    if actual != expected:
        raise RuntimeError(
            f"INTEGRITY FAILURE on {key}: text does not match the certified copy "
            f"(expected {expected[:12]}…, got {actual[:12]}…) — refusing to publish."
        )

    expected_surah = entry.get("surah_name")
    if expected_surah is not None and ayah.get("surah_name") != expected_surah:
        raise RuntimeError(
            f"INTEGRITY FAILURE on {key}: surah_name does not match the certified manifest "
            f"(expected {expected_surah!r}, got {ayah.get('surah_name')!r}) — refusing to publish."
        )
    return True


# ---------------------- curated verse pool ----------------------

def load_pool():
    """Load the curated whitelist, or None when it is missing/unreadable."""
    try:
        with open(POOL_FILE) as f:
            data = json.load(f)
        verses = data.get("verses") if isinstance(data, dict) else data
        verses = [v for v in verses if v.get("arabic") and v.get("translation")]
        return verses or None
    except (OSError, ValueError, AttributeError):
        return None


def _posted_history():
    try:
        with open(POSTED_LOG) as f:
            hist = json.load(f)
        return hist if isinstance(hist, list) else []
    except (OSError, ValueError):
        return []


def record_posted(key):
    hist = _posted_history()
    hist.append(key)
    tmp = POSTED_LOG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(hist[-500:], f, indent=1)
    os.replace(tmp, POSTED_LOG)


def pick_ayah(record=True):
    """Return (ayah, full text). Prefer the curated pool; avoid recent repeats."""
    pool = load_pool()
    if pool:
        recent = set(_posted_history()[-max(1, len(pool) - 1):])
        fresh = [v for v in pool if f"{v['surah_num']}:{v['ayah_num']}" not in recent]
        ayah = random.choice(fresh or pool)
        if record:
            record_posted(f"{ayah['surah_num']}:{ayah['ayah_num']}")
        full, _ = build_full(ayah)
        return ayah, full

    # Fallback: pull from the live API (only when the pool file is absent)
    ayah = None
    full = ""
    for attempt in range(MAX_TRIES):
        try:
            ayah = extract(fetch_ayah())
        except Exception:
            if attempt == MAX_TRIES - 1:
                raise
            continue
        full, _ = build_full(ayah)
        if len(full) <= MAX_TWEET:
            break
    if record:
        record_posted(f"{ayah['surah_num']}:{ayah['ayah_num']}")
    return ayah, full


def post_x(full, ayah):
    """Post to X: single tweet if fits, else thread. Returns (first_id, mode)."""
    if x_weighted_len(full) <= MAX_TWEET:
        result = xurl_cmd(["post", full])
        return get_tweet_id(result), "single"
    ref = f"— {ayah['surah_name']} {ayah['surah_num']}:{ayah['ayah_num']}"
    arabic_parts = chunk_text(ayah["arabic"], max_len=CHUNK_MAX, len_fn=x_weighted_len)
    trans_parts = chunk_text(ayah["translation"], max_len=CHUNK_MAX, len_fn=x_weighted_len)
    parts = []
    for i, p in enumerate(arabic_parts):
        parts.append(p + " …" if i < len(arabic_parts) - 1 else p)
    for i, p in enumerate(trans_parts):
        parts.append(p + " …" if i < len(trans_parts) - 1 else p)
    if x_weighted_len(parts[-1] + "\n\n" + ref) <= MAX_TWEET:
        parts[-1] = parts[-1] + "\n\n" + ref
    else:
        parts.append(ref)
    prev_id = None
    first = None
    for part in parts:
        result = xurl_cmd(["post", part]) if prev_id is None else xurl_cmd(["reply", prev_id, part])
        prev_id = get_tweet_id(result)
        if first is None:
            first = prev_id
    return first, f"thread({len(parts)})"


# ----------------------------- Threads -----------------------------

def load_zernio():
    try:
        with open(ZERNIO_STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    if st.get("api_key") and st.get("account_id"):
        return st
    return None


def get_zernio_post_id(resp):
    """Extract the created Zernio post id, or raise if the response is invalid."""
    if not isinstance(resp, dict):
        raise RuntimeError(f"Zernio returned unexpected response: {str(resp)[:200]}")
    post = resp.get("post")
    pid = None
    if isinstance(post, dict):
        pid = post.get("_id") or post.get("id")
    if not pid:
        pid = resp.get("_id") or resp.get("id")
    if not pid:
        raise RuntimeError(f"Zernio returned no post id: {str(resp)[:200]}")
    return pid


def zernio_post(parts):
    """Post to Threads via Zernio. parts is a list of text chunks:
    [single] for one post, or [root, reply1, ...] for a thread sequence."""
    st = load_zernio()
    if not st:
        return None
    platform_entry = {"platform": "threads", "accountId": st["account_id"]}
    payload = {
        "platforms": [platform_entry],
        "publishNow": True,
        "content": parts[0],
    }
    if len(parts) > 1:
        # Zernio v1 ignores root-level threadItems; per-platform options live
        # in platforms[].platformSpecificData. Top-level content stays set for
        # Zernio's duplicate check and topic hashtag handling.
        platform_entry["platformSpecificData"] = {
            "threadItems": [{"content": p} for p in parts]
        }
    req = urllib.request.Request(
        ZERNIO_URL,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {st['api_key']}",
            "Content-Type": "application/json",
            "User-Agent": "hermes-quran-bot/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"Zernio HTTP {e.code}: {body}")


def post_threads(full, ayah):
    """Post to Threads: single post if fits 500, else thread sequence."""
    if len(full) <= THREADS_MAX:
        resp = zernio_post([full])
        return resp, "single"
    ref = f"— {ayah['surah_name']} {ayah['surah_num']}:{ayah['ayah_num']}"
    arabic_parts = chunk_text(ayah["arabic"], max_len=480)
    trans_parts = chunk_text(ayah["translation"], max_len=480)
    parts = []
    for i, p in enumerate(arabic_parts):
        parts.append(p + " …" if i < len(arabic_parts) - 1 else p)
    for i, p in enumerate(trans_parts):
        parts.append(p + " …" if i < len(trans_parts) - 1 else p)
    if len(parts[-1]) + 2 + len(ref) <= THREADS_MAX:
        parts[-1] = parts[-1] + "\n\n" + ref
    else:
        parts.append(ref)
    resp = zernio_post(parts)
    return resp, f"sequence({len(parts)})"


# ----------------------------- main -----------------------------

def main():
    parser = argparse.ArgumentParser(description="Quran ayat bot — X and/or Threads")
    parser.add_argument(
        "--platforms",
        choices=["both", "x", "threads"],
        default="threads",
        help="which platform(s) to post to (default: threads — X posting is disabled)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show exactly what would be posted without publishing anything",
    )
    args = parser.parse_args()

    ayah, full = pick_ayah(record=False)
    key = f"{ayah['surah_num']}:{ayah['ayah_num']}"
    ref = f"— {ayah['surah_name']} {ayah['surah_num']}:{ayah['ayah_num']}"

    # INTEGRITY GATE — the words of Allah are published only when certified.
    # A refusal here is a deliberate, safe outcome: no post beats a corrupted one.
    try:
        verify_verse_integrity(ayah)
    except Exception as e:
        print(f"❌ Refusing to publish: {e}", file=sys.stderr)
        sys.exit(3)

    results = []
    urls = []
    errors = []

    # X — isolated: an X failure must never stop the Threads post
    if args.platforms in ("both", "x"):
        if args.dry_run:
            xw = x_weighted_len(full)
            results.append(f"X: dry-run, would post {len(full)} chars / {xw} weighted "
                           f"({'single' if xw <= MAX_TWEET else 'thread'})")
        else:
            try:
                xid, xmode = post_x(full, ayah)
                results.append(f"X: {xmode}, id {xid}")
                urls.append("x: https://x.com/i/status/" + xid)
                record_success("x")
            except Exception as e:
                errors.append(f"X failed: {e}")

    # Threads — isolated: a Threads failure must never stop the X post
    if args.platforms in ("both", "threads"):
        if not load_zernio():
            if args.dry_run:
                results.append("Threads: skipped (no zernio_state.json)")
            else:
                errors.append("Threads failed: missing or invalid zernio_state.json")
        elif args.dry_run:
            results.append(f"Threads: dry-run, would post {len(full)} chars "
                           f"({'single' if len(full) <= THREADS_MAX else 'thread'})")
        else:
            try:
                resp, tmode = post_threads(full, ayah)
                post_id = get_zernio_post_id(resp)
                record_success("threads")
                results.append(f"Threads: {tmode}, zernio_id {post_id}")
                urls.append(f"threads: https://www.threads.net/@{THREADS_HANDLE}")
            except Exception as e:
                errors.append(f"Threads failed: {e}")

    if not args.dry_run and urls:
        record_posted(key)

    preview = full.split("\n")[0][:60]
    if args.dry_run:
        print(f"🔎 Dry run ({len(full)} chars): {preview}")
        print("   ✅ integrity: matches the certified copy (sha256)")
        print("   " + ref)
        print("   " + "-" * 40)
        for line in full.split("\n"):
            print("   " + line)
        print("   " + "-" * 40)
    elif errors and not urls:
        print(f"❌ Posted nowhere ({len(full)} chars): {preview}")
    elif errors:
        print(f"⚠️ Partially posted ({len(full)} chars): {preview}")
    else:
        print(f"✅ Posted ({len(full)} chars): {preview}")

    for line in results + urls:
        print("   " + line)
    if errors:
        for e in errors:
            print(f"   ❌ {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"❌ Quran bot failed: {e}", file=sys.stderr)
        sys.exit(1)
