import AppKit

/// Hiroba's logo, the folded paper of static/logo.svg, as a menu bar template image: the paper filled, its folds cut
/// out, so macOS tints it for a light or dark menu bar. Drawn from the SVG's own points (64 by 64, y down); the
/// colours of the full logo stay on the app icon.
enum Logo {
    static let image: NSImage = {
        let size: CGFloat = 18
        let s = size / 64
        let left: CGFloat = 16  // the paper spans x 17 to 47 of the SVG's 64: no empty sides in the menu bar
        let img = NSImage(size: NSSize(width: 32 * s, height: size), flipped: true) { _ in
            func pt(_ p: (CGFloat, CGFloat)) -> NSPoint { NSPoint(x: (p.0 - left) * s, y: p.1 * s) }
            let paper: [[(CGFloat, CGFloat)]] = [
                [(46.3, 19.4), (41.5, 29.5), (30.2, 28.1), (28.8, 17.4), (38.6, 11.7)],
                [(38.6, 11.7), (28.8, 17.4), (27.7, 11.9), (36.7, 3.2)],
                [(41.5, 29.5), (26.3, 60.8), (17.8, 54.9), (30.2, 28.1)],
            ]
            NSColor.black.set()
            for poly in paper {
                let p = NSBezierPath()
                p.move(to: pt(poly[0]))
                poly.dropFirst().forEach { p.line(to: pt($0)) }
                p.close()
                p.lineWidth = 2.2 * s
                p.lineJoinStyle = .round
                p.fill()
                p.stroke()
            }
            // The folds and the band at the foot, cut through the fill.
            NSGraphicsContext.current?.cgContext.setBlendMode(.clear)
            let folds: [((CGFloat, CGFloat), (CGFloat, CGFloat))] = [
                ((38.6, 11.7), (41.0, 26.6)), ((30.6, 28.4), (40.4, 29.4)),
                ((29.2, 17.2), (38.0, 12.1)), ((20.0, 53.4), (28.6, 54.6)),
            ]
            let cut = NSBezierPath()
            cut.lineWidth = 1.6 * s
            cut.lineCapStyle = .round
            for (a, b) in folds {
                cut.move(to: pt(a))
                cut.line(to: pt(b))
            }
            cut.stroke()
            return true
        }
        img.isTemplate = true
        img.accessibilityDescription = "Hiroba"
        return img
    }()
}
