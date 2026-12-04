goal: implement active scanning

## Guidelines

i need the following features:
1. Saved frame rate stays 15 fps. ARKit keeps running at 60 fps. Resolution, depth and lossless storage are unchanged.
2. Max exposure duration: 1/250 s. Auto-exposure stays on and ISO floats.
3. Dark-room exposure ladder: 1/250 → 1/125 → 1/60 s. Step longer when ISO > 1600 for 1 s; step shorter when ISO < 640 for 1 s.
4. Frame selection: of the 4 ARKit frames in each 1/15 s window, save the one with the lowest blur score, with its own depth, confidence and pose.
5. there should be a detection of motion blur and reject those frames that are too much blurry.
6. there should be some form of 