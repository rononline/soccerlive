"""Tests for the Dutch broadcaster lookup (Ziggo EPG enrichment).

The filtering and name-normalisation are pure and tested directly; the fetch
path is exercised with a tiny fake aiohttp session so no network is touched.
"""

import asyncio
import importlib.util
import logging
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# tv_nl only needs aiohttp's ClientTimeout/ClientError; stub them so the module
# loads in the lightweight (no Home Assistant, no aiohttp) test environment, and
# load it by path to avoid running the package __init__ that imports HA.
if "aiohttp" not in sys.modules:
    _aiohttp = types.ModuleType("aiohttp")
    _aiohttp.ClientTimeout = lambda **kwargs: None
    _aiohttp.ClientError = type("ClientError", (Exception,), {})
    sys.modules["aiohttp"] = _aiohttp

_spec = importlib.util.spec_from_file_location(
    "soccer_live_tv_nl", ROOT / "custom_components" / "soccer_live" / "tv_nl.py"
)
tv_nl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tv_nl)

_LOG = logging.getLogger("test_tv_nl")


def test_core_normalisation():
    # The distinctive token survives however each source spells the club.
    assert tv_nl._core("Feyenoord Rotterdam") == "feyenoord"
    assert tv_nl._core("Feyenoord") == "feyenoord"
    assert tv_nl._core("N.E.C.") == "nec"
    assert tv_nl._core("NEC Nijmegen") == "nec"
    assert tv_nl._core("AZ Alkmaar") == "az"
    assert tv_nl._core("AZ") == "az"
    assert tv_nl._core("Go Ahead Eagles") == "eagles"
    # API-Football writes "PSV Eindhoven", Ziggo writes "PSV": the stop word
    # keeps both on "psv" instead of the city that only one source carries.
    assert tv_nl._core("PSV Eindhoven") == "psv"
    assert tv_nl._core("PSV") == "psv"
    # Every token is a stop word -> keep the longest raw one, never empty.
    assert tv_nl._core("FC Eindhoven") == "eindhoven"
    assert tv_nl._core("") == ""


def test_strip_us_broadcasts():
    # ESPN's US feed is wrong for a Dutch viewer, but right elsewhere.
    assert tv_nl.strip_us_broadcasts("Willem II", "Feyenoord", None, ["ESPN+"]) == []
    assert tv_nl.strip_us_broadcasts(
        "Sparta Rotterdam", "N.E.C.", None, ["ESPN+", "ESPN 3"]
    ) == ["ESPN 3"]
    assert tv_nl.strip_us_broadcasts(
        "Feyenoord", "Benfica", "uefa.champions", ["ESPN+", "ESPN Deportes"]
    ) == []
    assert tv_nl.strip_us_broadcasts(
        "Telstar", "FC Groningen", None, ["ESPN 2"]
    ) == ["ESPN 2"]
    # A fixture with no Dutch club keeps whatever ESPN reported.
    assert tv_nl.strip_us_broadcasts("Miami", "Wake Forest", None, ["ESPN+"]) == ["ESPN+"]
    assert tv_nl.strip_us_broadcasts("Ajax", "FC Utrecht", None, []) == []


def test_clean_channel_strips_quality_suffix():
    assert tv_nl._clean_channel("ESPN 2 UHD") == "ESPN 2"
    assert tv_nl._clean_channel("ESPN HD") == "ESPN"
    assert tv_nl._clean_channel("ESPN") == "ESPN"


def test_block_path_is_six_hour_utc_window():
    ts = datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc).timestamp()
    assert tv_nl._block_path(ts) == "20261205120000"
    ts_early = datetime(2026, 12, 5, 6, 30, tzinfo=timezone.utc).timestamp()
    assert tv_nl._block_path(ts_early) == "20261205060000"


def test_is_dutch_relevant():
    # European tie of a Dutch club.
    assert tv_nl.is_dutch_relevant("Feyenoord", "Benfica", "uefa.champions")
    # Dutch league code, even with names the token set does not know.
    assert tv_nl.is_dutch_relevant("Foo", "Bar", "ned.1")
    assert tv_nl.is_dutch_relevant("AZ Alkmaar", "Ajax", "88")
    # Purely foreign fixtures never trigger a lookup.
    assert not tv_nl.is_dutch_relevant("Arsenal", "Chelsea", "eng.1")
    assert not tv_nl.is_dutch_relevant("Lazio", "Roma", "ita.1")


# A segment modelled on the real guide: the live match sits on ESPN and its UHD
# twin, the pre-/post-shows share the seriesName but lack isSportsTeamEvent, the
# highlights carry no flags, and a different fixture shares the block.
_NAMES = {
    "c_espn": "ESPN",
    "c_espn_uhd": "ESPN UHD",
    "c_espn2": "ESPN 2 UHD",
    "c_espn3": "ESPN 3 UHD",
}
_KICKOFF = 1000.0
_SEGMENT = {
    "entries": [
        {
            "channelId": "c_espn",
            "events": [
                {"seriesName": "Willem II - Feyenoord Voorbeschouwing",
                 "startTime": 900, "endTime": 1000, "isLive": True},
                {"seriesName": "Willem II - Feyenoord", "startTime": 1000,
                 "endTime": 8000, "isLive": True, "isSportsTeamEvent": True},
                {"seriesName": "Willem II - Feyenoord Nabeschouwing",
                 "startTime": 8000, "endTime": 9000, "isLive": True},
            ],
        },
        {
            "channelId": "c_espn_uhd",
            "events": [
                {"seriesName": "Willem II - Feyenoord", "startTime": 1000,
                 "endTime": 8000, "isLive": True, "isSportsTeamEvent": True},
            ],
        },
        {
            "channelId": "c_espn2",
            "events": [
                {"seriesName": "Telstar - FC Groningen", "startTime": 1000,
                 "endTime": 8000, "isLive": True, "isSportsTeamEvent": True},
            ],
        },
        {
            "channelId": "c_espn3",
            "events": [
                {"seriesName": "Willem II - Feyenoord Hoogtepunten",
                 "startTime": 1000, "endTime": 8000},
            ],
        },
    ]
}


def test_extract_channels_keeps_only_the_live_fixture():
    # Both ESPN and ESPN UHD carry it; they collapse to one after the suffix
    # strip. The pre-/post-shows, highlights and the other match are dropped.
    out = tv_nl._extract_channels(_SEGMENT, _NAMES, "willem", "feyenoord", _KICKOFF)
    assert out == ["ESPN"]


def test_extract_channels_rejects_outside_kickoff_window():
    assert tv_nl._extract_channels(_SEGMENT, _NAMES, "willem", "feyenoord", 50) == []


def test_extract_channels_requires_both_team_names():
    assert tv_nl._extract_channels(_SEGMENT, _NAMES, "willem", "ajax", _KICKOFF) == []


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload


class _FakeSession:
    """Serves the segment for any /segments/ URL and the channel list otherwise."""

    def __init__(self):
        self.calls = []

    def get(self, url, timeout=None):
        self.calls.append(url)
        if "/segments/" in url:
            return _FakeResponse(_SEGMENT)
        return _FakeResponse(
            [{"id": cid, "name": name} for cid, name in _NAMES.items()]
        )


@pytest.fixture(autouse=True)
def _clear_cache():
    tv_nl._cache.clear()
    yield
    tv_nl._cache.clear()


def test_channels_for_live_fixture():
    asyncio.run(_test_channels_for_live_fixture())


async def _test_channels_for_live_fixture():
    session = _FakeSession()
    out = await tv_nl.channels_for(
        session, "Feyenoord Rotterdam", "Willem II", _KICKOFF, _LOG
    )
    assert out == ["ESPN"]


def test_channels_for_caches_segment():
    asyncio.run(_test_channels_for_caches_segment())


async def _test_channels_for_caches_segment():
    session = _FakeSession()
    await tv_nl.channels_for(session, "Feyenoord", "Willem II", _KICKOFF, _LOG)
    before = len(session.calls)
    await tv_nl.channels_for(session, "Feyenoord", "Willem II", _KICKOFF, _LOG)
    # Second lookup is served entirely from cache: no further HTTP calls.
    assert len(session.calls) == before


def test_channels_for_unknown_fixture_is_empty():
    asyncio.run(_test_channels_for_unknown_fixture_is_empty())


async def _test_channels_for_unknown_fixture_is_empty():
    session = _FakeSession()
    out = await tv_nl.channels_for(session, "Arsenal", "Chelsea", _KICKOFF, _LOG)
    assert out == []


def test_channels_for_psv_resolves():
    # Regression: "PSV Eindhoven" (API-Football) vs "PSV" (Ziggo) used to miss.
    asyncio.run(_test_channels_for_psv_resolves())


async def _test_channels_for_psv_resolves():
    segment = {
        "entries": [
            {
                "channelId": "c_espn",
                "events": [
                    {"seriesName": "AZ - PSV", "startTime": 1000, "endTime": 8000,
                     "isLive": True, "isSportsTeamEvent": True},
                ],
            },
        ]
    }

    class _PsvSession(_FakeSession):
        def get(self, url, timeout=None):
            self.calls.append(url)
            if "/segments/" in url:
                return _FakeResponse(segment)
            return _FakeResponse([{"id": "c_espn", "name": "ESPN"}])

    out = await tv_nl.channels_for(
        _PsvSession(), "AZ Alkmaar", "PSV Eindhoven", _KICKOFF, _LOG
    )
    assert out == ["ESPN"]


def test_stale_segment_is_evicted():
    asyncio.run(_test_stale_segment_is_evicted())


async def _test_stale_segment_is_evicted():
    # A segment past its TTL is removed on the next fetch; the channel list stays.
    tv_nl._cache["seg:OLD"] = (monotonic() - tv_nl._SEGMENT_TTL - 1, {"entries": []})
    tv_nl._cache["channels"] = (monotonic() - tv_nl._SEGMENT_TTL - 1, [])
    await tv_nl.channels_for(_FakeSession(), "Feyenoord", "Willem II", _KICKOFF, _LOG)
    assert "seg:OLD" not in tv_nl._cache
    assert "channels" in tv_nl._cache
