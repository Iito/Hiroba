import AppKit

/// The menu bar item as one template image: Hiroba's logo (or a warning symbol when the hub can't be read) with the
/// number of cards waiting as a badge on its top right corner. macOS tints a template image for a light or dark menu
/// bar, so the badge is the menu bar's colour too: a filled pill, the number cut out of it, and a thin gap cut around
/// it so it stands off the logo.
enum BarLabel {
    static func image(warning symbol: String?, count: Int?) -> NSImage {
        let height: CGFloat = 18
        let icon = symbol.flatMap {
            NSImage(systemSymbolName: $0, accessibilityDescription: nil)?
                .withSymbolConfiguration(.init(pointSize: 14, weight: .regular))
        } ?? Logo.image
        guard let count else { return template(icon.size.width, height) { icon.draw(at: .zero, in: icon, height) } }

        let text = NSAttributedString(string: count > 99 ? "99+" : "\(count)", attributes: [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 7, weight: .bold), .foregroundColor: NSColor.black,
        ])
        let textSize = text.size()
        let badgeHeight: CGFloat = 8
        let badgeWidth = max(badgeHeight, ceil(textSize.width) + 3)
        // The badge overlaps the logo's top right corner by a quarter of its width and sticks out by the rest.
        let badge = NSRect(x: icon.size.width - badgeWidth * 0.25, y: height - badgeHeight,
                           width: badgeWidth, height: badgeHeight)
        return template(badge.maxX, height) {
            icon.draw(at: .zero, in: icon, height)
            let ctx = NSGraphicsContext.current?.cgContext
            ctx?.setBlendMode(.clear)
            let r = badgeHeight / 2
            NSBezierPath(roundedRect: badge.insetBy(dx: -1, dy: -1), xRadius: r + 1, yRadius: r + 1).fill()
            ctx?.setBlendMode(.normal)
            NSColor.black.setFill()
            NSBezierPath(roundedRect: badge, xRadius: r, yRadius: r).fill()
            ctx?.setBlendMode(.clear)
            text.draw(at: NSPoint(x: badge.midX - textSize.width / 2, y: badge.midY - textSize.height / 2))
            ctx?.setBlendMode(.normal)
        }
    }

    private static func template(_ width: CGFloat, _ height: CGFloat, _ draw: @escaping () -> Void) -> NSImage {
        let img = NSImage(size: NSSize(width: width, height: height), flipped: false) { _ in
            draw()
            return true
        }
        img.isTemplate = true
        return img
    }
}

private extension NSImage {
    /// Draws an icon at the left of an image of the given height, centred vertically.
    func draw(at origin: NSPoint, in icon: NSImage, _ height: CGFloat) {
        icon.draw(in: NSRect(x: origin.x, y: (height - icon.size.height) / 2, width: icon.size.width, height: icon.size.height))
    }
}
