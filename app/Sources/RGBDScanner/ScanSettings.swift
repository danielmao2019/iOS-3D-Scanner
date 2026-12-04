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

    // Why these settings cannot be used; nil when they can.
    var problem: String? {
        if exposureCapsS.count != 3 { return "There must be three exposure caps." }
        if exposureCapsS.contains(where: { !($0 > 0) }) { return "Every exposure cap must be longer than 0 s." }
        if !zip(exposureCapsS, exposureCapsS.dropFirst()).allSatisfy({ $0 < $1 }) { return "Exposure caps must get longer from first to last." }
        if !(isoStepShorterBelow > 0 && isoStepLongerAbove > 0) { return "Both ISO thresholds must be above 0." }
        if !(isoStepShorterBelow < isoStepLongerAbove) { return "The step-shorter ISO must be below the step-longer ISO." }
        if !(isoHoldS > 0) { return "The ISO hold must be longer than 0 s." }
        if !(blurLimitPx > 0) { return "The blur limit must be above 0 px." }
        if !(voxelSizeM > 0) { return "The voxel size must be above 0 m." }
        if !(minDepthM > 0 && minDepthM < maxDepthM) { return "The depth range must start above 0 m and end past its start." }
        if goodVoxelSavedFrames < 1 { return "A good voxel needs at least 1 saved frame." }
        return nil
    }
}

// The settings screen: every adjustable value, a Restore defaults button, and Done, which the caller saves on.
struct SettingsView: View {
    @Binding var settings: ScanSettings
    let onDone: () -> Void

    var body: some View {
        NavigationStack {
            Form {
                Section("Exposure") {
                    ForEach(0..<3, id: \.self) { index in
                        LabeledContent("Cap \(index + 1)") {
                            HStack(spacing: 2) {
                                Text("1/")
                                TextField("N", value: denominator(index), format: .number).keyboardType(.numberPad).multilineTextAlignment(.trailing)
                                Text("s")
                            }
                        }
                    }
                    LabeledContent("Step longer above ISO") {
                        TextField("ISO", value: $settings.isoStepLongerAbove, format: .number).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
                    }
                    LabeledContent("Step shorter below ISO") {
                        TextField("ISO", value: $settings.isoStepShorterBelow, format: .number).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
                    }
                    LabeledContent("Hold (s)") {
                        TextField("s", value: $settings.isoHoldS, format: .number).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
                    }
                }
                Section("Frame selection") {
                    LabeledContent("Blur limit (px)") {
                        TextField("px", value: $settings.blurLimitPx, format: .number).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
                    }
                }
                Section("Region map") {
                    LabeledContent("Voxel size (m)") {
                        TextField("m", value: $settings.voxelSizeM, format: .number).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
                    }
                    LabeledContent("Min depth (m)") {
                        TextField("m", value: $settings.minDepthM, format: .number).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
                    }
                    LabeledContent("Max depth (m)") {
                        TextField("m", value: $settings.maxDepthM, format: .number).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
                    }
                    LabeledContent("Saved frames for good") {
                        TextField("frames", value: $settings.goodVoxelSavedFrames, format: .number).keyboardType(.numberPad).multilineTextAlignment(.trailing)
                    }
                }
                Section {
                    if let problem = settings.problem { Text(problem).foregroundStyle(.red) }
                    Button("Restore defaults") { settings = .defaults }
                }
            }
            .navigationTitle("Settings")
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done", action: onDone).disabled(settings.problem != nil)
                }
            }
        }
    }

    // Exposure cap index edited as N in 1/N s; N is rounded from the stored seconds, and a non-positive N stores 0, which problem reports.
    private func denominator(_ index: Int) -> Binding<Int> {
        Binding(
            get: { settings.exposureCapsS[index] > 0 ? Int((1 / settings.exposureCapsS[index]).rounded()) : 0 },
            set: { settings.exposureCapsS[index] = $0 > 0 ? 1.0 / Double($0) : 0 })
    }
}
