"""Computes the blur score of every saved color frame of a rear RGBD Scanner recording (.tar, any format the reader reads), from its exposure, its camera poses and its depth, and reports the frames exposed longer than the exposure cap recorded with them (format 1.7.0 on).

The blur score of saved frame k is t * fx * (omega + v / Z) px: t its exposure_duration_s, fx its color fx, Z its same-instant depth map's distance as the app measures it from 1.7.0 on (`blur_depth`): the median of its readings (finite and > 0, in metres) whose confidence is high (level 2), held within the region map's depth range [min_depth_m, max_depth_m] (the recording's settings from 1.7.0, else 1.7.0's defaults 0.3 and 4.0 m), and the range's far end when no reading is high-confidence, since in sunlight the LiDAR returns near-zero low-confidence depth that would make every frame look hopelessly blurred; a recording without confidence maps (front) takes the median of all its readings. omega = theta / dt the rotation angle between the poses of saved frames k - 1 and k over the time between them, and v = |p_k - p_(k-1)| / dt the distance between their camera positions over that time. Recordings before 1.7.0 have no gyro samples, so both omega and v come from consecutive saved poses here, for every recording alike; saved frames are not evenly spaced from 1.7.0 on, so dt is always the frames' own timestamps' difference. The first saved frame, and a frame without a same-instant depth map (or, without confidence maps, one without a reading) or without intrinsics, has no blur score.

Usage: python tools/blur_scores.py <recording.tar> [--out scores.csv]; the per-frame CSV goes to --out or stdout, the summary and the frames over their cap to stderr.
"""

import argparse
import csv
import sys
from pathlib import Path
from typing import Dict, List, Optional, TextIO, Tuple

import numpy as np

from rgbd_recording import Recording, valid

COLUMNS = ["index", "timestamp", "exposure_duration_s", "fx", "omega_rad_s", "v_m_per_s", "median_depth_m", "blur_score_px"]
# The task's blur limit, for recordings that record none.
DEFAULT_BLUR_LIMIT_PX = 3.0
# The region map's depth range, in metres, for recordings that record none: 1.7.0's defaults.
DEFAULT_DEPTH_RANGE_M = (0.3, 4.0)
# ARKit's ARConfidenceLevel.high.
HIGH_CONFIDENCE = 2
# An exposure exceeds its cap only when it is longer by more than this.
EXPOSURE_CAP_TOL_S = 1e-6


def rotation_angle(a: np.ndarray, b: np.ndarray) -> float:
    """The angle, in radians, of the rotation between two 3 x 3 rotation matrices: atan2(|vee(R - R^T)| / 2, (trace(R) - 1) / 2) with R = a^T b, which stays accurate near 0 where arccos((trace(R) - 1) / 2) loses about 4e-4 rad to Float32 poses."""
    def _validate_inputs() -> None:
        assert a.shape == b.shape == (3, 3), (a.shape, b.shape)

    _validate_inputs()

    r = a.T @ b
    skew = r - r.T
    vee = np.array([skew[2, 1], skew[0, 2], skew[1, 0]])
    return float(np.arctan2(np.linalg.norm(vee) / 2, (np.trace(r) - 1) / 2))


def blur_depth(depth: np.ndarray, confidence: Optional[np.ndarray], depth_range: Tuple[float, float]) -> Optional[float]:
    """Z of the blur score, in metres: with a confidence map, the median of the readings with high confidence held within depth_range, or the range's far end when none is high; without one, the median of the readings, or None when there is none."""
    def _validate_inputs() -> None:
        assert confidence is None or confidence.shape == depth.shape, (None if confidence is None else confidence.shape, depth.shape)
        assert 0 < depth_range[0] < depth_range[1], depth_range

    _validate_inputs()

    if confidence is None:
        values = depth[valid(depth)].astype(np.float64)
        return float(np.median(values)) if values.size else None
    values = depth[valid(depth) & (confidence == HIGH_CONFIDENCE)].astype(np.float64)
    return float(np.clip(np.median(values), *depth_range)) if values.size else float(depth_range[1])


def blur_scores(rec: Recording) -> List[Dict[str, Optional[float]]]:
    """Each saved color frame of a rear recording with its COLUMNS values, None where a value cannot be computed."""
    def _validate_inputs() -> None:
        assert rec.camera == "rear", f"{rec.path} is a {rec.camera} recording; blur scores need the rear's camera poses"

    _validate_inputs()

    depth_of = {int(c["index"]): int(d["index"]) for c, d in rec.pairs() if c["index"] != "-1"}
    depth_range = (rec.settings["min_depth_m"], rec.settings["max_depth_m"]) if rec.settings else DEFAULT_DEPTH_RANGE_M
    scores = []
    previous = None
    for row in rec.colors:
        index, timestamp = int(row["index"]), float(row["timestamp"])
        pose = rec.world_from_camera(row)
        t = float(row["exposure_duration_s"])
        fx = float(row["fx"]) if row["fx"] else None
        z = blur_depth(rec.depth[depth_of[index]], None if rec.confidence is None else rec.confidence[depth_of[index]], depth_range) if index in depth_of else None
        omega = v = None
        if previous is not None:
            dt = timestamp - previous[0]
            assert dt > 0, (index, timestamp, previous[0])
            omega = rotation_angle(previous[1][:3, :3], pose[:3, :3]) / dt
            v = float(np.linalg.norm(pose[:3, 3] - previous[1][:3, 3])) / dt
        score = None if None in (fx, z, omega, v) else t * fx * (omega + v / z)
        scores.append({"index": index, "timestamp": timestamp, "exposure_duration_s": t, "fx": fx, "omega_rad_s": omega, "v_m_per_s": v, "median_depth_m": z, "blur_score_px": score})
        previous = (timestamp, pose)
    return scores


def over_cap(rec: Recording) -> List[Dict[str, float]]:
    """The saved frames of a recording that records each frame's exposure cap (format 1.7.0 rear) whose exposure is longer than that cap by more than EXPOSURE_CAP_TOL_S, each its index, timestamp, exposure and cap; empty for one that records none."""
    if not rec.colors or "exposure_cap_s" not in rec.colors[0]:
        return []
    return [{"index": int(r["index"]), "timestamp": float(r["timestamp"]), "exposure_duration_s": float(r["exposure_duration_s"]), "exposure_cap_s": float(r["exposure_cap_s"])} for r in rec.colors if float(r["exposure_duration_s"]) > float(r["exposure_cap_s"]) + EXPOSURE_CAP_TOL_S]


def write_csv(scores: List[Dict[str, Optional[float]]], out: TextIO) -> None:
    """Writes the scores as CSV with COLUMNS, an empty cell for a value that cannot be computed."""
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for score in scores:
        writer.writerow({k: "" if score[k] is None else score[k] for k in COLUMNS})


def summarize(rec: Recording, scores: List[Dict[str, Optional[float]]], exceeding: List[Dict[str, float]], out: TextIO) -> None:
    """Writes how the blur scores are distributed against the recorded blur limit, or DEFAULT_BLUR_LIMIT_PX, and, for a recording that records its caps, the frames exposed longer than their cap."""
    limit = rec.settings["blur_limit_px"] if rec.settings is not None else DEFAULT_BLUR_LIMIT_PX
    known = np.array([s["blur_score_px"] for s in scores if s["blur_score_px"] is not None])
    print(f"{rec.scan_id} (format {rec.format_version}): {len(scores)} saved frames, {known.size} with a blur score", file=out)
    if known.size:
        print("blur score px: min {:.2f} p25 {:.2f} median {:.2f} p75 {:.2f} p95 {:.2f} max {:.2f}".format(known.min(), *np.percentile(known, [25, 50, 75, 95]), known.max()), file=out)
        print(f"above the {limit} px blur limit: {int((known > limit).sum())} frames ({(known > limit).mean() * 100:.1f}%)", file=out)
    if rec.colors and "exposure_cap_s" in rec.colors[0]:
        print(f"frames exposed longer than their recorded cap: {len(exceeding)}", file=out)
        for f in exceeding:
            print(f"  frame {f['index']} at {f['timestamp']:.6f} s: exposure {f['exposure_duration_s'] * 1e3:.3f} ms, cap {f['exposure_cap_s'] * 1e3:.3f} ms", file=out)
    else:
        print("the recording records no exposure cap", file=out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tar", type=Path)
    parser.add_argument("--out", type=Path, help="where to write the per-frame CSV; stdout when omitted")
    args = parser.parse_args()
    rec = Recording(args.tar)
    if rec.camera != "rear":
        sys.exit(f"{args.tar} is a {rec.camera} recording; blur scores need the rear's camera poses")
    scores = blur_scores(rec)
    if args.out is None:
        write_csv(scores, sys.stdout)
    else:
        with open(args.out, "w", newline="") as f:
            write_csv(scores, f)
    summarize(rec, scores, over_cap(rec), sys.stderr)


if __name__ == "__main__":
    main()
