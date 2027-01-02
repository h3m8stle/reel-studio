// Rasterize just the caption area with AppKit. The drawing and sky stay in raster.js.
ObjC.import('AppKit');

function ink(r, g, b) {
    return $.NSColor.colorWithSRGBRedGreenBlueAlpha(r / 255, g / 255, b / 255, 1);
}

function fit(layout, maxWidth) {
    for (let size = 64; size >= 36; size--) {
        const fonts = [$.NSFont.fontWithNameSize('ArialMT', size),
            $.NSFont.fontWithNameSize('Arial-BoldMT', Math.round(size * 1.16))];
        const attrs = fonts.map(font => {
            const value = $.NSMutableDictionary.dictionary;
            value.setObjectForKey(font, $.NSFontAttributeName);
            return value;
        });
        let best, imbalance = Infinity;
        for (const choice of layout.choices) {
            const rows = choice.map(parts => {
                const runs = parts.flatMap((part, i) => {
                    if (!part) return [];
                    const focus = i === 1;
                    const text = $(part);
                    const bounds = text.sizeWithAttributes(attrs[Number(focus)]);
                    return [{text, width: bounds.width, height: bounds.height, focus}];
                });
                return {runs, width: runs.reduce((sum, run) => sum + run.width, 0)};
            });
            if (rows.some(row => row.width > maxWidth)) continue;
            if (rows.length === 1) return {size, fonts, rows};
            const difference = Math.abs(rows[0].width - rows[1].width);
            if (difference < imbalance) {
                best = rows;
                imbalance = difference;
            }
        }
        if (best) return {size, fonts, rows: best};
    }
    throw Error('Kinetic caption cannot fit the phone-safe area: ' + layout.text);
}

function run() {
    const request = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(
        'plates.json', $.NSUTF8StringEncoding, null)));
    const width = request.layout.width, height = request.layout.height;
    const fitted = request.layouts.map(layout => fit(layout, width - 80));
    request.states.forEach((state, index) => {
        const bitmap = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
            null, width, height, 8, 4, true, false, $.NSCalibratedRGBColorSpace, 0, 0);
        $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
        ink(18, 23, 43).setFill;
        $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius($.NSMakeRect(0, 0, width, height), 32, 32).fill;
        const {size, fonts, rows} = fitted[state.layout];
        const attrs = fonts.map((font, focus) => {
            const value = $.NSMutableDictionary.dictionary;
            value.setObjectForKey(font, $.NSFontAttributeName);
            const tint = focus && state.active ? ink(255, 202, 87) : ink(235, 239, 248);
            value.setObjectForKey(tint, $.NSForegroundColorAttributeName);
            return value;
        });
        rows.forEach((row, i) => {
            let x = (width - row.width) / 2;
            const baseline = height / 2 + ((rows.length - 1) / 2 - i) * 90 - size * 0.36;
            row.runs.forEach(run => {
                const font = Number(run.focus);
                const y = baseline + fonts[font].ascender - run.height;
                run.text.drawAtPointWithAttributes($.NSMakePoint(x, y + (run.focus ? state.lift : 0)), attrs[font]);
                x += run.width;
            });
        });
        const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
        if (!png.writeToFileAtomically(index + '.png', true)) throw Error('Cannot save caption plate');
    });
}
