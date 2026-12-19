// Векторный знак Reels. Генерируем все размеры значка приложения одной командой.
import AppKit

func color(_ hex: Int, alpha: CGFloat = 1) -> NSColor {
    NSColor(srgbRed: CGFloat(hex >> 16) / 255, green: CGFloat(hex >> 8 & 255) / 255,
            blue: CGFloat(hex & 255) / 255, alpha: alpha)
}

func rounded(_ rect: NSRect, _ radius: CGFloat, _ top: Int, _ bottom: Int) {
    let path = NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius)
    NSGradient(starting: color(top), ending: color(bottom))!.draw(in: path, angle: -70)
}

func icon(_ pixels: Int) -> Data {
    let image = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    let context = NSGraphicsContext(bitmapImageRep: image)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = context
    let scale = CGFloat(pixels) / 1024
    let cg = context.cgContext
    cg.scaleBy(x: scale, y: scale)
    cg.saveGState()
    cg.setShadow(offset: CGSize(width: 0, height: -12*scale), blur: 20*scale,
                 color: color(0x06231f, alpha: 0.28).cgColor)
    rounded(NSRect(x: 100, y: 100, width: 824, height: 824), 186, 0x22675c, 0x092e2a)
    cg.restoreGState()
    for (degrees, x, y, top, bottom) in [(-12, 432, 519, 0x61bca4, 0x329178),
                                         (11, 561, 515, 0xd4ffec, 0x75dfb7)] {
        cg.saveGState()
        cg.translateBy(x: CGFloat(x), y: CGFloat(y))
        cg.rotate(by: -CGFloat(degrees) * .pi / 180)
        cg.setShadow(offset: CGSize(width: 0, height: -14*scale), blur: 24*scale,
                     color: color(0x07231b, alpha: 0.36).cgColor)
        rounded(NSRect(x: -186, y: -248, width: 372, height: 496), 72, top, bottom)
        cg.restoreGState()
    }
    cg.translateBy(x: 561, y: 515)
    cg.rotate(by: -11 * .pi / 180)
    let play = NSBezierPath()
    play.move(to: NSPoint(x: -52, y: 87))
    play.line(to: NSPoint(x: 86, y: 0))
    play.line(to: NSPoint(x: -52, y: -87))
    play.close()
    play.lineJoinStyle = .round
    play.lineWidth = 34
    color(0x103f37).set()
    play.fill()
    play.stroke()
    NSGraphicsContext.restoreGraphicsState()
    return image.representation(using: .png, properties: [:])!
}

let directory = URL(fileURLWithPath: CommandLine.arguments[1])
for size in [16, 32, 128, 256, 512] {
    for zoom in [1, 2] {
        let name = "icon_\(size)x\(size)" + (zoom == 2 ? "@2x" : "") + ".png"
        try icon(size * zoom).write(to: directory.appendingPathComponent(name))
    }
}

// Фон окна Finder. Координаты значков заданы в dmg.settings.
for zoom in [1, 2] {
    let image = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 640 * zoom, pixelsHigh: 340 * zoom,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    let context = NSGraphicsContext(bitmapImageRep: image)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = context
    context.cgContext.scaleBy(x: CGFloat(zoom), y: CGFloat(zoom))
    rounded(NSRect(x: 0, y: 0, width: 640, height: 340), 0, 0xf6fcfa, 0xe2f5ee)
    let paragraph = NSMutableParagraphStyle()
    paragraph.alignment = .center
    func label(_ text: String, _ y: CGFloat, _ font: NSFont) {
        (text as NSString).draw(in: NSRect(x: 0, y: y, width: 640, height: 36),
            withAttributes: [.font: font, .paragraphStyle: paragraph, .foregroundColor: color(0x103f37)])
    }
    label("Установка Reels", 273, .systemFont(ofSize: 24, weight: .semibold))
    label("Перетащите Reels в папку «Программы»", 238, .systemFont(ofSize: 16))
    let arrow = NSBezierPath()
    arrow.lineCapStyle = .round
    arrow.lineJoinStyle = .round
    arrow.lineWidth = 6
    arrow.move(to: NSPoint(x: 271, y: 158))
    arrow.line(to: NSPoint(x: 369, y: 158))
    arrow.move(to: NSPoint(x: 350, y: 177))
    arrow.line(to: NSPoint(x: 369, y: 158))
    arrow.line(to: NSPoint(x: 350, y: 139))
    color(0x218466).set()
    arrow.stroke()
    NSGraphicsContext.restoreGraphicsState()
    let file = zoom == 1 ? "background.png" : "background@2x.png"
    try image.representation(using: .png, properties: [:])!.write(
        to: directory.deletingLastPathComponent().appendingPathComponent(file))
}
