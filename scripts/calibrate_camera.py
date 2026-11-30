#!/usr/bin/env python3
"""Calibrate the camera against a chessboard shown ON A SCREEN. No printer, no ruler.

    python scripts/make_chessboard.py          # then display it full-screen
    python scripts/calibrate_camera.py         # move the camera around; it auto-captures
    python scripts/calibrate_camera.py --apply configs/camera.yaml

WHY NO RULER
------------
`cv2.calibrateCamera` returns fx in PIXELS, and fx is invariant to the assumed
physical square size: scale every object point by k and the solved translation
scales by k while fx does not move. Verified numerically against synthetic
views -- assuming 0.025, 1.0 and 137.0 returns fx identical to three decimal
places. So this assumes 1.0 and never asks how big your squares are. It is the
extrinsics that would need a real measurement, and nothing here uses them.

WHY RESOLUTION IS NOT OPTIONAL
------------------------------
fx scales with image width. A calibration done at 640x480 is wrong by 2x for a
pipeline running 1280x720. This defaults to the same 1280x720 MJPG the data
layer uses and records the size it actually got, and `--apply` refuses to write
intrinsics whose capture size does not match the config's.

WHAT MAKES A CALIBRATION GOOD
-----------------------------
Not the number of views -- the DIVERSITY of them. fx and Z trade off against
each other in a single frontal view, and only oblique views separate them. So
this rejects a frame whose corner geometry is too close to one already banked,
and it reports the spread it achieved. Tilt the camera left, right, up, down
and roll it; work the board into all four corners of the frame as well as the
middle; vary the distance.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

try:
    import cv2
    import numpy as np
except ImportError as exc:                       # noqa: E722
    raise SystemExit(
        f"{exc}\n\n"
        "This needs the project virtualenv, which carries OpenCV:\n"
        "    cd %s && source .venv/bin/activate\n"
        "then re-run. (`python3` on its own is the system interpreter and does\n"
        "not have cv2 -- this is the most common way to trip over these scripts.)"
        % Path(__file__).resolve().parent.parent)

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

FLAGS = (cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE |
         cv2.CALIB_CB_FAST_CHECK)
TERM = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 0.001)


def _cov(cov: dict, need: int) -> str:
    return " ".join(f"{k}{'ok' if v >= need else f'{v}/{need}'}" for k, v in cov.items())


def object_points(nx: int, ny: int) -> np.ndarray:
    """Unit squares. See the module docstring: the scale cancels out of fx."""
    p = np.zeros((nx * ny, 3), np.float32)
    p[:, :2] = np.mgrid[0:nx, 0:ny].T.reshape(-1, 2)
    return p


def foreshortening(corners: np.ndarray, nx: int, ny: int) -> tuple:
    """Signed tilt of the board about each axis, from edge foreshortening alone.

    THIS IS THE WHOLE BALLGAME AND THE FIRST VERSION GOT IT WRONG. A planar
    target cannot separate focal length from distance in a frontal view: make
    the board twice as far and the lens twice as long and the image is
    identical. Only PERSPECTIVE breaks the tie -- the near edge subtending more
    pixels than the far one. Bank twenty views by sliding the camera sideways
    and every one of them is the same degenerate observation; the solver then
    runs the focal length off to infinity with compensating distortion, which
    is exactly what happened here on 8 Sept: fx = 47308 on a 1280 px frame, an
    implied 1.55 degree field of view, and radial terms of 3e8.

    Measuring it needs no intrinsics: in a frontal view opposite edges of the
    board are the same length in the image, and tilt makes them differ. The log
    ratio is signed, so it also says WHICH WAY the board is tilted, which is
    what lets the caller ask for coverage in all four directions rather than
    twenty views leaning the same way.
    """
    g = corners.reshape(ny, nx, 2)
    top = np.linalg.norm(g[0, -1] - g[0, 0])
    bottom = np.linalg.norm(g[-1, -1] - g[-1, 0])
    left = np.linalg.norm(g[-1, 0] - g[0, 0])
    right = np.linalg.norm(g[-1, -1] - g[0, -1])
    return (float(np.log(top / bottom)), float(np.log(left / right)))


def novelty(corners: np.ndarray, banked: list, min_shift: float) -> bool:
    """Different enough from every banked view to be worth keeping?"""
    c = corners.reshape(-1, 2)
    for b in banked:
        if np.linalg.norm(c - b.reshape(-1, 2), axis=1).mean() < min_shift:
            return False
    return True


def tilt_coverage(tilts: list, thresh: float) -> dict:
    """Which of the four tilt directions the banked set actually contains."""
    # tx is log(top edge / bottom edge), so it reports tilt about the
    # HORIZONTAL axis -- up and down. ty is log(left / right) and reports tilt
    # about the vertical axis. Getting these the wrong way round only mislabels
    # the prompt, but the prompt is the whole point of measuring it.
    return {"up":    sum(1 for x, _ in tilts if x >= thresh),
            "down":  sum(1 for x, _ in tilts if x <= -thresh),
            "left":  sum(1 for _, y in tilts if y >= thresh),
            "right": sum(1 for _, y in tilts if y <= -thresh)}


def sanity(fx: float, fy: float, width: int, rms: float) -> list:
    """Reasons this calibration must not be written into a config.

    A degenerate solve does not announce itself -- it returns a clean-looking
    matrix and an rms that can even be small. These are the three tells.
    """
    bad = []
    if not (0.3 <= fx / width <= 4.0):
        import math
        fov = 2 * math.degrees(math.atan(width / (2 * fx)))
        bad.append(f"fx/width = {fx/width:.2f}, outside the 0.3-4.0 any real lens "
                   f"gives (that is a {fov:.2f} deg horizontal field of view)")
    if abs(fx - fy) / fx > 0.05:
        bad.append(f"fx and fy differ by {abs(fx-fy)/fx*100:.1f}%, over 5% -- real "
                   f"sensors have near-square pixels")
    if rms > 1.0:
        bad.append(f"rms reprojection error {rms:.3f} px, over 1.0")
    return bad


class _Source:
    """One read() -> (ok, frame) for either camera kind.

    A ribbon (CSI) camera is read through the data layer's own CsiFeed, so the
    calibration is taken in exactly the sensor mode and crop the pipeline will
    run in: on the IMX477, 1280x720 comes from a cropped sensor mode, and
    intrinsics measured in any other mode would be wrong for it."""

    def __init__(self, a):
        self.kind = a.source
        if a.source == "csi":
            from geoanchor.data_layer.feed import open_feed, FeedError
            try:
                self.feed = open_feed({"type": "csi", "camera": a.device, "width": a.width,
                                       "height": a.height, "fps": 30.0})
            except FeedError as exc:
                raise SystemExit(f"{exc.code}: {exc}")
            d = self.feed.describe()
            self.size, self.desc = (d["width"], d["height"]), d
            return
        self.cap = cv2.VideoCapture(a.device)
        if not self.cap.isOpened():
            raise SystemExit(f"cannot open /dev/video{a.device}")
        if a.fourcc:
            self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*a.fourcc))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, a.width)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, a.height)
        self.size = (int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                     int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        self.desc = {"kind": "uvc", "device": a.device}

    def read(self):
        if self.kind == "csi":
            frame, _, _ = self.feed.read()
            return frame is not None, frame
        return self.cap.read()

    def release(self):
        if self.kind == "csi":
            self.feed.close()
        else:
            self.cap.release()


class _Preview:
    """What the camera sees, over HTTP, for the person holding the board.

    Calibration is done by someone standing at the camera, not at this
    terminal, so the progress lines are drawn onto the picture and served as an
    MJPEG stream on --preview-port: open http://<board>:<port>/ on a laptop or
    phone. /chessboard serves docs/chessboard.png full-screen, for the device
    that shows the pattern."""

    def __init__(self, port: int, board_png: Path):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.jpeg, self.lock = None, threading.Lock()
        prev = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, body: bytes, ctype: str):
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/chessboard.png" and board_png.exists():
                    return self._send(board_png.read_bytes(), "image/png")
                if self.path == "/chessboard":
                    return self._send(b"<!doctype html><meta name=viewport content='width=device-width'>"
                                      b"<title>Chessboard</title><body style='margin:0;background:#fff;"
                                      b"display:flex;align-items:center;justify-content:center;height:100vh'>"
                                      b"<img src='/chessboard.png' style='max-width:100vw;max-height:100vh'>",
                                      "text/html")
                if self.path == "/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=f")
                    self.end_headers()
                    try:
                        while True:
                            with prev.lock:
                                j = prev.jpeg
                            if j:
                                self.wfile.write(b"--f\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                                 + str(len(j)).encode() + b"\r\n\r\n" + j + b"\r\n")
                            time.sleep(0.12)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                return self._send(b"<!doctype html><meta name=viewport content='width=device-width'>"
                                  b"<title>Camera calibration</title><body style='margin:0;background:#0d1117;"
                                  b"color:#e6edf3;font:16px system-ui'><img src='/stream' style='width:100%'>"
                                  b"<p style='padding:8px 12px'>Show the chessboard from "
                                  b"<a style='color:#7fa6cc' href='/chessboard'>/chessboard</a> "
                                  b"full-screen on another device.</p>", "text/html")

        self.server = ThreadingHTTPServer(("0.0.0.0", port), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def update(self, frame, lines, corners=None, pattern=None, found=False):
        k = 960.0 / frame.shape[1]
        img = cv2.resize(frame, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
        if corners is not None:
            cv2.drawChessboardCorners(img, pattern, corners * k, found)
        y = 28
        for text in lines:
            cv2.putText(img, text, (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 4, cv2.LINE_AA)
            cv2.putText(img, text, (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 1, cv2.LINE_AA)
            y += 28
        ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if ok:
            with self.lock:
                self.jpeg = j.tobytes()

    def close(self):
        self.server.shutdown()


def focus(a, src, prev) -> int:
    """Stream the picture with its sharpness so the lens can be set by hand.
    Higher is sharper; turn the focus ring for the peak, then back off a hair."""
    t0, best = time.time(), 0.0
    while time.time() - t0 < a.timeout:
        ok, frame = src.read()
        if not ok:
            continue
        g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        sharp = float(cv2.Laplacian(g, cv2.CV_64F).var())
        best = max(best, sharp)
        mean = float(g.mean())
        expo = "too dark" if mean < 50 else "too bright" if mean > 205 else "ok"
        lines = [f"FOCUS  sharpness {sharp:7.1f}   best so far {best:7.1f}",
                 f"brightness {mean:5.0f} ({expo})   {src.size[0]}x{src.size[1]}"]
        if prev:
            prev.update(frame, lines)
        print(f"\r  {lines[0]}   {lines[1]}   ", end="", flush=True)
    print()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["uvc", "csi"], default="uvc",
                    help="uvc: a USB camera; csi: a Raspberry Pi ribbon camera, through the data layer's CsiFeed")
    ap.add_argument("--device", type=int, default=0, help="/dev/videoN for uvc, camera index for csi")
    ap.add_argument("--preview-port", type=int, default=0,
                    help="serve the live picture, progress drawn on it, at http://<board>:PORT/")
    ap.add_argument("--focus", action="store_true",
                    help="only stream the picture with its sharpness, to set the lens; no calibration")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--fourcc", default="MJPG")
    ap.add_argument("--pattern", type=int, nargs=2, default=[9, 6],
                    help="INNER corners across and down (a 10x7 board is 9 6)")
    ap.add_argument("--views", type=int, default=20)
    ap.add_argument("--min-shift", type=float, default=40.0,
                    help="mean corner movement, px, before a view counts as new")
    ap.add_argument("--sharp-frac", type=float, default=0.75,
                    help="reject a frame whose Laplacian variance is below this "
                         "fraction of the camera's own median. RELATIVE on "
                         "purpose: an absolute threshold is not comparable "
                         "between cameras, scenes or lighting. 0 disables it.")
    ap.add_argument("--sharp-baseline-n", type=int, default=15,
                    help="detections used to learn that median before gating")
    ap.add_argument("--max-motion", type=float, default=4.0,
                    help="mean corner movement, px, between two consecutive "
                         "detections for the board to count as held still")
    ap.add_argument("--max-rms", type=float, default=1.0,
                    help="target rms; worst views are dropped until this is met")
    ap.add_argument("--min-tilt", type=float, default=0.06,
                    help="log ratio of opposite edge lengths counting as a tilted "
                         "view. This is a PERSPECTIVE SIGNAL threshold, not an "
                         "angle: 0.06 means one edge is ~6%% longer than the one "
                         "opposite it, which a board filling the frame reaches at "
                         "about 15-20 deg and a small distant board needs more tilt "
                         "to reach. Signal is what the solver needs, so thresholding "
                         "it rather than the angle is the right way round.")
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--save-frames", default="", help="directory to keep the captures in")
    ap.add_argument("--json", default=str(REPO / "results" / "camera_intrinsics.json"))
    ap.add_argument("--apply", default="", help="config file to write the intrinsics into")
    a = ap.parse_args()

    nx, ny = a.pattern
    cap = _Source(a)
    prev = _Preview(a.preview_port, REPO / "docs" / "chessboard.png") if a.preview_port else None
    if prev:
        print(f"live preview on port {a.preview_port}: open http://<this board>:{a.preview_port}/")
    if a.focus:
        try:
            return focus(a, cap, prev)
        finally:
            cap.release()
            if prev:
                prev.close()
    got_w, got_h = cap.size
    if (got_w, got_h) != (a.width, a.height):
        print(f"NOTE: asked for {a.width}x{a.height}, camera gave {got_w}x{got_h}. "
              f"The intrinsics below belong to {got_w}x{got_h}.")

    print(f"looking for a {nx}x{ny} inner-corner chessboard at {got_w}x{got_h}.")
    print(f"Move the camera between captures -- tilt, roll, and work the board into")
    print(f"the frame corners. Need {a.views} distinct views.\n")

    banked_img: list = []
    banked_obj: list = []
    tilts: list = []
    prev_corners = None
    sharp_seen: list = []
    sharp_gate = None
    rejected = {"blurred": 0, "moving": 0, "too similar": 0, "tilt already covered": 0}
    objp = object_points(nx, ny)
    frames = []
    t0 = time.time()
    last_note = 0.0
    seen = 0
    need = max(2, a.views // 8)          # per direction
    while (len(banked_img) < a.views or
           min(tilt_coverage(tilts, a.min_tilt).values()) < need) and \
            time.time() - t0 < a.timeout:
        ok, frame = cap.read()
        if not ok:
            continue
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        found, corners = cv2.findChessboardCorners(gray, (nx, ny), FLAGS)
        cov = tilt_coverage(tilts, a.min_tilt)
        if prev:
            missing = [d for d, n in cov.items() if n < need]
            prev.update(frame, [
                f"views {len(banked_img)}/{a.views}   board {'FOUND' if found else 'not found'}",
                ("tilts still needed: " + ", ".join(missing)) if missing else "all four tilts covered",
                f"rejected: blurred {rejected['blurred']}  moving {rejected['moving']}  "
                f"similar {rejected['too similar']}   {time.time() - t0:.0f}/{a.timeout:.0f} s"],
                corners if found else None, (nx, ny), found)
        if not found:
            if time.time() - last_note > 5.0:
                print(f"  [{time.time()-t0:5.0f}s] no board in view "
                      f"({len(banked_img)}/{a.views} banked, {_cov(cov, need)})")
                last_note = time.time()
            continue
        seen += 1
        corners = cv2.cornerSubPix(gray, corners, (11, 11), (-1, -1), TERM)

        # BLUR. The board is found in a blurred frame just fine; cornerSubPix
        # then localises smeared corners confidently and wrongly, and the view
        # lands in the set looking like every other one. Two such views out of
        # 22 took a run from 0.7 px to 2.79 px rms on 8 Sept, because rms is
        # over POINTS and a couple of bad views dominate it.
        #
        # THE THRESHOLD MUST BE RELATIVE. The first version used an absolute
        # 60, which rejected 100% of frames from the C270 this was written for
        # -- that camera's Laplacian variance on a normal scene is about 45,
        # and the run banked zero views and exited without writing anything.
        # Absolute sharpness depends on the sensor, the lens, the scene and the
        # lighting, and is not comparable between any two of them. What IS
        # comparable is a frame against the same camera's own typical frame, so
        # the first `sharp_baseline_n` detections set the reference and the
        # gate is a fraction of their median.
        sharp = cv2.Laplacian(gray, cv2.CV_64F).var()
        sharp_seen.append(sharp)
        if len(sharp_seen) < a.sharp_baseline_n:
            sharp_gate = None                     # still learning: let it through
        elif sharp_gate is None:
            sharp_gate = a.sharp_frac * float(np.median(sharp_seen))
            print(f"  sharpness baseline {np.median(sharp_seen):.0f}, "
                  f"rejecting below {sharp_gate:.0f}")
        if sharp_gate is not None and sharp < sharp_gate:
            rejected["blurred"] += 1
            prev_corners = corners
            continue

        # STATIONARY. Same problem from the other side: auto-capture while the
        # camera is still moving is what produces the blur in the first place.
        # Requiring two consecutive detections in nearly the same place is a
        # cheaper and more direct test than any blur metric.
        if prev_corners is not None:
            moved = np.linalg.norm(corners.reshape(-1, 2) -
                                   prev_corners.reshape(-1, 2), axis=1).mean()
            if moved > a.max_motion:
                rejected["moving"] += 1
                prev_corners = corners
                continue
        else:
            prev_corners = corners
            continue
        prev_corners = corners

        tx, ty = foreshortening(corners, nx, ny)
        # Once the count is met, only views that fill a MISSING tilt direction
        # are still worth taking -- otherwise the tail of the session is twenty
        # more of whatever is easiest to hold, which is what produced the
        # degenerate solve.
        enough = len(banked_img) >= a.views
        fills = ((tx >= a.min_tilt and cov["up"] < need) or
                 (tx <= -a.min_tilt and cov["down"] < need) or
                 (ty >= a.min_tilt and cov["left"] < need) or
                 (ty <= -a.min_tilt and cov["right"] < need))
        if enough and not fills:
            rejected["tilt already covered"] += 1
            if time.time() - last_note > 4.0:
                print(f"  [{time.time()-t0:5.0f}s] {len(banked_img)} views, but "
                      f"{_cov(cov, need)} -- TILT the camera that way")
                last_note = time.time()
            continue
        if not novelty(corners, banked_img, a.min_shift):
            rejected["too similar"] += 1
            continue
        banked_img.append(corners)
        banked_obj.append(objp)
        tilts.append((tx, ty))
        frames.append(frame.copy())
        lean = ("frontal" if max(abs(tx), abs(ty)) < a.min_tilt
                else f"tilt {tx:+.2f},{ty:+.2f}")
        print(f"  [{time.time()-t0:5.0f}s] view {len(banked_img)}/{a.views}  "
              f"{lean}  {_cov(tilt_coverage(tilts, a.min_tilt), need)}")
    cap.release()
    if prev:
        prev.close()

    cov = tilt_coverage(tilts, a.min_tilt)
    print(f"\ntilt coverage: {_cov(cov, need)}   (need {need} each)")
    if tilts and min(cov.values()) < need:
        print("  WARNING: the views lean mostly one way. A planar board cannot")
        print("           separate focal length from distance without perspective,")
        print("           so this may still solve to a nonsense focal length.")

    turned = ", ".join(f"{k} {v}" for k, v in rejected.items() if v) or "none"
    print(f"\ndetections {seen}, banked {len(banked_img)}. "
          f"Frames turned away: {turned}")

    if len(banked_img) < 6:
        # ALWAYS leave something behind. The first version returned here without
        # writing anything, so a run that banked nothing produced no file, the
        # stale one from the previous attempt was still sitting there looking
        # current, and the only symptom was "it still says unusable". A run that
        # captured nothing is exactly the run whose diagnostics are worth
        # keeping.
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps(
            {"usable": False,
             "rejected_because": [f"only {len(banked_img)} usable views banked "
                                  f"from {seen} detections"],
             "detections": seen, "banked": len(banked_img),
             "frames_turned_away": rejected,
             "sharpness_gate": sharp_gate,
             "sharpness_observed_median":
                 float(np.median(sharp_seen)) if sharp_seen else None,
             "device": a.device, "source": a.source, "camera": cap.desc, "width": got_w, "height": got_h,
             "pattern": [nx, ny]}, indent=2))
        print(f"\nonly {len(banked_img)} views ({seen} detections). "
              f"Need at least 6, ideally {max(a.views, 15)}.")
        if rejected["blurred"] > seen * 0.5:
            print("\nMost frames were turned away as blurred. If the board looked")
            print("sharp to you, the gate is wrong rather than the frames -- re-run")
            print("with --sharp-frac 0.5, or --sharp-frac 0 to disable it.")
        elif rejected["moving"] > seen * 0.5:
            print("\nMost frames were turned away as still moving. Pause for about")
            print("a second on each pose, or re-run with --max-motion 8.")
        elif seen == 0:
            print("\nThe board was never detected at all. Check --pattern counts")
            print("INNER corners (a 10x7-square board is '9 6'), that the whole")
            print("board plus a margin of background is in frame, and the screen")
            print("brightness.")
        print(f"\nwrote diagnostics to {a.json}")
        return 1

    print(f"\ncalibrating on {len(banked_img)} views...")

    def fit(imgs, objs):
        rms, K, dist, rvecs, tvecs = cv2.calibrateCamera(
            objs, imgs, (got_w, got_h), None, None)
        errs = []
        for i in range(len(objs)):
            proj, _ = cv2.projectPoints(objs[i], rvecs[i], tvecs[i], K, dist)
            # norm/sqrt(N), not norm/N. NORM_L2 is already sqrt(sum of
            # squares), so dividing by N understates the per-view RMS by
            # sqrt(N) -- 7.35x on a 9x6 board, enough to hide a bad fit.
            errs.append(float(cv2.norm(imgs[i], proj, cv2.NORM_L2) /
                              np.sqrt(len(proj))))
        return rms, K, dist, errs

    # DROP THE WORST VIEWS AND REFIT. rms is over POINTS, so two ruined views
    # out of 22 dominate it -- one run had twenty views under 2.7 px and two at
    # 8.9 and 7.6, where the 8.9 alone outweighed the twelve best combined. The
    # usual causes are motion blur and the chessboard's 180-degree ordering
    # ambiguity, which pairs corners with the wrong object points and is
    # invisible in any single view. Both are fixed by refitting without them.
    #
    # Stops at min_views rather than dropping until the target is met at any
    # cost: a calibration fitted to six hand-picked views is a calibration
    # fitted to its own residuals.
    min_views = max(8, a.views // 2)
    kept = list(range(len(banked_img)))
    rms, K, dist, errs = fit(banked_img, banked_obj)
    dropped = []
    while rms > a.max_rms and len(kept) > min_views:
        worst = int(np.argmax(errs))
        dropped.append([kept.pop(worst), round(errs[worst], 3)])
        banked_img = [c for i, c in enumerate(banked_img) if i != worst]
        banked_obj = [o for i, o in enumerate(banked_obj) if i != worst]
        rms, K, dist, errs = fit(banked_img, banked_obj)
    if dropped:
        print(f"  dropped {len(dropped)} view(s) at "
              f"{', '.join(f'{e:.2f}' for _, e in dropped)} px; "
              f"refitted on {len(kept)}, rms {rms:.4f}")

    fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]
    print(f"\n  rms reprojection error  {rms:.4f} px   (under ~0.5 is good, "
          f"over ~1.0 means redo it)")
    print(f"  per-view error   min {min(errs):.3f}  median "
          f"{sorted(errs)[len(errs)//2]:.3f}  max {max(errs):.3f}")
    print(f"\n  fx_px  {fx:9.2f}      fy_px  {fy:9.2f}")
    print(f"  cx_px  {cx:9.2f}      cy_px  {cy:9.2f}   (centre would be "
          f"{got_w/2:.1f}, {got_h/2:.1f})")
    print(f"  dist   {np.array2string(dist.ravel(), precision=5, suppress_small=True)}")
    bad = sanity(float(fx), float(fy), got_w, float(rms))
    if bad:
        print("\n  THIS CALIBRATION IS NOT USABLE:")
        for why in bad:
            print(f"    - {why}")
        print("\n  Almost always this is too little PERSPECTIVE. A flat board seen")
        print("  head-on cannot separate focal length from distance -- twice as far")
        print("  with twice the focal length looks identical -- so the solver runs")
        print("  fx off to infinity and hides the error in the distortion terms.")
        print("  Sliding the camera sideways does not help; only TILTING does.")
        print(f"  Tilt coverage this run: {_cov(cov, need)}")
        print("\n  Redo it: hold the board at 30-45 degrees to the camera and take")
        print("  views leaning left, right, up AND down, plus a few square-on. Vary")
        print("  the distance. The script now refuses to stop until all four")
        print("  directions are covered.")
    else:
        print(f"\n  GSD at 75 m AGL: {75.0/fx*100:.2f} cm/px   "
              f"(the pipeline uses GSD = altitude / fx_px)")

    out = {"usable": not bad, "rejected_because": bad,
           "tilt_coverage": cov, "tilts": [[round(x, 3), round(y, 3)] for x, y in tilts],
           "device": a.device, "source": a.source, "camera": cap.desc, "width": got_w, "height": got_h,
           "fourcc": a.fourcc, "pattern": [nx, ny],
           "views": len(kept), "views_captured": len(kept) + len(dropped),
           "dropped": dropped,
           # The corners themselves, so a failed run can be re-fitted offline
           # instead of re-shot. The first two failures both had to be re-shot
           # only because this was not saved.
           "corners": [c.reshape(-1, 2).round(3).tolist() for c in banked_img],
           "rms_px": round(float(rms), 4),
           "per_view_err_px": [round(e, 4) for e in errs],
           "fx_px": round(float(fx), 2), "fy_px": round(float(fy), 2),
           "cx_px": round(float(cx), 2), "cy_px": round(float(cy), 2),
           "dist": [round(float(x), 6) for x in dist.ravel()],
           "note": "square size assumed 1.0; fx in pixels is invariant to it"}
    Path(a.json).parent.mkdir(parents=True, exist_ok=True)
    Path(a.json).write_text(json.dumps(out, indent=2))
    print(f"\nwrote {a.json}")

    if a.save_frames:
        d = Path(a.save_frames); d.mkdir(parents=True, exist_ok=True)
        for i, f in enumerate(frames):
            cv2.imwrite(str(d / f"view_{i:02d}.png"), f)
        print(f"wrote {len(frames)} frames to {d}")

    if bad:
        print("\nNot writing these anywhere. Re-run the capture.")
        return 1

    print("\nPaste into the config's data_layer.feed.intrinsics:")
    print(f"      fx_px: {fx:.1f}\n      fy_px: {fy:.1f}")
    print(f"      cx_px: {cx:.1f}\n      cy_px: {cy:.1f}")
    print(f"      dist: [{', '.join(f'{x:.5f}' for x in dist.ravel())}]")

    if a.apply:
        _apply(Path(a.apply), out)
    return 0


def _apply(cfg: Path, out: dict) -> None:
    import yaml
    doc = yaml.safe_load(cfg.read_text()) or {}
    feed = ((doc.get("data_layer") or {}).get("feed") or {})
    w, h = feed.get("width"), feed.get("height")
    if (w, h) != (out["width"], out["height"]):
        print(f"\nNOT applied: {cfg} captures at {w}x{h} but this calibration is for "
              f"{out['width']}x{out['height']}. fx scales with width -- recalibrate at "
              f"the config's size, or change the config first.")
        return
    # Rewritten textually rather than by round-tripping the YAML, because these
    # config files carry the reasoning in their comments and yaml.dump discards
    # every one of them.
    text = cfg.read_text()
    for key in ("fx_px", "fy_px", "cx_px", "cy_px"):
        import re
        pat = re.compile(rf"^(\s+){key}:\s*\S+.*$", re.M)
        if pat.search(text):
            text = pat.sub(lambda m: f"{m.group(1)}{key}: {out[key]}", text, count=1)
        else:
            print(f"  note: no '{key}:' line found in {cfg}, left alone")
    cfg.write_text(text)
    print(f"\napplied fx/fy/cx/cy to {cfg}")


if __name__ == "__main__":
    raise SystemExit(main())
