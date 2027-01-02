// Rasterize just the caption area with AppKit. The drawing and sky stay in raster.js.
ObjC.import('AppKit');

function ink(r, g, b) {
    return $.NSColor.colorWithSRGBRedGreenBlueAlpha(r / 255, g / 255, b / 255, 1);
}

function run() {
    const request = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(
        'plates.json', $.NSUTF8StringEncoding, null)));
    const width = request.layout.width, height = request.layout.height;
    request.states.forEach((state, index) => {
        const bitmap = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
            null, width, height, 8, 4, true, false, $.NSCalibratedRGBColorSpace, 0, 0);
        $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
        ink(18, 23, 43).setFill;
        $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius($.NSMakeRect(0, 0, width, height), 32, 32).fill;
        function measure(size) {
            return state.rows.map(parts => {
                const runs = parts.map((part, i) => {
                    const focus = i === 1;
                    const font = $.NSFont.fontWithNameSize(focus ? 'Arial-BoldMT' : 'ArialMT',
                        focus ? Math.round(size * 1.16) : size);
                    const attrs = $.NSMutableDictionary.dictionary;
                    attrs.setObjectForKey(font, $.NSFontAttributeName);
                    const tint = focus && state.active ? ink(255, 202, 87) : ink(235, 239, 248);
                    attrs.setObjectForKey(tint, $.NSForegroundColorAttributeName);
                    const text = $(part), bounds = text.sizeWithAttributes(attrs);
                    return {text, attrs, width: bounds.width, height: bounds.height, ascent: font.ascender, focus};
                });
                return {runs, width: runs.reduce((sum, run) => sum + run.width, 0)};
            });
        }
        const tooWide = row => row.width > width - 80;
        let size = 64, rows = measure(size), wide = rows.findIndex(tooWide);
        while (wide !== -1) {
            if (size === 36) {
                throw Error('Kinetic caption cannot fit the phone-safe area: ' + state.rows[wide].join(''));
            }
            rows = measure(--size);
            wide = rows.findIndex(tooWide);
        }
        rows.forEach((row, i) => {
            let x = (width - row.width) / 2;
            const baseline = height / 2 + ((rows.length - 1) / 2 - i) * 90 - size * 0.36;
            row.runs.forEach(run => {
                const y = baseline + run.ascent - run.height;
                run.text.drawAtPointWithAttributes($.NSMakePoint(x, y + (run.focus ? state.lift : 0)), run.attrs);
                x += run.width;
            });
        });
        const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
        if (!png.writeToFileAtomically(index + '.png', true)) throw Error('Cannot save caption plate');
    });
}
