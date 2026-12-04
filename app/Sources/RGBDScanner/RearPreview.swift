import ARKit
import SceneKit
import UIKit

// The rear camera's live preview: ARKit's camera feed through an ARSCNView on the session ARKitSource runs and, while showsMesh, ARKit's scene mesh over it, each vertex coloured by its voxel's state on the region map: green good, red failed, grey unmarked.
final class RearPreview: UIView, ARSCNViewDelegate {
    // How often the mesh's colours follow the region map: at most twice a second.
    private static let refreshInterval = 0.5
    // The mesh's opacity over the camera feed.
    private static let opacity: CGFloat = 0.6
    private static let colours: [VoxelState: [Float]] = [.good: [0, 0.85, 0], .failed: [0.95, 0, 0], .unmarked: [0.55, 0.55, 0.55]]
    // Constant lighting, so a vertex shows exactly its colour.
    private static let material: SCNMaterial = {
        let material = SCNMaterial()
        material.lightingModel = .constant
        material.diffuse.contents = UIColor.white
        material.isDoubleSided = true
        return material
    }()

    private let sceneView = ARSCNView()
    private let coverage: Coverage
    // Recolours the meshes off the main queue.
    private let refreshQueue = DispatchQueue(label: "rear-preview.refresh", qos: .userInitiated)
    private var refreshTimer: Timer?
    private let lock = NSLock()
    // Under lock: each mesh anchor's node and geometry, the snapshot the colours come from, whether the mesh shows and whether a recolouring is under way.
    private var meshes: [UUID: Mesh] = [:]
    private var snapshot: CoverageSnapshot?
    private var meshShown = false
    private var refreshing = false

    // A mesh anchor's node, its geometry without colours and its vertices in the world frame; version tells a recolouring its geometry was replaced meanwhile.
    private struct Mesh {
        let node: SCNNode
        let version: Int
        let vertices: SCNGeometrySource
        let faces: SCNGeometryElement
        let worldVertices: [SIMD3<Float>]
    }

    // Set on the main queue.
    var showsMesh: Bool {
        get { lock.withLock { meshShown } }
        set {
            let nodes = lock.withLock { () -> [SCNNode] in
                meshShown = newValue
                return meshes.values.map(\.node)
            }
            for node in nodes { node.isHidden = !newValue }
            if newValue { refreshColours() }
        }
    }

    // Made on the main queue.
    init(session: ARSession, coverage: Coverage) {
        self.coverage = coverage
        super.init(frame: .zero)
        backgroundColor = .black
        sceneView.session = session
        sceneView.delegate = self
        sceneView.automaticallyUpdatesLighting = false
        sceneView.rendersCameraGrain = false
        sceneView.rendersMotionBlur = false
        sceneView.frame = bounds
        sceneView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        addSubview(sceneView)
        refreshTimer = Timer.scheduledTimer(withTimeInterval: Self.refreshInterval, repeats: true) { [weak self] _ in self?.refreshColours() }
    }

    required init?(coder: NSCoder) { preconditionFailure("not used from a storyboard") }

    deinit { refreshTimer?.invalidate() }

    // The delegate calls below run on SceneKit's render thread.

    func renderer(_ renderer: SCNSceneRenderer, nodeFor anchor: ARAnchor) -> SCNNode? {
        guard let anchor = anchor as? ARMeshAnchor else { return nil }
        let node = SCNNode()
        node.opacity = Self.opacity
        update(node, with: anchor)
        return node
    }

    func renderer(_ renderer: SCNSceneRenderer, didUpdate node: SCNNode, for anchor: ARAnchor) {
        guard let anchor = anchor as? ARMeshAnchor else { return }
        update(node, with: anchor)
    }

    func renderer(_ renderer: SCNSceneRenderer, didRemove node: SCNNode, for anchor: ARAnchor) {
        lock.withLock { meshes[anchor.identifier] = nil }
    }

    // Gives the anchor's node its mesh as it now stands, coloured from the last snapshot.
    private func update(_ node: SCNNode, with anchor: ARMeshAnchor) {
        let geometry = anchor.geometry
        let source = geometry.vertices
        precondition(source.format == .float3, "scene mesh vertices are not float3")
        let base = UnsafeRawPointer(source.buffer.contents()).advanced(by: source.offset)
        var local = [Float]()
        local.reserveCapacity(source.count * 3)
        var world = [SIMD3<Float>]()
        world.reserveCapacity(source.count)
        for i in 0..<source.count {
            let x = base.load(fromByteOffset: i * source.stride, as: Float.self)
            let y = base.load(fromByteOffset: i * source.stride + 4, as: Float.self)
            let z = base.load(fromByteOffset: i * source.stride + 8, as: Float.self)
            local.append(x)
            local.append(y)
            local.append(z)
            let p = anchor.transform * SIMD4<Float>(x, y, z, 1)
            world.append(SIMD3(p.x, p.y, p.z))
        }
        let faces = geometry.faces
        precondition(faces.indexCountPerPrimitive == 3, "scene mesh faces are not triangles")
        let element = SCNGeometryElement(data: Data(bytes: faces.buffer.contents(), count: faces.count * 3 * faces.bytesPerIndex),
                                         primitiveType: .triangles, primitiveCount: faces.count, bytesPerIndex: faces.bytesPerIndex)
        let vertices = local.withUnsafeBytes { bytes in
            SCNGeometrySource(data: Data(bytes), semantic: .vertex, vectorCount: source.count, usesFloatComponents: true,
                              componentsPerVector: 3, bytesPerComponent: 4, dataOffset: 0, dataStride: 12)
        }
        let (snapshot, shown) = lock.withLock { (self.snapshot, meshShown) }
        node.geometry = Self.geometry(vertices, element, Self.colourSource(world, snapshot))
        node.isHidden = !shown
        lock.withLock {
            let version = (meshes[anchor.identifier]?.version ?? 0) + 1
            meshes[anchor.identifier] = Mesh(node: node, version: version, vertices: vertices, faces: element, worldVertices: world)
        }
    }

    // Recolours every mesh from the region map as it now stands, unless the mesh is hidden or the last recolouring is still under way.
    private func refreshColours() {
        let begins = lock.withLock { () -> Bool in
            guard meshShown && !refreshing else { return false }
            refreshing = true
            return true
        }
        guard begins else { return }
        refreshQueue.async { [self] in
            let snapshot = coverage.snapshot()
            let entries = lock.withLock { () -> [(UUID, Mesh)] in
                self.snapshot = snapshot
                return Array(meshes)
            }
            for (id, mesh) in entries {
                let geometry = Self.geometry(mesh.vertices, mesh.faces, Self.colourSource(mesh.worldVertices, snapshot))
                lock.withLock {
                    // A mesh updated meanwhile already has geometry of its own.
                    if meshes[id]?.version == mesh.version { mesh.node.geometry = geometry }
                }
            }
            lock.withLock { refreshing = false }
        }
    }

    private static func geometry(_ vertices: SCNGeometrySource, _ faces: SCNGeometryElement, _ colours: SCNGeometrySource) -> SCNGeometry {
        let geometry = SCNGeometry(sources: [vertices, colours], elements: [faces])
        geometry.materials = [material]
        return geometry
    }

    // Each vertex's colour, RGB floats, from its voxel's state; grey for every vertex before the first snapshot.
    private static func colourSource(_ world: [SIMD3<Float>], _ snapshot: CoverageSnapshot?) -> SCNGeometrySource {
        var rgb = [Float]()
        rgb.reserveCapacity(world.count * 3)
        for point in world { rgb.append(contentsOf: colours[snapshot?.state(at: point) ?? .unmarked]!) }
        return rgb.withUnsafeBytes { bytes in
            SCNGeometrySource(data: Data(bytes), semantic: .color, vectorCount: world.count, usesFloatComponents: true,
                              componentsPerVector: 3, bytesPerComponent: 4, dataOffset: 0, dataStride: 12)
        }
    }
}
