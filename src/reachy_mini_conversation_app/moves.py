"""Movement system driving sequential primary moves.

Design overview
- Primary moves (emotions, dances, goto, breathing) are mutually exclusive and run
  sequentially.
- There is a single control point to the robot: `ReachyMini.set_target`.
- The control loop runs near 100 Hz and is phase-aligned via a monotonic clock.
- Idle behaviour starts an infinite `BreathingMove` after a short inactivity delay
  unless listening is active.

Threading model
- A dedicated worker thread owns all real-time state and issues `set_target`
  commands.
- Other threads communicate via a command queue (enqueue moves, mark activity,
  toggle listening).

Units and frames
- Antennas and `body_yaw` are in radians.

Safety
- A wake or listening springs the antennas to an alert pose and holds it until he answers,
  then blends them back. While he works out an answer the head tilts to one side, looking slightly up.
- Interpolations and blends are used to avoid jumps at all times.
- `set_target` errors are rate-limited in logs.
"""

from __future__ import annotations
import math
import time
import logging
import threading
from queue import Empty, Queue
from typing import Any, Dict, Tuple, Callable, cast
from collections import deque
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from reachy_mini import ReachyMini
from reachy_mini.utils import create_head_pose
from reachy_mini.motion.move import Move
from reachy_mini.reachy_mini import SLEEP_HEAD_POSE, INIT_ANTENNAS_JOINT_POSITIONS, SLEEP_ANTENNAS_JOINT_POSITIONS
from reachy_mini.utils.interpolation import compose_world_offset, linear_pose_interpolation
from reachy_mini_conversation_app.privacy import PRIVACY
from reachy_mini_conversation_app.dance_emotion_moves import GotoQueueMove, DanceQueueMove, EmotionQueueMove


logger = logging.getLogger(__name__)

# Configuration constants
CONTROL_LOOP_FREQUENCY_HZ = 60.0  # Hz - Target frequency for the movement control loop
# Speech from a direction this close to where the head already looks does not trigger a turn.
SPEAKER_TURN_MIN_RAD = np.deg2rad(25.0)
# While a photo is framed, speaker turns wait (2026-10-29: a turn mid-conversation left him facing away for the
# photo). A photo whose end never comes (its activation replaced) stops holding them after this.
PHOTO_FRAMING_MAX_S = 30.0
# Turning to aim a photo at a group (``aim_head``) eases over this long, then holds until the photo ends.
PHOTO_AIM_S = 0.8
SPEAKER_TURN_MIN_DURATION_S = 0.5
SPEAKER_TURN_MAX_DURATION_S = 1.4
# Wake cue: on a wake the antennas spring out to an alert V (the pose of the "attentive" emotion) and hold
# it while he listens, so you can see he heard his name. They drop back once he starts answering.
ATTENTIVE_ANTENNAS = (-float(np.deg2rad(35.0)), float(np.deg2rad(35.0)))
# Without an answer, stop holding this long after the wake or the user's last words.
ATTENTIVE_HOLD_S = 8.0
# Damped spring toward the alert pose: ~20% overshoot, settled in about 0.4 s.
PERK_DECAY_S = 0.1
PERK_FREQUENCY_HZ = 3.0
# Caps the perk's swing, e.g. out of the folded sleep pose; recorded emotions peak near 8 rad/s.
PERK_MAX_SPEED_RAD_S = 6.0
# Thinking: once the user stops talking, the head tilts to one side and looks slightly up, the antennas still in the
# alert pose, until he answers, so the wait reads as pondering. It waits a moment first, so a quick answer shows
# nothing. (Until 2026-12-09 the right antenna twirled ±22° instead; Eduardo found it odd.)
THINKING_DELAY_S = 0.6
THINKING_TILT_EASE_S = 0.6
THINKING_TILT_RELEASE_S = 0.4
THINKING_TILT_ROLL_DEG = 8.0
THINKING_TILT_PITCH_DEG = -4.0  # negative looks up
# A WhatsApp call ringing, awake or asleep: two quick flutters of the antennas toward each other, then a rest,
# like a phone's ring-ring. Toward each other, as the sleep pose has them folded near their limits.
RING_FLUTTER_RAD = float(np.deg2rad(20.0))
RING_FLUTTER_HZ = 3.0
RING_FLUTTER_S = 1.0
RING_GAP_S = 0.3
RING_CYCLE_S = 4.0
# Ringing stops after this if nobody stops it (a call rings 75 s at most).
RING_MAX_S = 90.0


def ring_offset(t: float) -> float:
    """Return how far (radians) the antennas swing toward each other ``t`` seconds into a ring."""
    t %= RING_CYCLE_S
    for start in (0.0, RING_FLUTTER_S + RING_GAP_S):
        u = t - start
        if 0.0 <= u < RING_FLUTTER_S:
            return float(RING_FLUTTER_RAD * (1.0 - np.cos(2.0 * np.pi * RING_FLUTTER_HZ * u)) / 2.0)
    return 0.0


def thinking_tilt(t: float) -> float:
    """Return how far into the thinking tilt the head is (0 to 1) ``t`` seconds after the user stopped."""
    u = min(1.0, max(0.0, (t - THINKING_DELAY_S) / THINKING_TILT_EASE_S))
    return float(u * u * (3.0 - 2.0 * u))


def thinking_tilt_offset(amount: float) -> NDArray[np.float64]:
    """Return the head offset, in the head's own frame, for a thinking tilt ``amount`` (0 to 1) of the way in."""
    return np.asarray(
        create_head_pose(0, 0, 0, THINKING_TILT_ROLL_DEG * amount, THINKING_TILT_PITCH_DEG * amount, 0, degrees=True),
        dtype=np.float64,
    )


# Type definitions
FullBodyPose = Tuple[NDArray[np.float32], Tuple[float, float], float]  # (head_pose_4x4, antennas, body_yaw)


class BreathingMove(Move):  # type: ignore
    """Breathing move with interpolation to neutral and then continuous breathing patterns."""

    def __init__(
        self,
        interpolation_start_pose: NDArray[np.float32],
        interpolation_start_antennas: Tuple[float, float],
        interpolation_duration: float = 1.0,
        base_yaw: float = 0.0,
    ):
        """Initialize breathing move.

        Args:
            interpolation_start_pose: 4x4 matrix of current head pose to interpolate from
            interpolation_start_antennas: Current antenna positions to interpolate from
            interpolation_duration: Duration of interpolation to neutral (seconds)
            base_yaw: World yaw (radians) the head and body breathe around, e.g. toward the last speaker

        """
        self.interpolation_start_pose = interpolation_start_pose
        self.interpolation_start_antennas = np.array(interpolation_start_antennas)
        self.interpolation_duration = interpolation_duration
        self.base_yaw = float(base_yaw)

        # Neutral positions for breathing base
        self.neutral_head_pose = create_head_pose(0, 0, 0, 0, 0, self.base_yaw, degrees=False)
        self.neutral_antennas = np.array([-0.1745, 0.1745])  # ~10° offset to reduce shaking

        # Breathing parameters
        self.breathing_z_amplitude = 0.005  # 5mm gentle breathing
        self.breathing_frequency = 0.1  # Hz (6 breaths per minute)
        self.antenna_sway_amplitude = np.deg2rad(15)  # 15 degrees
        self.antenna_frequency = 0.5  # Hz (faster antenna sway)

    @property
    def duration(self) -> float:
        """Duration property required by official Move interface."""
        return float("inf")  # Continuous breathing (never ends naturally)

    def evaluate(self, t: float) -> tuple[NDArray[np.float64] | None, NDArray[np.float64] | None, float | None]:
        """Evaluate breathing move at time t."""
        if t < self.interpolation_duration:
            # Phase 1: Interpolate to neutral base position
            interpolation_t = t / self.interpolation_duration

            # Interpolate head pose
            head_pose = linear_pose_interpolation(
                self.interpolation_start_pose,
                self.neutral_head_pose,
                interpolation_t,
            )

            # Interpolate antennas
            antennas_interp = (
                1 - interpolation_t
            ) * self.interpolation_start_antennas + interpolation_t * self.neutral_antennas
            antennas = antennas_interp.astype(np.float64)

        else:
            # Phase 2: Breathing patterns from neutral base
            breathing_time = t - self.interpolation_duration

            # Gentle z-axis breathing
            z_offset = self.breathing_z_amplitude * np.sin(2 * np.pi * self.breathing_frequency * breathing_time)
            head_pose = create_head_pose(
                x=0, y=0, z=z_offset, roll=0, pitch=0, yaw=self.base_yaw, degrees=False, mm=False
            )

            # Antenna sway (opposite directions)
            antenna_sway = self.antenna_sway_amplitude * np.sin(2 * np.pi * self.antenna_frequency * breathing_time)
            antennas = np.array([antenna_sway, -antenna_sway], dtype=np.float64)

        # Return in official Move interface format: (head_pose, antennas_array, body_yaw)
        return (head_pose, antennas, self.base_yaw)


class ActivationAcknowledgementMove(Move):  # type: ignore
    """Short relative head lift that returns to the captured full-body pose."""

    duration = 0.35

    def __init__(self, start_pose: FullBodyPose) -> None:
        """Capture the worker's last commanded pose as the gesture baseline."""
        self._start_pose = clone_full_body_pose(start_pose)

    def evaluate(self, t: float) -> tuple[NDArray[np.float64], NDArray[np.float64], float]:
        """Return a relative chin-up lift and the exact captured pose at both endpoints."""
        if t <= 0.0 or t >= self.duration:
            start_head, start_antennas, body_yaw = clone_full_body_pose(self._start_pose)
            return (
                np.asarray(start_head, dtype=np.float64),
                np.asarray(start_antennas, dtype=np.float64),
                body_yaw,
            )

        progress = max(0.0, min(1.0, t / self.duration))
        pitch = -8.0 * np.sin(np.pi * progress)  # negative pitch looks up
        offset = create_head_pose(0, 0, 0, 0, pitch, 0, degrees=True)
        head_pose = compose_world_offset(self._start_pose[0], offset, reorthonormalize=True)
        antennas_array = np.asarray(self._start_pose[1], dtype=np.float64)
        return head_pose, antennas_array, self._start_pose[2]


def head_pose_z_bob(move: BreathingMove, t: float) -> float:
    """Return the breathing move's vertical offset (meters) at time ``t`` after its interpolation phase."""
    breathing_time = t - move.interpolation_duration
    return float(move.breathing_z_amplitude * np.sin(2 * np.pi * move.breathing_frequency * breathing_time))


def head_world_yaw(head_pose: NDArray[np.float64]) -> float:
    """Return the yaw (radians, positive = left) the head faces in the world frame."""
    return float(np.arctan2(head_pose[1, 0], head_pose[0, 0]))


def yaw_offset(yaw: float) -> NDArray[np.float64]:
    """Return a world-frame rotation about the vertical axis."""
    return np.asarray(create_head_pose(0, 0, 0, 0, 0, yaw, degrees=False), dtype=np.float64)


class GazeTurnMove(Move):  # type: ignore
    """Turn head and body together to face a world yaw, starting from the pose the robot holds when it begins."""

    def __init__(self, target_yaw: float) -> None:
        """Prepare a turn toward ``target_yaw``; the worker calls ``begin`` when the move starts."""
        self.target_yaw = float(target_yaw)
        self._start_pose: FullBodyPose | None = None
        self._duration = SPEAKER_TURN_MAX_DURATION_S
        self._target_head = yaw_offset(self.target_yaw)

    @property
    def duration(self) -> float:
        """Longer turns take longer, within fixed bounds."""
        return self._duration

    def begin(self, start_pose: FullBodyPose) -> None:
        """Capture the pose the turn starts from and size the turn's duration."""
        self._start_pose = clone_full_body_pose(start_pose)
        delta = abs(self.target_yaw - head_world_yaw(np.asarray(start_pose[0], dtype=np.float64)))
        self._duration = float(
            np.clip(
                SPEAKER_TURN_MIN_DURATION_S + delta / np.pi * SPEAKER_TURN_MAX_DURATION_S,
                SPEAKER_TURN_MIN_DURATION_S,
                SPEAKER_TURN_MAX_DURATION_S,
            )
        )

    def evaluate(self, t: float) -> tuple[NDArray[np.float64], NDArray[np.float64] | None, float]:
        """Ease from the start pose to the neutral pose rotated toward the target yaw."""
        if self._start_pose is None:
            return self._target_head.copy(), None, self.target_yaw
        start_head, start_antennas, start_body_yaw = self._start_pose
        progress = float(np.clip(t / self._duration, 0.0, 1.0))
        eased = progress * progress * (3.0 - 2.0 * progress)
        head = linear_pose_interpolation(np.asarray(start_head, dtype=np.float64), self._target_head, eased)
        body_yaw = start_body_yaw + (self.target_yaw - start_body_yaw) * eased
        return head, np.asarray(start_antennas, dtype=np.float64), body_yaw


class PhotoAimMove(Move):  # type: ignore
    """Turn head and body to aim the camera (a head pose in the world), then hold it until cleared."""

    def __init__(self, target_head: NDArray[np.float64]) -> None:
        """Prepare an aim at ``target_head``; the worker calls ``begin`` when the move starts."""
        self._target_head = np.asarray(target_head, dtype=np.float64).copy()
        self.target_yaw = head_world_yaw(self._target_head)
        self._start_pose: FullBodyPose | None = None

    @property
    def duration(self) -> float:
        """The aim holds until the photo ends and clears it."""
        return float("inf")

    def begin(self, start_pose: FullBodyPose) -> None:
        """Capture the pose the aim starts from."""
        self._start_pose = clone_full_body_pose(start_pose)

    def evaluate(self, t: float) -> tuple[NDArray[np.float64], NDArray[np.float64] | None, float]:
        """Ease from the start pose to the target, the body turning with the head, then hold."""
        if self._start_pose is None:
            return self._target_head.copy(), None, self.target_yaw
        start_head, start_antennas, start_body_yaw = self._start_pose
        progress = float(np.clip(t / PHOTO_AIM_S, 0.0, 1.0))
        eased = progress * progress * (3.0 - 2.0 * progress)
        head = linear_pose_interpolation(np.asarray(start_head, dtype=np.float64), self._target_head, eased)
        body_yaw = start_body_yaw + (self.target_yaw - start_body_yaw) * eased
        return head, np.asarray(start_antennas, dtype=np.float64), body_yaw


# Antenna touch: an antenna held this far from where it was commanded counts as a touch, and is released
# once back within RELEASE (Pollen's daemon watcher uses the same 0.25 / 0.10 rad). The antennas sway and perk
# on their own, so the measured position is compared with every target of the last LAG_S, never just the
# latest, and must stay out for HOLD_S.
ANTENNA_TOUCH_PRESS_RAD = 0.25
ANTENNA_TOUCH_RELEASE_RAD = 0.10
ANTENNA_TOUCH_HOLD_S = 0.2
ANTENNA_TOUCH_LAG_S = 0.15
ANTENNA_TOUCH_COOLDOWN_S = 2.0
ANTENNA_TOUCH_CHECK_PERIOD_S = 0.05

# Head-touch test: the Lite has no motion sensor in the head, so a touch can only show as the head being away
# from where the motors put it. While a test runs, every control tick keeps the commanded and the measured head
# (top three rows of each 4x4 pose, metres), the seven head joints and the antennas, for offline analysis.
HEAD_RECORDING_COLUMNS: Tuple[str, ...] = (
    "t",
    *(f"cmd_{row}{col}" for row in range(3) for col in range(4)),
    *(f"meas_{row}{col}" for row in range(3) for col in range(4)),
    *(f"joint_{index}" for index in range(7)),
    "cmd_antenna_left",
    "cmd_antenna_right",
    "antenna_left",
    "antenna_right",
)
# A test whose end never comes stops recording after this.
HEAD_RECORDING_MAX_S = 180.0
# Holding the head still (no breathing, no speaker turns) ends after this if nobody releases it.
HEAD_HOLD_MAX_S = 180.0
# A touch while the head is held still: the measured head moves this far within HEAD_TOUCH_WINDOW_S. A pushed
# head stays where it was pushed, so distance from the command would read "touched" after the first touch.
# Head tests on 2026-10-29: untouched it moved at most 0.38 mm / 0.19 deg in 0.2 s; taps, presses and pats
# reached 3-4.6 mm and 2-3.9 deg.
HEAD_TOUCH_MOVE_M = 0.001
HEAD_TOUCH_TILT_RAD = math.radians(0.7)
HEAD_TOUCH_WINDOW_S = 0.2
# The command must stay put this long first: the head trails a stopped breath by about 0.5 s.
HEAD_TOUCH_SETTLE_S = 1.5
HEAD_TOUCH_COOLDOWN_S = 1.0
# While the head is held, the largest move that was not a touch is logged this often, to tune the thresholds
# against light pats that were missed (2026-11-14: taps during writing practice went unnoticed).
HEAD_TOUCH_REPORT_S = 30.0


class AntennaTouchDetector:
    """Notice a person bending an antenna: the measured antennas stay away from every recent target."""

    def __init__(self) -> None:
        """Start released, with no target history."""
        self._targets: deque[tuple[float, Tuple[float, float]]] = deque()
        self._out_since: float | None = None
        self._pressed = False
        self._last_touch = -math.inf
        self.peak_deviation = 0.0  # largest deviation seen while released, for tuning from the logs
        self.touch_deviation = 0.0  # the deviation that made the last touch, for the log

    def update(self, now: float, target: Tuple[float, float], measured: Tuple[float, float]) -> bool:
        """Record this tick's target and measurement; return True once per touch."""
        self._targets.append((now, (float(target[0]), float(target[1]))))
        while self._targets and now - self._targets[0][0] > ANTENNA_TOUCH_LAG_S:
            self._targets.popleft()
        deviation = min(max(abs(measured[0] - left), abs(measured[1] - right)) for _, (left, right) in self._targets)
        if self._pressed:
            if deviation <= ANTENNA_TOUCH_RELEASE_RAD:
                self._pressed = False
            return False
        if deviation < ANTENNA_TOUCH_PRESS_RAD:
            self._out_since = None
            self.peak_deviation = max(self.peak_deviation, deviation)
            return False
        if self._out_since is None:
            self._out_since = now
        if now - self._out_since < ANTENNA_TOUCH_HOLD_S:
            return False
        self._pressed = True
        self._out_since = None
        self.touch_deviation = deviation
        if now - self._last_touch < ANTENNA_TOUCH_COOLDOWN_S:
            return False
        self._last_touch = now
        return True


class HeadTouchDetector:
    """Notice a hand on the head while it is held still: the measured head suddenly moves."""

    def __init__(self) -> None:
        """Start with no history."""
        self._measured: deque[tuple[float, NDArray[np.float64]]] = deque()
        self._command: NDArray[np.float64] | None = None
        self._steady_since = math.inf
        self._last_touch = -math.inf
        self.touch_move_m = 0.0  # how far the head moved in the last touch, for the log
        self.touch_tilt_rad = 0.0
        self.peak_move_m = 0.0  # the largest move that was not a touch since the last report, for tuning
        self.peak_tilt_rad = 0.0

    def reset(self) -> None:
        """Forget the history: the head is no longer held still."""
        self._measured.clear()
        self._command = None
        self._steady_since = math.inf

    def update(self, now: float, commanded: NDArray[np.float64], measured: NDArray[np.float64]) -> bool:
        """Record this tick's commanded and measured head; return True once per touch."""
        if self._command is None or not np.allclose(commanded, self._command, atol=1e-6):
            self.reset()
            self._command = np.array(commanded, dtype=np.float64)
            self._steady_since = now
        self._measured.append((now, np.array(measured, dtype=np.float64)))
        while now - self._measured[0][0] > HEAD_TOUCH_WINDOW_S:
            self._measured.popleft()
        if now - self._steady_since < HEAD_TOUCH_SETTLE_S:
            return False
        before = self._measured[0][1]
        move = float(np.linalg.norm(measured[:3, 3] - before[:3, 3]))
        relative = before[:3, :3].T @ measured[:3, :3]
        # From the rotation's skew part: the trace loses small angles in the measured matrix's rounding.
        axis = np.array(
            [relative[2, 1] - relative[1, 2], relative[0, 2] - relative[2, 0], relative[1, 0] - relative[0, 1]]
        )
        tilt = float(np.arcsin(np.clip(np.linalg.norm(axis) / 2.0, 0.0, 1.0)))
        if move < HEAD_TOUCH_MOVE_M and tilt < HEAD_TOUCH_TILT_RAD:
            self.peak_move_m = max(self.peak_move_m, move)
            self.peak_tilt_rad = max(self.peak_tilt_rad, tilt)
            return False
        self._measured.clear()  # one push is one touch, not one per tick until it settles
        self._measured.append((now, np.array(measured, dtype=np.float64)))
        if now - self._last_touch < HEAD_TOUCH_COOLDOWN_S:
            return False
        self._last_touch = now
        self.touch_move_m, self.touch_tilt_rad = move, tilt
        return True


SLEEP_TRANSITION_S = 2.0
WAKE_TRANSITION_S = 1.5
SLEEP_ANTENNAS = (float(SLEEP_ANTENNAS_JOINT_POSITIONS[0]), float(SLEEP_ANTENNAS_JOINT_POSITIONS[1]))
# A peek (the admin app's camera view) lifts the sleeping head to look around, within these limits.
PEEK_TRANSITION_S = 1.5
PEEK_MAX_YAW_DEG = 60.0
PEEK_MAX_PITCH_DEG = 30.0


class PoseTransitionMove(Move):  # type: ignore
    """Ease from the pose the robot holds when it begins to a fixed pose, optionally holding it until cleared."""

    def __init__(
        self,
        target_head: NDArray[np.float64],
        target_antennas: Tuple[float, float],
        *,
        transition_s: float,
        hold: bool = False,
    ) -> None:
        """Prepare a transition; the worker calls ``begin`` when the move starts."""
        self._target_head = np.asarray(target_head, dtype=np.float64).copy()
        self._target_antennas = np.asarray(target_antennas, dtype=np.float64)
        self._transition_s = transition_s
        self._hold = hold
        self._start_pose: FullBodyPose | None = None

    @property
    def duration(self) -> float:
        """A held pose lasts until the queue is cleared."""
        return float("inf") if self._hold else self._transition_s

    def begin(self, start_pose: FullBodyPose) -> None:
        """Capture the pose the transition starts from."""
        self._start_pose = clone_full_body_pose(start_pose)

    def evaluate(self, t: float) -> tuple[NDArray[np.float64], NDArray[np.float64], float]:
        """Ease head, antennas and body (to facing forward) toward the target, then hold it."""
        if self._start_pose is None:
            return self._target_head.copy(), self._target_antennas.copy(), 0.0
        start_head, start_antennas, start_body_yaw = self._start_pose
        progress = float(np.clip(t / self._transition_s, 0.0, 1.0))
        eased = progress * progress * (3.0 - 2.0 * progress)
        head = linear_pose_interpolation(np.asarray(start_head, dtype=np.float64), self._target_head, eased)
        antennas = np.asarray(start_antennas, dtype=np.float64) * (1.0 - eased) + self._target_antennas * eased
        return head, antennas, start_body_yaw * (1.0 - eased)


# "Be Reachy" in the admin app: the head follows where the phone points, many times a second.
# Awake he may turn his body too (as far as he turns to a speaker); asleep only the head lifts, as in a peek.
REMOTE_LOOK_MAX_YAW_DEG = 150.0
REMOTE_LOOK_MAX_PITCH_DEG = 35.0
# The head reaches about two thirds of the way to a new target in this long; the body follows more slowly.
REMOTE_LOOK_HEAD_TAU_S = 0.12
REMOTE_LOOK_BODY_TAU_S = 0.5
# The head turns at most this far from the body.
REMOTE_LOOK_HEAD_FROM_BODY_DEG = 50.0
# With no word from the phone for this long, he stops following it (awake: faces forward; asleep: lowers).
REMOTE_LOOK_IDLE_S = 3.0


class RemoteLookMove(Move):  # type: ignore
    """Follow a target (world yaw and pitch) that the phone moves many times a second, until cleared."""

    def __init__(self, yaw_deg: float, pitch_deg: float, *, turn_body: bool) -> None:
        """Start toward ``yaw_deg``/``pitch_deg``; ``turn_body`` lets the body follow the head."""
        self._turn_body = turn_body
        self._target = (math.radians(yaw_deg), math.radians(pitch_deg))
        self._yaw = self._pitch = self._body_yaw = 0.0
        self._antennas = np.asarray(SLEEP_ANTENNAS, dtype=np.float64)
        self._last_t: float | None = None

    @property
    def duration(self) -> float:
        """It follows until cleared."""
        return float("inf")

    def aim(self, yaw_deg: float, pitch_deg: float) -> None:
        """Move the target (worker thread only)."""
        self._target = (math.radians(yaw_deg), math.radians(pitch_deg))

    def begin(self, start_pose: FullBodyPose) -> None:
        """Start from the pose the robot holds now."""
        start_head, antennas, body_yaw = clone_full_body_pose(start_pose)
        head = np.asarray(start_head, dtype=np.float64)
        self._yaw = head_world_yaw(head)
        self._pitch = float(np.arcsin(np.clip(-head[2, 0], -1.0, 1.0)))
        self._body_yaw = body_yaw if self._turn_body else 0.0
        self._antennas = np.asarray(antennas, dtype=np.float64)
        self._last_t = None

    def evaluate(self, t: float) -> tuple[NDArray[np.float64], NDArray[np.float64], float]:
        """Ease the head (and the body, more slowly) toward the target since the last tick."""
        dt = 0.0 if self._last_t is None else max(0.0, t - self._last_t)
        self._last_t = t
        target_yaw, target_pitch = self._target
        head_step = 1.0 - math.exp(-dt / REMOTE_LOOK_HEAD_TAU_S)
        self._yaw += (target_yaw - self._yaw) * head_step
        self._pitch += (target_pitch - self._pitch) * head_step
        if self._turn_body:
            self._body_yaw += (self._yaw - self._body_yaw) * (1.0 - math.exp(-dt / REMOTE_LOOK_BODY_TAU_S))
            reach = math.radians(REMOTE_LOOK_HEAD_FROM_BODY_DEG)
            self._body_yaw = float(np.clip(self._body_yaw, self._yaw - reach, self._yaw + reach))
        head = np.asarray(create_head_pose(0, 0, 0, 0, self._pitch, self._yaw, degrees=False), dtype=np.float64)
        return head, self._antennas.copy(), self._body_yaw


def sleep_move() -> PoseTransitionMove:
    """Lower into the SDK's sleep pose and stay there until woken."""
    return PoseTransitionMove(SLEEP_HEAD_POSE, SLEEP_ANTENNAS, transition_s=SLEEP_TRANSITION_S, hold=True)


def wake_move() -> PoseTransitionMove:
    """Rise from the sleep pose back to the neutral pose."""
    neutral_antennas = (float(INIT_ANTENNAS_JOINT_POSITIONS[0]), float(INIT_ANTENNAS_JOINT_POSITIONS[1]))
    return PoseTransitionMove(np.eye(4), neutral_antennas, transition_s=WAKE_TRANSITION_S)


def clone_full_body_pose(pose: FullBodyPose) -> FullBodyPose:
    """Create a deep copy of a full body pose tuple."""
    head, antennas, body_yaw = pose
    return (head.copy(), (float(antennas[0]), float(antennas[1])), float(body_yaw))


@dataclass
class MovementState:
    """State tracking for the movement system."""

    # Primary move state
    current_move: Move | None = None
    move_start_time: float | None = None
    last_activity_time: float = 0.0

    # Status flags
    last_primary_pose: FullBodyPose | None = None

    def update_activity(self) -> None:
        """Update the last activity time."""
        self.last_activity_time = time.monotonic()


@dataclass
class LoopFrequencyStats:
    """Track rolling loop frequency statistics."""

    mean: float = 0.0
    m2: float = 0.0
    min_freq: float = float("inf")
    count: int = 0
    last_freq: float = 0.0
    potential_freq: float = 0.0

    def reset(self) -> None:
        """Reset accumulators while keeping the last potential frequency."""
        self.mean = 0.0
        self.m2 = 0.0
        self.min_freq = float("inf")
        self.count = 0


class MovementManager:
    """Coordinate sequential moves and robot output at 100 Hz.

    Responsibilities:
    - Own a real-time loop that samples the current primary move (if any) and calls
      `set_target` exactly once per tick.
    - Start an idle `BreathingMove` after `idle_inactivity_delay` when not
      listening and no moves are queued.
    - Expose thread-safe APIs so other threads can enqueue moves or mark activity
      without touching internal state.

    Timing:
    - All elapsed-time calculations rely on `time.monotonic()` through `self._now`
      to avoid wall-clock jumps.
    - The loop attempts 100 Hz

    Concurrency:
    - External threads communicate via `_command_queue` messages.
    """

    def __init__(
        self,
        current_robot: ReachyMini,
        speaker_direction: Callable[[], float | None] | None = None,
        on_antenna_touch: Callable[[], None] | None = None,
    ):
        """Initialize movement manager.

        ``speaker_direction`` returns the world yaw recent speech came from, or None; when given,
        the robot turns toward whoever starts talking. ``on_antenna_touch`` is called from the worker
        thread when someone bends an antenna.
        """
        self.current_robot = current_robot
        self._on_antenna_touch = on_antenna_touch
        self._antenna_touch = AntennaTouchDetector()
        self._next_antenna_check = 0.0
        self._next_antenna_peak_log = 0.0
        # Head-touch test rows (see HEAD_RECORDING_COLUMNS) while one runs; guarded by _status_lock.
        self._head_recording: list[Tuple[float, ...]] | None = None
        self._head_recording_until = -math.inf
        self._head_tracking = False
        self._speaker_direction = speaker_direction
        # World yaw the robot faces when idle: toward the last speaker, 0 when facing forward.
        self._gaze_yaw = 0.0
        # Tracking enabled for a conversation (not by the user), so it ends with the conversation.
        self._tracking_auto = False
        # Tracking enabled to frame a photo, so it ends with the photo.
        self._framing_faces = False
        # Speaker turns wait until then: a photo is being framed.
        self._framing_until = -math.inf
        # Tracking paused while the head is aimed at a group for a photo, to resume once the photo ends.
        self._aim_paused_tracking = False
        # Breathing and speaker turns wait until then: the head is held still to read touches on it.
        self._holding_still_until = -math.inf
        self._head_touch = HeadTouchDetector()
        self._head_touches = 0  # touches on the held-still head so far; guarded by _status_lock
        self._head_touch_reported_at = -math.inf
        # Ringing for a call since then (``ring_antennas``), until RING_MAX_S has passed.
        self._ringing_since: float | None = None
        # Tracking paused while a speaker turn runs, to resume once the turn ends.
        self._turn_paused_tracking = False
        # Asleep in standby: the sleep pose holds until a wake (activation or a new conversation).
        self._sleeping = False
        self._sleep_hold: PoseTransitionMove | RemoteLookMove | None = None
        # Peeking while asleep: the head looks up until then, then lowers into the sleep pose again.
        self._peek_until: float | None = None
        # Following the phone ("Be Reachy") while awake until then; tracking paused meanwhile, to resume after.
        self._remote_look_until: float | None = None
        self._look_paused_tracking = False

        # Single timing source for durations
        self._now = time.monotonic

        # Movement state
        self.state = MovementState()
        self.state.last_activity_time = self._now()
        neutral_pose = create_head_pose(0, 0, 0, 0, 0, 0, degrees=True)
        self.state.last_primary_pose = (neutral_pose, (0.0, 0.0), 0.0)

        # Move queue (primary moves)
        self.move_queue: deque[Move] = deque()
        # The speech gesture last queued (gestures.py), so cancel_gesture removes only that one.
        self._gesture: Move | None = None

        # Configuration
        self.idle_inactivity_delay = 0.3  # seconds
        self.target_frequency = CONTROL_LOOP_FREQUENCY_HZ
        self.target_period = 1.0 / self.target_frequency

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._is_listening = False
        # Speaking pauses tracking; the captured look-at pose anchors queued moves.
        self._is_speaking = False
        self._track_anchor: NDArray[np.float64] | None = None
        self._track_anchor_body_yaw = 0.0
        self._last_commanded_pose: FullBodyPose = clone_full_body_pose(self.state.last_primary_pose)
        # Until the first command, the antennas were last put where they are. Restarted asleep they are folded
        # (about 3 rad from upright); the sleep pose eased from upright instead, which read as a 3 rad bend and
        # woke him 0.2 s after four restarts (2026-10-28 18:10, 2026-10-29 08:44, 15:55 and 18:28).
        measured_antennas = self._measured_antennas()
        if measured_antennas is not None:
            self._last_commanded_pose = (self._last_commanded_pose[0], measured_antennas, self._last_commanded_pose[2])
        self._listening_antennas: Tuple[float, float] = self._last_commanded_pose[1]
        self._antenna_unfreeze_blend = 1.0
        self._antenna_blend_duration = 0.4  # seconds to blend back after listening
        self._last_listening_blend_time = self._now()
        # Wake cue: the alert antennas hold while listening or until this deadline; None when released.
        self._attentive_until: float | None = None
        self._perk_started_at: float | None = None  # when the antennas began springing to the alert pose
        self._perk_from: Tuple[float, float] = self._last_commanded_pose[1]
        # The user stopped talking then and no answer has started: the head tilts (``thinking_tilt``).
        self._thinking_since: float | None = None
        self._tilt_amount = 0.0  # how far the thinking tilt is in (0 to 1); eases out once he answers
        self._tilt_updated_at = self._now()
        # Tracking paused so the tilt shows (tracking owns the head), to resume once the tilt has eased out.
        self._think_paused_tracking = False
        self._breathing_active = False  # true when breathing move is running or queued
        self._listening_debounce_s = 0.15
        self._last_listening_toggle_time = self._now()
        self._last_set_target_err = 0.0
        self._set_target_err_interval = 1.0  # seconds between error logs
        self._set_target_err_suppressed = 0

        # Cross-thread signalling
        self._command_queue: "Queue[Tuple[str, Any]]" = Queue()

        self._shared_state_lock = threading.Lock()
        self._shared_last_activity_time = self.state.last_activity_time
        self._shared_is_listening = self._is_listening
        self._status_lock = threading.Lock()
        self._freq_stats = LoopFrequencyStats()
        self._freq_snapshot = LoopFrequencyStats()

    def queue_move(self, move: Move) -> None:
        """Queue a primary move to run after the currently executing one.

        Thread-safe: the move is enqueued via the worker command queue so the
        control loop remains the sole mutator of movement state.
        """
        self._command_queue.put(("queue_move", move))

    def play_gesture(self, move: Move) -> None:
        """Play a speech gesture now, unless anything but breathing is playing or queued; thread-safe.

        Gestures never wait behind other moves: a dance, an emotion Gemini asked for, a speaker turn or a photo
        aim wins, and so does holding still, following the phone or listening.
        """
        self._command_queue.put(("play_gesture", move))

    def cancel_gesture(self) -> None:
        """Drop the speech gesture if it has not started yet, leaving every other move alone; thread-safe.

        One already playing finishes: it is at most 3 s and slows to a stop, where cutting it would leave the head
        frozen mid-motion.
        """
        self._command_queue.put(("cancel_gesture", None))

    def acknowledge_activation(self) -> None:
        """Queue a relative activation acknowledgment on the movement worker (waking up first if asleep)."""
        self._command_queue.put(("acknowledge_activation", None))

    def go_to_sleep(self) -> None:
        """Lower into the sleep pose and hold it until woken; thread-safe.

        While asleep, other moves and speaker turns are ignored; an activation acknowledgement, a new
        conversation, or ``wake_up`` raises the head first.
        """
        self._command_queue.put(("go_to_sleep", None))

    def wake_up(self) -> None:
        """Rise from the sleep pose if asleep; thread-safe."""
        self._command_queue.put(("wake_up", None))

    def peek(self, yaw_deg: float, pitch_deg: float, hold_s: float) -> None:
        """While asleep, look toward yaw/pitch (degrees; +yaw left, -pitch up) for ``hold_s``, then lower; thread-safe."""
        if not all(math.isfinite(value) for value in (yaw_deg, pitch_deg, hold_s)):
            logger.warning("Ignored peek with a non-finite value")
            return
        yaw = float(np.clip(yaw_deg, -PEEK_MAX_YAW_DEG, PEEK_MAX_YAW_DEG))
        pitch = float(np.clip(pitch_deg, -PEEK_MAX_PITCH_DEG, PEEK_MAX_PITCH_DEG))
        self._command_queue.put(("peek", (yaw, pitch, float(hold_s))))

    def look_remotely(self, yaw_deg: float, pitch_deg: float) -> None:
        """Turn toward where the phone points (degrees; +yaw left, -pitch up), following each call; thread-safe.

        Awake the body turns with the head; asleep only the head lifts, and lowers again once the calls stop
        (``REMOTE_LOOK_IDLE_S``) or ``stop_looking_remotely``.
        """
        if not all(math.isfinite(value) for value in (yaw_deg, pitch_deg)):
            logger.warning("Ignored a remote look with a non-finite value")
            return
        self._command_queue.put(("remote_look", (yaw_deg, pitch_deg)))

    def stop_looking_remotely(self) -> None:
        """Stop following the phone: awake he faces forward again, asleep he lowers his head; thread-safe."""
        self._command_queue.put(("remote_look", None))

    @property
    def sleeping(self) -> bool:
        """Return whether Reachy is asleep, peeking included; thread-safe."""
        return self._sleeping

    def clear_move_queue(self) -> None:
        """Stop the active move and discard any queued primary moves.

        Thread-safe: executed by the worker thread via the command queue.
        """
        self._command_queue.put(("clear_queue", None))

    def set_moving_state(self, duration: float) -> None:
        """Mark the robot as actively moving for the provided duration.

        Legacy hook used by goto helpers to keep inactivity and breathing logic
        aware of manual motions. Thread-safe via the command queue.
        """
        self._command_queue.put(("set_moving_state", duration))

    def is_idle(self) -> bool:
        """Return True when the robot has been inactive longer than the idle delay."""
        with self._shared_state_lock:
            last_activity = self._shared_last_activity_time
            listening = self._shared_is_listening

        if listening:
            return False

        return self._now() - last_activity >= self.idle_inactivity_delay

    def set_listening(self, listening: bool) -> None:
        """Enable or disable listening mode without touching shared state directly.

        While listening:
        - The antennas hold the alert pose, then keep holding it while he works out an answer.
        - Blending is reset so that once released the antennas return smoothly.
        - Idle breathing is suppressed.

        Thread-safe: the change is posted to the worker command queue.
        """
        with self._shared_state_lock:
            if self._shared_is_listening == listening:
                return
        self._command_queue.put(("set_listening", listening))

    def start_head_recording(self) -> None:
        """Keep the commanded and measured head on every tick until ``stop_head_recording``; thread-safe.

        Antenna touches are logged but do not wake Reachy meanwhile, so a pat near them cannot end the test.
        """
        with self._status_lock:
            self._head_recording = []
            self._head_recording_until = self._now() + HEAD_RECORDING_MAX_S

    def stop_head_recording(self) -> list[Tuple[float, ...]]:
        """Stop the head-touch recording and return its rows (see ``HEAD_RECORDING_COLUMNS``); thread-safe."""
        with self._status_lock:
            rows, self._head_recording = self._head_recording, None
        return rows or []

    def start_thinking(self) -> None:
        """Hold the alert pose and start the thinking tilt now: the user's request is in; thread-safe.

        A wake request is heard locally, so the tilt starts as soon as the speaker stops rather than when the
        conversation's own voice detection hears the request again, moments before the answer.
        """
        self._command_queue.put(("start_thinking", None))

    def stop_thinking(self) -> None:
        """Stop the thinking tilt (it eases out), leaving the alert pose to its own hold; thread-safe."""
        self._command_queue.put(("stop_thinking", None))

    def drop_attention(self) -> None:
        """Let the alert antennas relax now, e.g. when a turn ended without an answer; thread-safe."""
        self._command_queue.put(("drop_attention", None))

    def set_head_tracking(self, enabled: bool) -> None:
        """Start or stop following the user's face; thread-safe via the command queue."""
        self._command_queue.put(("set_head_tracking", enabled))

    def frame_faces(self, active: bool) -> None:
        """Follow the face in view and hold speaker turns while a photo is taken; thread-safe."""
        self._command_queue.put(("frame_faces", active))

    def aim_head(self, head_pose: NDArray[np.float64]) -> None:
        """Turn to ``head_pose`` and hold it, tracking paused, until the photo being framed ends; thread-safe.

        Ignored when no photo is being framed (``frame_faces``).
        """
        self._command_queue.put(("aim_head", np.asarray(head_pose, dtype=np.float64).copy()))

    def hold_still(self, active: bool) -> None:
        """Stop breathing and speaker turns so the head stays where it is, or let them resume; thread-safe.

        A touch then shows as the head leaving a fixed pose rather than one that drifts 5 mm up and down.
        """
        self._command_queue.put(("hold_still", active))

    def ring_antennas(self, active: bool) -> None:
        """Flutter the antennas as a call rings (``ring_offset``), or stop; thread-safe.

        Antenna touches are not reported meanwhile: the flutter outruns the touch detector's lag.
        """
        self._command_queue.put(("ring_antennas", active))

    def head_touches(self) -> int:
        """Return how many touches the held-still head has had since start (it only grows); thread-safe."""
        with self._status_lock:
            return self._head_touches

    def turn_toward_speaker(self) -> None:
        """Turn to face where recent speech came from, if it is clearly elsewhere; thread-safe."""
        self._command_queue.put(("turn_toward_speaker", None))

    def set_conversation_active(self, active: bool) -> None:
        """Follow faces during a conversation, then stop and face forward again; thread-safe.

        Tracking the user turned on or off themselves (``set_head_tracking``) is left alone at the end.
        """
        self._command_queue.put(("set_conversation_active", active))

    def set_speaking(self, speaking: bool) -> None:
        """Pause head tracking while the assistant speaks, resume it afterwards.

        On speaking, the current look-at pose is captured as an anchor so queued
        moves stay on the user; when speaking stops the head is handed back to
        daemon tracking. Thread-safe: posted to the worker command queue.
        """
        self._command_queue.put(("set_speaking", speaking))

    def _poll_signals(self, current_time: float) -> None:
        """Apply queued commands."""
        while True:
            try:
                command, payload = self._command_queue.get_nowait()
            except Empty:
                break
            self._handle_command(command, payload, current_time)

    def _handle_command(self, command: str, payload: Any, current_time: float) -> None:
        """Handle a single cross-thread command."""
        if self._sleeping and self._handle_sleeping_command(command, payload):
            return
        if command == "queue_move":
            if isinstance(payload, Move):
                self.move_queue.append(payload)
                self.state.update_activity()
                duration = getattr(payload, "duration", None)
                if duration is not None:
                    try:
                        duration_str = f"{float(duration):.2f}"
                    except (TypeError, ValueError):
                        duration_str = str(duration)
                else:
                    duration_str = "?"
                logger.debug(
                    "Queued move with duration %ss, queue size: %s",
                    duration_str,
                    len(self.move_queue),
                )
            else:
                logger.warning("Ignored queue_move command with invalid payload: %s", payload)
        elif command == "play_gesture":
            now = self._now()
            busy = any(
                move is not None and not isinstance(move, BreathingMove)
                for move in (self.state.current_move, *self.move_queue)
            )
            reason = (
                "another move"
                if busy
                else "listening"
                if self._is_listening
                else "holding still"
                if now < self._holding_still_until
                else "taking a photo"
                if now < self._framing_until or self._aim_paused_tracking
                else "following the phone"
                if self._remote_look_until is not None
                else None
            )
            if reason is not None or not isinstance(payload, Move):
                logger.info("Gesture skipped: %s", reason or "not a move")
                return
            self._gesture = payload
            self.move_queue.append(payload)
            self.state.update_activity()
        elif command == "cancel_gesture":
            if self._gesture is not None and self._gesture in self.move_queue:
                self.move_queue.remove(self._gesture)
            self._gesture = None
        elif command == "acknowledge_activation":
            with self._status_lock:
                start_pose = clone_full_body_pose(self._last_commanded_pose)
            self.move_queue.append(ActivationAcknowledgementMove(start_pose))
            self._attentive_until = self._now() + ATTENTIVE_HOLD_S
            self.state.update_activity()
            logger.debug("Queued activation acknowledgment move")
        elif command == "clear_queue":
            self.move_queue.clear()
            self._end_move(self.state.current_move)
            self.state.current_move = None
            self.state.move_start_time = None
            self._breathing_active = False
            logger.info("Cleared move queue and stopped current move")
        elif command == "set_moving_state":
            try:
                duration = float(payload)
            except (TypeError, ValueError):
                logger.warning("Invalid moving state duration: %s", payload)
                return
            self.state.update_activity()
        elif command == "mark_activity":
            self.state.update_activity()
        elif command == "set_listening":
            desired_state = bool(payload)
            now = self._now()
            if now - self._last_listening_toggle_time < self._listening_debounce_s:
                return
            self._last_listening_toggle_time = now

            if self._is_listening == desired_state:
                return

            self._is_listening = desired_state
            self._last_listening_blend_time = now
            if desired_state:
                self._thinking_since = None
                self._request_speaker_turn()
            else:
                # Keep the alert pose while he works out an answer; speaking releases it.
                self._attentive_until = now + ATTENTIVE_HOLD_S
                self._thinking_since = now
            self._antenna_unfreeze_blend = 0.0
            self.state.update_activity()
        elif command == "start_thinking":
            if not self._is_listening:
                now = self._now()
                self._attentive_until = now + ATTENTIVE_HOLD_S
                if self._thinking_since is None:
                    self._thinking_since = now
                self.state.update_activity()
        elif command == "stop_thinking":
            self._thinking_since = None
        elif command == "drop_attention":
            self._attentive_until = None
            self._thinking_since = None
        elif command == "set_head_tracking":
            self._tracking_auto = False
            self._framing_faces = False
            self._set_head_tracking(bool(payload))
        elif command == "turn_toward_speaker":
            self._request_speaker_turn()
        elif command == "frame_faces":
            self._framing_until = self._now() + PHOTO_FRAMING_MAX_S if payload else -math.inf
            if not payload:
                self._release_photo_aim()
            if payload and not self._head_tracking:
                self._set_head_tracking(True)
                self._framing_faces = True
            elif not payload and self._framing_faces:
                self._framing_faces = False
                self._set_head_tracking(False)
        elif command == "aim_head":
            self._aim_photo(payload)
        elif command == "ring_antennas":
            self._ringing_since = self._now() if payload else None
        elif command == "hold_still":
            self._holding_still_until = self._now() + HEAD_HOLD_MAX_S if payload else -math.inf
            if payload and isinstance(self.state.current_move, BreathingMove):
                # The last breathing pose stays commanded, so stopping here does not move the head.
                self._end_move(self.state.current_move)
                self.state.current_move = None
                self.state.move_start_time = None
                self._breathing_active = False
            self.state.update_activity()
        elif command == "set_conversation_active":
            if payload:
                if not self._head_tracking:
                    self._set_head_tracking(True)
                    self._tracking_auto = True
                elif self._framing_faces:  # a conversation started during a photo: it ends the tracking now
                    self._framing_faces = False
                    self._tracking_auto = True
            else:
                self._attentive_until = None
                if self._tracking_auto:
                    self._tracking_auto = False
                    self._set_head_tracking(False)
                if self._gaze_yaw != 0.0:
                    self._queue_gaze_turn(0.0)
        elif command == "go_to_sleep":
            self._fall_asleep()
        elif command == "wake_up":
            pass  # already awake
        elif command == "peek":
            logger.debug("Awake; ignoring peek")
        elif command == "remote_look":
            if payload is None:
                self._end_remote_look()
            else:
                self._remote_look(*payload)
        elif command == "set_speaking":
            if payload:
                self._attentive_until = None  # answering: drop the alert antennas
                self._thinking_since = None
            if not self._head_tracking or self._aim_paused_tracking:
                return  # the countdown's "3, 2, 1" must not hand the aimed head back to the tracker
            speaking = bool(payload)
            if self._is_speaking == speaking:
                return
            self._is_speaking = speaking
            if speaking and self._think_paused_tracking:
                # The thinking tilt already holds the head on the face: the answer keeps that hold, untilted.
                self._think_paused_tracking = False
                return
            try:
                if speaking and self.current_robot.get_tracked_face(wait=False).detected:
                    # Pause only once a face is locked, else speech blocks acquisition.
                    anchor_head, _, anchor_body_yaw = self._present_pose()
                    self._track_anchor = np.asarray(anchor_head, dtype=np.float64)
                    self._track_anchor_body_yaw = anchor_body_yaw
                    self.current_robot.start_head_tracking(weight=0.0)
                elif not speaking:
                    self._track_anchor = None
                    self.current_robot.start_head_tracking(weight=1.0)
            except Exception as e:
                logger.warning("Head-tracking speaking handoff failed: %s", e)
        else:
            logger.warning("Unknown command received by MovementManager: %s", command)

    def _handle_sleeping_command(self, command: str, payload: Any) -> bool:
        """Apply a command while asleep; return True when it is fully handled here (worker thread only)."""
        if command == "acknowledge_activation":
            # Rising out of the sleep pose is the acknowledgement. The usual head lift would start from the sleep
            # pose captured now, so it pulled the head back down after the rise and then up again (2026-10-28).
            self._wake()
            self._attentive_until = self._now() + ATTENTIVE_HOLD_S
            return True
        if command == "wake_up" or (command == "set_conversation_active" and payload):
            self._wake()
            return command == "wake_up"  # the conversation start still runs, after waking
        if command == "clear_queue":
            # Stopping a conversation keeps the sleep pose, even when it has not started yet.
            self.move_queue = deque(move for move in self.move_queue if move is self._sleep_hold)
            return True
        if command == "set_conversation_active":
            self._tracking_auto = False  # tracking already stopped when he fell asleep; stay facing forward
            return True
        if command == "peek":
            yaw_deg, pitch_deg, hold_s = payload
            head = create_head_pose(0, 0, 0, 0, pitch_deg, yaw_deg, degrees=True)
            # The antennas keep their sleep targets: the touch detector compares them with the measured ones.
            self._hold_sleeping_pose(
                PoseTransitionMove(head, SLEEP_ANTENNAS, transition_s=PEEK_TRANSITION_S, hold=True)
            )
            self._peek_until = self._now() + hold_s
            logger.debug("Peeking at %.0f deg yaw, %.0f deg pitch", yaw_deg, pitch_deg)
            return True
        if command == "remote_look":
            if payload is None:
                if isinstance(self._sleep_hold, RemoteLookMove) and self._peek_until is not None:
                    self._peek_until = self._now()  # the next tick lowers the head
                return True
            yaw_deg = float(np.clip(payload[0], -PEEK_MAX_YAW_DEG, PEEK_MAX_YAW_DEG))
            pitch_deg = float(np.clip(payload[1], -PEEK_MAX_PITCH_DEG, PEEK_MAX_PITCH_DEG))
            if isinstance(self._sleep_hold, RemoteLookMove):
                self._sleep_hold.aim(yaw_deg, pitch_deg)
            else:
                self._hold_sleeping_pose(RemoteLookMove(yaw_deg, pitch_deg, turn_body=False))
            self._peek_until = self._now() + REMOTE_LOOK_IDLE_S
            return True
        if command == "go_to_sleep" and self._peek_until is not None:
            self._peek_until = self._now()  # the next tick lowers the head
            return True
        if command in (
            "queue_move",
            "play_gesture",
            "cancel_gesture",
            "turn_toward_speaker",
            "set_listening",
            "start_thinking",
            "set_head_tracking",
            "go_to_sleep",
            "aim_head",
        ):
            logger.debug("Asleep; ignoring %s", command)
            return True
        return False

    def _fall_asleep(self) -> None:
        """Stop tracking and other moves, then lower into the sleep pose (worker thread only)."""
        self._tracking_auto = False
        self._set_head_tracking(False)
        self._breathing_active = False
        self._is_listening = False
        self._attentive_until = None
        self._gaze_yaw = 0.0
        self._remote_look_until = None
        self._look_paused_tracking = False
        self._sleeping = True
        self._hold_sleeping_pose(sleep_move())
        logger.info("Going to sleep until someone says my name")

    def _hold_sleeping_pose(self, move: PoseTransitionMove | RemoteLookMove) -> None:
        """Replace the current and queued moves with ``move``, held while asleep (worker thread only)."""
        self._sleep_hold = move
        self.move_queue.clear()
        self._end_move(self.state.current_move)
        self.state.current_move = None
        self.state.move_start_time = None
        self.move_queue.append(move)
        self.state.update_activity()

    def _wake(self) -> None:
        """Leave the sleep pose for the neutral pose (worker thread only)."""
        self._sleeping = False
        self._sleep_hold = None
        self._peek_until = None
        self.move_queue.clear()
        self._end_move(self.state.current_move)
        self.state.current_move = None
        self.state.move_start_time = None
        self.move_queue.append(wake_move())
        self.state.update_activity()
        logger.info("Waking up")

    def _set_head_tracking(self, enabled: bool) -> None:
        """Start or stop daemon face tracking (worker thread only)."""
        if self._head_tracking == enabled:
            return
        if enabled and PRIVACY.on:
            logger.info("Head tracking not started: privacy is on")
            return
        self._head_tracking = enabled
        self._track_anchor = None
        self._turn_paused_tracking = False
        self._aim_paused_tracking = False
        self._look_paused_tracking = False
        self._think_paused_tracking = False
        # set_speaking is gated off while disabled, so its state would go stale across a toggle.
        self._is_speaking = False
        try:
            if enabled:
                self.current_robot.start_head_tracking(weight=1.0)
            else:
                self.current_robot.stop_head_tracking()
        except Exception as e:
            logger.warning("Head-tracking toggle failed: %s", e)
            return
        if not enabled:
            # Tracking left the head wherever the face was; ease back to the idle gaze instead of snapping.
            self._queue_gaze_turn(self._gaze_yaw)

    def _request_speaker_turn(self) -> None:
        """Queue a turn toward recent speech when it came from clearly elsewhere (worker thread only)."""
        if self._speaker_direction is None:
            return
        if self._now() < self._framing_until:
            logger.info("Speaker turn skipped: framing a photo")
            return
        if self._now() < self._holding_still_until:
            logger.info("Speaker turn skipped: holding the head still")
            return
        try:
            yaw = self._speaker_direction()
        except Exception as e:
            logger.debug("Speaker direction failed: %s", e)
            return
        if yaw is None:
            return
        try:
            facing = head_world_yaw(np.asarray(self.current_robot.get_current_head_pose(), dtype=np.float64))
        except Exception as e:
            logger.debug("Speaker turn skipped; head pose unavailable: %s", e)
            return
        if abs(yaw - facing) < SPEAKER_TURN_MIN_RAD:
            return
        logger.info("Turning toward speaker: %.0f deg (facing %.0f deg)", np.degrees(yaw), np.degrees(facing))
        self._queue_gaze_turn(yaw)

    def _queue_gaze_turn(self, yaw: float) -> None:
        """Queue a turn to ``yaw``, replacing any turn that has not started yet."""
        self.move_queue = deque(move for move in self.move_queue if not isinstance(move, GazeTurnMove))
        self.move_queue.append(GazeTurnMove(yaw))
        self.state.update_activity()

    def _remote_look(self, yaw_deg: float, pitch_deg: float) -> None:
        """Follow the phone: pause tracking, drop other moves and chase the target (worker thread only)."""
        yaw_deg = float(np.clip(yaw_deg, -REMOTE_LOOK_MAX_YAW_DEG, REMOTE_LOOK_MAX_YAW_DEG))
        pitch_deg = float(np.clip(pitch_deg, -REMOTE_LOOK_MAX_PITCH_DEG, REMOTE_LOOK_MAX_PITCH_DEG))
        self._remote_look_until = self._now() + REMOTE_LOOK_IDLE_S
        self.state.update_activity()
        current = self.state.current_move
        if isinstance(current, RemoteLookMove):
            current.aim(yaw_deg, pitch_deg)
            return
        if self._head_tracking and not self._look_paused_tracking:
            try:
                self.current_robot.start_head_tracking(weight=0.0)
                self._look_paused_tracking = True
            except Exception as e:
                logger.warning("Head-tracking pause for Be Reachy failed: %s", e)
        self._track_anchor = None
        self.move_queue.clear()
        self._end_move(current)
        self.state.current_move = None
        self.state.move_start_time = None
        self._breathing_active = False
        self.move_queue.append(RemoteLookMove(yaw_deg, pitch_deg, turn_body=True))
        logger.info("Following the phone (Be Reachy)")

    def _end_remote_look(self) -> None:
        """Stop following the phone and face forward again, tracking resumed (worker thread only)."""
        if self._remote_look_until is None:
            return
        self._remote_look_until = None
        self.move_queue = deque(move for move in self.move_queue if not isinstance(move, RemoteLookMove))
        if isinstance(self.state.current_move, RemoteLookMove):
            self.state.current_move = None
            self.state.move_start_time = None
        if self._look_paused_tracking:
            self._look_paused_tracking = False
            if self._head_tracking:
                try:
                    self.current_robot.start_head_tracking(weight=1.0)
                except Exception as e:
                    logger.warning("Head-tracking resume after Be Reachy failed: %s", e)
        self._queue_gaze_turn(0.0)
        logger.info("Stopped following the phone")

    def _aim_photo(self, head_pose: NDArray[np.float64]) -> None:
        """Pause tracking and turn to ``head_pose`` at once, replacing an earlier aim (worker thread only)."""
        if self._now() >= self._framing_until:
            logger.debug("Photo aim skipped: no photo is being framed")
            return
        if self._head_tracking and not self._aim_paused_tracking:
            try:
                self.current_robot.start_head_tracking(weight=0.0)
            except Exception as e:
                logger.warning("Head-tracking pause for a photo aim failed: %s", e)
                return
            self._aim_paused_tracking = True
        self._track_anchor = None
        self.move_queue = deque(move for move in self.move_queue if not isinstance(move, PhotoAimMove))
        if isinstance(self.state.current_move, PhotoAimMove):
            self.state.current_move = None  # the new aim starts from wherever this one got to
            self.state.move_start_time = None
        self.move_queue.appendleft(PhotoAimMove(head_pose))
        self.state.update_activity()

    def _release_photo_aim(self) -> None:
        """Drop the photo aim and give the head back to tracking if the aim paused it (worker thread only)."""
        self.move_queue = deque(move for move in self.move_queue if not isinstance(move, PhotoAimMove))
        if isinstance(self.state.current_move, PhotoAimMove):
            self.state.current_move = None
            self.state.move_start_time = None
        if not self._aim_paused_tracking:
            return
        self._aim_paused_tracking = False
        if self._head_tracking:
            try:
                self.current_robot.start_head_tracking(weight=1.0)
            except Exception as e:
                logger.warning("Head-tracking resume after a photo aim failed: %s", e)

    def _present_pose(self) -> FullBodyPose:
        """Return the robot's measured head pose and body yaw, falling back to the last command."""
        with self._status_lock:
            commanded = clone_full_body_pose(self._last_commanded_pose)
        try:
            head = np.asarray(self.current_robot.get_current_head_pose(), dtype=np.float64)
            head_joints, _ = self.current_robot.get_current_joint_positions()
            return (head, commanded[1], float(head_joints[0]))
        except Exception as e:
            logger.debug("Present pose unavailable; using the last command: %s", e)
            return commanded

    def _begin_move(self, move: Move) -> None:
        """Prepare a move that has just become current."""
        if isinstance(move, GazeTurnMove):
            # A turn pauses tracking so the head can leave the current face, and starts from where the head is.
            if self._head_tracking and not self._turn_paused_tracking:
                try:
                    self.current_robot.start_head_tracking(weight=0.0)
                    self._turn_paused_tracking = True
                except Exception as e:
                    logger.warning("Head-tracking pause for speaker turn failed: %s", e)
            self._track_anchor = None
            move.begin(self._present_pose())
            self._gaze_yaw = move.target_yaw
        elif isinstance(move, PhotoAimMove):
            # After the photo he eases back to facing the group, level.
            move.begin(self._present_pose())
            self._gaze_yaw = move.target_yaw
        elif isinstance(move, GotoQueueMove):
            # Explicit head moves (move_head, sweep_look) aim in absolute terms and end facing forward.
            self._gaze_yaw = 0.0
        elif isinstance(move, PoseTransitionMove):
            # Sleeping and waking start from wherever the head is and end facing forward.
            move.begin(self._present_pose())
            self._gaze_yaw = 0.0
        elif isinstance(move, RemoteLookMove):
            move.begin(self._present_pose())

    def _end_move(self, move: Move | None) -> None:
        """Clean up after a move finishes or is cleared."""
        if isinstance(move, GazeTurnMove) and self._turn_paused_tracking:
            self._turn_paused_tracking = False
            if self._head_tracking and not self._aim_paused_tracking and not self._think_paused_tracking:
                try:
                    self.current_robot.start_head_tracking(weight=1.0)
                except Exception as e:
                    logger.warning("Head-tracking resume after speaker turn failed: %s", e)

    def _publish_shared_state(self) -> None:
        """Expose idle-related state for external threads."""
        with self._shared_state_lock:
            self._shared_last_activity_time = self.state.last_activity_time
            self._shared_is_listening = self._is_listening

    def _manage_move_queue(self, current_time: float) -> None:
        """Manage the primary move queue (sequential execution)."""
        if self.state.current_move is None or (
            self.state.move_start_time is not None
            and current_time - self.state.move_start_time >= self.state.current_move.duration
        ):
            self._end_move(self.state.current_move)
            self.state.current_move = None
            self.state.move_start_time = None

            if self.move_queue:
                self.state.current_move = self.move_queue.popleft()
                self.state.move_start_time = current_time
                self._begin_move(self.state.current_move)
                # Any real move cancels breathing mode flag
                self._breathing_active = isinstance(self.state.current_move, BreathingMove)
                logger.debug(f"Starting new move, duration: {self.state.current_move.duration}s")

    def _manage_breathing(self, current_time: float) -> None:
        """Manage automatic breathing when idle."""
        if (
            self.state.current_move is None
            and not self.move_queue
            and not self._is_listening
            and not self._breathing_active
            and current_time >= self._holding_still_until
        ):
            idle_for = current_time - self.state.last_activity_time
            if idle_for >= self.idle_inactivity_delay:
                try:
                    # These 2 functions return the latest available sensor data from the robot, but don't perform I/O synchronously.
                    # Therefore, we accept calling them inside the control loop.
                    _, current_antennas = self.current_robot.get_current_joint_positions()
                    current_head_pose = self.current_robot.get_current_head_pose()

                    self._breathing_active = True
                    self.state.update_activity()

                    breathing_move = BreathingMove(
                        interpolation_start_pose=current_head_pose,
                        interpolation_start_antennas=current_antennas,
                        interpolation_duration=1.0,
                        base_yaw=self._gaze_yaw,
                    )
                    self.move_queue.append(breathing_move)
                    logger.debug("Started breathing after %.1fs of inactivity", idle_for)
                except Exception as e:
                    self._breathing_active = False
                    logger.error("Failed to start breathing: %s", e)

        if isinstance(self.state.current_move, BreathingMove) and self.move_queue:
            self.state.current_move = None
            self.state.move_start_time = None
            self._breathing_active = False
            logger.debug("Stopping breathing due to new move activity")

        if self.state.current_move is not None and not isinstance(self.state.current_move, BreathingMove):
            self._breathing_active = False

    def _get_primary_pose(self, current_time: float) -> FullBodyPose:
        """Get the primary full body pose from current move or neutral."""
        # When a primary move is playing, sample it and cache the resulting pose
        if self.state.current_move is not None and self.state.move_start_time is not None:
            move_time = current_time - self.state.move_start_time
            head, antennas, body_yaw = self.state.current_move.evaluate(move_time)

            if head is None:
                head = create_head_pose(0, 0, 0, 0, 0, 0, degrees=True)
            if antennas is None:
                antennas = np.array([-0.1745, 0.1745])  # ~10° offset
            if body_yaw is None:
                body_yaw = 0.0

            move = self.state.current_move
            anchored_emotion = self._track_anchor is not None and isinstance(move, EmotionQueueMove)
            if self._gaze_yaw != 0.0 and isinstance(move, (EmotionQueueMove, DanceQueueMove)) and not anchored_emotion:
                # Emotions and dances are recorded facing forward; play them toward the speaker.
                body_yaw = float(body_yaw) + self._gaze_yaw
                head = compose_world_offset(head, yaw_offset(self._gaze_yaw))

            antennas_tuple = (float(antennas[0]), float(antennas[1]))
            head_copy = head.copy()
            primary_full_body_pose = (
                head_copy,
                antennas_tuple,
                float(body_yaw),
            )

            self.state.last_primary_pose = clone_full_body_pose(primary_full_body_pose)
        # Otherwise reuse the last primary pose so we avoid jumps between moves
        elif self.state.last_primary_pose is not None:
            primary_full_body_pose = clone_full_body_pose(self.state.last_primary_pose)
        else:
            neutral_head_pose = create_head_pose(0, 0, 0, 0, 0, 0, degrees=True)
            primary_full_body_pose = (neutral_head_pose, (0.0, 0.0), 0.0)
            self.state.last_primary_pose = clone_full_body_pose(primary_full_body_pose)

        # Speaking pauses tracking: hold the look-at anchor (breathing included), overlay emotions on it,
        # dance from neutral. The body holds where it was too, so neither swings back to forward.
        if self._track_anchor is not None:
            head_pose, antennas, body_yaw = primary_full_body_pose
            move = self.state.current_move
            if move is None:
                head_pose = self._track_anchor.copy()
                body_yaw = self._track_anchor_body_yaw
            elif isinstance(move, BreathingMove):
                head_pose = self._track_anchor.copy()
                start = self.state.move_start_time
                if start is not None and current_time - start >= move.interpolation_duration:
                    # Keep the gentle breathing bob on top of the anchor.
                    head_pose[2, 3] += head_pose_z_bob(move, current_time - start)
                body_yaw = self._track_anchor_body_yaw
            elif isinstance(move, EmotionQueueMove):
                head_pose = compose_world_offset(self._track_anchor, head_pose)
                body_yaw = self._track_anchor_body_yaw + float(body_yaw)
            primary_full_body_pose = (head_pose, antennas, body_yaw)

        return primary_full_body_pose

    def _update_primary_motion(self, current_time: float) -> None:
        """Advance queue state and idle behaviours for this tick."""
        if self._remote_look_until is not None and current_time >= self._remote_look_until:
            self._end_remote_look()
        if self._peek_until is not None and current_time >= self._peek_until:
            self._peek_until = None
            self._hold_sleeping_pose(sleep_move())
            logger.info("Done peeking; back to sleep")
        self._manage_move_queue(current_time)
        self._manage_breathing(current_time)

    def _apply_thinking_tilt(self, head: NDArray[np.float32], now: float) -> NDArray[np.float32]:
        """Tilt the head while he works out an answer, easing out once he answers (worker thread only)."""
        dt = max(0.0, now - self._tilt_updated_at)
        self._tilt_updated_at = now
        thinking = (
            self._thinking_since is not None
            and not self._is_listening
            and not self._sleeping
            and not self._aim_paused_tracking
            and not self._look_paused_tracking
            and now >= self._holding_still_until
        )
        target = thinking_tilt(now - self._thinking_since) if thinking and self._thinking_since is not None else 0.0
        sent = self._tilt_amount  # what the head was last told, so where it is now
        if target >= self._tilt_amount:
            self._tilt_amount = target
        else:
            self._tilt_amount = max(target, self._tilt_amount - dt / THINKING_TILT_RELEASE_S)
        if thinking and self._tilt_amount > 0.0:
            self._pause_tracking_to_think(sent)
        elif self._tilt_amount <= 0.0 and self._think_paused_tracking:
            self._resume_tracking_after_thinking()
        if self._tilt_amount <= 0.0:
            return head
        # In the head's own frame: turned toward someone, he still tilts sideways rather than askew.
        tilted = np.asarray(head, dtype=np.float64) @ thinking_tilt_offset(self._tilt_amount)
        return cast(NDArray[np.float32], tilted)  # poses are float64 throughout, whatever FullBodyPose says

    def _pause_tracking_to_think(self, sent: float) -> None:
        """Hold the head where tracking had it, so the tilt shows; tracking owns the head otherwise.

        ``sent`` is the tilt last commanded, which the measured head may already carry.
        """
        if (
            self._think_paused_tracking
            or not self._head_tracking
            or self._track_anchor is not None
            or self._turn_paused_tracking
        ):
            return
        anchor_head, _, anchor_body_yaw = self._present_pose()
        try:
            self.current_robot.start_head_tracking(weight=0.0)
        except Exception as e:
            logger.warning("Head-tracking pause for the thinking tilt failed: %s", e)
            return
        # Tracking that started mid-tilt (a conversation opening) found the head already part tilted: hold it level.
        level = np.asarray(anchor_head, dtype=np.float64) @ np.linalg.inv(thinking_tilt_offset(sent))
        self._track_anchor = level
        self._track_anchor_body_yaw = anchor_body_yaw
        self._think_paused_tracking = True

    def _resume_tracking_after_thinking(self) -> None:
        """Give the head back to tracking once the tilt has eased out (unless his answer took the hold over)."""
        self._think_paused_tracking = False
        self._track_anchor = None
        if not self._head_tracking or self._aim_paused_tracking or self._look_paused_tracking:
            return
        try:
            self.current_robot.start_head_tracking(weight=1.0)
        except Exception as e:
            logger.warning("Head-tracking resume after the thinking tilt failed: %s", e)

    def _calculate_blended_antennas(self, target_antennas: Tuple[float, float]) -> Tuple[float, float]:
        """Hold the alert antennas while attentive, else blend back to the target antennas."""
        now = self._now()
        if self._attentive_until is not None and now >= self._attentive_until:
            self._attentive_until = None
        listening = self._is_listening or self._attentive_until is not None
        listening_antennas = self._listening_antennas
        blend = self._antenna_unfreeze_blend
        blend_duration = self._antenna_blend_duration
        last_update = self._last_listening_blend_time
        self._last_listening_blend_time = now

        if listening:
            antennas_cmd = self._perk_antennas(now, max(0.0, now - last_update))
            self._listening_antennas = antennas_cmd  # releasing blends back from wherever the perk is
            new_blend = 0.0
        else:
            self._perk_started_at = None
            self._thinking_since = None
            dt = max(0.0, now - last_update)
            if blend_duration <= 0:
                new_blend = 1.0
            else:
                new_blend = min(1.0, blend + dt / blend_duration)
            antennas_cmd = (
                listening_antennas[0] * (1.0 - new_blend) + target_antennas[0] * new_blend,
                listening_antennas[1] * (1.0 - new_blend) + target_antennas[1] * new_blend,
            )

        if listening:
            self._antenna_unfreeze_blend = 0.0
        else:
            self._antenna_unfreeze_blend = new_blend
            if new_blend >= 1.0:
                self._listening_antennas = (
                    float(target_antennas[0]),
                    float(target_antennas[1]),
                )

        return antennas_cmd

    def _ring(self, antennas: Tuple[float, float], now: float) -> Tuple[float, float]:
        """Add the ring's flutter to ``antennas`` while a call rings (worker thread only)."""
        if self._ringing_since is not None and now - self._ringing_since >= RING_MAX_S:
            self._ringing_since = None
        if self._ringing_since is None:
            return antennas
        swing = ring_offset(now - self._ringing_since)
        return antennas[0] + swing, antennas[1] - swing

    def _perk_antennas(self, now: float, dt: float) -> Tuple[float, float]:
        """Spring from where the antennas were toward the alert pose, speed-capped (worker thread only)."""
        with self._status_lock:
            previous = self._last_commanded_pose[1]
        if self._perk_started_at is None:
            self._perk_started_at = now
            self._perk_from = (float(previous[0]), float(previous[1]))
        t = now - self._perk_started_at
        reach = 1.0 - np.exp(-t / PERK_DECAY_S) * np.cos(2 * np.pi * PERK_FREQUENCY_HZ * t)
        max_step = PERK_MAX_SPEED_RAD_S * dt
        left, right = (
            float(np.clip(start + (alert - start) * reach, last - max_step, last + max_step))
            for start, alert, last in zip(self._perk_from, ATTENTIVE_ANTENNAS, previous)
        )
        return left, right

    def _issue_control_command(
        self, head: NDArray[np.float32], antennas: Tuple[float, float], body_yaw: float
    ) -> None:
        """Send the pose to the robot with throttled error logging."""
        try:
            self.current_robot.set_target(head=head, antennas=antennas, body_yaw=body_yaw)
        except Exception as e:
            now = self._now()
            if now - self._last_set_target_err >= self._set_target_err_interval:
                msg = f"Failed to set robot target: {e}"
                if self._set_target_err_suppressed:
                    msg += f" (suppressed {self._set_target_err_suppressed} repeats)"
                    self._set_target_err_suppressed = 0
                logger.error(msg)
                self._last_set_target_err = now
            else:
                self._set_target_err_suppressed += 1
        else:
            with self._status_lock:
                self._last_commanded_pose = clone_full_body_pose((head, antennas, body_yaw))

    def _measured_antennas(self) -> Tuple[float, float] | None:
        """Return the antennas' measured positions (radians), or None before the robot has reported any."""
        try:
            _, antennas = self.current_robot.get_current_joint_positions()
            left, right = (float(value) for value in antennas)
        except Exception as e:
            logger.debug("Measured antennas unavailable: %s", e)
            return None
        return (left, right) if math.isfinite(left) and math.isfinite(right) else None

    def _check_antenna_touch(self, now: float) -> None:
        """Compare the measured antennas with recent targets and report a touch (worker thread only)."""
        if self._on_antenna_touch is None or now < self._next_antenna_check:
            return
        if self._ringing_since is not None:
            self._antenna_touch = AntennaTouchDetector()  # its target history would hold the flutter
            return
        self._next_antenna_check = now + ANTENNA_TOUCH_CHECK_PERIOD_S
        try:
            # Cached state from the robot's stream; no I/O here (as for breathing).
            _, measured = self.current_robot.get_current_joint_positions()
            measured_pair = (float(measured[0]), float(measured[1]))
        except Exception as e:
            logger.debug("Antenna touch check skipped: %s", e)
            return
        with self._status_lock:
            target = self._last_commanded_pose[1]
        touched = self._antenna_touch.update(now, target, measured_pair)
        with self._status_lock:
            head_test = self._head_recording is not None
        if now >= self._next_antenna_peak_log:
            if self._next_antenna_peak_log:
                logger.info(
                    "Antenna touch: largest untouched deviation in 10 min %.0f deg (touch at %.0f deg)",
                    math.degrees(self._antenna_touch.peak_deviation),
                    math.degrees(ANTENNA_TOUCH_PRESS_RAD),
                )
            self._antenna_touch.peak_deviation = 0.0
            self._next_antenna_peak_log = now + 600.0
        if not touched:
            return
        if head_test:
            logger.info("Antenna touched during the head test; not waking")
            return
        logger.info("Antenna touched (%.0f deg from its targets)", math.degrees(self._antenna_touch.touch_deviation))
        try:
            self._on_antenna_touch()
        except Exception as e:
            logger.warning("Antenna touch handler failed: %s", e)

    def _check_head_touch(self, now: float) -> None:
        """Count a touch when the held-still head suddenly moves (worker thread only)."""
        if now >= self._holding_still_until:
            self._head_touch.reset()
            return
        with self._status_lock:
            commanded = self._last_commanded_pose[0]
        try:
            # Cached state from the robot's stream; no I/O here.
            measured = np.asarray(self.current_robot.get_current_head_pose(), dtype=np.float64)
        except Exception as e:
            logger.debug("Head touch check skipped: %s", e)
            return
        if measured.shape != (4, 4) or not np.all(np.isfinite(measured)):
            return
        touched = self._head_touch.update(now, np.asarray(commanded, dtype=np.float64), measured)
        if now - self._head_touch_reported_at >= HEAD_TOUCH_REPORT_S:
            self._head_touch_reported_at = now
            logger.info(
                "Head held: largest untouched move %.2f mm, %.2f deg in %.0f s",
                self._head_touch.peak_move_m * 1000.0,
                math.degrees(self._head_touch.peak_tilt_rad),
                HEAD_TOUCH_REPORT_S,
            )
            self._head_touch.peak_move_m = self._head_touch.peak_tilt_rad = 0.0
        if not touched:
            return
        with self._status_lock:
            self._head_touches += 1
        logger.info(
            "Head touched (%.1f mm, %.1f deg in %.1f s)",
            self._head_touch.touch_move_m * 1000.0,
            math.degrees(self._head_touch.touch_tilt_rad),
            HEAD_TOUCH_WINDOW_S,
        )

    def _record_head(self, now: float) -> None:
        """Add this tick's commanded and measured head to a running head-touch test (worker thread only)."""
        with self._status_lock:
            if self._head_recording is None:
                return
            if now > self._head_recording_until:
                logger.info("Head test recording stopped after %.0f s", HEAD_RECORDING_MAX_S)
                self._head_recording = None
                return
            head, antennas, _ = self._last_commanded_pose
        try:
            # Cached state from the robot's stream; no I/O here.
            measured = np.asarray(self.current_robot.get_current_head_pose(), dtype=np.float64)
            joints, measured_antennas = self.current_robot.get_current_joint_positions()
            row = (
                now,
                *(float(value) for value in np.asarray(head, dtype=np.float64)[:3].ravel()),
                *(float(value) for value in measured[:3].ravel()),
                *(float(value) for value in joints),
                *(float(value) for value in antennas),
                *(float(value) for value in measured_antennas),
            )
        except Exception as e:
            logger.debug("Head test reading skipped: %s", e)
            return
        if len(row) != len(HEAD_RECORDING_COLUMNS):
            return
        with self._status_lock:
            if self._head_recording is not None:
                self._head_recording.append(row)

    def _update_frequency_stats(
        self,
        loop_start: float,
        prev_loop_start: float,
        stats: LoopFrequencyStats,
    ) -> LoopFrequencyStats:
        """Update frequency statistics based on the current loop start time."""
        period = loop_start - prev_loop_start
        if period > 0:
            stats.last_freq = 1.0 / period
            stats.count += 1
            delta = stats.last_freq - stats.mean
            stats.mean += delta / stats.count
            stats.m2 += delta * (stats.last_freq - stats.mean)
            stats.min_freq = min(stats.min_freq, stats.last_freq)
        return stats

    def _schedule_next_tick(self, loop_start: float, stats: LoopFrequencyStats) -> Tuple[float, LoopFrequencyStats]:
        """Compute sleep time to maintain target frequency and update potential freq."""
        computation_time = self._now() - loop_start
        stats.potential_freq = 1.0 / computation_time if computation_time > 0 else float("inf")
        sleep_time = max(0.0, self.target_period - computation_time)
        return sleep_time, stats

    def _record_frequency_snapshot(self, stats: LoopFrequencyStats) -> None:
        """Store a thread-safe snapshot of current frequency statistics."""
        with self._status_lock:
            self._freq_snapshot = LoopFrequencyStats(
                mean=stats.mean,
                m2=stats.m2,
                min_freq=stats.min_freq,
                count=stats.count,
                last_freq=stats.last_freq,
                potential_freq=stats.potential_freq,
            )

    def _maybe_log_frequency(self, loop_count: int, print_interval_loops: int, stats: LoopFrequencyStats) -> None:
        """Emit frequency telemetry when enough loops have elapsed."""
        if loop_count % print_interval_loops != 0 or stats.count == 0:
            return

        variance = stats.m2 / stats.count if stats.count > 0 else 0.0
        lowest = stats.min_freq if stats.min_freq != float("inf") else 0.0
        logger.debug(
            "Loop freq - avg: %.2fHz, variance: %.4f, min: %.2fHz, last: %.2fHz, potential: %.2fHz, target: %.1fHz",
            stats.mean,
            variance,
            lowest,
            stats.last_freq,
            stats.potential_freq,
            self.target_frequency,
        )
        stats.reset()

    def start(self) -> None:
        """Start the worker thread that drives the 100 Hz control loop."""
        if self._thread is not None and self._thread.is_alive():
            logger.warning("Move worker already running; start() ignored")
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self.working_loop, daemon=True)
        self._thread.start()
        logger.debug("Move worker started")

    def stop(self, reset_to_neutral: bool = True) -> None:
        """Request the worker thread to stop and wait for it to exit.

        Optionally resets the robot to a neutral position after stopping.
        """
        if self._thread is None or not self._thread.is_alive():
            logger.debug("Move worker not running; stop() ignored")
            return

        if reset_to_neutral:
            logger.info("Stopping movement manager and resetting to neutral position...")
        else:
            logger.info("Stopping movement manager...")

        # Clear any queued moves and stop current move
        self.clear_move_queue()

        # Stop the worker thread first so it doesn't interfere
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        logger.debug("Move worker stopped")

        if self._head_tracking:
            try:
                self.current_robot.stop_head_tracking()
            except Exception as e:
                logger.warning("Failed to stop head tracking: %s", e)

        if not reset_to_neutral:
            return

        # Reset to neutral position using goto_target (same approach as wake_up)
        try:
            neutral_head_pose = create_head_pose(0, 0, 0, 0, 0, 0, degrees=True)
            neutral_antennas = [-0.1745, 0.1745]  # ~10° offset to reduce shaking
            neutral_body_yaw = 0.0

            # Use goto_target directly on the robot
            self.current_robot.goto_target(
                head=neutral_head_pose,
                antennas=neutral_antennas,
                duration=2.0,
                body_yaw=neutral_body_yaw,
            )

            logger.info("Reset to neutral position completed")

        except Exception as e:
            logger.error(f"Failed to reset to neutral position: {e}")

    def get_status(self) -> Dict[str, Any]:
        """Return a lightweight status snapshot for observability."""
        with self._status_lock:
            pose_snapshot = clone_full_body_pose(self._last_commanded_pose)
            freq_snapshot = LoopFrequencyStats(
                mean=self._freq_snapshot.mean,
                m2=self._freq_snapshot.m2,
                min_freq=self._freq_snapshot.min_freq,
                count=self._freq_snapshot.count,
                last_freq=self._freq_snapshot.last_freq,
                potential_freq=self._freq_snapshot.potential_freq,
            )

        head_matrix = pose_snapshot[0].tolist() if pose_snapshot else None
        antennas = pose_snapshot[1] if pose_snapshot else None
        body_yaw = pose_snapshot[2] if pose_snapshot else None

        return {
            "queue_size": len(self.move_queue),
            "is_listening": self._is_listening,
            "sleeping": self._sleeping,
            "breathing_active": self._breathing_active,
            "last_commanded_pose": {
                "head": head_matrix,
                "antennas": antennas,
                "body_yaw": body_yaw,
            },
            "loop_frequency": {
                "last": freq_snapshot.last_freq,
                "mean": freq_snapshot.mean,
                "min": freq_snapshot.min_freq,
                "potential": freq_snapshot.potential_freq,
                "samples": freq_snapshot.count,
            },
        }

    def working_loop(self) -> None:
        """Run the primary-move control loop with a single set_target() call per tick."""
        logger.debug("Starting enhanced movement control loop (100Hz)")

        loop_count = 0
        prev_loop_start = self._now()
        print_interval_loops = max(1, int(self.target_frequency * 2))
        freq_stats = self._freq_stats

        while not self._stop_event.is_set():
            loop_start = self._now()
            loop_count += 1

            if loop_count > 1:
                freq_stats = self._update_frequency_stats(loop_start, prev_loop_start, freq_stats)
            prev_loop_start = loop_start

            # 1) Poll external commands
            self._poll_signals(loop_start)

            # 2) Manage the primary move queue (start new move, end finished move, breathing)
            self._update_primary_motion(loop_start)

            # 3) Build the primary full-body pose for this tick
            head, antennas, body_yaw = self._get_primary_pose(loop_start)

            # 4) Apply listening antenna freeze or blend-back, then the thinking tilt (after: it ends with them)
            antennas_cmd = self._ring(self._calculate_blended_antennas(antennas), loop_start)
            head = self._apply_thinking_tilt(head, loop_start)

            # 5) Single set_target call - the only control point
            self._issue_control_command(head, antennas_cmd, body_yaw)
            self._check_antenna_touch(loop_start)
            self._check_head_touch(loop_start)
            self._record_head(loop_start)

            # 6) Adaptive sleep to align to next tick, then publish shared state
            sleep_time, freq_stats = self._schedule_next_tick(loop_start, freq_stats)
            self._publish_shared_state()
            self._record_frequency_snapshot(freq_stats)

            # 7) Periodic telemetry on loop frequency
            self._maybe_log_frequency(loop_count, print_interval_loops, freq_stats)

            if sleep_time > 0:
                time.sleep(sleep_time)

        logger.debug("Movement control loop stopped")
