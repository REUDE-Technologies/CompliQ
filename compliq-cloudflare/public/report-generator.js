/* ══════════════════════════════════════════════════════════════════
   CompliQ – automatic inspection report (PDF)

   Page 1  = the REUDE template cover (reports/cover-template.pdf) with
             this report's number, page count and dates written in;
             for other organizations also the turbine's client and its
             own cover photo (both set on the dashboard's Clients tab).
   Page 2+ = generated from what the user picked on the Report page:
             turbine, blades, sides, CAT categories and defect classes.

   Needs: jsPDF (already loaded by dashboard.html), pdf-lib and its
   fontkit (loaded on demand from a CDN), the Roboto files in fonts/,
   and the helpers defined in dashboard.js.

   Type: Roboto Regular and Bold only. 10 pt everywhere; 12 pt bold for
   section titles (RG.SIZE / RG.TITLE). Falls back to Helvetica if the
   font files cannot be loaded.
   ══════════════════════════════════════════════════════════════════ */

const RG = {
  // REUDE template cover for every organization: page 1 of the Gamesa master report with its sample report number,
  // page count and dates taken out; rgFillCover() writes each report's own values in their places.
  COVER_URL: 'reports/cover-template.pdf',
  LOGO_URL: 'images/report-logo.png',
  REPORT_NO: 'REU_WT_IR_002_2026',
  PDFLIB_URLS: [
    'https://cdnjs.cloudflare.com/ajax/libs/pdf-lib/1.17.1/pdf-lib.min.js',
    'https://unpkg.com/pdf-lib@1.17.1/dist/pdf-lib.min.js'
  ],
  // Lets pdf-lib embed Roboto for the text written onto the cover.
  FONTKIT_URLS: [
    'https://cdn.jsdelivr.net/npm/@pdf-lib/fontkit@1.1.1/dist/fontkit.umd.min.js',
    'https://unpkg.com/@pdf-lib/fontkit@1.1.1/dist/fontkit.umd.min.js'
  ],
  // Subresource integrity: both mirrors of each library serve the same file, so one hash covers them.
  SRI: {
    PDFLib: 'sha384-weMABwrltA6jWR8DDe9Jp5blk+tZQh7ugpCsF3JwSA53WZM9/14PjS5LAJNHNjAI',
    fontkit: 'sha384-2p6U+1mmqF10USehFeRiyG2ESG9FwIqN+jxULn5w9jjQIihSn9Pt13dVCn/Hawjn'
  },
  // One typeface for the whole report (SIL Open Font License, fonts/OFL.txt).
  FONT_URLS: { normal: 'fonts/Roboto-Regular.ttf', bold: 'fonts/Roboto-Bold.ttf' },
  SIZE: 10,    // every text: paragraphs, tables, captions, header and footer, cover fields
  TITLE: 12,   // section titles only (bold)
  PAGE_W: 595.28,
  PAGE_H: 841.89,
  LEFT: 56,
  RIGHT: 56,
  TOP: 104,
  BOTTOM: 790,
  NAVY: [31, 56, 100],
  RED: [192, 0, 0],
  GREY: [120, 120, 120],
  LINE: [150, 150, 150],
  TEAL: [15, 164, 175]
};
RG.W = RG.PAGE_W - RG.LEFT - RG.RIGHT;
// The full-width photo on the template cover (points from the top of the page). A turbine's own cover photo is
// drawn over it, scaled to fill and centre-cropped, so wide and tall photos both fit.
RG.COVER_PHOTO = { left: 1, top: 326.4, right: 594.4, bottom: 708 };

const RG_SIDE_ORDER = ['PS', 'SS', 'LE', 'TE'];
const RG_CAT_NAMES = { 1: 'Cosmetic', 2: 'Minor', 3: 'Moderate', 4: 'Serious', 5: 'Critical' };

/* ── small helpers ─────────────────────────────────────────────── */

/*
 * Every organization gets the REUDE template cover (reports/cover-template.pdf) filled with its own report number
 * and dates. REUDE (platform org) keeps its report number; other organizations get one built from their own
 * turbine and date.
 */
function rgIsPlatformOrg() {
  return typeof isPlatformOrg === 'function' ? isPlatformOrg() : true;
}

function rgCoverPages() {
  return 1;
}

function rgReportNo() {
  if (rgIsPlatformOrg()) return RG.REPORT_NO;
  const turbine = STATE.db?.turbines?.find(t => t.id === reportTurbineId()) || selectedTurbine();
  const asset = String(turbine?.assetId || 'WTG').replace(/[^\w-]+/g, '_');
  return `CQ_WT_IR_${asset}_${new Date().toISOString().slice(0, 10).replace(/-/g, '')}`;
}

function rgText(value) {
  return String(value ?? '')
    .replace(/[→⟶➜]/g, '->')
    .replace(/≥/g, '>=')
    .replace(/≤/g, '<=')
    .replace(/×/g, 'x')
    .replace(/[✓✔]/g, 'Yes')
    .replace(/[☷⚠]/g, '')
    .replace(/[^\x09\x0A\x0D\x20-\x7E\xA0-\xFF–—‘’“”•…€]/g, '');
}

function rgHex(hex, fallback = [255, 255, 255]) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || '').trim());
  if (!m) return fallback;
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

function rgDate(d = new Date()) {
  const mon = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][d.getMonth()];
  return `${d.getDate()}-${mon}-${String(d.getFullYear()).slice(2)}`;
}

function rgLongDate(d = new Date()) {
  const mon = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'][d.getMonth()];
  return `${String(d.getDate()).padStart(2, '0')}-${mon}-${d.getFullYear()}`;
}

function rgPoint(index) {
  return 'P' + String(index).padStart(2, '0');
}

function rgClassOf(row) {
  const type = row.finding || row.type || '';
  if (/corrosion/i.test(type)) return 'Corrosion';
  if (/erosion/i.test(type)) return 'Leading Edge Erosion';
  return matchDefectClass(type)?.name || 'Coating & Gelcoat Damage';
}

function rgTypeName(row) {
  return String(row.finding || row.type || 'Finding').replace(/^(C\d+|H\d+|D\d+)\s+/i, '');
}

function rgSession() {
  try { return JSON.parse(localStorage.getItem('compliq_session') || '{}') || {}; }
  catch (_) { return {}; }
}

function rgLoadScript(urls, globalName = 'PDFLib') {
  if (window[globalName]) return Promise.resolve(window[globalName]);
  return urls.reduce((chain, url) => chain.catch(() => new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = url;
    if (RG.SRI[globalName]) { s.integrity = RG.SRI[globalName]; s.crossOrigin = 'anonymous'; }
    s.async = true;
    s.onload = () => (window[globalName] ? resolve(window[globalName]) : reject(new Error(globalName + ' missing')));
    s.onerror = () => { s.remove(); reject(new Error('load failed: ' + url)); };
    document.head.appendChild(s);
  })), Promise.reject(new Error('start')));
}

/* ── report typeface (Roboto) ───────────────────────────────────── */

/** jsPDF font family in use: 'Roboto' once rgUseFonts() has registered it, else the built-in Helvetica. */
let RG_FONT = 'helvetica';
let RG_FONT_FILES = null;   // { normal: ArrayBuffer, bold: ArrayBuffer }, fetched once per page load

async function rgLoadFonts() {
  if (!RG_FONT_FILES) {
    const [normal, bold] = await Promise.all([RG.FONT_URLS.normal, RG.FONT_URLS.bold].map(async (url) => {
      const res = await fetch(url);
      if (!res.ok) throw new Error(`Font ${url}: HTTP ${res.status}`);
      return res.arrayBuffer();
    }));
    RG_FONT_FILES = { normal, bold };
  }
  return RG_FONT_FILES;
}

function rgBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

/** Registers Roboto Regular/Bold on this jsPDF document; keeps Helvetica if the files cannot be loaded. */
async function rgUseFonts(doc) {
  RG_FONT = 'helvetica';
  try {
    const files = await rgLoadFonts();
    doc.addFileToVFS('Roboto-Regular.ttf', rgBase64(files.normal));
    doc.addFont('Roboto-Regular.ttf', 'Roboto', 'normal');
    doc.addFileToVFS('Roboto-Bold.ttf', rgBase64(files.bold));
    doc.addFont('Roboto-Bold.ttf', 'Roboto', 'bold');
    RG_FONT = 'Roboto';
  } catch (err) {
    console.warn('Report font unavailable, using Helvetica:', err);
  }
}

/** Roboto Bold for the labels drawn on station photos (canvas); Arial if it cannot be loaded. */
let RG_CANVAS_FONT = null;
async function rgCanvasFont() {
  if (RG_CANVAS_FONT) return RG_CANVAS_FONT;
  try {
    const face = new FontFace('CompliQReport', `url(${RG.FONT_URLS.bold})`, { weight: '700' });
    document.fonts.add(await face.load());
    RG_CANVAS_FONT = 'CompliQReport, Arial, sans-serif';
  } catch (err) {
    console.warn('Photo label font unavailable, using Arial:', err);
    RG_CANVAS_FONT = 'Arial, sans-serif';
  }
  return RG_CANVAS_FONT;
}

async function rgFetchBitmap(url) {
  const res = await fetch(encodeURI(url));
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return createImageBitmap(await res.blob());
}

async function rgLogo() {
  try {
    const bmp = await rgFetchBitmap(RG.LOGO_URL);
    const c = document.createElement('canvas');
    c.width = bmp.width;
    c.height = bmp.height;
    c.getContext('2d').drawImage(bmp, 0, 0);
    return { data: c.toDataURL('image/png'), ratio: bmp.width / bmp.height };
  } catch (_) {
    return null;
  }
}

/* ── REUDE template cover for other organizations ──────────────── */

/**
 * Writes this report's values on the REUDE template cover (RG.COVER_URL): the report number under
 * "INSPECTION REPORT", "Page 1 of N" and the date at the top right, and the "Report Number:" / "Report Date:" lines.
 * Positions follow the template (points from the top of the page). Ported from the CompliQ report project.
 * Other organizations: a "Client:" line when the turbine has a client, and the turbine's cover photo (if any) in
 * place of the template's photo.
 */
async function rgFillCover(out, cover, { reportNo, totalPages, client = '', photo = null }) {
  const { StandardFonts, rgb, pushGraphicsState, popGraphicsState, rectangle, clip, endPath } = window.PDFLib;
  // Roboto like the rest of the report (needs fontkit); Helvetica if either cannot be loaded.
  let font;
  let bold;
  try {
    const [fontkit, files] = await Promise.all([rgLoadScript(RG.FONTKIT_URLS, 'fontkit'), rgLoadFonts()]);
    out.registerFontkit(fontkit);
    font = await out.embedFont(files.normal);
    bold = await out.embedFont(files.bold);
  } catch (err) {
    console.warn('Cover font unavailable, using Helvetica:', err);
    font = await out.embedFont(StandardFonts.Helvetica);
    bold = await out.embedFont(StandardFonts.HelveticaBold);
  }
  const S = RG.SIZE;
  const H = cover.getHeight();
  const W = cover.getWidth();
  const text = (str, x, baseline, f, size, color = rgb(0, 0, 0)) => cover.drawText(str, { x, y: H - baseline, size, font: f, color });
  const right = 523.54;

  text(reportNo, W / 2 - font.widthOfTextAtSize(reportNo, S) / 2, 56.16, font, S);
  const parts = [['Page ', font], ['1', bold], [' of ', font], [String(totalPages), bold]];
  let x = right - parts.reduce((w, [str, f]) => w + f.widthOfTextAtSize(str, S), 0);
  for (const [str, f] of parts) { text(str, x, 70.44, f, S); x += f.widthOfTextAtSize(str, S); }
  const day = rgDate();
  text(day, right - bold.widthOfTextAtSize(day, S), 87.14, bold, S);
  const lines = [['Report Number: ', reportNo, 266.21], ['Report Date: ', rgLongDate(), 284.45]];
  if (client) lines.push(['Client: ', rgText(client), 302.69]);
  for (const [label, value, baseline] of lines) {
    text(label, 72.02, baseline, font, S);
    text(value, 72.02 + font.widthOfTextAtSize(label, S), baseline, font, S);
  }

  if (photo) {
    const img = photo.png ? await out.embedPng(photo.bytes) : await out.embedJpg(photo.bytes);
    const B = RG.COVER_PHOTO;
    const box = { x: B.left, y: H - B.bottom, w: B.right - B.left, h: B.bottom - B.top };
    const scale = Math.max(box.w / img.width, box.h / img.height);
    const w = img.width * scale;
    const h = img.height * scale;
    cover.pushOperators(pushGraphicsState(), rectangle(box.x, box.y, box.w, box.h), clip(), endPath());
    cover.drawImage(img, { x: box.x + (box.w - w) / 2, y: box.y + (box.h - h) / 2, width: w, height: h });
    cover.pushOperators(popGraphicsState());
  }
}

/**
 * Other organizations: the report turbine's client and cover photo (GET /api/turbines/:id/cover, fetched with the
 * Bearer token). A photo that cannot load leaves the template's own photo in place.
 */
async function rgCoverExtras(t) {
  if (rgIsPlatformOrg() || !t) return {};
  const extras = { client: t.clientName || '' };
  if (!t.hasCover || !t.dbId) return extras;
  try {
    const token = sessionStorage.getItem(window.CompliQApi?.tokenKey || 'compliq_api_token');
    const base = String(window.COMPLIQ_API_BASE_URL || '').replace(/\/$/, '');
    const res = await fetch(`${base}/api/turbines/${encodeURIComponent(t.dbId)}/cover`, {
      headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}), 'X-Requested-With': 'compliq' },
      credentials: 'same-origin'
    });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const bytes = new Uint8Array(await res.arrayBuffer());
    extras.photo = { bytes, png: bytes[0] === 0x89 && bytes[1] === 0x50 };
  } catch (err) {
    console.warn('Cover photo could not be loaded:', err);
  }
  return extras;
}

/* ── what the user selected on the Report page ─────────────────── */

function rgSelection() {
  const turbine = STATE.db?.turbines?.find(t => t.id === reportTurbineId()) || selectedTurbine();
  const viewerBlade = document.getElementById('report-blade')?.value || STATE.selectedBlade || 'A';
  // Blades picked on the Report page (multi-select). `blade` stays the first one for single-blade helpers.
  const blades = typeof selectedReportBlades === 'function' ? selectedReportBlades() : [viewerBlade];
  const blade = blades[0] || viewerBlade;
  const sides = RG_SIDE_ORDER.filter(s => selectedReportSides().includes(s));
  const cats = [...document.querySelectorAll('#report-category-filters input:checked')].map(i => Number(i.value)).sort();
  const classes = [...document.querySelectorAll('#report-class-filters input:checked')].map(i => i.value);
  return { turbine, blade, blades: blades.length ? blades : [viewerBlade], sides: sides.length ? sides : ['PS'], cats, classes };
}

/** The selection narrowed to one blade (each blade's section of the report). */
function rgBladeSel(sel, blade) {
  return { ...sel, blade, blades: [blade] };
}

function rgFindingsForBlade(sel, blade) {
  if (isG97Turbine(sel.turbine)) {
    const rows = findingsForBlade(blade).filter(r => sel.sides.includes(r.surface));
    return reportFilteredFindings(rows).map(r => ({ ...r, cls: rgClassOf(r) }));
  }
  /* Turbines without station photos: use the defect register. */
  return (STATE.db.defects || [])
    .filter(d => d.assetId === sel.turbine?.id && String(d.blade) === String(blade))
    .filter(d => sel.cats.includes(Number(d.severity)) && sel.classes.includes(rgClassOf(d)))
    .map(d => ({
      id: d.id, blade, surface: sel.sides[0], index: 0, finding: d.type,
      cat: Number(d.severity), count: 1, verify: false, demo: true, dist: d.dist, cls: rgClassOf(d)
    }));
}

/** Findings of every selected blade (each row keeps its own `blade`). */
function rgFindings(sel) {
  return sel.blades.flatMap(b => rgFindingsForBlade(sel, b).map(r => ({ ...r, blade: r.blade || b })));
}

/** "Blade 5297" / "Blade A, Blade B" for the selected blades. */
function rgBladesLabel(sel) {
  return sel.blades.map(b => bladeDisplayName(b, sel.turbine)).join(', ');
}

/* ── station photographs ───────────────────────────────────────── */

async function rgStationPhoto(blade, side, index) {
  for (const url of g97StationCandidates(blade, side, index)) {
    try {
      const bmp = await rgFetchBitmap(url);
      return { bmp, url, preAnnotated: /_annotated\./i.test(url) };
    } catch (_) { /* try the next file name */ }
  }
  // Other orgs: the station photo comes from the API; retry it with the Bearer token if the direct fetch failed.
  if (!rgIsPlatformOrg()) {
    const pointId = orgStationPointId(blade, side, index);
    if (pointId != null) {
      try {
        const url = await orgStationBlobUrl(pointId);
        return { bmp: await rgFetchBitmap(url), url, preAnnotated: false };
      } catch (_) { /* no photo for this station */ }
    }
  }
  return null;
}

function rgBoxRect(box, w, h) {
  const [x1, y1, x2, y2] = box.bbox_norm.map(Number);
  return { x: Math.min(x1, x2) * w, y: Math.min(y1, y2) * h, w: Math.abs(x2 - x1) * w, h: Math.abs(y2 - y1) * h };
}

function rgDrawBox(ctx, box, w, h, color, label, scale = 1) {
  const r = rgBoxRect(box, w, h);
  const lw = Math.max(2, Math.round(Math.max(w, h) * 0.004 * scale));
  ctx.lineWidth = lw;
  ctx.strokeStyle = color;
  if (Array.isArray(box.poly) && box.poly.length >= 3) {
    ctx.beginPath();
    box.poly.forEach(([x, y], i) => (i ? ctx.lineTo(x * w, y * h) : ctx.moveTo(x * w, y * h)));
    ctx.closePath();
    ctx.stroke();
  } else {
    ctx.strokeRect(r.x, r.y, r.w, r.h);
  }
  if (label) {
    const fs = Math.max(12, Math.round(Math.max(w, h) * 0.018));
    ctx.font = `bold ${fs}px ${RG_CANVAS_FONT || 'Arial, sans-serif'}`;
    const tw = ctx.measureText(label).width + fs * 0.6;
    const ty = r.y - fs * 1.3 < 0 ? r.y + r.h : r.y - fs * 1.3;
    ctx.fillStyle = color;
    ctx.fillRect(r.x, ty, tw, fs * 1.3);
    ctx.fillStyle = '#ffffff';
    ctx.fillText(label, r.x + fs * 0.3, ty + fs * 1.0);
  }
}

/** Annotated view + one close-up per finding, as JPEG data URLs. */
function rgRenderStation(photo, boxes, findings, stationFindings) {
  const { bmp, preAnnotated } = photo;
  const maxW = 1100;
  const s = Math.min(1, maxW / bmp.width);
  const W = Math.round(bmp.width * s);
  const H = Math.round(bmp.height * s);
  const main = document.createElement('canvas');
  main.width = W;
  main.height = H;
  const ctx = main.getContext('2d');
  ctx.drawImage(bmp, 0, 0, W, H);

  /* Match against every finding on the station, then keep only the selected ones,
     so a box from a filtered-out finding is never relabelled as another finding. */
  const keep = new Set(findings.map(f => f.id));
  const matched = boxes
    .map(box => ({ box, finding: matchFindingForBox(stationFindings || findings, box) }))
    .filter(m => m.finding && keep.has(m.finding.id))
    .map(m => ({ box: m.box, finding: findings.find(f => f.id === m.finding.id) }));
  if (!preAnnotated) {
    matched.forEach(({ box, finding }) => {
      const col = finding?.color || FINDING_COLOR[finding?.cat] || '#0FA4AF';
      const code = findingCode(finding) || box.code || '';
      rgDrawBox(ctx, box, W, H, col, `${code} CAT ${finding?.cat ?? box.cat ?? ''}`.trim());
    });
  }

  /* Biggest box of each finding becomes its close-up (max 4). */
  const crops = [];
  findings.forEach(f => {
    const own = matched.filter(m => m.finding?.id === f.id);
    if (!own.length || crops.length >= 4) return;
    const box = own.map(m => m.box).sort((a, b) => {
      const ra = rgBoxRect(a, 1, 1), rb = rgBoxRect(b, 1, 1);
      return rb.w * rb.h - ra.w * ra.h;
    })[0];
    const r = rgBoxRect(box, bmp.width, bmp.height);
    const side = Math.min(
      Math.max(r.w, r.h) * 1.6,
      Math.min(bmp.width, bmp.height)
    );
    const minSide = Math.min(bmp.width, bmp.height) * 0.12;
    const S = Math.max(side, minSide);
    const cx = r.x + r.w / 2;
    const cy = r.y + r.h / 2;
    const sx = Math.max(0, Math.min(bmp.width - S, cx - S / 2));
    const sy = Math.max(0, Math.min(bmp.height - S, cy - S / 2));
    const out = 360;
    const c = document.createElement('canvas');
    c.width = out;
    c.height = out;
    const cctx = c.getContext('2d');
    cctx.fillStyle = '#ffffff';
    cctx.fillRect(0, 0, out, out);
    cctx.drawImage(bmp, sx, sy, Math.min(S, bmp.width), Math.min(S, bmp.height), 0, 0, out, out);
    if (!preAnnotated) {
      const k = out / S;
      const local = {
        bbox_norm: [(r.x - sx) * k / out, (r.y - sy) * k / out, (r.x + r.w - sx) * k / out, (r.y + r.h - sy) * k / out]
      };
      rgDrawBox(cctx, local, out, out, f.color || '#0FA4AF', '', 0.8);
    }
    crops.push({ data: c.toDataURL('image/jpeg', 0.8), code: findingCode(f) || box.code || '', finding: f });
  });

  return { main: main.toDataURL('image/jpeg', 0.72), ratio: W / H, crops };
}

/* ── page layout ───────────────────────────────────────────────── */

function RGLayout(doc) {
  this.doc = doc;
  this.y = RG.TOP;
  this.toc = [];
}

RGLayout.prototype.page = function () {
  return this.doc.internal.getNumberOfPages();
};

RGLayout.prototype.newPage = function () {
  this.doc.addPage();
  this.y = RG.TOP;
};

RGLayout.prototype.ensure = function (h) {
  if (this.y + h > RG.BOTTOM) {
    this.newPage();
    return true;
  }
  return false;
};

RGLayout.prototype.heading = function (num, title, level = 1, opts = {}) {
  const doc = this.doc;
  const size = level === 1 ? RG.TITLE : RG.SIZE;   // section titles 12 pt bold; sub-headings 10 pt bold
  if (opts.newPage) this.newPage();
  else this.ensure(size * 3 + 40);
  if (level === 1 && this.y > RG.TOP) this.y += 6;
  doc.setFont(RG_FONT, 'bold');
  doc.setFontSize(size);
  doc.setTextColor(0, 0, 0);
  const label = rgText(num ? `${num} ${title}` : title);
  doc.text(label, RG.LEFT, this.y + size);
  this.toc.push({ label, level, page: this.page() });
  this.y += size + (level === 1 ? 14 : 10);
};

RGLayout.prototype.paragraph = function (text, opts = {}) {
  const doc = this.doc;
  const size = RG.SIZE;
  const lh = size * 1.45;
  const indent = opts.indent || 0;
  doc.setFont(RG_FONT, opts.bold ? 'bold' : 'normal');   // one style family: no italics
  doc.setFontSize(size);
  doc.setTextColor(...(opts.color || [0, 0, 0]));
  const lines = doc.splitTextToSize(rgText(text), RG.W - indent);
  lines.forEach(line => {
    this.ensure(lh);
    doc.text(line, RG.LEFT + indent, this.y + size);
    this.y += lh;
  });
  this.y += opts.after ?? 6;
};

RGLayout.prototype.bullets = function (items, opts = {}) {
  const doc = this.doc;
  const size = RG.SIZE;
  const lh = size * 1.45;
  const indent = opts.numbered && items.length > 9 ? 20 : 16;   // room for "10."
  items.forEach(item => {
    doc.setFont(RG_FONT, 'normal');
    doc.setFontSize(size);
    doc.setTextColor(0, 0, 0);
    const lines = doc.splitTextToSize(rgText(item), RG.W - indent);
    lines.forEach((line, i) => {
      this.ensure(lh);
      if (i === 0) doc.text(opts.numbered ? `${items.indexOf(item) + 1}.` : '•', RG.LEFT + 2, this.y + size);
      doc.text(line, RG.LEFT + indent, this.y + size);
      this.y += lh;
    });
    this.y += 2;
  });
  this.y += 4;
};

/**
 * cols: [{ key, label, w (fraction of width), align }]
 * rows: [{ key: value, ..., _fill: { key: [r,g,b] } (only the CAT cells of the Defect Classification table), _bold: { key: true } }]
 */
RGLayout.prototype.table = function (cols, rows, opts = {}) {
  const doc = this.doc;
  const size = RG.SIZE;
  const lh = size * 1.32;
  const pad = 4;
  const widths = cols.map(c => c.w * RG.W);
  const xs = widths.reduce((acc, w, i) => { acc.push(i ? acc[i - 1] + widths[i - 1] : RG.LEFT); return acc; }, []);

  const drawHead = () => {
    if (opts.noHead) return;
    doc.setFont(RG_FONT, 'bold');
    doc.setFontSize(size);
    const heads = cols.map((c, i) => doc.splitTextToSize(rgText(c.label), widths[i] - pad * 2));
    const h = Math.max(...heads.map(l => l.length)) * lh + pad * 2;
    /* Keep the header together with at least ~3 lines of the first row. */
    this.ensure(h + lh * 4 + pad * 2);
    /* Tables are black and white: bold black heading text, no background, black borders. */
    doc.setDrawColor(0, 0, 0);
    doc.setLineWidth(0.5);
    cols.forEach((c, i) => {
      doc.rect(xs[i], this.y, widths[i], h, 'S');
      doc.setTextColor(0, 0, 0);
      heads[i].forEach((line, j) => doc.text(line, xs[i] + pad, this.y + pad + size + j * lh));
    });
    this.y += h;
  };

  drawHead();
  rows.forEach(row => {
    const cells = cols.map((c, i) => {
      doc.setFont(RG_FONT, row._bold?.[c.key] || c.bold ? 'bold' : 'normal');
      doc.setFontSize(size);
      return doc.splitTextToSize(rgText(row[c.key] ?? ''), widths[i] - pad * 2);
    });
    const h = Math.max(...cells.map(l => l.length), 1) * lh + pad * 2;
    if (this.y + h > RG.BOTTOM) {
      this.newPage();
      drawHead();
    }
    cols.forEach((c, i) => {
      /* Tables are black and white; only the Defect Classification table's CAT cells (row._fill) are coloured. */
      const fill = row._fill?.[c.key];
      doc.setDrawColor(0, 0, 0);
      doc.setLineWidth(0.5);
      if (fill) {
        doc.setFillColor(...fill);
        doc.rect(xs[i], this.y, widths[i], h, 'FD');
      } else {
        doc.rect(xs[i], this.y, widths[i], h, 'S');
      }
      doc.setFont(RG_FONT, row._bold?.[c.key] || c.bold ? 'bold' : 'normal');
      doc.setFontSize(size);
      doc.setTextColor(...(row._color?.[c.key] || [0, 0, 0]));
      cells[i].forEach((line, j) => {
        const ty = this.y + pad + size + j * lh;
        if (c.align === 'center') doc.text(line, xs[i] + widths[i] / 2, ty, { align: 'center' });
        else doc.text(line, xs[i] + pad, ty);
      });
    });
    this.y += h;
  });
  this.y += opts.after ?? 12;
};

/** Header / footer on every generated page, plus "Page X of N". */
function rgStampPages(doc, logo, totalPages) {
  const n = doc.internal.getNumberOfPages();
  const date = rgDate();
  for (let i = 1; i <= n; i += 1) {
    doc.setPage(i);
    if (logo) doc.addImage(logo.data, 'PNG', 30, 18, 92, 92 / logo.ratio);
    doc.setFont(RG_FONT, 'normal');
    doc.setFontSize(RG.SIZE);
    doc.setTextColor(...RG.RED);
    doc.text('Restricted', RG.PAGE_W / 2, 28, { align: 'center' });
    doc.setFont(RG_FONT, 'bold');
    doc.setFontSize(RG.SIZE);
    doc.setTextColor(0, 0, 0);
    doc.text('INSPECTION REPORT', RG.PAGE_W / 2, 42, { align: 'center' });
    doc.setFont(RG_FONT, 'normal');
    doc.setFontSize(RG.SIZE);
    doc.text(rgReportNo(), RG.PAGE_W / 2, 55, { align: 'center' });
    const right = RG.PAGE_W - RG.RIGHT;
    const pageNo = i + rgCoverPages();
    doc.setFontSize(RG.SIZE);
    doc.setFont(RG_FONT, 'bold');
    const wTail = doc.getTextWidth(String(totalPages));
    doc.setFont(RG_FONT, 'normal');
    const wOf = doc.getTextWidth(' of ');
    doc.setFont(RG_FONT, 'bold');
    const wNum = doc.getTextWidth(String(pageNo));
    doc.setFont(RG_FONT, 'normal');
    const wPage = doc.getTextWidth('Page ');
    let x = right - (wPage + wNum + wOf + wTail);
    doc.text('Page ', x, 70); x += wPage;
    doc.setFont(RG_FONT, 'bold'); doc.text(String(pageNo), x, 70); x += wNum;
    doc.setFont(RG_FONT, 'normal'); doc.text(' of ', x, 70); x += wOf;
    doc.setFont(RG_FONT, 'bold'); doc.text(String(totalPages), x, 70);
    doc.text(date, right, 83, { align: 'right' });
    doc.setFont(RG_FONT, 'normal');
    doc.setFontSize(RG.SIZE);
    doc.setTextColor(...RG.RED);
    doc.text('Restricted', RG.PAGE_W / 2, RG.PAGE_H - 30, { align: 'center' });
  }
}

/* ── report sections ───────────────────────────────────────────── */

function rgSeverityFill(cat) {
  return rgHex(SEVERITY_UI[cat]?.bg, [240, 240, 240]);
}

function rgDistance(row, turbine) {
  if (row.demo) return { dist: row.dist != null ? `${row.dist} m` : '—', radial: '—', metres: Number(row.dist) || 0 };
  return findingRowDistance(row, turbine);
}

function rgSummaryText(sel, rows, stations) {
  const t = sel.turbine;
  const serial = rgBladesLabel(sel);
  const sideNames = sel.sides.map(s => SIDE_NAME[s] || s).join(', ');
  const parts = [];
  parts.push(`Drone-based visual inspection of ${serial} on ${t?.model || 'the turbine'} (${t?.assetId || ''}) at ${t?.location || t?.site || 'site'}. This report was generated from the CompliQ Report page and covers the ${sideNames.toLowerCase()}, limited to ${sel.cats.length === 5 ? 'all severity categories' : 'severity categories ' + sel.cats.map(c => 'CAT ' + c).join(', ')} and ${sel.classes.length >= document.querySelectorAll('#report-class-filters input').length ? 'all defect classes' : 'the defect classes ' + sel.classes.join(', ')}.`);
  if (!rows.length) {
    parts.push('No findings matched the selected categories and defect classes on the selected sides.');
    return parts;
  }
  const byCat = [5, 4, 3, 2, 1].map(c => [c, rows.filter(r => r.cat === c).length]).filter(([, n]) => n);
  parts.push(`${rows.length} finding(s) at ${stations} station(s) match this selection: ${byCat.map(([c, n]) => `${n} x CAT ${c} (${RG_CAT_NAMES[c]})`).join(', ')}.`);
  const top = rows.slice().sort((a, b) => (b.cat - a.cat) || (a.index - b.index))[0];
  const d = rgDistance(top, t);
  const onBlade = sel.blades.length > 1 ? ` of ${bladeDisplayName(top.blade, t)}` : '';
  parts.push(`The most significant finding is ${rgTypeName(top)} (CAT ${top.cat}) on the ${(SIDE_NAME[top.surface] || top.surface).toLowerCase()}${onBlade}${top.index ? ` at station ${rgPoint(top.index)}, ${d.dist} from the root` : ''}. Recommended action: ${SEVERITY_UI[top.cat]?.action || 'review'}.`);
  const verify = rows.filter(r => r.verify).length;
  if (verify) parts.push(`${verify} finding(s) are marked for verification and should be confirmed by close-up inspection before repair planning.`);
  return parts;
}

/** REUDE keeps the turbine's recorded date; other orgs show the date of the inspection the report is built from. */
function rgInspectionDate(t) {
  if (!rgIsPlatformOrg()) {
    const day = String((typeof orgActiveInspection === 'function' && orgActiveInspection()?.inspection_date) || '').slice(0, 10);
    if (day) return day;
  }
  return t?.lastInspection || 'xxxx';
}

function rgDetailsPage(L, sel, rows, stations) {
  const doc = L.doc;
  const t = sel.turbine;
  const session = rgSession();
  doc.setFont(RG_FONT, 'bold');
  doc.setFontSize(RG.TITLE);
  doc.setTextColor(0, 0, 0);
  doc.text('Inspection Report: ', RG.LEFT, L.y + 14);
  const w = doc.getTextWidth('Inspection Report: ');
  doc.setFont(RG_FONT, 'normal');
  doc.text(rgReportNo(), RG.LEFT + w, L.y + 14);
  L.y += 30;
  const serials = ['A', 'B', 'C'].map(b => bladeSerial(b, t)).filter(Boolean).join(', ');
  L.table(
    [{ key: 'k', label: '', w: 0.3 }, { key: 'v', label: '', w: 0.7 }],
    [
      { k: 'Company/ Organization', v: (t?.orgName || (typeof currentOrgName === 'function' ? currentOrgName() : session.org)) || 'xxxx' },
      ...(!rgIsPlatformOrg() && t?.clientName ? [{ k: 'Client', v: t.clientName }] : []),
      { k: 'Location', v: t?.site ? `${t.site}, ${t.state || ''}`.replace(/,\s*$/, '') : (t?.location || '—') },
      { k: 'Wind turbine', v: `${t?.model || '—'}${t?.assetId ? ' (' + t.assetId + ')' : ''}` },
      { k: 'Blade-Serial #', v: serials || '—' },
      { k: sel.blades.length > 1 ? 'Blades in this report' : 'Blade in this report', v: rgBladesLabel(sel) },
      { k: 'Sides in this report', v: sel.sides.map(s => `${SIDE_NAME[s]} (${s})`).join(', ') },
      { k: 'Inspection date', v: rgInspectionDate(t) },
      { k: 'Report generated', v: `${rgLongDate()}${session.firstName ? ' by ' + [session.firstName, session.lastName].filter(Boolean).join(' ') : ''}` }
    ],
    { noHead: true }
  );
  L.y += 6;
  doc.setFont(RG_FONT, 'bold');
  doc.setFontSize(RG.TITLE);
  doc.text('Summary', RG.LEFT, L.y + 12);
  L.y += 24;
  rgSummaryText(sel, rows, stations).forEach(p => L.paragraph(p, { after: 8 }));
  L.paragraph('Notice: Due to camera angles, stand-off distance and lighting, certain regions (root/collar, hub interface, trailing-edge faces, crack-like indications) could not be fully resolved. Additional defects in these areas cannot be ruled out.');

  /* Copyright box near the bottom of the page, as in the master report. */
  doc.setFont(RG_FONT, 'normal');
  doc.setFontSize(RG.SIZE);
  const txt = doc.splitTextToSize('Any and all images, visualizations, charts, diagrams, data collection, data synchronization patterns, and other materials contained in or displayed in this inspection report are protected by copyright. All such copyrights are exclusively owned and controlled by REUDE Technologies Private Limited.', RG.W - 12);
  const lh = RG.SIZE * 1.45;
  const boxH = 32 + (txt.length - 1) * lh + 10;
  const by = Math.max(L.y + 10, RG.BOTTOM - boxH - 10);
  if (by + boxH <= RG.BOTTOM) {
    doc.setDrawColor(0, 0, 0);
    doc.setLineWidth(0.7);
    doc.rect(RG.LEFT, by, RG.W, boxH);
    doc.setFont(RG_FONT, 'bold');
    doc.text('Copyright Notice', RG.LEFT + 6, by + 15);
    doc.setFont(RG_FONT, 'normal');
    txt.forEach((line, i) => doc.text(line, RG.LEFT + 6, by + 32 + i * lh));
  }
}

function rgScopeAndClassification(L, sel, rows) {
  L.heading('1.', 'Report Scope and Selection', 1);
  L.paragraph('This part of the report is generated automatically from the selection made on the CompliQ Report page. Only the stations and findings that match the filters below are included.');
  const t = sel.turbine;
  L.table(
    [{ key: 'k', label: 'Filter', w: 0.3 }, { key: 'v', label: 'Selection', w: 0.7 }],
    [
      { k: 'Turbine', v: turbineLabel(t) },
      { k: sel.blades.length > 1 ? 'Blades' : 'Blade', v: rgBladesLabel(sel) },
      { k: 'Sides', v: sel.sides.map(s => `${SIDE_NAME[s]} (${s})`).join(', ') },
      { k: 'Categories', v: sel.cats.length ? sel.cats.map(c => `CAT ${c} · ${RG_CAT_NAMES[c]}`).join(', ') : 'None selected' },
      { k: 'Defect classes', v: sel.classes.length ? sel.classes.join(', ') : 'None selected' },
      { k: 'Findings included', v: String(rows.length) }
    ],
    {}
  );

  L.heading('2.', 'Defect Classification', 1);
  L.paragraph('Severity follows the DNV five-category scale used throughout CompliQ. Categories not selected in the report filters are marked as excluded.');
  L.table(
    [
      { key: 'cat', label: 'Severity Class', w: 0.2, bold: true },
      { key: 'cond', label: 'Description', w: 0.34 },
      { key: 'act', label: 'Recommended Action', w: 0.31 },
      { key: 'inc', label: 'In this report', w: 0.15, align: 'center' }
    ],
    [5, 4, 3, 2, 1].map(c => ({
      cat: `CAT ${c} · ${RG_CAT_NAMES[c]}`,
      cond: SEVERITY_UI[c].condition,
      act: SEVERITY_UI[c].action,
      inc: sel.cats.includes(c) ? `Included (${rows.filter(r => r.cat === c).length})` : 'Excluded',
      _fill: { cat: rgSeverityFill(c) }
    })),
    {}
  );
}

function rgStationBlock(L, sel, side, index, findings, art) {
  const doc = L.doc;
  const t = sel.turbine;
  const span = bladeSpanM(t);
  const metres = pointMetres(index, span);
  const pct = Math.round((metres / span) * 100);
  const maxCat = Math.max(...findings.map(f => f.cat));
  const imgH = 140;

  /* Text under the photos (REUDE only; other organizations' reports show just the photos and the findings table),
     measured first so the block never splits awkwardly. */
  doc.setFont(RG_FONT, 'normal');
  doc.setFontSize(RG.SIZE);
  const notes = !rgIsPlatformOrg() ? [] : findings.map(f => {
    const d = rgDistance(f, t);
    const code = findingCode(f) || f.code || '';
    return `${code ? code + ' – ' : ''}${rgTypeName(f)} | CAT ${f.cat} (${RG_CAT_NAMES[f.cat]})${f.verify ? ', verification required' : ''} | ${d.dist} from root (${d.radial} span) | ${f.cls}${f.count > 1 ? ` | ${f.count} marks` : ''}. Recommended action: ${SEVERITY_UI[f.cat]?.action || 'review'}.`;
  });
  const noteLines = notes.reduce((n, s) => n + doc.splitTextToSize(rgText(s), RG.W - 16).length, 0);
  const blockH = 20 + 16 + imgH + 8 + noteLines * RG.SIZE * 1.45 + notes.length * 2 + 10;
  L.ensure(Math.min(blockH, RG.BOTTOM - RG.TOP));

  const x0 = RG.LEFT;
  /* Title bar */
  doc.setDrawColor(...RG.LINE);
  doc.setLineWidth(0.6);
  doc.rect(x0, L.y, RG.W, 20);
  doc.setFont(RG_FONT, 'bold');
  doc.setFontSize(RG.SIZE);
  doc.setTextColor(0, 0, 0);
  doc.text(rgText(`${side} Station ${rgPoint(index)} — ${pct}% (${metres.toFixed(1)} m from root)`), x0 + 6, L.y + 13.5);
  doc.setFont(RG_FONT, 'normal');
  doc.text(`${findings.length} finding(s) | max severity: CAT ${maxCat} · ${RG_CAT_NAMES[maxCat]}`, x0 + RG.W - 6, L.y + 13.5, { align: 'right' });
  L.y += 20;

  /* Column labels + photos */
  const mainW = art ? Math.min(RG.W * 0.56, imgH * art.ratio) : RG.W;
  doc.rect(x0, L.y, RG.W, 16 + imgH + 6);
  doc.setFont(RG_FONT, 'normal');
  doc.setFontSize(RG.SIZE);
  doc.text('Annotated View', x0 + mainW / 2, L.y + 11.5, { align: 'center' });
  if (art?.crops.length) doc.text('Defect Detail Evidence', x0 + mainW + (RG.W - mainW) / 2, L.y + 11.5, { align: 'center' });
  doc.line(x0, L.y + 16, x0 + RG.W, L.y + 16);
  const iy = L.y + 19;
  if (art) {
    let dw = mainW - 6;
    let dh = dw / art.ratio;
    if (dh > imgH) { dh = imgH; dw = dh * art.ratio; }
    doc.addImage(art.main, 'JPEG', x0 + 3 + (mainW - 6 - dw) / 2, iy + (imgH - dh) / 2, dw, dh, undefined, 'FAST');
    const n = art.crops.length;
    if (n) {
      const room = RG.W - mainW - 6;
      const cell = Math.min(imgH, (room - (n - 1) * 4) / n);
      let cx = x0 + mainW + 3 + (room - (cell * n + (n - 1) * 4)) / 2;
      art.crops.forEach(crop => {
        doc.addImage(crop.data, 'JPEG', cx, iy, cell, cell, undefined, 'FAST');
        if (crop.code) {
          doc.setFont(RG_FONT, 'bold');
          doc.setFontSize(RG.SIZE);
          doc.setFillColor(30, 30, 30);
          doc.rect(cx, iy, Math.max(18, doc.getTextWidth(crop.code) + 6), 14, 'F');
          doc.setTextColor(255, 255, 255);
          doc.text(crop.code, cx + 3, iy + 10.5);
          doc.setTextColor(0, 0, 0);
        }
        cx += cell + 4;
      });
    }
  } else {
    doc.setFont(RG_FONT, 'normal');
    doc.setFontSize(RG.SIZE);
    doc.setTextColor(...RG.GREY);
    doc.text('Station photo could not be loaded for this report.', x0 + RG.W / 2, iy + imgH / 2, { align: 'center' });
    doc.setTextColor(0, 0, 0);
  }
  L.y += 16 + imgH + 6 + 6;

  if (notes.length) L.bullets(notes);
  L.y += 6;
}

function rgConsolidatedTable(L, sel, side, rows) {
  const t = sel.turbine;
  const sorted = rows.slice().sort((a, b) => (a.index - b.index) || (b.cat - a.cat));
  L.ensure(150);
  L.heading('', `Overall Findings – Consolidated ${SIDE_NAME[side] || side} Findings`, 3);
  // Other organizations: Station, Defect Class, Distance, Severity and Recommendation only.
  const short = !rgIsPlatformOrg();
  L.table(
    short ? [
      { key: 'st', label: 'Station', w: 0.14, align: 'center', bold: true },
      { key: 'cls', label: 'Defect Class', w: 0.24 },
      { key: 'dist', label: 'Distance from Root', w: 0.16, align: 'center' },
      { key: 'sev', label: 'Severity', w: 0.16, align: 'center', bold: true },
      { key: 'rec', label: 'Recommendation', w: 0.30 }
    ] : [
      { key: 'st', label: 'Station', w: 0.09, align: 'center', bold: true },
      { key: 'id', label: 'ID', w: 0.06, align: 'center' },
      { key: 'cond', label: 'Observed Condition', w: 0.22 },
      { key: 'cls', label: 'Defect Class', w: 0.16 },
      { key: 'dist', label: 'Dist. from Root', w: 0.11, align: 'center' },
      { key: 'sev', label: 'Severity', w: 0.14, align: 'center', bold: true },
      { key: 'rec', label: 'Recommendation', w: 0.22 }
    ],
    sorted.map(r => {
      const d = rgDistance(r, t);
      return {
        st: r.index ? `${rgPoint(r.index)}\n${d.radial}` : '—',
        id: findingCode(r) || r.code || '—',
        cond: rgTypeName(r) + (r.verify ? ' (verify)' : ''),
        cls: r.cls,
        dist: d.dist,
        sev: `CAT ${r.cat}\n${RG_CAT_NAMES[r.cat]}`,
        rec: SEVERITY_UI[r.cat]?.action || ''
      };
    }),
    {}
  );
}

function rgOverall(L, sel, rows, sectionNo) {
  const t = sel.turbine;
  L.heading(`${sectionNo}.`, 'Overall Findings Summary and Recommendations', 1, { newPage: true });
  if (!rows.length) {
    L.paragraph('No findings matched the selected filters, so there are no actions to recommend for this selection. Widen the categories or defect classes on the Report page to include more findings.');
    return;
  }
  L.paragraph('Number of findings by side and severity category for this selection:');
  L.table(
    [{ key: 'side', label: 'Side', w: 0.28, bold: true },
      ...[5, 4, 3, 2, 1].map(c => ({ key: 'c' + c, label: `CAT ${c}`, w: 0.12, align: 'center' })),
      { key: 'tot', label: 'Total', w: 0.12, align: 'center', bold: true }],
    [...sel.blades.flatMap(b => sel.sides.map(s => {
      const list = rows.filter(r => r.surface === s && (sel.blades.length === 1 || r.blade === b));
      const label = `${SIDE_NAME[s]} (${s})`;
      const row = { side: sel.blades.length > 1 ? `${bladeDisplayName(b, t)} · ${label}` : label, tot: String(list.length) };
      [5, 4, 3, 2, 1].forEach(c => { row['c' + c] = String(list.filter(r => r.cat === c).length); });
      return row;
    })), (() => {
      const row = { side: 'All selected sides', tot: String(rows.length), _bold: {} };
      [5, 4, 3, 2, 1].forEach(c => { row['c' + c] = String(rows.filter(r => r.cat === c).length); row._bold['c' + c] = true; });
      row._bold.side = true;
      return row;
    })()],
    {}
  );

  const byClass = {};
  rows.forEach(r => { byClass[r.cls] = (byClass[r.cls] || 0) + 1; });
  L.paragraph('Findings by defect class: ' + Object.entries(byClass).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k} (${v})`).join(', ') + '.');

  L.heading('', 'Conclusion', 3);
  const conclusion = [];
  // One line per selected blade (a single-blade report reads exactly as before).
  sel.blades.forEach(b => {
    const list = sel.blades.length === 1 ? rows : rows.filter(r => r.blade === b);
    const name = bladeDisplayName(b, t);
    if (!list.length) { conclusion.push(`${name} has no findings in this selection.`); return; }
    const max = Math.max(...list.map(r => r.cat));
    const serious = list.filter(r => r.cat >= 4).length;
    const moderate = list.filter(r => r.cat === 3).length;
    if (max >= 5) conclusion.push(`${name} has at least one CAT 5 (Critical) finding in this selection. The turbine should be stopped and the finding confirmed by rope-access / NDT inspection before return to service.`);
    else if (max === 4) conclusion.push(`${name} has ${serious} CAT 4 (Serious) finding(s). Repair within 1–3 months with increased monitoring is recommended.`);
    else if (max === 3) conclusion.push(`${name} is serviceable. ${moderate} CAT 3 (Moderate) finding(s) should be repaired at the next scheduled maintenance.`);
    else conclusion.push(`${name} is serviceable with monitoring. All findings in this selection are CAT ${max} or lower.`);
  });
  const verify = rows.filter(r => r.verify).length;
  if (verify) conclusion.push(`${verify} finding(s) are flagged for verification and need a close-up check to confirm their category.`);
  L.bullets(conclusion);

  L.heading('', 'Recommendations', 3);
  const priority = rows.slice().sort((a, b) => (b.cat - a.cat) || (a.index - b.index)).slice(0, 10);
  L.bullets(priority.map(r => {
    const d = rgDistance(r, t);
    const bladeBit = sel.blades.length > 1 ? `${bladeDisplayName(r.blade, t)} ` : '';
    return `${bladeBit}${r.surface} ${r.index ? rgPoint(r.index) : ''} ${findingCode(r) || r.code || ''} ${rgTypeName(r)} (CAT ${r.cat}, ${d.dist} from root): ${SEVERITY_UI[r.cat]?.action || 'review'}.`.replace(/\s+/g, ' ');
  }), { numbered: true });
  if (rows.length > priority.length) L.paragraph(`${rows.length - priority.length} further finding(s) are listed in the consolidated tables above.`);
  L.bullets([
    'Re-inspect the same stations in the next campaign so the progression of each finding can be compared.',
    'Observations are based on image analysis of UAV-captured imagery and are limited to visible surface features. They do not constitute certified defect classification or confirmation of structural damage.'
  ]);
}

function rgTocPage(doc, toc, tocPage) {
  doc.setPage(tocPage);
  let y = RG.TOP;
  doc.setFont(RG_FONT, 'bold');
  doc.setFontSize(RG.TITLE);
  doc.setTextColor(0, 0, 0);
  doc.text('Table of Contents', RG.LEFT, y + 12);
  y += 32;
  toc.forEach(entry => {
    if (y > RG.BOTTOM - 14) return;
    const indent = (entry.level - 1) * 14;
    const size = RG.SIZE;
    doc.setFont(RG_FONT, entry.level === 1 ? 'bold' : 'normal');
    doc.setFontSize(size);
    const label = entry.label;
    const pageNo = String(entry.page + 1);
    const right = RG.PAGE_W - RG.RIGHT;
    const labelW = doc.getTextWidth(label);
    const numW = doc.getTextWidth(pageNo);
    doc.text(label, RG.LEFT + indent, y);
    doc.text(pageNo, right, y, { align: 'right' });
    const dotW = doc.getTextWidth('.');
    const from = RG.LEFT + indent + labelW + 4;
    const to = right - numW - 4;
    if (to > from) doc.text('.'.repeat(Math.floor((to - from) / dotW)), from, y);
    y += entry.level === 1 ? 20 : 16;
  });
}

/* ── main entry point (Download report button) ─────────────────── */

let RG_BUSY = false;
const RG_PHOTO_POOL = 5;   // station photos downloaded at the same time while a report is built

async function generatePDFReport() {
  if (RG_BUSY) return;
  if (!window.jspdf?.jsPDF) {
    showToast('PDF library is still loading. Try again in a moment.', 'error');
    return;
  }
  RG_BUSY = true;
  const btn = document.querySelector('.report-download-btn');
  const btnText = btn?.textContent;
  const progress = msg => { if (btn) btn.textContent = msg; };
  if (btn) btn.disabled = true;

  try {
    progress('Collecting findings…');
    await Promise.all([loadBladeFindings(), loadStationBoxes()]);
    const sel = rgSelection();
    if (!sel.turbine) throw new Error('No turbine selected');
    // Other orgs: the findings/boxes/photos must be the report turbine's own inspection. The report is built from
    // the turbine selected now; if the screen switches to another turbine while it is being made, it stops instead
    // of mixing two turbines' findings and photos.
    let sameTurbine = () => true;
    if (!rgIsPlatformOrg()) {
      await activateOrgTurbine(sel.turbine.id);
      const key = String(sel.turbine.id);
      if (ORG_INSP.activeId !== key) throw new Error('the inspection data for this turbine could not be loaded. Try again.');
      const ticket = ORG_INSP.ticket;
      sameTurbine = () => ORG_INSP.ticket === ticket && ORG_INSP.activeId === key;
    }
    const checkTurbine = () => {
      if (!sameTurbine()) throw new Error('another turbine was selected while the report was being made. Download it again.');
    };
    const coverExtras = await rgCoverExtras(sel.turbine);
    checkTurbine();
    const rows = rgFindings(sel);
    const g97 = isG97Turbine(sel.turbine);
    const multi = sel.blades.length > 1;

    /* Group by blade, side and station. */
    const bySide = {};   // `${blade}|${side}` -> Map(station index -> findings)
    sel.blades.forEach(b => sel.sides.forEach(s => { bySide[`${b}|${s}`] = new Map(); }));
    rows.forEach(r => {
      const m = bySide[`${r.blade}|${r.surface}`];
      if (!m) return;
      if (!m.has(r.index)) m.set(r.index, []);
      m.get(r.index).push(r);
    });
    const stationCount = Object.values(bySide).reduce((n, m) => n + m.size, 0);

    await rgCanvasFont();   // photo labels are drawn in Roboto Bold
    /* Load station photos a few at a time (RG_PHOTO_POOL). Each is stored by its station key, and the PDF is laid out
       from those keys in blade / side / station order below, so the order on paper does not depend on which photo
       arrives first. */
    const art = {};      // `${blade}-${side}-${index}` -> rendered station
    if (g97) {
      const jobs = [];
      for (const b of sel.blades) {
        for (const side of sel.sides) {
          for (const [index, list] of [...bySide[`${b}|${side}`].entries()].sort((x, y) => x[0] - y[0])) {
            jobs.push({ b, side, index, list });
          }
        }
      }
      let done = 0;
      let next = 0;
      const worker = async () => {
        while (next < jobs.length) {
          const { b, side, index, list } = jobs[next++];
          done += 1;
          progress(`Loading photos ${done}/${stationCount}…`);
          try {
            const photo = await rgStationPhoto(b, side, index);
            if (!sameTurbine()) photo?.bmp.close?.();
            checkTurbine();
            if (!photo) continue;
            STATION_ASPECT[`${b}-${side}-${index}`] = photo.bmp.width / photo.bmp.height;
            const boxes = (STATION_BOXES.byKey[`${b}-${side}-${index}`] || []).filter(x => Array.isArray(x.bbox_norm));
            art[`${b}-${side}-${index}`] = rgRenderStation(photo, boxes, list, findingsForStation(b, side, index));
            photo.bmp.close?.();
          } catch (err) {
            next = jobs.length;   // stop the other workers too, as the one-at-a-time loop did
            throw err;
          }
        }
      };
      // Wait for every worker to stop (none is left writing into art / STATION_ASPECT), then report the first error.
      const ends = await Promise.allSettled(Array.from({ length: Math.min(RG_PHOTO_POOL, jobs.length) }, worker));
      const failed = ends.find(e => e.status === 'rejected');
      if (failed) throw failed.reason;
    }

    progress('Building PDF…');
    const { jsPDF } = window.jspdf;
    const doc = new jsPDF({ unit: 'pt', format: 'a4', compress: true });
    await rgUseFonts(doc);
    const L = new RGLayout(doc);
    const logo = await rgLogo();
    checkTurbine();   // the pages below read the active turbine's inspection (date, report number)

    /* Page 2: inspection details + summary */
    rgDetailsPage(L, sel, rows, stationCount);
    /* Page 3: table of contents (filled at the end) */
    L.newPage();
    const tocPage = L.page();
    /* Scope + classification */
    L.newPage();
    rgScopeAndClassification(L, sel, rows);

    /* Findings: one numbered section per selected blade (3., 4., …), each split by side. */
    sel.blades.forEach((b, bi) => {
      const sectionNo = 3 + bi;
      const bladeSel = rgBladeSel(sel, b);
      L.heading(`${sectionNo}.`, `${bladeDisplayName(b, sel.turbine)} – Inspection Findings`, 1, { newPage: true });
      sel.sides.forEach((side, i) => {
        const sideRows = rows.filter(r => r.blade === b && r.surface === side);
        L.heading(`${sectionNo}.${i + 1}`, `${SIDE_NAME[side] || side} – Station-by-Station Findings`, 2, { newPage: i > 0 });
        if (!sideRows.length) {
          L.paragraph(`No findings on the ${(SIDE_NAME[side] || side).toLowerCase()}${multi ? ` of ${bladeDisplayName(b, sel.turbine)}` : ''} match the selected categories and defect classes.`, { italic: true });
          return;
        }
        if (g97) {
          [...bySide[`${b}|${side}`].entries()].sort((x, y) => x[0] - y[0]).forEach(([index, list]) => {
            rgStationBlock(L, bladeSel, side, index, list, art[`${b}-${side}-${index}`] || null);
          });
        }
        rgConsolidatedTable(L, bladeSel, side, sideRows);
      });
    });

    rgOverall(L, sel, rows, 3 + sel.blades.length);
    rgTocPage(doc, L.toc, tocPage);

    const generatedPages = doc.internal.getNumberOfPages();
    rgStampPages(doc, logo, generatedPages + rgCoverPages());

    progress('Adding cover page…');
    const generated = doc.output('arraybuffer');
    let bytes = generated;
    try {
      const { PDFDocument } = await rgLoadScript(RG.PDFLIB_URLS);
      // Every organization, REUDE included: the REUDE template cover with this report's number, page count and
      // dates written in (the old static Gamesa page 1 carried "Page 1 of 61" and a fixed June date).
      const masterRes = await fetch(encodeURI(RG.COVER_URL));
      if (!masterRes.ok) throw new Error('Cover page HTTP ' + masterRes.status);
      const master = await PDFDocument.load(await masterRes.arrayBuffer());
      const gen = await PDFDocument.load(generated);
      const out = await PDFDocument.create();
      const [cover] = await out.copyPages(master, [0]);
      out.addPage(cover);
      (await out.copyPages(gen, gen.getPageIndices())).forEach(p => out.addPage(p));
      await rgFillCover(out, out.getPage(0), { reportNo: rgReportNo(), totalPages: out.getPageCount(), ...coverExtras });
      out.setTitle(`Inspection Report ${rgReportNo()} – ${rgBladesLabel(sel)}`);
      out.setAuthor('REUDE Technologies – CompliQ');
      bytes = await out.save();
    } catch (err) {
      console.warn('Cover page could not be added:', err);
      showToast('Cover page could not be added; downloading the generated pages only.', 'error');
    }

    checkTurbine();
    const serials = sel.blades.map(b => String(bladeSerial(b, sel.turbine) || b).replace(/[^\w-]+/g, '_'));
    const bladePart = multi ? `_Blades${serials.join('-')}` : `_Blade${serials[0]}`;
    const filename = inspectionReportDownloadName().replace(/\.pdf$/i, `${bladePart}_${sel.sides.join('-')}.pdf`);
    const href = URL.createObjectURL(new Blob([bytes], { type: 'application/pdf' }));
    const a = document.createElement('a');
    a.href = href;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(href), 4000);
    showToast(`Report generated: ${rows.length} finding(s), ${generatedPages + rgCoverPages()} pages`, 'success');
  } catch (err) {
    console.error(err);
    showToast('Could not generate the report: ' + (err?.message || err), 'error');
  } finally {
    RG_BUSY = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = btnText || 'Download report';
    }
  }
}
