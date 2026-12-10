#!/usr/bin/env python3
"""Verify every verse in data/quran_pool.json against an INDEPENDENT source.

These are the words of Allah — they must never be corrupted, reworded, or
silently edited. This script cross-checks the pool (built from alquran.cloud /
Tanzil) against the Quran.com API (a different publisher pipeline) and writes a
sha256 manifest that quran_bot.py enforces at post time.

VERDICT RULES
  ARABIC (fatal)
      Compared character-for-character, including every diacritic and pause
      mark. Only these documented, content-neutral equivalences are applied,
      and each verse that needs one is reported so nothing is hidden:
        · U+0640 TATWEEL (kashida) — typographic elongation, no letter/sign
        · U+FEFF / U+200B       — invisible BOM / zero-width space (hygiene)
        · U+06ED, U+06E2        — recitation marks one publisher omits
        · U+06E7 -> U+06E6      — variant "small high yeh" / "small yeh"
        · U+0654+alef -> U+0621+alef — combining vs standalone hamza spelling
      Any other difference is FATAL.

  HYGIENE (fatal)
      No invisible characters, and no surah-opening ayah may carry the Basmala
      prefix (alquran.cloud prepends it to ayah 1 of every surah; that text is
      not part of the ayah). Al-Faatiha 1:1 is the Basmala, so it is exempt.

  TRANSLATION (warning)
      The pool publishes Sahih International as carried by alquran.cloud; the
      Quran.com API carries the later revised edition of the same translation.
      Wording differences are therefore *expected on a known subset* and are
      listed, not silently tolerated — they never fail certification, because
      the published edition is pinned by sha256 in the manifest instead.

Usage:
  python3 verify_quran_pool.py            # verify + write manifest; exit 1 on FATAL
  python3 verify_quran_pool.py --check    # verify only (no manifest write)
  python3 verify_quran_pool.py --json     # machine-readable report

Exit codes: 0 certified · 1 fatal divergence · 2 verification source unavailable
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
POOL_FILE = os.path.join(BASE, "data", "quran_pool.json")
MANIFEST_FILE = os.path.join(BASE, "data", "quran_pool.manifest.json")
VERSE_URL = ("https://api.quran.com/api/v4/verses/by_key/{key}"
             "?fields=text_uthmani&translations=20")   # resource 20 = Sahih International
USER_AGENT = "hermes-quran-bot-verify/1.0"

INVISIBLES = "\ufeff\u200b\u200c\u200d"
AUX_MARKS = "\u06ed\u06e2"        # small low meem · small high meem isolated form


# ---------------------------------------------------------------- normalisation

def norm_arabic(text):
    """Return (canonical text, sorted list of equivalence classes applied).

    Diacritics and pause marks are preserved. Nothing that carries meaning is
    removed — see the module docstring for the complete list.
    """
    used = set()
    if any(ch in text for ch in INVISIBLES):
        text = "".join(ch for ch in text if ch not in INVISIBLES)
        used.add("invisible-char")
    if "\u0640" in text:
        text = text.replace("\u0640", "")
        used.add("tatweel")
    if any(ch in text for ch in AUX_MARKS):
        text = "".join(ch for ch in text if ch not in AUX_MARKS)
        used.add("recitation-marks")
    if "\u06e7" in text:
        text = text.replace("\u06e7", "\u06e6")
        used.add("small-yeh-variant")
    # hamza spelling: one publisher writes combining hamza-above over the seat
    # (U+0654 + optional harakat + alef), the other writes a standalone hamza
    # (U+0621) + the same harakat + alef. Same sound, same letters. Restricted
    # to that exact sequence so a genuinely missing/extra hamza still fails.
    if "\u0654" in text:
        new = re.sub("\u0654([\u064b-\u0652]*)\u0627", "\u0621\\1\u0627", text)
        if new != text:
            used.add("hamza-form")
            text = new
    return re.sub(r"\s+", " ", text).strip(), sorted(used)


def norm_translation(text):
    """Strip footnote markup and fold transliteration accents for comparison."""
    t = re.sub(r"<sup[^>]*>.*?</sup>", "", text, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = (t.replace("&amp;", "&").replace("&quot;", '"')
          .replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">"))
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = t.replace("\u02bf", "").replace("\u02be", "")
    t = re.sub(r"[-\u2010\u2011\u2012\u2013\u2014\u2212]", "-", t)
    t = re.sub(r"[\u2018\u2019]", "'", t)
    t = re.sub(r"[\u201c\u201d]", '"', t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return re.sub(r"\s+([,.;:!?])", r"\1", t)


def verse_digest(arabic, translation):
    """sha256 over the exact bytes that will be published."""
    return hashlib.sha256(f"{arabic}\n\n{translation}".encode("utf-8")).hexdigest()


def first_divergence(a, b):
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            lo = max(0, i - 25)
            return (f"first difference at index {i}: ours ...{a[lo:i+25]}... "
                    f"vs source ...{b[lo:i+25]}...")
    if len(a) != len(b):
        return f"length differs ({len(a)} vs {len(b)})"
    return ""


# ---------------------------------------------------------------- fetch

def fetch_verse(key, attempt=3):
    last = None
    for i in range(attempt):
        req = urllib.request.Request(VERSE_URL.format(key=key),
                                     headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                verse = (json.load(resp).get("verse") or {})
            trans = (verse.get("translations") or [{}])[0]
            return {
                "text_uthmani": verse.get("text_uthmani") or "",
                "verse_key": verse.get("verse_key"),
                "verse_number": verse.get("verse_number"),
                "resource_id": trans.get("resource_id"),
                "translation": trans.get("text") or "",
            }
        except Exception as e:                                    # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"{key}: verification source unavailable after {attempt} tries ({last})")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="verify only, do not write the manifest")
    ap.add_argument("--json", action="store_true", help="machine-readable report on stdout")
    ap.add_argument("--quiet", action="store_true",
                    help="silent when certified (cron mode); problems always print")
    args = ap.parse_args()

    with open(POOL_FILE) as f:
        pool = json.load(f)
    verses = pool.get("verses") or []
    if not verses:
        print("FATAL: pool is empty", file=sys.stderr)
        return 1

    basmala = next((v["arabic"] for v in verses
                    if v["surah_num"] == 1 and v["ayah_num"] == 1), None)

    fatal, translation_notes, entries, seen, classes = [], [], [], set(), {}
    source_error = None

    for v in verses:
        key = f"{v['surah_num']}:{v['ayah_num']}"
        if key in seen:
            fatal.append({"key": key, "problem": "duplicate verse in pool"})
            continue
        seen.add(key)

        # hygiene: invisible characters
        if any(ch in v["arabic"] or ch in v["translation"] for ch in INVISIBLES):
            fatal.append({"key": key, "problem": "invisible character in published text"})
        # hygiene: Basmala prefix on a surah-opening ayah (not part of the ayah)
        if (v["surah_num"] != 1 and v["ayah_num"] == 1 and basmala
                and v["arabic"].startswith(basmala)):
            fatal.append({"key": key, "problem": "Basmala prefix glued to surah-opening ayah"})

        try:
            ref = fetch_verse(key)
        except RuntimeError as e:
            source_error = str(e)
            break

        if ref["verse_key"] != key:
            fatal.append({"key": key, "problem": f"reference mismatch: source says {ref['verse_key']}"})
        if ref["verse_number"] != v["ayah_num"]:
            fatal.append({"key": key, "problem": f"ayah number mismatch: source says {ref['verse_number']}"})
        if ref["resource_id"] != 20:
            fatal.append({"key": key, "problem": f"not Sahih International (resource {ref['resource_id']})"})

        ours, used = norm_arabic(v["arabic"])
        theirs, _ = norm_arabic(ref["text_uthmani"])
        for c in used:
            classes[c] = classes.get(c, 0) + 1
        if ours != theirs:
            fatal.append({"key": key, "problem": "ARABIC TEXT DIVERGES",
                          "detail": first_divergence(ours, theirs),
                          "ours": ours, "source": theirs})

        if norm_translation(v["translation"]) != norm_translation(ref["translation"]):
            translation_notes.append({"key": key, "detail": first_divergence(
                norm_translation(v["translation"]), norm_translation(ref["translation"]))})

        entries.append({"key": key, "surah_name": v["surah_name"],
                        "digest": verse_digest(v["arabic"], v["translation"]),
                        "chars": len(f"{v['arabic']}\n\n{v['translation']}\n\n— {v['surah_name']} {key}")})

    if source_error:
        print(f"FATAL: verification source unavailable — {source_error}", file=sys.stderr)
        print("Refusing to certify the pool. Nothing was written.", file=sys.stderr)
        return 2

    report = {
        "pool_size": len(verses),
        "arabic_verified": len(entries) - len(fatal),
        "fatal": fatal,
        "translation_edition_variance": translation_notes,
        "equivalence_classes_used": classes,
        "min_threads_headroom": 500 - max(e["chars"] for e in entries) if entries else None,
    }

    if fatal:
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=1))
        else:
            print(f"❌ NOT CERTIFIED — {len(fatal)} fatal problem(s) across {len(verses)} verses\n")
            for f_ in fatal:
                print(f"  {f_['key']}: {f_['problem']}")
                if f_.get("detail"):
                    print(f"     {f_['detail']}")
        return 1

    if not args.check:
        manifest = {
            "generated_by": "verify_quran_pool.py",
            "arabic_source": "api.quran.com v4 text_uthmani (independent cross-check)",
            "published_translation": "Sahih International as published by alquran.cloud (en.sahih); "
                                     "Quran.com carries the later revised edition of the same translation",
            "rule": "Arabic certified char-for-char after documented content-neutral equivalences only; "
                    "digests pin the exact published bytes.",
            "verses": entries,
        }
        tmp = MANIFEST_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
        os.replace(tmp, MANIFEST_FILE)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    elif not args.quiet:
        print(f"✅ CERTIFIED — {len(entries)}/{len(verses)} verses match an independent source, "
              f"character for character.")
        print(f"   equivalence classes applied: {classes or 'none — exact match'}")
        print(f"   min headroom to Threads' 500-char cap: {500 - max(e['chars'] for e in entries)} chars")
        if translation_notes:
            print(f"   ⚠️  {len(translation_notes)} verse(s) use the earlier Sahih International "
                  f"edition than Quran.com's revised text (Arabic unaffected).")
        if not args.check:
            print(f"   manifest written: {MANIFEST_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
