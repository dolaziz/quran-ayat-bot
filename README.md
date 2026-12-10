# Quran Ayat Bot

Posts a hand-curated Quran verse — Arabic (Uthmani script) + English translation (Saheeh International, revised edition) + surah reference — to **Threads**, with optional **X/Twitter** support.

Built to post four times daily to Threads. Every verse in the curated pool fits a single post, so nothing is ever truncated or split. Long verses are still handled by automatic threading if you use them.

```
وَلَقَدْ صَرَّفْنَا فِى هَٰذَا ٱلْقُرْءَانِ لِيَذَّكَّرُوا۟

And We have certainly diversified for the people in this Qur'an...

— Al-Isra 17:41
```

## Textual integrity — fail closed

The verses are the words of Allah. The bot is built so that corrupted text can
never be published:

- **Independent cross-check.** `verify_quran_pool.py` re-verifies every verse
  against a *different* publisher (api.quran.com `text_uthmani` + Saheeh
  International), character by character — all diacritics and pause marks
  included. Only content-neutral equivalences are applied (tatweel, invisible
  characters, two recitation marks, one hamza spelling), and each one is
  reported so nothing is hidden. **Both the Arabic and the English wording are
  certified**; changing a single word of either fails.
- **sha256 manifest.** Certification writes `data/quran_pool.manifest.json`
  pinning the exact bytes of each verse.
- **Refusal at post time.** `quran_bot.py` recomputes the digest before every
  post. A missing manifest, an uncertified verse, an altered diacritic, an
  altered word of translation, or an injected invisible character all abort the
  post with exit code 3. **No post is always better than a corrupted one.**
- **Never hand-typed.** Verse text is only ever taken from a published Quran
  text — never written, paraphrased or "fixed" by hand.
- **Weekly re-certification** runs as a cron job, silent when healthy.

To add verses: append them to `data/quran_pool.json`, then run
`python3 verify_quran_pool.py`. Until that passes, the bot will refuse to post
them.

## Features

- **Curated verse pool** (`data/quran_pool.json`) — hand-reviewed verses chosen so each one is a complete, standalone devotional passage. No fragmentary verses cut mid-sentence, no punishment-narrative ayat
- **No repeats** — a rotation ledger (`quran_posted.json`) guarantees every verse in the pool posts before any verse is reused
- **API fallback** — if the pool file is missing, a random ayah is fetched from the free [alquran.cloud](https://alquran.cloud) API (no key needed)
- **Uthmani script + Saheeh International** translation (revised edition)
- **No truncation** — long verses automatically become a thread
  - Threads: `threadItems` thread sequence (500-char limit per post)
  - X: reply chain (280-char limit per tweet)
- **Dual-platform** — Threads via the [Zernio](https://zernio.com) API, X via the [`xurl`](https://github.com/xdevplatform/xurl) CLI. Each platform posts independently: a failure on one never blocks the other
- **Retry watchdog** — verifies against the platform (not just local state) and re-posts only genuinely missed slots
- **Optional ayah card generator** — renders a 1080×1350 PNG with Arabic calligraphy (`quran_card.py`)

## Quick start

### 1. Install dependencies

```bash
pip install -r requirements.txt   # only Pillow, and only for quran_card.py
```

The posting script itself uses only the Python standard library.

### 2. Configure Threads (optional)

Threads posting goes through [Zernio](https://zernio.com), which wraps Meta's official Threads API — so you don't need a Meta developer account or app review.

1. Sign up at [zernio.com](https://zernio.com) (first 2 connected accounts are free)
2. Connect your Threads account in the dashboard
3. Copy your **API key** and **Account ID**
4. Create the state file:

```bash
cp zernio_state.example.json zernio_state.json
chmod 600 zernio_state.json
# then edit it with your real key + account id
```

### 3. Configure X (optional)

X posting is **off by default**. To enable it, install and authenticate the `xurl` CLI:

```bash
curl -fsSL https://raw.githubusercontent.com/xdevplatform/xurl/main/install.sh | bash
xurl auth apps add my-app --client-id YOUR_ID --client-secret YOUR_SECRET
xurl auth oauth2 --app my-app
```

Then run with `--platforms x` or `--platforms both`. X posting is skipped automatically if `xurl` isn't installed.

### 4. Run it

```bash
# Post to Threads (default)
python3 quran_bot.py

# Preview the next verse without publishing anything
python3 quran_bot.py --dry-run

# Threads + X
python3 quran_bot.py --platforms both

# Only X
python3 quran_bot.py --platforms x
```

## Scheduling

Cron examples (times shown in the server's local timezone — adjust to yours):

```cron
# Four Threads posts a day
0 2,8,14,20 * * *  cd /path/to/bot && python3 quran_bot.py

# Retry watchdog, one hour after each slot (silent when nothing is missed)
5 3,9,15,21 * * *  cd /path/to/bot && python3 quran_retry.py
```

`quran_retry.py` compares each platform's last successful post time (stored in
`quran_state.json`) against the expected slot, and only re-posts what's missing.
For Threads it also confirms the post exists on the platform itself, so a run
that publishes and then dies before recording success never causes a duplicate.

## Ayah cards (optional)

`quran_card.py` renders a verse as a shareable image — deep navy background, gold Arabic calligraphy in the [Amiri Quran](https://github.com/aliftype/amiri) font, translation, and reference.

```bash
python3 quran_card.py           # prints the generated PNG path
```

Requires system fonts for Arabic. On Debian/Ubuntu:

```bash
sudo apt install fonts-noto-core
# For the Amiri Quran font (recommended):
# download from https://github.com/aliftype/amiri/releases and install to /usr/share/fonts/
```

`Pillow` must be built with **raqm** support for correct Arabic shaping:

```python
from PIL import features
print(features.check("raqm"))   # should be True
```

## Configuration

| Env var | Purpose |
|---|---|
| `THREADS_HANDLE` | Your Threads username, used only for the printed post URL |

| File | Purpose |
|---|---|
| `data/quran_pool.json` | The curated verse whitelist — edit this to add or remove verses |
| `data/quran_pool.manifest.json` | Certified sha256 of each verse, enforced before every post |
| `verify_quran_pool.py` | Cross-checks the pool against an independent Quran source |
| `zernio_state.json` | Zernio API key + Threads account ID (**never commit**) |
| `quran_state.json` | Last-successful-post timestamps, used by the watchdog |
| `quran_posted.json` | Rotation ledger, so verses aren't reused until the pool cycles |

## How the threading works

Verses longer than the platform limit are split at word boundaries — never mid-word, never truncated:

- **Arabic** chunks are marked with a trailing `…` where the verse continues
- **Translation** follows the same chunking
- **Reference** (`— Surah A:B`) lands on the final post

Text is split with a whitespace-aware packer, so each chunk fits the budget while losing nothing.

## Notes

- The alquran.cloud API is free and requires no authentication.
- Zernio's free tier covers two connected accounts — enough for one bot.
- Arabic rendering needs a font with proper glyph coverage; `Amiri Quran` is the best choice for Quranic text.

## License

MIT — see [LICENSE](LICENSE).
