"""Thin, dependency-light client for https://api.ufcalendar.com/v1.

Every method returns the parsed ``data`` value of the JSON envelope
(``{"data": ..., "meta": ...}``); list endpoints are generators that follow
cursor pagination for you. Errors raise :class:`FightAPIError` carrying the
API's ``code``, ``message`` and ``request_id`` (quote the request id when
you write to api@ufcalendar.com).

Odds are the UFCalendar consensus line: one anonymised line per corner across
the sportsbooks we track (``sources`` = how many books backed each point; book
identities are never exposed). Information only, not betting advice. Fighter
``images`` are Wikimedia
Commons / Creative Commons files — the ``license`` and ``artist`` fields you
receive must be displayed as a credit.
"""

from __future__ import annotations

import contextlib
import json as _json
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence
from urllib.parse import quote

import requests

DEFAULT_BASE_URL = "https://api.ufcalendar.com/v1"
#: The live fight-night WebSocket (UFC cards incl. the Contender Series, Pro and
#: Business plans). Same document as ``GET /v1/events/{id}/live``, pushed on
#: every change.
LIVE_WS_URL = "wss://live.ufcalendar.com/v1"
_TIMEOUT = 30
#: Default number of times a GET that hit the per-minute limit is retried.
DEFAULT_MAX_RETRIES = 3
#: A 429 whose ``Retry-After`` is longer than this is not waited out: the
#: per-minute limit always resets within a minute, anything longer is the
#: monthly quota (or something we do not understand) and must surface.
MAX_RETRY_AFTER_SECONDS = 60.0
_RETRY_JITTER_SECONDS = 0.5

#: Every webhook event kind ``create_webhook_endpoint`` accepts (Pro plans and
#: up). The round-level kinds (``event.started`` … ``fight.ended``) fire on UFC
#: cards, Contender Series included, within seconds, and are unofficial until
#: the bout settles: ``fight.result`` is the official verdict.
#: ``fight.stats_ready`` fires once per bout, on every promotion, when a
#: settled bout's statistics land.
WEBHOOK_EVENTS = (
    "event.announced",
    "event.completed",
    "fight.result",
    "card.changed",
    "odds.moved",
    "roster.changed",
    "event.started",
    "fight.started",
    "round.started",
    "round.ended",
    "fight.ended",
    "fight.stats_ready",
)
#: The subset of :data:`WEBHOOK_EVENTS` pushed round by round on UFC cards.
LIVE_WEBHOOK_EVENTS = ("event.started", "fight.started", "round.started", "round.ended", "fight.ended")


class FightAPIError(Exception):
    """An error response from the Fight API."""

    def __init__(self, status: int, code: str, message: str, request_id: Optional[str] = None):
        super().__init__(f"{status} {code}: {message}" + (f" (request_id={request_id})" if request_id else ""))
        self.status = status
        self.code = code
        self.message = message
        self.request_id = request_id


def _connect_websocket(url: str) -> Any:
    """Open the live socket with the optional ``websocket-client`` dependency."""
    try:
        from websocket import create_connection  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - exercised with a patched import
        raise ImportError(
            "live_stream() needs a WebSocket client, which ships as an optional extra. "
            "Install it with: pip install 'ufcalendar[live]'"
        ) from exc
    return create_connection(url, timeout=_TIMEOUT)


def _bool_param(v: Optional[bool]) -> Optional[str]:
    """``True`` → ``"true"`` (requests would send ``"True"``); None drops the param."""
    return None if v is None else ("true" if v else "false")


def _retry_after_seconds(value: Optional[str]) -> Optional[float]:
    """``Retry-After`` as seconds: delta-seconds or an HTTP date; None if absent/unparseable."""
    if value is None:
        return None
    value = str(value).strip()
    try:
        secs = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        secs = (when - datetime.now(timezone.utc)).total_seconds()
    if secs != secs:  # NaN
        return None
    return max(0.0, secs)


def _short_rate_limit_wait(resp: Any, body: Any) -> Optional[float]:
    """Seconds to wait before retrying a 429, or None when it must not be retried.

    Only the per-minute limit (``rate_limited``) is waited out. The monthly
    quota (``quota_exceeded``) raises at once — near the end of a month its
    ``Retry-After`` can be short, so the code is checked, not just the header.
    """
    err = body.get("error") if isinstance(body, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    if code == "quota_exceeded":
        return None
    secs = _retry_after_seconds(resp.headers.get("Retry-After") or resp.headers.get("retry-after"))
    if secs is None or secs > MAX_RETRY_AFTER_SECONDS:
        return None
    return secs


class FightAPI:
    """Client for the UFCalendar Fight API.

    :param api_key: ``ufcalendar_…`` key from https://www.ufcalendar.com/account/api.
        Falls back to the ``UFCALENDAR_API_KEY`` environment variable (the
        older ``UFCAL_API_KEY`` is still read).
    :param base_url: override for testing; defaults to the production ``/v1``.
    :param session: optional :class:`requests.Session` to reuse connections.
    :param max_retries: how many times a GET that hit the per-minute limit
        (429 ``rate_limited`` with ``Retry-After`` ≤ 60 s) is retried after
        sleeping ``Retry-After`` plus a little jitter. Default 3; ``0`` disables.
        The monthly quota (``quota_exceeded``) and non-GET requests always raise
        at once.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        session: Optional[requests.Session] = None,
        timeout: float = _TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ):
        key = api_key or os.environ.get("UFCALENDAR_API_KEY") or os.environ.get("UFCAL_API_KEY")
        if not key:
            raise ValueError(
                "No API key. Pass api_key=... or set UFCALENDAR_API_KEY. "
                "Keys (free plan: 100 requests/month, no card) live at https://www.ufcalendar.com/account/api"
            )
        self.api_key = key
        self.base_url = base_url.rstrip("/")
        self._session = session or requests.Session()
        self._timeout = timeout
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self.max_retries = int(max_retries)
        self.last_rate_limit: Dict[str, Optional[str]] = {"limit": None, "remaining": None, "reset": None}
        #: ``meta`` of the most recent response (pagination cursor, neighbour snapshot dates …).
        self.last_meta: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ core

    def _request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None, json: Any = None) -> Dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        attempt = 0
        while True:
            resp = self._session.request(
                method,
                url,
                params=clean,
                json=json,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept": "application/json",
                    "User-Agent": "ufcalendar-python/0.13.2",
                },
                timeout=self._timeout,
                allow_redirects=True,
            )
            self.last_rate_limit = {
                "limit": resp.headers.get("X-RateLimit-Limit"),
                "remaining": resp.headers.get("X-RateLimit-Remaining"),
                "reset": resp.headers.get("X-RateLimit-Reset"),
            }
            if resp.status_code == 204:
                self.last_meta = None
                return {}
            try:
                body = resp.json()
            except ValueError:
                body = {}
            # Wait out the per-minute limit on reads (a 429'd request is not
            # counted against the month). Writes are never replayed.
            if resp.status_code == 429 and method.upper() == "GET" and attempt < self.max_retries:
                wait = _short_rate_limit_wait(resp, body)
                if wait is not None:
                    attempt += 1
                    time.sleep(wait + random.uniform(0, _RETRY_JITTER_SECONDS))
                    continue
            break
        if resp.status_code >= 400:
            self.last_meta = None
            err = body.get("error") if isinstance(body, dict) else None
            if isinstance(err, dict):
                raise FightAPIError(resp.status_code, str(err.get("code", "error")), str(err.get("message", resp.text[:200])), err.get("request_id"))
            raise FightAPIError(resp.status_code, "http_error", resp.text[:200], resp.headers.get("x-request-id"))
        self.last_meta = body.get("meta") if isinstance(body, dict) else None
        return body

    def get(self, path: str, **params: Any) -> Any:
        """Raw GET returning the ``data`` value. Escape hatch for new endpoints."""
        return self._request("GET", path, params).get("data")

    def _paginate(self, path: str, params: Dict[str, Any], limit: Optional[int]) -> Iterator[Dict[str, Any]]:
        params = dict(params)
        params.setdefault("limit", 100)
        seen = 0
        while True:
            body = self._request("GET", path, params)
            for row in body.get("data") or []:
                yield row
                seen += 1
                if limit is not None and seen >= limit:
                    return
            cursor = ((body.get("meta") or {}).get("pagination") or {}).get("next_cursor")
            if not cursor:
                return
            params["cursor"] = cursor

    # ----------------------------------------------------------------- plans

    def plans(self) -> Dict[str, Any]:
        """Plans (Free first), quotas, the free-plan rule, the MCP endpoint and the doc links.

        The only endpoint that answers without a credential (the client still
        sends its key header — harmless). Useful for showing a caller what a
        higher tier would buy them before they upgrade.
        """
        return self.get("plans")

    # ------------------------------------------------------------------ orgs

    def orgs(self) -> List[Dict[str, Any]]:
        """Launch orgs with capability flags (stats / rounds / rankings / broadcasts / predictions / scorecards / odds)."""
        return self.get("orgs")

    def org(self, slug: str) -> Dict[str, Any]:
        return self.get(f"orgs/{slug}")

    def org_division(self, org: str, division: str) -> Dict[str, Any]:
        """One weight class in one promotion: its rankings board (``None`` where
        the promotion publishes none), upcoming bouts at that weight, the latest
        results and the roster by recency. ``division`` is a slug, e.g.
        ``"lightweight"`` or ``"womens-strawweight"``."""
        return self.get(f"orgs/{org}/divisions/{division}")

    # ---------------------------------------------------------------- events

    def events(
        self,
        org: Optional[str] = None,
        *,
        status: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        order: Optional[str] = None,
        is_title_card: Optional[bool] = None,
        is_ppv: Optional[bool] = None,
        include: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Schedule + results. Bare call = upcoming calendar, soonest first.

        ``status="completed"`` (or ``order="desc"``) browses the archive newest-first;
        ``status="upcoming"`` = every card not yet over (announced, scheduled or live).
        ``from_date`` / ``to_date`` are ``YYYY-MM-DD``. ``is_title_card`` /
        ``is_ppv`` filter the cards; ``include=["headline"]`` adds each card's
        main event (and its result once fought).
        """
        return self._paginate(
            "events",
            {
                "org": org,
                "status": status,
                "from": from_date,
                "to": to_date,
                "order": order,
                "is_title_card": _bool_param(is_title_card),
                "is_ppv": _bool_param(is_ppv),
                "include": ",".join(include) if include else None,
            },
            limit,
        )

    def event(self, id_or_slug: str, *, include: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """One event with its full fight card, venue and broadcasts.
        ``include=["eta"]`` adds an estimated start time to every bout;
        ``include=["odds"]`` adds each bout's current UFCalendar consensus line
        (``None`` when unpriced). Pass both as ``["eta", "odds"]``."""
        return self.get(f"events/{id_or_slug}", include=",".join(include) if include else None)

    def event_watch(self, id_or_slug: str, *, country: Optional[str] = None) -> Dict[str, Any]:
        """Who airs one event, per country: the promotion's rights deals for the
        event's series merged with the event's own listings. ``country`` (ISO-2)
        narrows to that market plus worldwide."""
        return self.get(f"events/{id_or_slug}/watch", country=country)

    def event_storylines(self, id_or_slug: str) -> Dict[str, Any]:
        """The talking points of one card as of its start: ``summary`` (title
        fights, ranked fighters, champions, the closest bout), per-bout ``tags``
        (title, eliminator, coin_flip, both_streaking, finishers, rematch,
        trilogy_decider) with ranks, signed streaks and a win probability
        (UFCalendar model, else Power Index — not betting advice), and ``card``
        aggregates (average age, tallest, longest reach, nations, streak
        leaders, debuts, returns, fastest career finish)."""
        return self.get(f"events/{id_or_slug}/storylines")

    def event_pickem(self, id_or_slug: str) -> Dict[str, Any]:
        """How the UFCalendar community is picking each bout on one card:
        ``picks_a``, ``picks_b``, ``total`` and ``pct_a`` (percentage on corner
        a; ``None`` when nobody picked), in card order. Crowd sentiment from
        our own pick'em game, not a market and not a forecast."""
        return self.get(f"events/{id_or_slug}/pickem")

    def event_odds(self, id_or_slug: str) -> Dict[str, Any]:
        """The UFCalendar consensus odds for every non-cancelled bout on one
        card, in card order: ``consensus`` (latest point; the closing line once settled), ``opening``,
        ``closing`` (settled bouts), ``movement`` and ``points``. Unpriced
        bouts stay on the list with ``None`` and ``points == 0``;
        ``last_meta["priced"]`` / ``["unpriced"]`` count both. Consensus
        across the sportsbooks we track, book identities never exposed.
        Information only, not betting advice."""
        return self.get(f"events/{id_or_slug}/odds")

    def event_weigh_ins(self, id_or_slug: str) -> List[Dict[str, Any]]:
        """The official weigh-in of every bout on one card (Hobby plans and up).

        One row per bout with a weight on record, in card order: ``fight_id``,
        ``ordering``, ``card_section``, ``weight_class``, ``is_title``,
        ``status``, any agreed ``catchweight_lbs``, and ``fighters`` — both
        corners (``corner`` ``"a"`` / ``"b"``, ``fighter``) with the weight
        made (``weight_lbs``), the limit to make (``limit_lbs``: the
        catchweight when one was agreed, else the top of the division; a
        fighter whose miss got the bout rebooked keeps the contracted limit,
        so the miss still counts), the
        allowance on top of it (``allowance_lbs``: 1 for a non-title bout, 0
        for a title bout), ``missed_weight`` and ``over_by_lbs`` (measured
        from the heaviest weight that would have passed; 0 when the fighter
        made weight). A corner with no weight on record carries ``None``;
        ``missed_weight`` is ``None`` when the bout has no upper limit on
        record. ``last_meta["weighed"]`` / ``["missed"]`` count fighters and
        ``last_meta["event"]`` names the card.

        Coverage: UFC cards (Contender Series included) from 2000,
        near-complete from 2006, as published by the promotion, in pounds
        (whole pounds before 2012). They appear once the promotion publishes
        them, which can be as late as the day of the card; until then the
        list is empty and ``last_meta["note"]`` says why. On the free plan
        the API answers 403 ``tier_required`` (raised as
        :class:`FightAPIError`).
        """
        return self.get(f"events/{id_or_slug}/weigh-ins")

    def event_changes(self, id_or_slug: str) -> List[Dict[str, Any]]:
        """Card-change diff log (fight added/removed, opponent swapped, date moved, fighter profile merged)."""
        return self.get(f"events/{id_or_slug}/changes")

    def changes(
        self,
        org: Optional[str] = None,
        *,
        since: Optional[str] = None,
        kind: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """The card-change feed across every event, newest first (default: last 90 days).

        The ``card.changed`` webhook's audit trail, for callers that poll.
        ``since`` is ``YYYY-MM-DD`` or an ISO-8601 datetime; ``kind`` narrows
        to one of fight-added, fight-cancelled, fight-reinstated,
        opponent-changed, time-changed, venue-changed, fighter-merged. Each
        row carries its ``event`` (id, slug, title, org, starts_at).
        """
        return self._paginate("changes", {"org": org, "since": since, "kind": kind}, limit)

    def event_live(self, id_or_slug: str) -> Optional[Dict[str, Any]]:
        """The live fight-night document of one UFC card (Pro and Business plans).

        A LiveState snapshot — the card in order with each bout's status, the
        bout in progress (phase, round, running clock, unofficial in-fight
        statistics, per-round splits and a timestamped action timeline) and
        the last result — or ``None`` when the card is not live. In-fight
        numbers are unofficial; the settled figures live on :meth:`fight` /
        :meth:`fight_stats`. The WebSocket at ``wss://live.ufcalendar.com/v1``
        pushes the same document as it changes — see :meth:`live_stream`.
        Below Pro the API answers 403 ``tier_required`` (raised as
        :class:`FightAPIError`).
        """
        return self.get(f"events/{id_or_slug}/live")

    def live_stream(
        self,
        event: str,
        *,
        until_final: bool = False,
        url: str = LIVE_WS_URL,
        connect: Optional[Callable[[str], Any]] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Subscribe to the live fight-night WebSocket and yield every frame (Pro and Business plans).

        Connects to ``wss://live.ufcalendar.com/v1?key=…``, sends
        ``{"action": "subscribe", "event": <slug or id>}`` and yields each
        frame as a dict — ``{"type": "snapshot" | "update" | "fight.final" |
        "event.completed", "data": <LiveState>}``. ``data`` is the same
        document :meth:`event_live` returns (``None`` until the card goes
        live). A refused request arrives as ``{"type": "error", "code": …,
        "message": …}``. In-fight numbers are unofficial until the bout is
        settled on :meth:`fight`.

            for frame in api.live_stream("ufc-331", until_final=True):
                print(frame["type"])

        :param event: event slug or our event id.
        :param until_final: stop after the first ``fight.final`` frame.
            Default False — the generator runs until the socket ends.
        :param connect: inject a connector for tests. Defaults to
            ``websocket.create_connection`` from the optional ``websocket-client``
            dependency: ``pip install 'ufcalendar[live]'``.

        A dropped socket is reconnected (and re-subscribed) ONCE; a second
        drop raises, so a caller that wants an all-night ticker should wrap
        this in its own retry loop. Pro keys may hold 2 sockets at once,
        Business keys 5; below Pro the upgrade is refused.
        """
        opener = connect or _connect_websocket
        target = f"{url}?key={quote(self.api_key, safe='')}"
        reconnects = 0
        while True:
            sock = opener(target)
            try:
                sock.send(_json.dumps({"action": "subscribe", "event": event}))
                while True:
                    raw = sock.recv()
                    if raw is None or raw == "" or raw == b"":
                        raise ConnectionError("live stream closed by the server")
                    if isinstance(raw, (bytes, bytearray)):
                        raw = raw.decode("utf-8", "replace")
                    try:
                        frame = _json.loads(raw)
                    except ValueError:
                        continue  # a half-frame is not worth killing the night over
                    if not isinstance(frame, dict):
                        continue
                    yield frame
                    if until_final and frame.get("type") == "fight.final":
                        return
            except GeneratorExit:
                raise
            except Exception:
                if reconnects >= 1:
                    raise
                reconnects += 1
            finally:
                with contextlib.suppress(Exception):
                    sock.close()

    def fight(self, fight_id: int, *, include: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """One bout with its result and a compact ``event``.
        ``include=["odds"]`` adds ``odds``: the current consensus line (the closing line once the bout is settled) (or ``None``)."""
        return self.get(f"fights/{fight_id}", include=",".join(include) if include else None)

    def fight_odds(self, fight_id: int) -> Dict[str, Any]:
        """The UFCalendar consensus line for one bout.

        ``consensus`` is the latest point (the closing line once the bout is settled), ``opening`` the first we recorded,
        ``closing`` the last point at or before the event start (settled bouts
        only), ``movement`` the opening → consensus shift in implied-probability
        points on corner a. Every point carries ``a`` / ``b`` (``american``,
        ``decimal``, ``implied_probability``), ``favourite``,
        ``fair_probability_a`` and ``sources`` (how many sportsbooks backed it;
        book identities are never exposed). An unpriced bout returns ``None``
        blocks with ``points == 0``. Information only, not betting advice.
        """
        return self.get(f"fights/{fight_id}/odds")

    def fight_odds_history(
        self,
        fight_id: int,
        *,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Every consensus point for one bout, oldest first (Pro plans and up).

        A point is stored only when the consensus moves, so the timestamps
        follow the market, not our refresh cadence. ``from_date`` /
        ``to_date`` are inclusive ``YYYY-MM-DD``. Below Pro the API answers
        403 ``tier_required`` (raised as :class:`FightAPIError`).
        """
        return self._paginate(
            f"fights/{fight_id}/odds/history",
            {"from": from_date, "to": to_date},
            limit,
        )

    def fight_stats(self, fight_id: int) -> List[Dict[str, Any]]:
        """Per-fight totals for both corners, each with its UFCalendar fantasy points.

        Every line carries ``fantasy``: ``points``, a per-category
        ``breakdown`` (strikes, sig_strikes, control, takedowns, reversals,
        knockdowns, win_bonus, quick_win_bonus) and ``complete`` (false when a
        stat is missing or the bout is not settled — the points are then a
        floor). The data-quality flags (``has_totals``, ``has_rounds``,
        ``has_position_data``, ``rounds_sum_matches_totals``) ride in
        ``client.last_meta["quality"]`` after the call.
        """
        return self.get(f"fights/{fight_id}/stats")

    def fight_rounds(self, fight_id: int) -> List[Dict[str, Any]]:
        """Round-by-round stat lines for both corners."""
        return self.get(f"fights/{fight_id}/rounds")

    def fight_scorecards(self, fight_id: int) -> Dict[str, Any]:
        """The judges' scorecards for a bout — the official commission record.

        Returns the decision type, any point deductions, and one card per
        judge with their score for every round, their totals, and
        ``winner_fighter_id`` (who *that* judge gave it to). Scores are
        oriented to ``fighter_a_id``/``fighter_b_id``, both repeated on the
        payload.

        Check ``scores_known`` on a card before charting totals: when it is
        false the commission published only the outcome, so the totals are a
        1-0 / 1-1 / 0-0 placeholder and ``rounds`` is empty. Raises
        :class:`APIError` (404) for a bout that did not go to the judges.
        """
        return self.get(f"fights/{fight_id}/scorecards")

    def fight_timeline(self, fight_id: int) -> Dict[str, Any]:
        """The official in-fight log of one settled UFC bout (Pro plans and up).

        ``actions`` is every logged action in order — ``type`` (the log's own
        vocabulary: ``round_start``, ``takedown``, ``takedown_attempt``,
        ``knockdown``, ``submission_attempt``, ``reversal``, ``round_pause``,
        ``pause_reason_eye_poke`` …), ``round``, ``elapsed_sec`` (seconds
        elapsed in the round), ``at``, ``fighter_id`` and ``corner``.
        ``stoppages`` pairs each referee stoppage with its ``reason``
        (``eye_poke``, ``low_blow``, ``doctor``, ``generic`` or ``None``) and
        its real ``duration_sec``.

        Fouls are confirmed fouls. The log labels only two, the eye poke and
        the low blow; any other foul (an illegal knee to a grounded opponent,
        an upkick, a headbutt, a bite, a fence grab) reaches it as a
        ``generic`` stoppage naming nobody, so a foul is reported only when a
        record confirms it (``foul_basis`` / ``basis``): ``log`` (the
        labelled row), ``deduction`` (the athletic commission took a point)
        or ``result`` (the bout ended on it: a disqualification or a "could
        not continue"). On a stoppage, ``is_foul`` says whether a foul is
        confirmed, ``foul`` what it was (``eye_poke``, ``low_blow``,
        ``illegal_knee``, ``illegal_kick``, ``headbutt``, ``illegal_strike``,
        ``fence``, ``biting``, ``other``), ``committed_by`` who committed it
        (``None`` when no record names a fighter), ``points_deducted`` and
        ``ended_bout``; a ``generic`` stoppage with no record behind it has
        ``is_foul`` false. ``incidents`` lists every confirmed foul in fight
        order, including one with no stoppage in the log. ``fouls["a"]`` /
        ``fouls["b"]`` count what each corner committed (``eye_pokes``,
        ``low_blows``, ``other``, ``total``, ``points_deducted``,
        ``stoppage_sec``). A recorded foul is not a ruling on intent.

        Coverage: UFC bouts (Contender Series included) from June 2013;
        stoppage reasons from 8 December 2018 — before that ``reason`` is
        ``None`` and ``last_meta["has_stoppage_reasons"]`` is false. A bout
        with no log, or one not settled yet, returns empty lists and
        ``last_meta["note"]``. Below Pro the API answers 403
        ``tier_required`` (raised as :class:`FightAPIError`).
        """
        return self.get(f"fights/{fight_id}/timeline")

    def fight_positions(self, fight_id: int) -> Dict[str, Any]:
        """Position stats of one settled UFC bout (Pro plans and up).

        ``totals`` holds one line per fighter for the whole bout and
        ``rounds`` the same lines per round. Each line: ``time``
        (``standing_sec``, ``distance_sec``, ``clinch_sec``, ``ground_sec``,
        ``neutral_sec`` — shared by both fighters; standing = distance +
        clinch), ``control`` (this fighter's control time: ``total_sec``,
        ``clinch_sec``, ``ground_sec`` and the ground split ``back_sec``,
        ``mount_sec``, ``side_sec``, ``half_guard_sec``, ``guard_sec``,
        ``misc_ground_sec``), ``sig_strikes`` (position → target →
        ``landed`` / ``attempted``) and ``total_strikes``. ``None`` means not
        tracked for that bout; ``0`` is a real zero. Tracked reliably from
        2007. ``last_meta["official"]`` is true once every line is the
        official post-fight figure. Below Pro the API answers 403
        ``tier_required`` (raised as :class:`FightAPIError`).
        """
        return self.get(f"fights/{fight_id}/positions")

    def fight_weigh_ins(self, fight_id: int) -> Optional[Dict[str, Any]]:
        """Both corners' official weigh-in for one bout (Hobby plans and up).

        The same object as one row of :meth:`event_weigh_ins`: the bout's
        ``weight_class``, ``is_title`` and ``catchweight_lbs`` plus
        ``fighters`` — each corner's ``weight_lbs``, ``limit_lbs``,
        ``allowance_lbs``, ``missed_weight`` and ``over_by_lbs``. Returns
        ``None`` (with ``last_meta["note"]``) when no weight is on record for
        the bout — not weighed in yet, or outside the coverage: UFC cards
        (Contender Series included) from 2000, near-complete from 2006, as
        published by the promotion. On the free plan the API answers 403
        ``tier_required`` (raised as :class:`FightAPIError`).
        """
        return self.get(f"fights/{fight_id}/weigh-ins")

    # --------------------------------------------------------------- judges

    def find_fights(
        self,
        org: Optional[str] = None,
        *,
        title_only: Optional[bool] = None,
        method: Optional[str] = None,
        division: Optional[str] = None,
        fighter: Optional[str] = None,
        winner: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        main_events_only: Optional[bool] = None,
        order: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Completed bouts, filtered — newest first unless ``order="oldest"``.

        At least one narrowing filter is required (``title_only``, ``method``
        — ko / sub / dec / finish —, ``division``, ``fighter``, ``winner``,
        ``from_date``, ``to_date``, ``main_events_only``). The server serves
        25 rows a page and at most 10 pages. Each row is the bout plus its
        ``event`` (id, slug, title, org, starts_at).
        """
        return self._paginate(
            "fights/search",
            {
                "org": org,
                "title_only": _bool_param(title_only),
                "method": method,
                "division": division,
                "fighter": None if fighter is None else str(fighter),
                "winner": None if winner is None else str(winner),
                "from": from_date,
                "to": to_date,
                "main_events_only": _bool_param(main_events_only),
                "order": order,
            },
            limit,
        )

    def judges(
        self,
        q: Optional[str] = None,
        *,
        org: Optional[str] = None,
        min_fights: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Every official who has scored a launch-org bout, busiest first.

        Each row carries career shape: fights, rounds scored, rounds scored
        10-8 or wider, three-judge cards that came back split, and
        ``lone_dissents`` — cards where this judge alone picked the other
        corner. Rates mean little below ~10 fights; pass ``min_fights=10``.
        """
        return self._paginate(
            "judges", {"q": q, "org": org, "min_fights": min_fights}, limit
        )

    def judge(self, judge_id: int) -> Dict[str, Any]:
        """One official's career aggregates."""
        return self.get(f"judges/{judge_id}")

    def split_decisions(
        self,
        org: Optional[str] = None,
        *,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Split and majority decisions, newest first, with every judge's card
        and the dissenting judges named. Commission records only."""
        return self._paginate(
            "scorecards/splits", {"org": org, "from": from_date, "to": to_date}, limit
        )

    def judge_scorecards(
        self, judge_id: int, *, limit: Optional[int] = None
    ) -> Iterator[Dict[str, Any]]:
        """Every card this judge has turned in, newest first.

        Each entry is the bout, its event, the decision type and this judge's
        own card, with ``lone_dissent`` / ``split`` flags and the
        ``colleagues``' totals. For the full round-by-round panel on one bout
        use :meth:`fight_scorecards`.
        """
        return self._paginate(f"judges/{judge_id}/scorecards", {}, limit)

    # -------------------------------------------------------------- referees

    def referees(
        self,
        q: Optional[str] = None,
        *,
        org: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Every referee who has worked a settled launch-org bout, busiest first.

        Each row: ``slug`` (a slug of the name — spelling variants fold
        together), ``bouts``, ``by_org``, first and last bout, ``finish_rate``,
        ``methods`` (ko_tko / submission / decision / other) and
        ``avg_fight_time_sec``. ``q`` is accent- and spacing-insensitive.
        """
        return self._paginate("referees", {"q": q, "org": org}, limit)

    def referee(self, slug: str) -> Dict[str, Any]:
        """One referee's career aggregates, e.g. ``referee("herb-dean")``."""
        return self.get(f"referees/{slug}")

    def referee_fights(self, slug: str, *, limit: Optional[int] = None) -> Iterator[Dict[str, Any]]:
        """Every settled bout one referee worked, newest first (the bout plus its ``event``)."""
        return self._paginate(f"referees/{slug}/fights", {}, limit)

    # -------------------------------------------------------------- coverage

    def coverage(self, org: Optional[str] = None) -> List[Dict[str, Any]]:
        """What the database holds per launch org per year: events, settled bouts
        and how many carry stats, round stats, commission scorecards and a
        consensus odds line (counts plus 0-1 ``*_rate``), with ``totals`` and
        ``last_result_at``. Computed from the data, refreshed every 30 minutes."""
        return self.get("coverage", org=org)

    # -------------------------------------------------------------- fighters

    def fighters(
        self,
        q: Optional[str] = None,
        *,
        org: Optional[str] = None,
        country: Optional[str] = None,
        roster_status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Roster search. Every row carries ``roster``: the promotion's own
        published roster status, ``[{"org", "status", "since", "checked_at"}]``
        (``status`` is ``active``, ``off_roster`` — no longer listed on the
        roster — or ``retired``; ``[]`` when none). ``roster_status`` keeps one
        status and needs ``org="ufc"`` (the promotion that publishes its
        roster); without it the API answers 400 ``invalid_filter``."""
        return self._paginate(
            "fighters", {"q": q, "org": org, "country": country, "roster_status": roster_status}, limit
        )

    def fighter(self, id_or_slug: str, *, include: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Bio, ``records`` (career + per-org W-L-D keyed ``pro_mma`` / ``ufc`` / …),
        ``stats`` (one per-minute panel with a ``basis`` naming the bouts it
        covers), raw ``career_stats`` rows, Power Index, CC-licensed images,
        ``next_fight`` and ``last_fight``. ``include=["bonuses"]`` adds the UFC
        bonus ledger; ``include=["credentials"]`` adds grappling and wrestling
        pedigree, gyms and coaches (every row with ``sources`` and a
        ``confidence`` grade)."""
        return self.get(f"fighters/{id_or_slug}", include=",".join(include) if include else None)

    def fighter_history(self, id_or_slug: str) -> List[Dict[str, Any]]:
        """Complete multi-promotion career timeline."""
        return self.get(f"fighters/{id_or_slug}/history")

    def fighter_stats(self, id_or_slug: str) -> List[Dict[str, Any]]:
        """Raw career stat rows per scope (``pro-mma``, ``ufc-only`` …). For the
        readable split use ``fighter()["records"]`` / ``fighter()["stats"]``."""
        return self.get(f"fighters/{id_or_slug}/stats")

    def fighter_rankings(self, id_or_slug: str) -> List[Dict[str, Any]]:
        """Every ranking row the fighter ever held, newest first, across every
        board (``board`` is ``official`` / ``meta``; ``is_champion`` when rank 0).
        The endpoint is cursor-paginated since 2026-09-24 — this walks every
        page so the list is complete (a long career is 900+ rows)."""
        return list(self._paginate(f"fighters/{id_or_slug}/rankings", {}, None))

    def fighter_power_index(self, id_or_slug: str) -> Any:
        return self.get(f"fighters/{id_or_slug}/power-index")

    def fighter_discipline(self, id_or_slug: str) -> Optional[Dict[str, Any]]:
        """The confirmed fouls in a fighter's UFC bouts (Pro plans and up).

        Since 8 December 2018: eye pokes and low blows from the official
        in-fight log, plus any other foul (an illegal knee to a grounded
        opponent, an upkick, a headbutt, a bite, a fence grab) confirmed by
        the athletic commission's point deduction or by the official result.
        ``committed`` and ``drawn`` (``total``, ``eye_pokes``, ``low_blows``,
        ``other``), ``points_deducted``, ``stoppage_sec``, ``fouls_per_15``
        (``None`` under 5 tracked bouts or 30 minutes), ``tracked_fights``,
        ``cage_seconds`` and ``incidents`` — every confirmed foul, most
        recent first, with the event, opponent, ``role`` (``committed`` /
        ``drawn``), ``reason`` (the foul: ``eye_poke``, ``low_blow``,
        ``illegal_knee``, ``illegal_kick``, ``headbutt``, ``illegal_strike``,
        ``fence``, ``biting``, ``other``), ``basis`` (``log``, ``deduction``
        or ``result``), ``round``, ``elapsed_sec``, ``stoppage_sec``,
        ``points_deducted`` and ``ended_bout``. A ``generic`` stoppage with
        no record behind it is never counted. A recorded foul is not a ruling
        on intent. Returns ``None`` (with ``last_meta["note"]``) for a
        fighter with fewer than 3 tracked bouts and no recorded foul. Below
        Pro the API answers 403 ``tier_required``
        (raised as :class:`FightAPIError`).
        """
        return self.get(f"fighters/{id_or_slug}/discipline")

    def fighter_positions(self, id_or_slug: str) -> Optional[Dict[str, Any]]:
        """A fighter's career position profile (Pro plans and up).

        ``time`` — seconds at distance, in the clinch and on the ground with
        their 0–1 shares of ``cage_seconds`` — and ``control``: ``for_sec`` /
        ``against_sec`` plus ``by_position`` (``back``, ``mount``, ``side``,
        ``half_guard``, ``guard``, ``clinch``), over the fighter's settled
        bouts with tracked positions (``tracked_fights``). Returns ``None``
        (with ``last_meta["note"]``) under 3 such bouts. Below Pro the API
        answers 403 ``tier_required`` (raised as :class:`FightAPIError`).
        """
        return self.get(f"fighters/{id_or_slug}/positions")

    def fighter_weigh_ins(self, id_or_slug: str) -> List[Dict[str, Any]]:
        """A fighter's official weigh-in history, newest first (Hobby plans and up).

        Each row: ``fight_id``, ``date``, ``event``, ``weight_class``,
        ``is_title``, ``status``, the fighter's ``corner``, the weight made
        (``weight_lbs``), ``limit_lbs``, ``allowance_lbs`` (1 for a non-title
        bout, 0 for a title bout), ``missed_weight``, ``over_by_lbs`` and the
        ``opponent`` (``id``, ``slug``, ``name``, their own ``weight_lbs`` and
        ``missed_weight``). ``last_meta`` totals it: ``weigh_ins``,
        ``missed``, ``heaviest_lbs``, ``lightest_lbs``. Cancelled bouts are
        left out; a fighter with none on record gets an empty list.

        Coverage: UFC cards (Contender Series included) from 2000,
        near-complete from 2006, as published by the promotion, in pounds
        (whole pounds before 2012). On the free plan the API answers 403
        ``tier_required`` (raised as :class:`FightAPIError`).
        """
        return self.get(f"fighters/{id_or_slug}/weigh-ins")

    def fighter_style(self, id_or_slug: str) -> Optional[Dict[str, Any]]:
        """A fighter's style profile: how they fight, as percentiles (Hobby plans and up).

        ``scores`` holds four 0–100 percentiles — ``striking``, ``clinch``,
        ``wrestling``, ``submission`` — and ``primary_style`` /
        ``secondary_style`` are read off them (``striker``,
        ``clinch_fighter``, ``wrestler``, ``submission_grappler`` or
        ``all_rounder``; the secondary may be ``None``). ``traits`` are
        percentiles for single qualities (``volume``, ``accuracy``,
        ``power``, ``striking_defense``, ``takedown_defense``, ``control``,
        ``pace``, ``finishing``, ``durability``), ``metrics`` the raw career
        rates behind them, ``division`` the four scores against the fighter's
        own weight class (``None`` when it has fewer than 30 profiled
        fighters), ``sample`` the bouts and seconds the profile rests on,
        ``population`` the field it is ranked against, plus ``sport``,
        ``formula_version`` and ``computed_at``. A score whose inputs are
        not published for the fighter's bouts is ``None``, never zero.

        UFCalendar's own calculation from per-bout statistics; percentiles
        against every fighter in the same sport with 3+ bouts with statistics
        and 15+ minutes of fight time. It is not a promotion's rating and it
        describes how a fighter has fought, not how good they are. Returns
        ``None`` (with ``last_meta["note"]``) for a fighter under that
        sample. On the free plan the API answers 403 ``tier_required``
        (raised as :class:`FightAPIError`).
        """
        return self.get(f"fighters/{id_or_slug}/style")

    def compare(self, a: str, b: str) -> Dict[str, Any]:
        """Two fighters side by side (slugs or ids): bios with age, career
        stats, strike mix, win streaks, ``head_to_head``, ``common_opponents``,
        the ``booked_bout`` between them, the UFCalendar model ``prediction``
        for it (UFC; not betting advice) and ``power_index`` ratings."""
        return self.get("compare", a=a, b=b)

    # -------------------------------------------------------------- rankings

    def rankings(self, org: str = "ufc", *, date: Optional[str] = None, board: Optional[str] = None) -> Dict[str, Any]:
        """Official board, point-in-time. ``date="YYYY-MM-DD"`` returns the board
        valid on that day (UFC history back to 2013; rank 0 = champion)."""
        return self.get(f"rankings/{org}", date=date, board=board)

    def division_rankings(self, org: str, division: str, *, date: Optional[str] = None) -> Dict[str, Any]:
        return self.get(f"rankings/{org}/{division}", date=date)

    def champions(self, org: Optional[str] = None, *, division: Optional[str] = None) -> Any:
        """Current champions across every launch org, or one ``org`` /
        ``division`` (e.g. ``champions("ufc", division="lightweight")``)."""
        return self.get("champions", org=org, division=division)

    def power_index(
        self,
        org: str = "ufc",
        *,
        view: Optional[str] = None,
        division: Optional[str] = None,
        days: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """UFCalendar Power Index board. ``view="movers"`` = biggest risers over
        ``days`` (default 365), ``view="peaks"`` = all-time peak ratings;
        ``division`` (e.g. ``"lightweight"``) narrows any view."""
        return self.get(f"power-index/{org}", view=view, division=division, days=days, limit=limit)

    # --------------------------------------------------------------- rosters

    def roster(
        self,
        org: str = "ufc",
        *,
        status: Optional[str] = None,
        division: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """A promotion's roster as published by the promotion (Pro plans and up).

        ``status`` is ``active`` (default), ``off_roster`` (no longer listed on
        the roster; the promotion does not say why) or ``retired``; ``division``
        narrows to one division slug (``"featherweight"``). Each row:
        ``fighter``, ``roster`` (``status``, ``since`` — first observed, ``None``
        when it predates our first check — ``checked_at``, ``division``),
        ``last_fight`` and ``next_fight``. Sorted by name; walks every page.
        Below Pro the API answers 403 ``tier_required`` (raised as
        :class:`FightAPIError`).
        """
        return self._paginate(f"rosters/{org}", {"status": status, "division": division}, limit)

    def roster_moves(
        self,
        org: str = "ufc",
        *,
        since: Optional[str] = None,
        until: Optional[str] = None,
        kind: Optional[str] = None,
        fighter: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Confirmed roster moves as published by the promotion, newest first
        (Pro plans and up): ``kind`` ``signed``, ``left``, ``retired`` or
        ``returned``, ``from_status`` / ``to_status``, and the window the move
        happened in (``previous_checked_at`` → ``observed_at``); ``backfilled``
        moves were reconstructed from archived profiles. ``since`` / ``until``
        are ``YYYY-MM-DD`` (UTC) or ISO-8601; ``fighter`` is a slug or id. The
        ``roster.changed`` webhook delivers the same object."""
        return self._paginate(
            f"rosters/{org}/moves", {"since": since, "until": until, "kind": kind, "fighter": fighter}, limit
        )

    # ------------------------------------------------------------ matchmaker

    def matchmaker(
        self, org: str = "ufc", *, division: Optional[str] = None, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """UFCalendar's matchmaker: the fights worth making in one MMA promotion,
        scored 0-100, across the roster or for one ``division``
        (``last_meta["divisions"]`` lists the valid ones). Not a list of
        bookings; computed without the site's Fight DNA factor."""
        return self.get(f"matchmaker/{org}", division=division, limit=limit)

    def whos_next(self, fighter: str, *, limit: Optional[int] = None) -> Dict[str, Any]:
        """Who one fighter (slug or id) should fight next: the best-scored
        opponents with the Power Index win probability for each, plus the
        bout already booked (``booked_next``)."""
        return self.get(f"matchmaker/next/{fighter}", limit=limit)

    # ---------------------------------------------------------------- stats

    def leaderboard(
        self,
        org: str,
        metric: str,
        *,
        division: Optional[str] = None,
        country: Optional[str] = None,
        population: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """One Record Book leaderboard for one promotion (``metric`` e.g.
        ``"wins"``, ``"fastest_knockout"``, ``"finish_rate"``). Narrow with
        ``division`` (slug), ``country`` (ISO-2) or ``population="active"`` —
        not ``country`` and ``active`` together. ``last_meta["metric"]`` names
        the unit and what ``value_secondary`` means."""
        return self.get(
            "stats/leaders",
            org=org, metric=metric, division=division, country=country,
            population=population, limit=limit,
        )

    def record_book(
        self,
        org: str,
        *,
        division: Optional[str] = None,
        country: Optional[str] = None,
        population: Optional[str] = None,
        scope: Optional[str] = None,
        top: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Every leaderboard's top rows (``top``, default 10, max 25) for one
        promotion, grouped by category: ``[{category, boards: [{metric, rows}]}]``.
        ``scope`` = ``career`` · ``single_fight`` · ``round`` · ``division`` · ``event``."""
        return self.get(
            "stats/record-book",
            org=org, division=division, country=country, population=population,
            scope=scope, top=top,
        )

    def year_stats(self, year: int, *, org: Optional[str] = None) -> Dict[str, Any]:
        """One calendar year in numbers for one promotion, or every covered
        promotion when ``org`` is omitted: events, title fights, finish methods,
        divisions, fastest finishes, upsets, Power Index climbers, busiest
        fighters, host countries and the most-used judges."""
        return self.get(f"stats/years/{year}", org=org)

    # ----------------------------------------------------------------- misc

    def predictions_upcoming(self, *, event: Optional[str] = None) -> Any:
        """Model win probabilities for upcoming UFC bouts; ``event`` narrows to one card."""
        return self.get("predictions/upcoming", event=event)

    def broadcast_rights(
        self, org: str = "ufc", *, country: Optional[str] = None, series: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Who airs the promotion, per ISO-2 country — the org-wide deals, or a
        UFC sub-series grid with ``series="dwcs"`` / ``"rtufc"``."""
        return self.get(f"broadcast-rights/{org}", country=country, series=series)

    def venues(
        self,
        q: Optional[str] = None,
        *,
        country: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Venues that hosted a covered promotion, alphabetical. ``q`` (2+
        characters) matches name or city; ``country`` is an ISO-2 code or an
        English country name."""
        return self._paginate("venues", {"q": q, "country": country}, limit)

    def venue(self, venue_id: int) -> Dict[str, Any]:
        return self.get(f"venues/{venue_id}")

    def venue_events(
        self,
        venue_id: int,
        *,
        status: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        order: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Every covered event at one venue, newest first (``order="asc"`` reverses)."""
        return self._paginate(
            f"venues/{venue_id}/events",
            {"status": status, "from": from_date, "to": to_date, "order": order},
            limit,
        )

    def search(self, q: str) -> Any:
        return self.get("search", q=q)

    def articles(
        self,
        q: Optional[str] = None,
        *,
        tag: Optional[str] = None,
        locale: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """UFCalendar's own editorial archive, newest first. ``q`` (2+
        characters) matches title, summary or a tag; ``tag`` is exact;
        ``locale`` is one of the 13 site languages (English fallback)."""
        return self._paginate("articles", {"q": q, "tag": tag, "locale": locale}, limit)

    def article(self, slug: str, *, locale: Optional[str] = None) -> Dict[str, Any]:
        """One article: full Markdown ``body_md`` (client widgets removed),
        author, tags, ``published_at``; ``served_locale`` names
        the language delivered."""
        return self.get(f"articles/{slug}", locale=locale)

    def usage(self) -> Dict[str, Any]:
        """Your key's month-to-date quota usage. On an owner-granted trial,
        ``trial_ends_at`` is when it ends (``None`` otherwise)."""
        return self.get("usage")

    def calendar_ics_url(self, org: str = "ufc") -> str:
        """Subscribable ICS feed URL for calendar apps (authenticates via ``?key=``)."""
        return f"{self.base_url}/calendar/{org}.ics?key={self.api_key}"

    # ------------------------------------------------------------- webhooks

    def webhook_endpoints(self) -> List[Dict[str, Any]]:
        return self.get("webhook-endpoints")

    def create_webhook_endpoint(self, url: str, events: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Register a signed webhook (Pro plans and up). ``events`` ⊆
        :data:`WEBHOOK_EVENTS`: ``event.announced``, ``fight.result``,
        ``card.changed``, ``event.completed``, ``odds.moved`` (the consensus
        line on an upcoming bout moved 5+ implied-probability points or the
        favourite flipped), ``roster.changed``, ``fight.stats_ready`` (every
        promotion, once per bout when a settled bout's statistics land) and
        the round-level events ``event.started``, ``fight.started``,
        ``round.started``, ``round.ended``, ``fight.ended``.

        The round-level events fire on UFC cards (Contender Series included)
        within seconds of the official in-fight log. Every body carries
        ``occurred_at`` and ``unofficial: True``; ``round.ended`` carries the
        round's unofficial ``stats`` per corner and ``fight.ended`` an
        ``unofficial_result`` (winner and method as announced, or ``None``
        when no call was logged within four minutes). The official verdict is always
        ``fight.result``.

        The signing secret is returned ONCE in the response."""
        body: Dict[str, Any] = {"url": url}
        if events:
            body["events"] = list(events)
        return self._request("POST", "webhook-endpoints", json=body).get("data")

    def delete_webhook_endpoint(self, endpoint_id: int) -> None:
        self._request("DELETE", f"webhook-endpoints/{endpoint_id}")

    def rotate_webhook_secret(self, endpoint_id: int) -> Dict[str, Any]:
        return self._request("POST", f"webhook-endpoints/{endpoint_id}/rotate-secret").get("data")
