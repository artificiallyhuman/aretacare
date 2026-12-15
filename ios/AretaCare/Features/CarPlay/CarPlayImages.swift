import CarPlay
import SwiftUI
import UIKit

/// Images for the CarPlay screens (in the car and on HomeView), drawn in code (no asset
/// files): colored icon tiles for the landing screen, the voice screen's Mute and End
/// buttons, its state animations, and (iOS 27) its backgrounds. Colors come from the app
/// icon: navy, teal, sky blue and mint.
///
/// CarPlay tints template images (plain SF Symbols) itself and shows the others as drawn, so
/// everything colored here is marked `.alwaysOriginal`.
@available(iOS 26.4, *)
@MainActor
enum CarPlayImages {
    // MARK: - Landing screen

    /// A gradient from top-leading to bottom-trailing.
    struct Gradient {
        let top: UIColor
        let bottom: UIColor
    }

    /// Each tile its own color, so they read apart at a glance.
    static let talkColors = Gradient(top: UIColor(hex: 0x3FE0B4), bottom: UIColor(hex: 0x0E9CC4))
    static let catchUpColors = Gradient(top: UIColor(hex: 0xFFC65C), bottom: UIColor(hex: 0xF27A36))
    static let visitPrepColors = Gradient(top: UIColor(hex: 0x6CC6FF), bottom: UIColor(hex: 0x2D67DD))
    static let visitDebriefColors = Gradient(top: UIColor(hex: 0xB89CFF), bottom: UIColor(hex: 0x7446DB))
    /// A care session with no color of its own: the app icon's navy.
    private static let sessionColors = Gradient(top: UIColor(hex: 0x1C5D93), bottom: UIColor(hex: 0x0A355C))
    /// Who can see the care session: a quiet slate, so the care session's own color leads.
    private static let peopleColors = Gradient(top: UIColor(hex: 0x9AA8BE), bottom: UIColor(hex: 0x5A6A85))
    /// The care session and people tiles before there's a care session to show.
    private static let placeholderColors = Gradient(top: UIColor(hex: 0xC3C8D0), bottom: UIColor(hex: 0x8E949E))

    /// The landing grid has two rows that look different. The first holds the app's own
    /// items, round: the care session, who can see it, and Talk. The second holds the
    /// one-tap shortcuts, as rounded squares (the Shortcuts app's tile shape). Shape is
    /// what sets them apart because it reads the same on HomeView's light screen and a car's
    /// dark one; a tinted or outlined style depends on the background, and a light/dark image
    /// pair doesn't survive the trip to CarPlay.
    static func itemTile(_ symbol: String, colors: Gradient, scale: CGFloat) -> UIImage {
        tile(symbol, colors: colors, side: gridSide, scale: scale)
    }

    /// A one-tap shortcut's grid button: a rounded square, drawn smaller than the round
    /// tiles (a square at the same size looks heavier than a circle), centered in the space
    /// the grid gives it. HomeView draws a plate behind every button, and an off-center
    /// square would sit low in it.
    static func shortcutTile(_ symbol: String, colors: Gradient, scale: CGFloat) -> UIImage {
        let side = gridSide
        let square = (side * 0.86).rounded()
        let rect = CGRect(x: (side - square) / 2, y: (side - square) / 2, width: square, height: square)
        return tile(symbol, colors: colors, canvas: CGSize(width: side, height: side), shape: rect,
                    cornerRadius: square * 0.26, scale: scale)
    }

    /// The care session's grid button: a heart in its color.
    static func sessionTile(colorKey: String?, scale: CGFloat) -> UIImage {
        itemTile("heart.fill", colors: sessionGradient(colorKey: colorKey), scale: scale)
    }

    /// The grid button for who can see the care session.
    static func peopleTile(scale: CGFloat) -> UIImage {
        itemTile("person.2.fill", colors: peopleColors, scale: scale)
    }

    /// The care session or people tile while there's no care session to show (loading,
    /// signed out, none yet, or turned off): grey, with no name.
    static func placeholderTile(_ symbol: String, scale: CGFloat) -> UIImage {
        itemTile(symbol, colors: placeholderColors, scale: scale)
    }

    /// A care session's icon in the list of care sessions, in its own color (the swatch the phone's
    /// switcher shows), or navy when it has none.
    static func sessionIcon(colorKey: String?, scale: CGFloat) -> UIImage {
        let size = CPListItem.maximumImageSize
        let side = max(24, min(size.width, size.height))
        return tile("heart.fill", colors: sessionGradient(colorKey: colorKey), side: side, scale: scale)
    }

    private static func sessionGradient(colorKey: String?) -> Gradient {
        guard let swatch = SessionColors.color(forKey: colorKey)?.swatchDark else { return sessionColors }
        let color = UIColor(swatch)
        return Gradient(top: color.lighter(0.18), bottom: color)
    }

    /// The size the grid draws its buttons.
    private static var gridSide: CGFloat {
        let size = CPGridTemplate.maximumGridButtonImageSize
        return max(32, min(size.width, size.height))
    }

    /// A round tile filling a square canvas.
    private static func tile(_ symbol: String, colors: Gradient, side: CGFloat, scale: CGFloat) -> UIImage {
        let canvas = CGSize(width: side, height: side)
        return tile(symbol, colors: colors, canvas: canvas, shape: CGRect(origin: .zero, size: canvas),
                    cornerRadius: nil, scale: scale)
    }

    /// A tile in `colors` with a white symbol: round when `cornerRadius` is nil, otherwise a
    /// rounded rectangle, drawn in `shape` on a transparent `canvas`.
    private static func tile(_ symbol: String, colors: Gradient, canvas: CGSize, shape: CGRect,
                             cornerRadius: CGFloat?, scale: CGFloat) -> UIImage {
        let image = renderer(canvas, scale: scale).image { context in
            let cg = context.cgContext
            let path = cornerRadius.map { UIBezierPath(roundedRect: shape, cornerRadius: $0) }
                ?? UIBezierPath(ovalIn: shape)
            cg.saveGState()
            path.addClip()
            fillLinear(cg, colors: [colors.top, colors.bottom], from: shape.origin,
                       to: CGPoint(x: shape.maxX, y: shape.maxY))
            // A soft highlight on the upper half, for a little depth.
            fillRadial(cg, color: .white, alpha: 0.22,
                       center: CGPoint(x: shape.minX + shape.width * 0.35, y: shape.minY + shape.height * 0.2),
                       radius: shape.width * 0.7)
            cg.restoreGState()
            drawSymbol(symbol, color: .white, in: shape.insetBy(dx: shape.width * 0.24, dy: shape.height * 0.24))
        }
        return image.withRenderingMode(.alwaysOriginal)
    }

    // MARK: - Voice screen buttons

    /// Mute and End are plain SF Symbols (template images), which CarPlay draws on its own
    /// buttons: the glass capsules of its other controls, sized and tinted by CarPlay. A
    /// drawn image (a colored circle with the glyph) was stretched to fill the whole button,
    /// glyph included, and looked oversized and unlike CarPlay's own controls. Mute shows
    /// the microphone's state the way video calls do: on while live, slashed while muted
    /// (with the screen saying Muted). Both states use the same kind of image, so the
    /// button keeps its size on every tap.
    static func muteButton(muted: Bool) -> UIImage {
        buttonSymbol(muted ? "mic.slash.fill" : "mic.fill")
    }

    /// End is the hang-up symbol from phone calls.
    static func endButton() -> UIImage {
        buttonSymbol("phone.down.fill")
    }

    private static func buttonSymbol(_ name: String) -> UIImage {
        cached("button.\(name)") {
            let configuration = UIImage.SymbolConfiguration(pointSize: 28, weight: .semibold)
            return (UIImage(systemName: name, withConfiguration: configuration) ?? UIImage())
                .withRenderingMode(.alwaysTemplate)
        }
    }

    /// One instance per image: the same object in every voice state is handed to CarPlay once.
    private static func cached(_ key: String, _ make: () -> UIImage) -> UIImage {
        if let image = cache[key] { return image }
        let image = make()
        cache[key] = image
        return image
    }

    // MARK: - Voice screen states

    /// Each state's color, for its animation.
    private static func accent(_ state: CarPlayCallScreen.State) -> UIColor {
        switch state {
        case .connecting: return UIColor(hex: 0x8DD5EE)
        case .listening: return UIColor(hex: 0x2BD3A0)
        case .speaking: return UIColor(hex: 0x4FB3F6)
        case .working: return UIColor(hex: 0x9F84FF)
        case .muted: return .systemRed
        }
    }

    /// CarPlay lays the voice screen out as the title, the image, a fixed gap and the
    /// buttons, and the image is the only part that gives way: it is fitted (aspect fit, at
    /// most 150 × 150 pt) into whatever height is left (read from CarPlaySupport, iOS 27).
    /// On a wide, short screen that's about 10 pt: in a Toyota 4Runner the old square image
    /// shrank to a dot under the word (Rob, Nov 27, 2026). So the image is a wide strip with
    /// nothing around its marks: whatever height a car leaves, it is about four times as
    /// wide, and a tall screen shows it 150 pt wide.
    private static let stateCanvas = CGSize(width: 150, height: 36)

    /// Rendered once per state and scale, and kept: a call screen is built for every call,
    /// and everything on it is copied to CarPlay each time it's shown.
    private static var cache: [String: UIImage] = [:]

    static func voiceState(_ state: CarPlayCallScreen.State, scale: CGFloat) -> UIImage {
        // 2x is plenty for bars and dots, and a third fewer pixels to hand over than 3x.
        let scale = min(clamped(scale), 2)
        return cached("state.\(state.rawValue)@\(scale)") { renderState(state, scale: scale) }
    }

    private static func renderState(_ state: CarPlayCallScreen.State, scale: CGFloat) -> UIImage {
        let color = accent(state)
        switch state {
        // Bar heights are fractions of the canvas height; the tallest bar fills it.
        case .connecting:
            // A slow sweep across low bars.
            let frames = (0..<5).map { step in
                bars((0..<5).map { index in index == step ? 0.85 : 0.45 }, color: color, scale: scale)
            }
            return animated(frames, duration: 1.2)
        case .listening:
            // Gentle breathing: ready for the person to speak.
            let frames = [0.6, 0.7, 0.8, 0.7].map { height in
                bars([height * 0.8, height, height * 1.15, height, height * 0.8], color: color, scale: scale)
            }
            return animated(frames, duration: 1.6)
        case .speaking:
            // Livelier bars while AretaCare speaks.
            let patterns: [[Double]] = [
                [0.5, 0.9, 0.65, 1.0, 0.55],
                [0.75, 0.5, 1.0, 0.65, 0.8],
                [0.6, 1.0, 0.75, 0.5, 0.9],
                [0.85, 0.6, 0.9, 1.0, 0.55],
            ]
            return animated(patterns.map { bars($0, color: color, scale: scale) }, duration: 0.8)
        case .working:
            // Three dots taking turns: looking something up.
            let frames = (0..<3).map { lit in dots(lit: lit, color: color, scale: scale) }
            return animated(frames, duration: 1.2)
        case .muted:
            // The listening bars, flat, still and red: the same shape in the same place, so
            // muting reads as the bars stopping rather than the screen changing.
            return bars([0, 0, 0, 0, 0], color: color, scale: scale).withRenderingMode(.alwaysOriginal)
        }
    }

    /// The full-screen background behind the voice screen (iOS 27): the app icon's navy with
    /// a soft teal and sky glow, one image for every state. Per-state backgrounds made each
    /// change a full-screen crossfade (the clunky red flash on Mute, and heavy to stream over
    /// wireless CarPlay). The car's appearance picks the dark or light version up front: a
    /// light/dark `UIImageAsset` didn't survive the trip to CarPlay, which showed the light
    /// one under white text.
    static func voiceBackground(dark: Bool) -> UIImage {
        cached("background.\(dark)") { background(dark: dark) }
    }

    /// A smooth gradient scales up without visible loss, so a small 1x canvas covers any car
    /// screen and stays light to hand over.
    private static func background(dark: Bool) -> UIImage {
        let canvas = CGSize(width: 480, height: 270)
        return renderer(canvas, scale: 1, opaque: true).image { context in
            let cg = context.cgContext
            let base = dark
                ? [UIColor(hex: 0x0B2D50), UIColor(hex: 0x04172A)]
                : [UIColor(hex: 0xF5F9FD), UIColor(hex: 0xE2ECF6)]
            fillLinear(cg, colors: base, from: .zero, to: CGPoint(x: 0, y: canvas.height))
            fillRadial(cg, color: UIColor(hex: 0x4FB3F6), alpha: dark ? 0.38 : 0.22,
                       center: CGPoint(x: canvas.width * 0.42, y: canvas.height * 0.42), radius: canvas.width * 0.42)
            fillRadial(cg, color: UIColor(hex: 0x2BD3A0), alpha: dark ? 0.3 : 0.18,
                       center: CGPoint(x: canvas.width * 0.62, y: canvas.height * 0.58), radius: canvas.width * 0.32)
        }.withRenderingMode(.alwaysOriginal)
    }

    /// Draws the voice screen's images ahead of the first tap, so starting a call doesn't
    /// wait on them. Spread over a few main-actor turns so the landing screen stays responsive.
    static func prepareVoiceScreen(scale: CGFloat, dark: Bool) async {
        _ = voiceBackground(dark: dark)
        for state in CarPlayCallScreen.State.allCases {
            await Task.yield()
            _ = voiceState(state, scale: scale)
        }
        await Task.yield()
        _ = muteButton(muted: false)
        _ = muteButton(muted: true)
        _ = endButton()
    }

    // MARK: - Drawing

    private static func clamped(_ scale: CGFloat) -> CGFloat { min(max(scale, 2), 3) }

    private static func animated(_ frames: [UIImage], duration: TimeInterval) -> UIImage {
        let image = UIImage.animatedImage(with: frames, duration: duration) ?? frames.first ?? UIImage()
        return image.withRenderingMode(.alwaysOriginal)
    }

    private static func renderer(_ size: CGSize, scale: CGFloat, opaque: Bool = false) -> UIGraphicsImageRenderer {
        let format = UIGraphicsImageRendererFormat()
        format.scale = scale
        format.opaque = opaque
        return UIGraphicsImageRenderer(size: size, format: format)
    }

    private static func drawSymbol(_ name: String, color: UIColor, in rect: CGRect) {
        let configuration = UIImage.SymbolConfiguration(pointSize: rect.height, weight: .semibold)
        guard let symbol = UIImage(systemName: name, withConfiguration: configuration)?
            .withTintColor(color, renderingMode: .alwaysOriginal) else { return }
        // Fit the symbol's own aspect ratio inside the box, centered.
        let ratio = min(rect.width / symbol.size.width, rect.height / symbol.size.height)
        let size = CGSize(width: symbol.size.width * ratio, height: symbol.size.height * ratio)
        symbol.draw(in: CGRect(x: rect.midX - size.width / 2, y: rect.midY - size.height / 2,
                               width: size.width, height: size.height))
    }

    private static func fillLinear(_ cg: CGContext, colors: [UIColor], from start: CGPoint, to end: CGPoint) {
        guard let gradient = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(),
                                        colors: colors.map(\.cgColor) as CFArray, locations: nil) else { return }
        cg.drawLinearGradient(gradient, start: start, end: end,
                              options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
    }

    private static func fillRadial(_ cg: CGContext, color: UIColor, alpha: CGFloat, center: CGPoint, radius: CGFloat) {
        let colors = [color.withAlphaComponent(alpha).cgColor, color.withAlphaComponent(0).cgColor]
        guard let gradient = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(),
                                        colors: colors as CFArray, locations: [0, 1]) else { return }
        cg.drawRadialGradient(gradient, startCenter: center, startRadius: 0,
                              endCenter: center, endRadius: radius, options: [])
    }

    /// Rounded bars spread across the whole canvas, each `height` a fraction of its height
    /// (never shorter than a bar is wide, so the lowest is a round dot).
    private static func bars(_ heights: [Double], color: UIColor, scale: CGFloat) -> UIImage {
        renderer(stateCanvas, scale: scale).image { _ in
            let barWidth: CGFloat = 14
            let count = CGFloat(heights.count)
            let gap = (stateCanvas.width - count * barWidth) / max(count - 1, 1)
            var x: CGFloat = 0
            color.setFill()
            for height in heights {
                let barHeight = min(stateCanvas.height, max(barWidth, stateCanvas.height * CGFloat(height)))
                let rect = CGRect(x: x, y: (stateCanvas.height - barHeight) / 2, width: barWidth, height: barHeight)
                UIBezierPath(roundedRect: rect, cornerRadius: barWidth / 2).fill()
                x += barWidth + gap
            }
        }
    }

    /// Three dots spread across the canvas, the `lit` one full strength.
    private static func dots(lit: Int, color: UIColor, scale: CGFloat) -> UIImage {
        renderer(stateCanvas, scale: scale).image { _ in
            let diameter: CGFloat = 26
            let gap = (stateCanvas.width - 3 * diameter) / 2
            var x: CGFloat = 0
            for index in 0..<3 {
                color.withAlphaComponent(index == lit ? 1 : 0.35).setFill()
                UIBezierPath(ovalIn: CGRect(x: x, y: (stateCanvas.height - diameter) / 2,
                                            width: diameter, height: diameter)).fill()
                x += diameter + gap
            }
        }
    }
}

private extension UIColor {
    convenience init(hex: UInt32) {
        self.init(red: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255,
                  blue: CGFloat(hex & 0xFF) / 255, alpha: 1)
    }

    /// Mixed toward white by `amount` (0…1).
    func lighter(_ amount: CGFloat) -> UIColor {
        var r: CGFloat = 0, g: CGFloat = 0, b: CGFloat = 0, a: CGFloat = 0
        getRed(&r, green: &g, blue: &b, alpha: &a)
        return UIColor(red: r + (1 - r) * amount, green: g + (1 - g) * amount, blue: b + (1 - b) * amount, alpha: a)
    }
}
