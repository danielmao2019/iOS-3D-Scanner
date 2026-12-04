goal: implement active scanning

## Guidelines

i need the following features:
1. Saved frame rate stays 15 fps. ARKit keeps running at 60 fps. Resolution, depth and lossless storage are unchanged.
2. Max exposure duration: 1/250 s. Auto-exposure stays on and ISO floats.
3. there should be a detection of motion blur and reject those frames that are too much blurry.
4. there should be some form of 