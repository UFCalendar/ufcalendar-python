"""ufcalendar — Python client for the UFCalendar Fight API.

    from ufcalendar import FightAPI

    api = FightAPI("ufcalendar_...")            # or UFCALENDAR_API_KEY env var
    for event in api.events(org="ufc"):          # upcoming UFC cards, soonest first
        print(event["starts_at"], event["title"])

    board = api.rankings("ufc", date="2016-11-14")   # rankings point-in-time since 2013
    print(board["snapshot_date"], board["divisions"][0]["entries"][0])

Docs: https://api.ufcalendar.com/docs · pricing + the free plan:
https://www.ufcalendar.com/developers
"""

from .client import LIVE_WEBHOOK_EVENTS, WEBHOOK_EVENTS, FightAPI, FightAPIError

__all__ = ["FightAPI", "FightAPIError", "WEBHOOK_EVENTS", "LIVE_WEBHOOK_EVENTS"]
__version__ = "0.13.1"
