import AVFoundation
import Foundation

/// Plays the PC audio, and gets it back after calls, Siri, or a change of headphones.
final class PCMStreamAudioPlayer: @unchecked Sendable {
    private static let bytesPerFrame = 4  // 2 channels * 2 bytes (S16LE)
    private static let maxPendingBuffers = 6
    private static let maxStartAttempts = 6

    private let queue = DispatchQueue(label: "com.SmokePythonCL.iPadMonitor.audio", qos: .userInteractive)
    private let format = AVAudioFormat(
        commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 2, interleaved: false
    )!

    private var engine = AVAudioEngine()
    private var player = AVAudioPlayerNode()
    private var isWanted = false
    private var isRunning = false
    private var pendingBuffers = 0
    /// Buffers scheduled before a restart must not count against the new player.
    private var generation = 0

    init() {
        let center = NotificationCenter.default
        center.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: nil) { [weak self] note in
            let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
            let hasBegun = raw.flatMap(AVAudioSession.InterruptionType.init) == .began
            guard let self else { return }
            self.queue.async { hasBegun ? self.halt() : self.restart() }
        }
        for name in [Notification.Name.AVAudioEngineConfigurationChange, AVAudioSession.mediaServicesWereResetNotification] {
            center.addObserver(forName: name, object: nil, queue: nil) { [weak self] note in
                guard let self else { return }
                let source = (note.object as? AVAudioEngine).map(ObjectIdentifier.init)
                self.queue.async {
                    // The system stops the engine when its route changes. One that still runs needs
                    // nothing, and restarting it could announce another change.
                    let isCurrent = source == nil || source == ObjectIdentifier(self.engine)
                    if isCurrent && !(source != nil && self.engine.isRunning) { self.restart() }
                }
            }
        }
    }

    func start() {
        queue.async {
            self.isWanted = true
            if !self.isRunning { self.restart() }
        }
    }

    func stop() {
        queue.async {
            guard self.isWanted else { return }
            self.isWanted = false
            self.halt()
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    private func halt() {
        generation += 1
        pendingBuffers = 0
        isRunning = false
        player.stop()
        engine.stop()
    }

    private func restart(attempt: Int = 1) {
        halt()
        guard isWanted else { return }
        // A fresh engine picks up the new route; the old one may be unusable after a media reset
        engine = AVAudioEngine()
        player = AVAudioPlayerNode()
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: format)
        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try session.setPreferredSampleRate(format.sampleRate)
            try session.setPreferredIOBufferDuration(0.01)
            try session.setActive(true)
            try engine.start()
            player.play()
            isRunning = true
        } catch {
            // Right after a call or a route change the session can refuse for a moment
            guard attempt < Self.maxStartAttempts else {
                print("Audio no disponible: \(error.localizedDescription)")
                return
            }
            let failedGeneration = generation
            queue.asyncAfter(deadline: .now() + 0.5 * Double(attempt)) {
                if self.isWanted && self.generation == failedGeneration { self.restart(attempt: attempt + 1) }
            }
        }
    }

    func enqueuePCM(_ data: Data) {
        queue.async { self.schedule(data) }
    }

    private func schedule(_ data: Data) {
        let frameCount = data.count / Self.bytesPerFrame
        // Dropping the excess keeps audio in sync with the video
        guard isRunning, engine.isRunning, frameCount > 0, pendingBuffers < Self.maxPendingBuffers,
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frameCount)),
              let channels = buffer.floatChannelData
        else { return }

        buffer.frameLength = AVAudioFrameCount(frameCount)
        data.withUnsafeBytes { raw in
            for frame in 0..<frameCount {
                for channel in 0..<2 {
                    let sample = raw.loadUnaligned(
                        fromByteOffset: frame * Self.bytesPerFrame + channel * 2, as: Int16.self
                    )
                    channels[channel][frame] = Float(Int16(littleEndian: sample)) / 32_768
                }
            }
        }

        pendingBuffers += 1
        let scheduledGeneration = generation
        player.scheduleBuffer(buffer) { [weak self] in
            guard let self else { return }
            self.queue.async {
                if self.generation == scheduledGeneration { self.pendingBuffers -= 1 }
            }
        }
    }
}
