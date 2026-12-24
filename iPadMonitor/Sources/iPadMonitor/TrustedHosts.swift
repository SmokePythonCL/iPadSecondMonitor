import Foundation
import Security

/// PCs this iPad has paired with: certificate fingerprint and the PIN that worked, in the Keychain.
@MainActor
final class TrustedHosts {
    private static let service = "com.SmokePythonCL.iPadMonitor.hosts"
    private static let account = "paired"

    /// Fingerprint (hex) to PIN. The PIN is empty for PCs paired over USB that never asked for one.
    private var pins: [String: String]

    init() {
        var item: CFTypeRef?
        var query = Self.baseQuery
        query[kSecReturnData] = true
        if SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
           let data = item as? Data,
           let stored = try? JSONDecoder().decode([String: String].self, from: data) {
            pins = stored
        } else {
            pins = [:]
        }
        // Versions without encryption kept the PIN here
        UserDefaults.standard.removeObject(forKey: "savedWifiPin")
    }

    private static var baseQuery: [CFString: Any] {
        [kSecClass: kSecClassGenericPassword, kSecAttrService: service, kSecAttrAccount: account]
    }

    private static func key(_ fingerprint: Data) -> String {
        fingerprint.map { String(format: "%02x", $0) }.joined()
    }

    func isTrusted(_ fingerprint: Data) -> Bool {
        pins[Self.key(fingerprint)] != nil
    }

    func pin(for fingerprint: Data) -> String? {
        pins[Self.key(fingerprint)].flatMap { $0.isEmpty ? nil : $0 }
    }

    /// Remembers a PC, keeping a known PIN when none is given.
    func trust(_ fingerprint: Data, pin: String? = nil) {
        let key = Self.key(fingerprint)
        let updated = pin ?? pins[key] ?? ""
        guard pins[key] != updated else { return }
        pins[key] = updated
        save()
    }

    /// Forgets a PIN that stopped working, but not the PC.
    func forgetPin(for fingerprint: Data) {
        guard isTrusted(fingerprint) else { return }
        trust(fingerprint, pin: "")
    }

    private func save() {
        guard let data = try? JSONEncoder().encode(pins) else { return }
        let values: [CFString: Any] = [
            kSecValueData: data,
            kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        if SecItemUpdate(Self.baseQuery as CFDictionary, values as CFDictionary) == errSecItemNotFound {
            SecItemAdd(Self.baseQuery.merging(values) { $1 } as CFDictionary, nil)
        }
    }
}
