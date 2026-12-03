"""Dutch broadcaster lookup via the public Ziggo EPG.

ESPN's own broadcast field is US-regional (it reports ``ESPN+``) and
API-Football carries no reliable Dutch channel, so for fixtures that actually
air on Dutch television -- the Eredivisie, the domestic cup and European ties of
Dutch clubs -- this module looks up the ESPN channel from Ziggo's public
programme guide and folds it into a match's ``broadcasts`` list.

The guide needs no key, headers or signing, but it is undocumented and carries
no contract, so every lookup here is best-effort: on any error or miss the
caller's broadcasts are left untouched. One ~700 kB six-hour block is cached
until it goes stale and the channel-id->name map is cached for weeks, and a
block is only ever fetched for a match that involves a Dutch club (or a Dutch
domestic competition), so non-Dutch users never generate traffic here.
"""

from __future__ import annotations

import asyncio
import re
from time import gmtime, monotonic
from typing import Any

import aiohttp

_SEGMENT_URL = (
    "https://staticqbr-prod-nl.gnp.cloud.ziggogo.tv"
    "/eng/web/epg-service-lite/nl/nl/events/segments/{block}"
)
_CHANNELS_URL = (
    "https://spark-prod-nl.gnp.cloud.ziggogo.tv"
    "/eng/web/linear-service/v2/channels"
    "?cityId=65535&language=nl&productClass=Orion-DASH&platform=web"
)

# A segment covers six hours; refreshing it a handful of times across a match
# window is well within "one call per matchday". The channel list barely moves.
_SEGMENT_TTL = 3 * 3600
_CHANNELS_TTL = 14 * 24 * 3600

# Distinctive name tokens of the Dutch professional clubs. The gate below fires
# when either side of a fixture carries one of these as a whole word, which
# covers the Eredivisie, the cup and the European ties of Dutch clubs without
# ever touching a purely foreign fixture. A few tokens (``sparta``, ``fortuna``)
# also exist abroad; at worst that costs one wasted block fetch, never a wrong
# channel, since the filter in :func:`_extract_channels` still demands both team
# names. Extend this on real misses, not pre-emptively.
_NL_CLUB_TOKENS = {
    "ajax", "feyenoord", "psv", "az", "twente", "utrecht", "heerenveen",
    "groningen", "nec", "sparta", "fortuna", "heracles", "willem", "pec",
    "zwolle", "telstar", "volendam", "excelsior", "nac", "eagles", "almere",
    "cambuur", "roda", "vvv", "dordrecht", "graafschap", "ado", "emmen",
    "vitesse", "mvv", "rkc", "helmond", "eindhoven", "maastricht", "oss",
}

# ESPN competition codes for the Dutch pyramid; a secondary trigger so a
# competition-following sensor is covered even if a club token is ever missed.
_NL_COMPETITIONS = {"ned.1", "ned.2"}

# Place names and prefixes that one source writes and another drops
# ("Feyenoord Rotterdam" vs "Feyenoord", "AZ Alkmaar" vs "AZ"). Dropping them
# leaves the distinctive part of the name as the token we compare on. If every
# token is a stop word (e.g. "FC Eindhoven"), :func:`_core` keeps the longest
# raw token instead, so a club never collapses to nothing.
_STOP = {"fc", "sc", "afc", "bv", "cv", "rotterdam", "nijmegen", "alkmaar", "eindhoven"}

# Module-level caches, shared across every config entry in the process so the
# same six-hour block is fetched once for all of them. Guarded by a single lock
# because several sensors can refresh within the same tick.
_cache: dict[str, tuple[float, Any]] = {}
_lock = asyncio.Lock()


def _tokens(name: str) -> list[str]:
    """Lowercase a club or programme name and split it into alphabetic tokens.

    Non-letters are deleted rather than turned into spaces, so "N.E.C." becomes
    the single token "nec" and lines up with a source that writes "NEC".
    """
    return re.sub(r"[^a-z ]", "", (name or "").lower()).split()


def _core(name: str) -> str:
    """Return the one distinctive token of a club name, or "" when empty."""
    toks = _tokens(name)
    pool = [t for t in toks if t not in _STOP] or toks
    return max(pool, key=len) if pool else ""


def _clean_channel(name: str) -> str:
    """Strip a trailing quality suffix so "ESPN 2 UHD" reads as "ESPN 2"."""
    return re.sub(r"\s+(?:UHD|HD)$", "", (name or "").strip())


def _block_path(kickoff_ts: float) -> str:
    """Build the segment path for the six-hour UTC block holding the kickoff."""
    g = gmtime(kickoff_ts)
    hour = (g.tm_hour // 6) * 6
    return "%04d%02d%02d%02d0000" % (g.tm_year, g.tm_mon, g.tm_mday, hour)


def is_dutch_relevant(home: str, away: str, competition_code: str | None) -> bool:
    """Whether this fixture is worth a Ziggo lookup (Dutch club or league)."""
    if competition_code and str(competition_code).lower() in _NL_COMPETITIONS:
        return True
    return bool((set(_tokens(home)) | set(_tokens(away))) & _NL_CLUB_TOKENS)


# ESPN's own geoBroadcasts are geo-targeted to whoever calls the API, so from
# the Netherlands a Dutch fixture comes back as the American "ESPN+" rather than
# the channel it actually airs on here — a wrong answer, not a missing one. For
# a viewer elsewhere ESPN+ *is* right, so the caller gates this on the configured
# country. Only unambiguous US-only names belong here: a Dutch channel is always
# written with a space ("ESPN 2"), never "ESPN2", so this can't strip a Dutch one.
_US_ONLY_CHANNELS = {"espn+", "espn plus", "espn deportes", "espn deportes+"}


def strip_us_broadcasts(home, away, competition_code, broadcasts):
    """Drop US-only channel names from a fixture that airs on Dutch television."""
    if not broadcasts or not is_dutch_relevant(home, away, competition_code):
        return broadcasts
    return [
        name for name in broadcasts
        if (name or "").strip().lower() not in _US_ONLY_CHANNELS
    ]


def _extract_channels(
    seg: dict, names: dict, home_core: str, away_core: str, kickoff_ts: float
) -> list[str]:
    """Pull the channels airing the live fixture out of one EPG segment.

    Only the live team event qualifies: the pre- and post-shows and the
    highlights carry the same ``seriesName`` but lack ``isSportsTeamEvent``, and
    the summaries even sit on a different ESPN channel, so matching on the team
    names alone would quietly return the wrong one.
    """
    found: set[str] = set()
    for entry in seg.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        channel_id = entry.get("channelId")
        for ev in entry.get("events") or []:
            if not isinstance(ev, dict):
                continue
            if not (ev.get("isSportsTeamEvent") and ev.get("isLive")):
                continue
            start, end = ev.get("startTime"), ev.get("endTime")
            if not (isinstance(start, (int, float)) and isinstance(end, (int, float))):
                continue
            if not start <= kickoff_ts < end:
                continue
            toks = set(_tokens(ev.get("seriesName") or ""))
            if home_core not in toks or away_core not in toks:
                continue
            label = _clean_channel(names.get(channel_id, ""))
            if label:
                found.add(label)
    return sorted(found)


async def _get_json(session, url, cache_key, ttl, logger):
    """Fetch and cache JSON, returning None on any error (never raising)."""
    hit = _cache.get(cache_key)
    if hit and monotonic() - hit[0] < ttl:
        return hit[1]
    async with _lock:
        hit = _cache.get(cache_key)
        if hit and monotonic() - hit[0] < ttl:
            return hit[1]
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status >= 400:
                    logger.debug("Ziggo EPG %s -> HTTP %s", cache_key, resp.status)
                    return None
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            logger.debug("Ziggo EPG %s fetch failed: %s", cache_key, err)
            return None
        now = monotonic()
        # Drop expired segments so the cache can't accumulate stale ~2 MB blocks
        # across matchdays; the long-lived channel list is left in place.
        for stale in [
            k for k, (ts, _) in _cache.items()
            if k.startswith("seg:") and now - ts >= _SEGMENT_TTL
        ]:
            del _cache[stale]
        _cache[cache_key] = (now, data)
        return data


async def _channel_names(session, logger) -> dict:
    data = await _get_json(session, _CHANNELS_URL, "channels", _CHANNELS_TTL, logger)
    if isinstance(data, dict):
        data = data.get("channels") or data.get("entries") or []
    names = {}
    for ch in data or []:
        if isinstance(ch, dict) and ch.get("id") and ch.get("name"):
            names[ch["id"]] = ch["name"]
    return names


async def channels_for(session, home, away, kickoff_ts, logger) -> list[str]:
    """Return the Dutch ESPN channel(s) for a fixture, or [] on miss/error."""
    try:
        home_core, away_core = _core(home), _core(away)
        if not home_core or not away_core:
            return []
        block = _block_path(kickoff_ts)
        seg = await _get_json(
            session, _SEGMENT_URL.format(block=block), f"seg:{block}",
            _SEGMENT_TTL, logger,
        )
        if not isinstance(seg, dict):
            return []
        names = await _channel_names(session, logger)
        return _extract_channels(seg, names, home_core, away_core, kickoff_ts)
    except Exception as err:  # best-effort: a TV channel is never worth a failure
        logger.debug("Ziggo channel lookup failed for %s - %s: %s", home, away, err)
        return []
