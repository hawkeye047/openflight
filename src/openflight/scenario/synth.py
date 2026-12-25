"""Synthetic raw radar data for the scenario player.

Everything here is invented signal, built so that the *real* processing code
has something to chew on. It models a point target and nothing else: no hands,
no shaft, no club head geometry, no net, no clutter, no horizontal (TX2)
channel. A result obtained from it says how the algorithms behave on a clean,
idealised input. It is never evidence of accuracy on hardware.

The IWR6843 cube builder follows ``tests/test_iwr6843_pipeline.synth_shot``,
which is the executable description of the firmware's wire format.
"""

from __future__ import annotations

import numpy as np

from openflight.iwr6843.dump import SAMPLE_RANGE_FFT_IQ16_WINDOWED, pack_dump, parse_dump
from openflight.iwr6843.lcmf import TX2_LOOP_PERIOD_S, TX2_VERTICAL_TDM_TAU_S
from openflight.iwr6843.music import LAM, steer
from openflight.iwr6843.tracking import RANGE_SPAN_M
from openflight.rolling_buffer.processor import RollingBufferProcessor
from openflight.rolling_buffer.types import IQCapture

RADAR_HEIGHT_M = 0.152
TILT_DEG = 10.4
TEE_RANGE_M = 1.5
MPS_TO_MPH = RollingBufferProcessor.MPS_TO_MPH
_ADC_CENTER = 2048


def _doppler_hz(mph: float) -> float:
    return 2 * (mph / MPS_TO_MPH) / RollingBufferProcessor.WAVELENGTH_M


def ops_capture(
    *,
    ball_mph: float,
    club_mph: float,
    seed: int,
    host_timestamp: float,
    noise_counts: float = 3.0,
) -> IQCapture:
    """OPS243 rolling buffer holding one outbound club tone and one ball tone."""
    rng = np.random.default_rng(seed)
    n = 4096
    t = np.arange(n) / RollingBufferProcessor.SAMPLE_RATE
    phase_club = 2 * np.pi * _doppler_hz(club_mph) * t
    phase_ball = 2 * np.pi * _doppler_hz(ball_mph) * t
    i_signal = 400 * np.cos(phase_club) + 300 * np.cos(phase_ball)
    q_signal = 400 * np.sin(phase_club) + 300 * np.sin(phase_ball)
    i_samples = np.rint(i_signal + _ADC_CENTER + rng.normal(0, noise_counts, n)).astype(int)
    q_samples = np.rint(q_signal + _ADC_CENTER + rng.normal(0, noise_counts, n)).astype(int)
    return IQCapture(
        sample_time=0.0,
        trigger_time=0.0,
        i_samples=i_samples.tolist(),
        q_samples=q_samples.tolist(),
        timestamp=host_timestamp,
    )


def ops_noise_capture(*, seed: int, host_timestamp: float) -> IQCapture:
    """An accepted trigger whose buffer holds no moving target at all."""
    rng = np.random.default_rng(seed)
    n = 4096
    return IQCapture(
        sample_time=0.0,
        trigger_time=0.0,
        i_samples=np.rint(_ADC_CENTER + rng.normal(0, 2.0, n)).astype(int).tolist(),
        q_samples=np.rint(_ADC_CENTER + rng.normal(0, 2.0, n)).astype(int).tolist(),
        timestamp=host_timestamp,
    )


NOISE_COUNTS = 6.0
N_ADC_SAMPLES = 128
# Assumed, not measured: the real per-chirp signal-to-noise ratio is unknown
# until hardware captures exist. See docs/development/scenario-player.md.
DEFAULT_SNR_DB = 30.0
FFT_SCALE = 0.25
# The first version of this generator: 400-count tones and an unscaled FFT,
# which drives the int16 output into its end stops.
SATURATING_AMPLITUDE = 400.0
SATURATING_FFT_SCALE = 1.0


def amplitude_for_snr(snr_db: float, noise: float = NOISE_COUNTS) -> float:
    """Tone amplitude giving ``snr_db`` per chirp and receiver after the range FFT."""
    return float(noise * np.sqrt(2.0 * 10.0 ** (snr_db / 10.0) / N_ADC_SAMPLES))


def iq16_endpoints(dump: bytes) -> int:
    """How many I or Q components of a dump sit on an int16 end stop."""
    _meta, cube = parse_dump(dump)
    return int(sum(np.isin(part, (-32768, 32767)).sum() for part in (cube.real, cube.imag)))


def iwr_raw_dump(  # pylint: disable=too-many-arguments,too-many-locals
    *,
    speed_ms: float,
    launch_deg: float,
    seed: int,
    image_gain: float = 0.0,
    snr_db: float | None = None,
    amplitude: float | None = None,
    noise: float = NOISE_COUNTS,
    n_frames: int = 18,
    n_loops: int = 12,
    frame_period_us: int = 4000,
    trigger_frame: int = 6,
) -> bytes:
    """Three-transmitter raw ADC dump of one point target leaving the tee.

    ``image_gain`` adds a floor reflection of that relative strength. Signal
    level is set by ``snr_db`` (per chirp and receiver, after the range FFT)
    or directly by ``amplitude`` in ADC counts.
    """
    if amplitude is None:
        amplitude = amplitude_for_snr(DEFAULT_SNR_DB if snr_db is None else snr_db, noise)
    rng = np.random.default_rng(seed)
    n_tx, n_samples = 3, N_ADC_SAMPLES
    res = RANGE_SPAN_M / n_samples
    cube = np.zeros((n_frames, n_tx * n_loops, 4, n_samples), dtype=complex)
    samples = np.arange(n_samples)
    tan_la = np.tan(np.radians(launch_deg))
    for slot in range(n_frames):
        t_slot = ((slot - trigger_frame) % n_frames) * frame_period_us / 1e6
        for loop in range(n_loops):
            t_s = t_slot + loop * TX2_LOOP_PERIOD_S
            disp = speed_ms * t_s
            x_m = TEE_RANGE_M + disp
            h_m = tan_la * disp
            rbin = x_m / res
            if rbin >= n_samples - 2:
                continue
            theta = np.arctan2(h_m, x_m) - np.radians(TILT_DEG)
            phys = steer(theta, 8)
            if image_gain:
                theta_img = np.arctan2(-(h_m + 2 * RADAR_HEIGHT_M), x_m) - np.radians(TILT_DEG)
                phys = phys + image_gain * steer(theta_img, 8)
            chip = phys[::-1].copy()
            tone = np.exp(2j * np.pi * rbin * samples / n_samples)
            doppler = np.exp(1j * 4 * np.pi * disp / LAM)
            tdm = np.exp(1j * 4 * np.pi * speed_ms * TX2_VERTICAL_TDM_TAU_S / LAM)
            for rx in range(4):
                cube[slot, n_tx * loop, rx] = amplitude * doppler * chip[rx] * tone
                cube[slot, n_tx * loop + n_tx - 1, rx] = (
                    amplitude * doppler * chip[4 + rx] * tdm * tone
                )
    cube += rng.standard_normal(cube.shape) * noise + 1j * rng.standard_normal(cube.shape) * noise
    return pack_dump(
        cube, n_tx=n_tx, trigger_frame=trigger_frame, version=3, frame_period_us=frame_period_us
    )


def iwr_snapshot_dump(raw: bytes, *, n_bins: int = 53, fft_scale: float = FFT_SCALE) -> bytes:
    """Convert a raw ADC dump to the per-frame range-window format the firmware ships.

    The FFT is rectangular, as in the firmware (its HWA window is disabled).
    ``fft_scale`` stands in for the firmware's fixed-point scaling, which this
    model does not reproduce; the default keeps every value inside int16.
    """
    meta, cube = parse_dump(raw)
    rfft = np.fft.fft(cube, axis=-1) * fft_scale
    n_frames = meta["n_frames"]
    third = n_frames // 3
    chronological = (20,) * third + (32,) * third + (47,) * (n_frames - 2 * third)
    starts = tuple(
        chronological[(slot - meta["trigger_frame"]) % n_frames] for slot in range(n_frames)
    )
    cropped = np.stack([frame[..., s : s + n_bins] for frame, s in zip(rfft, starts)])
    return pack_dump(
        cropped,
        n_tx=meta["n_tx"],
        trigger_frame=meta["trigger_frame"],
        version=4,
        frame_period_us=meta["frame_period_us"],
        sample_fmt=SAMPLE_RANGE_FFT_IQ16_WINDOWED,
        range_bin_starts=starts,
    )
