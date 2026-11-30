#!/usr/bin/env python3
"""Turn a stretch of real AnyVisLoc photos into a smooth flight video.

    python scripts/make_flight_video.py --scene data/AnyVisLoc/Scene_10

Writes demo/<scene>_flight.mp4 and demo/<scene>_flight_gt.jsonl (per-frame
truth in the replay sidecar shape: lat, lon, alt_agl_m, roll/pitch/yaw, fx/fy/cx/cy).
Played through the `file` feed with `gps.source: replay`, the system receives
it exactly as it would a camera plus a flight controller: frames at a fixed
rate, each with the vehicle's altitude and attitude.

WHAT IS REAL AND WHAT IS NOT
----------------------------
Unlike demo/flight.mp4, no frame is cut from the reference map: every pixel
comes from the UAV's own photos, and the default reference is the scene's
older satellite map, so this is the hard case and not a picture matched against
itself. But a survey camera takes a photo every ~8 m, not a video, so the
frames BETWEEN two photos are synthesised: the image motion between the pair is
estimated (SIFT + RANSAC similarity), both photos are warped to the in-between
view and blended, and the truth is interpolated the same way. Every
`--steps`-th frame is an untouched photo, flagged `real_photo: true` in the
sidecar with its `sample_id`; quote accuracy from those rows only. The
in-between frames are honest images of the ground but their truth is an
interpolation, good to roughly the dataset's own pose noise.
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from geoanchor.data_layer import anyvisloc as A  # noqa: E402


def longest_run(frames: list, kept: set) -> list:
    best, cur = [], []
    for p in frames:
        if p in kept:
            cur.append(p)
        else:
            best, cur = (cur if len(cur) > len(best) else best), []
    return cur if len(cur) > len(best) else best


def similarity(a: np.ndarray, b: np.ndarray, sift, work_px: int = 640):
    """2x3 similarity mapping pixels of a onto b, or None. Estimated at reduced
    size for speed, returned at full resolution."""
    k = work_px / max(a.shape[:2])
    ga = cv2.cvtColor(cv2.resize(a, None, fx=k, fy=k, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(cv2.resize(b, None, fx=k, fy=k, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    ka, da = sift.detectAndCompute(ga, None)
    kb, db = sift.detectAndCompute(gb, None)
    if da is None or db is None or len(ka) < 20 or len(kb) < 20:
        return None, 0
    m = cv2.BFMatcher(cv2.NORM_L2).knnMatch(da, db, k=2)
    good = [x[0] for x in m if len(x) == 2 and x[0].distance < 0.75 * x[1].distance]
    if len(good) < 20:
        return None, len(good)
    pa = np.float32([ka[g.queryIdx].pt for g in good]) / k
    pb = np.float32([kb[g.trainIdx].pt for g in good]) / k
    M, inl = cv2.estimateAffinePartial2D(pa, pb, method=cv2.RANSAC, ransacReprojThreshold=4.0,
                                         maxIters=4000, confidence=0.999)
    n = int(inl.sum()) if inl is not None else 0
    return (M if n >= 25 else None), n


def about_centre(M: np.ndarray, c: np.ndarray) -> tuple:
    """Write x' = M x as x' - c = s R(theta) (x - c) + d."""
    s = math.hypot(M[0, 0], M[1, 0])
    th = math.atan2(M[1, 0], M[0, 0])
    d = M[:, :2] @ c + M[:, 2] - c
    return s, th, d


def compose(s: float, th: float, d: np.ndarray, c: np.ndarray) -> np.ndarray:
    R = s * np.array([[math.cos(th), -math.sin(th)], [math.sin(th), math.cos(th)]])
    return np.hstack([R, (c + d - R @ c).reshape(2, 1)])


def inv2x3(M: np.ndarray) -> np.ndarray:
    return cv2.invertAffineTransform(M)


def mul2x3(A_: np.ndarray, B: np.ndarray) -> np.ndarray:
    """A_ o B (apply B first)."""
    A3 = np.vstack([A_, [0, 0, 1]])
    B3 = np.vstack([B, [0, 0, 1]])
    return (A3 @ B3)[:2]


def lerp_angle(a: float, b: float, t: float) -> float:
    return a + t * (((b - a) + 180.0) % 360.0 - 180.0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scene", default="data/AnyVisLoc/Scene_10")
    ap.add_argument("--mode", default="satellite", help="map whose georeference gives lat/lon")
    ap.add_argument("--first", default=None, help="first photo, e.g. L10_0116 (default: longest in-envelope run)")
    ap.add_argument("--last", default=None)
    ap.add_argument("--steps", type=int, default=10, help="video frames per photo interval")
    ap.add_argument("--fps", type=float, default=10.0)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    scene = (REPO / a.scene).resolve() if not Path(a.scene).is_absolute() else Path(a.scene)
    georef = A.load_georeference(scene, a.mode)
    frames = A.list_frames(scene)
    if a.first:
        names = [p.stem for p in frames]
        i0 = names.index(a.first)
        i1 = names.index(a.last) if a.last else len(frames) - 1
        run = frames[i0:i1 + 1]
    else:
        run = longest_run(frames, set(A.envelope_filter(frames, georef, 50, 100, 80)))
    if len(run) < 2:
        print("need at least two photos")
        return 2

    out = Path(a.out) if a.out else REPO / "demo" / f"{scene.name.lower()}_flight.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    gt_path = out.with_name(out.stem + "_gt.jsonl")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("ffmpeg not found")
        return 2

    first, m0 = A.read_frame(run[0], georef)
    H, W = first.shape[:2]
    c = np.array([(W - 1) / 2.0, (H - 1) / 2.0])
    # libx264 at CRF 18: visually lossless and decodable everywhere, including
    # the cv2.VideoCapture the file feed uses.
    enc = subprocess.Popen(
        [ffmpeg, "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{W}x{H}", "-r", f"{a.fps:g}", "-i", "-", "-c:v", "libx264", "-preset", "medium",
         "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)],
        stdin=subprocess.PIPE)
    sift = cv2.SIFT_create(nfeatures=3000)
    rows, n_frame, fallbacks = [], 0, 0

    def emit(img, meta_a, meta_b, t, real_id=None):
        nonlocal n_frame
        enc.stdin.write(np.ascontiguousarray(img).tobytes())
        r = {"t": round(n_frame / a.fps, 3),
             "lat": meta_a["lat"] + t * (meta_b["lat"] - meta_a["lat"]),
             "lon": meta_a["lon"] + t * (meta_b["lon"] - meta_a["lon"]),
             "alt_agl_m": meta_a["alt_agl_m"] + t * (meta_b["alt_agl_m"] - meta_a["alt_agl_m"]),
             "roll_deg": lerp_angle(meta_a["roll_deg"], meta_b["roll_deg"], t),
             "pitch_deg": meta_a["pitch_deg"] + t * (meta_b["pitch_deg"] - meta_a["pitch_deg"]),
             "yaw_deg": lerp_angle(meta_a["yaw_deg"], meta_b["yaw_deg"], t) % 360.0,
             "fx_px": meta_a["fx_px"], "fy_px": meta_a["fy_px"],
             "cx_px": meta_a["cx_px"], "cy_px": meta_a["cy_px"],
             "fix_type": 3, "satellites": 0,
             "real_photo": real_id is not None}
        r["view_angle_deg"] = 90.0 - abs(r["pitch_deg"])
        if real_id is not None:
            r["sample_id"] = real_id
        rows.append(r)
        n_frame += 1

    img_a, meta_a = first, m0
    for k in range(1, len(run)):
        img_b, meta_b = A.read_frame(run[k], georef)
        M, n_inl = similarity(img_a, img_b, sift)
        emit(img_a, meta_a, meta_b, 0.0, real_id=meta_a["sample_id"])
        if M is None:
            fallbacks += 1          # too little overlap to warp: a plain crossfade
            for j in range(1, a.steps):
                t = j / a.steps
                emit(cv2.addWeighted(img_a, 1 - t, img_b, t, 0), meta_a, meta_b, t)
        else:
            s, th, d = about_centre(M, c)
            Minv = inv2x3(M)
            ones = np.ones((H, W), np.float32)
            for j in range(1, a.steps):
                t = j / a.steps
                St = compose(s ** t, th * t, d * t, c)          # photo a -> view t
                Sb = mul2x3(St, Minv)                           # photo b -> view t
                wa = cv2.warpAffine(img_a, St, (W, H), flags=cv2.INTER_LINEAR).astype(np.float32)
                wb = cv2.warpAffine(img_b, Sb, (W, H), flags=cv2.INTER_LINEAR).astype(np.float32)
                ma = cv2.warpAffine(ones, St, (W, H)) * (1 - t)
                mb = cv2.warpAffine(ones, Sb, (W, H)) * t
                den = np.maximum(ma + mb, 1e-6)
                blend = (wa * ma[..., None] + wb * mb[..., None]) / den[..., None]
                emit(np.clip(blend, 0, 255).astype(np.uint8), meta_a, meta_b, t)
        img_a, meta_a = img_b, meta_b
        if k % 20 == 0:
            print(f"  {k}/{len(run) - 1} photo pairs, {n_frame} frames, last pair {n_inl} inliers", flush=True)
    emit(img_a, meta_a, meta_a, 0.0, real_id=meta_a["sample_id"])
    enc.stdin.close()
    if enc.wait() != 0:
        print("ffmpeg failed")
        return 2
    gt_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    print(f"{out.relative_to(REPO) if out.is_relative_to(REPO) else out}: {n_frame} frames at "
          f"{a.fps:g} fps ({n_frame / a.fps:.0f} s), {W}x{H}, from {len(run)} photos "
          f"{run[0].stem}..{run[-1].stem}; {fallbacks} pairs crossfaded for lack of overlap")
    print(f"{gt_path.relative_to(REPO) if gt_path.is_relative_to(REPO) else gt_path}: per-frame truth, "
          f"{sum(r['real_photo'] for r in rows)} rows are untouched photos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
