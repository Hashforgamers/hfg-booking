"""Reading squad_details["player_joins"] (written by services.session_players) and
["player_leaves"] (written by services.player_checkout). No database access.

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


def leaves_of(details):
    """Players who checked out before the session ended, and any who came back."""
    leaves = details_of(details).get("player_leaves")
    return [e for e in leaves if isinstance(e, dict) and e.get("position")] if isinstance(leaves, list) else []


def gone(details):
    """Positions checked out and not back."""
    return {int(p) for p, e in {e["position"]: e for e in leaves_of(details)}.items() if not e.get("returned_at")}


def everyone(details):
    """Players who were ever in the session."""
    details = details_of(details)
    try:
        return max(1, int(details.get("player_count") or details.get("playerCount") or 1))
    except (TypeError, ValueError):
        return 1


def playing_count(details):
    """Players in the session now: what extra time and extensions are charged for."""
    return max(1, everyone(details) - len(gone(details)))


def _at(value):
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def extra_shares(details):
    """{charge: {"until", "parts": {player: rupees}}}: whose extra time a charge was for, when it
    was not the same for everyone playing."""
    found = {}
    shares = details_of(details).get("extra_shares")
    for charge, one in (shares.items() if isinstance(shares, dict) else ()):
        try:
            parts = {int(p): float(a) for p, a in one["parts"].items() if float(a) > 0}
            if parts:
                found[int(charge)] = {"until": _at(one.get("until")), "parts": parts}
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return found


def present(details, start, end, left=None):
    """[(until, positions)] covering start..end: who was playing in each part of it.
    left: {position: moment} of players about to be recorded as gone."""
    spans = [(place, out, None) for place, out in (left or {}).items()]
    for leave in leaves_of(details):
        out = _at(leave.get("billed_until") or leave.get("left_at"))
        if out:
            spans.append((int(leave["position"]), out, _at(leave.get("returned_at"))))
    cuts = sorted({t for _, out, back in spans for t in (out, back) if t and start < t < end} | {end})
    parts, begin = [], start
    for cut in cuts:
        away = {p for p, out, back in spans if out <= begin and (back is None or back > begin)}
        parts.append((cut, [p for p in range(1, everyone(details) + 1) if p not in away] or [1]))
        begin = cut
    return parts
