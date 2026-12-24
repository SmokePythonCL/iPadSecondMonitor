import Foundation
import Network
import UIKit

@MainActor
final class MonitorClient: ObservableObject {
    private static let usbPort: UInt16 = 8888
    private static let defaultWifiPort: UInt16 = 8889
    private static let reconnectDelays: [Double] = [0.5, 1, 2, 4, 8, 8, 15, 15, 30, 30]

    @Published private(set) var isHostConnected = false
    @Published private(set) var isStreaming = false
    @Published private(set) var isReconnecting = false
    @Published private(set) var activeTransport: ConnectionTransport = .none
    @Published private(set) var connectedHostName = ""
    @Published private(set) var fps = 0.0
    @Published private(set) var statusMessage = "Buscando tu PC por USB y Wi-Fi…"
    @Published private(set) var activeCodecLabel = "H.264"
    @Published private(set) var discoveredHosts: [DiscoveredHost] = []
    @Published private(set) var hostSupportsKeyboard = false
    @Published var isOnScreenKeyboardVisible = false

    @Published var manualHostIP: String {
        didSet { UserDefaults.standard.set(manualHostIP, forKey: "lastWifiIP") }
    }
    @Published var manualWifiPort: String {
        didSet { UserDefaults.standard.set(manualWifiPort, forKey: "lastWifiPort") }
    }
    @Published var codecPreference: CodecPreference {
        didSet { UserDefaults.standard.set(Int(codecPreference.rawValue), forKey: "codecPreference") }
    }
    @Published var isAudioEnabled: Bool {
        didSet {
            UserDefaults.standard.set(isAudioEnabled, forKey: "audioEnabled")
            if isStreaming { sendAudioPreference() }
        }
    }
    @Published var touchMode: TouchInteractionMode {
        didSet { UserDefaults.standard.set(touchMode.rawValue, forKey: "touchMode") }
    }

    @Published var isPinPromptPresented = false
    @Published private(set) var pinPromptMessage = ""

    var onVideoFrame: ((VideoFramePayload) -> Void)?

    private struct Challenge {
        let nonce: Data
        let fingerprint: Data
    }

    private struct WifiTarget {
        let endpoint: NWEndpoint
        let label: String
    }

    private let audioPlayer = PCMStreamAudioPlayer()
    private let trustedHosts = TrustedHosts()
    private let hardwareKeyboard = HardwareKeyboard()
    private var transport: NetworkTransport!

    /// What the user wants, which outlives any single connection.
    private var wantsStream = false
    /// The PC to go back to after losing Wi-Fi. Cleared when the user leaves on purpose.
    private var wifiTarget: WifiTarget?
    private var wasAuthenticated = false
    private var isInBackground = false
    private var reconnectAttempt = 0
    private var reconnectTask: Task<Void, Never>?
    private var challenge: Challenge?
    private var submitted: (fingerprint: Data, pin: String)?
    private var usedSavedPin = false
    private var pinPromptTask: Task<Void, Never>?
    private var lastKeyframeRequest = Date.distantPast

    init() {
        let defaults = UserDefaults.standard
        manualHostIP = defaults.string(forKey: "lastWifiIP") ?? ""
        manualWifiPort = defaults.string(forKey: "lastWifiPort") ?? String(Self.defaultWifiPort)
        codecPreference = CodecPreference(rawValue: UInt8(clamping: defaults.integer(forKey: "codecPreference"))) ?? .autoH264
        isAudioEnabled = defaults.bool(forKey: "audioEnabled")
        touchMode = defaults.string(forKey: "touchMode").flatMap(TouchInteractionMode.init) ?? .directTouch

        let audioPlayer = audioPlayer
        transport = NetworkTransport(
            usbPort: Self.usbPort,
            onEvent: { [weak self] in self?.handle($0) },
            onAudioPCM: { audioPlayer.enqueuePCM($0) }
        )
        hardwareKeyboard.onKey = { [weak self] usage, isDown in self?.sendKey(usage, isDown: isDown) }
        transport.resume()
    }

    // MARK: - App lifecycle

    /// Control Center or the app switcher took over, and they swallow the release of held keys.
    func resignActive() {
        hardwareKeyboard.releaseAll()
    }

    func enterBackground() {
        isInBackground = true
        reconnectTask?.cancel()
        endStreamingUI()
        transport.suspend()
    }

    func enterForeground() {
        guard isInBackground else { return }
        isInBackground = false
        transport.resume()
        // USB comes back by itself: the PC connects as soon as the listener is up
        if wifiTarget != nil && !isHostConnected {
            reconnectAttempt = 0
            reconnectWifi()
        }
    }

    // MARK: - Transport events

    private func handle(_ event: TransportEvent) {
        switch event {
        case .status(let text):
            statusMessage = text
        case .connecting(let newTransport, let label):
            endStreamingUI()
            activeTransport = newTransport
            connectedHostName = label
            isHostConnected = false
            hostSupportsKeyboard = false
            wasAuthenticated = false
            usedSavedPin = false
            clearChallenge()
            if newTransport == .usb {
                // The cable takes over; going back to Wi-Fi later would get in its way
                cancelReconnect()
                wifiTarget = nil
            } else {
                statusMessage = "Conectando con \(label)…"
            }
        case .authChallenge(let nonce, let fingerprint):
            handleChallenge(Challenge(nonce: nonce, fingerprint: fingerprint))
        case .authResult(let isAccepted):
            isAccepted ? handleConnected() : handleRejectedPin()
        case .disconnected(let reason):
            handleDisconnected(reason)
        case .hosts(let hosts):
            discoveredHosts = hosts
        case .hostSupportsKeyboard:
            hostSupportsKeyboard = true
        case .hostIdentity(let fingerprint):
            trustedHosts.trust(fingerprint)
        case .streamStopped:
            wantsStream = false
            endStreamingUI()
        case .frame(let payload):
            handleFrame(payload)
        case .fps(let measured):
            fps = measured
        }
    }

    private func handleChallenge(_ newChallenge: Challenge) {
        challenge = newChallenge
        // A saved PIN only ever goes to the PC it belongs to
        if !usedSavedPin, let pin = trustedHosts.pin(for: newChallenge.fingerprint) {
            usedSavedPin = true
            submitPin(pin)
            return
        }
        if pinPromptMessage.isEmpty {
            pinPromptMessage = trustedHosts.isTrusted(newChallenge.fingerprint)
                ? "Introduce el PIN que muestra tu PC."
                : """
                  Es la primera vez que te conectas a este PC. Introduce el PIN que muestra y comprueba que \
                  su huella sea \(MonitorCrypto.shortForm(of: newChallenge.fingerprint)).
                  """
        }
        statusMessage = "Introduce el PIN que muestra tu PC."
        pinPromptTask = Task { [weak self] in
            // After a wrong PIN the previous alert is still leaving, and SwiftUI would drop this one
            try? await Task.sleep(for: .seconds(0.6))
            guard !Task.isCancelled else { return }
            self?.isPinPromptPresented = true
        }
    }

    private func clearChallenge() {
        pinPromptTask?.cancel()
        challenge = nil
        submitted = nil
        pinPromptMessage = ""
        isPinPromptPresented = false
    }

    private func handleRejectedPin() {
        // Trying the same PIN again would only get this iPad locked out
        cancelReconnect()
        if let submitted { trustedHosts.forgetPin(for: submitted.fingerprint) }
        challenge = nil
        submitted = nil
        pinPromptMessage = "PIN incorrecto. Revisa el PIN en tu PC."
    }

    private func handleConnected() {
        if let submitted {
            trustedHosts.trust(submitted.fingerprint, pin: submitted.pin)
        }
        clearChallenge()
        wasAuthenticated = true
        isHostConnected = true
        cancelReconnect()
        if wantsStream {
            startScreen()
        } else {
            statusMessage = "Conectado (\(connectedHostName)). Pulsa “Iniciar pantalla”."
        }
    }

    private func handleDisconnected(_ reason: String) {
        let lostWifi = activeTransport == .wifi && wifiTarget != nil && (wasAuthenticated || isReconnecting)
        // A PC that never accepted us is not one to go back to
        if activeTransport == .wifi && !lostWifi { wifiTarget = nil }
        activeTransport = .none
        connectedHostName = ""
        isHostConnected = false
        hostSupportsKeyboard = false
        clearChallenge()
        statusMessage = reason
        endStreamingUI()
        if lostWifi && UIApplication.shared.applicationState != .background {
            scheduleReconnect()
        }
    }

    private func handleFrame(_ payload: VideoFramePayload) {
        // Frames still in flight after stopping must not bring the stream back
        guard wantsStream, isHostConnected else { return }
        if !isStreaming {
            isStreaming = true
            hardwareKeyboard.start()
            if isAudioEnabled { sendAudioPreference() }
        }
        let label = if case .h264 = payload { "H.264" } else { "MJPEG" }
        if activeCodecLabel != label { activeCodecLabel = label }
        onVideoFrame?(payload)
    }

    private func endStreamingUI() {
        hardwareKeyboard.stop()
        isOnScreenKeyboardVisible = false
        audioPlayer.stop()
        isStreaming = false
        fps = 0
    }

    // MARK: - Wi-Fi connection

    func connectBonjour(_ host: DiscoveredHost) {
        connectWifi(WifiTarget(endpoint: host.endpoint, label: host.name))
    }

    func connectManualWifi() {
        let address = manualHostIP.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !address.isEmpty else {
            statusMessage = "Ingresa la dirección IP de tu PC."
            return
        }
        let port = UInt16(manualWifiPort.trimmingCharacters(in: .whitespacesAndNewlines)) ?? Self.defaultWifiPort
        let endpoint = NWEndpoint.hostPort(host: .init(address), port: .init(rawValue: port) ?? 8889)
        connectWifi(WifiTarget(endpoint: endpoint, label: address))
    }

    private func connectWifi(_ target: WifiTarget) {
        cancelReconnect()
        wifiTarget = target
        transport.connectWifi(to: target.endpoint, label: target.label)
    }

    private func scheduleReconnect() {
        guard wifiTarget != nil, reconnectAttempt < Self.reconnectDelays.count else {
            isReconnecting = false
            wifiTarget = nil
            wantsStream = false
            statusMessage = "No se pudo recuperar la conexión. Vuelve a conectar cuando tu PC esté disponible."
            return
        }
        let delay = Self.reconnectDelays[reconnectAttempt]
        reconnectAttempt += 1
        isReconnecting = true
        reconnectTask?.cancel()
        reconnectTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else { return }
            self?.reconnectWifi()
        }
    }

    private func reconnectWifi() {
        reconnectTask?.cancel()
        reconnectTask = nil
        guard let wifiTarget, activeTransport == .none else { return }
        isReconnecting = true
        transport.connectWifi(to: wifiTarget.endpoint, label: wifiTarget.label)
    }

    private func cancelReconnect() {
        reconnectTask?.cancel()
        reconnectTask = nil
        reconnectAttempt = 0
        isReconnecting = false
    }

    /// The user leaves on purpose, so nothing should bring the connection back.
    func disconnectConnection() {
        cancelReconnect()
        wifiTarget = nil
        wantsStream = false
        endStreamingUI()
        transport.disconnect(reason: "Desconectado.")
        if activeTransport == .none { statusMessage = "Desconectado." }
    }

    func refreshWifiDiscovery() {
        transport.restartBrowser()
    }

    func submitPin(_ pin: String) {
        let pin = pin.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let challenge, !pin.isEmpty else {
            disconnectConnection()
            return
        }
        self.challenge = nil
        submitted = (challenge.fingerprint, pin)
        pinPromptMessage = ""
        let proof = MonitorCrypto.hmacProof(pin: pin, nonce: challenge.nonce, fingerprint: challenge.fingerprint)
        transport.answerChallenge(challenge.nonce, with: proof)
    }

    // MARK: - Screen

    func requestStartScreen() {
        guard isHostConnected else { return }
        wantsStream = true
        startScreen()
    }

    private func startScreen() {
        let bounds = UIScreen.main.nativeBounds
        var packet = Data([MonitorOpcode.cmdStart])
        packet.appendBigEndian(UInt32(bounds.width))
        packet.appendBigEndian(UInt32(bounds.height))
        packet.appendBigEndian(Float(UIScreen.main.scale).bitPattern)
        packet.append(codecPreference.rawValue)
        transport.send(packet)
        statusMessage = "Solicitando pantalla al PC…"
    }

    func requestStopScreen() {
        wantsStream = false
        transport.send(Data([MonitorOpcode.cmdStop]))
        endStreamingUI()
        statusMessage = "Transmisión detenida."
    }

    func requestResetPortal() {
        guard isHostConnected else { return }
        wantsStream = false
        transport.send(Data([MonitorOpcode.cmdResetPortal]))
        endStreamingUI()
        statusMessage = "Selección olvidada. Pulsa Iniciar para elegir otra pantalla."
    }

    /// Asks for a frame that decodes on its own, at most twice per second.
    func requestKeyframe() {
        guard isHostConnected, Date.now.timeIntervalSince(lastKeyframeRequest) > 0.5 else { return }
        lastKeyframeRequest = .now
        transport.send(Data([MonitorOpcode.requestKeyframe]))
    }

    private func sendAudioPreference() {
        isAudioEnabled ? audioPlayer.start() : audioPlayer.stop()
        transport.send(Data([MonitorOpcode.cmdAudio, isAudioEnabled ? 1 : 0]))
    }

    // MARK: - Input

    func sendTouchEvent(type: UInt8, normX: Float, normY: Float, pressure: Float = 1.0) {
        sendTouch(header: [MonitorOpcode.touchEvent, type], normX, normY, pressure)
    }

    func sendMultiTouchEvent(slot: UInt8, phase: UInt8, normX: Float, normY: Float, pressure: Float = 1.0) {
        sendTouch(header: [MonitorOpcode.mtEvent, slot, phase], normX, normY, pressure)
    }

    private func sendTouch(header: [UInt8], _ x: Float, _ y: Float, _ pressure: Float) {
        guard isHostConnected else { return }
        var packet = Data(header)
        for value in [x, y, pressure] { packet.appendBigEndian(value.bitPattern) }
        transport.send(packet)
    }

    func sendKey(_ usage: UInt16, isDown: Bool) {
        // Older hosts would read the payload of these packets as commands
        guard isHostConnected, hostSupportsKeyboard else { return }
        var packet = Data([MonitorOpcode.keyEvent])
        packet.appendBigEndian(usage)
        packet.append(isDown ? 1 : 0)
        transport.send(packet)
    }

    func sendText(_ text: String) {
        guard isHostConnected, hostSupportsKeyboard else { return }
        let bytes = Data(text.utf8)
        guard !bytes.isEmpty, let length = UInt16(exactly: bytes.count) else { return }
        var packet = Data([MonitorOpcode.textInput])
        packet.appendBigEndian(length)
        transport.send(packet + bytes)
    }
}
