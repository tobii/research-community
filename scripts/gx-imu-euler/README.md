# Head orientation from a raw Glasses X recording

Turns the IMU data in a Tobii Glasses X recording folder into head orientation —
roll, pitch, yaw, and angular velocity — using a Madgwick AHRS filter. It reads the
recorded files directly, so no upload or normalization step is involved.

This is the Glasses X counterpart of [g3-imu-euler](../g3-imu-euler), which does
the same for Tobii Pro Glasses 3 recordings. The filter, the options and the
output format are the same; only the input files differ.

## Install and run

```bash
pip install numpy scipy ahrs

# see which magnetometer mode suits the recording (start here)
python gx_imu_euler.py /path/to/recording --check

# then compute
python gx_imu_euler.py /path/to/recording --no-mag --gyro-bias auto
```

The input is a recording folder (the one holding `recording.json`), or a path to
`accelerometergyro.pb.gz` directly. Output goes beside the recording as
`head_orientation.json`, or wherever `--out` points.

| Option | Effect |
| :-- | :-- |
| `--check` | Score every magnetometer mode against gravity, write nothing |
| `--no-mag` | Ignore the magnetometer — see [Magnetometer](#the-magnetometer) |
| `--hard-iron auto` | Estimate and remove a constant magnetometer offset |
| `--gyro-bias auto` | Measure and remove the gyroscope offset — see [Gyroscope offset](#the-gyroscope-offset) |
| `--out PREFIX` | Output path prefix |
| `--smooth-ms MS` | Angular-velocity smoothing window, default 250 ms |

## Input format

The Glasses X application saves a recording folder on the device when it uses
**Local control**. These are the files used here; only the first is required:

| File | Contents |
| :-- | :-- |
| `accelerometergyro.pb.gz` | Accelerometer and gyroscope samples — **the input to this script** |
| `magnetometer.pb.gz` | Magnetometer samples (optional; without it the script runs as with `--no-mag`) |
| `glassesevents.pb.gz` | Recording events; gives the start of the video (optional) |
| `recording.json` | Metadata: name, duration, created time (optional) |
| `glassesdata.proto` | Schema for the `.pb.gz` files |

Each `.pb.gz` file is a gzip-compressed sequence of protobuf messages, each
preceded by its byte length as a varint (the standard *delimited* format). The
script decodes them itself with a small reader that uses only the Python
standard library, so you do not need `protoc`, the `protobuf` package or
generated bindings. The reader is the "Protobuf reader" section of
`gx_imu_euler.py` and can be copied to read the other `.pb.gz` files.

| Sensor | Rate | Units as written | Notes |
| :-- | :-- | :-- | :-- |
| accelerometer | 416 Hz | m/s² | In the same message as the gyroscope |
| gyroscope | 416 Hz | radians/s | |
| magnetometer | 10 Hz | µT | Separate file, interpolated onto the gyro timeline |

Rates are the configured values. The script derives the true rate from the
timestamps.

`timestamp_us` is integer microseconds on a monotonic device clock, not from the
start of the recording. The script subtracts the time of the
`collecting_started` event, which the application writes at the first saved
scene video frame, so `stream_time_s` in the output is the time in
`scenevideo.mp4`. The IMU starts a fraction of a second before the video; those
first samples have negative times and are dropped. If the event is missing,
times are relative to the first IMU sample instead, and the script says so.

## Output format

Newline-delimited JSON: one flat object per IMU sample, every value at the top
level.

```json
{"stream_time_s": 0.00016, "roll_deg": 10.535659, "pitch_deg": 35.54697, "yaw_deg": 6.171125, "roll_deg_s": 3.729049, "pitch_deg_s": 3.853298, "yaw_deg_s": 0.517912}
```

| Field | Meaning |
| :-- | :-- |
| `stream_time_s` | Seconds from the start of the scene video |
| `roll_deg`, `pitch_deg`, `yaw_deg` | Orientation, degrees |
| `roll_deg_s`, `pitch_deg_s`, `yaw_deg_s` | Rate of change, degrees/second |

Values are rounded to six decimals — a micro-degree, far below the filter's own
accuracy of a few degrees.

```python
import pandas as pd
df = pd.read_json("head_orientation.json", lines=True)   # ready to use, no unwrapping
```

## Conventions

**Coordinate system.** Glasses X writes all three IMU sensors in the coordinate
system of 3D gaze, right-handed, `X = Left, Y = Up, Z = Forward`. With the head
upright and still the accelerometer reads gravity on +Y, about
`[0, 9.8, 0] m/s²`.

The sensor may sit at a fixed angle to the wearer's head, so pitch and roll may
not read exactly zero when the head is upright. Changes in the angles are
unaffected. If you need angles relative to upright, subtract the values the
recording shows while the wearer looks straight ahead.

**Euler angles**, after the sign convention Tobii applies:

| Angle | Positive means | Range |
| :-- | :-- | :-- |
| `roll` | Left ear down | ±180° |
| `pitch` | Looking **down** | ±90° |
| `yaw` | Turning **left** | unwrapped, accumulates past ±180° |

The angles are applied in the order yaw, pitch, roll, each about the head's own
axis. Roll and pitch therefore describe the head relative to its own heading: a
nod reads as pitch whichever way the wearer is facing.

Yaw is unwrapped rather than wrapped, so a full turn reads 360° instead of
jumping back to 0.

Where yaw is zero depends on the magnetometer. With it, yaw is 0 when the wearer
faces magnetic north and grows as they turn left, toward west; a compass heading
is `(-yaw) mod 360`. Without it, yaw is 0 at the start of the recording.

**Angular velocity** is the frame-to-frame Euler difference, moving-average
smoothed over 250 ms by default and scaled to degrees/second.

## The magnetometer

An AHRS filter fuses three sensors. The gyroscope integrates rotation, the
accelerometer corrects tilt against gravity, and the magnetometer corrects
heading against magnetic north. Drop the magnetometer and **roll and pitch stay
absolute**, because gravity still observes them; only yaw becomes relative to
the recording start, and drifts with the
[gyroscope offset](#the-gyroscope-offset).

The magnetometer does not make up for that offset. The filter's corrections are
gentle and can cancel about 2 degrees/s; a larger offset drags yaw, roll and
pitch in every mode. Deal with the gyroscope offset first.

That trade is often worth making. The magnetometer values are not calibrated and
include offsets of tens of µT from the glasses themselves, and indoors steel
and motors distort the local field in a way that varies from place to place, so
it cannot be calibrated away with a fixed offset.

Run `--check` first: it runs all three modes (`--no-mag`, the raw magnetometer,
and `--hard-iron auto`) and scores each against gravity, over the samples where
the head is not accelerating. Lower is better. It scores roll and pitch only; it
cannot score yaw, because nothing in the recording observes absolute heading
except the magnetometer being tested. It names a winner only when one mode
beats the next best by more than a degree. Modes that score within a degree of
each other are not told apart: the magnetometer is then not disturbing roll and
pitch, and the check has nothing to say about yaw. Add `--gyro-bias auto` to
compare the modes with the gyroscope offset removed.

`--hard-iron auto` estimates the magnetometer offset from the recording itself,
and that only works when the head rotates about more than one axis, for example
turning and also nodding or tilting. Turning left and right alone does not
determine the offset. The script measures whether the recording has enough
rotation; when it does not, `--hard-iron auto` stops with a message and
`--check` leaves that mode out.

## The gyroscope offset

A gyroscope at rest should read zero. The Glasses X gyroscope is not calibrated
and can read a few degrees/s while the glasses are perfectly still. The filter
cannot tell that apart from the head really turning, so yaw drifts by that
amount every second, and roll and pitch are pulled off as the filter tries to
reconcile the false rotation with gravity.

`--gyro-bias auto` measures the offset and subtracts it. It looks for stretches
where both the gyroscope and the accelerometer are steady, takes what the
gyroscope reads there as the offset, and prints the value it removed:

```
gyroscope offset: removed [1.82, -2.41, 0.37] deg/s (measured over 18 s of still data)
```

It needs at least two seconds in which the glasses do not move. A head is rarely
that still, so the reliable way is to **leave the glasses lying on a table for a
few seconds during the recording**, at the start or the end. If no still stretch
is found, nothing is removed and the script says so. The same happens when the
still stretches disagree with each other, for example when part of the
recording is a slow, even turn: the script then cannot tell which stretch shows
the offset.

The option is off by default, so the default output uses the sensor data exactly
as recorded. Without it the script still measures the offset when it can, and
prints a note if it is larger than 1 degree/s.

The [g3-imu-euler README](../g3-imu-euler/README.md)
has a worked example and a longer explanation.
