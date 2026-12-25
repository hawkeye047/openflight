"""Whether an accepted LCMF result may become the shot's launch angle.

The runtime already compares the TI range-track speed with OPS ball speed and
searches for an OPS-compatible track (see docs/iwr6843/low-confidence-recovery.md).
When that search finds nothing, the first-pass result keeps its angle and is
relabelled ``accepted_track_speed_warning``: the two radars still disagree, or
the track speed needed to compare them is missing. That status passes
``LCMFResult.accepted`` and used to reach the shot as an ordinary radar angle.

This module is only the gate on that label. It adds no recovery logic.
"""

from __future__ import annotations

UNRESOLVED_TRACK_SPEED_STATUS = "accepted_track_speed_warning"
UNRESOLVED_TRACK_SPEED_REASON = "track_speed_disagreement_unresolved"

# Accepted statuses the estimator and runtime are known to produce.
CORROBORATED_STATUSES = frozenset({"accepted", "accepted_ops_guided"})
LOWER_CONFIDENCE_STATUSES = frozenset(
    {"accepted_ops_guided_single_channel", "accepted_low_confidence_recovery"}
)


def launch_angle_withheld_reason(measurement) -> str | None:
    """Reason an accepted result must not become the shot's launch angle.

    Returns ``None`` when the angle may be used. A result that is not accepted
    is not this function's business: the caller already withholds it.

    A result with no ``status`` attribute is allowed, so existing callers and
    test doubles that predate statuses keep working. A status that is present
    but not recognised is withheld rather than trusted.
    """
    if not getattr(measurement, "accepted", False):
        return None
    if not hasattr(measurement, "status"):
        return None
    status = measurement.status
    if status == UNRESOLVED_TRACK_SPEED_STATUS:
        return UNRESOLVED_TRACK_SPEED_REASON
    if status in CORROBORATED_STATUSES or status in LOWER_CONFIDENCE_STATUSES:
        return None
    return f"unrecognised_accepted_status:{status}"


RADAR_QUALITY_SCHEMA = 1

# What the runtime's second pass did, read from the status label alone. A status
# that is not listed has an unknown recovery history.
_RECOVERY_BY_STATUS = {
    "accepted": "none",
    "accepted_ops_guided": "ops_guided",
    "accepted_ops_guided_single_channel": "ops_guided",
    "accepted_low_confidence_recovery": "impact_time",
    UNRESOLVED_TRACK_SPEED_STATUS: "unresolved",
}


def _channel_support(measurement) -> str:
    """How many channels the angle rests on, from the result's own evidence.

    ``single_channel`` and ``channels_used`` are set independently of the
    status, so an ``accepted`` first-pass result can rest on one channel.
    Evidence that is absent or disagrees with itself is reported as such and
    is never read as corroboration.
    """
    single = getattr(measurement, "single_channel", None)
    channels = getattr(measurement, "channels_used", None)
    if getattr(measurement, "angle_deg", None) is None:
        return "unknown"  # no angle, so there is nothing for a channel to support
    if not isinstance(single, bool) or not isinstance(channels, (list, tuple)):
        return "unknown"
    names = list(channels)
    # Names must be distinct, non-empty strings with no surrounding whitespace.
    # A repeated, blank or padded name ("two8" and "two8 ") is malformed
    # evidence, not a second channel.
    malformed = any(not isinstance(n, str) or not n or n != n.strip() for n in names)
    if malformed or len(set(names)) != len(names):
        return "conflicting"
    count = len(names)
    if single and count == 1:
        return "single"
    if not single and count >= 2:
        return "multiple"
    return "conflicting"


def radar_quality(
    measurement,
    *,
    outcome: str,
    reason: str | None = None,
    ops_ball_speed_mph: float | None = None,
    speed_warning_overridden: bool = False,
) -> dict:
    """Evidence behind the vertical radar angle, for the fork's shot event.

    ``outcome`` is what the server did with the result: ``used``,
    ``withheld``, ``rejected``, ``no_measurement``, ``no_capture``,
    ``invalid_capture`` or ``processing_failed``. This records evidence only.
    It does not decide whether a consumer may show a carry.
    """
    quality: dict = {
        "schema": RADAR_QUALITY_SCHEMA,
        "outcome": outcome,
        "reason": reason,
        "status": None,
        "angle_deg": None,
        "single_channel": None,
        "channels_used": None,
        "channel_support": "unknown",
        "component_std_deg": None,
        "n_frames": None,
        "recovery": None,
        "track_speed_mph": None,
        "ops_ball_speed_mph": ops_ball_speed_mph,
        "speed_warning_overridden": speed_warning_overridden,
    }
    if measurement is None:
        return quality
    status = getattr(measurement, "status", None)
    single = getattr(measurement, "single_channel", None)
    channels = getattr(measurement, "channels_used", None)
    quality.update(
        status=status,
        angle_deg=getattr(measurement, "angle_deg", None),
        single_channel=single if isinstance(single, bool) else None,
        channels_used=list(channels) if channels is not None else None,
        channel_support=_channel_support(measurement),
        component_std_deg=getattr(measurement, "component_std_deg", None),
        n_frames=getattr(measurement, "n_frames", None),
        recovery=_RECOVERY_BY_STATUS.get(status) if isinstance(status, str) else None,
        track_speed_mph=getattr(measurement, "track_speed_mph", None),
    )
    return quality
