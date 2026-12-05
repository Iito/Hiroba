import AppKit

/// The menu bar item as one template image: Hiroba's logo (or a warning symbol when the hub can't be read), then the
/// number of cards waiting, in the menu bar's own font. macOS tints a template image for a light or dark menu bar.
enum BarLabel {
    static func image(warning symbol: String?, count: Int?) -> NSImage {
        let height: CGFloat = 18
        let icon = symbol.flatMap {
            NSImage(systemSymbolName: $0, accessibilityDescription: nil)?
                .withSymbolConfiguration(.init(pointSize: 14, weight: .regular))
        } ?? Logo.image
        let text = count.map {
            NSAttributedString(string: "\($0)", attributes: [.font: NSFont.menuBarFont(ofSize: 0),
                                                              .foregroundColor: NSColor.black])
        }
        let gap: CGFloat = 4
        let textSize = text?.size() ?? .zero
        let width = icon.size.width + (text == nil ? 0 : gap + ceil(textSize.width))
        let img = NSImage(size: NSSize(width: width, height: height), flipped: false) { _ in
            icon.draw(in: NSRect(x: 0, y: (height - icon.size.height) / 2, width: icon.size.width, height: icon.size.height))
            text?.draw(at: NSPoint(x: icon.size.width + gap, y: (height - textSize.height) / 2))
            return true
        }
        img.isTemplate = true
        return img
    }
}
