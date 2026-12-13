// Trusted JXA program. Only data from the checked render item crosses this boundary.
ObjC.import('AppKit');

function color(hex, alpha = 1) {
    const rgb = parseInt(hex.slice(1), 16);
    return $.NSColor.colorWithSRGBRedGreenBlueAlpha(
        (rgb >> 16) / 255, ((rgb >> 8) & 255) / 255, (rgb & 255) / 255, alpha);
}

function layer(fill, shape, layout) {
    const tokens = shape.split(' ');
    let i = 1;
    // The style board has its origin at top left; AppKit's bitmap is y-up.
    function point() {
        return $.NSMakePoint(layout.art_x + Number(tokens[i++]), layout.height - layout.art_y - Number(tokens[i++]));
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

function fitCaption(text, layout) {
    const lines = text.split('\n');
    function labels(size) {
        const attrs = $.NSMutableDictionary.dictionary;
        attrs.setObjectForKey($.NSFont.fontWithNameSize('Arial-BoldMT', size), $.NSFontAttributeName);
        attrs.setObjectForKey($.NSColor.whiteColor, $.NSForegroundColorAttributeName);
        return lines.map(line => ({text: $(line), attrs, size: $(line).sizeWithAttributes(attrs)}));
    }
    let size = 68;
    let rows = labels(size);
    while (rows.some(row => row.size.width > layout.card_width - 64 || row.size.height > 90)) {
        if (--size < 20) throw Error('Caption does not fit');
        rows = labels(size);
    }
    return {size, rows};
}

function caption(text, layout) {
    const rows = fitCaption(text, layout).rows;
    color('#171340', 0.92).setFill;
    const bottom = layout.height - layout.card_y - layout.card_height;
    const card = $.NSMakeRect(layout.card_x, bottom, layout.card_width, layout.card_height);
    $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius(card, layout.radius, layout.radius).fill;
    rows.forEach((row, index) => {
        const center = bottom + layout.card_height / 2 + ((rows.length - 1) / 2 - index) * 90;
        const x = layout.card_x + (layout.card_width - row.size.width) / 2;
        const origin = $.NSMakePoint(x, center - row.size.height / 2);
        row.text.drawAtPointWithAttributes(origin, row.attrs);
    });
}

function raster(scene, showCaption) {
    const layout = scene.layout;
    const bitmap = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
        null, layout.width, layout.height, 8, 4, true, false, $.NSCalibratedRGBColorSpace, 0, 0);
    $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
    const gradient = $.NSGradient.alloc.initWithStartingColorEndingColor(color(scene.sky[0]), color(scene.sky[1]));
    gradient.drawInRectAngle($.NSMakeRect(0, 0, layout.width, layout.height), -90);
    color('#ffffff', 0.16).setFill;
    const halo = $.NSMakeRect(layout.art_x + 20, layout.height - layout.art_y - 980, 960, 960);
    $.NSBezierPath.bezierPathWithOvalInRect(halo).fill;
    scene.layers.forEach(pair => layer(pair[0], pair[1], layout));
    if (showCaption) caption(scene.caption, layout);
    const file = showCaption ? 'on.png' : 'off.png';
    const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
    if (!png.writeToFileAtomically(file, true)) throw Error('Cannot save ' + file);
}

function run(args) {
    if (args[0] === 'measure') {
        const request = JSON.parse(args[1]);
        const result = {};
        for (const name of Object.keys(request.beats)) {
            const fit = fitCaption(request.beats[name], request.layout);
            result[name] = [fit.size, fit.rows.map(row => row.size.width)];
        }
        return JSON.stringify(result);
    }
    const scene = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(
        'scene.json', $.NSUTF8StringEncoding, null)));
    // AppKit may cache the encoded representation of a bitmap after its first save.
    raster(scene, false);
    raster(scene, true);
}
