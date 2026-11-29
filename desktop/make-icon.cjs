// Writes wise.ico (16/32/48/256 px) from the tray icon's pixel art, so the exe shortcut matches the tray.
// Usage: node make-icon.cjs <out.ico> [#rrggbb]
const fs = require('fs');
const { iconBitmap } = require('./tray.cjs');

function bmpEntry(size, hex) {
  const bgra = iconBitmap(hex, size); // top-down BGRA
  const header = Buffer.alloc(40);
  header.writeUInt32LE(40, 0); header.writeInt32LE(size, 4); header.writeInt32LE(size * 2, 8); // XOR + AND masks
  header.writeUInt16LE(1, 12); header.writeUInt16LE(32, 14);
  const pixels = Buffer.alloc(size * size * 4);
  for (let y = 0; y < size; y++) bgra.copy(pixels, (size - 1 - y) * size * 4, y * size * 4, (y + 1) * size * 4); // bottom-up
  const maskRow = Math.ceil(size / 32) * 4;
  return Buffer.concat([header, pixels, Buffer.alloc(maskRow * size)]); // alpha channel does the masking
}

function ico(hex) {
  const sizes = [16, 32, 48, 256];
  const images = sizes.map((s) => bmpEntry(s, hex));
  const dir = Buffer.alloc(6 + 16 * sizes.length);
  dir.writeUInt16LE(1, 2); dir.writeUInt16LE(sizes.length, 4);
  let offset = dir.length;
  sizes.forEach((s, i) => {
    const e = 6 + 16 * i;
    dir.writeUInt8(s === 256 ? 0 : s, e); dir.writeUInt8(s === 256 ? 0 : s, e + 1);
    dir.writeUInt16LE(1, e + 4); dir.writeUInt16LE(32, e + 6);
    dir.writeUInt32LE(images[i].length, e + 8); dir.writeUInt32LE(offset, e + 12);
    offset += images[i].length;
  });
  return Buffer.concat([dir, ...images]);
}

if (require.main === module) {
  fs.writeFileSync(process.argv[2] || 'wise.ico', ico(process.argv[3] || '#7c5cff'));
}
module.exports = { ico };
