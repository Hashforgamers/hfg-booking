"""Reading squad_details["player_joins"] (written by services.session_players). No database access.

Each entry is one group of friends who joined a running session: the
transactions they were charged with and the window ("from" - "until") those
charges paid for.
"""
from datetime import datetime

WHOLE = "whole"
REMAINING = "remaining"


def details_of(value):
    return dict(value) if isinstance(value, dict) else {}


def joins_of(details):
    joins = details_of(details).get("player_joins")
    return [j for j in joins if isinstance(j, dict)] if isinstance(joins, list) else []


def join_windows(details, charge_mode=None):
    """{transaction_id: (start, end)} of the time each join's charges paid for."""
    windows = {}
    for join in joins_of(details):
        if charge_mode and join.get("charge_mode") != charge_mode:
            continue
        try:
            span = (datetime.fromisoformat(join["from"]), datetime.fromisoformat(join["until"]))
        except (KeyError, TypeError, ValueError):
            continue
        if span[1] > span[0]:
            windows.update({int(t): span for t in join.get("transaction_ids") or []})
    return windows
