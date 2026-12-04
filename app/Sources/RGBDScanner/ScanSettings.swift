import Foundation
import SwiftUI

// The torch's mode for a rear recording, chosen before Record: Auto turns it on by itself once exposure is at its longest cap and ISO stays high, Off never does.
enum TorchMode: String, Codable, CaseIterable, Identifiable {
    case auto, off

    var id: String { rawValue }

    var label: String { self == .auto ? "Auto" : "Off" }
}

// The rear recording's adjustable values, changed in the settings screen while not recording and saved in each rear recording's scan metadata.
struct ScanSettings: Codable, Equatable {
    // The exposure ladder's maximum exposure durations, in seconds, shortest first.
    var exposureCapsS: [Double]
    // ISO above which, held for isoHoldS, exposure steps to the next longer cap.
    var isoStepLongerAbove: Double
    // ISO below which, held for isoHoldS, exposure steps to the next shorter cap.
    var isoStepShorterBelow: Double
    // How long, in seconds, ISO must stay past a threshold before a step.
    var isoHoldS: Double
    // A frame whose blur score exceeds this, in color pixels, is never saved.
    var blurLimitPx: Double
    // The edge of a region map voxel, in metres.
    var voxelSizeM: Double
    // The depth range, in metres, of the pixels through which a frame observes voxels.
    var minDepthM: Double
    var maxDepthM: Double
    // The saved frames that must observe a voxel for it to be good.
    var goodVoxelSavedFrames: Int

    static let defaults = ScanSettings(
        exposureCapsS: [1.0 / 250, 1.0 / 125, 1.0 / 60],
        isoStepLongerAbove: 1600,
        isoStepShorterBelow: 640,
        isoHoldS: 1.0,
        blurLimitPx: 3.0,
        voxelSizeM: 0.10,
        minDepthM: 0.3,
        maxDepthM: 4.0,
        goodVoxelSavedFrames: 3)

    private static let key = "scanSettings"

    // The saved settings; the defaults when none are saved or the saved ones cannot be read or are invalid.
    static func load() -> ScanSettings {
        guard let data = UserDefaults.standard.data(forKey: key),
              let settings = try? JSONDecoder().decode(ScanSettings.self, from: data),
              settings.problem == nil else { return .defaults }
        return settings
    }

    func save() {
        guard let data = try? JSONEncoder().encode(self) else { preconditionFailure("scan settings do not encode") }
        UserDefaults.standard.set(data, forKey: Self.key)
    }

    // Why these settings cannot be used; nil when they can. Each value is bounded so a typo cannot reach a recording: caps 1/8000 to 1/2 s, ISO 1 to 100000, hold 0.1 to 10 s, blur 0.01 to 100 px, voxel 1 cm to 1 m, depth 0.05 to 10 m, 1 to 1000 saved frames.
    var problem: String? {
        if exposureCapsS.count != 3 { return "There must be three exposure caps." }
        if exposureCapsS.contains(where: { !(1.0 / 8000 ... 0.5).contains($0) }) { return "Every exposure cap must be between 1/8000 and 1/2 s." }
        if !zip(exposureCapsS, exposureCapsS.dropFirst()).allSatisfy({ $0 < $1 }) { return "Exposure caps must get longer from first to last." }
        if !((1 ... 100_000).contains(isoStepShorterBelow) && (1 ... 100_000).contains(isoStepLongerAbove)) { return "Both ISO thresholds must be between 1 and 100000." }
        if !(isoStepShorterBelow < isoStepLongerAbove) { return "The step-shorter ISO must be below the step-longer ISO." }
        if !(0.1 ... 10).contains(isoHoldS) { return "The ISO hold must be between 0.1 and 10 s." }
        if !(0.01 ... 100).contains(blurLimitPx) { return "The blur limit must be between 0.01 and 100 px." }
        if !(0.01 ... 1).contains(voxelSizeM) { return "The voxel size must be between 0.01 and 1 m." }
        if !((0.05 ... 10).contains(minDepthM) && (0.05 ... 10).contains(maxDepthM) && minDepthM < maxDepthM) { return "The depth range must lie within 0.05 to 10 m and end past its start." }
        if !(1 ... 1000).contains(goodVoxelSavedFrames) { return "A good voxel needs 1 to 1000 saved frames." }
        return nil
    }
}

// The settings screen: every adjustable value as typed text, read as it is typed, Restore defaults, Cancel, which keeps the settings as they were, and Done, which hands the values to onSave once they are valid.
struct SettingsView: View {
    let onSave: (ScanSettings) -> Void
    let onCancel: () -> Void
    @State private var draft: Draft

    init(settings: ScanSettings, onSave: @escaping (ScanSettings) -> Void, onCancel: @escaping () -> Void) {
        self.onSave = onSave
        self.onCancel = onCancel
        _draft = State(initialValue: Draft(settings))
    }

    // The fields' text; exposure caps as N in 1/N s.
    private struct Draft {
        var capDenominators: [String]
        var isoStepLongerAbove: String
        var isoStepShorterBelow: String
        var isoHoldS: String
        var blurLimitPx: String
        var voxelSizeM: String
        var minDepthM: String
        var maxDepthM: String
        var goodVoxelSavedFrames: String

        init(_ settings: ScanSettings) {
            let text = { (value: Double) in String(format: "%g", value) }
            capDenominators = settings.exposureCapsS.map { String(Int((1 / $0).rounded())) }
            isoStepLongerAbove = text(settings.isoStepLongerAbove)
            isoStepShorterBelow = text(settings.isoStepShorterBelow)
            isoHoldS = text(settings.isoHoldS)
            blurLimitPx = text(settings.blurLimitPx)
            voxelSizeM = text(settings.voxelSizeM)
            minDepthM = text(settings.minDepthM)
            maxDepthM = text(settings.maxDepthM)
            goodVoxelSavedFrames = String(settings.goodVoxelSavedFrames)
        }

        // The settings the text reads as; nil when a field is not a number.
        var settings: ScanSettings? {
            let number = { (text: String) in Double(text.trimmingCharacters(in: .whitespaces)) }
            let denominators = capDenominators.compactMap { Int($0.trimmingCharacters(in: .whitespaces)) }
            guard denominators.count == 3, denominators.allSatisfy({ $0 > 0 }),
                  let longer = number(isoStepLongerAbove), let shorter = number(isoStepShorterBelow), let hold = number(isoHoldS),
                  let blur = number(blurLimitPx), let voxel = number(voxelSizeM), let minDepth = number(minDepthM), let maxDepth = number(maxDepthM),
                  let frames = Int(goodVoxelSavedFrames.trimmingCharacters(in: .whitespaces)) else { return nil }
            return ScanSettings(exposureCapsS: denominators.map { 1.0 / Double($0) }, isoStepLongerAbove: longer, isoStepShorterBelow: shorter, isoHoldS: hold,
                                blurLimitPx: blur, voxelSizeM: voxel, minDepthM: minDepth, maxDepthM: maxDepth, goodVoxelSavedFrames: frames)
        }

        var problem: String? { settings.map { $0.problem } ?? "Every field must be a number." }
    }

    var body: some View {
        NavigationStack {
            Form {
                Section("Exposure") {
                    ForEach(0..<3, id: \.self) { index in
                        field("Cap \(index + 1) (1/N s)", $draft.capDenominators[index], .numberPad)
                    }
                    field("Step longer above ISO", $draft.isoStepLongerAbove, .numberPad)
                    field("Step shorter below ISO", $draft.isoStepShorterBelow, .numberPad)
                    field("Hold (s)", $draft.isoHoldS, .decimalPad)
                }
                Section("Frame selection") {
                    field("Blur limit (px)", $draft.blurLimitPx, .decimalPad)
                }
                Section("Region map") {
                    field("Voxel size (m)", $draft.voxelSizeM, .decimalPad)
                    field("Min depth (m)", $draft.minDepthM, .decimalPad)
                    field("Max depth (m)", $draft.maxDepthM, .decimalPad)
                    field("Saved frames for good", $draft.goodVoxelSavedFrames, .numberPad)
                }
                Section {
                    if let problem = draft.problem { Text(problem).foregroundStyle(.red) }
                    Button("Restore defaults") { draft = Draft(.defaults) }
                }
            }
            .navigationTitle("Settings")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel", action: onCancel) }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { if let settings = draft.settings, settings.problem == nil { onSave(settings) } }
                        .disabled(draft.problem != nil)
                }
            }
        }
        .interactiveDismissDisabled()
    }

    private func field(_ label: String, _ text: Binding<String>, _ keyboard: UIKeyboardType) -> some View {
        LabeledContent(label) {
            TextField(label, text: text).keyboardType(keyboard).multilineTextAlignment(.trailing)
        }
    }
}
