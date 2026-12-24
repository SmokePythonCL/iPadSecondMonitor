import Foundation
import Network
import QuartzCore
import Security
import UIKit

struct DiscoveredHost: Identifiable, Hashable, @unchecked Sendable {
    let id: String
    let name: String
    let endpoint: NWEndpoint
}

enum VideoFramePayload: Sendable {
    case h264(Data)
    case mjpeg(SendableBox<UIImage>)
}

enum TransportEvent: Sendable {
    case status(String)
    case connecting(ConnectionTransport, label: String)
    case authChallenge(nonce: Data, fingerprint: Data)
    case authResult(Bool)
    case disconnected(String)
    case hosts([DiscoveredHost])
    case hostSupportsKeyboard
    case hostIdentity(Data)
    case streamStopped
    case frame(VideoFramePayload)
    case fps(Double)
}

/// The certificate one connection presented. A late callback of a replaced connection writes to its own.
private final class PeerIdentity: @unchecked Sendable {
    static let fingerprintSize = 32
    var fingerprint = Data()
}

/// Owns every socket. All of its state lives on `queue`, and events reach the main queue in order.
final class NetworkTransport: @unchecked Sendable {
    private static let serviceType = "_ipadmonitor._tcp"
    private static let connectTimeout: TimeInterval = 10
    private static let listenerRetryDelay: TimeInterval = 1
    private static let maxFrameSize = 25_000_000
    private static let maxAudioSize = 1_000_000

    private let queue = DispatchQueue(label: "com.SmokePythonCL.iPadMonitor.net", qos: .userInteractive)
    private let usbPort: NWEndpoint.Port
    private var isRunning = false
    private var usbListener: NWListener?
    private var wifiBrowser: NWBrowser?
    private var connection: NWConnection?
    private var transport: ConnectionTransport = .none
    private var peer = PeerIdentity()
    private var pendingNonce: Data?
    private var hasAnsweredChallenge = false
    private var isAuthenticated = false
    private var lastHostStatus: String?
    private var receivedPing = false
    private var buffer = Data()
    private var frameCounter = 0
    private var lastFpsTime: TimeInterval = 0

    /// Called on the main actor.
    private let onEvent: @MainActor @Sendable (TransportEvent) -> Void
    /// Called on the network queue: audio must not wait for the UI.
    private let onAudioPCM: @Sendable (Data) -> Void

    init(
        usbPort: UInt16,
        onEvent: @escaping @MainActor @Sendable (TransportEvent) -> Void,
        onAudioPCM: @escaping @Sendable (Data) -> Void
    ) {
        self.usbPort = NWEndpoint.Port(rawValue: usbPort)!
        self.onEvent = onEvent
        self.onAudioPCM = onAudioPCM
    }

    private func emit(_ event: TransportEvent) {
        // Tasks give no ordering guarantee, and video frames cannot be decoded out of order
        DispatchQueue.main.async { [onEvent] in
            MainActor.assumeIsolated { onEvent(event) }
        }
    }

    // MARK: - Lifecycle

    func resume() {
        queue.async {
            guard !self.isRunning else { return }
            self.isRunning = true
            self.startUSBListener()
            self.startBrowser()
        }
    }

    /// iPadOS reclaims the sockets of suspended apps, so they are closed before that happens.
    func suspend() {
        queue.async {
            self.isRunning = false
            self.usbListener?.cancel()
            self.usbListener = nil
            self.wifiBrowser?.cancel()
            self.wifiBrowser = nil
            self.dropConnection(reason: "En pausa mientras la app está en segundo plano.")
        }
    }

    func restartBrowser() {
        queue.async {
            guard self.isRunning else { return }
            self.wifiBrowser?.cancel()
            self.startBrowser()
        }
    }

    func connectWifi(to endpoint: NWEndpoint, label: String) {
        queue.async {
            let peer = PeerIdentity()
            let connection = NWConnection(to: endpoint, using: self.wifiParameters(identifying: peer))
            self.attach(connection, transport: .wifi, label: label, peer: peer)
            self.queue.asyncAfter(deadline: .now() + Self.connectTimeout) { [weak connection] in
                guard let connection, self.connection === connection, connection.state != .ready else {
                    return
                }
                self.dropConnection(reason: "No se pudo conectar con \(label).")
            }
        }
    }

    func disconnect(reason: String) {
        queue.async { self.dropConnection(reason: reason) }
    }

    func send(_ data: Data) {
        queue.async { self.connection?.send(content: data, completion: .idempotent) }
    }

    /// Answers one specific challenge. By now another connection may have replaced the one that asked.
    func answerChallenge(_ nonce: Data, with proof: Data) {
        queue.async {
            guard self.pendingNonce == nonce else { return }
            self.pendingNonce = nil
            self.hasAnsweredChallenge = true
            self.connection?.send(content: Data([MonitorOpcode.authResponse]) + proof, completion: .idempotent)
        }
    }

    // MARK: - USB

    private func startUSBListener() {
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        let parameters = NWParameters(tls: nil, tcp: tcp)
        parameters.allowLocalEndpointReuse = true
        let listener: NWListener
        do {
            listener = try NWListener(using: parameters, on: usbPort)
        } catch {
            retryUSBListener(after: error)
            return
        }
        listener.stateUpdateHandler = { [weak self, weak listener] state in
            guard let self, let listener, self.usbListener === listener else { return }
            if case .failed(let error) = state {
                listener.cancel()
                self.usbListener = nil
                self.retryUSBListener(after: error)
            }
        }
        listener.newConnectionHandler = { [weak self] incoming in
            self?.acceptUSB(incoming)
        }
        usbListener = listener
        listener.start(queue: queue)
    }

    private func retryUSBListener(after error: Error) {
        emit(.status("El puerto USB no está disponible (\(error.localizedDescription)). Reintentando…"))
        queue.asyncAfter(deadline: .now() + Self.listenerRetryDelay) { [weak self] in
            guard let self, self.isRunning, self.usbListener == nil else { return }
            self.startUSBListener()
        }
    }

    private func acceptUSB(_ incoming: NWConnection) {
        // usbmuxd connects from the iPad itself. Anything else is somebody on the network posing as
        // the cable, which needs no PIN.
        guard Self.isLoopback(incoming.endpoint), transport != .wifi else {
            incoming.cancel()
            return
        }
        attach(incoming, transport: .usb, label: "Cable USB", peer: PeerIdentity())
    }

    private static func isLoopback(_ endpoint: NWEndpoint) -> Bool {
        guard case .hostPort(let host, _) = endpoint else { return false }
        switch host {
        case .ipv4(let address): return address.isLoopback
        case .ipv6(let address): return address.isLoopback || address.asIPv4?.isLoopback == true
        default: return false
        }
    }

    // MARK: - Wi-Fi

    private func wifiParameters(identifying peer: PeerIdentity) -> NWParameters {
        let tls = NWProtocolTLS.Options()
        sec_protocol_options_set_min_tls_protocol_version(tls.securityProtocolOptions, .TLSv13)
        // A resumed session does not present the certificate, so there would be nothing to check
        sec_protocol_options_set_tls_resumption_enabled(tls.securityProtocolOptions, false)
        // The certificate is self-signed: it is accepted here and judged by its fingerprint before
        // the PIN is used. See MonitorClient.handleChallenge.
        sec_protocol_options_set_verify_block(
            tls.securityProtocolOptions,
            { _, trust, complete in
                let chain = SecTrustCopyCertificateChain(sec_trust_copy_ref(trust).takeRetainedValue())
                guard let leaf = (chain as? [SecCertificate])?.first else {
                    complete(false)
                    return
                }
                peer.fingerprint = MonitorCrypto.fingerprint(ofCertificate: SecCertificateCopyData(leaf) as Data)
                complete(true)
            },
            queue
        )
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        tcp.enableKeepalive = true
        tcp.keepaliveIdle = 5
        tcp.keepaliveInterval = 3
        tcp.keepaliveCount = 3
        return NWParameters(tls: tls, tcp: tcp)
    }

    private func startBrowser() {
        let browser = NWBrowser(for: .bonjour(type: Self.serviceType, domain: nil), using: NWParameters())
        browser.stateUpdateHandler = { [weak self, weak browser] state in
            guard let self, let browser, self.wifiBrowser === browser, case .failed = state else { return }
            browser.cancel()
            self.wifiBrowser = nil
            self.queue.asyncAfter(deadline: .now() + Self.listenerRetryDelay) {
                if self.isRunning && self.wifiBrowser == nil { self.startBrowser() }
            }
        }
        browser.browseResultsChangedHandler = { [weak self] results, _ in
            let hosts = results.compactMap { result -> DiscoveredHost? in
                guard case .service(let name, _, _, _) = result.endpoint else { return nil }
                return DiscoveredHost(id: name, name: name, endpoint: result.endpoint)
            }
            self?.emit(.hosts(hosts.sorted { $0.name < $1.name }))
        }
        wifiBrowser = browser
        browser.start(queue: queue)
    }

    // MARK: - Connection

    private func attach(_ newConnection: NWConnection, transport: ConnectionTransport, label: String, peer: PeerIdentity) {
        connection?.cancel()
        connection = newConnection
        self.transport = transport
        self.peer = peer
        pendingNonce = nil
        hasAnsweredChallenge = false
        isAuthenticated = false
        lastHostStatus = nil
        receivedPing = false
        buffer = Data()
        frameCounter = 0
        lastFpsTime = 0
        emit(.connecting(transport, label: label))

        newConnection.stateUpdateHandler = { [weak self, weak newConnection] state in
            guard let self, let newConnection, self.connection === newConnection else { return }
            switch state {
            case .ready:
                newConnection.send(content: Data([MonitorOpcode.cmdAck]), completion: .idempotent)
                self.receive(on: newConnection)
            case .waiting(let error):
                // Also the state in which iPadOS asks for local network access, so keep waiting
                self.emit(.status("Conectando con \(label): \(error.localizedDescription)"))
            case .failed(let error):
                self.dropConnection(reason: "Error de conexión: \(error.localizedDescription)")
            default:
                break
            }
        }
        newConnection.start(queue: queue)
    }

    private func dropConnection(reason: String) {
        guard let dropped = connection else { return }
        connection = nil
        transport = .none
        buffer = Data()
        dropped.cancel()
        emit(.disconnected(reason))
    }

    private func receive(on current: NWConnection) {
        current.receive(minimumIncompleteLength: 1, maximumLength: 262_144) { [weak self] content, _, isComplete, error in
            guard let self, self.connection === current else { return }
            if let content, !content.isEmpty {
                self.buffer.append(content)
                self.parseBuffer()
            }
            if let error {
                self.dropConnection(reason: "Conexión perdida: \(error.localizedDescription)")
            } else if isComplete {
                // Before accepting us, the PC only hangs up after saying why
                let explanation = self.isAuthenticated ? nil : self.lastHostStatus
                self.dropConnection(reason: explanation ?? "El PC cerró la conexión.")
            } else if self.connection === current {
                self.receive(on: current)
            }
        }
    }

    // MARK: - Parsing

    private enum Packet {
        case complete(Int)
        case incomplete
        case corrupt
    }

    private func parseBuffer() {
        var consumed = 0
        parsing: while consumed < buffer.count {
            switch parsePacket(at: consumed) {
            case .complete(let length):
                consumed += length
            case .incomplete:
                break parsing
            case .corrupt:
                dropConnection(reason: "El PC envió datos no válidos.")
                return
            }
        }
        // Removing the prefix once per read avoids moving the whole buffer for every packet
        if consumed == buffer.count {
            buffer = Data()
        } else if consumed > 0 {
            buffer = Data(buffer.dropFirst(consumed))
        }
    }

    private func parsePacket(at offset: Int) -> Packet {
        switch buffer[buffer.startIndex + offset] {
        case MonitorOpcode.frameMJPEG:
            return parseSized(at: offset, header: 5, limit: Self.maxFrameSize) { data in
                guard let image = UIImage(data: data)?.preparingForDisplay() else { return }
                self.emitFrame(.mjpeg(SendableBox(value: image)))
            }
        case MonitorOpcode.frameH264:
            return parseSized(at: offset, header: 6, limit: Self.maxFrameSize) { self.emitFrame(.h264($0)) }
        case MonitorOpcode.frameAudioPCM:
            return parseSized(at: offset, header: 5, limit: Self.maxAudioSize) { self.onAudioPCM($0) }
        case MonitorOpcode.statusText:
            guard let length = bytes(at: offset + 1, count: 2)?.readUInt16BE(offset: 0) else { return .incomplete }
            guard let text = bytes(at: offset + 3, count: Int(length)) else { return .incomplete }
            let status = String(decoding: text, as: UTF8.self)
            lastHostStatus = status
            emit(.status(status))
            return .complete(3 + Int(length))
        case MonitorOpcode.authChallengeOrResult:
            return parseAuth(at: offset)
        case MonitorOpcode.hostIdentity:
            guard let fingerprint = bytes(at: offset + 1, count: 32) else { return .incomplete }
            // Only the cable vouches for this; over Wi-Fi it would prove nothing
            if transport == .usb { emit(.hostIdentity(fingerprint)) }
            return .complete(33)
        case MonitorOpcode.ping:
            if !receivedPing {
                receivedPing = true
                emit(.hostSupportsKeyboard)
            }
            connection?.send(content: Data([MonitorOpcode.pong]), completion: .idempotent)
            return .complete(1)
        case MonitorOpcode.streamStopped:
            emit(.streamStopped)
            return .complete(1)
        default:
            // By convention, a packet that older peers may not know is a single byte
            return .complete(1)
        }
    }

    private func parseAuth(at offset: Int) -> Packet {
        guard let status = bytes(at: offset + 1, count: 1)?.first else { return .incomplete }
        guard status == MonitorOpcode.authRequired else {
            // The cable needs no PIN. Over Wi-Fi, a PC that accepts us without asking is an impostor.
            guard transport == .usb || hasAnsweredChallenge else { return .corrupt }
            hasAnsweredChallenge = false
            isAuthenticated = status == MonitorOpcode.authOK
            emit(.authResult(isAuthenticated))
            return .complete(2)
        }
        guard let nonce = bytes(at: offset + 2, count: 32) else { return .incomplete }
        guard peer.fingerprint.count == PeerIdentity.fingerprintSize else { return .corrupt }
        pendingNonce = nonce
        emit(.authChallenge(nonce: nonce, fingerprint: peer.fingerprint))
        return .complete(34)
    }

    /// Parses a packet whose header ends with a 32-bit payload length.
    private func parseSized(at offset: Int, header: Int, limit: Int, deliver: (Data) -> Void) -> Packet {
        guard let sizeField = bytes(at: offset + header - 4, count: 4) else { return .incomplete }
        let length = Int(sizeField.readUInt32BE(offset: 0))
        guard length <= limit else { return .corrupt }
        guard let payload = bytes(at: offset + header, count: length) else { return .incomplete }
        if !payload.isEmpty { deliver(payload) }
        return .complete(header + length)
    }

    private func bytes(at offset: Int, count: Int) -> Data? {
        guard buffer.count >= offset + count else { return nil }
        let start = buffer.startIndex + offset
        return Data(buffer[start..<(start + count)])
    }

    private func emitFrame(_ payload: VideoFramePayload) {
        emit(.frame(payload))
        frameCounter += 1
        let now = CACurrentMediaTime()
        if lastFpsTime == 0 {
            lastFpsTime = now
        } else if now - lastFpsTime >= 1 {
            emit(.fps(Double(frameCounter) / (now - lastFpsTime)))
            frameCounter = 0
            lastFpsTime = now
        }
    }
}
