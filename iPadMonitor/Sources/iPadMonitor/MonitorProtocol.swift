import Foundation
import CryptoKit

enum MonitorOpcode {
    // Host -> iPad
    static let frameMJPEG: UInt8 = 0x01
    static let statusText: UInt8 = 0x02
    static let frameH264: UInt8 = 0x04
    static let authChallengeOrResult: UInt8 = 0x06
    static let frameAudioPCM: UInt8 = 0x07
    static let streamStopped: UInt8 = 0x08
    static let ping: UInt8 = 0x09
    static let hostIdentity: UInt8 = 0x0A

    // Auth statuses
    static let authRequired: UInt8 = 0x00
    static let authOK: UInt8 = 0x01
    static let authFailed: UInt8 = 0x02

    // iPad -> Host
    static let cmdStart: UInt8 = 0x01
    static let cmdStop: UInt8 = 0x02
    static let touchEvent: UInt8 = 0x03
    static let cmdAck: UInt8 = 0x05
    static let authResponse: UInt8 = 0x06
    static let cmdResetPortal: UInt8 = 0x07
    static let mtEvent: UInt8 = 0x08
    static let cmdAudio: UInt8 = 0x09
    static let pong: UInt8 = 0x0A
    static let requestKeyframe: UInt8 = 0x0B
    static let keyEvent: UInt8 = 0x0C
    static let textInput: UInt8 = 0x0D
}

enum TouchInteractionMode: String, CaseIterable, Identifiable {
    case directTouch = "Táctil"
    case trackpad = "Puntero"
    var id: String { rawValue }
}

enum TouchActionType {
    static let down: UInt8 = 0
    static let move: UInt8 = 1
    static let up: UInt8 = 2
    static let rightClick: UInt8 = 3
    static let scroll: UInt8 = 4
}

enum CodecPreference: UInt8, CaseIterable, Identifiable {
    case autoH264 = 0
    case mjpeg = 1

    var id: UInt8 { rawValue }

    var displayName: String {
        switch self {
        case .autoH264: return "H.264 (Hardware)"
        case .mjpeg: return "MJPEG (Clásico)"
        }
    }
}

enum ConnectionTransport: String {
    case none = "Sin conexión"
    case usb = "Cable USB"
    case wifi = "Wi-Fi"
}

enum MonitorCrypto {
    /// Proves the PIN to the one host that owns `fingerprint`, so a relay cannot reuse the answer.
    static func hmacProof(pin: String, nonce: Data, fingerprint: Data) -> Data {
        let key = SymmetricKey(data: Data(pin.utf8))
        return Data(HMAC<SHA256>.authenticationCode(for: nonce + fingerprint, using: key))
    }

    static func fingerprint(ofCertificate der: Data) -> Data {
        Data(SHA256.hash(data: der))
    }

    /// Same short form that `host_daemon.py --show-pin` prints.
    static func shortForm(of fingerprint: Data) -> String {
        let hex = fingerprint.prefix(8).map { String(format: "%02X", $0) }.joined()
        return stride(from: 0, to: hex.count, by: 4).map { offset in
            String(hex.dropFirst(offset).prefix(4))
        }.joined(separator: " ")
    }
}

struct SendableBox<T>: @unchecked Sendable {
    let value: T
}

extension Data {
    mutating func appendBigEndian<T: FixedWidthInteger>(_ value: T) {
        Swift.withUnsafeBytes(of: value.bigEndian) { append(contentsOf: $0) }
    }

    func readUInt16BE(offset: Int) -> UInt16 {
        let i = startIndex + offset
        return (UInt16(self[i]) << 8) | UInt16(self[i + 1])
    }

    func readUInt32BE(offset: Int) -> UInt32 {
        let i = startIndex + offset
        return (UInt32(self[i]) << 24) |
               (UInt32(self[i + 1]) << 16) |
               (UInt32(self[i + 2]) << 8) |
               UInt32(self[i + 3])
    }
}
