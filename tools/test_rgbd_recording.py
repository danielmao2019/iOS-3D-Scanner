"""Tests the tools on tiny synthetic front and rear recordings laid out exactly as their format says, format 1.4.8 and 1.4.7 tars and 1.5.0.2 and 1.5.0.3 tars encoded as the app encodes them: the reader's rows, its frames memory-mapped in place inside the tar, the rear poses and the YCbCr to BGR conversion against values worked out by hand, a 1.4.8 recording's intrinsics, distortions, depth-to-color transforms, recorded checksums and Float16 depth, that it still reads a "1.4.0" tar, whose color.csv lacks the three columns 1.4.3 added, and that it rejects a tar that is not laid out as its format says; decode_recording's output files; that inspect_recording runs on both formats with every check passing but the two edge alignments, which need real images, and fails a 1.4.8 recording whose checksum or distortion runs are wrong; inspect_recording's spatial alignment on a larger synthetic rear tar whose color and depth show the same rectangles, through the recorded intrinsics, through deliberately wrong ones, and with its depth's near rectangles fattened; a 1.5.0.2 recording's frames decoded to exactly the frames the app encoded, inspect_recording's lossless check passing on it and failing on a wrong raw SHA-256, and the reader rejecting compressed sizes that do not sum to their member; a 1.5.0.3 recording, its frame members' SHA-256s not recorded, read and inspected as 1.5.0.2; and server/receive.py storing a recording uploaded in segments under the phone's key into the data root each request names, as one tar named by its manifest's scan_id, its segments joined, and refusing a missing or bad data root, and answering whether a recording is stored and which recordings the data root holds; a 1.7.0 front recording read as 1.6.0's, and a 1.7.0 rear one's active scanning (each saved frame's blur score, ISO, motion, median depth, exposure cap and torch, the rejected windows with their poses, the motion samples, the settings and the counts) read, inspected and refused when laid out otherwise, inspect_recording failing a saved frame above the blur limit and counts that disagree; and blur_scores' omega, v, Z (the median of the high-confidence readings, held within the depth range, the far end when none is high) and blur score against the poses' rotation worked out with cv2.Rodrigues, a frame without same-instant depth left without a score, and the frames exposed longer than their recorded cap.

Usage, from the repository's root: python -m pytest tools/test_rgbd_recording.py
"""

import contextlib
import hashlib
import http.client
import io
import json
import tarfile
import threading
import time
import zlib
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

import cv2
import numpy as np
import pytest

from decode_recording import decode
from blur_scores import blur_depth, blur_scores, over_cap
from inspect_recording import inspect, spatial_alignment
from rgbd_recording import ACTIVE_SCANNING_KEYS, COLOR_KEYS, DEPTH_HEADERS, DEPTH_KEYS, INTRINSICS, YCBCR_MATRICES, Recording, app_version, color_header
from server.receive import make_handler

COLOR_WIDTH, COLOR_HEIGHT = 8, 6
DEPTH_WIDTH, DEPTH_HEIGHT = 4, 3
# The front calibration's reference dimensions, so its depth scale (1/4) differs from the rear's color-to-depth scale (1/2).
REFERENCE_WIDTH, REFERENCE_HEIGHT = 16, 12
# Five capture instants at 30 fps, each with a color row and a depth row; color row 2 and depth row 3 are dropped, so each stream delivers FRAMES frames.
TIMES = [f"{100 + i / 30:.9f}" for i in range(5)]
COLOR_DROPPED = {2: "writer_busy"}
DEPTH_DROPPED = {"front": {3: "late_data"}, "rear": {3: "no_scene_depth"}}
FRAMES = 4
# The synthetic tars are app v1.4.7's, which stores format_version "4.7".
PATCH = 7
ALIGNMENT_CHECK = "depth aligns best with its same-instant color frame"
SPATIAL_ALIGNMENT_CHECK = "depth edges land on the same-instant color frame's edges through the two frames' intrinsics: median residual scale within 0.005 of 1 and median shifts within 0.15 depth px, over at least 10 frames"
SHA256_CHECK = "each frame member's size and SHA-256, read from inside the tar, are those its frames metadata records"
SIZE_CHECK = "each frame member's size, read from inside the tar, is the one its frames metadata records"
DISTORTION_CHECK = "every color and depth frame has a distortion and every depth frame a depth_to_color, the runs covering each frame exactly once"
LOSSLESS_CHECK = "every frame decodes losslessly: each decoded color frame, depth map and confidence map has the SHA-256 the app took of its bytes before encoding them"
BLUR_LIMIT_CHECK = "every saved frame has normal tracking and a blur score within the recorded blur limit"
FRAME_COUNTS_CHECK = "scan_metadata.json's frame_counts are the saved frames and the rejected windows by reason"
# A 1.7.0 rear recording's settings, the task's defaults; its saved frames' ISO (frame 1 without one), blur score and exposure cap (frame 2's 1/250 s, shorter than the synthetic 1/120 s exposure); its rejected windows, 1/60 s after instants 1 and 3; and its motion samples at 100 Hz over the frames.
SETTINGS = {"exposure_caps_s": [1 / 250, 1 / 125, 1 / 60], "iso_step_longer_above": 1600, "iso_step_shorter_below": 640, "iso_hold_s": 1.0, "blur_limit_px": 3.0, "voxel_size_m": 0.1, "min_depth_m": 0.3, "max_depth_m": 4.0, "good_voxel_saved_frames": 3}
ACTIVE_ISO = [400, None, 800, 1600]
ACTIVE_BLUR = [0.5, 1.25, 2.0, 3.0]
ACTIVE_CAP = [1 / 60, 1 / 60, 1 / 250, 1 / 60]
REJECTED = [(1, "motion_blur", 4.5), (3, "tracking_limited", None)]
IMU_SAMPLES = 15
# The synthetic format 1.4.8 front recordings' two calibrations, both centered at REFERENCE_CENTER at the reference dimensions, each lookup table with its inverse: the first applies to the frames before instant 2, the second to the rest, so each stream's runs are frames [0, 1] and [2, 3].
REFERENCE_CENTER = np.array([7.7, 5.6], np.float32)
DISTORTION_TABLES = [([0, 0.001, 0.002], [0, -0.001, -0.002]), ([0, 0.0011, 0.0021], [0, -0.0011, -0.0021])]
DISTORTION_RUNS = [[[0, 1]], [[2, 3]]]
TOKEN = "synthetic-token"
# The spatial alignment recording: a rear recording big enough to have structure, ALIGNED_PAIRS same-instant pairs, its depth a quarter of its color each way, each pair showing RECTANGLES random rectangles at NEAR_M before a background at FAR_M.
ALIGNED_COLOR_WIDTH, ALIGNED_COLOR_HEIGHT = 512, 384
ALIGNED_DEPTH_WIDTH, ALIGNED_DEPTH_HEIGHT = 128, 96
ALIGNED_SCALE = np.array([ALIGNED_DEPTH_WIDTH, ALIGNED_DEPTH_HEIGHT], np.float32) / np.array([ALIGNED_COLOR_WIDTH, ALIGNED_COLOR_HEIGHT], np.float32)
ALIGNED_PAIRS = 12
RECTANGLES = 8
NEAR_M, FAR_M = 0.6, 2.4

# Color frame 0's first 2x2 block has Y 100, 101 / 102, 103 with Cb 150, Cr 90; its second has Y 250 with Cb 128, Cr 255.
# ITU_R_601_4, Kr 0.299, Kb 0.114: R = Y + 1.402 * -38 = Y - 53.276, B = Y + 1.772 * 22 = Y + 38.984, G = Y - (0.299 * -53.276 + 0.114 * 38.984) / 0.587 = Y + 19.566; second block R = 250 + 1.402 * 127 = 428.054 clipped to 255, B = 250, G = 250 - 0.299 * 178.054 / 0.587 = 159.305.
# ITU_R_709_2, Kr 0.2126, Kb 0.0722: R = Y + 1.5748 * -38 = Y - 59.842, B = Y + 1.8556 * 22 = Y + 40.823, G = Y - (0.2126 * -59.8424 + 0.0722 * 40.8232) / 0.7152 = Y + 13.668; second block R = 250 + 1.5748 * 127 = 449.9996 clipped to 255, B = 250, G = 250 - 0.2126 * 199.9996 / 0.7152 = 190.548.
EXPECTED_BGR = {
    "ITU_R_601_4": ([[[139, 120, 47], [140, 121, 48]], [[141, 122, 49], [142, 123, 50]]], [250, 159, 255]),
    "ITU_R_709_2": ([[[141, 114, 40], [142, 115, 41]], [[143, 116, 42], [144, 117, 43]]], [250, 191, 255]),
}


def color_frames() -> np.ndarray:
    """The FRAMES color.bin frames, each COLOR_HEIGHT * 3 / 2 rows of COLOR_WIDTH bytes, random but for frame 0's two hand-worked 2x2 blocks."""
    frames = np.random.default_rng(0).integers(0, 256, (FRAMES, COLOR_HEIGHT * 3 // 2, COLOR_WIDTH), dtype=np.uint8)
    frames[0, 0:2, 0:2] = [[100, 101], [102, 103]]
    frames[0, 0:2, 2:4] = 250
    # The CbCr plane's first row: block 0's Cb, Cr in bytes 0 and 1, block 1's in bytes 2 and 3.
    frames[0, COLOR_HEIGHT, 0:4] = [150, 90, 128, 255]
    return frames


def depth_maps() -> np.ndarray:
    """The FRAMES Float32 depth maps in metres, one pixel NaN and one 0, both meaning no reading."""
    maps = 0.3 + 1.7 * np.random.default_rng(1).random((FRAMES, DEPTH_HEIGHT, DEPTH_WIDTH), dtype=np.float32)
    assert maps.dtype == np.float32, maps.dtype
    maps[0, 0, 0] = np.nan
    maps[1, 2, 3] = 0
    return maps


def confidence_maps() -> np.ndarray:
    return np.random.default_rng(2).integers(0, 3, (FRAMES, DEPTH_HEIGHT, DEPTH_WIDTH), dtype=np.uint8)


def pose(instant: int) -> np.ndarray:
    """The color frame at `instant`'s world_from_camera rows 0 to 2: a turn of 0.1 rad per instant about +y, then a translation."""
    a = 0.1 * instant
    return np.array([[np.cos(a), 0, np.sin(a), 0.01 * instant], [0, 1, 0, 0.5], [-np.sin(a), 0, np.cos(a), -0.02 * instant]], np.float32)


def f32(value: np.float32) -> str:
    """A Float32 as Swift's String(Float) writes it: the shortest decimal that reads back as the same Float32."""
    return str(np.float32(value))


def color_intrinsics(instant: int) -> np.ndarray:
    """fx, fy, cx, cy of the color frame at `instant`, in color pixels."""
    return np.array([6.9 + 0.01 * instant, 6.95 + 0.01 * instant, 3.6, 2.7], np.float32)


def calibration_intrinsics(instant: int) -> np.ndarray:
    """fx, fy, cx, cy of the front depth map at `instant`'s calibration, at the reference dimensions."""
    return np.array([13.8 + 0.02 * instant, 13.9 + 0.02 * instant, 7.7, 5.6], np.float32)


def arkit_depth_intrinsics(k: np.ndarray, s: np.ndarray) -> np.ndarray:
    """ARKit color intrinsics fx, fy, cx, cy carried to a depth map s = (sx, sy) times the color frame's size, in Float32 as the app does, as ARKit's depth grid lies on the color image: f * s, cx * sx and (cy + 0.5) * sy - 0.5."""
    half = np.float32(0.5)
    return np.concatenate([k[:2] * s, k[2:3] * s[0], (k[3:] + half) * s[1] - half])


def depth_intrinsics(camera: str, instant: int) -> np.ndarray:
    """fx, fy, cx, cy of the depth map at `instant` as the app computes them in Float32: the rear's color intrinsics carried as ARKit's depth grid lies on the color image, the front's calibration scaled with the corner origin."""
    if camera == "rear":
        return arkit_depth_intrinsics(color_intrinsics(instant), np.array([DEPTH_WIDTH, DEPTH_HEIGHT], np.float32) / np.array([COLOR_WIDTH, COLOR_HEIGHT], np.float32))
    s = np.array([DEPTH_WIDTH, DEPTH_HEIGHT], np.float32) / np.array([REFERENCE_WIDTH, REFERENCE_HEIGHT], np.float32)
    return calibration_intrinsics(instant) * np.concatenate([s, s])


def orientation(instant: int) -> List[str]:
    return ["90", "0.01000", "-0.99000", "0.05000", f"{float(TIMES[instant]) - 0.001:.9f}"]


def exposure_lens_arrival(time: str) -> List[str]:
    """exposure_duration_s, lens_position and received_ts of a color frame with timestamp `time`: a 1/120 s exposure, the lens at 0.8, received 30 ms after its timestamp."""
    return [f"{1 / 120:.9f}", "0.8", f"{float(time) + 0.03:.9f}"]


def delivered(dropped: Dict[int, str]) -> Dict[int, int]:
    """Each delivered row's instant with its index."""
    instants = [i for i in range(len(TIMES)) if i not in dropped]
    return {instant: index for index, instant in enumerate(instants)}


def table(header: List[str], dropped: Dict[int, str], cells: Dict[int, List[str]]) -> bytes:
    """A color.csv or depth.csv: the header, then a row per instant, a dropped row "-1,<timestamp>,<reason>" with every later cell empty."""
    index = delivered(dropped)
    lines = [",".join(header)]
    for instant, time in enumerate(TIMES):
        row = ["-1", time, dropped[instant]] + [""] * (len(header) - 3) if instant in dropped else [str(index[instant]), time, ""] + cells[instant]
        assert len(row) == len(header), (row, header)
        lines.append(",".join(row))
    return ("\n".join(lines) + "\n").encode()


def color_csv(camera: str, patch: int) -> bytes:
    """A format 1.4.<patch> color.csv, with exposure_duration_s, lens_position and received_ts from patch 3 on."""
    cells = {}
    for instant in delivered(COLOR_DROPPED):
        cells[instant] = [f32(v) for v in color_intrinsics(instant)] + orientation(instant) + (exposure_lens_arrival(TIMES[instant]) if patch >= 3 else [])
        if camera == "rear":
            cells[instant] += ["limited_initializing" if instant == 0 else "normal"] + [f32(v) for v in pose(instant).ravel()]
    return table(color_header(camera, patch), COLOR_DROPPED, cells)


def depth_csv(camera: str) -> bytes:
    cells = {}
    for instant in delivered(DEPTH_DROPPED[camera]):
        k = [f32(v) for v in depth_intrinsics(camera, instant)]
        cells[instant] = (["0", "absolute", "high"] + k + orientation(instant) + ["64"]) if camera == "front" else (k + orientation(instant) + ["16"])
    return table(DEPTH_HEADERS[camera], DEPTH_DROPPED[camera], cells)


def calibration_jsonl() -> bytes:
    """One line per delivered front depth map: its index, its depth.csv timestamp and its calibration."""
    lines = []
    for instant, index in delivered(DEPTH_DROPPED["front"]).items():
        fx, fy, cx, cy = (float(v) for v in calibration_intrinsics(instant))
        calibration = {
            "intrinsic_matrix_row_major": [[fx, 0, cx], [0, fy, cy], [0, 0, 1]],
            "intrinsic_reference_width": REFERENCE_WIDTH,
            "intrinsic_reference_height": REFERENCE_HEIGHT,
            "extrinsic_matrix_row_major_3x4": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]],
            "pixel_size_mm": 0.0028,
            "lens_distortion_center": [cx, cy],
            "lens_distortion_lookup_table": [0, 0.001, 0.002],
            "inverse_lens_distortion_lookup_table": [0, -0.001, -0.002],
        }
        lines.append(json.dumps({"index": index, "timestamp": float(TIMES[instant]), "calibration": calibration}))
    return ("\n".join(lines) + "\n").encode()


def recording_id(camera: str) -> str:
    return f"rgbd_20261002_120000_{camera}"


def rear_calibration() -> Dict:
    """A rear recording's avfoundation_calibration, at the reference dimensions, taken at lens position 0.8 just before the first frame."""
    return {
        "intrinsic_matrix_row_major": [[13.8, 0, 7.7], [0, 13.8, 5.6], [0, 0, 1]],
        "intrinsic_reference_width": REFERENCE_WIDTH,
        "intrinsic_reference_height": REFERENCE_HEIGHT,
        "extrinsic_matrix_row_major_3x4": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]],
        "pixel_size_mm": 0.0014,
        "lens_distortion_center": [7.7, 5.6],
        "lens_distortion_lookup_table": [0, 0.001, 0.002],
        "inverse_lens_distortion_lookup_table": [0, -0.001, -0.002],
        "lens_position": 0.8,
        "captured_at": float(TIMES[0]) - 1,
    }


def metadata(camera: str, matrix: str, patch: int) -> Dict:
    meta = {
        "format_version": f"4.{patch}",
        "id": recording_id(camera),
        "name": f"2026-10-02 12:00:00 {camera.capitalize()}",
        "named_by_user": False,
        "duration_s": float(TIMES[-1]) - float(TIMES[0]),
        "recovered": False,
        "start_time_utc": "2026-10-02T12:00:00Z",
        "device_model": "iPhone14,3",
        "system_version": "26.0",
        "camera": camera,
        "depth_source": {"front": "avfoundation_truedepth", "rear": "arkit_scene_depth"}[camera],
        "frame_rate": 30.0,
        "color_width": COLOR_WIDTH,
        "color_height": COLOR_HEIGHT,
        "color_pixel_format": "420f",
        "color_bytes_per_frame": COLOR_WIDTH * COLOR_HEIGHT * 3 // 2,
        "color_ycbcr_matrix": matrix,
        "color_description": "synthetic 420f frames",
        "depth_width": DEPTH_WIDTH,
        "depth_height": DEPTH_HEIGHT,
        "depth_pixel_format": "fdep",
        "depth_bytes_per_pixel": 4,
        "depth_bytes_per_frame": DEPTH_WIDTH * DEPTH_HEIGHT * 4,
        "depth_filtering_enabled": False,
        "focus": {"front": "fixed", "rear": "autofocus"}[camera],
        "intrinsics_convention": "synthetic",
        "timestamp_clock": "host time (CMClockGetHostTimeClock), seconds; shared by color.csv, depth.csv and gravity_ts",
        "orientation_convention": "synthetic",
        "color_frames": FRAMES,
        "depth_frames": FRAMES,
    }
    if camera == "rear":
        meta.update({
            "confidence_pixel_format": "L008",
            "confidence_bytes_per_pixel": 1,
            "confidence_description": "synthetic",
            "pose_convention": "synthetic",
            "arkit_frame_semantics": ["sceneDepth"],
            "arkit_video_format": "1920x1440 60 fps AVCaptureDeviceTypeBuiltInWideAngleCamera",
            "arkit_video_formats": ["1920x1440 60 fps AVCaptureDeviceTypeBuiltInWideAngleCamera"],
        })
        if 4 <= patch <= 6:
            meta.update({"avfoundation_calibration": rear_calibration(), "avfoundation_calibration_description": "synthetic"})
    else:
        meta.update({"calibration_description": "synthetic", "available_depth_formats": ["640x480 fdep"]})
    return meta


def members(camera: str, matrix: str, patch: int) -> Dict[str, bytes]:
    """Each archive member's name under <id>/ with its bytes, in format 1.4.<patch>."""
    files = {
        "metadata.json": json.dumps(metadata(camera, matrix, patch), indent=2, sort_keys=True).encode(),
        "color.bin": color_frames().tobytes(),
        "color.csv": color_csv(camera, patch),
        "depth.bin": depth_maps().tobytes(),
        "depth.csv": depth_csv(camera),
    }
    if camera == "rear":
        files["confidence.bin"] = confidence_maps().tobytes()
    else:
        files["calibration.jsonl"] = calibration_jsonl()
    return files


def write_tar(path: Path, rec_id: str, files: Dict[str, bytes]) -> Path:
    """Writes the files as the POSIX ustar archive <id>/<name> and returns its path."""
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{rec_id}/{name}")
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return path


def synthetic_tar(folder: Path, camera: str, matrix: str, version: str) -> Path:
    """The synthetic recording of the camera as a format 1.4.7, 1.4.8, 1.5.0.2, 1.5.0.3, 1.5.2, 1.6.0 or 1.7.0 tar."""
    assert version in ("1.4.7", "1.4.8", "1.5.0.2", "1.5.0.3", "1.5.2", "1.6.0", "1.7.0"), version
    files = {"1.4.7": lambda: members(camera, matrix, PATCH), "1.4.8": lambda: members_1_4_8(camera, matrix), "1.5.0.2": lambda: members_1_5_0_2(camera, matrix), "1.5.0.3": lambda: members_1_5_0_3(camera, matrix), "1.5.2": lambda: members_1_5_2(camera, matrix), "1.6.0": lambda: members_1_6_0(camera, matrix), "1.7.0": lambda: members_1_7_0(camera, matrix)}[version]()
    return write_tar(folder / f"{recording_id(camera)}.tar", recording_id(camera), files)


def json_float32(values: np.ndarray) -> List[float]:
    """Float32 values as the app's JSONEncoder writes them, each the shortest decimal that reads back as the same Float32."""
    assert values.dtype == np.float32, values.dtype
    return [float(f32(v)) for v in values]


def front_depth_intrinsics(instant: int) -> np.ndarray:
    """fx, fy, cx, cy of the format 1.4.8 front depth map at `instant`, in Float32 as the app computes them: the color intrinsics at that instant scaled plainly to the depth map, the two being one calibration measured from the frame's corner."""
    s = np.array([DEPTH_WIDTH, DEPTH_HEIGHT], np.float32) / np.array([COLOR_WIDTH, COLOR_HEIGHT], np.float32)
    return color_intrinsics(instant) * np.concatenate([s, s])


def distortions(width: int, height: int) -> List[Dict]:
    """The front's two distortions as a width x height image's intrinsics file lists them: each calibration's center carried from the reference dimensions to the image in Float32, its tables as they are, and the runs of frames it applies to."""
    center = REFERENCE_CENTER * (np.array([width, height], np.float32) / np.array([REFERENCE_WIDTH, REFERENCE_HEIGHT], np.float32))
    return [{"center": json_float32(center), "lookup_table": table, "inverse_lookup_table": inverse, "frame_ranges": runs} for (table, inverse), runs in zip(DISTORTION_TABLES, DISTORTION_RUNS, strict=True)]


def members_1_4_8(camera: str, matrix: str) -> Dict[str, bytes]:
    """Each member of a format 1.4.8 recording's tar, by its name under <id>/, with its bytes: the 1.4.7 tars' instants, frames and drops, laid out as the format says."""
    front = camera == "front"
    color_instants, depth_instants = list(delivered(COLOR_DROPPED)), list(delivered(DEPTH_DROPPED[camera]))
    files = {"color_frames.bin": color_frames().tobytes(), "depth_frames.bin": depth_maps().tobytes()} | ({} if front else {"depth_frames_confidence.bin": confidence_maps().tobytes()})

    def described(name: str) -> Dict:
        return {"file": name, "size": len(files[name]), "sha256": hashlib.sha256(files[name]).hexdigest()}

    scan = {
        "format_version": "4.8",
        "scan_id": recording_id(camera),
        "name": f"2026-10-02 12:00:00 {camera.capitalize()}",
        "start_time_utc": "2026-10-02T12:00:00Z",
        "duration_s": float(TIMES[-1]) - float(TIMES[0]),
        "phone_model": "iPhone14,3",
        "phone_id": "6F1C2D3E-4A5B-4C6D-8E7F-901A2B3C4D5E",
        "ios_version": "26.0",
        "camera": camera,
        "frame_rate": 30,
        "recovered": False,
    }
    color = described("color_frames.bin") | {
        "width": COLOR_WIDTH,
        "height": COLOR_HEIGHT,
        "pixel_format": "420f",
        "ycbcr_matrix": matrix,
        "frame_count": FRAMES,
        "frames": [{"timestamp": float(TIMES[i]), "upright_rotation_deg": 90, "gravity": [0.01, -0.99, 0.05], "gravity_timestamp": float(TIMES[i]) - 0.001, "exposure_duration_s": 1 / 120} for i in color_instants],
        "dropped": [{"timestamp": float(TIMES[i]), "reason": reason} for i, reason in COLOR_DROPPED.items()],
    }
    depth = described("depth_frames.bin") | {"width": DEPTH_WIDTH, "height": DEPTH_HEIGHT, "pixel_format": "fdep", "frame_count": FRAMES}
    if not front:
        depth["confidence"] = described("depth_frames_confidence.bin") | {"pixel_format": "L008"}
    depth["frames"] = [{"timestamp": float(TIMES[i])} | ({"filtered": False, "accuracy": "absolute", "quality": "high"} if front else {}) for i in depth_instants]
    depth["dropped"] = [{"timestamp": float(TIMES[i]), "reason": reason} for i, reason in DEPTH_DROPPED[camera].items()]
    origin = "upper_left_pixel_corner" if front else "upper_left_pixel_center"
    color_k = {"image_width": COLOR_WIDTH, "image_height": COLOR_HEIGHT, "principal_point_origin": origin, "frames": [dict(zip(INTRINSICS, json_float32(color_intrinsics(i)), strict=True)) for i in color_instants]}
    depth_k = {"image_width": DEPTH_WIDTH, "image_height": DEPTH_HEIGHT, "principal_point_origin": origin, "frames": [dict(zip(INTRINSICS, json_float32(front_depth_intrinsics(i) if front else depth_intrinsics(camera, i)), strict=True)) for i in depth_instants]}
    extrinsics = {"depth_to_color": [{"matrix": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]], "depth_frame_ranges": [[0, FRAMES - 1]]}]}
    if front:
        color_k["distortions"], depth_k["distortions"] = distortions(COLOR_WIDTH, COLOR_HEIGHT), distortions(DEPTH_WIDTH, DEPTH_HEIGHT)
    else:
        extrinsics["camera_poses"] = [{"tracking_state": "limited_initializing" if i == 0 else "normal", "world_from_camera": [json_float32(r) for r in pose(i)]} for i in color_instants]
    texts = {"scan_metadata.json": scan, "color_frames_metadata.json": color, "depth_frames_metadata.json": depth, "color_intrinsics.json": color_k, "depth_intrinsics.json": depth_k, "extrinsics.json": extrinsics}
    return files | {name: json.dumps(value, indent=2).encode() for name, value in texts.items()}


def float16_depth(files: Dict[str, bytes]) -> Dict[str, bytes]:
    """A format 1.4.8 recording's members with its depth maps recorded as Float16 metres ("hdep"), as a capture format offering no Float32 depth delivers them."""
    maps = depth_maps()
    assert maps.dtype == np.float32, maps.dtype
    data = maps.astype("<f2").tobytes()
    files = files | {"depth_frames.bin": data}
    return with_json(files, "depth_frames_metadata.json", {"pixel_format": "hdep", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})


def deflated(data: bytes, strategy: int) -> bytes:
    """The bytes as one raw DEFLATE stream at level 1, as the app's FrameCodec deflates them."""
    compressor = zlib.compressobj(1, zlib.DEFLATED, -15, 9, strategy)
    return compressor.compress(data) + compressor.flush()


def row_delta(frame: np.ndarray) -> np.ndarray:
    """A COLOR_WIDTH x COLOR_HEIGHT 420f frame filtered as the app's FrameCodec.color filters it: every row after its plane's first minus the row above, mod 256."""
    out = frame.copy()
    for start, rows in ((0, COLOR_HEIGHT), (COLOR_HEIGHT, COLOR_HEIGHT // 2)):
        plane = frame[start:start + rows]
        out[start + 1:start + rows] = plane[1:] - plane[:-1]
    return out


def members_1_5_0_2(camera: str, matrix: str) -> Dict[str, bytes]:
    """Each member of a format 1.5.0.2 recording's tar: members_1_4_8's frames encoded as the app encodes them, the color frames' rows delta-coded then deflated with the run-length strategy and the maps deflated, each frames entry with its compressed size and the SHA-256 of its raw bytes."""
    files = members_1_4_8(camera, matrix)
    frames = {
        "color_frames.bin": [(f.tobytes(), deflated(row_delta(f).tobytes(), zlib.Z_RLE)) for f in color_frames()],
        "depth_frames.bin": [(m.tobytes(), deflated(m.tobytes(), zlib.Z_DEFAULT_STRATEGY)) for m in depth_maps()],
    } | ({} if camera == "front" else {"depth_frames_confidence.bin": [(m.tobytes(), deflated(m.tobytes(), zlib.Z_DEFAULT_STRATEGY)) for m in confidence_maps()]})
    files = files | {name: b"".join(stream for _, stream in encoded) for name, encoded in frames.items()}

    def described(name: str, encoding: str) -> Dict:
        return {"file": name, "size": len(files[name]), "sha256": hashlib.sha256(files[name]).hexdigest(), "encoding": encoding}

    def stored(raw: bytes, stream: bytes, prefix: str = "") -> Dict:
        return {f"{prefix}compressed_size": len(stream), f"{prefix}raw_sha256": hashlib.sha256(raw).hexdigest()}

    color, depth = json.loads(files["color_frames_metadata.json"]), json.loads(files["depth_frames_metadata.json"])
    color |= described("color_frames.bin", "row_delta_deflate")
    color["frames"] = [f | stored(*e) for f, e in zip(color["frames"], frames["color_frames.bin"], strict=True)]
    depth |= described("depth_frames.bin", "deflate")
    depth["frames"] = [f | stored(*e) for f, e in zip(depth["frames"], frames["depth_frames.bin"], strict=True)]
    if camera == "rear":
        depth["confidence"] |= described("depth_frames_confidence.bin", "deflate")
        depth["frames"] = [f | stored(*e, prefix="confidence_") for f, e in zip(depth["frames"], frames["depth_frames_confidence.bin"], strict=True)]
    files = files | {"color_frames_metadata.json": json.dumps(color, indent=2).encode(), "depth_frames_metadata.json": json.dumps(depth, indent=2).encode()}
    return with_json(files, "scan_metadata.json", {"format_version": "5.0.2"})


def members_1_5_0_3(camera: str, matrix: str) -> Dict[str, bytes]:
    """Each member of a format 1.5.0.3 recording's tar: members_1_5_0_2's, its frame members' entries without their SHA-256."""
    files = with_json(members_1_5_0_2(camera, matrix), "scan_metadata.json", {"format_version": "5.0.3"})
    color, depth = json.loads(files["color_frames_metadata.json"]), json.loads(files["depth_frames_metadata.json"])
    for entry in [color, depth] + ([depth["confidence"]] if camera == "rear" else []):
        del entry["sha256"]
    return files | {"color_frames_metadata.json": json.dumps(color, indent=2).encode(), "depth_frames_metadata.json": json.dumps(depth, indent=2).encode()}


def members_1_5_2(camera: str, matrix: str) -> Dict[str, bytes]:
    """Each member of a format 1.5.2 recording's tar: members_1_5_0_3's, its scan_metadata.json naming its author."""
    return with_json(members_1_5_0_3(camera, matrix), "scan_metadata.json", {"format_version": "5.2", "author": "daniel"})


def members_1_6_0(camera: str, matrix: str) -> Dict[str, bytes]:
    """Each member of a format 1.6.0 recording's tar: members_1_5_2's, under its own format_version."""
    return with_json(members_1_5_2(camera, matrix), "scan_metadata.json", {"format_version": "1.6.0"})


def members_1_7_0(camera: str, matrix: str) -> Dict[str, bytes]:
    """Each member of a format 1.7.0 recording's tar: members_1_6_0's under its own format_version and, for the rear, active scanning: every saved frame with normal tracking and its ACTIVE_SCANNING_KEYS, the REJECTED windows with their poses, IMU_SAMPLES motion samples at 100 Hz in imu.json, and the SETTINGS, torch mode and counts in scan_metadata.json."""
    files = with_json(members_1_6_0(camera, matrix), "scan_metadata.json", {"format_version": "1.7.0"})
    if camera == "front":
        return files
    color, extrinsics = json.loads(files["color_frames_metadata.json"]), json.loads(files["extrinsics.json"])
    color["frames"] = [f | {"iso": iso, "blur_score_px": blur, "rotation_rate_rad_s": 0.1 * n, "speed_m_per_s": 0.05 * n, "median_depth_m": 1.0 + 0.1 * n, "exposure_cap_s": cap, "torch_on": n == 3} for n, (f, iso, blur, cap) in enumerate(zip(color["frames"], ACTIVE_ISO, ACTIVE_BLUR, ACTIVE_CAP, strict=True))]
    color["rejected"] = [{"timestamp": float(TIMES[i]) + 1 / 60, "reason": reason, "blur_score_px": blur} for i, reason, blur in REJECTED]
    for p in extrinsics["camera_poses"]:
        p["tracking_state"] = "normal"
    extrinsics["rejected_poses"] = [{"tracking_state": "normal" if reason == "motion_blur" else "limited_excessive_motion", "world_from_camera": [json_float32(r) for r in pose(i)]} for i, reason, _ in REJECTED]
    imu = {"frequency_hz": 100, "samples": [{"timestamp": float(TIMES[0]) + j / 100, "rotation_rate_rad_s": [0.01 * j, 0.0, -0.01], "user_acceleration_g": [0.0, 0.02, 0.0], "gravity_g": [0.0, -1.0, 0.0]} for j in range(IMU_SAMPLES)]}
    scan = {"settings": SETTINGS, "torch_mode": "auto", "frame_counts": {"saved": FRAMES, "rejected": {"motion_blur": 1, "tracking_limited": 1, "no_scene_depth": 0, "writer_busy": 0}}, "voxel_counts": {"good": 10, "failed": 3}}
    files = with_json(files, "scan_metadata.json", scan)
    return files | {"color_frames_metadata.json": json.dumps(color, indent=2).encode(), "extrinsics.json": json.dumps(extrinsics, indent=2).encode(), "imu.json": json.dumps(imu, indent=2).encode()}


def with_json(files: Dict[str, bytes], name: str, update: Dict) -> Dict[str, bytes]:
    """The members with JSON member `name`'s top-level keys updated."""
    return files | {name: json.dumps(json.loads(files[name]) | update, indent=2).encode()}


def aligned_color_intrinsics(instant: int) -> np.ndarray:
    """fx, fy, cx, cy of the spatial alignment recording's color frame at `instant`, in color pixels, its principal point off the frame's center."""
    return np.array([400 + 2 * instant, 402 + 2 * instant, 251.3 + 0.2 * instant, 194.6 - 0.1 * instant], np.float32)


def rectangles(instant: int) -> np.ndarray:
    """The RECTANGLES random rectangles seen at `instant`, each as x0, x1, y0, y1 in view directions x / z and y / z."""
    rng = np.random.default_rng(10 + instant)
    centers = rng.uniform([-0.4, -0.3], [0.4, 0.3], (RECTANGLES, 2))
    halves = rng.uniform(0.04, 0.15, (RECTANGLES, 2))
    return np.concatenate([centers - halves, centers + halves], axis=1)[:, [0, 2, 1, 3]]


def overlap(size: int, f: float, c: float, lo: float, hi: float) -> np.ndarray:
    """How much of each of `size` pixels lies between view directions lo and hi seen through focal length f and principal point c, pixel i spanning i - 0.5 to i + 0.5 under ARKit's pixel-center origin."""
    i = np.arange(size)
    return np.clip(np.minimum(i + 0.5, c + f * hi) - np.maximum(i - 0.5, c + f * lo), 0, 1)


def rectangle_cover(instant: int, width: int, height: int, k: np.ndarray) -> np.ndarray:
    """How much of each pixel of a width x height frame with intrinsics k the rectangles at `instant` cover, each laid over those before it."""
    fx, fy, cx, cy = (float(v) for v in k)
    cover = np.zeros((height, width))
    for x0, x1, y0, y1 in rectangles(instant):
        a = np.outer(overlap(height, fy, cy, y0, y1), overlap(width, fx, cx, x0, x1))
        cover = cover + a * (1 - cover)
    return cover


def aligned_members(fattening: int) -> Dict[str, bytes]:
    """The spatial alignment recording's members under <id>/: ALIGNED_PAIRS instants at 30 fps, each with a delivered color frame, its luma bright where the rectangles are, and a delivered depth map, near where they are grown by `fattening` depth px, each rasterized through its own recorded intrinsics."""
    color_lines, depth_lines = [",".join(color_header("rear", PATCH))], [",".join(DEPTH_HEADERS["rear"])]
    frames, maps = [], []
    for instant in range(ALIGNED_PAIRS):
        time = f"{200 + instant / 30:.9f}"
        orient = ["90", "0.01000", "-0.99000", "0.05000", time]
        color_k = aligned_color_intrinsics(instant)
        # Rasterized through these, the depth grid lies on the color image as ARKit's does: first column centers together along x, rows edge to edge along y.
        depth_k = arkit_depth_intrinsics(color_k, ALIGNED_SCALE)
        color_lines.append(",".join([str(instant), time, "", *(f32(v) for v in color_k), *orient, *exposure_lens_arrival(time), "normal", *(f32(v) for v in pose(instant).ravel())]))
        depth_lines.append(",".join([str(instant), time, "", *(f32(v) for v in depth_k), *orient, str(ALIGNED_DEPTH_WIDTH * 4)]))
        luma = np.rint(60 + 140 * rectangle_cover(instant, ALIGNED_COLOR_WIDTH, ALIGNED_COLOR_HEIGHT, color_k))
        assert luma.dtype == np.float64, luma.dtype
        frames.append(np.concatenate([luma.astype(np.uint8), np.full((ALIGNED_COLOR_HEIGHT // 2, ALIGNED_COLOR_WIDTH), 128, np.uint8)]))
        # Inverse depth is blended by coverage like the luma, so a depth edge lies where the color edge does to a fraction of a depth pixel; its grey dilation then moves every edge `fattening` px out of the near region, as real depth maps fatten foreground objects.
        inverse = 1 / FAR_M + (1 / NEAR_M - 1 / FAR_M) * rectangle_cover(instant, ALIGNED_DEPTH_WIDTH, ALIGNED_DEPTH_HEIGHT, depth_k)
        inverse = cv2.dilate(inverse, np.ones((2 * fattening + 1, 2 * fattening + 1), np.uint8))
        assert inverse.dtype == np.float64, inverse.dtype
        maps.append((1 / inverse).astype(np.float32))
    meta = metadata("rear", "ITU_R_709_2", PATCH) | {
        "duration_s": (ALIGNED_PAIRS - 1) / 30,
        "color_width": ALIGNED_COLOR_WIDTH,
        "color_height": ALIGNED_COLOR_HEIGHT,
        "color_bytes_per_frame": ALIGNED_COLOR_WIDTH * ALIGNED_COLOR_HEIGHT * 3 // 2,
        "depth_width": ALIGNED_DEPTH_WIDTH,
        "depth_height": ALIGNED_DEPTH_HEIGHT,
        "depth_bytes_per_frame": ALIGNED_DEPTH_WIDTH * ALIGNED_DEPTH_HEIGHT * 4,
        "color_frames": ALIGNED_PAIRS,
        "depth_frames": ALIGNED_PAIRS,
    }
    return {
        "metadata.json": json.dumps(meta, indent=2, sort_keys=True).encode(),
        "color.bin": np.stack(frames).tobytes(),
        "color.csv": ("\n".join(color_lines) + "\n").encode(),
        "depth.bin": np.stack(maps).tobytes(),
        "depth.csv": ("\n".join(depth_lines) + "\n").encode(),
        "confidence.bin": np.full((ALIGNED_PAIRS, ALIGNED_DEPTH_HEIGHT, ALIGNED_DEPTH_WIDTH), 2, np.uint8).tobytes(),
    }


def pixel_center_intrinsics(depth_row: Dict[str, str]) -> List[float]:
    """The spatial alignment recording's color intrinsics at a depth row's instant carried with the pixel-center origin on both axes, f * s and (c + 0.5) * s - 0.5."""
    k, half = aligned_color_intrinsics(int(depth_row["index"])), np.float32(0.5)
    return [float(v) for v in np.concatenate([k[:2] * ALIGNED_SCALE, (k[2:] + half) * ALIGNED_SCALE - half])]


def plain_intrinsics(depth_row: Dict[str, str]) -> List[float]:
    """The spatial alignment recording's color intrinsics at a depth row's instant scaled plainly on both axes, f * s and c * s."""
    return [float(v) for v in aligned_color_intrinsics(int(depth_row["index"])) * np.tile(ALIGNED_SCALE, 2)]


@pytest.mark.parametrize("matrix", sorted(YCBCR_MATRICES))
@pytest.mark.parametrize("camera", ["front", "rear"])
def test_reader(tmp_path: Path, camera: str, matrix: str) -> None:
    tar_path = synthetic_tar(tmp_path, camera, matrix, "1.4.7")
    rec = Recording(tar_path)

    assert len(rec.color_rows) == len(rec.depth_rows) == len(TIMES)
    assert [r["index"] for r in rec.colors] == [r["index"] for r in rec.depths] == ["0", "1", "2", "3"]
    assert rec.format_patch == PATCH and [r["received_ts"] for r in rec.colors] == [exposure_lens_arrival(TIMES[i])[2] for i in delivered(COLOR_DROPPED)]
    with tarfile.open(tar_path) as tar:
        offsets = {Path(m.name).name: m.offset_data for m in tar.getmembers()}
    # Each .bin member is mapped in place inside the tar, never extracted.
    bins = {"color.bin": rec.color, "depth.bin": rec.depth} | ({"confidence.bin": rec.confidence} if camera == "rear" else {})
    for name, mapped in bins.items():
        assert isinstance(mapped, np.memmap) and Path(mapped.filename) == tar_path.resolve() and mapped.offset == offsets[name], name
    assert rec.color.dtype == np.uint8 and rec.color.shape == (FRAMES, COLOR_HEIGHT * 3 // 2, COLOR_WIDTH)
    assert np.array_equal(rec.color, color_frames())
    assert rec.depth.dtype == np.float32 and rec.depth.shape == (FRAMES, DEPTH_HEIGHT, DEPTH_WIDTH)
    assert np.array_equal(rec.depth, depth_maps(), equal_nan=True)
    if camera == "rear":
        assert rec.confidence.dtype == np.uint8 and np.array_equal(rec.confidence, confidence_maps())
        assert rec.calibrations is None
        row = rec.colors[2]
        assert np.allclose(rec.world_from_camera(row), np.vstack([pose(3), [0, 0, 0, 1]]), rtol=0, atol=1e-7)
    else:
        assert rec.confidence is None
        assert [line["index"] for line in rec.calibrations] == [0, 1, 2, 3]
        assert rec.calibrations[3]["timestamp"] == float(rec.depths[3]["timestamp"])

    # Depth instants 0, 1, 2 and 4 are delivered; the color frame at instant 2 was dropped, so instant 4's is color frame 3.
    pairs = rec.pairs()
    assert [(c["index"], d["index"]) for c, d in pairs] == [("0", "0"), ("1", "1"), ("-1", "2"), ("3", "3")]
    assert all(c["timestamp"] == d["timestamp"] for c, d in pairs)

    bgr = rec.color_bgr(0)
    assert bgr.dtype == np.uint8 and bgr.shape == (COLOR_HEIGHT, COLOR_WIDTH, 3)
    first, second = EXPECTED_BGR[matrix]
    assert np.array_equal(bgr[0:2, 0:2], first), bgr[0:2, 0:2].tolist()
    assert np.array_equal(bgr[0:2, 2:4], np.full((2, 2, 3), second)), bgr[0:2, 2:4].tolist()
    frames = list(rec.color_frames())
    assert len(frames) == FRAMES and all(np.array_equal(f, rec.color_bgr(i)) for i, f in enumerate(frames))


@pytest.mark.parametrize("camera", ["front", "rear"])
def test_reader_reads_1_4_0(tmp_path: Path, camera: str) -> None:
    rec = Recording(write_tar(tmp_path / "recording.tar", recording_id(camera), members(camera, "ITU_R_709_2", 0)))

    # App 1.4.0 wrote color.csv without the three columns 1.4.3 added, and everything else as 1.4.3 does.
    assert rec.meta["format_version"] == "4.0" and rec.format_version == "1.4.0" and rec.format_patch == 0 and "received_ts" not in rec.color_rows[0]
    assert len(rec.color_rows) == len(rec.depth_rows) == len(TIMES)
    assert np.array_equal(rec.color, color_frames()) and np.array_equal(rec.depth, depth_maps(), equal_nan=True)


@pytest.mark.parametrize("change", ["format_version", "extra_member", "missing_member"])
def test_reader_rejects_other_formats(tmp_path: Path, change: str) -> None:
    files = members("rear", "ITU_R_709_2", PATCH)
    if change == "format_version":
        files["metadata.json"] = json.dumps(metadata("rear", "ITU_R_709_2", PATCH) | {"format_version": "3.0"}).encode()
    elif change == "extra_member":
        files["calibration.jsonl"] = calibration_jsonl()
    else:
        del files["confidence.bin"]
    tar_path = write_tar(tmp_path / "recording.tar", recording_id("rear"), files)

    with pytest.raises(AssertionError):
        Recording(tar_path)


# The rear's depth is always Float32: ARKit delivers scene depth in no other type.
# Apps before v1.6.0 stored their version without the leading "1.".
@pytest.mark.parametrize("stored, version", [("4.0", "1.4.0"), ("4.8", "1.4.8"), ("5.0.3", "1.5.0.3"), ("5.2", "1.5.2"), ("1.6.0", "1.6.0"), ("1.7.0", "1.7.0")])
def test_app_version(stored: str, version: str) -> None:
    assert app_version(stored) == version


# 1.5.0.0 and 1.5.0.1 keep 1.4.8's format.
@pytest.mark.parametrize("version", ["1.4.8", "1.5.0.0", "1.5.0.1"])
@pytest.mark.parametrize("camera, depth_format", [("front", "fdep"), ("front", "hdep"), ("rear", "fdep")])
def test_reader_1_4_8(tmp_path: Path, camera: str, depth_format: str, version: str) -> None:
    files = members_1_4_8(camera, "ITU_R_709_2") if depth_format == "fdep" else float16_depth(members_1_4_8(camera, "ITU_R_709_2"))
    # Apps before v1.6.0 stored their version without the leading "1.".
    files = with_json(files, "scan_metadata.json", {"format_version": version.removeprefix("1.")})
    tar_path = write_tar(tmp_path / f"{recording_id(camera)}.tar", recording_id(camera), files)
    rec = Recording(str(tar_path))

    assert (rec.path, rec.format_version, rec.format_patch, rec.camera, rec.scan_id) == (tar_path, version, 8, camera, recording_id(camera))
    assert (rec.color_width, rec.color_height, rec.depth_width, rec.depth_height, rec.ycbcr_matrix, rec.frame_rate) == (COLOR_WIDTH, COLOR_HEIGHT, DEPTH_WIDTH, DEPTH_HEIGHT, "ITU_R_709_2", 30)
    origin = "upper_left_pixel_corner" if camera == "front" else "upper_left_pixel_center"
    assert rec.color_principal_point_origin == rec.depth_principal_point_origin == origin
    assert rec.meta is None and rec.calibrations is None
    texts = {"scan_metadata.json": rec.scan_metadata, "color_frames_metadata.json": rec.color_frames_metadata, "depth_frames_metadata.json": rec.depth_frames_metadata, "color_intrinsics.json": rec.color_intrinsics, "depth_intrinsics.json": rec.depth_intrinsics, "extrinsics.json": rec.extrinsics}
    assert all(value == json.loads(files[name]) for name, value in texts.items())
    # Each frame member is mapped in place inside the tar, never extracted, and listed with the size and SHA-256 its frames metadata records.
    with tarfile.open(tar_path) as tar:
        offsets = {Path(m.name).name: m.offset_data for m in tar.getmembers()}
    bins = {"color_frames.bin": rec.color, "depth_frames.bin": rec.depth} | ({"depth_frames_confidence.bin": rec.confidence} if camera == "rear" else {})
    for name, mapped in bins.items():
        assert isinstance(mapped, np.memmap) and Path(mapped.filename) == tar_path.resolve() and mapped.offset == offsets[name], name
    assert rec.frame_files == {name: (len(files[name]), hashlib.sha256(files[name]).hexdigest()) for name in bins}
    assert rec.color.dtype == np.uint8 and np.array_equal(rec.color, color_frames())
    maps = depth_maps()
    assert maps.dtype == np.float32, maps.dtype
    expected_maps = maps if depth_format == "fdep" else maps.astype(np.float16)
    assert rec.depth.dtype == expected_maps.dtype and np.array_equal(rec.depth, expected_maps, equal_nan=True)

    # The rows are the tars' rows, less what 1.4.8 no longer records: a dropped row in time order, keyed as the tars key it, with only its reason.
    assert [r["index"] for r in rec.color_rows] == ["0", "1", "-1", "2", "3"] and [r["index"] for r in rec.depth_rows] == ["0", "1", "2", "-1", "3"]
    assert all(list(r) == COLOR_KEYS[camera] for r in rec.color_rows) and all(list(r) == DEPTH_KEYS[camera] for r in rec.depth_rows)
    for rows, dropped in ((rec.color_rows, COLOR_DROPPED), (rec.depth_rows, DEPTH_DROPPED[camera])):
        for instant, reason in dropped.items():
            row = rows[instant]
            assert float(row["timestamp"]) == float(TIMES[instant]) and row["dropped"] == reason and not any(v for k, v in row.items() if k not in ("index", "timestamp", "dropped")), row
    for instant, row in zip(delivered(COLOR_DROPPED), rec.colors, strict=True):
        assert float(row["timestamp"]) == float(TIMES[instant]) and row["dropped"] == "" and row["upright_rotation_deg"] == "90", row
        assert [row[k] for k in ("gravity_x", "gravity_y", "gravity_z")] == ["0.01", "-0.99", "0.05"] and float(row["gravity_ts"]) == float(TIMES[instant]) - 0.001 and float(row["exposure_duration_s"]) == 1 / 120, row
        assert np.array_equal(np.array([row[k] for k in INTRINSICS], np.float32), color_intrinsics(instant)), row
    for instant, row in zip(delivered(DEPTH_DROPPED[camera]), rec.depths, strict=True):
        assert float(row["timestamp"]) == float(TIMES[instant]), row
        assert np.array_equal(np.array([row[k] for k in INTRINSICS], np.float32), front_depth_intrinsics(instant) if camera == "front" else depth_intrinsics(camera, instant)), row
    assert [(c["index"], d["index"]) for c, d in rec.pairs()] == [("0", "0"), ("1", "1"), ("-1", "2"), ("3", "3")]

    assert len(rec.depth_to_color) == FRAMES and all(np.array_equal(m, np.eye(3, 4)) for m in rec.depth_to_color)
    if camera == "rear":
        assert rec.confidence.dtype == np.uint8 and np.array_equal(rec.confidence, confidence_maps())
        assert rec.color_distortions is None and rec.depth_distortions is None
        assert [r["tracking_state"] for r in rec.colors] == ["limited_initializing", "normal", "normal", "normal"]
        assert np.allclose(rec.world_from_camera(rec.colors[2]), np.vstack([pose(3), [0, 0, 0, 1]]), rtol=0, atol=1e-7)
    else:
        assert rec.confidence is None
        assert all(r["filtered"] == "0" and r["accuracy"] == "absolute" and r["quality"] == "high" for r in rec.depths)
        # Frames 0 and 1 of each stream take the first calibration's distortion, frames 2 and 3 the second's.
        for frames, width, height in ((rec.color_distortions, COLOR_WIDTH, COLOR_HEIGHT), (rec.depth_distortions, DEPTH_WIDTH, DEPTH_HEIGHT)):
            assert [(d["lookup_table"], d["inverse_lookup_table"]) for d in frames] == [DISTORTION_TABLES[0]] * 2 + [DISTORTION_TABLES[1]] * 2
            assert all(np.array_equal(np.array(d["center"], np.float32), REFERENCE_CENTER * np.float32(width / REFERENCE_WIDTH)) for d in frames) and width / REFERENCE_WIDTH == height / REFERENCE_HEIGHT

    first, second = EXPECTED_BGR["ITU_R_709_2"]
    bgr = rec.color_bgr(0)
    assert np.array_equal(bgr[0:2, 0:2], first) and np.array_equal(bgr[0:2, 2:4], np.full((2, 2, 3), second)), bgr[0:2, 0:4].tolist()


# 1.5.1, 1.5.2 and 1.6.0 keep 1.5.0.3's format, 1.5.2 adding the author.
@pytest.mark.parametrize("version", ["1.5.0.2", "1.5.0.3", "1.5.1", "1.5.2", "1.6.0"])
@pytest.mark.parametrize("camera", ["front", "rear"])
def test_reader_1_5_0_2(tmp_path: Path, camera: str, version: str) -> None:
    files = members_1_5_0_2(camera, "ITU_R_709_2") if version == "1.5.0.2" else members_1_5_2(camera, "ITU_R_709_2") if version == "1.5.2" else members_1_6_0(camera, "ITU_R_709_2") if version == "1.6.0" else with_json(members_1_5_0_3(camera, "ITU_R_709_2"), "scan_metadata.json", {"format_version": version.removeprefix("1.")})
    tar_path = write_tar(tmp_path / f"{recording_id(camera)}.tar", recording_id(camera), files)
    rec = Recording(str(tar_path))

    assert (rec.format_version, rec.format_patch, rec.encoded, rec.camera) == (version, 8, True, camera)
    bins = ["color_frames.bin", "depth_frames.bin"] + (["depth_frames_confidence.bin"] if camera == "rear" else [])
    assert rec.frame_files == {name: (len(files[name]), hashlib.sha256(files[name]).hexdigest() if version == "1.5.0.2" else None) for name in bins}
    # Every frame decodes to exactly the frame the app encoded.
    assert len(rec.color) == rec.color.shape[0] == FRAMES and rec.color.shape[1:] == (COLOR_HEIGHT * 3 // 2, COLOR_WIDTH) and rec.color.dtype == np.uint8
    assert all(rec.color[i].dtype == np.uint8 and np.array_equal(rec.color[i], frame) for i, frame in enumerate(color_frames()))
    assert rec.depth.dtype == np.float32 and np.array_equal(rec.depth, depth_maps(), equal_nan=True)
    assert rec.confidence is None if camera == "front" else (rec.confidence.dtype == np.uint8 and np.array_equal(rec.confidence, confidence_maps()))
    first, second = EXPECTED_BGR["ITU_R_709_2"]
    bgr = rec.color_bgr(0)
    assert np.array_equal(bgr[0:2, 0:2], first) and np.array_equal(bgr[0:2, 2:4], np.full((2, 2, 3), second)), bgr[0:2, 0:4].tolist()
    assert [r["index"] for r in rec.color_rows] == ["0", "1", "-1", "2", "3"] and all(list(r) == COLOR_KEYS[camera] for r in rec.color_rows)


@pytest.mark.parametrize("change", ["compressed_size", "encoding", "truncated_stream"])
def test_reader_rejects_other_1_5_0_2_tars(tmp_path: Path, change: str) -> None:
    files = members_1_5_0_2("rear", "ITU_R_709_2")
    depth = json.loads(files["depth_frames_metadata.json"])
    if change == "compressed_size":
        # Sizes that no longer sum to the member's.
        depth["frames"][0]["compressed_size"] += 1
        files = with_json(files, "depth_frames_metadata.json", {"frames": depth["frames"]})
    elif change == "encoding":
        files = with_json(files, "depth_frames_metadata.json", {"encoding": "lz4"})
    else:
        # Depth map 0's stream one byte short and map 1's one byte long, so the sizes still sum to the member.
        depth["frames"][0]["compressed_size"] -= 1
        depth["frames"][1]["compressed_size"] += 1
        files = with_json(files, "depth_frames_metadata.json", {"frames": depth["frames"]})
    tar_path = write_tar(tmp_path / "recording.tar", recording_id("rear"), files)

    with pytest.raises((AssertionError, zlib.error)):
        Recording(tar_path)


@pytest.mark.parametrize("change", ["missing_member", "extra_member", "format_version", "sha256", "size", "overlapping_run"])
def test_reader_rejects_other_1_4_8_tars(tmp_path: Path, change: str) -> None:
    files = members_1_4_8("front", "ITU_R_709_2")
    color = json.loads(files["color_frames_metadata.json"])
    if change == "missing_member":
        del files["extrinsics.json"]
    elif change == "extra_member":
        files["manifest.json"] = b"{}"
    elif change == "format_version":
        files = with_json(files, "scan_metadata.json", {"format_version": "4.7"})
    elif change == "sha256":
        # A recorded SHA-256 that is no SHA-256; one that is another member's is for inspect_recording, which hashes the members.
        files = with_json(files, "color_frames_metadata.json", {"sha256": color["sha256"].upper()})
    elif change == "size":
        files = with_json(files, "color_frames_metadata.json", {"size": color["size"] + 1})
    else:
        runs = distortions(COLOR_WIDTH, COLOR_HEIGHT)
        runs[1]["frame_ranges"] = [[1, 3]]
        files = with_json(files, "color_intrinsics.json", {"distortions": runs})
    tar_path = write_tar(tmp_path / "recording.tar", recording_id("front"), files)

    with pytest.raises(AssertionError):
        Recording(tar_path)


@pytest.mark.parametrize("version", ["1.4.7", "1.4.8", "1.5.0.2", "1.5.0.3"])
@pytest.mark.parametrize("camera", ["front", "rear"])
def test_decode(tmp_path: Path, camera: str, version: str) -> None:
    tar_path = synthetic_tar(tmp_path, camera, "ITU_R_709_2", version)
    files = {"1.4.7": lambda: members(camera, "ITU_R_709_2", PATCH), "1.4.8": lambda: members_1_4_8(camera, "ITU_R_709_2"), "1.5.0.2": lambda: members_1_5_0_2(camera, "ITU_R_709_2"), "1.5.0.3": lambda: members_1_5_0_3(camera, "ITU_R_709_2")}[version]()
    out = tmp_path / "decoded"

    summary = decode(tar_path, out)

    rec = Recording(tar_path)
    # 1.4.7's tables, metadata.json and front calibration.jsonl, 1.4.8's six JSON files.
    texts = sorted(name for name in files if not name.endswith(".bin"))
    maps = ["depth"] + (["confidence"] if camera == "rear" else [])
    expected = {"decoded.json", *texts, *(f"color/{i:06d}.png" for i in range(FRAMES)), *(f"{m}/{i:06d}.npy" for m in maps for i in range(FRAMES))}
    assert {str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()} == expected
    for name in texts:
        assert (out / name).read_bytes() == files[name], name
    for i in range(FRAMES):
        assert np.array_equal(cv2.imread(str(out / "color" / f"{i:06d}.png"), cv2.IMREAD_UNCHANGED), rec.color_bgr(i)), i
        assert np.array_equal(np.load(out / "depth" / f"{i:06d}.npy"), depth_maps()[i], equal_nan=True), i
        if camera == "rear":
            assert np.array_equal(np.load(out / "confidence" / f"{i:06d}.npy"), confidence_maps()[i]), i
    assert json.loads((out / "decoded.json").read_text()) == summary
    assert summary["color"]["count"] == summary["depth"]["count"] == FRAMES and summary["copied"] == texts
    assert summary["format_version"] == version and summary["source"] == tar_path.name


@pytest.mark.parametrize("camera, version, depth_format", [("front", "1.4.7", "fdep"), ("rear", "1.4.7", "fdep"), ("front", "1.4.8", "fdep"), ("front", "1.4.8", "hdep"), ("rear", "1.4.8", "fdep"), ("front", "1.5.0.2", "fdep"), ("rear", "1.5.0.2", "fdep"), ("front", "1.5.0.3", "fdep"), ("rear", "1.5.0.3", "fdep"), ("front", "1.5.2", "fdep"), ("rear", "1.5.2", "fdep"), ("front", "1.6.0", "fdep"), ("rear", "1.6.0", "fdep"), ("front", "1.7.0", "fdep"), ("rear", "1.7.0", "fdep")])
def test_inspect(tmp_path: Path, camera: str, version: str, depth_format: str) -> None:
    if depth_format == "fdep":
        tar_path = synthetic_tar(tmp_path, camera, "ITU_R_601_4", version)
    else:
        tar_path = write_tar(tmp_path / f"{recording_id(camera)}.tar", recording_id(camera), float16_depth(members_1_4_8(camera, "ITU_R_601_4")))

    checks = inspect(tar_path)

    # The synthetic frames are too few and too small for the two edge alignments, which may fail; every other check holds on a recording laid out as the format says.
    assert {name for name, ok in checks.items() if not ok} <= {ALIGNMENT_CHECK, SPATIAL_ALIGNMENT_CHECK}, checks
    # 1.4.8 records each frame member's size and SHA-256, and no longer the row strides or calibration.jsonl; 1.5.0.2 also each frame's raw SHA-256.
    assert (SHA256_CHECK in checks) == (version in ("1.4.8", "1.5.0.2")) and (SIZE_CHECK in checks) == (version in ("1.5.0.3", "1.5.2", "1.6.0", "1.7.0")) and (DISTORTION_CHECK in checks) == (version != "1.4.7" and camera == "front") and (LOSSLESS_CHECK in checks) == (version in ("1.5.0.2", "1.5.0.3", "1.5.2", "1.6.0", "1.7.0")), checks
    # Only a 1.7.0 rear recording records active scanning.
    assert (BLUR_LIMIT_CHECK in checks) == (FRAME_COUNTS_CHECK in checks) == (version == "1.7.0" and camera == "rear"), checks
    assert not any("bytes per row" in name or "calibration.jsonl" in name for name in checks) if version != "1.4.7" else any("bytes per row" in name for name in checks), checks


@pytest.mark.parametrize("camera", ["front", "rear"])
def test_reader_1_7_0(tmp_path: Path, camera: str) -> None:
    files = members_1_7_0(camera, "ITU_R_709_2")
    tar_path = write_tar(tmp_path / f"{recording_id(camera)}.tar", recording_id(camera), files)
    rec = Recording(str(tar_path))

    assert rec.format_version == "1.7.0" and rec.encoded
    if camera == "front":
        # The front keeps 1.6.0's files.
        assert rec.rejected is None and rec.imu is None and rec.settings is None and rec.torch_mode is None and rec.frame_counts is None and rec.voxel_counts is None
        assert all(list(r) == COLOR_KEYS["front"] for r in rec.color_rows)
        return
    assert all(list(r) == COLOR_KEYS["rear"] + ACTIVE_SCANNING_KEYS for r in rec.color_rows)
    assert [r["iso"] for r in rec.colors] == ["400", "", "800", "1600"] and [float(r["blur_score_px"]) for r in rec.colors] == ACTIVE_BLUR
    assert [float(r["exposure_cap_s"]) for r in rec.colors] == ACTIVE_CAP and [r["torch_on"] for r in rec.colors] == ["0", "0", "0", "1"]
    assert [float(r["speed_m_per_s"]) for r in rec.colors] == [0.05 * n for n in range(FRAMES)] and [float(r["median_depth_m"]) for r in rec.colors] == [1.0 + 0.1 * n for n in range(FRAMES)]
    # A dropped row keeps every active scanning cell empty.
    assert all(r[k] == "" for r in rec.color_rows if r["index"] == "-1" for k in ACTIVE_SCANNING_KEYS)
    assert [(r["timestamp"], r["reason"], r["blur_score_px"], r["tracking_state"]) for r in rec.rejected] == [(float(TIMES[1]) + 1 / 60, "motion_blur", 4.5, "normal"), (float(TIMES[3]) + 1 / 60, "tracking_limited", None, "limited_excessive_motion")]
    assert np.allclose(rec.rejected[1]["world_from_camera"], np.vstack([pose(3), [0, 0, 0, 1]]), rtol=0, atol=1e-7)
    assert rec.imu["frequency_hz"] == 100 and rec.imu["timestamp"].shape == (IMU_SAMPLES,) and all(rec.imu[k].shape == (IMU_SAMPLES, 3) for k in ("rotation_rate_rad_s", "user_acceleration_g", "gravity_g"))
    assert np.allclose(np.diff(rec.imu["timestamp"]), 0.01) and rec.imu["rotation_rate_rad_s"][2].tolist() == [0.02, 0.0, -0.01]
    assert rec.settings == SETTINGS and rec.torch_mode == "auto" and rec.voxel_counts == {"good": 10, "failed": 3}
    assert rec.frame_counts == {"saved": FRAMES, "rejected": {"motion_blur": 1, "tracking_limited": 1, "no_scene_depth": 0, "writer_busy": 0}}


@pytest.mark.parametrize("change", ["missing_imu", "rejected_poses", "settings", "frame_key", "reason", "rejected_on_1_6_0"])
def test_reader_rejects_other_1_7_0_tars(tmp_path: Path, change: str) -> None:
    files = members_1_7_0("rear", "ITU_R_709_2")
    color, extrinsics = json.loads(files["color_frames_metadata.json"]), json.loads(files["extrinsics.json"])
    if change == "missing_imu":
        del files["imu.json"]
    elif change == "rejected_poses":
        # One pose fewer than rejected windows.
        files = with_json(files, "extrinsics.json", {"rejected_poses": extrinsics["rejected_poses"][:1]})
    elif change == "settings":
        files = with_json(files, "scan_metadata.json", {"settings": {k: v for k, v in SETTINGS.items() if k != "iso_hold_s"}})
    elif change == "frame_key":
        # speed_m_s, the key the app does not write.
        color["frames"][0]["speed_m_s"] = color["frames"][0].pop("speed_m_per_s")
        files = with_json(files, "color_frames_metadata.json", {"frames": color["frames"]})
    elif change == "reason":
        color["rejected"][0]["reason"] = "late"
        files = with_json(files, "color_frames_metadata.json", {"rejected": color["rejected"]})
    else:
        # A 1.6.0 recording records no active scanning.
        files = with_json(files, "scan_metadata.json", {"format_version": "1.6.0"})
    tar_path = write_tar(tmp_path / "recording.tar", recording_id("rear"), files)

    with pytest.raises(AssertionError):
        Recording(tar_path)


@pytest.mark.parametrize("change", ["blur", "counts"])
def test_inspect_fails_1_7_0(tmp_path: Path, change: str) -> None:
    files = members_1_7_0("rear", "ITU_R_601_4")
    if change == "blur":
        # A saved frame above the 3.0 px limit, which the app never saves.
        color = json.loads(files["color_frames_metadata.json"])
        color["frames"][1]["blur_score_px"] = 3.5
        files = with_json(files, "color_frames_metadata.json", {"frames": color["frames"]})
        failing = BLUR_LIMIT_CHECK
    else:
        files = with_json(files, "scan_metadata.json", {"frame_counts": {"saved": FRAMES, "rejected": {"motion_blur": 2, "tracking_limited": 1, "no_scene_depth": 0, "writer_busy": 0}}})
        failing = FRAME_COUNTS_CHECK

    checks = inspect(write_tar(tmp_path / "recording.tar", recording_id("rear"), files))

    assert {name for name, ok in checks.items() if not ok} - {ALIGNMENT_CHECK, SPATIAL_ALIGNMENT_CHECK} == {failing}, checks


@pytest.mark.parametrize("version", ["1.6.0", "1.7.0"])
def test_blur_scores(tmp_path: Path, version: str) -> None:
    rec = Recording(synthetic_tar(tmp_path, "rear", "ITU_R_709_2", version))

    scores = blur_scores(rec)

    # Rear color frames 0 to 3 are instants 0, 1, 3 and 4; depth maps 0 to 3 instants 0, 1, 2 and 4, so color frame 2 has no same-instant depth.
    instants, depth_of = [0, 1, 3, 4], {0: 0, 1: 1, 3: 3}
    maps = depth_maps()
    assert [s["index"] for s in scores] == list(range(FRAMES))
    assert all(scores[0][k] is None for k in ("omega_rad_s", "v_m_per_s", "blur_score_px"))
    for n in range(1, FRAMES):
        a, b = pose(instants[n - 1]), pose(instants[n])
        dt = float(TIMES[instants[n]]) - float(TIMES[instants[n - 1]])
        # The relative rotation's angle, from its axis-angle vector.
        rotation, _ = cv2.Rodrigues(a[:, :3].astype(np.float64).T @ b[:, :3].astype(np.float64))
        omega, v = float(np.linalg.norm(rotation)) / dt, float(np.linalg.norm(b[:, 3].astype(np.float64) - a[:, 3])) / dt
        assert np.isclose(scores[n]["omega_rad_s"], omega, rtol=1e-5) and np.isclose(scores[n]["v_m_per_s"], v, rtol=1e-5), (n, scores[n], omega, v)
        if n not in depth_of:
            assert scores[n]["median_depth_m"] is None and scores[n]["blur_score_px"] is None
            continue
        # Rear depth comes with confidence: Z is the median of the high-confidence readings, all within the 0.3 to 4.0 m range here.
        m, c = maps[depth_of[n]], confidence_maps()[depth_of[n]]
        z = float(np.median(m[np.isfinite(m) & (m > 0) & (c == 2)].astype(np.float64)))
        fx = float(color_intrinsics(instants[n])[0])
        assert np.isclose(scores[n]["median_depth_m"], z) and np.isclose(scores[n]["blur_score_px"], 1 / 120 * fx * (omega + v / z), rtol=1e-5), (n, scores[n])
    # Only 1.7.0 records the caps: frame 2's 1/250 s is shorter than its 1/120 s exposure.
    assert [f["index"] for f in over_cap(rec)] == ([2] if version == "1.7.0" else [])


def test_blur_depth() -> None:
    depth = np.array([[0.04, 0.05, 1.5], [2.0, np.nan, 0.0]], np.float32)
    # Only the high-confidence readings count: 1.5 and 2.0, NaN and 0 being no reading.
    assert np.isclose(blur_depth(depth, np.array([[0, 1, 2], [2, 2, 2]], np.uint8), (0.3, 4.0)), 1.75)
    # Held within the range at both ends.
    assert blur_depth(depth, np.array([[2, 2, 0], [0, 0, 0]], np.uint8), (0.3, 4.0)) == 0.3
    assert blur_depth(depth * 10, np.array([[0, 0, 2], [2, 0, 0]], np.uint8), (0.3, 4.0)) == 4.0
    # No high-confidence reading: the far end, as in sunlight.
    assert blur_depth(depth, np.zeros((2, 3), np.uint8), (0.3, 4.0)) == 4.0
    # Without confidence: the median of every reading, None when there is none.
    assert np.isclose(blur_depth(depth, None, (0.3, 4.0)), 0.775)
    assert blur_depth(np.full((2, 3), np.nan, np.float32), None, (0.3, 4.0)) is None


def test_blur_scores_refuses_front(tmp_path: Path) -> None:
    with pytest.raises(AssertionError):
        blur_scores(Recording(synthetic_tar(tmp_path, "front", "ITU_R_709_2", "1.7.0")))


@pytest.mark.parametrize("camera", ["front", "rear"])
def test_inspect_fails_1_5_0_2_wrong_raw_sha256(tmp_path: Path, camera: str) -> None:
    files = members_1_5_0_2(camera, "ITU_R_601_4")
    color = json.loads(files["color_frames_metadata.json"])
    # Well formed, but another frame's: as if frame 2 had decoded to other bytes than the app encoded.
    color["frames"][2]["raw_sha256"] = color["frames"][1]["raw_sha256"]
    files = with_json(files, "color_frames_metadata.json", {"frames": color["frames"]})

    checks = inspect(write_tar(tmp_path / "recording.tar", recording_id(camera), files))

    assert {name for name, ok in checks.items() if not ok} - {ALIGNMENT_CHECK, SPATIAL_ALIGNMENT_CHECK} == {LOSSLESS_CHECK}, checks


@pytest.mark.parametrize("change", ["sha256", "distortion_run"])
def test_inspect_fails_1_4_8(tmp_path: Path, change: str) -> None:
    files = members_1_4_8("front", "ITU_R_601_4")
    if change == "sha256":
        # Well formed, so the reader opens the recording, but another file's.
        files = with_json(files, "depth_frames_metadata.json", {"sha256": hashlib.sha256(b"other bytes").hexdigest()})
        failing = SHA256_CHECK
    else:
        # Depth frame 3 in no run, as if its map had come without a calibration.
        runs = distortions(DEPTH_WIDTH, DEPTH_HEIGHT)
        runs[1]["frame_ranges"] = [[2, 2]]
        files = with_json(files, "depth_intrinsics.json", {"distortions": runs})
        failing = DISTORTION_CHECK

    checks = inspect(write_tar(tmp_path / "recording.tar", recording_id("front"), files))

    assert {name for name, ok in checks.items() if not ok} - {ALIGNMENT_CHECK, SPATIAL_ALIGNMENT_CHECK} == {failing}, checks


@pytest.mark.parametrize("patch", [6, PATCH])
def test_inspect_rear_calibration(tmp_path: Path, patch: int) -> None:
    checks = inspect(write_tar(tmp_path / "recording.tar", recording_id("rear"), members("rear", "ITU_R_601_4", patch)))

    # Apps 1.4.4 to 1.4.6 recorded the rear's avfoundation_calibration, which is checked there and nowhere else.
    calibration = [name for name in checks if "avfoundation_calibration" in name]
    assert (len(calibration) == 1 and checks[calibration[0]]) if patch <= 6 else not calibration, checks


def test_spatial_alignment(tmp_path: Path) -> None:
    rec = Recording(write_tar(tmp_path / "aligned.tar", recording_id("rear"), aligned_members(0)))
    fattened_rec = Recording(write_tar(tmp_path / "fattened.tar", recording_id("rear"), aligned_members(1)))

    recorded = spatial_alignment(rec)
    # The pixel-center origin on both axes puts cx_d 0.5 * (1 - sx) = 0.375 depth px before the recorded one, which dx = -0.375 takes back, and leaves cy_d as recorded.
    pixel_center = spatial_alignment(rec, pixel_center_intrinsics)
    # Plain scaling on both axes leaves cx_d as recorded and puts cy_d 0.5 * (1 - sy) = 0.375 depth px past the recorded one, which dy = +0.375 takes back.
    plain = spatial_alignment(rec, plain_intrinsics)
    # A depth focal length 2% too long maps each depth pixel 2% too near the color principal point, which the scale k = 1.02 takes back.
    long_focal = spatial_alignment(rec, lambda d: [1.02 * float(d["fx"]), 1.02 * float(d["fy"]), float(d["cx"]), float(d["cy"])])
    # Near rectangles grown by one depth px move each + edge (far to near) back one px, taken back by d = +1, and each - edge forward one, taken back by d = -1: fattening +1 on both axes and no shift.
    fattened = spatial_alignment(fattened_rec)

    assert recorded["frames"] == ALIGNED_PAIRS and recorded["aligned"], recorded
    assert abs(recorded["k_median"] - 1) <= 0.005 and abs(recorded["dx_median"]) <= 0.15 and abs(recorded["dy_median"]) <= 0.15, recorded
    assert abs(recorded["fattening_x_median"]) <= 0.1 and abs(recorded["fattening_y_median"]) <= 0.1, recorded
    assert abs(pixel_center["dx_median"] + 0.375) <= 0.1 and abs(pixel_center["dy_median"]) <= 0.1 and not pixel_center["aligned"], pixel_center
    assert abs(plain["dx_median"]) <= 0.1 and abs(plain["dy_median"] - 0.375) <= 0.1 and not plain["aligned"], plain
    assert abs(long_focal["k_median"] - 1.02) <= 0.005 and not long_focal["aligned"], long_focal
    assert abs(fattened["dx_median"]) <= 0.1 and abs(fattened["dy_median"]) <= 0.1, fattened
    assert abs(fattened["fattening_x_median"] - 1) <= 0.2 and abs(fattened["fattening_y_median"] - 1) <= 0.2, fattened


@contextlib.contextmanager
def receiver() -> Iterator[int]:
    """Runs server/receive.py's handler on a free local port, yielding the port; on leaving, stops it once every request's thread is done."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(TOKEN))
    # Request threads that are not daemons are joined by server_close, so a request's work after its reply is done on leaving.
    server.daemon_threads = False
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def put(port: int, path: str, body: bytes, sha256: str, data_root: Optional[str]) -> int:
    """PUTs body to the receiver's path with TOKEN, the given X-Content-SHA256 and, when given, X-Data-Root, and returns the reply's status."""
    connection = http.client.HTTPConnection("127.0.0.1", port)
    connection.request("PUT", path, body, {"X-Upload-Token": TOKEN, "X-Content-SHA256": sha256} | ({} if data_root is None else {"X-Data-Root": data_root}))
    status = connection.getresponse().status
    connection.close()
    return status


def stored(port: int, scan_id: str, data_root: Optional[str], token: str = TOKEN) -> Tuple[int, Dict]:
    """GETs the receiver's /stored/<scan_id> with the token and, when given, X-Data-Root, and returns the reply's status and body."""
    return get(port, f"/stored/{scan_id}", data_root, token)


def get(port: int, path: str, data_root: Optional[str], token: str = TOKEN) -> Tuple[int, Dict]:
    """GETs the receiver's path with the token and, when given, X-Data-Root, and returns the reply's status and body."""
    connection = http.client.HTTPConnection("127.0.0.1", port)
    connection.request("GET", path, headers={"X-Upload-Token": token} | ({} if data_root is None else {"X-Data-Root": data_root}))
    response = connection.getresponse()
    reply = (response.status, json.loads(response.read()))
    connection.close()
    return reply


def upload(port: int, key: str, rec_id: str, files: Dict[str, bytes], data_root: str) -> List[int]:
    """PUTs a recording as the app uploads it, under the phone's key into data_root: each frames file in segments of at most 37 bytes and each JSON file whole, each with its SHA-256, then its manifest naming rec_id, and returns the replies' statuses."""
    segments = {name: [data[i:i + 37] for i in range(0, len(data), 37)] for name, data in files.items() if name.endswith(".bin")}
    uploads = {f"{name}.{i:06d}": part for name, parts in segments.items() for i, part in enumerate(parts)} | {name: data for name, data in files.items() if not name.endswith(".bin")}

    def described(name: str, data: bytes) -> Dict:
        return {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    members = [{"name": name, "segments": [described(f"{name}.{i:06d}", part) for i, part in enumerate(segments[name])]} if name in segments else described(name, data) for name, data in files.items()]
    manifest = json.dumps({"scan_id": rec_id, "members": members}).encode()
    return [put(port, f"/upload/{key}/{name}", data, hashlib.sha256(data).hexdigest(), data_root) for name, data in (uploads | {"manifest.json": manifest}).items()]


@pytest.mark.parametrize("camera", ["front", "rear"])
def test_receiver(tmp_path: Path, camera: str) -> None:
    files = members_1_5_0_3(camera, "ITU_R_601_4")
    rec_id = recording_id(camera)
    # The phone's key for the recording, fixed before its name is.
    key = "6F1C2D3E-4A5B-4C6D-8E7F-901A2B3C4D5E"
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "file").write_text("not a directory")
    segment, segment_sha256 = files["color_frames.bin"][:37], hashlib.sha256(files["color_frames.bin"][:37]).hexdigest()

    with receiver() as port:
        wrong_hash = put(port, f"/upload/{key}/color_frames.bin.000000", segment, hashlib.sha256(b"other bytes").hexdigest(), str(root))
        # A frames file whole, and a name no file has.
        unknown_names = [put(port, f"/upload/{key}/{name}", segment, segment_sha256, str(root)) for name in ("color_frames.bin", "color.bin.000000")]
        # No data root, a relative one, one with "..", one that does not exist, and a file.
        bad_roots = [put(port, f"/upload/{key}/color_frames.bin.000000", segment, segment_sha256, data_root) for data_root in (None, "root", f"{root}/../root", str(tmp_path / "missing"), str(tmp_path / "file"))]
        before = stored(port, rec_id, str(root))
        statuses = upload(port, key, rec_id, files, str(root))
        # The receiver writes the recording's archive after replying to its manifest, so the phone asks until it is there.
        for _ in range(100):
            after = stored(port, rec_id, str(root))
            if after[1]["stored"]:
                break
            time.sleep(0.05)
        refused = [stored(port, rec_id, None)[0], stored(port, rec_id, "root")[0], stored(port, rec_id, str(root), token="other")[0]]
        listed = get(port, "/recordings", str(root))
        listing_refused = [get(port, "/recordings", None)[0], get(port, "/recordings", str(root), token="other")[0]]

    archive = root / f"{rec_id}.tar"
    assert wrong_hash == 400 and unknown_names == [404, 404] and bad_roots == [400] * 5 and set(statuses) == {200}
    assert before == (200, {"stored": False}) and after == (200, {"stored": True}) and refused == [400, 400, 403]
    # The data root's one recording, with what its scan_metadata.json says of it.
    scan = json.loads(files["scan_metadata.json"])
    assert listed == (200, {"recordings": [{"scan_id": rec_id, "size": (root / f"{rec_id}.tar").stat().st_size} | {key: scan.get(key) for key in ("name", "start_time_utc", "duration_s", "camera", "author")}]}) and listing_refused == [400, 403]
    # A GNU tar named by the manifest's scan_id, holding exactly the recording's files under it in order, each frames file its segments joined, byte for byte.
    assert archive.read_bytes()[257:265] == b"ustar  \x00"
    with tarfile.open(archive) as tar:
        assert [m.name for m in tar.getmembers()] == [f"{rec_id}/{name}" for name in files]
        assert all(tar.extractfile(f"{rec_id}/{name}").read() == data for name, data in files.items())
    # The recording's staging directory is gone, nothing else is left in the data root, and no request wrote outside it.
    assert sorted(p.name for p in root.iterdir()) == [".staging", archive.name] and not any((root / ".staging").iterdir())
    assert sorted(p.name for p in tmp_path.iterdir()) == ["file", "root"]
    rec = Recording(archive)
    assert (rec.scan_id, rec.format_version) == (rec_id, "1.5.0.3") and all(np.array_equal(rec.color[i], frame) for i, frame in enumerate(color_frames()))
    stored_bytes, stored_stat = archive.read_bytes(), archive.stat()

    with receiver() as port:
        again = upload(port, key, rec_id, files, str(root))

    # Uploaded again, the recording is not stored over the one there; its upload stays staged.
    assert set(again) == {200}
    assert archive.read_bytes() == stored_bytes and (archive.stat().st_ino, archive.stat().st_mtime_ns) == (stored_stat.st_ino, stored_stat.st_mtime_ns)
    assert sorted(p.name for p in root.iterdir()) == [".staging", archive.name] and (root / ".staging" / key / "manifest.json").is_file()
