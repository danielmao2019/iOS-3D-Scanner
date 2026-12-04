goal: implement active scanning

## 1. Guidelines

i need the following features:
1. camera settings
   1. Max exposure duration: 1/250 s. Auto-exposure stays on and ISO floats.
   2. Dark-room exposure ladder: 1/250 → 1/125 → 1/60 s. Step longer when ISO > 1600 for 1 s; step shorter when ISO < 640 for 1 s.
   3. Focus: autofocus, as today. No switch.
   4. Torch: Auto or Off, chosen before Record, default Auto. In Auto it turns on by itself when exposure is at 1/60 s and ISO > 1600 for 1 s, and stays on until Stop.
   5. Auto triggers only while recording.
   6. A change of exposure cap takes effect within 1 s of its trigger.
   7. Adjustable in a settings screen without rebuilding: the three exposure caps, both ISO thresholds and their 1 s hold, the 3.0 px blur limit, the voxel size, the depth range, and the number of saved frames a good voxel needs. Nothing else is adjustable.
   8. changeable only when not recording.
   9. A "Restore defaults" button resets all of them to the values in these specs.
2. frame selection:
   1. Saved frame rate stays 15 fps. ARKit keeps running at 60 fps. Resolution, depth and lossless storage are unchanged.
   2. Frame selection: of the 4 ARKit frames in each 1/15 s window, save the one with the lowest blur score among those with normal tracking and a depth map, with its own depth, confidence and pose.
   3. Saved frames are no longer evenly spaced: consecutive saved frames are $\tfrac{1}{60}$ to $\tfrac{7}{60}$ s apart, and further apart across rejected windows. Each keeps its own timestamp, and tools must not assume $\tfrac{1}{15}$ s spacing.
   4. A window is rejected when none of its 4 frames has normal tracking, a depth map and a blur score ≤ 3.0 px, or when its chosen frame is dropped as `writer_busy`. Nothing of a rejected window is written (color, depth, confidence), so no saved frame has a blur score > 3.0 px or tracking other than normal.
   5. On rejection, within 0.1 s: one vibration when a run of rejected windows begins, and none again until at least one frame has been saved. A red border and a text stay on screen while windows are being rejected: "Slow down" for `motion_blur`, "Tracking lost" for `tracking_limited`, "No depth" for `no_scene_depth`, "Phone busy" for `writer_busy`.
   6. One rejection is logged per rejected window: its best frame (lowest blur score, else the last of the 4), with timestamp, reason, blur score (null when it cannot be computed) and pose. The reason is the first that applies: `tracking_limited` when no frame has normal tracking, `no_scene_depth` when none has a depth map, `motion_blur` when the best blur score is > 3.0 px, `writer_busy` when the chosen frame is dropped.
3. Region map
   1. The voxel grid starts empty at each Record.
   2. The mesh is always on during rear recording. Its colours refresh at most twice per second
   3. A frame dropped as `writer_busy` counts as rejected: it gives the signal in 2.5, and it marks voxels as observed but does not count toward their 3 saved frames, so load from the mesh cannot leave a silent hole.
   4. Coverage is stored in a world voxel grid with 10 cm voxels.
   5. A frame observes a voxel through depth pixels with high confidence at 0.3–4.0 m.
   6. Voxel states: good = observed by ≥ 3 saved frames; failed = observed by at least one saved or logged rejected frame, but by fewer than 3 saved frames. Frames rejected as `tracking_limited` or `no_scene_depth` do not mark voxels.
   7. Display: ARKit mesh over the live preview, green where good, red where failed, grey where no voxel is marked. Red turns green once the count reaches 3.
   8.  At Stop: show the percent of observed voxels that are good.
4. Recorded data (additions)
   1. The values of all settings used are saved in the scan metadata.
   2. Per saved frame: ISO, blur score, rotation rate $\omega$, speed $v$, median depth $Z$, active exposure cap, torch state.
   3. Per scan: IMU stream at 100 Hz (rotation rate, acceleration, timestamps), saved and rejected frame counts by reason, good and failed voxel counts.
    blur score:
$$
\text{blur score (px)} = t \cdot f_x \cdot \left( \omega + \frac{v}{Z} \right)
$$
- $t$: exposure duration of the frame (s)
- $f_x$: focal length of the color frame (px)
- $\omega$: magnitude of the gyro rotation rate sample nearest the frame's timestamp (rad/s)
- $v$: distance between this ARKit frame's camera position and the previous ARKit frame's, divided by the time between them (m/s)
- $Z$: median of the frame's valid depth pixels (m)

### 1.1. Offline Tool

An offline tool computes the blur score per frame for existing recordings from their exposure, poses and depth. Existing recordings have no gyro data, so for them both $\omega$ and $v$ come from consecutive saved poses:

$$
\omega = \frac{\theta}{\Delta t}, \qquad v = \frac{\lVert p_k - p_{k-1} \rVert}{\Delta t}
$$

- $\theta$: rotation angle between the poses of frames $k-1$ and $k$ (rad)
- $p_k$: camera position of frame $k$ (m)
- $\Delta t$: time between frames $k-1$ and $k$ (s)

The tool also reports the frames whose exposure exceeds their recorded cap.

### 1.2. Task Scope

1. All of this applies to the rear (LiDAR) camera. The front camera is unchanged.
2. For recordings that record an exposure cap, the tool also reports the frames whose exposure exceeds it.
