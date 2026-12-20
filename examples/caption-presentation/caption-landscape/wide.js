// Landscape pack: compose SVG frames; sips rasterizes the finished artwork.
ObjC.import('AppKit');

function escape(text) {
    return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function draw(layout, card) {
    const [width, height] = layout.canvas;
    const [artX, artY, artSize] = layout.art;
    const [x, y, w, h] = layout.card;
    const picture = `<rect width="${width}" height="${height}" fill="#233147"/>
      <g transform="translate(${artX} ${artY}) scale(${artSize / 100})">
        <rect x="-50" y="-50" width="100" height="100" rx="22" fill="#3c5278"/>
        <path d="M-27 -34 H26 L20 33 H-21Z" fill="#dce9f4"/>
        <path d="M-24 -7 H23 L20 32 H-21Z" fill="#6ac8da"/>
        <path d="M36 -10 C37 -5 43 1 43 8 A7 7 0 0 1 29 8 C29 1 35 -5 36 -10Z" fill="#a3dbe6"/>
      </g>`;
    const labels = [];
    if (card !== null) {
        const font = $.NSFont.fontWithNameSize(layout.font, layout.font_size);
        if (font.isNil()) throw Error('Caption font is unavailable: ' + layout.font);
        const attributes = $.NSMutableDictionary.dictionary;
        attributes.setObjectForKey(font, $.NSFontAttributeName);
        const advance = value => $(value).sizeWithAttributes(attributes).width;
        const underlineOffset = Math.ceil(-font.descender) + 3;
        labels.push(`<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="18" fill="#121823"/>`);
        card.lines.forEach((line, index) => {
            const center = x + w / 2;
            const baseline = y + (h + layout.font_size) / 2 + (index - (card.lines.length - 1) / 2) * layout.line_height;
            const lineWidth = advance(line);
            if (lineWidth > w - 24 || baseline - font.ascender < y || baseline + underlineOffset + 2 > y + h) {
                throw Error('A caption does not fit this pack’s card: ' + line);
            }
            labels.push(`<text x="${center}" y="${baseline}">${escape(line)}</text>`);
            const mark = card.emphasis;
            if (mark !== null && mark.line === index) {
                const points = Array.from(line);
                const prefix = end => center - lineWidth / 2 + advance(points.slice(0, end).join(''));
                const underlineY = baseline + underlineOffset;
                labels.push(`<path d="M${prefix(mark.start)} ${underlineY} H${prefix(mark.end)}"
                    stroke="white" stroke-width="2"/>`);
            }
        });
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}">
      ${picture}<g fill="white" font-family="${escape(layout.font)}" font-size="${layout.font_size}"
      text-anchor="middle" xml:space="preserve">${labels.join('')}</g></svg>`;
}

function run() {
    const request = JSON.parse(ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(
        'cards.json', $.NSUTF8StringEncoding, null)));
    for (const [file, cue] of Object.entries(request.cards)) {
        const svg = file.replace(/\.png$/, '.svg');
        if (!$(draw(request.layout, cue)).writeToFileAtomicallyEncodingError(svg, true, $.NSUTF8StringEncoding, null)) {
            throw Error('Cannot save ' + svg);
        }
    }
}
