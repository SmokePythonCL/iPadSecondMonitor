import Foundation
import GameController

enum HIDKey {
    static let backspace: UInt16 = 0x2A
    static let escape: UInt16 = 0x29
    static let tab: UInt16 = 0x2B
    static let rightArrow: UInt16 = 0x4F
    static let leftArrow: UInt16 = 0x50
    static let downArrow: UInt16 = 0x51
    static let upArrow: UInt16 = 0x52
    static let leftControl: UInt16 = 0xE0
    static let leftAlt: UInt16 = 0xE2
    static let leftCommand: UInt16 = 0xE3
    static let rightControl: UInt16 = 0xE4
    static let rightCommand: UInt16 = 0xE7
    static let modifiers: ClosedRange<UInt16> = 0xE0...0xE7
}

/// Reports raw key presses from any keyboard attached to the iPad, as USB HID usages.
///
/// GameController sees every key go down and up, including those pressed along with Command.
@MainActor
final class HardwareKeyboard {
    var onKey: ((UInt16, Bool) -> Void)?

    private var held: Set<UInt16> = []
    private var isCapturing = false
    private var observers: [NSObjectProtocol] = []

    func start() {
        guard !isCapturing else { return }
        isCapturing = true
        let center = NotificationCenter.default
        observers = [
            center.addObserver(forName: .GCKeyboardDidConnect, object: nil, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.attach() }
            },
            center.addObserver(forName: .GCKeyboardDidDisconnect, object: nil, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.releaseAll() }
            },
        ]
        attach()
    }

    func stop() {
        guard isCapturing else { return }
        isCapturing = false
        observers.forEach(NotificationCenter.default.removeObserver)
        observers = []
        GCKeyboard.coalesced?.keyboardInput?.keyChangedHandler = nil
        releaseAll()
    }

    func releaseAll() {
        for usage in held { onKey?(usage, false) }
        held.removeAll()
    }

    private func attach() {
        guard isCapturing, let keyboard = GCKeyboard.coalesced else { return }
        keyboard.handlerQueue = .main
        keyboard.keyboardInput?.keyChangedHandler = { [weak self] _, _, keyCode, pressed in
            let usage = UInt16(truncatingIfNeeded: keyCode.rawValue)
            MainActor.assumeIsolated { self?.handle(usage, pressed: pressed) }
        }
    }

    private func handle(_ rawUsage: UInt16, pressed: Bool) {
        let usage = Self.remap(rawUsage)
        if pressed {
            guard held.insert(usage).inserted else { return }
            onKey?(usage, true)
            return
        }
        if rawUsage != usage {
            // iPadOS can swallow the release of a key that formed a Command shortcut
            for key in held where !HIDKey.modifiers.contains(key) {
                held.remove(key)
                onKey?(key, false)
            }
        }
        if held.remove(usage) != nil { onKey?(usage, false) }
    }

    /// Command acts as Control, so Cmd+C and similar shortcuts do on the PC what they do on the iPad.
    private static func remap(_ usage: UInt16) -> UInt16 {
        switch usage {
        case HIDKey.leftCommand: return HIDKey.leftControl
        case HIDKey.rightCommand: return HIDKey.rightControl
        default: return usage
        }
    }
}
