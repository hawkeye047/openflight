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
