# xfeat_hailo on the Pi 5 + AI HAT+ 2, 17 Nov 2026

XFeat + MNN with only the convolutional core on the Hailo-10H (`geoanchor/methods.py::XFeatHailoMethod`).
HEFs from DFC 5.1.0 for HailoRT/firmware 5.1.1, `optimization_level=1`, 8-bit. CPU arm is `xfeat_mnn`,
same process / back to back, `max_keypoints` 2048.

**Conditions:** Pi 5 8 GB, torch from bootstrap.sh, governor `ondemand` 1.5-2.4 GHz (**NOT pinned** --
pinning needs sudo), load 0.3-0.5, 51-55 C, `throttled=0x0`. Within-run comparisons only.

## Isolated, sydney tile, 15 reps

    image             xfeat_mnn   xfeat_hailo
    864x640 frame        290 ms        186 ms     2 NPU crops of 832 px, 48 ms each
    1024 px tile         651 ms        366 ms     4 crops
    inliers frame->tile    980           889      both 0 px offset error

Hailo keypoints within 1 px / 2 px of the CPU's: 73% / 81% (quantisation).

## End to end, `configs/system.yaml`, three layers, `--no-api`, first 3 fixes dropped

    method        fixes  accepted  err med / p90 / max     latency med / p95   detect_frame med / p95
    xfeat_mnn        57        57  0.021 / 0.045 / 0.161 m    379 / 435 ms        179 / 205 ms
    xfeat_hailo      56        56  0.022 / 0.067 / 0.127 m    318 / 543 ms        105 / 109 ms

Synthetic feed (`synthetic_from_reference`): the errors prove plumbing, not localisation.

**The p95 latency got worse while compute got better.** The slow Hailo fixes are consecutive (24-31),
each carrying ~200 ms of queueing on 300-340 ms of compute: `fps: auto` re-rated the feed upward once
compute dropped, and frames queued until it settled. Median latency-minus-compute 28 ms against 7.

Store: `ref_tile__xfeat_hailo__80b6e7ebf42bb6f9`, 25 tiles / 51200 keypoints, built on the NPU in 10.9 s.

## What the tiling costs

HEFs are fixed squares (384/640/832) and XFeat is not scale invariant, so images are padded, never
resized. Padding is exact (max diff 0). Images over 832 px are stitched from overlapping crops: 96%
of keypoints survive within 1 px and ~90% of descriptor cells keep cosine > 0.95, the rest in a band
along the seams. A store built with `data_layer.map.tile_px: 832` avoids stitching for map tiles
entirely; frames over 832 px still stitch.

Not measured: power / J per fix, env80 accuracy, pinned clocks.
