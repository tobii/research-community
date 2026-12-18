#!/usr/bin/env python3
"""
Head orientation (Euler angles) from a raw Tobii Glasses X recording.

Reads `accelerometergyro.pb.gz` and `magnetometer.pb.gz` from a recording
folder saved by the Glasses X application in Local control mode, and writes
roll / pitch / yaw plus angular velocity, using a Madgwick AHRS filter. No cloud
upload and no normalization step is needed — this reads the recorded files
directly.

    python gx_imu_euler.py <recording-folder>
    python gx_imu_euler.py <recording-folder> --out ./orientation

This is the Glasses X counterpart of g3-imu-euler, which does the same for
Tobii Pro Glasses 3 recordings. The filter and the output format are the same.

Requires: numpy, scipy, ahrs   (pip install numpy scipy ahrs)

Run with --help for the full option list, and see README.md for the file
format, the coordinate conventions, and the magnetometer caveat.
"""

from __future__ import annotations

import argparse
import gzip
import json
import pathlib
import struct
import sys
import zlib
from collections.abc import Iterator

import numpy as np
from ahrs.filters import Madgwick
from scipy.interpolate import interp1d
from scipy.ndimage import uniform_filter1d

# ============================ Conventions ============================
#
# Glasses X writes all three IMU sensors in the coordinate system of 3D gaze,
# right-handed:
#   X = Left,  Y = Up,  Z = Forward
#
# With the head upright and still the accelerometer reads about [0, 9.8, 0]
# m/s^2, i.e. gravity on +Y, so Y is up.
#
# The Python `ahrs` Madgwick filter expects a right-handed FLU frame with
# gravity at rest on axis 2:
#   axis 0 = Forward, axis 1 = Left, axis 2 = Up
#
# The mapping is therefore (Z, X, Y): forward=Z, left=X, up=Y.
IMU_ORIENTATION = "ZXY"

# Madgwick filter gain. sqrt(3/4) * gyro_noise ~= 0.04 for consumer IMUs;
# the same value as g3-imu-euler.
MADGWICK_BETA = 0.04

# Angular-velocity smoothing, in milliseconds of wall time.
#
# 250 ms is about 100 samples at the Glasses X rate of 416 Hz. Expressing the
# window in milliseconds and converting with the measured rate keeps the
# smoothing the same if the rate differs, and matches g3-imu-euler; pass
# --smooth-ms to change it.
SMOOTH_MS = 250.0

# Gyroscope offset estimation (--gyro-bias auto). A window counts as still when
# neither sensor varies by more than these within it, and gravity points the
# same way in its first and second half. The last test is what rejects a slow,
# even tilt, which the spread alone cannot tell from an offset.
STILL_WINDOW_S = 1.0
STILL_GYRO_STD_DEG_S = 1.0
STILL_ACC_STD_MPS2 = 0.15
STILL_ACC_DRIFT_MPS2 = 0.05
# Total still time needed before the estimate is trusted.
STILL_MIN_TOTAL_S = 2.0
# The still windows must also agree with each other: this share of them has to
# lie within this distance of their median, and those that do not must add up
# to less than STILL_MIN_TOTAL_S. A steady turn about the vertical leaves
# gravity unchanged and passes every test above, but it cannot agree with the
# windows in which the glasses really were still. Two groups of still windows
# that each last long enough to be an estimate leave no way to tell which one
# is the offset, so nothing is removed then.
STILL_AGREE_DEG_S = 0.5
STILL_AGREE_SHARE = 0.8
# An offset larger than this is worth telling the user about.
GYRO_BIAS_NOTE_DEG_S = 1.0

# --check names a winner only when it beats the runner-up by more than this.
# Below it the difference is noise in the score, not evidence about the
# magnetometer.
CHECK_MARGIN_DEG = 1.0

# Earth's magnetic field strength, for the sanity check on the magnetometer.
EARTH_FIELD_MIN_UT = 25.0
EARTH_FIELD_MAX_UT = 65.0

# --hard-iron auto fits a sphere to the magnetometer samples. The fit is only
# determined when the samples spread in all three directions, which takes
# rotation about more than one axis: turning the head left and right alone
# traces a flat circle, and a flat circle fits spheres of any size. The samples
# must spread by at least this much (standard deviation) in their narrowest
# direction, about a tenth of Earth's field, for the fit to be used.
HARD_IRON_MIN_SPREAD_UT = 5.0


# ============================ Protobuf reader ============================
#
# Glasses X recordings store each data stream as a gzip-compressed sequence of
# length-delimited protobuf messages; the schema is the `glassesdata.proto` in
# the recording folder. The three functions below read that encoding with the
# standard library only, so no protobuf package or generated bindings are
# needed. They know nothing about the IMU and can be copied as they are to read
# the other `.pb.gz` files of a recording.

PB_VARINT = 0
PB_FIXED64 = 1
PB_BYTES = 2
PB_FIXED32 = 5

# No message in a recording is anywhere near this size; a larger length prefix
# means the file is corrupted or is not a delimited protobuf file.
PB_MAX_MESSAGE_SIZE = 64 * 1024 * 1024


def pb_iter_messages(path: pathlib.Path) -> Iterator[bytes]:
    """
    Yield the raw bytes of each message in a gzipped, length-delimited file.

    Each message is preceded by its byte length as a varint. A file that ends
    inside a length prefix or a message is corrupted or incomplete, and raises
    EOFError rather than passing as a normal end of file.
    """
    with gzip.open(path, "rb") as stream:
        while True:
            size = 0
            for shift in range(0, 35, 7):
                byte = stream.read(1)
                if not byte:
                    if shift == 0:
                        return
                    raise EOFError("truncated protobuf length prefix")
                size |= (byte[0] & 0x7F) << shift
                if not byte[0] & 0x80:
                    break
            else:
                raise ValueError("invalid protobuf length prefix")
            if size > PB_MAX_MESSAGE_SIZE:
                raise ValueError(f"message is unexpectedly large: {size} bytes")
            payload = stream.read(size)
            if len(payload) != size:
                raise EOFError("truncated protobuf message")
            yield payload


def pb_iter_fields(payload: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    """
    Yield (field number, wire type, value) for each field of one message.

    The value is an unsigned int for PB_VARINT fields and the raw bytes for the
    others: 8 bytes for PB_FIXED64, 4 for PB_FIXED32, and the content of a
    string, bytes or nested message for PB_BYTES. Decode a nested message by
    passing its bytes to this function again.

    Protobuf does not store a field that has its default value, so a missing
    field means zero. Callers pick the field numbers they know and skip the
    rest, which keeps them working when a newer schema adds fields.
    """
    position = 0
    end = len(payload)

    def varint() -> int:
        nonlocal position
        value = 0
        for shift in range(0, 70, 7):
            if position >= end:
                raise EOFError("truncated protobuf field")
            byte = payload[position]
            position += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
        raise ValueError("invalid protobuf varint")

    def take(count: int) -> bytes:
        nonlocal position
        if position + count > end:
            raise EOFError("truncated protobuf field")
        position += count
        return payload[position - count : position]

    while position < end:
        key = varint()
        number, wire_type = key >> 3, key & 0x07
        if wire_type == PB_VARINT:
            yield number, wire_type, varint()
        elif wire_type == PB_FIXED64:
            yield number, wire_type, take(8)
        elif wire_type == PB_BYTES:
            yield number, wire_type, take(varint())
        elif wire_type == PB_FIXED32:
            yield number, wire_type, take(4)
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")


def pb_int64(value: int) -> int:
    """
    Reinterpret a PB_VARINT value as a signed 64-bit integer (int64).

    A ten-byte varint can carry up to 70 bits; the extra ones are dropped, as
    the protobuf specification requires.
    """
    value &= (1 << 64) - 1
    return value - (1 << 64) if value >= 1 << 63 else value


# ============================ Raw Glasses X loading ============================

GX_IMU_FILE = "accelerometergyro.pb.gz"
GX_MAGNETOMETER_FILE = "magnetometer.pb.gz"
GX_EVENTS_FILE = "glassesevents.pb.gz"

# Field numbers from glassesdata.proto.
GX_TIMESTAMP_US = 1  # int64, first field of every sample and event message
GX_ACCELERATION_MPS2 = 2  # AccelerometerGyro, Vector3D
GX_GYRO_RADPS = 3  # AccelerometerGyro, Vector3D
GX_MAGNETIC_FIELD_UT = 2  # Magnetometer, Vector3D
GX_EVENT_COLLECTING_STARTED = 4  # GlassesEvent, member of the `event` oneof


def decode_vector3d(payload: bytes) -> list[float]:
    """Decode a Vector3D message: float x = 1, y = 2, z = 3."""
    vector = [0.0, 0.0, 0.0]
    for number, wire_type, value in pb_iter_fields(payload):
        if wire_type == PB_FIXED32 and 1 <= number <= 3:
            vector[number - 1] = struct.unpack("<f", value)[0]
    return vector


def read_gx_vectors(
    path: pathlib.Path, vector_fields: tuple[int, ...]
) -> tuple[np.ndarray, list[np.ndarray]]:
    """
    Read a Glasses X stream of timestamped Vector3D samples.

    Returns the timestamps as int64 microseconds and one (N, 3) array for each
    field number in *vector_fields*. The timestamps stay integers here because
    microseconds on the device clock lose precision as floating-point seconds.
    """
    times: list[int] = []
    vectors: list[list[list[float]]] = [[] for _ in vector_fields]
    try:
        for message in pb_iter_messages(path):
            timestamp = 0
            sample = [[0.0, 0.0, 0.0] for _ in vector_fields]
            for number, wire_type, value in pb_iter_fields(message):
                if number == GX_TIMESTAMP_US and wire_type == PB_VARINT:
                    timestamp = pb_int64(value)
                elif wire_type == PB_BYTES and number in vector_fields:
                    sample[vector_fields.index(number)] = decode_vector3d(value)
            times.append(timestamp)
            for collected, vector in zip(vectors, sample):
                collected.append(vector)
    except (OSError, EOFError, ValueError, OverflowError, zlib.error) as exc:
        raise SystemExit(
            f"cannot read {path}: {exc}. The recording may be corrupted or incomplete."
        ) from exc
    return (
        np.asarray(times, dtype=np.int64),
        [np.asarray(v, dtype=float).reshape(-1, 3) for v in vectors],
    )


def read_gx_collecting_started(path: pathlib.Path) -> int | None:
    """
    Return the time of the `collecting_started` event, in microseconds.

    The Glasses X application writes this event once, at the first saved scene
    video frame, so it is where the video timeline starts. Returns None if the
    file or the event is missing or the file cannot be read.
    """
    if not path.exists():
        return None
    try:
        for message in pb_iter_messages(path):
            timestamp = 0
            found = False
            for number, wire_type, value in pb_iter_fields(message):
                if number == GX_TIMESTAMP_US and wire_type == PB_VARINT:
                    timestamp = pb_int64(value)
                elif number == GX_EVENT_COLLECTING_STARTED:
                    found = True
            if found:
                return timestamp
    except (OSError, EOFError, ValueError, OverflowError, zlib.error):
        return None
    return None


def load_gx_imu(
    path: pathlib.Path, report=print, read_magnetometer: bool = True
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """
    Parse the IMU files of a Glasses X recording.

    *path* is the `accelerometergyro.pb.gz`; the magnetometer and event files
    are looked up beside it. Every AccelerometerGyro message carries one
    accelerometer and one gyroscope sample at 416 Hz, and `magnetometer.pb.gz`
    holds the magnetometer separately at 10 Hz.

    Units as written by the application: accelerometer m/s^2, gyroscope
    **radians/s**, magnetometer microtesla.

    Timestamps are microseconds on a monotonic device clock, not from the start
    of the recording. They are converted to seconds from the `collecting_started`
    event, which is the start of the scene video. The application starts the
    IMU slightly before the video, so the first few samples come out negative.

    With *read_magnetometer* false the magnetometer file is not opened and the
    magnetometer comes back empty, so a damaged magnetometer file does not stop
    a run that would ignore it anyway.

    Returns a dict of sensor name -> (times, (N, 3) vectors).
    """
    folder = path.parent
    imu_us, (acc, gyro) = read_gx_vectors(path, (GX_ACCELERATION_MPS2, GX_GYRO_RADPS))

    mag_path = folder / GX_MAGNETOMETER_FILE
    if read_magnetometer and mag_path.exists():
        mag_us, (mag,) = read_gx_vectors(mag_path, (GX_MAGNETIC_FIELD_UT,))
    else:
        mag_us, mag = np.empty(0, dtype=np.int64), np.empty((0, 3))

    origin_us = read_gx_collecting_started(folder / GX_EVENTS_FILE)
    if origin_us is None and len(imu_us):
        origin_us = int(imu_us[0])
        report(
            f"  note: no collecting_started event in {GX_EVENTS_FILE}; times "
            "are relative to the first IMU sample, not the start of the video"
        )
    origin_us = origin_us or 0

    # Subtract as integers, then convert: the difference is small enough to be
    # exact in floating point, the raw device-clock value is not.
    imu_times = (imu_us - origin_us) / 1e6
    mag_times = (mag_us - origin_us) / 1e6
    return {
        "accelerometer": (imu_times, acc),
        "gyroscope": (imu_times, gyro),
        "magnetometer": (mag_times, mag),
    }


# ============================ Recording folder ============================


def resolve_imu_path(target: pathlib.Path) -> pathlib.Path:
    """Accept either a recording folder or the accelerometergyro.pb.gz itself."""
    if target.is_dir():
        candidate = target / GX_IMU_FILE
        if not candidate.exists():
            hint = ""
            if (target / "imudata.gz").exists():
                hint = (
                    " This looks like a Tobii Pro Glasses 3 recording; use "
                    "g3-imu-euler for it."
                )
            raise SystemExit(
                f"no {GX_IMU_FILE} in {target}. A Glasses X recording folder "
                f"holds recording.json, {GX_IMU_FILE}, {GX_MAGNETOMETER_FILE}, "
                f"scenevideo.mp4 and more .pb.gz files.{hint}"
            )
        return candidate
    if not target.exists():
        raise SystemExit(f"no such file or folder: {target}")
    if target.name != GX_IMU_FILE:
        raise SystemExit(
            f"{target.name} is not the IMU file. Pass the recording folder, or "
            f"the path to {GX_IMU_FILE}."
        )
    return target


def read_recording_metadata(folder: pathlib.Path) -> dict:
    """Read recording.json next to the IMU file, if it is there. Optional."""
    manifest = folder / "recording.json"
    if not manifest.exists():
        return {}
    try:
        with open(manifest) as handle:
            metadata = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    return metadata if isinstance(metadata, dict) else {}


# ============================ Sensor preparation ============================


def apply_orientation(
    data: np.ndarray, orient_str: str = IMU_ORIENTATION
) -> np.ndarray:
    """
    Remap axes from HUCS to the frame the AHRS filter expects.

    Each character of *orient_str* selects a source column; uppercase keeps the
    sign, lowercase negates it. X -> col 0, Y -> col 1, Z -> col 2. The default
    "ZXY" maps HUCS [Left, Up, Forward] to AHRS [Forward, Left, Up].
    """
    columns = {"x": 0, "y": 1, "z": 2}

    def column(char: str) -> np.ndarray:
        index = columns[char.lower()]
        sign = 1.0 if char.isupper() else -1.0
        return sign * data[:, index]

    return np.column_stack([column(c) for c in orient_str])


def fit_hard_iron(mag: np.ndarray) -> tuple[np.ndarray, float, float, float]:
    """
    Least-squares sphere fit to estimate a constant magnetometer offset.

    A magnetometer reads m = h + R.b, where b is Earth's field (constant
    magnitude) and h is a fixed "hard iron" offset from magnetised material near
    the sensor. As the head rotates, R.b sweeps a sphere of radius |b| centred
    on h — so fitting a sphere recovers both.

    Expanding |m - h|^2 = r^2 gives 2.m.h + (r^2 - |h|^2) = |m|^2, which is
    linear in the four unknowns (h, r^2 - |h|^2).

    Returns (offset, radius, residual_std, spread).

    The fit is only determined when the samples cover the sphere in all three
    directions. Samples from rotation about a single axis lie on a flat circle,
    which fits spheres of any size: the solver then returns one of them, with a
    small residual and a plausible radius, and an offset that is wrong. The
    residual therefore says nothing about whether the fit can be trusted.
    *spread* does: it is the standard deviation of the samples along their
    narrowest direction, and the caller must not use the offset when it is
    below HARD_IRON_MIN_SPREAD_UT.
    """
    design = np.hstack([2.0 * mag, np.ones((len(mag), 1))])
    target = (mag**2).sum(axis=1)
    solution, *_ = np.linalg.lstsq(design, target, rcond=None)
    offset = solution[:3]
    radius = float(np.sqrt(max(solution[3] + (offset**2).sum(), 0.0)))
    residual_std = float(np.linalg.norm(mag - offset, axis=1).std())
    singular = np.linalg.svd(mag - mag.mean(axis=0), compute_uv=False)
    spread = float(singular[-1] / np.sqrt(len(mag)))
    return offset, radius, residual_std, spread


def estimate_gyro_bias(
    gyro: np.ndarray, acc: np.ndarray, rate_hz: float
) -> tuple[np.ndarray, float] | None:
    """
    Estimate the gyroscope's constant offset from the still parts of a recording.

    A gyroscope at rest should read zero. The Glasses X gyroscope is not
    calibrated and can read a few degrees/s instead, which a filter cannot
    tell apart from the head really turning. While the glasses are still the
    reading *is* the offset, so averaging it there measures it.

    The recording is cut into windows of STILL_WINDOW_S. A window is still when
    the gyroscope and the accelerometer are both steady within it and gravity
    does not move between its two halves. Steadiness is judged on the spread,
    not the mean, so the offset itself does not disqualify a window. The
    estimate is the median of the still windows' means.

    A rotation at a perfectly even rate about the vertical looks exactly like
    an offset in a single window. The estimate is therefore refused unless the
    still windows agree with each other, which they do not when only some of
    them are turning. A few stray windows are tolerated, but not a second group
    long enough to be an estimate of its own: with an even turn in one part of
    the recording and real stillness in another, nothing in the data says which
    of the two is the offset. A recording that turns evenly from start to end
    cannot be told from an offset at all; no real head or hand moves that
    evenly.

    Returns (offset in rad/s, seconds of still data used), or None when the
    recording has less than STILL_MIN_TOTAL_S of still data or its still
    windows disagree.
    """
    window = max(2, round(STILL_WINDOW_S * rate_hz))
    n_windows = len(gyro) // window
    if n_windows == 0:
        return None
    gyro_windows = gyro[: n_windows * window].reshape(n_windows, window, 3)
    acc_windows = acc[: n_windows * window].reshape(n_windows, window, 3)
    half = window // 2
    gravity_drift = np.abs(
        acc_windows[:, :half].mean(axis=1) - acc_windows[:, half:].mean(axis=1)
    ).max(axis=1)
    still = (
        (np.degrees(gyro_windows.std(axis=1)).max(axis=1) < STILL_GYRO_STD_DEG_S)
        & (acc_windows.std(axis=1).max(axis=1) < STILL_ACC_STD_MPS2)
        & (gravity_drift < STILL_ACC_DRIFT_MPS2)
    )
    if still.sum() * window / rate_hz < STILL_MIN_TOTAL_S:
        return None

    means = gyro_windows[still].mean(axis=1)
    distance = np.degrees(np.linalg.norm(means - np.median(means, axis=0), axis=1))
    agree = distance < STILL_AGREE_DEG_S
    if agree.mean() < STILL_AGREE_SHARE:
        return None
    if (~agree).sum() * window / rate_hz >= STILL_MIN_TOTAL_S:
        return None
    still_seconds = float(agree.sum() * window / rate_hz)
    if still_seconds < STILL_MIN_TOTAL_S:
        return None
    return np.median(means[agree], axis=0), still_seconds


def correct_gyro_bias(
    gyro: np.ndarray, acc: np.ndarray, rate_hz: float, mode: str, report=print
) -> np.ndarray:
    """
    Apply the --gyro-bias mode and report what was measured.

    With mode "auto" the estimated offset is subtracted from every sample. With
    "none" the data is left as recorded, but a large offset is still pointed
    out, because it explains a drifting yaw better than anything else can.
    """
    estimate = estimate_gyro_bias(gyro, acc, rate_hz)
    if estimate is None:
        if mode == "auto":
            report(
                "  gyroscope offset: not removed; the recording has less than "
                f"{STILL_MIN_TOTAL_S:.0f} s where the glasses are clearly still, "
                "or its still parts disagree with each other. Leave the glasses "
                "lying on a table for a few seconds during the recording."
            )
        return gyro
    offset, still_seconds = estimate
    offset_deg = np.degrees(offset)
    described = (
        f"[{offset_deg[0]:.2f}, {offset_deg[1]:.2f}, {offset_deg[2]:.2f}] deg/s "
        f"(measured over {still_seconds:.0f} s of still data)"
    )
    if mode == "auto":
        report(f"  gyroscope offset: removed {described}")
        return gyro - offset
    if np.linalg.norm(offset_deg) > GYRO_BIAS_NOTE_DEG_S:
        report(
            f"  note: the gyroscope reads {described} while still. Yaw will "
            "drift by that much; --gyro-bias auto removes it."
        )
    return gyro


def align_magnetometer(
    target_times: np.ndarray, mag_times: np.ndarray, mag: np.ndarray
) -> np.ndarray:
    """
    Interpolate the magnetometer onto the gyro/accel timeline.

    The magnetometer is sampled ~40x slower than the gyroscope, so this
    upsamples it linearly. Before the first and after the last magnetometer
    sample the nearest value is held; extrapolating the last segment would
    run away if the magnetometer stopped early.
    """
    interpolate = interp1d(
        mag_times,
        mag,
        axis=0,
        kind="linear",
        bounds_error=False,
        fill_value=(mag[0], mag[-1]),
    )
    return interpolate(target_times)


# ============================ Orientation ============================


def run_madgwick(
    gyro: np.ndarray,
    acc: np.ndarray,
    mag: np.ndarray | None,
    rate_hz: float,
    beta: float = MADGWICK_BETA,
) -> np.ndarray:
    """
    Run the Madgwick filter over remapped samples and return (N, 4) quaternions.

    With *mag*, this is MARG: the magnetometer gives an absolute heading, so yaw
    is referenced to magnetic north. Without it, the filter has only gravity to
    correct against, which observes roll and pitch but says nothing about yaw —
    so yaw becomes relative to the start of the recording and drifts with the
    gyroscope offset.

    The corrections are gentle: at this gain they can cancel a gyroscope offset
    of about 2 degrees/s and no more. A larger offset drags yaw, and with it
    roll and pitch, whether or not the magnetometer is used.
    """
    if mag is None:
        return Madgwick(gyr=gyro, acc=acc, frequency=rate_hz, beta=beta).Q
    return Madgwick(gyr=gyro, acc=acc, mag=mag, frequency=rate_hz, beta=beta).Q


def quaternion_rotation_matrices(quaternions: np.ndarray) -> np.ndarray:
    """(N, 4) quaternions -> (N, 3, 3) body-to-world rotation matrices."""
    w, x, y, z = quaternions.T
    return np.stack(
        [
            np.stack(
                [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)], -1
            ),
            np.stack(
                [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)], -1
            ),
            np.stack(
                [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)], -1
            ),
        ],
        -2,
    )


def tilt_error_vs_gravity(quaternions: np.ndarray, acc_remapped: np.ndarray) -> dict:
    """
    Measure how far the filter's attitude is from what gravity says.

    While the head is not accelerating, the accelerometer direction *is* the
    up-vector, so it can referee the filter. Rotating the filter's own idea of
    world-up into the body frame and taking the angle between the two gives a
    tilt error in degrees. It is independent of every Euler sign convention, and
    it is the only way to tell from the data alone whether the magnetometer is
    helping or hurting.

    Samples are restricted to those within 0.3 m/s^2 of 1 g, which excludes
    walking and head-turn transients where the accelerometer is not gravity.

    Returns {} if the recording has too few quiet samples to judge.
    """
    magnitude = np.linalg.norm(acc_remapped, axis=1)
    quiet = np.abs(magnitude - 9.81) < 0.3
    if quiet.sum() < 100:
        return {}

    up_in_body = quaternion_rotation_matrices(quaternions)[:, 2, :]
    measured_up = acc_remapped / magnitude[:, None]
    cosine = np.clip((up_in_body * measured_up).sum(axis=1), -1.0, 1.0)
    error = np.degrees(np.arccos(cosine))[quiet]
    return {
        "n_quiet": int(quiet.sum()),
        "n_total": int(len(quiet)),
        "mean": float(error.mean()),
        "median": float(np.median(error)),
        "p95": float(np.percentile(error, 95)),
    }


def quaternions_to_euler(quaternions: np.ndarray) -> np.ndarray:
    """
    Convert quaternions to Euler angles in degrees, in Tobii's sign convention.

    The angles are the yaw-pitch-roll (ZYX) decomposition of the body-to-world
    rotation: yaw about the vertical, then pitch about the head's own
    ear-to-ear axis, then roll about its own forward axis. Roll and pitch
    therefore describe the head relative to its own heading, so a nod reads as
    pitch whichever way the wearer is facing.

        col 0 = roll,  positive = left ear down
        col 1 = pitch, positive = looking down
        col 2 = yaw,   positive = turning left

    Yaw is unwrapped so it accumulates continuously instead of jumping at
    +/-180 degrees.
    """
    rotation = quaternion_rotation_matrices(quaternions)
    # Column 0 of a body-to-world matrix is the forward axis in world
    # coordinates; row 2 is world-up as seen from the head.
    roll = np.arctan2(-rotation[:, 2, 1], rotation[:, 2, 2])
    pitch = -np.arcsin(np.clip(rotation[:, 2, 0], -1.0, 1.0))
    yaw = np.unwrap(np.arctan2(rotation[:, 1, 0], rotation[:, 0, 0]))
    return np.degrees(np.column_stack([roll, pitch, yaw]))


def angular_velocity(
    euler: np.ndarray, rate_hz: float, smooth_ms: float = SMOOTH_MS
) -> np.ndarray:
    """
    Differentiate Euler angles into degrees/second, with a moving-average
    smoothing window expressed in milliseconds (see SMOOTH_MS).

    Roll wraps at +/-180 degrees. Each step is taken the short way round, so
    crossing the wrap does not show up as a 360 degree jump in the rate.
    """
    window = max(1, int(round(smooth_ms * 1e-3 * rate_hz)))
    delta = np.diff(euler, axis=0)
    delta = (delta + 180.0) % 360.0 - 180.0
    delta = np.vstack([np.zeros((1, 3)), delta])
    return uniform_filter1d(delta, size=window, axis=0) * rate_hz


# ============================ Orchestration ============================


def prepare_magnetometer(
    gyro_times: np.ndarray,
    mag_times: np.ndarray,
    mag: np.ndarray,
    use_magnetometer: bool,
    hard_iron: str,
    report=print,
) -> tuple[np.ndarray | None, str]:
    """
    Decide what the filter gets for a magnetometer, and say so.

    Returns (remapped magnetometer aligned to gyro_times, or None to run
    gyro+accelerometer only; a one-line description of what was done).
    """
    if not use_magnetometer:
        return None, "not used (gyro + accelerometer only; yaw is relative and drifts)"

    if len(mag) < 2:
        report(
            "  warning: no magnetometer samples in this recording; "
            "falling back to gyro + accelerometer"
        )
        return None, "absent (gyro + accelerometer only; yaw is relative and drifts)"

    field = float(np.linalg.norm(mag, axis=1).mean())
    report(f"  magnetometer: {len(mag)} samples, mean |B| = {field:.1f} uT")

    if hard_iron == "auto":
        offset, radius, residual, spread = fit_hard_iron(mag)
        if spread < HARD_IRON_MIN_SPREAD_UT:
            raise SystemExit(
                "--hard-iron auto: the magnetometer offset cannot be determined "
                "from this recording. That takes rotation about more than one "
                "axis, for example turning and also nodding or tilting; here "
                f"the samples spread only {spread:.1f} uT in their narrowest "
                f"direction and {HARD_IRON_MIN_SPREAD_UT:.0f} uT is needed. "
                "Use --no-mag, or leave out --hard-iron to use the magnetometer "
                "as recorded."
            )
        report(
            f"  hard-iron fit: offset {np.round(offset, 1)} uT, "
            f"field {radius:.1f} uT, residual sigma {residual:.1f} uT"
        )
        if not EARTH_FIELD_MIN_UT <= radius <= EARTH_FIELD_MAX_UT:
            report(
                f"  warning: fitted field {radius:.1f} uT is outside Earth's "
                f"{EARTH_FIELD_MIN_UT:.0f}-{EARTH_FIELD_MAX_UT:.0f} uT range; "
                "the recording may not rotate enough to constrain the fit"
            )
        mag_corrected = mag - offset
        note = f"hard-iron corrected, offset {np.round(offset, 1).tolist()} uT"
    else:
        if not EARTH_FIELD_MIN_UT <= field <= EARTH_FIELD_MAX_UT:
            report(
                f"  WARNING: mean |B| = {field:.1f} uT is far outside Earth's "
                f"{EARTH_FIELD_MIN_UT:.0f}-{EARTH_FIELD_MAX_UT:.0f} uT range. "
                "The magnetometer is uncalibrated, and yaw will be wrong. "
                "Re-run with --check to compare modes, --hard-iron auto to "
                "remove a constant offset, or --no-mag to ignore it."
            )
        mag_corrected = mag
        note = "raw, uncalibrated"

    aligned = align_magnetometer(gyro_times, mag_times, mag_corrected)
    return apply_orientation(aligned), note


def sample_rate(times: np.ndarray, report=print) -> float:
    """
    Sample rate in Hz from the timestamps, with a check that they are usable.

    The filter integrates with one fixed step, the median interval. That is
    right for an evenly sampled recording and wrong across a gap, so gaps are
    reported: rotation during a gap is lost and yaw is off by that much after
    it.
    """
    intervals = np.diff(times)
    if len(intervals) == 0 or np.median(intervals) <= 0:
        raise SystemExit("cannot determine the IMU sample rate from timestamps")
    median = float(np.median(intervals))
    if (intervals <= 0).any():
        report(
            f"  warning: {int((intervals <= 0).sum())} timestamp(s) do not "
            "increase; the samples are used in file order"
        )
    gaps = intervals > 3.0 * median
    if gaps.any():
        report(
            f"  warning: {int(gaps.sum())} gap(s) in the IMU data, the longest "
            f"{intervals.max():.3f} s; rotation during a gap is not counted"
        )
    return 1.0 / median


def compute_orientation(
    streams: dict[str, tuple[np.ndarray, np.ndarray]],
    use_magnetometer: bool = True,
    hard_iron: str = "none",
    smooth_ms: float = SMOOTH_MS,
    gyro_bias: str = "none",
    report=print,
) -> dict:
    """
    Raw IMU streams -> Euler angles and angular velocity.

    The steps: align the magnetometer onto the gyro/accel timeline, remap
    axes, Madgwick, Euler, smoothed derivative.
    """
    acc_times, acc = streams["accelerometer"]
    gyro_times, gyro = streams["gyroscope"]
    mag_times, mag = streams["magnetometer"]

    if len(gyro) == 0 or len(acc) == 0:
        raise SystemExit(
            "the recording has no gyroscope or accelerometer samples; "
            "orientation cannot be computed"
        )
    if len(acc_times) != len(gyro_times):
        raise SystemExit(
            f"accelerometer ({len(acc_times)}) and gyroscope ({len(gyro_times)}) "
            "sample counts differ; expected them to be co-timestamped"
        )

    # Drop negative timestamps: the short IMU pre-roll before the start of the
    # video. They have no place on the video timeline.
    keep = gyro_times >= 0
    n_dropped = int((~keep).sum())
    if n_dropped:
        report(f"  dropped {n_dropped} sample(s) with negative timestamps")
    gyro_times = gyro_times[keep]
    gyro = gyro[keep]
    acc = acc[keep]

    rate_hz = sample_rate(gyro_times, report)

    report(f"  samples:     {len(gyro_times)}")
    report(f"  sample rate: {rate_hz:.2f} Hz")
    report(f"  duration:    {gyro_times[-1] - gyro_times[0]:.2f} s")

    gyro = correct_gyro_bias(gyro, acc, rate_hz, gyro_bias, report)

    mag_for_filter, mag_note = prepare_magnetometer(
        gyro_times, mag_times, mag, use_magnetometer, hard_iron, report
    )
    report(f"  magnetometer: {mag_note}")

    acc_remapped = apply_orientation(acc)
    quaternions = run_madgwick(
        apply_orientation(gyro),
        acc_remapped,
        mag_for_filter,
        rate_hz,
    )
    euler = quaternions_to_euler(quaternions)
    velocity = angular_velocity(euler, rate_hz, smooth_ms)

    tilt = tilt_error_vs_gravity(quaternions, acc_remapped)
    if tilt:
        report(
            f"  tilt error vs gravity: {tilt['mean']:.2f} deg mean "
            f"({tilt['median']:.2f} median) over {tilt['n_quiet']} "
            "low-acceleration samples"
        )
        if tilt["mean"] > 10.0:
            report(
                "  warning: that is a large disagreement with gravity. Run with "
                "--check to compare magnetometer modes on this recording."
            )

    return {
        "times": gyro_times,
        "euler": euler,
        "angular_velocity": velocity,
        "rate_hz": rate_hz,
        "magnetometer": mag_note,
        "tilt_error": tilt,
    }


# ============================ Output ============================


def compare_magnetometer_modes(
    streams: dict[str, tuple[np.ndarray, np.ndarray]],
    gyro_bias: str = "none",
) -> None:
    """
    Run all three magnetometer modes and score each against gravity.

    Whether the magnetometer helps is a property of the environment, not of the
    glasses: indoors, steel shelving and motors distort the local field, and a
    distorted field drags the filter's attitude away from gravity. That shows up
    here as a larger tilt error. Use the winner for the real run.
    """
    _, acc = streams["accelerometer"]
    gyro_times, gyro = streams["gyroscope"]
    mag_times, mag = streams["magnetometer"]

    keep = gyro_times >= 0
    gyro_times, gyro, acc = gyro_times[keep], gyro[keep], acc[keep]
    rate_hz = sample_rate(gyro_times)
    gyro = correct_gyro_bias(gyro, acc, rate_hz, gyro_bias)
    gyro_remapped = apply_orientation(gyro)
    acc_remapped = apply_orientation(acc)

    candidates: list[tuple[str, np.ndarray | None]] = [("--no-mag", None)]
    if len(mag) >= 2:
        candidates.append(
            (
                "default (raw mag)",
                apply_orientation(align_magnetometer(gyro_times, mag_times, mag)),
            )
        )
        offset, radius, residual, spread = fit_hard_iron(mag)
        if spread < HARD_IRON_MIN_SPREAD_UT:
            print(
                "  --hard-iron auto is left out: the magnetometer offset cannot "
                "be determined from this recording.\n"
                "  That takes rotation about more than one axis; the samples "
                f"spread only {spread:.1f} uT in their\n"
                f"  narrowest direction and {HARD_IRON_MIN_SPREAD_UT:.0f} uT is "
                "needed."
            )
        else:
            candidates.append(
                (
                    "--hard-iron auto",
                    apply_orientation(
                        align_magnetometer(gyro_times, mag_times, mag - offset)
                    ),
                )
            )
            print(
                f"  hard-iron fit: offset {np.round(offset, 1)} uT, "
                f"field {radius:.1f} uT, residual sigma {residual:.1f} uT"
            )

    print("\n=== magnetometer mode comparison ===")
    print("Tilt error is the angle between the filter's attitude and measured")
    print("gravity, over the samples where the head is not accelerating.")
    print("Lower is better; it scores roll and pitch, not yaw.\n")
    print(f"  {'mode':<20} {'mean':>8} {'median':>8} {'p95':>8}   (degrees)")

    scores: list[tuple[float, str]] = []
    for name, mag_input in candidates:
        quaternions = run_madgwick(gyro_remapped, acc_remapped, mag_input, rate_hz)
        stats = tilt_error_vs_gravity(quaternions, acc_remapped)
        if not stats:
            print(f"  {name:<20} too few low-acceleration samples to judge")
            continue
        print(
            f"  {name:<20} {stats['mean']:8.2f} {stats['median']:8.2f} {stats['p95']:8.2f}"
        )
        scores.append((stats["mean"], name))

    if len(scores) < 2:
        return
    scores.sort()
    best_score, best_name = scores[0]
    # The winner has to beat the runner-up, not just the worst mode: two modes
    # that score alike are not told apart by a third that scores badly.
    tied = [name for score, name in scores if score - best_score < CHECK_MARGIN_DEG]
    worse = [name for _, name in scores if name not in tied]
    if len(tied) == len(scores):
        print(
            f"\n  no clear difference: the modes are within "
            f"{CHECK_MARGIN_DEG:.0f} degree of each other.\n"
            "  This check scores roll and pitch only, so it cannot choose\n"
            "  between them here."
        )
    elif len(tied) > 1:
        print(
            f"\n  no clear winner: {' and '.join(tied)} are within "
            f"{CHECK_MARGIN_DEG:.0f} degree of each other.\n"
            f"  Clearly worse on this recording: {' and '.join(worse)}.\n"
            "  This check scores roll and pitch only, so it cannot choose\n"
            "  between the modes that score alike."
        )
    else:
        print(f"\n  best on this recording: {best_name} ({best_score:.2f} deg mean)")
        if best_name == "--no-mag":
            print(
                "  The magnetometer is making the attitude worse, not better.\n"
                "  Its values are not calibrated, and indoors steel and motors\n"
                "  distort the local field. Roll and pitch stay absolute\n"
                "  without it; only yaw becomes relative to the recording\n"
                "  start, and drifts with the gyroscope offset."
            )


# Decimal places for JSON values. Six is a micro-degree, which is orders of
# magnitude finer than the filter's own accuracy (a few degrees), so nothing
# real is lost — but writing full float repr instead doubles the file size.
JSON_DECIMALS = 6


def write_json_stream(prefix: pathlib.Path, result: dict) -> pathlib.Path:
    """
    Write newline-delimited JSON: one flat object per IMU sample.

    Tobii's cloud streams nest the values under a "payload" key and split
    orientation and angular velocity into separate streams. Neither is done
    here — every value sits at the top level of one object, so a reader needs no
    unwrapping step:

        {"stream_time_s": 0.005992, "roll_deg": 1.495183, ...,
         "roll_deg_s": 2.314005, ...}
    """
    path = (
        prefix if prefix.suffix == ".json" else prefix.with_name(prefix.name + ".json")
    )
    keys = (
        "roll_deg",
        "pitch_deg",
        "yaw_deg",
        "roll_deg_s",
        "pitch_deg_s",
        "yaw_deg_s",
    )
    with open(path, "w") as handle:
        for time_s, euler, velocity in zip(
            result["times"], result["euler"], result["angular_velocity"]
        ):
            record = {"stream_time_s": round(float(time_s), JSON_DECIMALS)}
            for key, value in zip(keys, (*euler, *velocity)):
                record[key] = round(float(value), JSON_DECIMALS)
            handle.write(json.dumps(record) + "\n")
    return path


def summarise(result: dict) -> None:
    euler = result["euler"]
    velocity = result["angular_velocity"]
    print("\n=== orientation ===")
    for index, (name, unit) in enumerate(
        [("roll", "deg"), ("pitch", "deg"), ("yaw", "deg")]
    ):
        column = euler[:, index]
        print(
            f"  {name:<5} {unit}: "
            f"min {column.min():9.2f}  max {column.max():9.2f}  "
            f"mean {column.mean():9.2f}"
        )
    speed = np.linalg.norm(velocity, axis=1)
    print(
        f"  angular speed deg/s: median {np.median(speed):.2f}  "
        f"p95 {np.percentile(speed, 95):.2f}  max {speed.max():.2f}"
    )


# ============================ CLI ============================


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compute head orientation (roll/pitch/yaw) from a raw Tobii "
            "Glasses X recording."
        ),
        epilog=(
            "The magnetometer sets absolute heading. If the mean field strength "
            "is far from Earth's 25-65 uT the sensor is uncalibrated: use "
            "--hard-iron auto to estimate and remove the offset, or --no-mag "
            "for relative yaw that drifts but is not distorted."
        ),
    )
    parser.add_argument(
        "recording",
        type=pathlib.Path,
        help="Glasses X recording folder, or a path to accelerometergyro.pb.gz "
        "directly",
    )
    parser.add_argument(
        "--out",
        type=pathlib.Path,
        help="output path prefix (default: <recording>/head_orientation)",
    )
    parser.add_argument(
        "--no-mag",
        action="store_true",
        help="ignore the magnetometer: roll/pitch stay absolute, yaw becomes "
        "relative to the recording start and drifts with gyro bias",
    )
    parser.add_argument(
        "--hard-iron",
        choices=["none", "auto"],
        default="none",
        help="magnetometer offset correction. 'none' (default) uses the "
        "magnetometer as recorded; 'auto' fits a sphere to estimate and remove a "
        "constant offset, which is needed when the sensor is uncalibrated",
    )
    parser.add_argument(
        "--gyro-bias",
        choices=["none", "auto"],
        default="none",
        help="gyroscope offset correction. 'none' (default) uses the gyroscope "
        "as recorded; 'auto' measures what it reads while the glasses are still "
        "and subtracts that, which stops yaw from drifting when the sensor is "
        "uncalibrated",
    )
    parser.add_argument(
        "--smooth-ms",
        type=float,
        default=SMOOTH_MS,
        help=f"angular-velocity smoothing window in ms (default {SMOOTH_MS:.0f})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="score every magnetometer mode against measured gravity and exit "
        "without writing output; run this first to see which mode suits the "
        "recording environment",
    )
    args = parser.parse_args(argv)

    imu_path = resolve_imu_path(args.recording)
    folder = imu_path.parent

    metadata = read_recording_metadata(folder)
    if metadata:
        duration = metadata.get("duration")
        length = f"{duration:.1f} s" if isinstance(duration, (int, float)) else "? s"
        print(
            f"recording: {metadata.get('name') or '?'} "
            f"({length}, created {metadata.get('created') or '?'})"
        )
    print(f"reading {imu_path}")

    # --no-mag does not need the magnetometer file, so it is not read: the
    # accelerometer and gyroscope are usable even when that file is damaged.
    streams = load_gx_imu(imu_path, read_magnetometer=args.check or not args.no_mag)

    if args.check:
        compare_magnetometer_modes(streams, gyro_bias=args.gyro_bias)
        return 0

    result = compute_orientation(
        streams,
        use_magnetometer=not args.no_mag,
        hard_iron=args.hard_iron,
        smooth_ms=args.smooth_ms,
        gyro_bias=args.gyro_bias,
    )

    prefix = args.out or (folder / "head_orientation")
    prefix.parent.mkdir(parents=True, exist_ok=True)
    output_path = write_json_stream(prefix, result)

    summarise(result)
    print(f"\nwrote: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
