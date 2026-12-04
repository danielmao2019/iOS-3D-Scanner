import ARKit
import CoreVideo
import Foundation
import simd

// A voxel's state on the region map.
enum VoxelState {
    // No saved or logged rejected frame observed it.
    case unmarked
    // Observed, but by fewer saved frames than a good voxel needs.
    case failed
    // Observed by at least the saved frames a good voxel needs.
    case good
}

// The region map at a moment: each observed voxel's count of saved frames.
struct CoverageSnapshot {
    let savedCounts: [SIMD3<Int32>: Int32]
    let voxelSizeM: Float
    let goodSavedFrames: Int32

    // The state of the voxel holding a point in ARKit's world frame, in metres.
    func state(at worldPoint: SIMD3<Float>) -> VoxelState {
        guard let count = savedCounts[Coverage.key(worldPoint, voxelSizeM: voxelSizeM)] else { return .unmarked }
        return count >= goodSavedFrames ? .good : .failed
    }
}

// The region map of a rear recording: a world voxel grid of what the saved and logged rejected frames observed, through their high-confidence depth pixels within the depth range; thread-safe, the marking done on a queue of its own.
final class Coverage {
    private static let highConfidence = UInt8(ARConfidenceLevel.high.rawValue)
    private let queue = DispatchQueue(label: "coverage", qos: .userInitiated)
    private let lock = NSLock()
    // Under lock: each observed voxel's count of saved frames, how many are good, and the settings the grid was reset with.
    private var savedCounts: [SIMD3<Int32>: Int32] = [:]
    private var good = 0
    private var voxelSizeM: Float = 0.1
    private var minDepthM: Float = 0.3
    private var maxDepthM: Float = 4.0
    private var goodSavedFrames: Int32 = 3

    // Empties the grid, which then uses the settings' voxel size, depth range and saved frames a good voxel needs; waits for the frames already added.
    func reset(settings: ScanSettings) {
        queue.sync {
            lock.withLock {
                savedCounts = [:]
                good = 0
                voxelSizeM = Float(settings.voxelSizeM)
                minDepthM = Float(settings.minDepthM)
                maxDepthM = Float(settings.maxDepthM)
                goodSavedFrames = Int32(settings.goodVoxelSavedFrames)
            }
        }
    }

    // Marks the voxels a frame observes, once each: a saved frame counts toward them, a logged rejected frame only marks them observed; the maps are copied before this returns, so the caller can release the frame at once.
    func add(depth: CVPixelBuffer, confidence: CVPixelBuffer, depthIntrinsics: matrix_float3x3, worldFromCamera: simd_float4x4, saved: Bool) {
        let width = CVPixelBufferGetWidth(depth), height = CVPixelBufferGetHeight(depth)
        precondition(CVPixelBufferGetPixelFormatType(depth) == kCVPixelFormatType_DepthFloat32, "coverage of a depth map that is not Float32 metres")
        precondition(CVPixelBufferGetPixelFormatType(confidence) == kCVPixelFormatType_OneComponent8, "coverage of a confidence map that is not one byte per pixel")
        precondition(CVPixelBufferGetWidth(confidence) == width && CVPixelBufferGetHeight(confidence) == height, "confidence map differs in size from the depth map")
        let depths: [Float] = Self.copy(depth, width: width, height: height)
        let confidences: [UInt8] = Self.copy(confidence, width: width, height: height)
        queue.async { [self] in
            // reset runs on this queue too, so the settings cannot change under this frame.
            let (size, near, far) = lock.withLock { (voxelSizeM, minDepthM, maxDepthM) }
            let keys = Self.voxels(depths: depths, confidences: confidences, width: width, height: height, k: depthIntrinsics, worldFromCamera: worldFromCamera,
                                   voxelSizeM: size, minDepthM: near, maxDepthM: far)
            lock.withLock {
                for key in keys {
                    let count = (savedCounts[key] ?? 0) + (saved ? 1 : 0)
                    savedCounts[key] = count
                    if saved && count == goodSavedFrames { good += 1 }
                }
            }
        }
    }

    // The good and failed voxel counts, once every frame added so far is marked.
    func counts() -> VoxelCounts {
        queue.sync {
            lock.withLock { VoxelCounts(good: good, failed: savedCounts.count - good) }
        }
    }

    // The grid as it stands, without waiting for frames still being marked.
    func snapshot() -> CoverageSnapshot {
        lock.withLock { CoverageSnapshot(savedCounts: savedCounts, voxelSizeM: voxelSizeM, goodSavedFrames: goodSavedFrames) }
    }

    // The voxel holding a point: its coordinates divided by the voxel size, rounded down.
    static func key(_ point: SIMD3<Float>, voxelSizeM: Float) -> SIMD3<Int32> {
        let q = (point / voxelSizeM).rounded(.down)
        return SIMD3<Int32>(Int32(q.x), Int32(q.y), Int32(q.z))
    }

    // The voxels a frame's high-confidence pixels within the depth range land in: pixel (u, v) at depth d is ((u - cx) / fx * d, -(v - cy) / fy * d, -d) in ARKit's camera frame (x right, y up, looking down -z, image rows down), with the principal point measured from the upper-left pixel center.
    private static func voxels(depths: [Float], confidences: [UInt8], width: Int, height: Int, k: matrix_float3x3, worldFromCamera: simd_float4x4,
                               voxelSizeM: Float, minDepthM: Float, maxDepthM: Float) -> Set<SIMD3<Int32>> {
        let fx = k.columns.0.x, fy = k.columns.1.y, cx = k.columns.2.x, cy = k.columns.2.y
        let rays = (0..<width).map { (Float($0) - cx) / fx }
        var keys = Set<SIMD3<Int32>>()
        for v in 0..<height {
            let up = -(Float(v) - cy) / fy
            for u in 0..<width {
                let i = v * width + u
                guard confidences[i] == highConfidence else { continue }
                let d = depths[i]
                // NaN fails both comparisons.
                guard d >= minDepthM && d <= maxDepthM else { continue }
                let world = worldFromCamera * SIMD4<Float>(rays[u] * d, up * d, -d, 1)
                keys.insert(key(SIMD3(world.x, world.y, world.z), voxelSizeM: voxelSizeM))
            }
        }
        return keys
    }

    // A map's rows without their padding.
    private static func copy<T>(_ buffer: CVPixelBuffer, width: Int, height: Int) -> [T] {
        CVPixelBufferLockBaseAddress(buffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
        let bytesPerRow = CVPixelBufferGetBytesPerRow(buffer)
        let base = CVPixelBufferGetBaseAddress(buffer)!
        return [T](unsafeUninitializedCapacity: width * height) { out, count in
            for y in 0..<height {
                memcpy(UnsafeMutableRawPointer(out.baseAddress!.advanced(by: y * width)), base.advanced(by: y * bytesPerRow), width * MemoryLayout<T>.stride)
            }
            count = width * height
        }
    }
}
