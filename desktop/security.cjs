const ORIGIN = 'http://127.0.0.1:8765';
function local(url) {
  try { return new URL(url).origin === ORIGIN; } catch { return false; }
}
function external(url) {
  try { return ['http:', 'https:'].includes(new URL(url).protocol); } catch { return false; }
}
function snap(bounds, area) {
  const x = Math.max(area.x, Math.min(bounds.x, area.x + area.width - bounds.width));
  const y = Math.max(area.y, Math.min(bounds.y, area.y + area.height - bounds.height));
  return { x: x - area.x < 24 ? area.x : area.x + area.width - bounds.width - x < 24 ? area.x + area.width - bounds.width : x,
    y: y - area.y < 24 ? area.y : area.y + area.height - bounds.height - y < 24 ? area.y + area.height - bounds.height : y };
}
module.exports = { ORIGIN, local, external, snap };
