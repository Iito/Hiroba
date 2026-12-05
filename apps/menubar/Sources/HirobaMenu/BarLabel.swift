import AppKit

/// The menu bar item as one image: Hiroba's logo (or a warning symbol when the hub can't be read) with the number of
/// cards waiting as a badge on its top right corner, red like the logo's tie, the number in white, a thin gap cut around
/// it so it stands off the logo. With no badge it is a template image, which macOS tints for a light or dark menu bar.
/// A red badge can't be a template, so then the logo is drawn in the menu bar's text colour for `dark`.
enum BarLabel {
    static let tie = NSColor(srgbRed: 0xc8 / 255.0, green: 0x40 / 255.0, blue: 0x2a / 255.0, alpha: 1)

    static func image(warning symbol: String?, count: Int?, dark: Bool) -> NSImage {
        let height: CGFloat = 18
        let icon = symbol.flatMap {
            NSImage(systemSymbolName: $0, accessibilityDescription: nil)?
                .withSymbolConfiguration(.init(pointSize: 14, weight: .regular))
        } ?? Logo.image
        guard let count else {
            let img = draw(icon.size.width, height) { icon.draw(at: .zero, in: icon, height) }
            img.isTemplate = true
            return img
        }

        let text = NSAttributedString(string: count > 99 ? "99+" : "\(count)", attributes: [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 7, weight: .bold), .foregroundColor: NSColor.black,
        ])
        let textSize = text.size()
        let badgeHeight: CGFloat = 8
        let badgeWidth = max(badgeHeight, ceil(textSize.width) + 3)
        // The badge overlaps the logo's top right corner by a quarter of its width and sticks out by the rest.
        let badge = NSRect(x: icon.size.width - badgeWidth * 0.25, y: height - badgeHeight,
                           width: badgeWidth, height: badgeHeight)
        // The logo in the menu bar's text colour: the template icon drawn, then recoloured where it is opaque.
        let ink = dark ? NSColor(white: 1, alpha: 0.9) : NSColor(white: 0, alpha: 0.85)
        let logo = draw(icon.size.width, height) {
            icon.draw(at: .zero, in: icon, height)
            ink.setFill()
            NSRect(x: 0, y: 0, width: icon.size.width, height: height).fill(using: .sourceIn)
        }
        let white = NSMutableAttributedString(attributedString: text)
        white.addAttribute(.foregroundColor, value: NSColor.white, range: NSRange(location: 0, length: white.length))
        return draw(badge.maxX, height) {
            logo.draw(at: .zero, from: .zero, operation: .sourceOver, fraction: 1)
            let r = badgeHeight / 2
            let ctx = NSGraphicsContext.current?.cgContext
            ctx?.setBlendMode(.clear)
            NSBezierPath(roundedRect: badge.insetBy(dx: -1, dy: -1), xRadius: r + 1, yRadius: r + 1).fill()
            ctx?.setBlendMode(.normal)
            tie.setFill()
            NSBezierPath(roundedRect: badge, xRadius: r, yRadius: r).fill()
            white.draw(at: NSPoint(x: badge.midX - textSize.width / 2, y: badge.midY - textSize.height / 2))
        }
    }

    private static func draw(_ width: CGFloat, _ height: CGFloat, _ draw: @escaping () -> Void) -> NSImage {
        NSImage(size: NSSize(width: width, height: height), flipped: false) { _ in
            draw()
            return true
        }
    }
}

private extension NSImage {
    /// Draws an icon at the left of an image of the given height, centred vertically.
    func draw(at origin: NSPoint, in icon: NSImage, _ height: CGFloat) {
        icon.draw(in: NSRect(x: origin.x, y: (height - icon.size.height) / 2, width: icon.size.width, height: icon.size.height))
    }
}
