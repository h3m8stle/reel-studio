// Example pack artwork and typography. Input is data, not executable drawing code.
ObjC.import('AppKit');

function fill(hex, path) {
    const rgb = parseInt(hex, 16);
    $.NSColor.colorWithSRGBRedGreenBlueAlpha(
        (rgb >> 16) / 255, ((rgb >> 8) & 255) / 255, (rgb & 255) / 255, 1).setFill;
    path.fill;
}

function cup(x, y, size) {
    const rect = (left, bottom, width, height) =>
        $.NSMakeRect(x + left * size, y + bottom * size, width * size, height * size);
    fill('32596c', $.NSBezierPath.bezierPathWithOvalInRect(rect(-0.5, -0.5, 1, 1)));
    for (const [color, top, edge] of [['c8e7ed', 0.33, 0.28], ['65c9e2', 0.02, 0.24]]) {
        const shape = $.NSBezierPath.bezierPath;
        shape.moveToPoint($.NSMakePoint(x - edge * size, y + top * size));
        shape.lineToPoint($.NSMakePoint(x + edge * size, y + top * size));
        shape.lineToPoint($.NSMakePoint(x + 0.20 * size, y - 0.32 * size));
        shape.lineToPoint($.NSMakePoint(x - 0.20 * size, y - 0.32 * size));
        shape.closePath;
        fill(color, shape);
    }
    fill('83deed', $.NSBezierPath.bezierPathWithOvalInRect(rect(0.33, -0.13, 0.14, 0.18)));
}

function captions(layout, card) {
    const [x, top, width, height] = layout.card;
    const bottom = layout.canvas[1] - top - height;
    const box = $.NSMakeRect(x, bottom, width, height);
    fill('121b27', $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius(box, 14, 14));
    const font = $.NSFont.fontWithNameSize(layout.font, layout.font_size);
    if (font.isNil()) throw Error('Caption font is unavailable: ' + layout.font);
    const attributes = $.NSMutableDictionary.dictionary;
    attributes.setObjectForKey(font, $.NSFontAttributeName);
    attributes.setObjectForKey($.NSColor.whiteColor, $.NSForegroundColorAttributeName);
    card.lines.forEach((line, index) => {
        const text = $(line);
        const size = text.sizeWithAttributes(attributes);
        const center = bottom + height / 2 + ((card.lines.length - 1) / 2 - index) * layout.line_height;
        // Use the same fit in both styles, with room below the glyph bounds for a separated underline.
        if (size.width > width - 24 || center - size.height / 2 - 4 < bottom || center + size.height / 2 > bottom + height) {
            throw Error('A caption does not fit this pack’s card: ' + line);
        }
        const left = x + (width - size.width) / 2;
        const y = center - size.height / 2;
        text.drawAtPointWithAttributes($.NSMakePoint(left, y), attributes);
        const mark = card.emphasis;
        if (mark !== null && mark.line === index) {
            // Keep the original glyphs in place; the underline is visible without color.
            const points = Array.from(line);
            const advance = end => $(points.slice(0, end).join('')).sizeWithAttributes(attributes).width;
            const start = advance(mark.start);
            const underline = $.NSMakeRect(left + start, y - 4, advance(mark.end) - start, 2);
            fill('ffffff', $.NSBezierPath.bezierPathWithRect(underline));
        }
    });
}

function run() {
    const request = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(
        'cards.json', $.NSUTF8StringEncoding, null)));
    const layout = request.layout;
    const [width, height] = layout.canvas;
    const [artX, artY, artSize] = layout.art;
    for (const [file, card] of Object.entries(request.cards)) {
        const bitmap = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
            null, width, height, 8, 4, true, false, $.NSCalibratedRGBColorSpace, 0, 0);
        $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
        fill('244352', $.NSBezierPath.bezierPathWithRect($.NSMakeRect(0, 0, width, height)));
        cup(artX, height - artY, artSize);
        if (card !== null) captions(layout, card);
        const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
        if (!png.writeToFileAtomically(file, true)) throw Error('Cannot save ' + file);
    }
}
