import UIKit

/// Invisible responder that summons the iPad's touch keyboard and forwards what is typed.
@MainActor
final class OnScreenKeyboard: UIView, UIKeyInput {
    var onText: ((String) -> Void)?
    var onKey: ((UInt16, Bool) -> Void)?
    var onDismiss: (() -> Void)?

    // The PC should receive exactly what was typed
    var autocorrectionType: UITextAutocorrectionType = .no
    var autocapitalizationType: UITextAutocapitalizationType = .none
    var spellCheckingType: UITextSpellCheckingType = .no
    var smartQuotesType: UITextSmartQuotesType = .no
    var smartDashesType: UITextSmartDashesType = .no
    var smartInsertDeleteType: UITextSmartInsertDeleteType = .no
    var inlinePredictionType: UITextInlinePredictionType = .no

    private var modifierButtons: [UInt16: UIButton] = [:]
    private var activeModifiers: Set<UInt16> = []

    override var canBecomeFirstResponder: Bool { true }
    var hasText: Bool { true }

    func insertText(_ text: String) {
        withModifiers { onText?(text) }
    }

    func deleteBackward() {
        tap(HIDKey.backspace)
    }

    // Physical keys already travel through HardwareKeyboard; handling them here would type twice
    override func pressesBegan(_ presses: Set<UIPress>, with event: UIPressesEvent?) {}
    override func pressesEnded(_ presses: Set<UIPress>, with event: UIPressesEvent?) {}
    override func pressesCancelled(_ presses: Set<UIPress>, with event: UIPressesEvent?) {}

    override func resignFirstResponder() -> Bool {
        let resigned = super.resignFirstResponder()
        if resigned {
            clearModifiers()
            onDismiss?()
        }
        return resigned
    }

    private func tap(_ usage: UInt16) {
        withModifiers {
            onKey?(usage, true)
            onKey?(usage, false)
        }
    }

    /// Ctrl and Alt stay armed until the next key, as there is no way to hold them.
    private func withModifiers(_ action: () -> Void) {
        let modifiers = activeModifiers.sorted()
        modifiers.forEach { onKey?($0, true) }
        action()
        modifiers.reversed().forEach { onKey?($0, false) }
        clearModifiers()
    }

    private func clearModifiers() {
        activeModifiers.removeAll()
        modifierButtons.values.forEach { $0.isSelected = false }
    }

    // MARK: - Extra keys

    private lazy var extraKeys: UIView = {
        let bar = UIInputView(frame: CGRect(x: 0, y: 0, width: 0, height: 48), inputViewStyle: .keyboard)
        let stack = UIStackView(arrangedSubviews: [
            keyButton("Esc", HIDKey.escape),
            keyButton("Tab", HIDKey.tab),
            modifierButton("Ctrl", HIDKey.leftControl),
            modifierButton("Alt", HIDKey.leftAlt),
            keyButton(symbol: "arrow.left", label: "Flecha izquierda", HIDKey.leftArrow),
            keyButton(symbol: "arrow.down", label: "Flecha abajo", HIDKey.downArrow),
            keyButton(symbol: "arrow.up", label: "Flecha arriba", HIDKey.upArrow),
            keyButton(symbol: "arrow.right", label: "Flecha derecha", HIDKey.rightArrow),
        ])
        stack.spacing = 8
        stack.distribution = .fillEqually
        stack.translatesAutoresizingMaskIntoConstraints = false
        bar.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: bar.safeAreaLayoutGuide.leadingAnchor, constant: 12),
            stack.trailingAnchor.constraint(equalTo: bar.safeAreaLayoutGuide.trailingAnchor, constant: -12),
            stack.topAnchor.constraint(equalTo: bar.topAnchor, constant: 2),
            stack.bottomAnchor.constraint(equalTo: bar.bottomAnchor, constant: -2),
        ])
        return bar
    }()

    override var inputAccessoryView: UIView? { extraKeys }

    private func keyButton(_ title: String? = nil, symbol: String? = nil, label: String? = nil, _ usage: UInt16) -> UIButton {
        var configuration = UIButton.Configuration.gray()
        configuration.title = title
        configuration.image = symbol.flatMap { UIImage(systemName: $0) }
        let button = UIButton(configuration: configuration, primaryAction: UIAction { [weak self] _ in self?.tap(usage) })
        button.accessibilityLabel = label ?? title
        return button
    }

    private func modifierButton(_ title: String, _ usage: UInt16) -> UIButton {
        var configuration = UIButton.Configuration.gray()
        configuration.title = title
        let button = UIButton(configuration: configuration)
        button.changesSelectionAsPrimaryAction = true
        button.configurationUpdateHandler = { button in
            button.configuration?.baseBackgroundColor = button.isSelected ? .systemBlue : nil
            button.configuration?.baseForegroundColor = button.isSelected ? .white : nil
        }
        button.addAction(UIAction { [weak self, weak button] _ in
            guard let self, let button else { return }
            if button.isSelected {
                self.activeModifiers.insert(usage)
            } else {
                self.activeModifiers.remove(usage)
            }
        }, for: .primaryActionTriggered)
        modifierButtons[usage] = button
        return button
    }
}
