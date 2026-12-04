import ARKit
import SceneKit
import UIKit

// The rear camera's live preview: ARKit's camera feed through an ARSCNView on the session ARKitSource runs and, while showsMesh, ARKit's scene mesh over it, each vertex coloured by its voxel's state on the region map: green good, red failed, grey unmarked. The preview keeps only the mesh ARKit added or updated in the last minute, so a long scan's mesh cannot outgrow the phone; a part scanned again comes back with ARKit's update. Every change to the scene is made on SceneKit's render thread; the colours are computed on a queue of their own and handed over.
final class RearPreview: UIView, ARSCNViewDelegate {
    // How often the mesh's colours follow the region map: at most twice a second.
    private static let refreshInterval = 0.5
    // How long the preview keeps a mesh anchor's mesh after ARKit last added or updated it, s.
    private static let meshLifetime: TimeInterval = 60
    // The mesh's opacity over the camera feed.
    private static let opacity: CGFloat = 0.6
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
    // Computes the meshes' colours off the main queue and the render thread.
    private let refreshQueue = DispatchQueue(label: "rear-preview.refresh", qos: .userInitiated)
    private var refreshTimer: Timer?
    private let lock = NSLock()
    // Under lock: each kept mesh anchor's mesh, the version the next mesh gets, the snapshot new meshes are coloured from, whether the mesh shows, whether a recolouring is under way, and the recoloured geometries waiting for the render thread, each with the version it was made for.
    private var meshes: [UUID: Mesh] = [:]
    private var nextVersion = 0
    private var snapshot: CoverageSnapshot?
    private var meshShown = false
    private var refreshing = false
    private var pending: [UUID: (version: Int, geometry: SCNGeometry, colours: [Float])] = [:]
    // Owned by the render thread: whether the nodes are shown as meshShown last said.
    private var nodesShown = false

    // A mesh anchor's node, its geometry without colours, its vertices in the world frame and the colours it shows; version, unique among all meshes ever made, tells a recolouring its geometry was replaced or dropped meanwhile; updated is when ARKit last added or updated it, on CACurrentMediaTime's clock.
    private struct Mesh {
        let node: SCNNode
        let version: Int
        let updated: TimeInterval
        let vertices: SCNGeometrySource
        let faces: SCNGeometryElement
        let worldVertices: [SIMD3<Float>]
        var colours: [Float]
    }

    // Set on the main queue; the render thread shows or hides the nodes at its next frame.
    var showsMesh: Bool {
        get { lock.withLock { meshShown } }
        set {
            lock.withLock { meshShown = newValue }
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
        node.isHidden = !nodesShown
        update(node, with: anchor)
        return node
    }

    func renderer(_ renderer: SCNSceneRenderer, didUpdate node: SCNNode, for anchor: ARAnchor) {
        guard let anchor = anchor as? ARMeshAnchor else { return }
        update(node, with: anchor)
    }

    func renderer(_ renderer: SCNSceneRenderer, didRemove node: SCNNode, for anchor: ARAnchor) {
        lock.withLock {
            meshes[anchor.identifier] = nil
            pending[anchor.identifier] = nil
        }
    }

    // Before each frame: drops the meshes ARKit has not updated for meshLifetime, shows or hides the nodes as showsMesh says and puts in the recoloured geometries whose mesh has not changed since they were made.
    func renderer(_ renderer: SCNSceneRenderer, updateAtTime time: TimeInterval) {
        let oldest = CACurrentMediaTime() - Self.meshLifetime
        let (shown, nodes, ready, dropped) = lock.withLock { () -> (Bool, [SCNNode], [(SCNNode, SCNGeometry)], [SCNNode]) in
            let stale = meshes.filter { $0.value.updated < oldest }
            for id in stale.keys {
                meshes[id] = nil
                pending[id] = nil
            }
            var ready: [(SCNNode, SCNGeometry)] = []
            for (id, recoloured) in pending {
                guard var mesh = meshes[id], mesh.version == recoloured.version else { continue }
                mesh.colours = recoloured.colours
                meshes[id] = mesh
                ready.append((mesh.node, recoloured.geometry))
            }
            pending.removeAll()
            return (meshShown, nodesShown == meshShown ? [] : meshes.values.map(\.node), ready, stale.values.map(\.node))
        }
        for node in dropped { node.geometry = nil }
        for (node, geometry) in ready { node.geometry = geometry }
        if shown != nodesShown {
            for node in nodes { node.isHidden = !shown }
            nodesShown = shown
        }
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
        let colours = Self.colours(world, lock.withLock { snapshot })
        node.geometry = Self.geometry(vertices, element, colours)
        // A node whose mesh was dropped missed the show and hide since.
        node.isHidden = !nodesShown
        lock.withLock {
            nextVersion += 1
            meshes[anchor.identifier] = Mesh(node: node, version: nextVersion, updated: CACurrentMediaTime(), vertices: vertices, faces: element, worldVertices: world, colours: colours)
        }
    }

    // Recolours, from the region map as it now stands, every mesh whose colours changed, unless the mesh is hidden or the last recolouring is still under way.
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
            var recoloured: [UUID: (version: Int, geometry: SCNGeometry, colours: [Float])] = [:]
            for (id, mesh) in entries {
                let colours = Self.colours(mesh.worldVertices, snapshot)
                guard colours != mesh.colours else { continue }
                recoloured[id] = (mesh.version, Self.geometry(mesh.vertices, mesh.faces, colours), colours)
            }
            lock.withLock {
                pending.merge(recoloured) { _, new in new }
                refreshing = false
            }
        }
    }

    private static func geometry(_ vertices: SCNGeometrySource, _ faces: SCNGeometryElement, _ colours: [Float]) -> SCNGeometry {
        let source = colours.withUnsafeBytes { bytes in
            SCNGeometrySource(data: Data(bytes), semantic: .color, vectorCount: colours.count / 3, usesFloatComponents: true,
                              componentsPerVector: 3, bytesPerComponent: 4, dataOffset: 0, dataStride: 12)
        }
        let geometry = SCNGeometry(sources: [vertices, source], elements: [faces])
        geometry.materials = [material]
        return geometry
    }

    // Each vertex's colour, RGB floats, from its voxel's state; grey for every vertex before the first snapshot.
    private static func colours(_ world: [SIMD3<Float>], _ snapshot: CoverageSnapshot?) -> [Float] {
        var rgb = [Float]()
        rgb.reserveCapacity(world.count * 3)
        for point in world {
            switch snapshot?.state(at: point) ?? .unmarked {
            case .good: rgb.append(contentsOf: [0, 0.85, 0])
            case .failed: rgb.append(contentsOf: [0.95, 0, 0])
            case .unmarked: rgb.append(contentsOf: [0.55, 0.55, 0.55])
            }
        }
        return rgb
    }
}
