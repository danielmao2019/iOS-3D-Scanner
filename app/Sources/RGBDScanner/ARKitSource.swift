import ARKit
import AVFoundation
import UIKit

// An ARKit frame of the window being filled, as frame selection measured it.
final class ArkitWindowFrame {
    let timestamp: TimeInterval
    let pose: Pose
    let normalTracking: Bool
    let hasDepth: Bool
    // t * fx * (omega + v / Z); nil when the frame has no depth reading, no previous frame or no motion sample.
    let blurScorePx: Double?
    let rotationRateRadS: Double?
    let speedMS: Double?
    let medianDepthM: Double?
    let iso: Double?
    // The exposure cap and torch state in force when the frame arrived, before the frame's own ISO could step them.
    let exposureCapS: Double
    let torchOn: Bool
    // The frame itself, kept only while it is its window's best candidate to save, so at most one ARFrame is held.
    var frame: ARFrame?

    init(timestamp: TimeInterval, pose: Pose, normalTracking: Bool, hasDepth: Bool, blurScorePx: Double?, rotationRateRadS: Double?, speedMS: Double?, medianDepthM: Double?, iso: Double?, exposureCapS: Double, torchOn: Bool) {
        (self.timestamp, self.pose, self.normalTracking, self.hasDepth) = (timestamp, pose, normalTracking, hasDepth)
        (self.blurScorePx, self.rotationRateRadS, self.speedMS, self.medianDepthM, self.iso) = (blurScorePx, rotationRateRadS, speedMS, medianDepthM, iso)
        (self.exposureCapS, self.torchOn) = (exposureCapS, torchOn)
    }

    // Whether it can be saved: normal tracking and a depth map with a reading.
    var isCandidate: Bool { normalTracking && hasDepth }
}

// The rear LiDAR camera through an ARSession running world tracking with scene depth, scene reconstruction and autofocus: each ARFrame carries the color image, the camera's pose, the LiDAR depth registered to the image, unsmoothed (sceneDepth), and the depth's confidence, all at the frame's timestamp. ARKit runs at its video format's 60 fps, which tracking relies on, and the screen shows every frame with the reconstructed mesh over it while recording. While recording, the frames are taken in windows of 1/15 s, 4 ARKit frames each: of a window's frames with normal tracking and a depth map, the one with the lowest blur score is saved, with its own depth, confidence and pose, when that score is within the blur limit and the writer takes it; otherwise the window is rejected and nothing of it is written. While not recording, the sink gets the depth of every 4th frame, for the depth view and the stats.
final class ARKitSource: NSObject, CaptureSource, ARSessionDelegate {
    let device: AVCaptureDevice
    var preview: UIView { display }
    private let display: RearPreview
    private let session = ARSession()
    private let videoFormat: ARConfiguration.VideoFormat
    private weak var sink: CaptureSink?
    private let queue: DispatchQueue
    // The motion sample nearest a timestamp, from the recorder's motion tracker.
    private let motion: (TimeInterval) -> MotionSample?
    private let exposure: ExposureController
    // The region map of the recording in progress.
    private let coverage = Coverage()
    // ARKit frames per saved-frame window: 60 / 15.
    private let framesPerWindow: Int

    // Owned by queue: the start's ready, until the first frame with scene depth gives the stream format.
    private var pendingReady: ((Result<StreamFormat, Error>) -> Void)?
    // Owned by queue: the timestamp of the last frame whose depth went to the sink while not recording.
    private var lastHandedOver: TimeInterval?
    // Owned by queue: the previous ARKit frame's camera position and timestamp, for the speed v.
    private var previousPosition: (position: SIMD3<Float>, time: TimeInterval)?
    // Owned by queue: the recording's settings, while recording, its first frame's timestamp and the window being filled.
    private var recording: ScanSettings?
    private var recordingStart: TimeInterval?
    private var window: (index: Int, frames: [ArkitWindowFrame])?

    // The session delivers its frames on queue.
    init(sink: CaptureSink, queue: DispatchQueue, motion: @escaping (TimeInterval) -> MotionSample?) {
        // The world-tracking video format with the largest captured image, then the highest frame rate, among those with the scene depth map's 4:3 aspect ratio (256x192), since the depth intrinsics are carried over from the color image.
        let formats = ARWorldTrackingConfiguration.supportedVideoFormats.filter { $0.imageResolution.width * 3 == $0.imageResolution.height * 4 }
        guard let videoFormat = formats.max(by: { a, b in
            (a.imageResolution.width * a.imageResolution.height, a.framesPerSecond) < (b.imageResolution.width * b.imageResolution.height, b.framesPerSecond)
        }) else { preconditionFailure("world tracking has no 4:3 video format") }
        // A window holds a whole number of ARKit frames.
        precondition(videoFormat.framesPerSecond % StreamFormat.framesPerSecond == 0, "ARKit's \(videoFormat.framesPerSecond) fps is not a multiple of \(StreamFormat.framesPerSecond) fps")
        // The camera ARKit captures through, whose rotation gives each color frame's upright rotation and whose exposure cap and torch the recording sets.
        guard let device = ARWorldTrackingConfiguration.configurableCaptureDeviceForPrimaryCamera else { preconditionFailure("world tracking names no primary camera") }
        precondition(device.deviceType == videoFormat.captureDeviceType && device.position == videoFormat.captureDevicePosition,
                     "ARKit's primary camera \(device.deviceType.rawValue) is not its video format's \(videoFormat.captureDeviceType.rawValue)")
        self.videoFormat = videoFormat
        self.device = device
        self.sink = sink
        self.queue = queue
        self.motion = motion
        framesPerWindow = videoFormat.framesPerSecond / StreamFormat.framesPerSecond
        precondition(framesPerWindow == 4, "ARKit runs at \(videoFormat.framesPerSecond) fps, not the 60 fps whose 4 frames make a window")
        exposure = ExposureController(device: device)
        display = RearPreview(session: session, coverage: coverage)
        super.init()
        session.delegate = self
        session.delegateQueue = queue
    }

    func start(ready: @escaping (Result<StreamFormat, Error>) -> Void) {
        let configuration = ARWorldTrackingConfiguration()
        configuration.videoFormat = videoFormat
        // Unsmoothed depth: .smoothedSceneDepth would average it over time.
        configuration.frameSemantics = [.sceneDepth]
        // The mesh the region map is drawn on.
        if ARWorldTrackingConfiguration.supportsSceneReconstruction(.mesh) { configuration.sceneReconstruction = .mesh }
        configuration.isAutoFocusEnabled = true
        queue.sync {
            pendingReady = ready
            lastHandedOver = nil
            previousPosition = nil
        }
        session.run(configuration, options: [.resetTracking, .removeExistingAnchors])
    }

    func stop() {
        session.pause()
        queue.sync { pendingReady = nil }
    }

    // Starts frame selection, the exposure ladder, the torch's auto trigger and an empty region map; on queue.
    func beginRecording(settings: ScanSettings, torchMode: TorchMode) {
        recording = settings
        recordingStart = nil
        window = nil
        coverage.reset(settings: settings)
        exposure.begin(settings: settings, torchMode: torchMode)
        DispatchQueue.main.async { self.display.showsMesh = true }
    }

    // Decides the window being filled, ends the auto triggers and returns the region map's counts; on queue, before the recorder lets the recording go.
    func endRecording() -> VoxelCounts {
        if let window { decide(window.frames) }
        window = nil
        recording = nil
        exposure.end()
        DispatchQueue.main.async { self.display.showsMesh = false }
        return coverage.counts()
    }

    func session(_ session: ARSession, didUpdate frame: ARFrame) {
        if let ready = pendingReady {
            // The first frames of a session can come before scene depth.
            guard let depth = frame.sceneDepth else { return }
            pendingReady = nil
            exposure.apply(settings: recording ?? ScanSettings.load())
            ready(streamFormat(image: frame.capturedImage, depth: depth))
        }
        let measured = measure(frame)
        guard recording != nil else {
            // Half of ARKit's frame interval of slack hands over the frame that is due even when its timestamp comes slightly early.
            if let lastHandedOver, frame.timestamp - lastHandedOver < 1 / Double(StreamFormat.framesPerSecond) - 0.5 / Double(videoFormat.framesPerSecond) { return }
            lastHandedOver = frame.timestamp
            if let depth = depthSample(frame) { sink?.captured(depth: depth) }
            return
        }
        exposure.observe(iso: measured.iso, at: frame.timestamp)
        // A frame's window from its timestamp, so a frame ARKit skipped leaves its window one frame short.
        let start = recordingStart ?? frame.timestamp
        recordingStart = start
        let index = Int(((frame.timestamp - start) * Double(videoFormat.framesPerSecond)).rounded()) / framesPerWindow
        if let current = window, current.index != index {
            decide(current.frames)
            window = nil
        }
        var frames = window?.frames ?? []
        // Only the best candidate so far keeps its ARFrame: the lowest blur score, a later frame winning when none has a score.
        if measured.isCandidate {
            let best = frames.last { $0.frame != nil }
            if best == nil || (measured.blurScorePx ?? .infinity) <= (best!.blurScorePx ?? .infinity) {
                best?.frame = nil
                measured.frame = frame
            }
        }
        frames.append(measured)
        window = (index, frames)
    }

    // Saves the window's best candidate or logs the window's rejection, the first reason that applies; the saved frame, and a logged frame rejected for its blur or by the writer, mark the region map.
    private func decide(_ frames: [ArkitWindowFrame]) {
        guard let settings = recording, !frames.isEmpty else { return }
        // A rejected window's logged frame when none can be saved: the lowest blur score, else the last.
        let lowest = frames.filter { $0.blurScorePx != nil }.min { $0.blurScorePx! < $1.blurScorePx! } ?? frames.last!
        guard frames.contains(where: \.normalTracking) else { return reject(lowest, .trackingLimited) }
        guard let best = frames.first(where: { $0.frame != nil }), let frame = best.frame else { return reject(lowest, .noSceneDepth) }
        best.frame = nil
        guard let blur = best.blurScorePx, blur <= settings.blurLimitPx, let depth = depthSample(frame), let stats = stats(best) else {
            mark(frame, saved: false)
            return reject(best, .motionBlur)
        }
        let color = ColorSample(time: CMTime(seconds: frame.timestamp, preferredTimescale: 1_000_000_000), image: frame.capturedImage,
                                intrinsics: frame.camera.intrinsics, exposureDuration: frame.camera.exposureDuration, pose: best.pose, rear: stats)
        guard sink?.saved(color: color, depth: depth) == true else {
            mark(frame, saved: false)
            return reject(best, .writerBusy)
        }
        mark(frame, saved: true)
    }

    private func reject(_ logged: ArkitWindowFrame, _ reason: RejectionReason) {
        sink?.rejected(Rejection(timestamp: logged.timestamp, reason: reason, blurScorePx: logged.blurScorePx, pose: logged.pose))
    }

    // Marks the voxels the frame observes through its high-confidence depth.
    private func mark(_ frame: ARFrame, saved: Bool) {
        guard let depth = frame.sceneDepth, let confidence = depth.confidenceMap else { return }
        coverage.add(depth: depth.depthMap, confidence: confidence, depthIntrinsics: depthIntrinsics(frame, depth.depthMap), worldFromCamera: frame.camera.transform, saved: saved)
    }

    // A saved frame's measurements and the camera settings in force; nil when a measurement is missing.
    private func stats(_ frame: ArkitWindowFrame) -> RearFrameStats? {
        guard let blur = frame.blurScorePx, let omega = frame.rotationRateRadS, let v = frame.speedMS, let z = frame.medianDepthM else { return nil }
        return RearFrameStats(iso: frame.iso, blurScorePx: blur, rotationRateRadS: omega, speedMS: v, medianDepthM: z, exposureCapS: frame.exposureCapS, torchOn: frame.torchOn)
    }

    // A frame's tracking, pose, ISO, the camera settings in force and its blur score: t * fx * (omega + v / Z), t its exposure duration, fx its color focal length, omega the magnitude of the motion sample nearest it, v its distance from the previous ARKit frame's position over the time between them, Z its scoring depth (scoringDepth) within the recording's depth range.
    private func measure(_ frame: ARFrame) -> ArkitWindowFrame {
        let camera = frame.camera
        let position = SIMD3<Float>(camera.transform.columns.3.x, camera.transform.columns.3.y, camera.transform.columns.3.z)
        var speed: Double?
        if let previous = previousPosition, frame.timestamp > previous.time {
            speed = Double(simd_distance(position, previous.position)) / (frame.timestamp - previous.time)
        }
        previousPosition = (position, frame.timestamp)
        let omega = motion(frame.timestamp).map { simd_length($0.rotationRate) }
        // A frame outside a recording is only measured for its position, so the default range serves it.
        let settings = recording ?? ScanSettings.defaults
        let hasReading = frame.sceneDepth.map { Self.hasReading($0.depthMap) } ?? false
        let z = hasReading ? frame.sceneDepth.map { Self.scoringDepth($0, near: settings.minDepthM, far: settings.maxDepthM) } : nil
        var blur: Double?
        if let omega, let speed, let z {
            blur = camera.exposureDuration * Double(camera.intrinsics[0][0]) * (omega + speed / z)
        }
        let isoValues = frame.exifData[kCGImagePropertyExifISOSpeedRatings as String] as? [NSNumber]
        let normal: Bool
        if case .normal = camera.trackingState { normal = true } else { normal = false }
        return ArkitWindowFrame(timestamp: frame.timestamp, pose: Pose(trackingState: Self.describe(camera.trackingState), worldFromCamera: camera.transform),
                                normalTracking: normal, hasDepth: hasReading, blurScorePx: blur, rotationRateRadS: omega, speedMS: speed,
                                medianDepthM: z, iso: isoValues?.first?.doubleValue, exposureCapS: exposure.activeCapS, torchOn: exposure.torchOn)
    }

    // The frame's depth as the recording writes it; nil when the frame has none.
    private func depthSample(_ frame: ARFrame) -> DepthSample? {
        guard let depth = frame.sceneDepth else { return nil }
        let map = depth.depthMap
        return DepthSample(time: CMTime(seconds: frame.timestamp, preferredTimescale: 1_000_000_000), map: map, metres: map, confidence: depth.confidenceMap,
                           intrinsics: depthIntrinsics(frame, map), flags: nil, calibration: nil)
    }

    // ARKit's intrinsics are in capturedImage pixels, measured from the center of the upper-left pixel; the depth map covers the same view at a lower resolution, its grid laid on the image as arkitDepthIntrinsics describes.
    private func depthIntrinsics(_ frame: ARFrame, _ map: CVPixelBuffer) -> matrix_float3x3 {
        let resolution = frame.camera.imageResolution
        return arkitDepthIntrinsics(frame.camera.intrinsics, scaleX: Float(CVPixelBufferGetWidth(map)) / Float(resolution.width), scaleY: Float(CVPixelBufferGetHeight(map)) / Float(resolution.height))
    }

    // Whether a Float32 metres map has a pixel with a reading (finite and > 0).
    private static func hasReading(_ map: CVPixelBuffer) -> Bool {
        CVPixelBufferLockBaseAddress(map, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(map, .readOnly) }
        let width = CVPixelBufferGetWidth(map), height = CVPixelBufferGetHeight(map), bytesPerRow = CVPixelBufferGetBytesPerRow(map)
        guard let base = CVPixelBufferGetBaseAddress(map) else { return false }
        for y in 0..<height {
            let row = base.advanced(by: y * bytesPerRow).assumingMemoryBound(to: Float32.self)
            for x in 0..<width where row[x].isFinite && row[x] > 0 { return true }
        }
        return false
    }

    // Z of the blur score: the median of the depth readings ARKit is highly confident of, held within the depth range near to far; far when none is, as the LiDAR loses confidence on far and sunlit surfaces, whose readings can sit near zero (4 cm while the phone looked at pavement 1.5 m away) and would make every frame score as blurred.
    private static func scoringDepth(_ depth: ARDepthData, near: Double, far: Double) -> Double {
        guard let confidence = depth.confidenceMap else { return far }
        let map = depth.depthMap
        CVPixelBufferLockBaseAddress(map, .readOnly)
        CVPixelBufferLockBaseAddress(confidence, .readOnly)
        defer {
            CVPixelBufferUnlockBaseAddress(map, .readOnly)
            CVPixelBufferUnlockBaseAddress(confidence, .readOnly)
        }
        let width = CVPixelBufferGetWidth(map), height = CVPixelBufferGetHeight(map)
        precondition(CVPixelBufferGetWidth(confidence) == width && CVPixelBufferGetHeight(confidence) == height, "confidence map differs in size from the depth map")
        guard let base = CVPixelBufferGetBaseAddress(map), let levels = CVPixelBufferGetBaseAddress(confidence) else { return far }
        let bytesPerRow = CVPixelBufferGetBytesPerRow(map), levelsPerRow = CVPixelBufferGetBytesPerRow(confidence)
        let high = UInt8(ARConfidenceLevel.high.rawValue)
        var confident: [Float] = []
        confident.reserveCapacity(width * height)
        for y in 0..<height {
            let row = base.advanced(by: y * bytesPerRow).assumingMemoryBound(to: Float32.self)
            let rowLevels = levels.advanced(by: y * levelsPerRow).assumingMemoryBound(to: UInt8.self)
            for x in 0..<width where rowLevels[x] == high && row[x].isFinite && row[x] > 0 { confident.append(row[x]) }
        }
        guard !confident.isEmpty else { return far }
        return min(max(Double(quickselect(&confident, confident.count / 2)), near), far)
    }

    // The k-th smallest value, rearranging the array in place.
    private static func quickselect(_ values: inout [Float], _ k: Int) -> Float {
        var low = 0, high = values.count - 1
        while low < high {
            let pivot = values[(low + high) / 2]
            var i = low, j = high
            while i <= j {
                while values[i] < pivot { i += 1 }
                while values[j] > pivot { j -= 1 }
                if i <= j {
                    values.swapAt(i, j)
                    i += 1
                    j -= 1
                }
            }
            if k <= j { high = j } else if k >= i { low = i } else { return values[k] }
        }
        return values[k]
    }

    func sessionWasInterrupted(_ session: ARSession) {
        sink?.interrupted("the camera was interrupted")
    }

    func session(_ session: ARSession, didFailWithError error: Error) {
        sink?.interrupted("the camera failed: \(error.localizedDescription)")
    }

    // A tracking state as Pose names it: normal, not_available or limited_<reason>.
    private static func describe(_ state: ARCamera.TrackingState) -> String {
        switch state {
        case .normal: return "normal"
        case .notAvailable: return "not_available"
        case .limited(let reason):
            switch reason {
            case .initializing: return "limited_initializing"
            case .excessiveMotion: return "limited_excessive_motion"
            case .insufficientFeatures: return "limited_insufficient_features"
            case .relocalizing: return "limited_relocalizing"
            @unknown default: preconditionFailure("tracking is limited for a reason this app does not know: \(reason)")
            }
        }
    }

    // The stream format from the first frame with scene depth; the depth intrinsics are carried over from the color image, so the two must have one aspect ratio.
    private func streamFormat(image: CVPixelBuffer, depth: ARDepthData) -> Result<StreamFormat, Error> {
        let colorWidth = CVPixelBufferGetWidth(image), colorHeight = CVPixelBufferGetHeight(image)
        let map = depth.depthMap
        let depthWidth = CVPixelBufferGetWidth(map), depthHeight = CVPixelBufferGetHeight(map)
        guard colorWidth * depthHeight == colorHeight * depthWidth else {
            return .failure(RecorderError("ARKit color \(colorWidth)x\(colorHeight) and depth \(depthWidth)x\(depthHeight) differ in aspect ratio"))
        }
        guard let confidence = depth.confidenceMap else { return .failure(RecorderError("ARKit scene depth came without confidence")) }
        precondition(CVPixelBufferGetWidth(confidence) == depthWidth && CVPixelBufferGetHeight(confidence) == depthHeight, "confidence map differs in size from the depth map")
        precondition(CVPixelBufferGetPixelFormatType(map) == kCVPixelFormatType_DepthFloat32, "scene depth is \(fourCC(CVPixelBufferGetPixelFormatType(map))), not Float32 metres")
        return .success(StreamFormat(
            colorWidth: colorWidth, colorHeight: colorHeight, colorYCbCrMatrix: ycbcrMatrix(image),
            depthWidth: depthWidth, depthHeight: depthHeight, depthPixelFormat: CVPixelBufferGetPixelFormatType(map),
            confidencePixelFormat: CVPixelBufferGetPixelFormatType(confidence),
            frameRate: Double(StreamFormat.framesPerSecond),
            // ARCamera.intrinsics measure the principal point from the center of the upper-left pixel, as ARCamera.h says.
            principalPointOrigin: .upperLeftPixelCenter))
    }
}
