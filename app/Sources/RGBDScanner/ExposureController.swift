import AVFoundation

// Caps the rear camera's auto exposure and steps the cap along the settings' ladder, and turns the torch on in a dark room, while recording; every call comes on the capture data queue.
// ARKit owns the device's format and session, so only the exposure cap and the torch are touched here.
final class ExposureController {
    private let device: AVCaptureDevice
    private var settings: ScanSettings?
    private var torchMode: TorchMode = .off
    // Whether the auto triggers run: from begin to end.
    private var recording = false
    // The ladder rung in use, an index into settings.exposureCapsS.
    private var index = 0
    // When ISO began to stay above isoStepLongerAbove, or below isoStepShorterBelow, without a break; nil while it does not.
    private var aboveSince: TimeInterval?
    private var belowSince: TimeInterval?

    // The cap last set on the device, in seconds; 0 before the first apply.
    private(set) var activeCapS: Double = 0
    // Whether the torch is on, as last set on the device.
    private(set) var torchOn = false

    init(device: AVCaptureDevice) {
        self.device = device
    }

    // Sets the first cap with auto exposure and the torch off; called once the session delivers its first frame, and at Stop through end.
    func apply(settings: ScanSettings) {
        self.settings = settings
        index = 0
        setCap(settings.exposureCapsS[0])
        setTorch(false)
    }

    // Starts the auto triggers at Record, from the first cap with the torch off.
    func begin(settings: ScanSettings, torchMode: TorchMode) {
        apply(settings: settings)
        self.torchMode = torchMode
        aboveSince = nil
        belowSince = nil
        recording = true
    }

    // Feeds one ARKit frame's ISO at its timestamp, stepping the cap or turning the torch on once ISO has held past a threshold for isoHoldS; a nil ISO breaks neither run.
    func observe(iso: Double?, at time: TimeInterval) {
        guard recording, let settings, let iso else { return }
        if iso > settings.isoStepLongerAbove {
            if aboveSince == nil { aboveSince = time }
        } else {
            aboveSince = nil
        }
        if iso < settings.isoStepShorterBelow {
            if belowSince == nil { belowSince = time }
        } else {
            belowSince = nil
        }
        let last = settings.exposureCapsS.count - 1
        if let aboveSince, time - aboveSince >= settings.isoHoldS {
            if index < last {
                step(to: index + 1, settings: settings)
            } else if torchMode == .auto && !torchOn {
                // Once on, the torch stays on until Stop.
                setTorch(true)
            }
        } else if let belowSince, time - belowSince >= settings.isoHoldS, index > 0 {
            step(to: index - 1, settings: settings)
        }
    }

    // Stops the auto triggers at Stop, turning the torch off and the cap back to the first.
    func end() {
        recording = false
        aboveSince = nil
        belowSince = nil
        if let settings { apply(settings: settings) }
    }

    // Moves to a rung and restarts both runs, so the next step needs a fresh hold.
    private func step(to newIndex: Int, settings: ScanSettings) {
        index = newIndex
        setCap(settings.exposureCapsS[newIndex])
        aboveSince = nil
        belowSince = nil
    }

    // Sets the longest exposure auto exposure may choose, clamped to the format's range, keeping auto exposure on; a device that cannot be locked keeps its cap.
    private func setCap(_ seconds: Double) {
        let format = device.activeFormat
        let wanted = CMTime(seconds: seconds, preferredTimescale: 1_000_000)
        let cap = CMTimeClampToRange(wanted, range: CMTimeRange(start: format.minExposureDuration, end: format.maxExposureDuration))
        guard (try? device.lockForConfiguration()) != nil else { return }
        if device.isExposureModeSupported(.continuousAutoExposure) { device.exposureMode = .continuousAutoExposure }
        device.activeMaxExposureDuration = cap
        device.unlockForConfiguration()
        activeCapS = CMTimeGetSeconds(cap)
    }

    // Turns the torch on or off; torchOn changes only when the device took the change.
    private func setTorch(_ on: Bool) {
        let mode: AVCaptureDevice.TorchMode = on ? .on : .off
        guard device.hasTorch, device.isTorchModeSupported(mode) else {
            if !on { torchOn = false }
            return
        }
        guard (try? device.lockForConfiguration()) != nil else { return }
        device.torchMode = mode
        device.unlockForConfiguration()
        torchOn = on
    }
}
