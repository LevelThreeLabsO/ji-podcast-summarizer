#!/usr/bin/env python3
"""Watches a Slack channel for YouTube URLs and posts a Notable Moments
threaded reply, tuned to Jewish Insider's news-making priorities.

Single-shot: one GH Actions tick = one run. State (last-checked timestamp +
processed message IDs) is committed back to the repo so runs don't re-process.

Usage:
  python poll.py                # real run (needs all env vars)
  python poll.py --dry-run      # process + print, don't post to Slack
  python poll.py --url <URL>    # test a single URL end-to-end (dry-run)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

STATE_FILE = Path(__file__).resolve().parent / "watcher_state.json"

YOUTUBE_RE = re.compile(
    r"https?://(?:www\.|m\.)?"
    r"(?:"
    #  watch?v=ID   OR   watch?anything&v=ID  (v isn't necessarily first)
    r"youtube\.com/watch\?(?:[^\s]*?&)?v=|"
    r"youtu\.be/|"
    r"youtube\.com/(?:live|shorts|embed)/"
    r")"
    r"([A-Za-z0-9_-]{11})"
)
PODCAST_RE = re.compile(
    r"https?://(?:open\.spotify\.com/episode|podcasts\.apple\.com)/[^\s>|]+"
)
TWEET_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?"
    r"(?:twitter\.com|x\.com)/[^/\s]+/status/(\d+)"
)
# News-site VIDEO pages. These are .html URLs, so they used to fall through to
# ARTICLE_RE and get run through text extraction — which returns nothing useful,
# because the words are in the audio. A NYT Opinion video posted 2026-09-25 hit
# HTTP 403 on the article fetch and was silently dropped, even though yt-dlp
# handles nytimes.com natively and the video had English captions (93 min,
# 1,314 segments once routed correctly).
#
# Matched BEFORE ARTICLE_RE so a video page takes the transcript path. Kept to
# hosts whose video URLs are unambiguous plus the near-universal /video/ path
# segment, so ordinary articles are not misrouted. yt-dlp supports all of these.
VIDEO_PAGE_RE = re.compile(
    r"https?://[^\s>|<]*?(?:"
    r"nytimes\.com/(?:video|.*?/video)/|"
    r"bloomberg\.com/news/videos?/|"
    r"c-span\.org/video/|"
    r"cnn\.com/(?:videos?|.*?/video)/|"
    r"washingtonpost\.com/video/|"
    r"reuters\.com/video/|"
    r"wsj\.com/video/|"
    r"foxnews\.com/video/|"
    r"nbcnews\.com/video/|"
    r"cbsnews\.com/video/|"
    r"abcnews\.go\.com/video/|"
    r"pbs\.org/video/|"
    r"axios\.com/video/|"
    r"politico\.com/video/|"
    r"vimeo\.com/\d+|"
    r"dailymotion\.com/video/|"
    r"rumble\.com/v|"
    r"facebook\.com/watch"
    r")[^\s>|<]*"
)

# Generic http(s) URL — used as a fallback for news articles etc. Comes LAST
# in dispatch so YT/Twitter/podcast/video URLs take priority.
# We rstrip common trailing punctuation on the match before use since Slack
# often includes a period/paren from the surrounding sentence in the message text.
ARTICLE_RE = re.compile(r"https?://[^\s>|<]+")
_URL_TRAILING_JUNK = ".,!?;:)]\"'"

SUMMARY_PROMPT = """You are analyzing a video transcript for a reporter at Jewish Insider, \
a publication covering Jewish, Israel, and Middle East policy, politics, and community affairs. \
Your job is to surface the NOTABLE MOMENTS a JI editor would flag in Slack.

What counts as notable:
  - Specific policy claims, commitments, or reversals
  - Controversial or news-making statements on Israel, Iran, Gaza, Hamas, Hezbollah, \
antisemitism, U.S.-Israel relations, Congress, the administration, or upcoming races
  - Quotable pull-quotes that stand on their own
  - Scoops, revelations, first-time-said remarks

What is NOT notable (skip):
  - Pleasantries, thanks, generic opening/closing remarks
  - Well-known positions restated in a routine way
  - Process talk (\"we'll get to that later\", scheduling)

Video: {title}

TRANSCRIPT (with [MM:SS] timestamps):
{transcript}

Return a JSON array of EXACTLY 5 items (aim for 5 even if you have to stretch to include a fifth notable point — surface the best 5 you can find). Each item:
{{
  "headline": "news-headline-style one-liner packed with the specifics a JI editor would want at-a-glance",
  "start_min": <int minute>,
  "end_min": <int minute>,
  "quote": "a direct verbatim pull-quote from the transcript, under 200 chars, or empty string if no clean one exists",
  "quote_en": "English translation of that quote when it was not spoken in English, otherwise empty string"
}}

Rules for the headline:
  - Name specifics when it's reliable to do so — which people, which groups/orgs, which \
bill numbers, which countries, which dollar amounts, which dates. If a specific is clearly \
stated in the transcript, include it. If it isn't, don't invent one and don't guess; leave \
it out or hedge honestly (e.g. "an unnamed group", "several senators").
  - Active voice, claim-focused. Aim for 20-30 words if the specifics need it. \
Do not sacrifice a reliable specific to hit a word count.
  - No filler ("discusses", "talks about", "mentions") — go straight to what was said/claimed.
  - Bracketed clarifier OK if extra context is needed, e.g. "(related to Platner)".

Rules for the quote:
  - Must appear VERBATIM in the transcript — do not paraphrase, condense, or clean up.
  - Under 200 chars. If no clean stand-alone pull-quote exists, empty string.
  - LANGUAGE: "quote" stays in the language it was actually spoken in. Never translate it, never replace it with an English rendering, never mix the two.
  - "quote_en": when the speaker was NOT speaking English, put a faithful English translation of that exact quote here — literal and plain, not polished or tightened. Translate only what the quote says; add nothing it does not say. When the quote is already English, use an empty string.
  - The headline is always written in English no matter what language was spoken.

Other:
  - If there are truly no notable moments, return [].
  - Return ONLY the JSON array. No markdown fences, no explanation.
"""


# ── Slack ──────────────────────────────────────────────────────────────────────

class Slack:
    def __init__(self):
        self.token = os.environ.get("SLACK_BOT_TOKEN")
        self.channel = os.environ.get("SLACK_CHANNEL_ID")

    def _call(self, method, params=None, json_body=None):
        url = f"https://slack.com/api/{method}"
        headers = {"Authorization": f"Bearer {self.token}"}
        if json_body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            r = requests.post(url, headers=headers, json=json_body, timeout=20)
        else:
            r = requests.get(url, headers=headers, params=params, timeout=20)
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Slack {method} error: {data.get('error')}")
        return data

    def history(self, oldest):
        return self._call("conversations.history", params={
            "channel": self.channel,
            "oldest": oldest,
            "limit": 200,
            "inclusive": "false",
        })

    def thread_has_bot_reply(self, thread_ts, bot_user_id=None):
        """Return True if this bot (or any bot) has already replied in-thread.
        Belt-and-suspenders check to prevent duplicate summaries from state-race
        conditions between workflow runs."""
        try:
            r = self._call("conversations.replies", params={
                "channel": self.channel,
                "ts": thread_ts,
                "limit": 20,
            })
        except Exception:
            return False  # on error, don't block posting
        # Skip the parent message (index 0); any reply from us or another bot counts.
        for m in r.get("messages", [])[1:]:
            if bot_user_id and m.get("user") == bot_user_id:
                return True
            if m.get("bot_id"):
                return True
        return False

    def post_reply(self, thread_ts, text, broadcast=False):
        # broadcast=True: also surface the message in the main channel feed
        # (used for real summaries). broadcast=False: quiet thread-only reply
        # (used for "couldn't summarize" / "not supported" notices so they
        # don't clutter the channel).
        return self._call("chat.postMessage", json_body={
            "channel": self.channel,
            "thread_ts": thread_ts,
            "reply_broadcast": broadcast,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
        })

    def whoami(self):
        return self._call("auth.test")


# ── YouTube ────────────────────────────────────────────────────────────────────

def yt_title(video_id):
    """No-auth title fetch via oEmbed. Returns 'video' on failure."""
    try:
        r = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://youtu.be/{video_id}", "format": "json"},
            timeout=10,
        )
        if r.ok:
            return r.json().get("title", "video")
    except Exception:
        pass
    return "video"


# YouTube names machine-translated caption tracks "<Target> from <Source>",
# e.g. "Arabic from English (United States)". Quoting from one of those yields
# a pull-quote the speaker never actually said — an editorial problem, not just
# a cosmetic one. Matched case-insensitively against the track's language name.
_TRANSLATED_TRACK_RE = re.compile(r"\bfrom\s+[A-Z]", re.IGNORECASE)


def _pick_original_track(tracks):
    """Choose a caption track that reflects what was actually spoken.

    Returns (track, None) or (None, error). Never returns a machine
    translation: on 2026-09-08 the bot quoted Avril Haines and Walter Russell
    Mead in Arabic because the old code fell back to `tracks[0]` whenever no
    track's name began with "english", and on those videos every track was an
    auto-translation.

    Deliberately NOT "prefer English" — a Hebrew Netanyahu speech should be
    summarized from its Hebrew original, and that already works. The rule is
    original-vs-translated, not English-vs-everything.
    """
    def name_of(t):
        return (t.get("language") or t.get("languageCode") or "").strip()

    originals = [t for t in tracks if not _TRANSLATED_TRACK_RE.search(name_of(t))]
    if not originals:
        names = ", ".join(name_of(t) for t in tracks[:4])
        return None, (f"only machine-translated caption tracks available "
                      f"({names}…) — refusing to quote a translation")

    # Ranking among genuine (non-translated) tracks.
    #
    # The old version returned 0 for ANY name containing "orig", which looked
    # right until a video used YouTube's MULTI-LANGUAGE AUDIO feature. Such a
    # video carries several tracks all flagged original — one per audio dub:
    #
    #     ar-orig   Arabic (Original)
    #     en-orig   English (Original)
    #     iw-orig   Hebrew (Original)
    #
    # All three scored 0, sorted() is stable, and Arabic came first, so on
    # 2026-10-26 a New York panel with Dan Shapiro and Bret Stephens — declared
    # language en-US — was summarized with every pull-quote in Arabic.
    #
    # English-flagged-original now outranks a bare original. This does NOT
    # reintroduce "prefer English": machine translations were already removed
    # above, so an English track surviving to here means English audio genuinely
    # exists. A Hebrew-only speech has no English original — its English would
    # be "English from Hebrew" and already filtered — so Hebrew still wins
    # there, which is the behaviour the 2026-09-08 fix exists to protect.
    def rank(t):
        n = name_of(t).lower()
        is_english = (n.startswith("english") or n.startswith("en-")
                      or n in ("en", "en_us", "en-us", "en-gb"))
        is_original = "orig" in n
        if is_english and is_original:
            return 0
        if is_english:
            return 1
        if is_original:
            return 2
        return 3

    chosen = sorted(originals, key=rank)[0]

    # If nothing English survived, do NOT quote this track. youtube-transcript.io
    # serves whatever YouTube calls the default caption track, and on a video
    # using multi-language audio that can be a language the speakers never used.
    #
    # AhEZeU8ujhc on 2026-10-26 is the case in point: a New York panel with Dan
    # Shapiro and Bret Stephens, yt-dlp reports language en-US, and ioapi offers
    # exactly one track — ['ar'] — whose first segment is "إنها القاعدة الأولى".
    # Asking for English does not help; languages=[en], lang=en and language=en
    # all return the same Arabic track. So the summary went out with every
    # pull-quote in Arabic, twice.
    #
    # Falling through costs one tier. Gemini watches the actual video, so it
    # hears what was really said instead of trusting a caption track of unknown
    # provenance — and that is the right answer whether the audio turns out to
    # be English or not.
    #
    # This is NOT the "prefer English" rule the 2026-09-08 fix warns against.
    # That warning is about quoting an English MACHINE TRANSLATION over a
    # genuine original. Nothing is translated here; the link simply moves to a
    # tier that reads the source directly.
    if rank(chosen) >= 2:
        names = ", ".join(name_of(t) for t in tracks[:6])
        return None, (f"no English caption track (offered: {names}) — "
                      f"using video analysis instead")
    # Log what was on offer and what won. Picking the wrong caption track is
    # invisible in the output — a summary built from an Arabic track looks
    # perfectly well-formed — so without this line the only way to notice is a
    # human reading the Slack post, and the only way to debug is guesswork.
    print(f"  → caption tracks: {[name_of(t) for t in tracks][:12]}")
    print(f"  → chose track: {name_of(chosen)!r}")
    return chosen, None


def yt_transcript_via_ioapi(video_id):
    """Cloud-native YouTube transcript via youtube-transcript.io API.
    Returns ({segments}, title, error).

    QUOTA: the free tier is 25 transcripts per MONTH, resetting on the 1st —
    NOT per day. The original comment here said "25/day"; it was written 94
    seconds after the token was created and was never sourced. The vendor's
    pricing page has said "25 tokens per month" since at least June 2026, and
    the logs prove the monthly reset independently: HTTP 402 at 2026-08-31
    18:10Z, clean success at 2026-09-01 09:57Z with nobody touching the
    account. Channel volume is ~30-40 links/month, so the allowance is
    exhausted mid-cycle every month and has been since 2026-08-18.

    One token buys one video. Repeat requests for a video the vendor already
    holds appear not to be billed (a 2026-09-07 retry storm made ~400 requests
    for one video, all HTTP 200, with further transcripts still delivered
    afterwards).

    Used as the primary YouTube path when YT_TRANSCRIPT_IO_TOKEN is set —
    ClipMaker on the Mac is the fallback (residential IP, no cap)."""
    token = os.environ.get("YT_TRANSCRIPT_IO_TOKEN") or ""
    if not token:
        return None, None, "YT_TRANSCRIPT_IO_TOKEN is not set"

    try:
        r = requests.post(
            "https://www.youtube-transcript.io/api/transcripts",
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": "application/json",
            },
            json={"ids": [video_id]},
            timeout=60,
        )
    except requests.exceptions.RequestException as e:
        return None, None, f"youtube-transcript.io unreachable ({type(e).__name__})"

    if r.status_code == 401:
        return None, None, "youtube-transcript.io rejected the token"
    if r.status_code == 402:
        # Monthly allowance exhausted. This is the status the vendor ACTUALLY
        # returns when out of credits — 429 below was wired to the quota
        # message and has never once appeared in any log across three repos.
        # Because 402 previously fell through to the generic branch and matched
        # nothing in _TRANSIENT_HINTS, quota exhaustion was silently classified
        # permanent: every link quietly fell back to the Mac and nobody was
        # told. That is why this ran unnoticed from 2026-08-18 to 2026-09-23.
        # Marked transient so it retries after the 1st-of-month reset rather
        # than being treated as a dead link.
        return None, None, YT_QUOTA_EXHAUSTED
    if r.status_code == 429:
        # Genuine rate limit (vendor documents ~5 requests/10s with Retry-After).
        return None, None, "youtube-transcript.io rate limited — backing off"
    if not r.ok:
        return None, None, f"youtube-transcript.io HTTP {r.status_code}: {r.text[:200]}"

    try:
        data = r.json()
    except ValueError:
        return None, None, "youtube-transcript.io returned non-JSON"

    if not isinstance(data, list) or not data:
        return None, None, "youtube-transcript.io returned empty result"

    item = data[0]
    title = (item.get("title") or "video").strip()

    tracks = item.get("tracks") or []
    if not tracks:
        return None, None, "no transcript tracks available"
    en_track, pick_err = _pick_original_track(tracks)
    if en_track is None:
        return None, None, pick_err
    raw_segments = en_track.get("transcript") or []
    if not raw_segments:
        return None, None, "transcript track has no segments"

    segments = []
    for s in raw_segments:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(s.get("start", 0) or 0)
            duration = float(s.get("dur", 0) or 0)
        except (TypeError, ValueError):
            continue
        segments.append({"text": text, "start": start, "duration": duration})

    if not segments:
        return None, None, "no usable transcript segments"
    return segments, title, None


def yt_transcript_via_clipmaker(url):
    """Fetch YouTube transcript by POSTing to ClipMaker's /api/transcript on the
    user's Mac (exposed via a public tunnel). Bot lives in GH Actions cloud where
    YouTube blocks yt-dlp; ClipMaker on the Mac uses a residential IP and works
    reliably. Returns ({segments}, title, error).
    """
    base = os.environ.get("CLIPMAKER_URL", "").rstrip("/")
    if not base:
        return None, None, "CLIPMAKER_URL is not set"
    token = os.environ.get("CLIPMAKER_AUTH_TOKEN") or ""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        r = requests.post(f"{base}/api/transcript",
                          headers=headers, json={"url": url}, timeout=200)
    except requests.exceptions.RequestException as e:
        return None, None, f"ClipMaker unreachable — is your Mac on and the tunnel running? ({type(e).__name__})"

    if r.status_code == 401:
        return None, None, "ClipMaker rejected the auth token"
    if r.status_code >= 500:
        try:
            msg = r.json().get("error", r.text[:200])
        except Exception:
            msg = r.text[:200]
        return None, None, f"ClipMaker error: {msg}"
    if r.status_code == 400:
        # ClipMaker itself rejecting the request (bad/unsupported URL).
        # Genuinely permanent — retrying sends the same bad URL.
        return None, None, f"ClipMaker rejected the request: {r.text[:200]}"
    if not r.ok:
        # Any other non-OK status came from the tunnel edge, not ClipMaker:
        # /api/transcript only ever answers 200/400/401/5xx, and never 405 to
        # a POST. Cloudflare returns its own 405 (and 403/404/52x) when the
        # tunnel is registered but no origin is serving — i.e. the Mac or
        # Flask is down. On 2026-09-21 that 405 was classified permanent and
        # three links were dropped silently, 40 seconds after the same outage
        # had correctly produced a retryable ConnectionError. Phrasing
        # deliberately starts with "ClipMaker unreachable" so _TRANSIENT_HINTS
        # matches and the link is retried instead of discarded.
        return None, None, (f"ClipMaker unreachable — tunnel answered HTTP "
                            f"{r.status_code} but ClipMaker did not "
                            f"(Mac or Flask down)")

    data = r.json()
    return data.get("segments") or [], data.get("title") or "video", None


def resolve_spotify_to_mp3(spotify_url):
    """Turn a Spotify episode URL into a public MP3 URL by resolving the
    episode's show → iTunes Search → RSS feed → fuzzy-match the episode title.

    Spotify audio is DRM-protected so yt-dlp can't touch it, but nearly every
    podcast on Spotify also ships a public RSS feed with unprotected MP3
    enclosures. Returns (mp3_url, show, episode_title, err).
    """
    import feedparser
    from rapidfuzz import fuzz
    from urllib.parse import quote_plus

    m = re.search(r"episode/([A-Za-z0-9]+)", spotify_url)
    if not m:
        return None, None, None, "not a Spotify episode URL"
    ep_id = m.group(1)

    # 1. oembed → clean episode title
    try:
        oe = requests.get(
            f"https://open.spotify.com/oembed?url=https://open.spotify.com/episode/{ep_id}",
            timeout=15,
        ).json()
        ep_title = (oe.get("title") or "").strip()
    except Exception as e:
        return None, None, None, f"Spotify oembed failed: {type(e).__name__}"
    if not ep_title:
        return None, None, None, "Spotify oembed returned no title"

    # 2. Scrape HTML → show name (JSON-LD partOfSeries.name, fallback og:description)
    show = None
    try:
        html = requests.get(
            f"https://open.spotify.com/episode/{ep_id}",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=15,
        ).text
        for blob in re.findall(r'<script type="application/ld\+json">(.+?)</script>', html, re.S):
            try:
                data = json.loads(blob)
                candidate = (data.get("partOfSeries") or {}).get("name")
                if candidate:
                    show = candidate.strip()
                    break
            except Exception:
                pass
        if not show:
            og = re.search(r'<meta property="og:description" content="([^"]+)"', html)
            if og:
                show = og.group(1).split("·")[0].strip()
    except Exception:
        pass
    if not show:
        return None, None, ep_title, "couldn't find show name on Spotify episode page"

    # 3. iTunes Search → feedUrl
    try:
        it = requests.get(
            f"https://itunes.apple.com/search?entity=podcast&limit=5&term={quote_plus(show)}",
            timeout=15,
        ).json()
    except Exception as e:
        return None, None, ep_title, f"iTunes lookup failed: {type(e).__name__}"
    results = it.get("results") or []
    if not results:
        return None, show, ep_title, f"no public RSS feed for '{show}' (Spotify-exclusive?)"
    feed_url = results[0].get("feedUrl")
    if not feed_url:
        return None, show, ep_title, "iTunes returned no feedUrl"

    # 4. RSS → fuzzy-match episode title → MP3 enclosure
    try:
        feed = feedparser.parse(feed_url)
    except Exception as e:
        return None, show, ep_title, f"RSS parse failed: {type(e).__name__}"
    if not feed.entries:
        return None, show, ep_title, "RSS feed has no episodes"
    best = max(feed.entries, key=lambda e: fuzz.token_set_ratio(ep_title, e.get("title", "")))
    score = fuzz.token_set_ratio(ep_title, best.get("title", ""))
    if score < 85:
        return None, show, ep_title, f"no episode title match (best={score}: {best.get('title','')[:80]!r})"
    encs = best.get("enclosures") or []
    mp3_url = encs[0].get("href") if encs else None
    if not mp3_url:
        return None, show, ep_title, "matched episode has no MP3 enclosure"
    return mp3_url, show, ep_title, None


def resolve_apple_to_mp3(apple_url):
    """Skip Apple's flaky /podcast/ page entirely. Extract podcast + episode
    IDs from the URL, hit iTunes Search API twice (podcast → feedUrl; episode
    → trackName), then fuzzy-match the RSS feed to the episode.

    Apple Podcasts URLs look like:
        https://podcasts.apple.com/us/podcast/<slug>/id<podcastId>?i=<trackId>

    yt-dlp's ApplePodcasts extractor tries to scrape that page, which returns
    HTTP 500 fairly often (seen 2026-08-10). Going through iTunes API + RSS
    is more reliable and matches how Spotify is already handled.
    Returns (mp3_url, show, episode_title, err).
    """
    import feedparser
    from rapidfuzz import fuzz

    pm = re.search(r"/id(\d+)", apple_url)
    tm = re.search(r"[?&]i=(\d+)", apple_url)
    if not pm:
        return None, None, None, "couldn't parse podcast ID from Apple URL"
    podcast_id = pm.group(1)
    track_id = tm.group(1) if tm else None

    # 1. iTunes lookup on podcast ID → feedUrl + show name
    try:
        r = requests.get(f"https://itunes.apple.com/lookup?id={podcast_id}", timeout=15).json()
    except Exception as e:
        return None, None, None, f"iTunes podcast lookup failed: {type(e).__name__}"
    results = r.get("results") or []
    if not results:
        return None, None, None, f"iTunes has no podcast id={podcast_id}"
    feed_url = results[0].get("feedUrl")
    show = results[0].get("collectionName")
    if not feed_url:
        return None, show, None, "iTunes returned no feedUrl for podcast"

    # 2. iTunes lookup on track ID → episode title (for fuzzy match).
    # Uses entity=podcastEpisode which surfaces trackName = actual episode title.
    ep_title = None
    if track_id:
        try:
            ep_r = requests.get(
                f"https://itunes.apple.com/lookup?id={track_id}&entity=podcastEpisode",
                timeout=15,
            ).json()
            for e in ep_r.get("results", []):
                if e.get("kind") == "podcast-episode" or e.get("wrapperType") == "podcastEpisode":
                    ep_title = (e.get("trackName") or "").strip() or None
                    if ep_title:
                        break
        except Exception:
            pass

    # 3. RSS → fuzzy-match episode title → MP3 enclosure
    try:
        feed = feedparser.parse(feed_url)
    except Exception as e:
        return None, show, ep_title, f"RSS parse failed: {type(e).__name__}"
    if not feed.entries:
        return None, show, ep_title, "RSS feed has no episodes"

    if ep_title:
        best = max(feed.entries, key=lambda e: fuzz.token_set_ratio(ep_title, e.get("title", "")))
        score = fuzz.token_set_ratio(ep_title, best.get("title", ""))
        if score < 85:
            return None, show, ep_title, f"no RSS episode matched Apple title (best={score}: {best.get('title','')[:80]!r})"
    else:
        # No trackId in URL → fall back to newest RSS entry.
        best = feed.entries[0]
        ep_title = best.get("title", "")

    encs = best.get("enclosures") or []
    mp3_url = encs[0].get("href") if encs else None
    if not mp3_url:
        return None, show, ep_title, "matched episode has no MP3 enclosure"
    return mp3_url, show, ep_title, None


def podcast_transcript_direct(url):
    """Cloud-native podcast transcript: yt-dlp + ffmpeg + Groq Whisper — no Mac
    needed. Spotify + Apple Podcasts URLs are resolved to their public RSS-feed
    MP3 first (Spotify: DRM; Apple: flaky /podcast/ page). Direct MP3s pass
    through unchanged.
    Returns ({segments}, title, error).
    """
    import glob
    import subprocess
    import tempfile

    key = os.environ.get("GROQ_API_KEY") or ""
    if not key:
        return None, None, "GROQ_API_KEY is not set"

    # Spotify: swap the DRM'd URL for the same episode's public RSS MP3.
    # Apple: swap the flaky /podcast/ page for its RSS MP3 the same way.
    resolved_title = None
    fetch_url = url
    if "open.spotify.com/episode" in url:
        mp3_url, show, ep_title, err = resolve_spotify_to_mp3(url)
        if err:
            return None, None, f"Spotify resolve failed: {err}"
        fetch_url = mp3_url
        resolved_title = f"{show}: {ep_title}" if show else ep_title
        print(f"  → Spotify resolved: {resolved_title}")
    elif "podcasts.apple.com" in url:
        mp3_url, show, ep_title, err = resolve_apple_to_mp3(url)
        if err:
            return None, None, f"Apple resolve failed: {err}"
        fetch_url = mp3_url
        resolved_title = f"{show}: {ep_title}" if show else ep_title
        print(f"  → Apple resolved: {resolved_title}")

    with tempfile.TemporaryDirectory() as tmpdir:
        raw_out = os.path.join(tmpdir, "raw.%(ext)s")
        proc = subprocess.run(
            ["yt-dlp", "-x", "-o", raw_out, "--", fetch_url],
            capture_output=True, text=True, timeout=600,
        )
        if proc.returncode != 0:
            err_lines = (proc.stderr or "").strip().splitlines()
            return None, None, f"yt-dlp failed: {err_lines[-1] if err_lines else 'unknown'}"

        raw_files = glob.glob(os.path.join(tmpdir, "raw.*"))
        if not raw_files:
            return None, None, "no audio file produced"
        raw_audio = raw_files[0]

        audio_path = os.path.join(tmpdir, "audio.opus")
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", raw_audio,
             "-vn", "-ac", "1", "-ar", "16000",
             "-c:a", "libopus", "-b:a", "16k",
             "-application", "voip", "-vbr", "on",
             audio_path],
            capture_output=True, text=True, timeout=600,
        )
        if proc.returncode != 0:
            err_lines = (proc.stderr or "").strip().splitlines()
            return None, None, f"ffmpeg reencode failed: {err_lines[-1] if err_lines else 'unknown'}"

        size_mb = os.path.getsize(audio_path) / (1024 * 1024)
        if size_mb > 24:
            return None, None, f"audio still too large after compression ({size_mb:.1f}MB)"

        # Prefer the title we resolved from Spotify (has show + episode).
        # Otherwise ask yt-dlp for the title of the raw audio URL.
        title = resolved_title or "podcast"
        if not resolved_title:
            try:
                tp = subprocess.run(
                    ["yt-dlp", "--skip-download", "--print", "title", "--", url],
                    capture_output=True, text=True, timeout=30,
                )
                if tp.returncode == 0 and tp.stdout.strip():
                    title = tp.stdout.strip().splitlines()[0]
            except Exception:
                pass

        try:
            with open(audio_path, "rb") as f:
                r = requests.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {key}"},
                    files={"file": (os.path.basename(audio_path), f, "audio/opus")},
                    data={
                        "model": "whisper-large-v3-turbo",
                        "response_format": "verbose_json",
                    },
                    timeout=600,
                )
        except requests.exceptions.RequestException as e:
            return None, None, f"Groq unreachable ({type(e).__name__})"

        if r.status_code == 429:
            return None, None, "Groq rate limited (free-tier daily cap)"
        if not r.ok:
            return None, None, f"Groq HTTP {r.status_code}: {r.text[:200]}"

        try:
            groq_data = r.json()
        except ValueError:
            return None, None, "Groq returned non-JSON"

        segments = []
        for seg in groq_data.get("segments", []) or []:
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            start = float(seg.get("start", 0) or 0)
            end = float(seg.get("end", start) or start)
            segments.append({"text": text, "start": start, "duration": max(0.1, end - start)})

    return segments, title, None


_VTT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})\s*-->\s*"
    r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})"
)
_VTT_TAG_RE = re.compile(r"<[^>]+>")


def _parse_vtt(raw):
    """WebVTT text → [{text, start, duration}] in the same shape every other
    transcript path returns. Cue settings, styling tags, and the header block
    are dropped; consecutive lines inside one cue are joined with a space."""
    segments = []
    cur_start = cur_end = None
    cur_lines = []

    def flush():
        if cur_start is None:
            return
        text = " ".join(cur_lines).strip()
        text = _VTT_TAG_RE.sub("", text).strip()
        if text:
            segments.append({
                "text": text,
                "start": cur_start,
                "duration": max(0.1, cur_end - cur_start),
            })

    for line in raw.splitlines():
        line = line.strip()
        m = _VTT_TIME_RE.search(line)
        if m:
            flush()
            h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(g) for g in m.groups())
            cur_start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
            cur_end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
            cur_lines = []
            continue
        if not line or line == "WEBVTT" or line.startswith(("NOTE", "STYLE",
                                                            "REGION",
                                                            "X-TIMESTAMP-MAP")):
            continue
        if cur_start is not None:
            cur_lines.append(line)
    flush()
    return segments


def video_page_transcript_direct(url):
    """Cloud-native transcript for a news-site video page, straight from the
    site's own caption track. Costs no Groq quota, needs no Mac, and finishes in
    ~1.5s where transcribing the same 93-minute NYT video takes ~100s.

    Only MANUAL subtitle tracks are requested (no --write-auto-subs), so a
    machine-translated track can never be quoted — the same rule
    _pick_original_track enforces on the YouTube path, applied here by simply
    never asking for auto-generated tracks. Returns ({segments}, title, error).
    """
    import glob
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        out = os.path.join(tmpdir, "sub.%(ext)s")
        proc = subprocess.run(
            ["yt-dlp", "--skip-download",
             "--write-subs", "--sub-langs", "all", "--sub-format", "vtt",
             "-o", out, "--", url],
            capture_output=True, text=True, timeout=180,
        )
        if proc.returncode != 0:
            err_lines = (proc.stderr or "").strip().splitlines()
            return None, None, f"yt-dlp failed: {err_lines[-1] if err_lines else 'unknown'}"

        vtts = sorted(glob.glob(os.path.join(tmpdir, "sub.*.vtt")))
        if not vtts:
            return None, None, "no caption track on this video"

        # Prefer an English track when the site ships several; otherwise take
        # the first, which for a single-language news video is the original.
        chosen = next((p for p in vtts if os.path.basename(p) == "sub.en.vtt"),
                      None)
        if chosen is None:
            chosen = next((p for p in vtts
                           if os.path.basename(p).startswith("sub.en")), vtts[0])

        with open(chosen, encoding="utf-8", errors="replace") as f:
            segments = _parse_vtt(f.read())
        if not segments:
            return None, None, "caption track parsed to zero segments"

        title = None
        try:
            tp = subprocess.run(
                ["yt-dlp", "--skip-download", "--print", "title", "--", url],
                capture_output=True, text=True, timeout=60,
            )
            if tp.returncode == 0 and tp.stdout.strip():
                title = tp.stdout.strip().splitlines()[0]
        except Exception:
            pass

    return segments, title, None


def podcast_transcript_via_clipmaker(url):
    """Fetch podcast audio transcript by POSTing to ClipMaker's
    /api/podcast-transcript on the user's Mac. ClipMaker downloads the audio
    via yt-dlp and transcribes it with Groq's free Whisper endpoint. Returns
    ({segments}, title, error)."""
    base = os.environ.get("CLIPMAKER_URL", "").rstrip("/")
    if not base:
        return None, None, "CLIPMAKER_URL is not set"
    token = os.environ.get("CLIPMAKER_AUTH_TOKEN") or ""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        # Longer timeout — Whisper on a 60-min podcast can take ~30-60 sec.
        r = requests.post(f"{base}/api/podcast-transcript",
                          headers=headers, json={"url": url}, timeout=900)
    except requests.exceptions.RequestException as e:
        return None, None, f"ClipMaker unreachable — is your Mac on and the tunnel running? ({type(e).__name__})"

    if r.status_code == 401:
        return None, None, "ClipMaker rejected the auth token"
    if r.status_code == 429:
        return None, None, "Groq rate limited (free-tier daily cap likely hit)"
    if r.status_code >= 500:
        try:
            msg = r.json().get("error", r.text[:200])
        except Exception:
            msg = r.text[:200]
        return None, None, f"ClipMaker error: {msg}"
    if not r.ok:
        return None, None, f"HTTP {r.status_code}: {r.text[:200]}"

    data = r.json()
    return data.get("segments") or [], data.get("title") or "podcast", None


# ── Twitter/X ──────────────────────────────────────────────────────────────────

def _tweet_video_info(url):
    """(has_video, duration_seconds) for a tweet, via yt-dlp. (False, 0) if none.

    Costs one metadata probe (~2-4s) per tweet, which buys the difference
    between summarizing a 40-minute podcast episode and dismissing it on its
    promo text.
    """
    import subprocess
    try:
        proc = subprocess.run(
            ["yt-dlp", "--skip-download", "--print", "%(duration)s", "--", url],
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        return False, 0
    if proc.returncode != 0:
        return False, 0
    raw = (proc.stdout or "").strip().splitlines()
    if not raw:
        return False, 0
    try:
        return True, int(float(raw[-1].strip()))
    except (ValueError, TypeError):
        # A video with unknown duration is still a video.
        return True, 0


def fetch_tweet(url):
    """Fetch a tweet's text + author via Twitter's public oembed API.

    Returns {"text", "author_name", "author_handle", "has_video"} or None on
    failure (deleted / protected / suspended).
    """
    try:
        r = requests.get(
            "https://publish.twitter.com/oembed",
            params={"url": url, "omit_script": "true", "hide_thread": "true",
                    "dnt": "true"},
            timeout=15,
        )
    except requests.exceptions.RequestException as e:
        # Network-level failure — TransientError so we retry next tick.
        raise TransientError(f"tweet fetch network error: {type(e).__name__}")

    # 404 = tweet deleted / protected / suspended (permanent).
    if r.status_code == 404:
        return None
    # Transient upstream failures — 429 rate limit, 5xx — retry later.
    if r.status_code == 429 or r.status_code >= 500:
        raise TransientError(f"tweet fetch HTTP {r.status_code}")
    if not r.ok:
        print(f"  ! tweet fetch failed HTTP {r.status_code}", file=sys.stderr)
        return None
    try:
        data = r.json()
    except ValueError:
        return None

    html_body = data.get("html", "")
    # oembed HTML: <blockquote><p>tweet text with <a>links</a></p>&mdash; Author ...</blockquote>
    from html import unescape
    p_match = re.search(r"<p[^>]*>(.*?)</p>", html_body, re.DOTALL)
    if not p_match:
        return None
    text = re.sub(r"<[^>]+>", " ", p_match.group(1))
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()

    # Detect embedded video via the pic.twitter.com marker in the raw HTML.
    # Cheap heuristic — oembed doesn't tell us the media type directly.
    # Ask yt-dlp whether there is a video, instead of guessing from the oembed
    # HTML. The old heuristic was:
    #     has_video = "video.twimg.com" in html_body or "video/" in html_body
    # and X stopped putting either marker in that HTML, so it returned False for
    # EVERY tweet. On 2026-10-22 a Katie Miller Podcast tweet carrying a
    # 40-minute Bill Ackman episode was scored False and dismissed on its promo
    # blurb; a Daniel Lubetzky tweet with a 22-second clip likewise.
    #
    # yt-dlp is the right authority here because it is also what would do the
    # transcribing — if it cannot see a video, there is nothing to transcribe.
    has_video, video_duration = _tweet_video_info(url)

    author_name = data.get("author_name", "").strip()
    author_url = data.get("author_url", "") or ""
    handle_match = re.search(r"(?:twitter\.com|x\.com)/([^/]+)/?$", author_url)
    author_handle = handle_match.group(1) if handle_match else ""

    return {
        "text": text,
        "author_name": author_name,
        "author_handle": author_handle,
        "has_video": has_video,
        "video_duration": video_duration,
    }


TWEET_PROMPT = """You are analyzing a single tweet for a reporter at Jewish Insider, a \
publication covering Jewish, Israel, and Middle East policy, politics, and community affairs.

Tweet author: {author}
Tweet text: {text}

Judge whether this tweet is news-making from a JI editorial angle. News-making means:
  - Specific policy claim, commitment, or reversal
  - Controversial or notable statement about Israel, Iran, Gaza, Hamas, Hezbollah, \
antisemitism, U.S.-Israel relations, Congress, the administration, or upcoming races
  - Scoop, revelation, or first-time-said remark
  - Quotable pull-quote from a policymaker, expert, or public figure JI covers

NOT news-making:
  - Retweets with no added claim, generic partisan snark, unrelated topics
  - Pleasantries, self-promotion, personal life posts, off-beat topics

Return ONE JSON object:
{{
  "news_making": true/false,
  "headline": "news-headline-style one-liner, action/claim-focused, 15 words max. \
Empty string if not news-making.",
  "why": "one short sentence on what makes this news for JI, or why it isn't."
}}

Return ONLY the JSON object. No markdown fences.
"""


def summarize_tweet(tweet):
    author = tweet["author_name"]
    if tweet["author_handle"]:
        author = f"{author} (@{tweet['author_handle']})"
    prompt = TWEET_PROMPT.format(author=author, text=tweet["text"])
    return _gemini_json(prompt, max_tokens=512, want=dict)


def build_tweet_reply(tweet, verdict):
    author = tweet["author_name"] or "unknown author"
    handle = f" (@{tweet['author_handle']})" if tweet["author_handle"] else ""
    header = f"*Tweet from {_esc(author)}{_esc(handle)}*"
    tweet_quoted = "\n".join(f"> {_esc(line)}" for line in tweet["text"].split("\n"))

    if not verdict.get("news_making"):
        why = str(verdict.get("why", "")).strip()
        body = f"_Not obviously news-making — {_esc(why)}_" if why else "_Not obviously news-making._"
        return f"{header}\n\n{tweet_quoted}\n\n{body}"

    headline = _esc(str(verdict.get("headline", "")).strip())
    return f"{header}\n\n📌 {headline}\n\n{tweet_quoted}"


# ── YouTube helpers (continued) ────────────────────────────────────────────────

def format_transcript_for_llm(segments):
    """Convert transcript segments into timestamped lines for the LLM."""
    lines = []
    for seg in segments:
        start = int(seg["start"])
        m, s = start // 60, start % 60
        text = seg["text"].replace("\n", " ").strip()
        if text:
            lines.append(f"[{m:02d}:{s:02d}] {text}")
    return "\n".join(lines)


# ── Gemini summarizer ──────────────────────────────────────────────────────────

# One slow model must not be able to eat the whole step.
#
# 2026-11-18, run 44396116813: the poll step has an 8-minute timeout. A run
# reached "1114 segments, ~50387 chars" and then printed NOTHING for eight
# minutes before the runner killed it — six models x three attempts, every
# request unbounded, and not one log line saying which model was being tried.
#
# The kill is worse than it looks. Because the process dies mid-run, the retry
# counter for that link is never written to state, so the link comes back on
# the next tick with its attempt count unchanged: it retries forever, never
# reaches _MAX_RETRIES, and therefore never fires the give-up alert. A link
# that silently loops is exactly the failure mode these bots are supposed to
# have stopped having.
#
# So: bound a single request, bound the whole chain for one link, and print a
# line per model so the next hang names itself. The budget is sized against
# the 8-minute step with room for two links in one tick (2 x 200s = 400s).
_GEMINI_CALL_TIMEOUT_S = 75   # any single request
_GEMINI_BUDGET_S = 200        # the whole fallback chain, for one link


def _gemini_generate_with_retry(prompt, max_tokens=8192, video_url=None):
    """Call Gemini with retries + model fallback. Gemini's 'flash-latest' can
    hit 503 UNAVAILABLE (high demand). We retry with backoff, and if the fast
    model keeps failing, fall back to a lite variant.

    When `video_url` is a YouTube URL, the video is passed to Gemini as a
    file_data part and GOOGLE fetches it — this runner's IP never touches
    YouTube. That is the entire point: yt-dlp is bot-walled from GitHub's
    datacenter IPs (probe run 36031406872, 2026-09-24: 8/8 real news videos
    refused with "Sign in to confirm you're not a bot", across 5 runner IPs and
    5 configurations including a working PO-token provider and curl_cffi
    impersonation). Gemini is not, because the fetch happens on Google's side.
    """
    from google import genai
    from google.genai import types as gtypes
    from google.genai import errors as gerrors

    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    # timeout is MILLISECONDS here, and it applies to every request this
    # client makes — which is the point: the chain below cannot bound itself
    # if an individual call never returns.
    client = genai.Client(
        api_key=key,
        http_options=gtypes.HttpOptions(timeout=_GEMINI_CALL_TIMEOUT_S * 1000),
    )

    # Gemini's free tier is quota'd PER PROJECT **PER MODEL** (quotaId
    # GenerateRequestsPerDayPerProjectPerModel-FreeTier, 20/day as of
    # 2026-09-22). Every bot sharing this key therefore also shares one 20/day
    # bucket per model — on 2026-09-22 that was exhausted and JI, Circuit and a
    # third build all failed at once.
    #
    # Fix: give each bot its OWN primary model so they draw on separate buckets.
    # JI leads with gemini-3.6-flash, Circuit with gemini-3.5-flash, eJP with
    # gemini-3.7-flash, so no two bots drain the same bucket first.
    #
    # PINNED ON PURPOSE. "gemini-flash-latest" silently followed Google to
    # gemini-3.8-flash, whose free limit is far tighter — the quota shrank with
    # no code change, which is why the outage correlated with nothing in git.
    # Pinning means a future model move is a decision, not a surprise.
    # Each entry is a separate 20/day bucket, so the list IS the daily budget.
    # JI leads with 3.6-flash; Circuit leads with a different model so the two
    # bots don't drain the same bucket first. Order after the first entry is
    # shared — by the time a bot is that deep, capacity matters more than
    # politeness.
    models = [
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3.7-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
    ]
    if video_url:
        # response_mime_type alongside a video part is untested, so it is left
        # off here — _salvage_json already strips the ```json fences the probe
        # run returned, which is exactly what this would have prevented.
        config = gtypes.GenerateContentConfig(max_output_tokens=max_tokens)
        contents = gtypes.Content(parts=[
            gtypes.Part(file_data=gtypes.FileData(file_uri=video_url)),
            gtypes.Part(text=prompt),
        ])
    else:
        config = gtypes.GenerateContentConfig(
            response_mime_type="application/json",
            max_output_tokens=max_tokens,
        )
        contents = prompt

    # Network errors bubble up from google-genai's HTTP client (e.g.
    # RemoteProtocolError when Google's server drops the connection mid-response).
    # These are transient and worth retrying — same treatment as ServerError.
    #
    # WHICH client that is changed under us: google-genai < 3.0 depended on
    # httpx; 3.0.0 (released 2026-11-06 02:29 UTC) switched to httpx2 and made
    # httpx an optional extra. A bare `import httpx` then raised
    # ModuleNotFoundError, the catch-all in main() treated that as a permanent
    # per-link failure, and every link posted to all three bots after that
    # release was silently dropped while every workflow run still reported
    # success. Never name one of them unconditionally again — collect whichever
    # are actually installed.
    _transport_bases = []
    for _mod_name in ("httpx2", "httpx"):
        try:
            _transport_bases.append(__import__(_mod_name).TransportError)
        except Exception:
            pass
    _TRANSPORT_ERRORS = tuple(_transport_bases)

    last_err = None
    exhausted = []
    retired = []
    deadline = time.monotonic() + _GEMINI_BUDGET_S
    for model in models:
        if time.monotonic() >= deadline:
            print(f"  → gemini: {_GEMINI_BUDGET_S}s budget spent — not trying "
                  f"{model} or anything after it", file=sys.stderr)
            break
        print(f"  → gemini: trying {model}", file=sys.stderr)
        for attempt in range(3):
            try:
                return client.models.generate_content(
                    model=model, contents=contents, config=config,
                )
            except gerrors.ClientError as e:
                msg = str(e)
                if video_url:
                    # On the video tier ANY 4xx means "try the next model".
                    # Only gemini-3.6-flash is proven to ingest a YouTube URL
                    # (probe 36418484658, 2026-09-28: 4 successes incl. a
                    # 62-minute video in 76s). The other five were never
                    # observed succeeding OR refusing — both attempts drew a
                    # 503 overload — so a model that turns out not to support
                    # file_data would answer 400, and the shared `raise` below
                    # would kill the whole tier on the first such model instead
                    # of falling through to one that works.
                    print(f"  → gemini: {model} refused the video tier",
                          file=sys.stderr)
                    exhausted.append(model)
                    last_err = e
                    break
                if "RESOURCE_EXHAUSTED" in msg or "429" in msg:
                    # Quota, not a bad request. The free tier is metered per
                    # project PER MODEL, so the next model in the list has its
                    # own untouched bucket — moving on is the whole point of
                    # having a list. Previously this raised immediately, which
                    # made the fallback chain dead code the moment a daily
                    # quota ran out (2026-09-22: every bot failed at once with
                    # five usable models sitting unused behind the first).
                    print(f"  → gemini: {model} is out of daily quota",
                          file=sys.stderr)
                    exhausted.append(model)
                    last_err = e
                    break
                if "NOT_FOUND" in msg or "404" in msg:
                    # A 404 here names the MODEL, not the request. Google
                    # retires model names on its own schedule and the only
                    # symptom is this error at call time — nothing changes in
                    # git, so it looks like the bot broke by itself.
                    #
                    # It must be handled exactly like a quota 429: this model
                    # is unusable, the NEXT one is fine. Falling through to the
                    # `raise` below instead killed the entire chain on the
                    # first dead name. On 2026-11-18 gemini-3-flash-preview was
                    # retired while it sat at position 2 in JI's list and
                    # position 1 in Circuit's; gemini-3.6-flash ahead of it had
                    # just hit its daily quota, so one dead name took out four
                    # perfectly good models behind it and the bot stopped
                    # answering links in the channel.
                    #
                    # Tracked separately from `exhausted` because the remedy is
                    # different: a quota refills by itself, a retired name has
                    # to be edited out of the list. The give-up alert says so.
                    print(f"  → gemini: {model} NO LONGER EXISTS",
                          file=sys.stderr)
                    retired.append(model)
                    last_err = e
                    break
                # Any other 4xx — safety filter, malformed prompt, context too
                # long, wrong permission — is genuinely permanent. Retrying or
                # switching models sends the same bad request.
                raise
            except gerrors.ServerError as e:
                # 5xx means THIS MODEL is overloaded — a per-model condition,
                # like quota, not a network fault. So treat it like quota and
                # move on. The list exists precisely so we never have to beg
                # one model.
                #
                # It used to share the retry loop below, which is written for
                # network flakiness. Measured in run 44399100369: three
                # attempts against an overloaded gemini-3.7-flash cost 3m30s,
                # every one of them running out the 75s request timeout, while
                # gemini-3.1-flash-lite — the NEXT entry in the list — answered
                # the same 50k-char prompt in 3 seconds. The second link in
                # that tick spent its whole budget on the overloaded model and
                # never got to the one that works.
                last_err = e
                print(f"  → gemini: {model} overloaded ({type(e).__name__}) "
                      f"— next model", file=sys.stderr)
                break
            except _TRANSPORT_ERRORS as e:
                # httpx.TransportError is the BASE class for every network-level
                # failure: ConnectError, ConnectTimeout, ReadError, ReadTimeout,
                # WriteError, PoolTimeout, RemoteProtocolError, ProxyError.
                # Naming them individually left gaps — httpx.ReadError ("connection
                # reset by peer") escaped an earlier four-name list and crashed the
                # run. All of these are worth retrying; none is a bad request.
                #
                # These DO retry in place, unlike a 5xx above: a reset
                # connection says nothing about the model, so switching models
                # would not help and would burn a second daily bucket.
                last_err = e
                print(f"  → gemini: {model} {type(e).__name__} "
                      f"(attempt {attempt + 1}/3)", file=sys.stderr)
                # Sleep 4s, 12s before the next attempt within the same model —
                # but never sleep past the budget, which would spend the time
                # left on waiting rather than on the next model.
                nap = 4 * (attempt * 2 + 1)
                if attempt < 2 and time.monotonic() + nap < deadline:
                    time.sleep(nap)
                    continue
                # Otherwise fall through to the next model.
                break

    # Everything failed. Surface as TransientError either way so the caller
    # retries on a later tick rather than marking the URL permanently done —
    # an exhausted daily quota refills, and a silently dropped link never comes
    # back. This is the same class of bug as the 405 misclassification.
    if retired:
        # Deliberately loud and specific: this one needs a human to edit the
        # list, and a message that only said "quota" would send that human
        # looking for a quota that was never the problem.
        detail = (f" Quota was also exhausted on: {', '.join(exhausted)}."
                  if exhausted else "")
        raise TransientError(
            f"Gemini model(s) NO LONGER EXIST and must be removed from the "
            f"list in poll.py: {', '.join(retired)}.{detail} Nothing in the "
            f"fallback chain answered.")
    if exhausted:
        raise TransientError(
            f"Gemini daily quota exhausted on {len(exhausted)} model(s): "
            f"{', '.join(exhausted)} — will retry when quota resets")
    if time.monotonic() >= deadline:
        raise TransientError(
            f"Gemini spent its {_GEMINI_BUDGET_S}s budget without an answer"
            + (f" (last: {type(last_err).__name__}: {last_err})"
               if last_err else ""))
    raise TransientError(
        f"Gemini transient after retries: {type(last_err).__name__}: {last_err}"
        if last_err else "Gemini call failed for unknown reason")


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")
# Control characters are illegal inside a JSON string. Models occasionally emit
# a raw newline or tab inside a quoted value, which is exactly the kind of
# "Expecting value: line N column M" error that used to discard a link.
_BAD_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _salvage_json(raw, want=None):
    """Best-effort parse of a model's JSON reply. Returns the parsed value, or
    None if nothing usable could be recovered.

    `want` is the expected top-level type. It matters: the repairs below are
    tried cheapest-first, and the {...} slice fires before truncation recovery.
    On a reply truncated mid-array that slice yields the FIRST OBJECT ALONE,
    which parses fine as a dict and used to win — so a 5-moment reply cut short
    came back as one moment-shaped dict, failed the caller's isinstance check,
    and the whole reply was discarded with four recoverable moments in it.
    Skipping wrong-typed candidates lets the later, better repair win.
    """
    if not raw:
        return None
    for candidate in _json_candidates(raw):
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if want is not None and not isinstance(parsed, want):
            continue
        return parsed
    return None



def _complete_objects(text):
    """Yield the complete top-level {...} blocks in `text`, ignoring any
    unterminated one at the end. Brace-counting is string-aware so a brace
    inside a quoted value does not throw the depth off."""
    out, depth, start, in_str, esc = [], 0, None, False, False
    for pos, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = pos
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                out.append(text[start:pos + 1])
                start = None
            elif depth < 0:
                break
    return out


def _json_candidates(raw):
    """Progressively more aggressive repairs of a model JSON reply."""
    raw = raw.strip()
    yield raw
    stripped = _FENCE_RE.sub("", raw).strip()
    yield stripped
    # Slice to the outermost bracket pair — drops any prose the model wrapped
    # around the JSON ("Here are the moments: [...]  Hope this helps!").
    for open_c, close_c in (("[", "]"), ("{", "}")):
        i, j = stripped.find(open_c), stripped.rfind(close_c)
        if i != -1 and j > i:
            body = stripped[i:j + 1]
            yield body
            yield _BAD_CTRL_RE.sub(" ", body)
            # Trailing comma before a closing bracket.
            yield re.sub(r",(\s*[}\]])", r"\1",
                         _BAD_CTRL_RE.sub(" ", body))

    # TRUNCATION. If the model ran out of output budget mid-array there is no
    # closing bracket at all, so every repair above fails and the whole reply
    # is thrown away — including the four complete moments sitting in front of
    # the cut. Recover them. Four good moments beat a dropped link.
    i = stripped.find("[")
    if i != -1:
        yield "[" + ",".join(_complete_objects(stripped[i + 1:])) + "]"


def _gemini_json(prompt, max_tokens, want, attempts=3, video_url=None):
    """Call Gemini and parse its JSON reply, re-sampling on unparseable output.

    Gemini is NON-DETERMINISTIC, so a malformed reply is a transient hiccup,
    not a permanent property of the input — re-asking almost always works. The
    old code parsed once and let json.JSONDecodeError escape to main(), whose
    `except Exception` marks the message processed and drops it silently.
    That is how https://www.youtube.com/watch?v=GHF-Q6lvp0o was lost on
    2026-09-27 ("JSONDecodeError: Expecting value: line 10 column 17") after
    its transcript had already been fetched successfully: 1,462 segments
    retrieved, then thrown away over a formatting slip.

    `want` is the expected top-level type (list or dict). Raises TransientError
    when every attempt fails, so the caller's backoff retries later instead of
    discarding the link.
    """
    last_raw = ""
    for attempt in range(1, attempts + 1):
        response = _gemini_generate_with_retry(prompt, max_tokens=max_tokens,
                                               video_url=video_url)
        last_raw = (response.text or "").strip()
        parsed = _salvage_json(last_raw, want=want)
        if isinstance(parsed, want):
            if attempt > 1:
                print(f"  → model JSON recovered on attempt {attempt}")
            return parsed
        # Log what actually came back. Without this the failure reads as
        # "unparseable JSON" with no way to tell truncation from a preamble
        # from a refusal — which is exactly where Soahcftkj9o stalled on
        # 2026-09-28. Head AND tail: truncation is only visible at the end.
        head = last_raw[:300].replace("\n", "\\n")
        tail = last_raw[-200:].replace("\n", "\\n") if len(last_raw) > 300 else ""
        print(f"  ! model returned unparseable JSON (attempt {attempt}/{attempts}) "
              f"len={len(last_raw)}", file=sys.stderr)
        print(f"    head: {head!r}", file=sys.stderr)
        if tail:
            print(f"    tail: {tail!r}", file=sys.stderr)
    raise TransientError(
        f"Gemini returned unparseable JSON {attempts}x "
        f"(last reply started: {last_raw[:120]!r})")


def _is_allcaps(text, sample=20000, threshold=0.9):
    """True when a transcript is essentially all upper-case.

    Broadcast closed captions (CEA-608 and the tracks derived from it) are
    traditionally ALL CAPS. A Meet the Press interview on 2026-10-11 came
    through at 100% uppercase across 28,721 letters, and because the prompt
    requires quotes to appear VERBATIM in the transcript, every pull-quote
    posted to Slack shouted:

        "IDEALLY YOU PUT ONE OGRE ON A SPIKE."

    Checked on a sample rather than the whole transcript — the case of a
    caption track does not change halfway through, and these run to 60k+ chars.
    """
    letters = [c for c in text[:sample] if c.isalpha()]
    if len(letters) < 200:
        return False
    return sum(1 for c in letters if c.isupper()) / len(letters) >= threshold


# Appended ONLY for an all-caps source. Fixing the case in code would be worse
# than useless here: a blanket .lower()/.title() turns AIPAC into Aipac, I into
# i, and 9/11 into something else again. The model already knows which words
# are proper nouns and acronyms, so it does the restoring — and is told
# explicitly that this is the one thing it may change, so "verbatim" earlier in
# the prompt is not quietly contradicted.
_ALLCAPS_NOTE = """

IMPORTANT — THE TRANSCRIPT BELOW IS ALL UPPER-CASE.
That is an artifact of broadcast closed-captioning, not how anyone spoke. When
you quote it, restore natural sentence capitalisation: ordinary words lower
case, and proper nouns, acronyms and "I" capitalised as they normally would be
(AIPAC, Gaza, Netanyahu, Democrats, 9/11). Change NOTHING else — not a word,
not its order, not its punctuation. Case is the only thing you may alter.
"""


def summarize(transcript_text, video_title):
    prompt = SUMMARY_PROMPT.format(title=video_title, transcript=transcript_text)
    if _is_allcaps(transcript_text):
        print("  → source captions are ALL CAPS — asking for restored case")
        prompt += _ALLCAPS_NOTE
    return _gemini_json(prompt, max_tokens=4096, want=list)


# The video-tier prompt is DERIVED from SUMMARY_PROMPT rather than copied, so
# the JI beat rubric and the output schema live in exactly one place and cannot
# drift apart. The asserts make a future edit to SUMMARY_PROMPT fail loudly at
# import instead of silently leaving this prompt telling the model to quote
# from a transcript it was never given.
_T_BLOCK = "TRANSCRIPT (with [MM:SS] timestamps):\n{transcript}"
_V_BLOCK = (
    "You are given the VIDEO ITSELF — watch and listen to it directly.\n"
    "There is no transcript. Work out start_min/end_min from the video's own\n"
    "elapsed time."
)
_T_RULE = "  - Must appear VERBATIM in the transcript — do not paraphrase, condense, or clean up."
_V_RULE = ("  - Must be your faithful transcription of what is actually said on the audio — "
           "do not paraphrase, condense, or clean up. If you cannot hear it cleanly, "
           "use an empty string rather than guessing.")

# Working from audio rather than a transcript, the model reaches harder for
# beat-relevance. Tested on eJP with an off-beat video (Rahm Emanuel, US
# politics): the video tier reframed a blind-trust proposal for ELECTED
# OFFICIALS as "donor-advised funds in the nonprofit sector", and Trump's UAE
# crypto investment as a foreign donation threatening communal integrity —
# precisely what eJP's FILTER 1 exists to reject. The transcript path on the
# same video was also off-beat but did NOT invent a connection; it simply
# reported what was said. That difference is what this paragraph targets.
_V_GATE = """
BEFORE ANYTHING ELSE — the beat gate:
  - Judge relevance on what the speaker ACTUALLY said, not on what the topic
    could be connected to. Do not build a bridge from an off-beat statement to
    this publication's beat.
  - A claim is on-beat only if it would still be on-beat written out in plain
    words with no reframing. If you have to reinterpret what was said to make
    it fit, it does not fit.
  - [] is the right answer when the conversation genuinely is not about this
    beat. It is the WRONG answer for a conversation that plainly is — a long
    interview with a named figure on this publication's core subject will have
    notable moments in it, and returning nothing there is a miss, not caution.
    Judge the conversation, not the individual sentence.
"""

assert SUMMARY_PROMPT.count(_T_BLOCK) == 1, "SUMMARY_PROMPT transcript block moved"
assert SUMMARY_PROMPT.count(_T_RULE) == 1, "SUMMARY_PROMPT quote rule moved"
VIDEO_SUMMARY_PROMPT = (SUMMARY_PROMPT
                        .replace(_T_BLOCK, _V_BLOCK, 1)
                        .replace(_T_RULE, _V_RULE, 1)) + _V_GATE


def yt_moments_via_gemini_video(url, video_title):
    """Summarize a YouTube video by handing Gemini the URL and letting GOOGLE
    fetch it. Returns the same `moments` list summarize() returns.

    This exists because yt-dlp cannot reach YouTube from a GitHub Actions
    runner — 8/8 real news videos refused with "Sign in to confirm you're not a
    bot" across 5 runner IPs and 5 configurations (probe 36031406872). Google
    fetching the video on its own side sidesteps that completely, and costs no
    youtube-transcript.io quota and no Mac.

    Proven from a real Actions runner on 2026-09-28 (probe 36418484658,
    gemini-3.6-flash): 4 successes including bTJggsMK6uQ — the exact video
    yt-dlp was blocked on — in 27.7s, and a 62-minute video in 76.4s. The two
    failures in that run were HTTP 503 model-overload, not refusals.

    Raises TransientError on quota/overload so the caller retries on a later
    tick. It must NEVER return an empty list to mean failure: the YouTube
    branch treats a falsy result as "nothing news-making" and marks the link
    permanently done, which is the silent-drop that hid the dead ioapi quota
    for five weeks.
    """
    prompt = VIDEO_SUMMARY_PROMPT.format(title=video_title)
    # 8192, not 4096. Gemini 3 spends output budget on internal reasoning
    # before it writes anything, and a long video makes it think longer — so
    # the reply can be cut off mid-array with the budget nominally unspent on
    # content. Soahcftkj9o (81 min) returned unparseable JSON on one run and
    # parsed fine on the next, which is what a budget right at the edge looks
    # like.
    moments = _gemini_json(prompt, max_tokens=8192, want=list, video_url=url)
    if not moments:
        # An empty list closes the link PERMANENTLY — process_url reads it as
        # "nothing news-making", marks the message processed and never looks at
        # it again. That is far too final to rest on one sample from a
        # non-deterministic model.
        #
        # Max's 81-minute Caroline Glick interview was closed exactly this way
        # on 2026-09-30 at 03:28: no error, no retry, nothing posted — while a
        # manual run of the same video and code returned five on-beat moments.
        # One re-sample would have caught it.
        print("  → Gemini video returned nothing — re-sampling once before "
              "accepting that")
        moments = _gemini_json(prompt, max_tokens=8192, want=list, video_url=url)
        if moments:
            print(f"  → second sample found {len(moments)} — first was a bad draw")
    return moments


# ── Article fetch + summary ────────────────────────────────────────────────────

ARTICLE_PROMPT = """You are analyzing a news article for a reporter at Jewish Insider, \
a publication covering Jewish, Israel, and Middle East policy, politics, and community affairs. \
Surface the NOTABLE POINTS a JI editor would flag in Slack.

What counts as notable — same JI-beat rubric as our video summaries:
  - Specific policy claims, commitments, or reversals
  - News-making statements on Israel, Iran, Gaza, Hamas, Hezbollah, antisemitism, \
U.S.-Israel relations, Congress, the administration, upcoming races
  - Quotable pull-quotes that stand on their own
  - Scoops, revelations, first-time-said remarks

Article title: {title}

ARTICLE TEXT:
{text}

Return a JSON array of EXACTLY 5 items (aim for 5 even if you have to stretch to include a fifth notable point — surface the best 5 you can find). Each item:
{{
  "headline": "news-headline-style one-liner packed with specifics a JI editor would want at-a-glance",
  "quote": "a direct verbatim pull-quote from the article, under 200 chars, or empty string if no clean one exists",
  "quote_en": "English translation of that quote when the article is not in English, otherwise empty string"
}}

Rules for the headline:
  - Name specifics when reliable — which people, which groups/orgs, which bill numbers, which \
countries, which dollar amounts, which dates. If a specific is clearly stated in the article, \
include it. If it isn't, don't invent one; leave it out or hedge honestly.
  - Active voice, claim-focused. 20-30 words if specifics need it. No filler.

Rules for the quote:
  - Must appear VERBATIM in the article text — do not paraphrase or clean up.
  - Under 200 chars. Empty string if no clean pull-quote exists.
  - LANGUAGE: "quote" stays in the language the article is written in. Never translate it in place.
  - "quote_en": when the article is NOT in English, put a faithful, literal English translation of that exact quote here. Empty string when the article is already English.
  - The headline is always written in English.

If there are truly no notable moments, return [].
Return ONLY the JSON array. No markdown fences.
"""


# Curated User-Agent — real Chrome string, less likely to be blocked than a bare requests default.
_BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")


def fetch_article(url):
    """Fetch and extract article text. Returns {"title", "text"} or None.

    Works well for most news sites (CNN, AP, Politico, Axios, etc.). Fails on
    aggressive paywalls (NYTimes, WaPo, WSJ) that require auth cookies.
    """
    try:
        import trafilatura
    except ImportError:
        print("  ! trafilatura not installed", file=sys.stderr)
        return None

    try:
        r = requests.get(
            url,
            headers={"User-Agent": _BROWSER_UA,
                     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                     "Accept-Language": "en-US,en;q=0.9"},
            timeout=25,
            allow_redirects=True,
        )
    except requests.exceptions.RequestException as e:
        # Network-level failure (DNS, TLS, timeout, connection reset) — retry.
        raise TransientError(f"article fetch network error: {type(e).__name__}")

    # Transient upstream — retry.
    if r.status_code == 429 or r.status_code >= 500:
        raise TransientError(f"article fetch HTTP {r.status_code}")
    # Permanent — 4xx that isn't rate-limit (403 paywall, 404 gone).
    if r.status_code >= 400:
        print(f"  ! article fetch HTTP {r.status_code}", file=sys.stderr)
        return None

    try:
        extracted = trafilatura.extract(
            r.text, output_format="json", with_metadata=True,
        )
    except Exception as e:
        print(f"  ! trafilatura extract failed: {type(e).__name__}: {e}", file=sys.stderr)
        return None
    if not extracted:
        return None
    try:
        data = json.loads(extracted)
    except json.JSONDecodeError:
        return None
    text = (data.get("text") or "").strip()
    if len(text) < 300:
        # Anything shorter than ~300 chars is almost certainly a paywall stub
        # or a "please enable JS" placeholder — not a real article.
        return None
    return {"title": (data.get("title") or "").strip(), "text": text}


def summarize_article(text, article_title):
    prompt = ARTICLE_PROMPT.format(title=article_title, text=text[:60000])
    return _gemini_json(prompt, max_tokens=4096, want=list)


def _quote_lines(m):
    """Render a moment's pull-quote — both languages when there are two.

    A quote is only verifiable in the language it was spoken, so `quote` is
    never translated in place. But on 2026-12-01 an Arabic interview with
    Hamad bin Jassim al-Thani went to Slack as five English headlines over five
    Arabic quotes, and nobody in the channel could read the half that mattered.

    Both go out, each labelled. The translation is NEVER presented as the
    quote: on 2026-09-08 this bot put English words in Avril Haines's mouth
    that she had spoken in another language, and an unlabelled translation is
    exactly how a reporter ends up publishing one.
    """
    quote = str(m.get("quote", "")).strip()
    if not quote:
        return []
    english = str(m.get("quote_en", "")).strip()
    if not english or english == quote:
        return [f"    • “{_esc(quote)}”"]
    # The original gets its own line rather than trailing the English on one.
    # Right-to-left Arabic or Hebrew spliced into a left-to-right line moves
    # the quote marks and punctuation around on screen, so the quote appears
    # to start or end somewhere it does not.
    return [f"    • _English translation:_ “{_esc(english)}”",
            f"    • _As spoken:_ “{_esc(quote)}”"]


def build_article_reply(title, url, moments):
    if not moments:
        return f"Scanned *{_esc(title)}* — no clearly news-making points jumped out."
    from urllib.parse import urlparse
    host = urlparse(url).netloc.replace("www.", "")
    lines = [f"*Notable Points from “{_esc(title)}”* _({_esc(host)})_", ""]
    for i, m in enumerate(moments, 1):
        headline = _esc(str(m.get("headline", "")).strip())
        lines.append(f"{i}. *{headline}*")
        lines.extend(_quote_lines(m))
        lines.append("")  # blank line between clips for readability
    return "\n".join(lines).rstrip() + "\n".rstrip() + "\n"


# ── Reply formatting ───────────────────────────────────────────────────────────

def build_reply(title, moments, from_audio=False):
    if not moments:
        return f"Scanned *{_esc(title)}* — no clearly news-making moments jumped out."
    lines = [f"*Notable Moments from “{_esc(title)}”*", ""]
    if from_audio:
        # Say so. On every other tier the quote is lifted from a caption file,
        # so it can be checked against a source. On this tier there is no
        # transcript at all — the quote is the model's own transcription of the
        # audio. A reporter putting a name next to a quote needs to know which
        # of those two they are holding.
        lines.insert(1, "_Transcribed from audio by AI — verify quotes before"
                        " publishing._")
    for i, m in enumerate(moments, 1):
        s = int(m.get("start_min", 0))
        e = int(m.get("end_min", s))
        rng = f"{s}min" if s == e else f"{s}-{e}min"
        headline = _esc(str(m.get("headline", "")).strip())
        lines.append(f"{i}. *{headline}* ({rng})")
        lines.extend(_quote_lines(m))
        lines.append("")  # blank line between clips for readability
    return "\n".join(lines).rstrip() + "\n"


def _esc(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ── State ──────────────────────────────────────────────────────────────────────

def load_state():
    """Load watcher state, or return a fresh baseline. If the file EXISTS but
    is corrupt, back it up and fail loudly — silently resetting to first-run
    baseline would silently drop every URL from the last hour."""
    if not STATE_FILE.exists():
        return {"last_ts": None, "processed_ts": []}
    try:
        raw = STATE_FILE.read_text()
        return json.loads(raw)
    except Exception as e:
        # Preserve the corrupt file for post-mortem, then bail hard so the
        # workflow's Slack failure-alert fires.
        try:
            backup = STATE_FILE.with_suffix(".corrupt")
            STATE_FILE.rename(backup)
            print(f"  ! state file corrupt — moved to {backup}", file=sys.stderr)
        except Exception:
            pass
        raise RuntimeError(f"watcher_state.json is corrupt: {type(e).__name__}: {e}")


def save_state(state):
    """Atomic write: tempfile in same dir + os.replace so a mid-write kill
    can't leave a half-written file that load_state would choke on."""
    import os as _os
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    _os.replace(tmp, STATE_FILE)


# ── URL processing ─────────────────────────────────────────────────────────────

class TransientError(Exception):
    """Raised when a URL couldn't be processed for a reason that will likely
    resolve itself (Mac off, tunnel down, Gemini overloaded, network hiccup).

    Bubbles to the main loop, which does NOT advance the polling window past
    the message — so it gets retried on the next tick.
    """


# Substrings that indicate a failure that will likely resolve on its own —
# retry next tick instead of marking the message permanently done. Permanent
# failures (e.g. "no captions" from ClipMaker) return 200 with an empty
# segments list now, so they don't route through this classifier.
# Sentinel for youtube-transcript.io's monthly-allowance-exhausted response.
# Defined as a constant so the 402 branch, the transient classifier and the
# Slack alert all key off exactly the same string and can't drift apart.
YT_QUOTA_EXHAUSTED = (
    "youtube-transcript.io monthly quota exhausted (25/month free tier) — "
    "resets on the 1st; falling back to ClipMaker on the Mac until then"
)

_TRANSIENT_HINTS = (
    "monthly quota exhausted",         # ioapi 402 — refills on the 1st
    "ClipMaker unreachable",
    "ClipMaker rejected the auth token",
    "CLIPMAKER_URL is not set",
    "HTTP 5",                          # any 5xx from tunnel/ClipMaker/upstream
    "ClipMaker error:",                # ClipMaker returned a real 5xx (rare)
    "rate limited",                    # Groq / ioapi / etc. rate-limit strings
    "quota",                           # daily-cap / quota-exhausted messages
    "unreachable",                     # generic unreachable phrasing
    "Network",                         # requests.RequestException
    "Timeout",
    "Connection",
    "HTTP 429",                        # explicit 429 anywhere in the chain
)


def _is_transient(err_str):
    if not err_str:
        return False
    lower = err_str.lower()
    return any(h.lower() in lower for h in _TRANSIENT_HINTS)


# Set when the ioapi quota alert has already been raised in this process, so a
# run that processes several links warns at most once.
_quota_warned = False


# A link is retried on this schedule (_BACKOFF) and abandoned after this many
# attempts — 120+300+900+2700+3600 ≈ 2h30m of trying before giving up. Long
# enough to ride out a sleeping Mac, a tunnel rotation, or a Gemini outage;
# short enough that one poisoned link cannot pin the polling window forever.
_MAX_RETRIES = 6


def _warn_gave_up(slack, url, ts, err):
    """Report a link the bot is abandoning after exhausting its retries.

    Same restraint as _warn_quota_exhausted: always loud in the run log, and
    posts to Slack only when YT_QUOTA_ALERT_CHANNEL is explicitly configured.
    Without it this stays log-only, honouring the standing rule that these
    automations never invent channel chatter.
    """
    print(f"  !! GAVE UP on {url} (msg {ts}) after {_MAX_RETRIES} attempts: {err}",
          file=sys.stderr)
    channel = os.environ.get("YT_QUOTA_ALERT_CHANNEL") or ""
    if not channel or slack is None:
        return
    try:
        slack._call("chat.postMessage", json_body={
            "channel": channel,
            "text": (f":warning: gave up summarizing {url} after {_MAX_RETRIES} "
                     f"attempts over ~2.5h. Last error: {err}"),
            "unfurl_links": False,
            "unfurl_media": False,
        })
    except Exception as e:
        print(f"  ! give-up alert could not be posted: {type(e).__name__}", file=sys.stderr)


_STALE_AFTER_S = 900  # 15 min: ~30x the normal 25-30s chain interval


def _warn_was_down(slack, gap_s):
    """Say out loud that the bot had stopped, the moment it comes back.

    The self-chain IS the cadence here: each run dispatches the next, roughly
    every 25-30s. Lose one dispatch and the bot simply stops. Every run that
    already happened is green, the workflow still shows "active", and nothing
    anywhere says the thing is dead.

    The chain step's comment claims "schedule cron will recover". Measured on
    2026-11-25, that is not true in any useful sense: GitHub throttles a */5
    cron on a busy repo down to roughly ONE FIRING EVERY EIGHT HOURS (observed
    firings 18:15Z, 02:37Z, 11:44Z). So the chain died at 15:43Z and the bot
    was still dead four hours later, discovered only because a human noticed
    missing bullets.

    This cannot restart a dead bot — nothing running inside the dead bot can.
    What it does is make the outage self-reported the moment anything revives
    it, so the user hears it from the bot rather than from absent output.
    """
    mins = int(gap_s // 60)
    print(f"  !! bot had stopped: no run for ~{mins} min", file=sys.stderr)
    channel = os.environ.get("YT_QUOTA_ALERT_CHANNEL") or ""
    if not channel or slack is None:
        return
    try:
        slack._call("chat.postMessage", json_body={
            "channel": channel,
            "text": (f":warning: podcast summarizer had stopped for ~{mins} "
                     f"minutes and has just started again. Links posted during "
                     f"that window are being picked up now. If you see this "
                     f"often, the self-chain is dropping dispatches and the bot "
                     f"needs an external trigger."),
            "unfurl_links": False,
            "unfurl_media": False,
        })
    except Exception as e:
        print(f"  ! downtime alert could not be posted: {type(e).__name__}",
              file=sys.stderr)


def _warn_quota_exhausted(slack):
    """Make an exhausted monthly allowance visible instead of silent.

    Deliberately restrained. Standing rule for these bots is that automations
    post only what was asked for and never invent channel chatter, so this:
      - writes a loud line to the run log every time (free, no noise), and
      - posts to Slack at most ONCE per process, and only when the caller
        explicitly opted in via YT_QUOTA_ALERT_CHANNEL.
    With no channel configured it stays log-only, and the non-zero exit at the
    end of main() is what makes GitHub email the repo owner — the same
    escalation path the eJP newswire uses.
    """
    global _quota_warned
    if _quota_warned:
        return
    _quota_warned = True
    print(f"  !! QUOTA: {YT_QUOTA_EXHAUSTED}", file=sys.stderr)

    channel = os.environ.get("YT_QUOTA_ALERT_CHANNEL") or ""
    if not channel or slack is None:
        return
    try:
        slack._call("chat.postMessage", json_body={
            "channel": channel,
            "text": (":warning: youtube-transcript.io monthly allowance is used up "
                     "(free tier: 25/month, resets on the 1st). YouTube links now "
                     "fall through to the Gemini video tier, which needs no Mac and "
                     "no tunnel — nothing for you to do. The only difference is that "
                     "those summaries are transcribed from audio rather than a "
                     "caption file, and say so, so verify quotes before publishing."),
            "unfurl_links": False,
            "unfurl_media": False,
        })
    except Exception as e:
        # An alert that fails must never take down the run it is warning about.
        print(f"  ! quota alert could not be posted: {type(e).__name__}", file=sys.stderr)


def _deliver(reply, is_summary, dry_run, slack, thread_ts):
    """Post a finished reply, or print it on a dry run. Returns what
    process_url returns.

    This exists because main() calls process_url() and DISCARDS its return
    value — posting is a side effect here, not something the caller does with
    the result. So any branch that builds a reply and returns early skips
    posting and silently bins a perfectly good summary.

    That is exactly what the Gemini video tier did from 2026-09-28 to
    2026-10-15: runs logged "5 notable moments (Gemini video)", exited success,
    and posted nothing. It hid for weeks because links WITH captions take tier
    1, which falls through to the shared tail correctly.

    Every branch that produces a reply must return through here.
    """
    if dry_run or not slack:
        print("--- REPLY ---")
        print(reply)
        print("-------------")
    else:
        slack.post_reply(thread_ts, reply, broadcast=is_summary)
        print(f"  → posted reply in thread {thread_ts} (broadcast={is_summary})")
    return reply, is_summary


def process_url(url, dry_run=False, slack=None, thread_ts=None):
    """Fetch transcript/tweet/article, summarize, post to Slack.

    Returns (reply_or_none, is_summary):
      - (reply, True)  → real summary, post + broadcast, mark processed
      - (reply, False) → non-summary content (currently unused — nothing posts
                         on failure per the "silent retry" behavior)
      - (None, False)  → nothing to do (unsupported URL, or nothing news-making)

    Raises TransientError if the bot literally couldn't run (Mac off, Gemini
    503, etc.) — main loop retries next tick without posting anything.
    """
    yt_match = YOUTUBE_RE.search(url)
    tweet_match = TWEET_RE.search(url)
    pod_match = PODCAST_RE.search(url)
    video_match = VIDEO_PAGE_RE.search(url) if not (yt_match or tweet_match or pod_match) else None
    article_match = (ARTICLE_RE.search(url)
                     if not (yt_match or tweet_match or pod_match or video_match) else None)

    if yt_match:
        video_id = yt_match.group(1)
        print(f"  → YouTube video {video_id}")
        # Set if the Gemini tier fails in a way that is worth retrying, so a
        # later permanent failure on the Mac cannot silently discard the link.
        gemini_transient = None
        # Tier 1: youtube-transcript.io — the only tier that yields a real
        # caption file, so the only one whose pull-quotes can be checked
        # against a source. Free tier is 25 per MONTH, resetting on the 1st,
        # against a channel that runs 30-40 links a month: structurally short,
        # so tiers 2 and 3 are the normal case, not the exception.
        segments, cm_title, err = yt_transcript_via_ioapi(video_id)
        if err:
            print(f"  → ioapi failed: {err}")
            if err is YT_QUOTA_EXHAUSTED or "monthly quota exhausted" in err:
                # Surface it once per run. Silence here is exactly what let the
                # quota sit dead from 2026-08-18 to 2026-09-23 while every link
                # limped through the Mac — which then became a single point of
                # failure the moment its tunnel died.
                _warn_quota_exhausted(slack)

            # TIER 2 — hand the URL to Gemini and let Google fetch the video.
            # No quota, no Mac, no tunnel. Tried BEFORE ClipMaker because it is
            # the only remaining path with no single point of failure: the Mac
            # being awake, the tunnel being alive, and the CLIPMAKER_URL secret
            # being current are three separate things that must all hold, and
            # on 2026-09-27 the third one failed for 3h51m.
            #
            # Returns moments directly — there is no transcript to summarize.
            try:
                if os.environ.get("SKIP_GEMINI_VIDEO"):
                    # Debug escape hatch so the Mac/transcript path can be
                    # exercised on its own and compared against this tier. Added
                    # because eJP's video-tier output on an off-beat video
                    # contained fabricated philanthropy angles, and there was no
                    # way to tell whether the transcript path does the same.
                    raise TransientError("SKIP_GEMINI_VIDEO set — skipping tier 2")
                title = yt_title(video_id) or "video"
                moments = yt_moments_via_gemini_video(url, title)
                if moments:
                    print(f"  → {len(moments)} notable moments (Gemini video)")
                    # Through _deliver, NOT a bare return — see its docstring.
                    return _deliver(build_reply(title, moments, from_audio=True),
                                    True, dry_run, slack, thread_ts)
                print("  → Gemini video: nothing news-making")
                return None, False
            except TransientError as e:
                # Quota or 503 across all six models. Fall through to the Mac
                # rather than giving up — ClipMaker has no daily cap.
                print(f"  → Gemini video tier unavailable: {e} — falling back to Mac")
                gemini_transient = e

            segments, cm_title, err = yt_transcript_via_clipmaker(url)
            if err and _is_transient(err):
                raise TransientError(f"YT transcript unreachable (all paths): {err}")
            if (err or not segments) and gemini_transient is not None:
                # NOTE the `or not segments`. ClipMaker answers 200 with an
                # empty segment list when yt-dlp finds no caption file at all —
                # which is what a LIVE stream looks like, since a broadcast in
                # progress has no finished captions. That returns err=None, so
                # a guard that tested `err` alone fell straight through to the
                # permanent branch and printed "no transcript (permanent): no
                # segments". On 2026-11-17 that silently discarded a live
                # Atlantic Summit stream while the Gemini quota happened to be
                # exhausted. An empty result and an error mean the same thing
                # here: this tier produced nothing.
                #
                # Gemini failed TRANSIENTLY and only then did the Mac fail. The
                # Mac's failure may genuinely be permanent for this video (no
                # captions, Whisper timeout on a long one), but Gemini's was
                # not — and Gemini can summarize a video with no captions at
                # all. Dropping the link here discards a tier that is merely
                # having a bad minute.
                #
                # This is what lost Max's Caroline Glick video on 2026-09-28:
                # the Gemini reply came back unparseable, the Mac could not
                # finish an 81-minute video either, and the link was marked
                # processed with no reply and no retry. Retrying costs one tick
                # and usually works — that same video summarized cleanly on the
                # very next attempt.
                raise TransientError(
                    f"YT transcript failed on every tier; Gemini's failure was "
                    f"transient so this is worth retrying: {gemini_transient}")
        if err or not segments:
            # Every tier gave a permanent failure — video may have no captions,
            # be region-locked, or removed. Skip silently.
            print(f"  → no transcript (permanent): {err or 'no segments'}")
            return None, False
        title = cm_title if cm_title and cm_title != "video" else yt_title(video_id)
        transcript_text = format_transcript_for_llm(segments)
        print(f"  → {len(segments)} segments, ~{len(transcript_text)} chars")
        moments = summarize(transcript_text, title)
        print(f"  → {len(moments)} notable moments")
        if not moments:
            return None, False
        reply = build_reply(title, moments)
        is_summary = True
    elif tweet_match:
        tweet_id = tweet_match.group(1)
        print(f"  → Tweet {tweet_id}")
        tweet = fetch_tweet(url)
        if not tweet:
            print("  → tweet fetch failed — deleted/protected/suspended (permanent)")
            return None, False
        # Video-only tweets: transcribe the video (yt-dlp handles X.com URLs)
        # and summarize like a podcast/YouTube video into 5 Notable Moments.
        # Transcribe when there is a video worth transcribing. The old test was
        # `has_video and len(text) < 40`, which meant a video tweet with a
        # proper caption could never qualify — and a podcast episode always has
        # a proper caption. A 40-minute Bill Ackman interview was judged on the
        # words "This week on the Katie Miller Podcast:" and dropped.
        #
        # Long video: transcribe it, whatever the caption says.
        # Short video with almost no caption: transcribe it, as before — the
        #   caption cannot carry the meaning on its own.
        # Otherwise: judge the tweet text, which is the right call for a clip
        #   posted to make a point the caption already states.
        _vid_dur = tweet.get("video_duration") or 0
        if tweet["has_video"] and (_vid_dur >= 120 or len(tweet["text"]) < 40):
            print(f"  → tweet video ({_vid_dur}s) — transcribing")
            segments, _t, err = podcast_transcript_direct(url)
            if err:
                if _is_transient(err):
                    raise TransientError(f"tweet video transient: {err}")
                print(f"  → tweet video transcript failed (permanent): {err}")
                return None, False
            if not segments:
                print("  → tweet video: no segments")
                return None, False
            handle = tweet["author_handle"] or "unknown"
            author = tweet["author_name"] or handle
            title = f"{author} (@{handle}) video tweet"
            transcript_text = format_transcript_for_llm(segments)
            print(f"  → {len(segments)} segments, ~{len(transcript_text)} chars")
            moments = summarize(transcript_text, title)
            print(f"  → {len(moments)} notable moments")
            if not moments:
                return None, False
            reply = build_reply(title, moments)
            is_summary = True
        else:
            verdict = summarize_tweet(tweet)
            print(f"  → news_making={verdict.get('news_making')}")
            if not verdict.get("news_making"):
                return None, False
            reply = build_tweet_reply(tweet, verdict)
            is_summary = True
    elif video_match:
        print(f"  → Video page {url}")
        # A news-site video page. The words are in the audio, not the HTML, so
        # this takes the transcript path, not the article path. Three tiers,
        # cheapest first:
        #   1. the site's own caption track  — free, ~1.5s, no Mac, no Groq
        #   2. cloud yt-dlp + Groq Whisper   — no Mac, costs Groq quota
        #   3. ClipMaker on the Mac          — residential IP, last resort
        segments, vid_title, err = video_page_transcript_direct(url)
        if err:
            print(f"  → captions unavailable: {err} — transcribing audio")
            segments, vid_title, err = podcast_transcript_direct(url)
        if err:
            print(f"  → direct path failed: {err} — falling back to Mac")
            segments, vid_title, err = yt_transcript_via_clipmaker(url)
            if err and _is_transient(err):
                raise TransientError(f"Video transcript unreachable (all paths): {err}")
        if err or not segments:
            print(f"  → video transcript unavailable (permanent): {err or 'no segments'}")
            return None, False
        title = vid_title if vid_title and vid_title != "video" else url
        transcript_text = format_transcript_for_llm(segments)
        print(f"  → {len(segments)} segments, ~{len(transcript_text)} chars")
        moments = summarize(transcript_text, title)
        print(f"  → {len(moments)} notable moments")
        if not moments:
            return None, False
        reply = build_reply(title, moments)
        is_summary = True
    elif article_match:
        print(f"  → Article {url}")
        article = fetch_article(url)
        if not article:
            # Paywall, JS-required site, extraction failure. Permanent skip.
            print("  → article fetch/extract failed (paywall / permanent)")
            return None, False
        title = article["title"] or url
        print(f"  → {len(article['text'])} chars of article text")
        moments = summarize_article(article["text"], title)
        print(f"  → {len(moments)} notable moments")
        if not moments:
            return None, False
        reply = build_article_reply(title, url, moments)
        is_summary = True
    elif pod_match:
        print(f"  → Podcast {url}")
        # Try cloud-native first (no Mac needed). Fall back to ClipMaker on
        # Mac if the direct path fails — usually because Groq is down or
        # yt-dlp missing from the runner.
        segments, pod_title, err = podcast_transcript_direct(url)
        if err:
            print(f"  → direct path failed: {err} — falling back to Mac")
            segments, pod_title, err = podcast_transcript_via_clipmaker(url)
            if err and _is_transient(err):
                raise TransientError(f"Podcast transcript unreachable (both paths): {err}")
        if err or not segments:
            print(f"  → podcast transcript unavailable (permanent): {err or 'no segments'}")
            return None, False
        title = pod_title or "podcast"
        transcript_text = format_transcript_for_llm(segments)
        print(f"  → {len(segments)} segments, ~{len(transcript_text)} chars")
        moments = summarize(transcript_text, title)
        print(f"  → {len(moments)} notable moments")
        if not moments:
            return None, False
        reply = build_reply(title, moments)
        is_summary = True
    else:
        return None, False

    return _deliver(reply, is_summary, dry_run, slack, thread_ts)


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="Print replies instead of posting to Slack.")
    parser.add_argument("--url", help="Process one URL and exit (implies --dry-run).")
    parser.add_argument(
        "--post-thread-ts", default=None,
        help="With --url: actually POST the summary into this Slack thread "
             "instead of only printing it. Recovers a link the poller missed, "
             "without touching watcher_state.json.")
    parser.add_argument("--window-hours", type=int, default=None,
                        help="Override baseline window on first run (default: 1 hour).")
    args = parser.parse_args()

    if args.url:
        # A Slack client is passed even in dry-run so the failure-alert path is
        # exercised for real. process_url never posts a summary itself — main()
        # does — so this stays a dry run for the summary while still proving
        # that _warn_quota_exhausted can actually reach its destination.
        # Without this the alert wiring could only ever be tested in production.
        probe_slack = None
        try:
            probe_slack = Slack()
            if not (probe_slack.token and probe_slack.channel):
                probe_slack = None
        except Exception:
            probe_slack = None
        # Print the reply. Without this a dry run reported only "→ 5 notable
        # moments" and there was no way to check what it would actually post —
        # which is the entire reason to have a dry run.
        reply, is_summary = process_url(args.url, dry_run=True, slack=probe_slack)

        # --post-thread-ts turns this into the recovery tool the poller needs.
        #
        # Hand-editing watcher_state.json to re-queue a link DOES NOT WORK: the
        # poller loads state at checkout, holds it in memory for the whole run,
        # and writes the entire file back at the end. A run starts every ~30s,
        # so any external edit is overwritten by a run that checked out before
        # it landed. Two re-queues of Max's Caroline Glick video on 2026-09-30
        # were silently reverted this way (commits 54dbde4 and f180e13, undone
        # by 0a8ece4 and b1594e0) and the link was never re-processed at all.
        #
        # Posting straight into the thread sidesteps state entirely: no race,
        # nothing to revert, and it does exactly what the poller would have.
        if args.post_thread_ts:
            if not reply:
                print("nothing to post — this URL produced no summary")
                return
            if probe_slack is None:
                sys.exit("--post-thread-ts needs SLACK_BOT_TOKEN and SLACK_CHANNEL_ID")
            probe_slack.post_reply(args.post_thread_ts, reply, broadcast=is_summary)
            print(f"POSTED into thread {args.post_thread_ts} "
                  f"(broadcast={is_summary})")
            return

        print("\n" + "=" * 70)
        print(f"DRY RUN — would post (is_summary={is_summary}):")
        print("=" * 70)
        print(reply if reply else "(nothing — link skipped)")
        return

    slack = Slack()
    if not slack.token or not slack.channel:
        sys.exit("Missing SLACK_BOT_TOKEN or SLACK_CHANNEL_ID.")
    bot_user_id = slack.whoami().get("user_id")

    state = load_state()
    now = time.time()

    # Heartbeat. last_run_at is written every run; a gap much larger than the
    # chain interval means the bot was dead, not idle, and that is worth
    # saying. Checked before any work so the alert goes out even if this run
    # then fails for its own reasons.
    _prev_run = state.get("last_run_at")
    if _prev_run and not args.dry_run:
        try:
            _gap = now - float(_prev_run)
        except (TypeError, ValueError):
            _gap = 0
        if _gap > _STALE_AFTER_S:
            _warn_was_down(slack, _gap)
    state["last_run_at"] = now

    baseline_window = (args.window_hours or 1) * 3600
    since = state.get("last_ts") or f"{now - baseline_window:.6f}"
    first_run = not state.get("last_ts")

    print(f"Polling since ts={since} ({'first run baseline' if first_run else 'resume'})")
    try:
        history = slack.history(since)
    except RuntimeError as e:
        # not_in_channel: the app is installed and the token is valid, but nobody
        # has run `/invite @<bot>` in the target channel yet. That is a setup step,
        # not a fault — exit 0 with an instruction instead of failing ~2,800 runs a
        # day. eJP crashed on exactly this from 2026-09-22 to 2026-09-25; the guard
        # existed in circuit-podcast-summarizer but was never ported here, so eJP
        # (scaffolded from this file) inherited the gap.
        if "not_in_channel" in str(e):
            print(f"Bot is not in channel {slack.channel} yet — run "
                  f"`/invite @<bot name>` in that channel; this will start "
                  f"working on the next tick.")
            return
        raise

    messages = history.get("messages", [])
    print(f"  → {len(messages)} messages in window")

    processed = set(state.get("processed_ts", []))

    # Per-message retry backoff. Runs tick every ~30s, so without this a link
    # that keeps failing re-calls the metered APIs (Gemini, youtube-transcript)
    # twice a minute forever. On 2026-09-22 three stuck links drained a fresh
    # 20/day Gemini key inside minutes and blocked their own recovery — the
    # retry was burning the quota it was waiting on.
    #
    # retry_after maps message ts -> unix time before which we skip it, and
    # retry_count -> how many transient failures it has had. Backoff is
    # 2m, 5m, 15m, 45m, then hourly. A transcript or quota outage now costs a
    # handful of calls an hour instead of ~120.
    retry_after = dict(state.get("retry_after", {}))
    retry_count = dict(state.get("retry_count", {}))
    _BACKOFF = [120, 300, 900, 2700, 3600]
    now_ts = time.time()

    # Track the newest ts we can safely advance the polling window past.
    # We only advance past a message if it's been fully handled (processed,
    # baseline-skipped, or contains no URL we care about). If a message
    # failed, `advanceable_ts` freezes at the previous value so next tick
    # will re-fetch that message and retry.
    advanceable_ts = float(since)
    any_failed = False

    # Slack returns newest-first — process oldest-first so replies land in order.
    for msg in reversed(messages):
        ts = msg["ts"]
        ts_f = float(ts)
        if ts in processed:
            if not any_failed:
                advanceable_ts = max(advanceable_ts, ts_f)
            continue
        # Still cooling off from a previous transient failure. Skip without
        # touching any metered API, and hold the watermark so it stays in the
        # window for the next attempt.
        if now_ts < retry_after.get(ts, 0):
            wait = int(retry_after[ts] - now_ts)
            print(f"  ⏸ {ts} backing off {wait}s "
                  f"(attempt {retry_count.get(ts, 0)}) — skipping this tick")
            any_failed = True
            continue
        # Skip messages from the bot itself + other bots.
        if msg.get("user") == bot_user_id or msg.get("bot_id"):
            if not any_failed:
                advanceable_ts = max(advanceable_ts, ts_f)
            continue
        text = msg.get("text", "") or ""
        # Slack encodes & / < / > in message text — decode so URL regexes match
        # (e.g. `watch?app=desktop&amp;v=abc` needs to become `...&v=abc`).
        from html import unescape as _unescape
        text = _unescape(text)
        if not (YOUTUBE_RE.search(text) or TWEET_RE.search(text) or PODCAST_RE.search(text) or ARTICLE_RE.search(text)):
            if not any_failed:
                advanceable_ts = max(advanceable_ts, ts_f)
            continue

        # Baseline the very first run: mark as processed but don't post.
        if first_run and not args.dry_run:
            print(f"  (baseline) skip {ts}")
            processed.add(ts)
            if not any_failed:
                advanceable_ts = max(advanceable_ts, ts_f)
            continue

        # Belt-and-suspenders duplicate-prevention: if the bot already replied
        # in this thread (from a prior workflow run whose state-commit lost a
        # race, etc.), skip. Marks as processed so we don't keep re-checking.
        if not args.dry_run and slack.thread_has_bot_reply(ts, bot_user_id):
            print(f"  (already replied in-thread) skip {ts}")
            processed.add(ts)
            if not any_failed:
                advanceable_ts = max(advanceable_ts, ts_f)
            continue

        # First supported URL per message — one summary per post.
        url_match = YOUTUBE_RE.search(text) or TWEET_RE.search(text) or PODCAST_RE.search(text) or ARTICLE_RE.search(text)
        url = url_match.group(0).rstrip(_URL_TRAILING_JUNK)
        print(f"[{ts}] processing: {url}")
        try:
            process_url(url, dry_run=args.dry_run, slack=slack, thread_ts=ts)
            # Mark processed on both success AND permanent failure — bot did
            # what it could, no point retrying (paywall won't unpaywall itself).
            processed.add(ts)
            if not any_failed:
                advanceable_ts = max(advanceable_ts, ts_f)
        except TransientError as e:
            n = retry_count.get(ts, 0)
            if n + 1 >= _MAX_RETRIES:
                # Give up, but LOUDLY and only after ~2.5 hours of trying.
                # Without this cap retry_count grew forever at the 3600s
                # ceiling, and because a failed message freezes
                # advanceable_ts, one permanently-broken link would pin the
                # polling window behind it and stall every link posted after.
                print(f"  ✗ giving up after {n + 1} attempts: {e}",
                      file=sys.stderr)
                _warn_gave_up(slack, url, ts, e)
                processed.add(ts)
                retry_after.pop(ts, None)
                retry_count.pop(ts, None)
                continue
            delay = _BACKOFF[min(n, len(_BACKOFF) - 1)]
            retry_count[ts] = n + 1
            retry_after[ts] = now_ts + delay
            print(f"  ! transient — retry in {delay}s (attempt {n + 1}): {e}",
                  file=sys.stderr)
            # Silent: no reply posted, ts not marked. Next tick fetches this
            # message again and tries again. When your Mac / tunnel / Gemini
            # comes back, the summary posts as if nothing happened.
            any_failed = True
        except Exception as e:
            # Unknown failure: a Gemini 4xx, malformed LLM output, or a broken
            # environment. This used to mark the link processed and move on in
            # SILENCE, on the theory that an unknown error is deterministic and
            # retrying would only freeze the watermark.
            #
            # That theory cost five days of output. When google-genai 3.0
            # swapped httpx for httpx2 on 2026-11-06, every link raised
            # ModuleNotFoundError here and was discarded — no reply, no alert,
            # and ~2,600 green workflow runs a day saying everything was fine.
            # An environment break is not deterministic; it is transient on the
            # scale of "until someone deploys a fix".
            #
            # So unknown errors now get the same bounded retry as declared
            # transient ones: ~2.5 hours, then a loud give-up DM. The watermark
            # still cannot freeze, because _MAX_RETRIES ends every link one way
            # or the other — but nothing disappears quietly any more.
            n = retry_count.get(ts, 0)
            if n + 1 >= _MAX_RETRIES:
                print(f"  ✗ giving up after {n + 1} attempts: "
                      f"{type(e).__name__}: {e}", file=sys.stderr)
                _warn_gave_up(slack, url, ts, e)
                processed.add(ts)
                retry_after.pop(ts, None)
                retry_count.pop(ts, None)
                continue
            delay = _BACKOFF[min(n, len(_BACKOFF) - 1)]
            retry_count[ts] = n + 1
            retry_after[ts] = now_ts + delay
            print(f"  ! unexpected failure — retry in {delay}s "
                  f"(attempt {n + 1}): {type(e).__name__}: {e}",
                  file=sys.stderr)
            any_failed = True

    if not args.dry_run:
        state["last_ts"] = f"{advanceable_ts:.6f}"
        state["processed_ts"] = sorted(processed)[-500:]  # cap size
        # Drop backoff bookkeeping for anything now finished, and for anything
        # that has fallen out of the polling window, so these can't grow forever.
        for d in (retry_after, retry_count):
            for k in [k for k in d if k in processed or float(k) < advanceable_ts]:
                d.pop(k, None)
        state["retry_after"] = retry_after
        state["retry_count"] = retry_count
        save_state(state)


if __name__ == "__main__":
    main()
