"""
Rolling Buffer Monitor - Alternative to LaunchMonitor for rolling buffer mode.

Provides the same interface as LaunchMonitor but uses rolling buffer capture
and post-processing for higher resolution speed data and spin detection.
"""

import copy
import logging
import threading
import time
from datetime import datetime
from typing import Callable, List, Optional

from ..clubs import ClubType
from ..clubs.physics import get_club_physics
from ..launch_monitor import Shot, estimate_carry_distance, summarize_shots
from ..ops243 import OPS243Radar, SpeedReading
from ..session_logger import get_session_logger, log_session_error
from .processor import RollingBufferProcessor
from .trigger import create_trigger
from .types import IQCapture, ProcessedCapture, SpeedTimeline

logger = logging.getLogger("openflight.rolling_buffer.monitor")


def get_optimal_spin_for_ball_speed(
    ball_speed_mph: float, club: ClubType = ClubType.DRIVER
) -> float:
    """
    Get optimal spin rate for a given ball speed.

    Based on TrackMan/PING research data:
    - Higher ball speeds require LESS spin for optimal carry
    - Lower ball speeds need MORE spin to maintain lift

    Reference data points (driver):
    - 120 mph ball speed → ~2900 rpm optimal
    - 140 mph ball speed → ~2700 rpm optimal
    - 160 mph ball speed → ~2550 rpm optimal (Tour average zone)
    - 180 mph ball speed → ~2050 rpm optimal

    Args:
        ball_speed_mph: Ball speed in mph
        club: Club type (affects optimal spin)

    Returns:
        Optimal spin rate in RPM
    """
    # Driver optimal spin (baseline) - interpolated from TrackMan/PING data
    # Table: (min_speed, base_rpm_at_upper_bound, rpm_per_mph_below_upper, upper_bound)
    _spin_table = [
        (180, 2050, 0, 999),
        (170, 2050, 25, 180),
        (160, 2300, 25, 170),
        (140, 2550, 7.5, 160),
        (120, 2700, 10, 140),
        (100, 2900, 10, 120),
    ]

    optimal = 3200  # Default for speeds below 100 mph
    for min_speed, base_rpm, rpm_per_mph, upper in _spin_table:
        if ball_speed_mph >= min_speed:
            optimal = base_rpm + (upper - ball_speed_mph) * rpm_per_mph
            break

    multiplier = get_club_physics(club).optimal_spin_multiplier
    return optimal * multiplier


def estimate_carry_with_spin(
    ball_speed_mph: float,
    spin_rpm: float,
    club: ClubType = ClubType.DRIVER,
    club_speed_mph: Optional[float] = None,
) -> float:
    """
    Estimate carry distance using ball speed, spin rate, and optional club speed.

    Based on TrackMan/PING research data and physics:
    - Ball speed is primary factor (~85% of distance variance)
    - Spin rate affects trajectory via Magnus effect (lift)
    - Optimal spin varies inversely with ball speed
    - Smash factor validates contact quality

    Reference data points (driver, optimal conditions):
    - 120 mph ball speed → ~198 yards carry
    - 140 mph ball speed → ~231 yards carry
    - 160 mph ball speed → ~271 yards carry (Tour average: 167 mph → 275 yds)
    - 180 mph ball speed → ~310 yards carry

    Spin effects:
    - Too LOW: Ball "falls out of sky" - significant distance loss
    - Optimal: Maximum carry for given ball speed
    - Too HIGH: Ball "balloons" - moderate distance loss

    Args:
        ball_speed_mph: Ball speed in mph
        spin_rpm: Spin rate in RPM
        club: Club type for distance calculation
        club_speed_mph: Optional club head speed for smash factor validation

    Returns:
        Estimated carry distance in yards
    """
    # Get base carry from existing lookup table (TrackMan-derived)
    base_carry = estimate_carry_distance(ball_speed_mph, club)

    # Calculate optimal spin for this ball speed and club
    optimal_spin = get_optimal_spin_for_ball_speed(ball_speed_mph, club)

    # Calculate spin deviation
    spin_delta = spin_rpm - optimal_spin
    spin_delta_abs = abs(spin_delta)

    # Apply asymmetric spin adjustment
    # Low spin hurts MORE than high spin (ball falls out of sky vs balloons)
    if spin_delta < 0:
        # LOW SPIN: More severe penalty
        # Research shows ~1.2 yards lost per 100 rpm below optimal
        # Cap at 18% max penalty for extremely low spin
        penalty_per_100rpm = 0.012  # 1.2% per 100 rpm
        spin_factor = 1.0 - (spin_delta_abs / 100) * penalty_per_100rpm
        spin_factor = max(0.82, spin_factor)
    else:
        # HIGH SPIN: Less severe penalty (ball balloons but still carries)
        # Research shows ~0.8 yards lost per 100 rpm above optimal
        # Cap at 12% max penalty for extremely high spin
        penalty_per_100rpm = 0.008  # 0.8% per 100 rpm
        spin_factor = 1.0 - (spin_delta_abs / 100) * penalty_per_100rpm
        spin_factor = max(0.88, spin_factor)

    # Slight bonus for being very close to optimal (within 200 rpm)
    if spin_delta_abs < 200:
        spin_factor = min(1.02, spin_factor + 0.01)

    # Smash factor quality adjustment (if club speed available)
    smash_factor_adj = 1.0
    if club_speed_mph and club_speed_mph > 0:
        smash = ball_speed_mph / club_speed_mph

        target_smash = get_club_physics(club).optimal_smash
        smash_delta = target_smash - smash

        if smash_delta > 0:
            # Below optimal smash = off-center hit = less efficient energy transfer
            # Penalize ~3% per 0.05 smash factor below optimal
            smash_factor_adj = max(0.94, 1.0 - (smash_delta / 0.05) * 0.03)
        elif smash_delta < -0.05:
            # Unusually high smash factor (>1.53 for driver) - might be measurement error
            # Or could indicate gear effect adding speed - slight penalty for uncertainty
            smash_factor_adj = 0.98

    # Final calculation
    adjusted_carry = base_carry * spin_factor * smash_factor_adj

    return adjusted_carry


class RollingBufferMonitor:
    """
    Golf Launch Monitor using rolling buffer mode.

    Alternative to LaunchMonitor that captures raw I/Q data for post-processing.
    Provides higher temporal resolution (~937 Hz vs ~56 Hz) and optional spin
    detection.

    Production defaults to the low-latency hardware sound trigger. The speed
    trigger remains available as a radar-only fallback.

    Interface matches LaunchMonitor for compatibility with existing code.

    Example:
        monitor = RollingBufferMonitor()
        monitor.connect()
        monitor.start(shot_callback=on_shot)

        # Wait for shots...

        monitor.stop()
        monitor.disconnect()
    """

    def __init__(
        self,
        port: Optional[str] = None,
        trigger_type: str = "sound",
        sample_rate_ksps: int = 30,
        ops_baud: Optional[int] = None,
        **trigger_kwargs,
    ):
        """
        Initialize rolling buffer monitor.

        Args:
            port: Serial port for radar. Auto-detect if None. Pass the UART
                device (e.g. /dev/ttyAMA0) when the OPS243 is wired to the
                Pi GPIO header instead of USB.
            ops_baud: Target UART baud to negotiate to. None uses the
                driver default (230400). Ignored over USB, where the rate
                is nominal.
            trigger_type: Trigger strategy:
                - "sound" (default): Persistent hardware-triggered buffer
                - "speed": Fast speed trigger fallback per manufacturer
            **trigger_kwargs: Arguments for trigger strategy
        """
        radar_kwargs = {} if ops_baud is None else {"uart_baud": ops_baud}
        self.radar = OPS243Radar(port=port, **radar_kwargs)
        self.processor = RollingBufferProcessor(sample_rate=sample_rate_ksps * 1000)
        self.trigger_type = trigger_type
        self.sample_rate_ksps = sample_rate_ksps
        self.trigger = create_trigger(trigger_type, **trigger_kwargs)
        # Reserve each trigger's identity when its reply starts arriving.
        self.trigger.reply_context_source = self._reply_context
        # Refresh the logged settings evidence on every power command attempt.
        self.radar.commanded_listener = self._report_ops243_settings

        self._running = False
        self._capture_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._shot_callback: Optional[Callable[[Shot], None]] = None
        self._live_callback: Optional[Callable[[SpeedReading], None]] = None
        self._diagnostic_callback: Optional[Callable[[dict], None]] = None
        self._processing_callback: Optional[Callable[[str], None]] = None
        self._shots: List[Shot] = []
        self._shot_sequence_number = 0
        self._current_club: ClubType = ClubType.DRIVER

    def connect(self) -> bool:
        """
        Connect to radar and configure based on trigger type.

        Sound uses the persisted rolling-buffer configuration. The opt-in
        hardware trigger configures the OPS243 internal speed trigger. Speed
        handles its own mode transition when a qualifying speed is detected.

        Returns:
            True if successful
        """
        self.radar.connect()
        try:
            return self._configure_after_connect()
        finally:
            self._report_ops243_settings()

    def _configure_after_connect(self) -> bool:
        if self.trigger_type == "hardware":
            self.radar.configure_for_internal_speed_trigger(
                trigger_threshold_mph=self.trigger.trigger_threshold_mph,
                pre_trigger_segments=self.trigger.pre_trigger_segments,
                trigger_magnitude=self.trigger.trigger_magnitude,
                sample_rate_ksps=self.sample_rate_ksps,
            )
            logger.info(
                "[MONITOR] Internal hardware trigger configured (threshold %.1f, S#%d, SM%d)",
                self.trigger.trigger_threshold_mph,
                self.trigger.pre_trigger_segments,
                self.trigger.trigger_magnitude,
            )
        # Speed trigger handles its own configuration (starts in speed mode).
        elif self.trigger_type != "speed":
            pre_trigger_segments = getattr(self.trigger, "pre_trigger_segments", 12)
            self.radar.prepare_persisted_rolling_buffer(
                pre_trigger_segments=pre_trigger_segments,
                sample_rate_ksps=self.sample_rate_ksps,
            )
            logger.info(
                "[MONITOR] Rolling buffer mode configured with S#%d, S=%d",
                pre_trigger_segments,
                self.sample_rate_ksps,
            )
        else:
            logger.info("[MONITOR] Using speed trigger — configuration deferred to trigger")

        return True

    def disconnect(self):
        """Disconnect from radar.

        Intentionally does NOT send a "GS" (return-to-CW) to the radar.
        The OPS243-A firmware has a documented bug where the HOST_INT
        pin mode flips when the radar transitions between modes at
        runtime — see ops243.py:enter_rolling_buffer_mode and
        CLAUDE.md "Radar Setup". The whole project relies on the radar
        being in *persistent* rolling-buffer mode (saved to flash, see
        scripts/hardware-test/test_rolling_buffer_persist.py).

        If we send GS on shutdown:
          1. The Python process exits, but the radar is now in CW mode.
          2. start-kiosk.sh re-runs and configure_for_rolling_buffer()
             sends the runtime GS→GC sequence, which trips the HOST_INT
             firmware bug.
          3. The sound trigger silently never fires again until the
             OPS243-A is power-cycled (USB unplug + replug).

        Leaving the radar in rolling-buffer mode at process exit is
        therefore the correct steady-state behaviour. The OS will
        release the serial port via radar.disconnect(), and the next
        start-kiosk.sh starts cleanly because no mode transition is
        required.

        It does send "PI" (idle), a power state rather than a mode: the
        radar stops sampling and powers its RF down while OpenFlight is not
        running, and stays in rolling-buffer mode for the next start's
        PI → GC → PA sequence. Idling is best effort; the port is released
        either way.
        """
        self.stop()
        try:
            self.radar.idle()
        except Exception as error:  # noqa: BLE001 - shutdown must still release the port
            logger.warning("[MONITOR] Could not idle the radar: %s", error)
        self.radar.disconnect()

    def get_radar_info(self) -> dict:
        """Get radar module information."""
        return self.radar.get_info()

    def start(
        self,
        shot_callback: Optional[Callable[[Shot], None]] = None,
        live_callback: Optional[Callable[[SpeedReading], None]] = None,
        diagnostic_callback: Optional[Callable[[dict], None]] = None,
        processing_callback: Optional[Callable[[str], None]] = None,
    ):
        """
        Start monitoring for shots.

        Args:
            shot_callback: Called when a complete shot is detected
            live_callback: Called for live readings (limited in rolling buffer mode)
            diagnostic_callback: Called with trigger diagnostic data for UI display
            processing_callback: Called with "started" or "failed" around shot processing
        """
        self._shot_callback = shot_callback
        self._live_callback = live_callback
        self._diagnostic_callback = diagnostic_callback
        self._processing_callback = processing_callback
        self._stop_event.clear()
        self._running = True

        self._capture_thread = threading.Thread(
            target=self._capture_loop,
            daemon=True,
        )
        self._capture_thread.start()

        logger.info("[MONITOR] Rolling buffer monitor started (trigger: %s)", self.trigger_type)

    def stop(self):
        """Stop monitoring."""
        self._running = False
        self._stop_event.set()
        if self._capture_thread:
            capture_thread = self._capture_thread
            # Idle sound waits are cancelled immediately. If bytes are
            # already arriving, let the bounded radar dump and re-arm
            # finish before the serial port is closed.
            capture_thread.join(timeout=5.0)
            if capture_thread.is_alive():
                logger.warning("[MONITOR] Capture thread still active during shutdown")
            else:
                self._capture_thread = None
        # A post-shot clock sync + re-arm may still be talking to the radar;
        # let it finish before the caller closes the serial port.
        try:
            if not self.trigger.finish_housekeeping(timeout_s=5.0):
                logger.warning("[MONITOR] Post-shot radar re-arm still running at shutdown")
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("[MONITOR] Post-shot radar re-arm failed at shutdown", exc_info=True)
        logger.info("[MONITOR] Rolling buffer monitor stopped")

    def reinitialize_radar(self) -> None:
        """Manually restore persisted OPS rolling-buffer settings without a power cycle.

        Never write to the serial port while the capture thread may be reading
        or writing.  In particular, a timed-out join is NOT a safe handoff.
        """
        if self.trigger_type != "sound":
            raise RuntimeError("Manual reinitialisation supports sound-trigger mode only")
        if not self._running:
            raise RuntimeError("Capture monitor is not running")

        callbacks = (
            self._shot_callback,
            self._live_callback,
            self._diagnostic_callback,
            self._processing_callback,
        )
        self.stop()
        if self._capture_thread is not None and self._capture_thread.is_alive():
            raise RuntimeError("Capture thread did not stop; radar was not reconfigured")

        # The firmware's HOST_INT mode can break if switched via GS/GC.
        # Use only the same volatile preparation that sound-mode startup uses.
        pre_trigger_segments = getattr(self.trigger, "pre_trigger_segments", 16)
        logger.warning("[MONITOR] Manual OPS reinitialisation: preparing persisted rolling buffer")
        try:
            self.radar.prepare_persisted_rolling_buffer(
                pre_trigger_segments=pre_trigger_segments,
                sample_rate_ksps=self.sample_rate_ksps,
            )
        finally:
            # Whether or not the commands went out, the log must say so.
            self._report_ops243_settings()
        self.trigger.reset()
        self.start(
            shot_callback=callbacks[0],
            live_callback=callbacks[1],
            diagnostic_callback=callbacks[2],
            processing_callback=callbacks[3],
        )
        logger.warning(
            "[MONITOR] Manual OPS reinitialisation commands completed; trigger not yet verified"
        )

    def _notify_processing(self, state: str) -> None:
        """Report shot-processing lifecycle without letting UI errors break capture."""
        if not self._processing_callback:
            return
        try:
            self._processing_callback(state)
        except Exception:
            logger.warning("[MONITOR] Processing status callback failed", exc_info=True)

    def _record_trigger_event(self, diagnostic: dict, *, accepted: bool, reason: str, **updates):
        """Persist and publish one complete outcome for a physical trigger."""
        event = {
            **diagnostic,
            **updates,
            "trigger_type": self.trigger_type,
            "accepted": accepted,
            "reason": reason,
        }
        # Buffer-only evidence; the published event stays as it was.
        event.pop("ops243_evidence", None)
        event.setdefault("all_outbound_speeds", [])
        event.setdefault("all_inbound_speeds", [])

        try:
            session_logger = get_session_logger()
            if session_logger:
                session_logger.log_trigger_event(
                    trigger_type=self.trigger_type,
                    accepted=accepted,
                    reason=reason,
                    response_bytes=event.get("response_bytes", 0),
                    total_readings=event.get("total_readings", 0),
                    outbound_readings=event.get("outbound_readings", 0),
                    inbound_readings=event.get("inbound_readings", 0),
                    peak_outbound_mph=event.get("peak_outbound_mph", 0),
                    peak_inbound_mph=event.get("peak_inbound_mph", 0),
                    all_outbound_speeds=event["all_outbound_speeds"],
                    all_inbound_speeds=event["all_inbound_speeds"],
                    ball_speed_mph=event.get("ball_speed_mph"),
                    club_speed_mph=event.get("club_speed_mph"),
                    spin_rpm=event.get("spin_rpm"),
                    carry_yards=event.get("carry_yards"),
                    latency_ms=event.get("latency_ms"),
                    trigger_id=event.get("trigger_id"),
                )
        except Exception:
            logger.warning("[MONITOR] Trigger event logging failed", exc_info=True)

        # Tell the operator when captures are not reaching the disk.
        storage_error = getattr(get_session_logger(), "storage_error", None)
        if isinstance(storage_error, str):
            event["storage_error"] = storage_error

        try:
            if self._diagnostic_callback:
                self._diagnostic_callback(event)
        except Exception:
            logger.warning("[MONITOR] Trigger diagnostic callback failed", exc_info=True)

    @staticmethod
    def _timeline_diagnostic(timeline: SpeedTimeline) -> dict:
        """Summarize processed readings for the final trigger event."""
        outbound = [reading.speed_mph for reading in timeline.readings if reading.is_outbound]
        inbound = [reading.speed_mph for reading in timeline.readings if not reading.is_outbound]
        return {
            "total_readings": len(timeline.readings),
            "outbound_readings": len(outbound),
            "inbound_readings": len(inbound),
            "peak_outbound_mph": max(outbound, default=0),
            "peak_inbound_mph": max(inbound, default=0),
            "all_outbound_speeds": outbound,
            "all_inbound_speeds": inbound,
        }

    @staticmethod
    def _next_trigger_id() -> Optional[int]:
        """Allocate the session-scoped ID for one physical trigger (never raises)."""
        try:
            session_logger = get_session_logger()
            trigger_id = session_logger.next_trigger_id() if session_logger else None
            return trigger_id if isinstance(trigger_id, int) else None
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("[MONITOR] Trigger ID allocation failed", exc_info=True)
            return None

    def _reply_context(self) -> dict:
        """What the trigger attaches to a reply at its first byte.

        The settings evidence is taken here so each buffer carries what was
        commanded when it was captured, not when it was later written.
        """
        return {"trigger_id": self._next_trigger_id(), "ops243_evidence": self._ops243_evidence()}

    def _ops243_evidence(self) -> dict:
        """Snapshot of what was commanded, apart from any readback (never raises).

        A deep copy, so a later command cannot change evidence already taken
        for a buffer.
        """
        try:
            commanded = copy.deepcopy(getattr(self.radar, "commanded_transmit_power", None))
        except Exception:  # pylint: disable=broad-exception-caught
            commanded = None
        known = isinstance(commanded, dict)
        return {
            "ops243_commanded": {
                "available": known,
                "transmit_power": commanded if known else None,
                "sample_rate_hz": self.sample_rate_ksps * 1000,
                **({} if known else {"reason": "no_transmit_power_command_sent_by_this_process"}),
            },
            "ops243_readback": {
                "available": False,
                "transmit_power": None,
                "reason": "readback_not_implemented",
            },
        }

    def _report_ops243_settings(self):
        """Write the current settings evidence to the session log (never raises).

        The driver calls this after every transmit-power command attempt, so
        startup, the config handler and reinitialization all refresh it.
        """
        try:
            session_logger = get_session_logger()
            if not session_logger:
                return
            evidence = self._ops243_evidence()
            session_logger.set_ops243_settings(
                commanded=evidence["ops243_commanded"], readback=evidence["ops243_readback"]
            )
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("[MONITOR] OPS243 settings report failed", exc_info=True)

    def _emit_diagnostics(self, wall_clock_ms: float = 0):
        """Emit rejected triggers and retain accepted capture metadata."""
        diagnostics = self.trigger.drain_diagnostics()
        accepted_diagnostic = {}

        for diag in diagnostics:
            diag["trigger_type"] = self.trigger_type
            # The sound trigger reserves the ID at the reply's first byte.
            # Triggers that do not report a first byte get one here.
            if diag.get("trigger_id") is None:
                diag["trigger_id"] = self._next_trigger_id()
            if diag.get("ops243_evidence") is None:
                diag["ops243_evidence"] = self._ops243_evidence()
            # Use trigger's own edge-to-S! latency if measured,
            # otherwise fall back to wall-clock (includes idle wait + serial transfer)
            latency = diag.pop("trigger_latency_ms", None) or wall_clock_ms
            diag["latency_ms"] = latency

            capture = diag.pop("capture", None)
            if diag["accepted"]:
                accepted_diagnostic = diag
                continue

            if capture is not None:
                self._log_rejected_capture(diag, capture)
            self._record_trigger_event(
                diag,
                accepted=False,
                reason=diag.get("reason", ""),
            )

        return accepted_diagnostic

    def _log_rejected_capture(self, diagnostic: dict, capture: IQCapture):
        """Keep a rejected trigger's I/Q for offline analysis (never raises)."""
        try:
            session_logger = get_session_logger()
            if session_logger:
                session_logger.log_rejected_capture(
                    trigger_type=self.trigger_type,
                    reason=diagnostic.get("reason", ""),
                    sample_time=capture.sample_time,
                    trigger_time=capture.trigger_time,
                    i_samples=capture.i_samples,
                    q_samples=capture.q_samples,
                    peak_outbound_mph=diagnostic.get("peak_outbound_mph", 0.0),
                    response_bytes=diagnostic.get("response_bytes", 0),
                    trigger_id=diagnostic.get("trigger_id"),
                    sample_rate_hz=self.sample_rate_ksps * 1000,
                    ops243_evidence=diagnostic.get("ops243_evidence"),
                )
        except Exception:
            logger.warning("[MONITOR] Rejected capture logging failed", exc_info=True)

    def _log_failed_capture(
        self,
        reason: str,
        capture: IQCapture,
        ball_speed_mph: Optional[float] = None,
        trigger_id: Optional[int] = None,
        ops243_evidence: Optional[dict] = None,
    ):
        """Keep the I/Q of a triggered capture that produced no shot (never raises).

        Without this, the captures most likely to be saturated or malformed
        leave only a ``trigger_event`` behind and cannot be audited offline.
        """
        try:
            session_logger = get_session_logger()
            if session_logger:
                session_logger.log_failed_capture(
                    trigger_type=self.trigger_type,
                    reason=reason,
                    sample_time=capture.sample_time,
                    trigger_time=capture.trigger_time,
                    i_samples=capture.i_samples,
                    q_samples=capture.q_samples,
                    sample_rate_hz=self.sample_rate_ksps * 1000,
                    ball_speed_mph=ball_speed_mph,
                    trigger_id=trigger_id,
                    ops243_evidence=ops243_evidence,
                    first_byte_timestamp=capture.first_byte_timestamp,
                    trigger_timestamp=capture.trigger_timestamp,
                    trigger_timestamp_source=capture.trigger_timestamp_source,
                    clock_sync_offset_s=capture.clock_sync_offset_s,
                )
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("[MONITOR] Failed capture logging failed", exc_info=True)

    def _capture_loop(self):
        """Main capture loop - wait for trigger, process, emit shot."""
        while self._running:
            capture = None
            trigger_diagnostic = {}
            trigger_event_recorded = False
            # Each capture's I/Q is written to the session log exactly once:
            # as a shot, or as a failed capture.
            capture_logged = False
            # (accepted, reason, event fields) once this capture's outcome is
            # fixed. A later error reports that outcome, never a new one.
            outcome = None
            trigger_latency_ms = 0.0
            try:
                trigger_start = time.time()

                # Wait for trigger and capture
                # Use a long timeout so sound/hardware triggers can wait
                # for the next swing without noisy timeout-restart cycles.
                trigger_kwargs = {
                    "radar": self.radar,
                    "processor": self.processor,
                    "timeout": 30.0,
                }
                capture_started = False

                def on_capture_started() -> None:
                    nonlocal capture_started
                    capture_started = True
                    self._notify_processing("capturing")

                if self.trigger_type == "sound":
                    trigger_kwargs["cancel_event"] = self._stop_event
                    trigger_kwargs["capture_started_callback"] = on_capture_started
                capture = self.trigger.wait_for_trigger(**trigger_kwargs)

                if not self._running:
                    # A reply seen while stopping is still one trigger.
                    stopped = self._emit_diagnostics()
                    if capture is not None:
                        self._record_trigger_event(
                            stopped, accepted=False, reason="monitor_stopped"
                        )
                    break

                trigger_latency_ms = (time.time() - trigger_start) * 1000

                # Always drain trigger diagnostics (captures in-loop rejections)
                trigger_diagnostic = self._emit_diagnostics(trigger_latency_ms)

                if capture is None:
                    if capture_started:
                        self._notify_processing("failed")
                    continue

                if trigger_diagnostic.get("trigger_id") is None:
                    # A capture the trigger layer reported no diagnostic for
                    # is still one physical trigger.
                    trigger_diagnostic = {
                        **trigger_diagnostic,
                        "trigger_id": self._next_trigger_id(),
                        "ops243_evidence": self._ops243_evidence(),
                    }

                # Process capture (FFT + speed/spin extraction)
                self._notify_processing("calculating")
                process_start = time.time()
                processed = self.processor.process_capture(
                    capture,
                    expected_spin_for_ball_speed=lambda ball_speed_mph: (
                        get_optimal_spin_for_ball_speed(
                            ball_speed_mph,
                            self._current_club,
                        )
                    ),
                    club_type=self._current_club,
                )
                process_ms = (time.time() - process_start) * 1000
                logger.info("[MONITOR] process_capture: %.1fms", process_ms)

                if processed is None:
                    self._notify_processing("failed")
                    logger.warning("[MONITOR] Failed to process capture")
                    capture_logged = True
                    outcome = (
                        False,
                        "processing_failed",
                        {"timestamp": capture.trigger_time, "latency_ms": trigger_latency_ms},
                    )
                    self._log_failed_capture(
                        "processing_failed",
                        capture,
                        trigger_id=trigger_diagnostic.get("trigger_id"),
                        ops243_evidence=trigger_diagnostic.get("ops243_evidence"),
                    )
                    self._record_trigger_event(
                        trigger_diagnostic,
                        accepted=False,
                        reason="processing_failed",
                        timestamp=capture.trigger_time,
                        latency_ms=trigger_latency_ms,
                    )
                    trigger_event_recorded = True
                    continue

                # For speed trigger, use the trigger speed as club speed if not found in capture
                if (
                    self.trigger_type == "speed"
                    and processed.club_speed_mph is None
                    and hasattr(self.trigger, "last_trigger_speed")
                ):
                    trigger_speed = self.trigger.last_trigger_speed
                    if trigger_speed > 0:
                        processed.club_speed_mph = trigger_speed
                        logger.info(
                            "[MONITOR] Using trigger speed as club speed: %.1f mph", trigger_speed
                        )

                logger.debug(
                    "[MONITOR] Processed: ball=%.1f mph, club=%s",
                    processed.ball_speed_mph,
                    processed.club_speed_mph,
                )

                # Create shot
                shot = self._create_shot(processed)

                if shot:
                    self._shot_sequence_number += 1
                    shot.shot_number = self._shot_sequence_number
                    shot.trigger_id = trigger_diagnostic.get("trigger_id")
                    self._shots.append(shot)
                    logger.info(
                        "[MONITOR] Shot detected: ball=%.1f mph, club=%s, spin=%s",
                        shot.ball_speed_mph,
                        "%.1f" % shot.club_speed_mph if shot.club_speed_mph else "N/A",
                        "%.0f" % shot.spin_rpm if shot.spin_rpm else "N/A",
                    )
                    if shot.spin_rejection_reason:
                        logger.info(
                            "[MONITOR] Spin unavailable: %s (snr=%s, candidate=%s rpm)",
                            shot.spin_rejection_reason,
                            "%.2f" % shot.spin_snr if shot.spin_snr is not None else "N/A",
                            "%.0f" % (shot.spin_peak_freq_hz * 60)
                            if shot.spin_peak_freq_hz is not None
                            else "N/A",
                        )

                    # Build both records in full before writing either, so an
                    # error while assembling one cannot leave the log holding
                    # a shot buffer whose trigger event says something else.
                    capture_record = dict(  # pylint: disable=use-dict-literal
                        shot_number=shot.shot_number,
                        sample_time=capture.sample_time,
                        trigger_time=capture.trigger_time,
                        i_samples=capture.i_samples,
                        q_samples=capture.q_samples,
                        ball_speed_mph=shot.ball_speed_mph,
                        club_speed_mph=shot.club_speed_mph,
                        ball_timestamp_ms=processed.ball_timestamp_ms,
                        ball_timestamp_source=processed.ball_timestamp_source,
                        trigger_id=trigger_diagnostic.get("trigger_id"),
                        sample_rate_hz=self.sample_rate_ksps * 1000,
                        ops243_evidence=trigger_diagnostic.get("ops243_evidence"),
                        club_timestamp_ms=processed.club_timestamp_ms,
                        impact_timestamp_ms=processed.impact_timestamp_ms,
                        impact_source=processed.impact_source,
                        impact_reason=(processed.impact.reason if processed.impact else None),
                        impact_speed_delta_mph=(
                            processed.impact.speed_delta_mph if processed.impact else None
                        ),
                        impact_transition_gap_ms=(
                            processed.impact.transition_gap_ms if processed.impact else None
                        ),
                        impact_last_club_speed_mph=(
                            processed.impact.last_club_speed_mph if processed.impact else None
                        ),
                        impact_last_club_timestamp_ms=(
                            processed.impact.last_club_timestamp_ms if processed.impact else None
                        ),
                        impact_last_club_center_ms=(
                            processed.impact.last_club_center_ms if processed.impact else None
                        ),
                        impact_first_ball_speed_mph=(
                            processed.impact.first_ball_speed_mph if processed.impact else None
                        ),
                        impact_first_ball_timestamp_ms=(
                            processed.impact.first_ball_timestamp_ms if processed.impact else None
                        ),
                        impact_first_ball_center_ms=(
                            processed.impact.first_ball_center_ms if processed.impact else None
                        ),
                        impact_min_transition_delta_mph=(
                            processed.impact.min_transition_delta_mph if processed.impact else None
                        ),
                        trigger_latency_ms=trigger_latency_ms,
                        first_byte_timestamp=capture.first_byte_timestamp,
                        trigger_timestamp=capture.trigger_timestamp,
                        trigger_timestamp_source=capture.trigger_timestamp_source,
                        clock_sync_offset_s=capture.clock_sync_offset_s,
                        post_trigger_duration_ms=capture.post_trigger_duration_ms,
                        smash_factor=processed.smash_factor,
                        spin_rpm=processed.spin.spin_rpm if processed.spin else None,
                        spin_confidence=processed.spin.confidence if processed.spin else None,
                        spin_method=processed.spin.method if processed.spin else None,
                        spin_quality=processed.spin.quality if processed.spin else None,
                        spin_multipath_fade_hz=(
                            processed.spin.multipath_fade_hz if processed.spin else None
                        ),
                        spin_snr=processed.spin.snr if processed.spin else None,
                        spin_modulation_depth=(
                            processed.spin.modulation_depth if processed.spin else None
                        ),
                        spin_peak_freq_hz=(processed.spin.peak_freq_hz if processed.spin else None),
                        spin_seam_cycles=(processed.spin.seam_cycles if processed.spin else None),
                        spin_at_lower_rail=(
                            processed.spin.at_lower_rail if processed.spin else None
                        ),
                        spin_at_upper_rail=(
                            processed.spin.at_upper_rail if processed.spin else None
                        ),
                        spin_candidates=(
                            [candidate.to_dict() for candidate in processed.spin.candidates]
                            if processed.spin
                            else None
                        ),
                        spin_phase_method=(processed.spin.phase_method if processed.spin else None),
                        spin_phase_rpm=(processed.spin.phase_rpm if processed.spin else None),
                        spin_phase_snr=(processed.spin.phase_snr if processed.spin else None),
                        spin_phase_agreement_pct=(
                            processed.spin.phase_agreement_pct if processed.spin else None
                        ),
                        spin_phase_confirmed=(
                            processed.spin.phase_confirmed if processed.spin else False
                        ),
                        spin_rejection_reason=shot.spin_rejection_reason,
                    )
                    accepted_event = dict(  # pylint: disable=use-dict-literal
                        # Correlation key used when the slower IWR6843 result
                        # enriches this same UI history row.
                        timestamp=shot.timestamp.isoformat(),
                        latency_ms=trigger_latency_ms,
                        **self._timeline_diagnostic(processed.timeline),
                        ball_speed_mph=shot.ball_speed_mph,
                        club_speed_mph=shot.club_speed_mph,
                        spin_rpm=shot.spin_rpm,
                        spin_snr=shot.spin_snr,
                        spin_candidate_rpm=(
                            round(shot.spin_peak_freq_hz * 60)
                            if shot.spin_peak_freq_hz is not None
                            else None
                        ),
                        spin_rejection_reason=shot.spin_rejection_reason,
                        spin_candidates=shot.spin_candidates,
                        spin_phase_method=shot.spin_phase_method,
                        spin_phase_rpm=shot.spin_phase_rpm,
                        spin_phase_snr=shot.spin_phase_snr,
                        spin_phase_agreement_pct=shot.spin_phase_agreement_pct,
                        spin_phase_confirmed=shot.spin_phase_confirmed,
                        carry_yards=shot.estimated_carry_yards,
                    )

                    # Log raw I/Q data and trigger events to session logger
                    capture_logged = True
                    outcome = (True, "accepted", accepted_event)
                    try:
                        session_logger = get_session_logger()
                        if session_logger:
                            session_logger.log_rolling_buffer_capture(**capture_record)
                    except Exception:  # pylint: disable=broad-exception-caught
                        # A storage error must not turn a real shot into a
                        # processing error or stop it reaching the player.
                        logger.error("[MONITOR] Shot capture logging failed", exc_info=True)

                    self._record_trigger_event(
                        trigger_diagnostic, accepted=True, reason="accepted", **accepted_event
                    )
                    trigger_event_recorded = True

                    if self._shot_callback:
                        callback_start = time.time()
                        self._shot_callback(shot)
                        callback_ms = (time.time() - callback_start) * 1000
                        total_ms = (time.time() - trigger_start) * 1000
                        logger.info(
                            "[SHOT] #%d: ball=%.1f mph, club=%s, carry=%s yds | "
                            "trigger=%.0fms, process=%.0fms, callback=%.0fms, total=%.0fms",
                            shot.shot_number,
                            shot.ball_speed_mph,
                            "%.1f" % shot.club_speed_mph if shot.club_speed_mph else "N/A",
                            "%.0f" % shot.estimated_carry_yards
                            if shot.estimated_carry_yards
                            else "N/A",
                            trigger_latency_ms,
                            process_ms,
                            callback_ms,
                            total_ms,
                        )
                else:
                    self._notify_processing("failed")
                    logger.info(
                        "[MONITOR] Shot validation failed: ball=%.1f mph (min 15 mph)",
                        processed.ball_speed_mph if processed else 0,
                    )
                    rejected_speed = processed.ball_speed_mph
                    try:
                        # Optional detail. Its absence must not change the outcome.
                        timeline_detail = self._timeline_diagnostic(processed.timeline)
                    except Exception:  # pylint: disable=broad-exception-caught
                        logger.warning("[MONITOR] Timeline summary unavailable", exc_info=True)
                        timeline_detail = {}
                    validation_event = {
                        "timestamp": datetime.now().isoformat(),
                        "latency_ms": trigger_latency_ms,
                        **timeline_detail,
                        "ball_speed_mph": rejected_speed,
                    }
                    capture_logged = True
                    outcome = (False, "shot_validation_failed", validation_event)
                    self._log_failed_capture(
                        "shot_validation_failed",
                        capture,
                        ball_speed_mph=rejected_speed,
                        trigger_id=trigger_diagnostic.get("trigger_id"),
                        ops243_evidence=trigger_diagnostic.get("ops243_evidence"),
                    )
                    self._record_trigger_event(
                        trigger_diagnostic,
                        accepted=False,
                        reason="shot_validation_failed",
                        **validation_event,
                    )
                    trigger_event_recorded = True

                # Reset trigger for next capture
                self.trigger.reset()

            except Exception as e:
                self._notify_processing("failed")
                logger.error("[MONITOR] Capture loop error: %s", e, exc_info=True)
                if capture is None:
                    # The trigger raised. Any reply it had started is already
                    # in its queue; write that event before recovering.
                    try:
                        self._emit_diagnostics(trigger_latency_ms)
                    except Exception:  # pylint: disable=broad-exception-caught
                        logger.warning("[MONITOR] Trigger diagnostics lost", exc_info=True)
                if capture is not None and not capture_logged:
                    self._log_failed_capture(
                        "processing_error",
                        capture,
                        trigger_id=trigger_diagnostic.get("trigger_id"),
                        ops243_evidence=trigger_diagnostic.get("ops243_evidence"),
                    )
                if capture is not None and not trigger_event_recorded:
                    # If this capture's outcome was already fixed and its
                    # buffer written, the event must carry that same outcome.
                    accepted, reason, fields = outcome or (
                        False,
                        "processing_error",
                        {"timestamp": capture.trigger_time, "latency_ms": trigger_latency_ms},
                    )
                    self._record_trigger_event(
                        trigger_diagnostic, accepted=accepted, reason=reason, **fields
                    )
                try:
                    log_session_error(
                        "Rolling buffer capture loop error",
                        component="rolling_buffer_monitor",
                        context={"trigger_type": self.trigger_type},
                        exc=e,
                    )
                except Exception:  # pylint: disable=broad-exception-caught
                    # A dead disk must not also stop the capture loop.
                    logger.error("[MONITOR] Session error logging failed", exc_info=True)
                time.sleep(1.0)

    def _create_shot(self, processed: ProcessedCapture) -> Optional[Shot]:
        """
        Create Shot object from processed capture.

        Args:
            processed: Fully processed capture data

        Returns:
            Shot object or None if invalid
        """
        # Validate ball speed
        if processed.ball_speed_mph < 15:
            logger.debug("[MONITOR] Ball speed too low: %.1f mph", processed.ball_speed_mph)
            return None

        spin = processed.spin
        spin_rejection_reason = spin.rejection_reason if spin else None
        is_ungated_multitaper = bool(spin is not None and spin.method == "multitaper_ungated")
        club_spin_rejection_reason = (
            None if is_ungated_multitaper else self._club_spin_rejection_reason(processed)
        )
        if club_spin_rejection_reason:
            spin_rejection_reason = club_spin_rejection_reason
            logger.warning(
                "[MONITOR] Spin rejected by club plausibility: %s "
                "(club=%s, ball=%.1f mph, candidate=%s rpm)",
                club_spin_rejection_reason,
                self._current_club.value,
                processed.ball_speed_mph,
                "%.0f" % spin.spin_rpm if spin else "N/A",
            )

        has_reportable_spin = bool(
            spin is not None
            and spin.spin_rpm > 0
            and (
                is_ungated_multitaper
                or (
                    club_spin_rejection_reason is None
                    and not spin.at_lower_rail
                    and not spin.at_upper_rail
                )
            )
        )
        if (
            spin is not None
            and spin.spin_rpm > 0
            and club_spin_rejection_reason is None
            and not is_ungated_multitaper
            and not has_reportable_spin
        ):
            if spin.at_lower_rail:
                spin_rejection_reason = (
                    f"Lower-rail spin candidate {spin.spin_rpm:.0f} RPM kept as diagnostic only"
                )
            elif spin.at_upper_rail:
                spin_rejection_reason = (
                    f"Upper-rail spin candidate {spin.spin_rpm:.0f} RPM kept as diagnostic only"
                )

        spin_rpm = spin.spin_rpm if has_reportable_spin else None
        spin_confidence = spin.confidence if has_reportable_spin else None
        spin_result_quality = spin.quality if has_reportable_spin else None
        capture = processed.capture
        impact_timestamp = None
        impact_timestamp_kld7: Optional[float] = None
        if capture is not None:
            trigger_epoch = (
                capture.trigger_timestamp
                if capture.trigger_timestamp is not None
                else capture.first_byte_timestamp
            )
            impact_timestamp = trigger_epoch

            impact_timestamp_kld7 = self._impact_epoch_from_processed(processed)
            if impact_timestamp_kld7 is None:
                impact_timestamp_kld7 = trigger_epoch

        # Create shot with extended fields
        shot = Shot(
            ball_speed_mph=processed.ball_speed_mph,
            timestamp=datetime.now(),
            impact_timestamp=impact_timestamp,
            impact_timestamp_kld7=impact_timestamp_kld7,
            club_speed_mph=processed.club_speed_mph,
            peak_magnitude=None,  # Not directly available in rolling buffer mode
            readings=[],  # Raw readings not stored (use ProcessedCapture instead)
            club=self._current_club,
            spin_rpm=spin_rpm,
            spin_confidence=spin_confidence,
            spin_method=spin.method if spin else None,
            spin_result_quality=spin_result_quality,
            spin_multipath_fade_hz=spin.multipath_fade_hz if spin else None,
            spin_snr=spin.snr if spin else None,
            spin_modulation_depth=spin.modulation_depth if spin else None,
            spin_peak_freq_hz=spin.peak_freq_hz if spin else None,
            spin_seam_cycles=spin.seam_cycles if spin else None,
            spin_at_lower_rail=spin.at_lower_rail if spin else None,
            spin_at_upper_rail=spin.at_upper_rail if spin else None,
            spin_candidates=(
                [candidate.to_dict() for candidate in spin.candidates] if spin else None
            ),
            spin_phase_method=spin.phase_method if spin else None,
            spin_phase_rpm=spin.phase_rpm if spin else None,
            spin_phase_snr=spin.phase_snr if spin else None,
            spin_phase_agreement_pct=spin.phase_agreement_pct if spin else None,
            spin_phase_confirmed=spin.phase_confirmed if spin else False,
            spin_rejection_reason=spin_rejection_reason,
            mode="rolling-buffer",
        )

        return shot

    @staticmethod
    def _impact_epoch_from_processed(processed: ProcessedCapture) -> Optional[float]:
        """Convert the capture-relative impact estimate into host epoch time."""
        capture = processed.capture
        if capture is None or capture.trigger_timestamp is None:
            return None

        if processed.impact_timestamp_ms is None:
            return capture.trigger_timestamp

        impact_delta_ms = processed.impact_timestamp_ms - capture.trigger_offset_ms
        return capture.trigger_timestamp + impact_delta_ms / 1000.0

    def _club_spin_rejection_reason(
        self,
        processed: ProcessedCapture,
    ) -> Optional[str]:
        """Reject lower-rail spin candidates that are implausible for the
        selected club.

        The OPS envelope FFT can lock onto the low edge of the search band
        around 3300-3500 RPM. That can be real for a driver, but in real
        Trackman comparison sessions the same rail value showed up as false
        spin for 7-irons and wedges. Keep the raw DSP diagnostics, but do
        not expose those rail picks as measured spin for high-spin clubs.
        """
        spin = processed.spin
        if not spin or spin.spin_rpm <= 0 or not spin.at_lower_rail:
            return None

        high_spin_clubs = {
            ClubType.IRON_6,
            ClubType.IRON_7,
            ClubType.IRON_8,
            ClubType.IRON_9,
            ClubType.PW,
            ClubType.GW,
            ClubType.SW,
            ClubType.LW,
        }
        if self._current_club not in high_spin_clubs:
            return None

        optimal_spin = get_optimal_spin_for_ball_speed(
            processed.ball_speed_mph,
            self._current_club,
        )
        floor_rpm = optimal_spin * 0.60
        if spin.spin_rpm >= floor_rpm:
            return None

        return (
            f"Lower-rail spin candidate {spin.spin_rpm:.0f} RPM is below "
            f"the {self._current_club.value} plausibility floor "
            f"({floor_rpm:.0f} RPM)"
        )

    def wait_for_shot(self, timeout: float = 60) -> Optional[Shot]:
        """
        Wait for a shot to be detected.

        Args:
            timeout: Maximum seconds to wait

        Returns:
            Shot object or None if timeout
        """
        shot_detected: List[Shot] = []

        def on_shot(shot: Shot):
            shot_detected.append(shot)

        original_callback = self._shot_callback
        self._shot_callback = on_shot

        start = time.time()
        while not shot_detected and (time.time() - start) < timeout:
            time.sleep(0.1)

        self._shot_callback = original_callback

        return shot_detected[0] if shot_detected else None

    def get_session_stats(self) -> dict:
        """Get statistics for the current session."""
        return summarize_shots(self._shots, mode="rolling-buffer")

    def get_shots(self) -> List[Shot]:
        """Get all detected shots."""
        return self._shots.copy()

    def clear_session(self):
        """Clear all recorded shots."""
        self._shots = []

    def set_club(self, club: ClubType):
        """Set the current club for future shots."""
        self._current_club = club

    def __enter__(self):
        """Context manager entry."""
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.disconnect()
        return False
