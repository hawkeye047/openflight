"""Sensitivity sweeps over the synthetic inputs: ``python -m openflight.scenario.sweep``.

Every row feeds the unmodified pipeline one ideal 45 m/s (100.7 mph) target at
18 degrees and varies what the speed radar is made to report, the signal level
or the saturation. Synthetic and deliberately inconsistent: the tables show how
the code responds, not how often any of this happens on hardware.
"""

from __future__ import annotations

import logging

import numpy as np

from . import player as sp

SEEDS = (7, 8, 9, 10, 11)


def _quality(**kwargs) -> tuple[dict, dict]:
    kwargs.setdefault("ball_ms", 45.0)
    kwargs.setdefault("launch_deg", 18.0)
    records = sp.run_scenario(sp._raw("sweep", "sweep", **kwargs))  # pylint: disable=protected-access
    shot = [r for r in records if r["kind"] == "event"][-1]["payload"]["shot"]
    return shot, shot.get("launch_angle_vertical_quality") or {}


def speed_sweep(snr_db: float) -> None:
    """What the estimator publishes as the speed radar's reading moves off the target's."""
    print(f"\nSpeed-radar reading against a 100.7 mph target, SNR {snr_db} dB, seed 7")
    print("ops_mph  status                              channels  track_mph  angle_deg  source")
    for ops in range(80, 155, 5):
        shot, q = _quality(ops_ball_mph=float(ops), snr_db=snr_db)
        print(
            f"{ops:7d}  {q.get('status', ''):35s} {q.get('channel_support', ''):8s}  "
            f"{q.get('track_speed_mph') or float('nan'):9.1f}  "
            f"{q.get('angle_deg') or float('nan'):9.2f}  {shot['launch_angle_vertical_source']}"
        )


def snr_sweep() -> None:
    """How many of five noise seeds end in an OPS-guided recovery, by signal level."""
    print("\nOPS-guided recoveries out of 5 seeds, by per-chirp SNR after the range FFT")
    print("snr_db  ops_130_guided  ops_150_guided  ops_150_two_channel")
    for snr in (54.5, 45.0, 40.0, 35.0, 30.0, 25.0, 20.0, 15.0):
        counts = []
        for ops in (130.0, 150.0):
            runs = [_quality(ops_ball_mph=ops, snr_db=snr, seed=seed)[1] for seed in SEEDS]
            guided = [q for q in runs if str(q.get("status", "")).startswith("accepted_ops_guided")]
            counts.append(len(guided))
            if ops == 150.0:
                counts.append(sum(q.get("channel_support") == "multiple" for q in guided))
        print(f"{snr:6.1f}  {counts[0]:14d}  {counts[1]:14d}  {counts[2]:19d}")


def saturation() -> None:
    """Floor reflection with and without int16 saturation, over five seeds."""
    print("\nFloor reflection (gain 0.6) with and without saturation, mean over 5 seeds")
    print("signal      reflection  angle_deg  spread")
    for saturating in (False, True):
        for gain in (0.0, 0.6):
            angles = [
                _quality(image_gain=gain, saturating=saturating, seed=seed)[1]["angle_deg"]
                for seed in SEEDS
            ]
            label = "saturated" if saturating else "in range "
            print(f"{label}   {gain:10.1f}  {np.mean(angles):9.2f}  {np.ptp(angles):6.2f}")


def main() -> None:
    """Print every table."""
    logging.disable(logging.CRITICAL)
    speed_sweep(30.0)
    speed_sweep(54.5)
    snr_sweep()
    saturation()


if __name__ == "__main__":
    main()
