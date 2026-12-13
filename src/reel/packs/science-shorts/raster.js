// Trusted JXA program. Only data from the checked render item crosses this boundary.
ObjC.import('AppKit');

function color(hex, alpha = 1) {
    const rgb = parseInt(hex.slice(1), 16);
    return $.NSColor.colorWithSRGBRedGreenBlueAlpha(
        (rgb >> 16) / 255, ((rgb >> 8) & 255) / 255, (rgb & 255) / 255, alpha);
}

function layer(fill, shape) {
    const tokens = shape.split(' ');
    let i = 1;
    // The style board has its origin at top left; AppKit's bitmap is y-up.
    function point() {
        return $.NSMakePoint(40 + Number(tokens[i++]), 1920 - 290 - Number(tokens[i++]));
    }
    function cubicControl(p, q) {
        return $.NSMakePoint((p.x + 2 * q.x) / 3, (p.y + 2 * q.y) / 3);
    }
    const path = $.NSBezierPath.bezierPath;
    let current = point();
    path.moveToPoint(current);
    while (i < tokens.length - 1) {
        const command = tokens[i++];
        const first = point();
        if (command === 'L') {
            path.lineToPoint(first);
            current = first;
        } else if (command === 'Q') {
            const end = point();
            path.curveToPointControlPoint1ControlPoint2(end, cubicControl(current, first), cubicControl(end, first));
            current = end;
        } else if (command === 'C') {
            const second = point();
            current = point();
            path.curveToPointControlPoint1ControlPoint2(current, first, second);
        } else {
            throw Error('Unsupported path command');
        }
    }
    path.closePath;
    color(fill).setFill;
    path.fill;
}

function caption(text) {
    const lines = text.split('\n');
    function labels(size) {
        const attrs = $.NSMutableDictionary.dictionary;
        attrs.setObjectForKey($.NSFont.fontWithNameSize('Arial-BoldMT', size), $.NSFontAttributeName);
        attrs.setObjectForKey($.NSColor.whiteColor, $.NSForegroundColorAttributeName);
        return lines.map(line => ({text: $(line), attrs, size: $(line).sizeWithAttributes(attrs)}));
    }
    let size = 68;
    let rows = labels(size);
    while (rows.some(row => row.size.width > 896 || row.size.height > 90)) {
        if (--size < 20) throw Error('Caption does not fit');
        rows = labels(size);
    }
    color('#171340', 0.92).setFill;
    $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius($.NSMakeRect(60, 304, 960, 236), 48, 48).fill;
    rows.forEach((row, index) => {
        const center = 422 + ((rows.length - 1) / 2 - index) * 90;
        const origin = $.NSMakePoint(540 - row.size.width / 2, center - row.size.height / 2);
        row.text.drawAtPointWithAttributes(origin, row.attrs);
    });
}

function raster(scene, showCaption) {
    const bitmap = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
        null, 1080, 1920, 8, 4, true, false, $.NSCalibratedRGBColorSpace, 0, 0);
    $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
    const gradient = $.NSGradient.alloc.initWithStartingColorEndingColor(color(scene.sky[0]), color(scene.sky[1]));
    gradient.drawInRectAngle($.NSMakeRect(0, 0, 1080, 1920), -90);
    color('#ffffff', 0.16).setFill;
    $.NSBezierPath.bezierPathWithOvalInRect($.NSMakeRect(60, 650, 960, 960)).fill;
    scene.layers.forEach(pair => layer(pair[0], pair[1]));
    if (showCaption) caption(scene.caption);
    const file = showCaption ? 'on.png' : 'off.png';
    const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
    if (!png.writeToFileAtomically(file, true)) throw Error('Cannot save ' + file);
}

function run() {
    const scene = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(
        'scene.json', $.NSUTF8StringEncoding, null)));
    // AppKit may cache the encoded representation of a bitmap after its first save.
    raster(scene, false);
    raster(scene, true);
}
