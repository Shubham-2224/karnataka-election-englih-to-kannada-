"""
Voter roll extractor - word based, built for speed.

How a page is read
------------------
1. TEXT LAYER FIRST. If the PDF page carries real text (digital PDF or a
   searchable scan) the words are taken straight from it. No rendering and no
   OCR - a page takes a few milliseconds.
2. ONE OCR PASS PER PAGE otherwise. The page is rendered once, at the
   resolution of the scan that is embedded in it (never up-sampled to a huge
   bitmap), and Tesseract reads the whole page in a single call. The result is
   the same kind of word list a text layer gives.
3. Words are dropped into the grid cells, grouped into lines and every field
   is located by its LABEL ("Name :", "Father's Name:", "House Number :",
   "Age :", "Gender :"). Names that wrap onto a second line are joined.
   Drawn template boxes are optional and only used as a fallback.
4. Only a cell that is still missing a field is OCR'd again on its own
   (enlarged crop), so the slow path is paid just where it is needed.
5. Kannada columns are produced once per unique word. The look-ups start
   while the pages are still being read, so they add almost no waiting time.

Pages are OCR'd in parallel (Tesseract runs as separate processes, driven by
threads), so there is no multiprocessing start-up cost and no pickling.
"""

import bisect
import difflib
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

# One Tesseract thread per process: we parallelise across pages instead.
os.environ.setdefault('OMP_THREAD_LIMIT', '1')

try:  # Windows consoles: never crash on a Kannada print
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
except Exception:
    pass

import fitz  # PyMuPDF
import pytesseract
from PIL import Image

from translit_helper import TranslitHelper


# --------------------------------------------------------------------------
# Tesseract location
# --------------------------------------------------------------------------
def _configure_tesseract():
    cmd = os.getenv('TESSERACT_CMD')
    if cmd:
        pytesseract.pytesseract.tesseract_cmd = cmd
        return
    if os.name == 'nt':
        candidates = [r'C:\Program Files\Tesseract-OCR\tesseract.exe',
                      r'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',
                      r'C:\Tesseract-OCR\tesseract.exe']
    else:
        candidates = ['/usr/bin/tesseract', '/usr/local/bin/tesseract', '/bin/tesseract']
    for path in candidates:
        if os.path.exists(path):
            pytesseract.pytesseract.tesseract_cmd = path
            return


_configure_tesseract()

OCR_LANG = os.getenv('OCR_LANG', 'eng')
VERBOSE = os.getenv('EXTRACTOR_VERBOSE', 'false').lower() == 'true'
# Text lines whose OCR confidence is below this are read again, enlarged
REREAD_CONFIDENCE = float(os.getenv('REREAD_CONFIDENCE', '86'))


def _log(msg):
    if VERBOSE:
        print(msg)


def get_worker_count():
    """Parallel OCR jobs. Defaults to every CPU core; override with OCR_WORKERS."""
    try:
        configured = int(os.getenv('OCR_WORKERS', '0'))
    except ValueError:
        configured = 0
    return max(1, configured or (os.cpu_count() or 4))


# --------------------------------------------------------------------------
# Patterns
# --------------------------------------------------------------------------
EPIC_RE = re.compile(r'[A-Z]{3}[0-9]{7}')
EPIC_FULL_RE = re.compile(r'^[A-Z]{3}[0-9]{7}$')

_SEP = r'[\s:;=\-\u2013\u2014.|,]*'
NAME_RE = re.compile(r'^name\b' + _SEP + r'(.*)$', re.I)
REL_RE = re.compile(r"^(father|husband|mother|others?|wife|guardian)\s*'?\s*s?\b\s*(?:name\b)?" + _SEP + r'(.*)$', re.I)
REL_TAIL_RE = re.compile(r"^'?s\s+name\b" + _SEP + r'(.*)$', re.I)        # label start lost: "'s Name: X"
HOUSE_RE = re.compile(r'^(?:house|h)\s*\.?\s*(?:number|num|no)\b\.?' + _SEP + r'(.*)$', re.I)
AGE_RE = re.compile(r'\bage\b\W{0,4}([0-9OoIlSsBZ|]{1,3})(?![A-Za-z0-9])', re.I)
AGE_BEFORE_GENDER_RE = re.compile(r'(\d{2,3})\W{0,4}(?:gender|sex)\b', re.I)
GENDER_RE = re.compile(r'\b(?:gender|[gc]end[ae]r|sex)\b\W{0,4}([A-Za-z]+(?:\s+[A-Za-z]+)?)', re.I)
ANY_LABEL_RE = re.compile(r'\b(?:name|age|gender|house)\b', re.I)

PHOTO_TOKENS = {'photo', 'phot0', 'pholo', 'available', 'availabe', 'avaiable', 'avallable', 'not'}
WATERMARK_TOKENS = {'ELECTION', 'COMMISSION', 'ELECTORAL'}
OCR_DIGIT_FIX = str.maketrans('OoIl|SsBZ', '001115582')
EPIC_LETTER_FIX = str.maketrans('0125868', 'OIZSBGB')
EPIC_DIGIT_FIX = str.maketrans('OQDILZSGBT', '0001125687')
HOUSE_MISREADS = {'RIOT': 'PLOT', 'PIOT': 'PLOT', 'PLDT': 'PLOT', 'FLOT': 'PLOT',
                  'FIAT': 'FLAT', 'ELAT': 'FLAT', '8LOCK': 'BLOCK', 'BLOK': 'BLOCK',
                  'ROON': 'ROOM', 'RDOM': 'ROOM', 'SECTDR': 'SECTOR'}

# Lift a faint grey watermark to white before OCR; real ink is far darker.
_LIGHTEN_LUT = [v if v < 200 else 255 for v in range(256)]


# --------------------------------------------------------------------------
# Words: text layer or OCR
# --------------------------------------------------------------------------
# A word is a tuple (x0, y0, x1, y1, text, conf) in PDF points. conf is 0-100.

def _text_layer_words(page):
    words = []
    for w in page.get_text('words'):
        text = w[4].strip()
        if text:
            words.append((w[0], w[1], w[2], w[3], text, 100.0))
    return words


def _text_layer_usable(words):
    """Trust the text layer only if it really contains voter data."""
    if len(words) < 12:
        return False
    joined = ' '.join(w[4] for w in words)
    if EPIC_RE.search(joined.upper()):
        return True
    return len(ANY_LABEL_RE.findall(joined)) >= 4


def _choose_zoom(page, mode):
    """
    Render scale for OCR. A scanned page is rendered at the resolution of its
    embedded scan: anything higher only interpolates pixels and makes OCR
    slower without adding information.
    """
    page_w, page_h = page.rect.width, page.rect.height
    zoom = None
    try:
        images = page.get_images(full=True)
        if images:
            img_w, img_h = max(((i[2], i[3]) for i in images), key=lambda s: s[0] * s[1])
            if img_h and page_h and abs((img_w / img_h) - (page_w / page_h)) < 0.08:
                zoom = img_w / page_w                       # full-page scan
    except Exception:
        pass
    if zoom is None:
        zoom = 300 / 72.0                                   # vector page without text
    max_px = 3200 if mode == 'fast' else 4200
    min_px = 1700
    width_px = page_w * zoom
    if width_px > max_px:
        zoom = max_px / page_w
    elif width_px < min_px:
        zoom = min_px / page_w
    return zoom


def _render_page(page, mode):
    """Render a page to a greyscale PIL image. MAIN THREAD ONLY (MuPDF is not thread safe)."""
    zoom = _choose_zoom(page, mode)
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY, alpha=False)
    img = Image.frombytes('L', (pix.width, pix.height), pix.samples)
    return img.point(_LIGHTEN_LUT), zoom


def _ocr_words(img, zoom, psm=11, origin=(0.0, 0.0), extra=''):
    """Run Tesseract once on an image and return words in PDF coordinates."""
    img.format = 'BMP'  # uncompressed hand-off to Tesseract (faster than PNG)
    data = pytesseract.image_to_data(img, lang=OCR_LANG, config=f'--psm {psm} {extra}'.strip(),
                                     output_type=pytesseract.Output.DICT)
    ox, oy = origin
    words = []
    for i, raw in enumerate(data['text']):
        text = str(raw).strip()
        if not text:
            continue
        try:
            conf = float(data['conf'][i])
        except (TypeError, ValueError):
            conf = 0.0
        if conf < 0:
            continue
        if not re.search(r'[A-Za-z0-9\u0900-\u097F:]', text):
            continue                                        # border / speckle noise
        left, top = data['left'][i], data['top'][i]
        words.append((ox + left / zoom, oy + top / zoom,
                      ox + (left + data['width'][i]) / zoom, oy + (top + data['height'][i]) / zoom,
                      text, conf))
    return words


# --------------------------------------------------------------------------
# Grid
# --------------------------------------------------------------------------
def _build_grid(config):
    grid = config.get('grid') or {}
    rows = max(1, int(grid.get('rows', 1) or 1))
    cols = max(1, int(grid.get('columns', 1) or 1))
    x, y = float(grid.get('x', 0) or 0), float(grid.get('y', 0) or 0)
    width, height = float(grid.get('width', 0) or 0), float(grid.get('height', 0) or 0)

    def bounds(positions, count, start, size):
        if isinstance(positions, list) and len(positions) == count + 1:
            vals = [float(p) for p in positions]
            if all(b > a for a, b in zip(vals, vals[1:])):
                return vals
        return [start + i * size / count for i in range(count + 1)]

    return bounds(grid.get('colPositions'), cols, x, width), bounds(grid.get('rowPositions'), rows, y, height)


def _detect_row_shift(words, col_bounds, row_bounds):
    """
    The grid is drawn once but pages (or the drawing itself) can sit a little
    higher or lower than the text. Find the vertical shift that makes the rows
    fit this page. Returns 0 when the grid already fits.

    Two signals are used:
      - anchors: every voter box has one EPIC number and one "Name" label, and
        they must land in the SAME row (in the order this roll prints them)
      - cuts: no line of text should be sliced by a row boundary
    """
    if len(row_bounds) < 3:
        return 0.0
    pitch = (row_bounds[-1] - row_bounds[0]) / (len(row_bounds) - 1)
    lo, hi = row_bounds[0] - pitch / 2, row_bounds[-1] + pitch / 2
    inside = [w for w in words
              if col_bounds[0] <= (w[0] + w[2]) / 2 <= col_bounds[-1] and lo <= (w[1] + w[3]) / 2 <= hi
              and (w[3] - w[1]) < pitch / 2]
    if len(inside) < 10:
        return 0.0
    spans = [(w[1], w[3]) for w in inside]

    def row_of(y, dy):
        return bisect.bisect_right(row_bounds, y - dy) - 1

    def cut_count(dy):
        n = 0
        for y0, y1 in spans:
            idx = bisect.bisect_left(row_bounds, y0 + 1.0 - dy)
            if idx < len(row_bounds) and row_bounds[idx] + dy < y1 - 1.0:
                n += 1
        return n

    # Anchors per column: each voter is an EPIC number, a "Name" label line and
    # an Age/Gender line. All three must fall into the same row.
    n_cols = len(col_bounds) - 1
    by_col = {}
    for w in inside:
        c = bisect.bisect_right(col_bounds, (w[0] + w[2]) / 2) - 1
        if 0 <= c < n_cols:
            by_col.setdefault(c, []).append(w)
    col_anchors, directions = [], []
    for col_words in by_col.values():
        epics = sorted((w[1] + w[3]) / 2 for w in col_words
                       if EPIC_RE.search(re.sub(r'[^A-Z0-9]', '', w[4].upper())))
        lines = _group_lines(col_words)
        names = sorted(line['cy'] for line in lines if NAME_RE.match(_normalise_line(line['text'])))
        ages = sorted(line['cy'] for line in lines if _parse_age(line['text']) or GENDER_RE.search(line['text']))
        if epics and names:
            col_anchors.append((epics, names, ages))
            for e in epics:
                nearest = min(names, key=lambda n: abs(n - e))
                directions.append(1 if nearest > e else -1)

    blocks = []                                             # (top y, bottom y) of each voter's anchors
    if directions:
        below = sum(directions) >= 0                      # this roll prints the Name label below the EPIC
        for epics, names, ages in col_anchors:
            for i, e in enumerate(epics):
                partner = [n for n in names if (n > e if below else n < e)]
                if not partner:
                    continue
                n = min(partner) if below else max(partner)
                ys = [e, n]
                limit = epics[i + 1] if below and i + 1 < len(epics) else float('inf')
                later = [a for a in ages if max(e, n) < a < limit]
                if later:
                    ys.append(min(later))
                blocks.append((min(ys), max(ys)))

    def anchor_score(dy):
        return sum(1 for top, bottom in blocks if row_of(top, dy) == row_of(bottom, dy) >= 0)

    base_score, base_cuts = anchor_score(0.0), cut_count(0.0)
    if base_score >= len(blocks) and base_cuts < 3:
        return 0.0                                          # grid already fits

    candidates = [0.0]
    for k in range(1, int(pitch * 0.5 / 2) + 1):
        candidates += [2.0 * k, -2.0 * k]
    scored = {dy: (anchor_score(dy), -cut_count(dy)) for dy in candidates}
    best = max(scored.values())
    if best <= (base_score, -base_cuts):
        return 0.0

    # Take the run of equally good shifts closest to zero and use its middle, so
    # row boundaries sit in the white gap between two voters, not against text.
    winners = sorted(dy for dy, s in scored.items() if s == best)
    runs, run = [], [winners[0]]
    for dy in winners[1:]:
        if dy - run[-1] <= 2.0:
            run.append(dy)
        else:
            runs.append(run)
            run = [dy]
    runs.append(run)
    nearest = min(runs, key=lambda r: min(abs(v) for v in r))
    return nearest[len(nearest) // 2]


# --------------------------------------------------------------------------
# Cell parsing
# --------------------------------------------------------------------------
def _group_lines(words):
    """Cluster words into text lines (top to bottom, each line left to right)."""
    lines = []
    for w in sorted(words, key=lambda w: (w[1] + w[3]) / 2):
        cy, h = (w[1] + w[3]) / 2, w[3] - w[1]
        if lines and abs(cy - lines[-1]['cy']) < max(3.0, 0.55 * lines[-1]['h']):
            line = lines[-1]
            line['words'].append(w)
            line['cy'] += (cy - line['cy']) / len(line['words'])
            line['h'] = max(line['h'], h)
        else:
            lines.append({'cy': cy, 'h': h, 'words': [w]})
    out = []
    for line in lines:
        ws = sorted(line['words'], key=lambda w: w[0])
        out.append({'text': ' '.join(w[4] for w in ws), 'x0': ws[0][0], 'cy': line['cy'],
                    'conf': _line_conf(ws), 'words': ws})
    return out


def _line_conf(words):
    confs = [w[5] for w in words if re.search(r'[A-Za-z0-9]', w[4])]
    return min(confs) if confs else 100.0


def _fix_bar_letters(text):
    """
    A thin sans-serif capital I is often read as | ! ] [ or 1. Inside a word
    those can only be a letter, so put the letter back.
    """
    def fix(match):
        word = match.group(0)
        if not re.search(r'[|!\]\[1]', word) or len(re.findall(r'[A-Za-z]', word)) < 2:
            return word
        upper = sum(c.isupper() for c in word) >= sum(c.islower() for c in word)
        word = re.sub(r'[|!\]\[]+(?=[Ii])|(?<=[Ii])[|!\]\[]+', '', word)   # "J!I" / "I|" is one letter read twice
        word = re.sub(r'([|!\]\[])[|!\]\[]+', r'\1', word)
        word = re.sub(r'[!\]\[]', 'I' if upper else 'i', word)
        word = re.sub(r'\|', 'I' if upper else 'l', word)
        return re.sub(r'(?<=[A-Za-z])1(?=[A-Za-z]|$)', 'I' if upper else 'l', word)
    return re.sub(r'[A-Za-z|!\]\[1]+', fix, text)


def _normalise_line(text):
    text = text.replace('\u2019', "'").replace('\u2018', "'").replace('`', "'")
    return re.sub(r"^[^A-Za-z0-9\u0900-\u097F']+", '', text).strip()


def _fuzzy_first_word(text, targets, cutoff):
    m = re.match(r"([A-Za-z]+)", text)
    if not m:
        return None, None
    word = m.group(1).lower()
    best = difflib.get_close_matches(word, targets, n=1, cutoff=cutoff)
    return (best[0], text[m.end():]) if best else (None, None)


def _classify_line(text):
    """Return (kind, value, extra). kind: name / relative / house / None."""
    t = _normalise_line(text)
    if not t:
        return None, '', ''

    m = REL_RE.match(t)
    if m:
        return 'relative', m.group(2), m.group(1)
    m = REL_TAIL_RE.match(t)
    if m:
        return 'relative', m.group(1), ''
    m = NAME_RE.match(t)
    if m:
        return 'name', m.group(1), ''
    m = HOUSE_RE.match(t)
    if m:
        return 'house', m.group(1), ''

    # OCR-damaged labels ("Falher's Name:", "Fusband's Name", "Nane :", "Hause Number")
    label, rest = _fuzzy_first_word(t, ['father', 'husband', 'mother', 'fathers', 'husbands', 'mothers'], 0.75)
    if label:
        m = re.match(r"\s*'?\s*s?\s*(?:[A-Za-z]{3,5}\b)?\s*[:;=]" + _SEP + r'(.*)$', rest)
        if m:
            return 'relative', m.group(1), label.rstrip('s')
    label, rest = _fuzzy_first_word(t, ['name'], 0.74)
    if label:
        m = re.match(r'\s*[:;=]' + _SEP + r'(.*)$', rest)      # needs a separator: "Nana Patil" is a name
        if m:
            return 'name', m.group(1), ''
    label, rest = _fuzzy_first_word(t, ['house'], 0.74)
    if label:
        m = re.match(r'\s*(?:n\w{1,6})\b\.?' + _SEP + r'(.*)$', rest, re.I)
        if m:
            return 'house', m.group(1), ''
    return None, '', ''


def _clean_house(value, from_ocr):
    """House number: keep it as printed (alphanumeric, '/', '-', Devanagari)."""
    if not value:
        return ''
    value = TranslitHelper.normalize_digits(value)
    value = re.split(r'[\s,]*\b(?:Photo|Available|Age|Gender)\b', value, flags=re.I)[0]
    value = re.sub(r'[^A-Za-z0-9\s/\-.,#()\u0900-\u097F]', ' ', value)
    value = ' '.join(value.split()).strip(' :-.|,#')
    if from_ocr:
        for wrong, right in HOUSE_MISREADS.items():
            value = re.sub(rf'\b{wrong}\b', right, value, flags=re.I)
        # tightly printed "GALLI NO" / "LANE NO" is often read as one word
        value = re.sub(r'\b(galli|gali|lane|plot|flat|room|block|sector|ward|line)(no)\b', r'\1 \2',
                       value, flags=re.I)
    has_digit = any(c.isdigit() for c in value)
    letters = sum(1 for c in value if c.isalpha())
    return value if (has_digit or letters >= 3) else ''


def _parse_age(text):
    m = AGE_RE.search(text)
    candidates = []
    if m:
        candidates.append(m.group(1).translate(OCR_DIGIT_FIX))
    m = AGE_BEFORE_GENDER_RE.search(text)
    if m:
        candidates.append(m.group(1))
    for c in candidates:
        if c.isdigit() and 18 <= int(c) <= 120:
            return str(int(c))
    return ''


def _find_epic(words, cell):
    """
    Find the EPIC number among a cell's words.
    Returns (epic, confidence 0-1, word indexes to drop from the text).
    """
    cx0, cy0, cx1, cy1 = cell
    exp_x, exp_y = cx0 + (cx1 - cx0) * 0.78, cy0 + (cy1 - cy0) * 0.12
    best = None

    def offer(epic, conf, idxs, w):
        nonlocal best
        dist = abs((w[0] + w[2]) / 2 - exp_x) + abs((w[1] + w[3]) / 2 - exp_y)
        key = (-conf, dist)
        if best is None or key < best[0]:
            best = (key, epic, conf, idxs)

    cleaned = [re.sub(r'[^A-Z0-9]', '', w[4].upper()) for w in words]
    for i, (w, c) in enumerate(zip(words, cleaned)):
        if not c:
            continue
        m = EPIC_RE.findall(c)
        if m:
            offer(m[-1], max(0.5, w[5] / 100.0), [i], w)
            continue
        # "UZZ 8568321" split into two words on the same line
        if i + 1 < len(words) and re.fullmatch(r'[A-Z]{3}', c) and re.fullmatch(r'[0-9]{7}', cleaned[i + 1]):
            n = words[i + 1]
            if abs((w[1] + w[3]) - (n[1] + n[3])) / 2 < (w[3] - w[1]):
                offer(c + cleaned[i + 1], max(0.5, min(w[5], n[5]) / 100.0), [i, i + 1], w)
                continue
        # Right length, a character or two misread (O/0, B/8, I/1 ...)
        if len(c) == 10:
            prefix, suffix = c[:3], c[3:]
            if sum(ch.isalpha() for ch in prefix) >= 2 and sum(ch.isdigit() for ch in suffix) >= 5:
                fixed = prefix.translate(EPIC_LETTER_FIX) + suffix.translate(EPIC_DIGIT_FIX)
                if EPIC_FULL_RE.match(fixed):
                    offer(fixed, min(0.6, w[5] / 100.0), [i], w)
    if best is None:
        return '', 0.0, []
    return best[1], best[2], best[3]


def _find_serial(words, cell, name_line_y):
    """
    The voter's serial number as printed in the roll: the number in the box at
    the top-left of the cell, above the "Name" line.
    """
    cx0, cy0, cx1, cy1 = cell
    limit_y = (name_line_y - 4) if name_line_y is not None else cy0 + (cy1 - cy0) * 0.25
    limit_x = cx0 + (cx1 - cx0) * 0.62
    best = None
    for w in words:
        if (w[1] + w[3]) / 2 >= limit_y or (w[0] + w[2]) / 2 >= limit_x:
            continue
        token = TranslitHelper.normalize_digits(w[4]).strip('[](){}|.,:;_-— ')
        if re.fullmatch(r'\d{1,5}', token) and int(token) > 0:
            if best is None or w[5] > best[1]:
                best = (str(int(token)), w[5])
    return best[0] if best else ''


def _reocr_serial(img, zoom, cell, fields_cfg, scale):
    """Read just the serial-number box again, enlarged, digits only."""
    try:
        box = fields_cfg.get('serialNo')
        if isinstance(box, dict) and box.get('width', 0) > 5:
            rect = _field_box_rect(box, cell, scale[0], scale[1], pad=0)
        else:
            w, h = cell[2] - cell[0], cell[3] - cell[1]
            rect = (cell[0] + w * 0.03, cell[1] + h * 0.045, cell[0] + w * 0.38, cell[1] + h * 0.17)
        crop, _ = _crop(img, zoom, rect, 3)
        if crop is None:
            return ''
        crop.format = 'BMP'
        for psm in (7, 8):
            raw = pytesseract.image_to_string(crop, lang=OCR_LANG,
                                              config=f'--psm {psm} -c tessedit_char_whitelist=0123456789')
            digits = re.sub(r'\D', '', raw)
            if 1 <= len(digits) <= 5 and int(digits) > 0:
                return str(int(digits))
    except Exception as e:
        _log(f'      serial re-OCR failed: {e}')
    return ''


def _repair_serials(records):
    """
    Serial numbers run upwards through the roll, so neighbours can confirm or
    restore one that was not read:
      - a number sitting between N and N+2 must be N+1
      - a gap of k unread numbers between N and N+k+1 is filled in order
    Real gaps in the roll (deleted voters) are left exactly as printed.
    records must be in reading order. Returns how many values were inferred.
    """
    values = []
    for rec in records:
        s = str(rec.get('serialNo') or '')
        values.append(int(s) if s.isdigit() else None)
    n, inferred = len(values), set()

    for i in range(1, n - 1):                       # misread between two good neighbours
        a, b = values[i - 1], values[i + 1]
        if a is not None and b is not None and b - a == 2 and values[i] != a + 1:
            values[i] = a + 1
            inferred.add(i)

    i = 0
    while i < n:                                    # runs of unread numbers
        if values[i] is not None:
            i += 1
            continue
        j = i
        while j < n and values[j] is None:
            j += 1
        before = values[i - 1] if i > 0 else None
        after = values[j] if j < n else None
        if before is not None and after is not None:
            if after - before == j - i + 1:
                for k in range(i, j):
                    values[k] = before + (k - i + 1)
                    inferred.add(k)
        elif before is not None and i >= 2 and values[i - 2] == before - 1:
            for k in range(i, j):                   # end of the roll, numbering was consecutive
                values[k] = before + (k - i + 1)
                inferred.add(k)
        elif after is not None and j + 1 < n and values[j + 1] == after + 1 and after - (j - i) >= 1:
            for k in range(i, j):                   # start of the roll
                values[k] = after - (j - k)
                inferred.add(k)
        i = j

    for idx, rec in enumerate(records):
        rec['serialNo'] = str(values[idx]) if values[idx] is not None else ''
        rec.setdefault('metadata', {})['serial_inferred'] = idx in inferred
    return len(inferred)


def _words_in_box(words, rect):
    x0, y0, x1, y1 = rect
    inside = [w for w in words if x0 <= (w[0] + w[2]) / 2 <= x1 and y0 <= (w[1] + w[3]) / 2 <= y1]
    return ' '.join(line['text'] for line in _group_lines(inside))


def _field_box_rect(box, cell, scale_x, scale_y, pad=3.0):
    return (cell[0] + box.get('x', 0) * scale_x - pad, cell[1] + box.get('y', 0) * scale_y - pad,
            cell[0] + (box.get('x', 0) + box.get('width', 0)) * scale_x + pad,
            cell[1] + (box.get('y', 0) + box.get('height', 0)) * scale_y + pad)


def _filter_cell_words(words, cell, fields_cfg, scale, from_ocr):
    """Drop the photo placeholder, watermark words and OCR speckle from a cell."""
    cx0, cy0, cx1, cy1 = cell
    cw = cx1 - cx0
    photo_rect = None
    if fields_cfg.get('photo'):
        photo_rect = _field_box_rect(fields_cfg['photo'], cell, scale[0], scale[1], pad=0)

    kept = []
    for w in words:
        mx, my = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
        token = re.sub(r'[^a-z0-9]', '', w[4].lower())
        if token in PHOTO_TOKENS and mx > cx0 + cw * 0.55:
            continue                                        # "Photo Available" placeholder
        if photo_rect and photo_rect[0] <= mx <= photo_rect[2] and photo_rect[1] <= my <= photo_rect[3] \
                and not EPIC_RE.search(w[4].upper()):
            continue
        if w[4].upper() in WATERMARK_TOKENS:
            continue
        if from_ocr and w[5] < 25 and len(token) <= 2:
            continue                                        # low-confidence speckle
        kept.append(w)
    return kept


def _parse_cell(kept, cell, fields_cfg, scale, from_ocr):
    """
    Turn the (filtered) words of one grid cell into voter fields.
    Returns None for an empty cell, else a dict of fields (missing ones are '').
    """
    cw = cell[2] - cell[0]
    if sum(1 for w in kept if re.search(r'[A-Za-z\u0900-\u097F]{2,}', w[4])) < 2:
        return None                                         # empty cell

    epic, epic_conf, epic_idx = _find_epic(kept, cell)
    text_words = [w for i, w in enumerate(kept) if i not in set(epic_idx)]
    lines = _group_lines(text_words)

    out = {'voterID': epic, 'epic_conf': epic_conf, 'name': '', 'relativeName': '', 'relationType': '',
           'houseNo': '', 'age': '', 'gender': '', 'text_conf': 100.0,
           'full_text': '\n'.join(line['text'] for line in lines)}
    parts = {'name': [], 'relative': [], 'house': []}
    current, label_x, confs = None, None, []
    seen = set()                                            # labels found in this cell
    name_line_y = None

    for line in lines:
        text = TranslitHelper.normalize_digits(line['text'])
        kind, value, extra = _classify_line(text)

        age = _parse_age(text)
        gender_m = GENDER_RE.search(text)
        if kind:
            seen.add(kind)
        if kind is None and (age or gender_m):
            seen.add('agegender')
            if age and not out['age']:
                out['age'] = age
            if gender_m and not out['gender']:
                out['gender'] = TranslitHelper.map_gender(gender_m.group(1))
            current = None
            continue

        if kind == 'name' and not parts['name']:
            parts['name'].append(value)
            name_line_y = line['cy']
            current, label_x = 'name', line['x0']
            confs.append(line['conf'])
        elif kind == 'relative' or (kind == 'name' and not parts['relative']):
            if not parts['relative']:
                parts['relative'].append(value)
                out['relationType'] = TranslitHelper.map_relation_type(extra)
                confs.append(line['conf'])
            current, label_x = 'relative', line['x0']
        elif kind == 'house':
            if not parts['house']:
                parts['house'].append(value)
            current, label_x = 'house', line['x0']
        elif current in ('name', 'relative'):
            # Wrapped name: same left margin as its label line, real letters only
            if abs(line['x0'] - label_x) <= cw * 0.12 and re.search(r'[A-Za-z]{2,}', text):
                parts[current].append(text)
                confs.append(line['conf'])
        elif current == 'house':
            # Address wrapped onto the next line ("... LANE NO-" / "11")
            if abs(line['x0'] - label_x) <= cw * 0.12 and re.search(r'[A-Za-z0-9]', text):
                parts['house'].append(text)

    out['serialNo'] = _find_serial(text_words, cell, name_line_y)
    out['houseNo'] = _clean_house(' '.join(parts['house']), from_ocr)
    name_raw, rel_raw = ' '.join(parts['name']), ' '.join(parts['relative'])
    if from_ocr:
        name_raw, rel_raw = _reconcile_names(_fix_bar_letters(name_raw), _fix_bar_letters(rel_raw))
    out['name'] = TranslitHelper.clean_person_name(name_raw)
    out['relativeName'] = TranslitHelper.clean_person_name(rel_raw)
    if confs:
        out['text_conf'] = min(confs)
    out['is_voter'] = bool(epic or seen & {'name', 'relative'})

    # Age / gender that sit on unusual lines
    if not out['age'] or not out['gender']:
        blob = TranslitHelper.normalize_digits(' '.join(line['text'] for line in lines))
        if not out['age']:
            out['age'] = _parse_age(blob)
        if not out['gender']:
            m = GENDER_RE.search(blob)
            if m:
                out['gender'] = TranslitHelper.map_gender(m.group(1))

    # Fallback: boxes the user drew on the template
    for key, box in fields_cfg.items():
        if not isinstance(box, dict) or key in ('photo', 'voterID'):
            continue
        low = key.lower()
        target = ('relativeName' if 'relative' in low else 'name' if 'name' in low else
                  'houseNo' if 'house' in low else 'age' if 'age' in low else
                  'gender' if 'gender' in low else None)
        if not target or out[target]:
            continue
        label_kind = {'name': 'name', 'relativeName': 'relative', 'houseNo': 'house'}.get(target)
        if label_kind in seen:
            continue    # label was read and its value is simply empty: a fixed box would grab the wrong line
        raw =_words_in_box(text_words, _field_box_rect(box, cell, scale[0], scale[1]))
        if not raw:
            continue
        if target == 'name':
            out['name'] = TranslitHelper.sanitize_name(raw)
        elif target == 'relativeName':
            rel = TranslitHelper.sanitize_name(raw, is_relative=True)
            out['relativeName'] = TranslitHelper.apply_name_matching_heuristic(rel, out['name'])
        elif target == 'houseNo':
            m = HOUSE_RE.match(_normalise_line(raw))
            out['houseNo'] = _clean_house(m.group(1) if m else raw, from_ocr)
        elif target == 'age':
            nums = [n for n in re.findall(r'\d{2,3}', TranslitHelper.normalize_digits(raw).translate(OCR_DIGIT_FIX))
                    if 18 <= int(n) <= 120]
            out['age'] = _parse_age(raw) or (nums[-1] if nums else '')
        elif target == 'gender':
            m = GENDER_RE.search(raw)
            out['gender'] = TranslitHelper.map_gender(m.group(1) if m else raw)
    return out


def _letters(word):
    return re.sub(r'[^a-z]', '', word.lower())


def _is_garbled(word):
    """An all-capitals word with a stray lowercase letter or symbol inside it is a misread."""
    core = word.strip(".,'-")
    uppers = sum(c.isupper() for c in core)
    lowers = sum(c.islower() for c in core)
    if uppers >= 3 and 1 <= lowers <= 2:
        return True
    return bool(re.search(r"[A-Za-z][^A-Za-z.'\-]+[A-Za-z]", core))


def _reconcile_names(name, relative):
    """
    The relative's name usually repeats words of the voter's name (surname,
    father's or husband's first name), so the two lines can correct each other:
      - a word that lost a thin 'I' ("VJAY" / "VIJAY") takes the complete spelling
      - a garbled word ("NATHAdJI") takes the clean reading of the same word
    Words that are simply spelled differently in the roll are left alone.
    """
    n_words, r_words = name.split(), relative.split()
    for i in range(len(n_words)):
        for j in range(len(r_words)):
            nw, rw = n_words[i], r_words[j]
            a, b = _letters(nw), _letters(rw)
            if a == b or len(a) < 3 or len(b) < 3:
                continue
            if a.replace('i', '') == b.replace('i', ''):
                best = nw if len(a) >= len(b) else rw
            elif a.replace('l', 'i') == b.replace('l', 'i') and a.count('ii') != b.count('ii'):
                best = nw if a.count('ii') < b.count('ii') else rw      # "Gavii" / "Gavli"
            elif _is_garbled(nw) != _is_garbled(rw) and \
                    difflib.SequenceMatcher(None, a, b).ratio() >= 0.75:
                best = rw if _is_garbled(nw) else nw
            else:
                continue
            n_words[i], r_words[j] = best, best
    return ' '.join(n_words), ' '.join(r_words)


def _tokens(words):
    return [w for w in sorted(words, key=lambda w: w[0]) if re.search(r'[A-Za-z0-9]', w[4])]


def _token_key(word):
    return _fix_bar_letters(word[4]).strip(':;.,')


def _read_lines_stacked(boxes, img, zoom, up):
    """
    Cut the given line boxes out of the page, enlarge them and OCR them all in
    ONE Tesseract call (stacked into a single image).
    Returns, per box, the words read (PDF coordinates) or None.
    """
    results = [None] * len(boxes)
    for start in range(0, len(boxes), 60):
        strips, y, gap, margin = [], 12, 26, 12
        for box in boxes[start:start + 60]:
            crop, origin = _crop(img, zoom, box, up)
            if crop is None:
                strips.append(None)
                continue
            strips.append((crop, origin, y))
            y += crop.height + gap
        valid = [s for s in strips if s]
        if not valid:
            continue
        canvas = Image.new('L', (max(s[0].width for s in valid) + 2 * margin, y + margin), 255)
        for crop, origin, top in valid:
            canvas.paste(crop, (margin, top))
        try:
            found = _ocr_words(canvas, 1.0, psm=6)
        except Exception as e:
            _log(f'      line re-OCR failed: {e}')
            continue
        scale = zoom * up
        for offset, strip in enumerate(strips):
            if not strip:
                continue
            crop, origin, top = strip
            words = [(origin[0] + (w[0] - margin) / scale, origin[1] + (w[1] - top) / scale,
                      origin[0] + (w[2] - margin) / scale, origin[1] + (w[3] - top) / scale, w[4], w[5])
                     for w in found if top - 4 <= (w[1] + w[3]) / 2 <= top + crop.height + 4]
            if words:
                results[start + offset] = sorted(words, key=lambda w: w[0])
    return results


def _vote(readings, first_is_confident=False):
    """
    Combine several readings of the same line (the first one is the original
    page reading). Word by word, the spelling most readings agree on wins;
    confidence only breaks ties.
    """
    token_lists = [_tokens(r) for r in readings]
    token_lists = [t for t in token_lists if t]
    if not token_lists:
        return None
    if len(token_lists) == 1:
        return token_lists[0]

    # Same characters, different spacing ("GALLINO 9" / "GALLI NO 9"): trust the spaces
    by_text = {}
    for t in token_lists:
        by_text.setdefault(''.join(_token_key(w) for w in t), []).append(t)
    majority = max(by_text.values(), key=len)
    if len(majority) >= 2 and len({len(t) for t in majority}) > 1:
        return max(majority, key=len)

    first = token_lists[0]
    if first_is_confident:
        # The page reading was good: other readings may correct a word, never remove one
        token_lists = [t for t in token_lists if len(t) == len(first)]
        if len(token_lists) == 1:
            return first

    counts = Counter(len(t) for t in token_lists)
    common_len, freq = counts.most_common(1)[0]
    same = [t for t in token_lists if len(t) == common_len]
    if freq == 1:
        return max(token_lists, key=_line_conf)             # nothing lines up: best overall reading

    chosen = []
    for position in range(common_len):
        candidates = [t[position] for t in same]
        votes = Counter(_token_key(c) for c in candidates)
        top = max(votes.values())
        finalists = [c for c in candidates if votes[_token_key(c)] == top]
        best = max(finalists, key=lambda c: c[5])
        if top >= 2:                                        # confirmed by a second reading
            best = best[:5] + (max(best[5], 85.0),)
        chosen.append(best)
    return chosen


def _refine_low_confidence_lines(cell_words, img, zoom, threshold=None, include=None):
    """
    Second look at text lines Tesseract was unsure about (or that `include`
    selects). Each such line is read again enlarged 2x; if that disagrees with
    the first reading it is read a third time at 3x and the readings vote.
    cell_words: {cell key: [words]} - updated in place. Returns lines re-read.
    """
    threshold = REREAD_CONFIDENCE if threshold is None else threshold
    jobs = []                                               # (cell key, line words, bbox)
    for key, words in cell_words.items():
        for line in _group_lines(words):
            if line['conf'] < threshold or (include and include(line)):
                ws = line['words']
                jobs.append((key, ws, (min(w[0] for w in ws) - 6, min(w[1] for w in ws) - 5,
                                       max(w[2] for w in ws) + 6, max(w[3] for w in ws) + 5)))
    if not jobs:
        return 0

    second = _read_lines_stacked([j[2] for j in jobs], img, zoom, 2)
    disputed = [i for i, (job, new) in enumerate(zip(jobs, second))
                if new and [_token_key(w) for w in _tokens(new)] != [_token_key(w) for w in _tokens(job[1])]]
    third = dict(zip(disputed, _read_lines_stacked([jobs[i][2] for i in disputed], img, zoom, 3))) if disputed else {}

    for i, (key, old_ws, box) in enumerate(jobs):
        readings = [r for r in (old_ws, second[i], third.get(i)) if r]
        if len(readings) < 2:
            continue
        chosen = _vote(readings, first_is_confident=_line_conf(old_ws) >= threshold)
        if not chosen:
            continue
        old_ids = {id(w) for w in old_ws}
        cell_words[key] = [w for w in cell_words[key] if id(w) not in old_ids] + list(chosen)
    return len(jobs)


def _missing(fields):
    return [k for k in ('voterID', 'name', 'relativeName', 'age', 'gender') if not fields.get(k)]


# --------------------------------------------------------------------------
# Targeted re-OCR of a single cell (only when something is missing)
# --------------------------------------------------------------------------
def _crop(img, zoom, rect, upscale):
    left = max(0, int(rect[0] * zoom))
    top = max(0, int(rect[1] * zoom))
    right = min(img.width, int(rect[2] * zoom) + 1)
    bottom = min(img.height, int(rect[3] * zoom) + 1)
    if right - left < 8 or bottom - top < 8:
        return None, (0, 0)
    crop = img.crop((left, top, right, bottom))
    if upscale != 1:
        crop = crop.resize((int(crop.width * upscale), int(crop.height * upscale)), Image.LANCZOS)
    return crop, (left / zoom, top / zoom)


def _reocr_cell(img, zoom, cell, fields_cfg, scale, fields):
    """Second look at one cell with an enlarged crop. Fills only what is missing."""
    try:
        crop, origin = _crop(img, zoom, (cell[0] + 2, cell[1] + 2, cell[2] - 2, cell[3] - 2), 2)
        if crop is not None:
            words = _ocr_words(crop, zoom * 2, psm=6, origin=origin)
            again = _parse_cell(_filter_cell_words(words, cell, fields_cfg, scale, True),
                                cell, fields_cfg, scale, True)
            if again:
                for key in ('name', 'relativeName', 'relationType', 'houseNo', 'age', 'gender'):
                    if not fields.get(key) and again.get(key):
                        fields[key] = again[key]
                if not fields.get('voterID') and again.get('voterID'):
                    fields['voterID'], fields['epic_conf'] = again['voterID'], again['epic_conf']
    except Exception as e:
        _log(f'      cell re-OCR failed: {e}')

    if not fields.get('voterID'):
        try:
            box = fields_cfg.get('voterID')
            if isinstance(box, dict) and box.get('width', 0) > 10:
                rect = _field_box_rect(box, cell, scale[0], scale[1], pad=4)
            else:
                rect = (cell[0] + (cell[2] - cell[0]) * 0.45, cell[1], cell[2], cell[1] + (cell[3] - cell[1]) * 0.28)
            crop, _ = _crop(img, zoom, rect, 3)
            if crop is not None:
                crop.format = 'BMP'
                for psm in (7, 6, 11):
                    raw = pytesseract.image_to_string(
                        crop, lang=OCR_LANG,
                        config=f'--psm {psm} -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789')
                    found = EPIC_RE.findall(re.sub(r'[^A-Z0-9]', '', raw.upper()))
                    if found:
                        fields['voterID'], fields['epic_conf'] = found[-1], 0.85
                        break
        except Exception as e:
            _log(f'      EPIC re-OCR failed: {e}')
    return fields


# --------------------------------------------------------------------------
# One page
# --------------------------------------------------------------------------
def _page_header_fields(words, config, grid_top):
    """Booth centre / address boxes drawn on the page header (one value per page)."""
    data = {}
    template = config.get('pageTemplate') or {}
    for key, box in template.items():
        if not isinstance(box, dict):
            continue
        rect = (box.get('x', 0), box.get('y', 0), box.get('x', 0) + box.get('width', 0),
                box.get('y', 0) + box.get('height', 0))
        data[key] = TranslitHelper.clean_booth_info(_words_in_box(words, rect))

    if not data.get('boothCenter') or not data.get('boothAddress'):
        header = '\n'.join(line['text'] for line in _group_lines([w for w in words if w[3] <= grid_top]))
        if header:
            if not data.get('boothCenter'):
                m = re.search(r'(?:Polling Station Name|Station Name)\s*[:\-]*\s*(.+)', header, re.I)
                if m and len(m.group(1).strip()) > 5:
                    data['boothCenter'] = TranslitHelper.clean_booth_info(m.group(1))
            if not data.get('boothAddress'):
                m = re.search(r'(?:Polling Station Address|Address of Polling Station)\s*[:\-]*\s*(.+)', header, re.I)
                if m and len(m.group(1).strip()) > 5:
                    data['boothAddress'] = TranslitHelper.clean_booth_info(m.group(1))
    return data


def _process_page(page_num, words, source, page_height, config, image_provider):
    """
    words -> voter records for one page.
    image_provider() returns (PIL image, zoom) for targeted re-OCR, or None.
    Safe to run in a worker thread when image_provider does not touch MuPDF.
    """
    from_ocr = source == 'ocr'
    mode = config.get('performanceMode', 'balanced')
    cell_template = config.get('cellTemplate') or {}
    fields_cfg = dict(cell_template.get('fields') or {})
    for legacy_key, key in (('voterIdBox', 'voterID'), ('photoBox', 'photo')):
        if cell_template.get(legacy_key) and key not in fields_cfg:
            fields_cfg[key] = cell_template[legacy_key]

    col_bounds, row_bounds = _build_grid(config)
    dy = _detect_row_shift(words, col_bounds, row_bounds)
    if dy:
        _log(f'   page {page_num + 1}: grid shifted {dy:+.0f}pt to fit the text')
    rows_y = [r + dy for r in row_bounds]
    ref_w, ref_h = col_bounds[1] - col_bounds[0], row_bounds[1] - row_bounds[0]

    skip_top = float(config.get('skipHeaderHeight', 0) or 0)
    skip_bottom = page_height - float(config.get('skipFooterHeight', 0) or 0)

    cells = {}
    n_rows, n_cols = len(rows_y) - 1, len(col_bounds) - 1
    for w in words:
        mx, my = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
        c = bisect.bisect_right(col_bounds, mx) - 1
        r = bisect.bisect_right(rows_y, my) - 1
        if 0 <= c < n_cols and 0 <= r < n_rows:
            cells.setdefault((r, c), []).append(w)

    page_data = {
        'prabhag': config.get('prabhag', ''), 'boothNo': config.get('boothNo', ''),
        'boothName': config.get('boothName', ''), 'boothNameKannada': config.get('boothNameKannada', ''),
    }
    page_data.update(_page_header_fields(words, config, row_bounds[0]))

    # Geometry + cleaned words of every cell that has text
    geometry, cell_words = {}, {}
    for (r, c), raw_words in cells.items():
        cell = (col_bounds[c], rows_y[r], col_bounds[c + 1], rows_y[r + 1])
        if cell[3] <= skip_top or cell[1] >= skip_bottom:
            continue
        scale = ((cell[2] - cell[0]) / ref_w if ref_w else 1.0, (cell[3] - cell[1]) / ref_h if ref_h else 1.0)
        geometry[(r, c)] = (cell, scale)
        cell_words[(r, c)] = _filter_cell_words(raw_words, cell, fields_cfg, scale, from_ocr)

    image = None
    lines_reread = 0
    if from_ocr and mode != 'fast' and image_provider is not None and cell_words:
        image = image_provider() or False
        if image:
            if mode == 'accurate':      # re-read every labelled line, not only the doubtful ones
                pick = lambda line: _classify_line(line['text'])[0] is not None or bool(_parse_age(line['text']))
            else:                       # house numbers: spacing between parts matters
                pick = lambda line: _classify_line(line['text'])[0] == 'house' and any(
                    ch.isdigit() for ch in _classify_line(line['text'])[1])
            lines_reread = _refine_low_confidence_lines(cell_words, image[0], image[1], include=pick)

    records, skipped, reocr_count = [], [], 0
    for r in range(n_rows):
        for c in range(n_cols):
            if (r, c) not in geometry:
                continue
            cell, scale = geometry[(r, c)]
            fields = _parse_cell(cell_words[(r, c)], cell, fields_cfg, scale, from_ocr)
            if fields is None or not fields.get('is_voter'):
                continue                                    # empty cell or not a voter box (e.g. summary page)

            if _missing(fields) and mode != 'fast' and image_provider is not None:
                if image is None:
                    image = image_provider() or False
                if image:
                    reocr_count += 1
                    fields = _reocr_cell(image[0], image[1], cell, fields_cfg, scale, fields)

            if not fields.get('serialNo') and from_ocr and image_provider is not None:
                if image is None:
                    image = image_provider() or False
                if image:
                    fields['serialNo'] = _reocr_serial(image[0], image[1], cell, fields_cfg, scale)

            record = {
                'page': page_num + 1, 'row': r + 1, 'column': c + 1,
                'voterID': fields['voterID'],
                'name': fields['name'], 'nameEnglish': fields['name'], 'nameKannada': '',
                'relationType': fields['relationType'],
                'relativeName': fields['relativeName'], 'relativeNameEnglish': fields['relativeName'],
                'relativeNameKannada': '',
                'age': fields['age'],
                'gender': fields['gender'], 'genderEnglish': fields['gender'],
                'genderKannada': TranslitHelper.GENDER_KANNADA.get(fields['gender'], ''),
                'houseNo': fields['houseNo'] or '-',
                'serialNo': fields.get('serialNo', ''), 'assemblyNo': '', 'partNo': '',
                'boothCenter': '', 'boothCenterKannada': '', 'boothAddress': '', 'boothAddressKannada': '',
                'metadata': {
                    'voter_id_confidence': round(fields.get('epic_conf', 0.0), 2),
                    'text_confidence': round(fields.get('text_conf', 0.0) / 100.0, 2),
                    'text_method': 'pdf_text_layer' if not from_ocr else 'ocr',
                },
            }
            record.update(page_data)

            lacking = [label for label, ok in (('Voter ID', len(record['voterID']) >= 10),
                                               ('Name', len(record['name']) >= 2),
                                               ('Relative Name', len(record['relativeName']) >= 2)) if not ok]
            if lacking:
                skipped.append({'page': page_num + 1, 'row': r + 1, 'column': c + 1,
                                'reason': 'Missing ' + ', '.join(lacking),
                                'text': fields.get('full_text', '')[:200]})
                continue
            records.append(record)

    # A misread EPIC prefix (low OCR confidence only) is aligned with the page's
    # dominant prefix. Confident reads and text-layer values are never changed.
    if from_ocr:
        prefixes = Counter(rec['voterID'][:3] for rec in records)
        if prefixes:
            dominant, count = prefixes.most_common(1)[0]
            if count >= max(3, len(records) * 0.6):
                for rec in records:
                    pre = rec['voterID'][:3]
                    if pre != dominant and rec['metadata']['voter_id_confidence'] < 0.7 \
                            and sum(a != b for a, b in zip(pre, dominant)) == 1:
                        rec['voterID'] = dominant + rec['voterID'][3:]

    return {'page': page_num, 'records': records, 'skipped': skipped, 'source': source,
            'reocr': reocr_count, 'lines_reread': lines_reread}


def _ocr_and_process(page_num, img, zoom, page_height, config):
    """Worker-thread job for a scanned page: one OCR pass, then parsing."""
    words = _ocr_words(img, zoom, psm=11)
    return _process_page(page_num, words, 'ocr', page_height, config, lambda: (img, zoom))


# --------------------------------------------------------------------------
# Kannada columns
# --------------------------------------------------------------------------
def _add_kannada(records):
    names = set()
    texts = set()
    for rec in records:
        names.update(v for v in (rec.get('name'), rec.get('relativeName')) if v)
        texts.update(v for v in (rec.get('boothCenter'), rec.get('boothAddress')) if v)
        if rec.get('boothName') and not rec.get('boothNameKannada'):
            texts.add(rec['boothName'])                     # booth name typed in English only
    name_map = TranslitHelper.transliterate_names(names)
    text_map = TranslitHelper.translate_texts(texts)
    for rec in records:
        rec['nameKannada'] = name_map.get(rec.get('name'), '')
        rec['relativeNameKannada'] = name_map.get(rec.get('relativeName'), '')
        for key in ('boothCenter', 'boothAddress'):
            value = rec.get(key, '')
            rec[f'{key}English'] = value
            rec[f'{key}Kannada'] = text_map.get(value, '') if value else ''
        if rec.get('boothName') and not rec.get('boothNameKannada'):
            rec['boothNameKannada'] = text_map.get(rec['boothName'], '') or ''
    TranslitHelper.save_cache()


class _KannadaWarmer:
    """
    Looks up the Kannada spelling of names in the background while pages are
    still being read, so the Kannada step at the end finds them in the cache.
    Names are sent in groups to keep the number of requests small.
    """
    GROUP = 150

    def __init__(self):
        self.enabled = TranslitHelper.translation_enabled()
        self.pool = ThreadPoolExecutor(max_workers=1) if self.enabled else None
        self.waiting = set()
        self.seen = set()

    def add(self, records, flush=False):
        if not self.enabled:
            return
        for rec in records:
            for value in (rec.get('name'), rec.get('relativeName')):
                if value and value not in self.seen:
                    self.seen.add(value)
                    self.waiting.add(value)
        if self.waiting and (flush or len(self.waiting) >= self.GROUP):
            batch, self.waiting = self.waiting, set()
            self.pool.submit(self._warm, batch)

    @staticmethod
    def _warm(names):
        try:
            TranslitHelper.warm_names(names)
        except Exception as e:
            _log(f'   Kannada look-up failed: {e}')

    def finish(self):
        if self.enabled:
            self.add([], flush=True)
            self.pool.shutdown(wait=True)


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------
def extract_grid_vertical(pdf_bytes, config, pdf_path=None, progress_cb=None):
    """
    Extract every voter from a PDF.

    Args:
        pdf_bytes:   PDF content (used when pdf_path is not given)
        config:      extraction configuration sent by the frontend
        pdf_path:    path of the PDF on disk (preferred, avoids a copy in memory)
        progress_cb: optional callable(done_pages, total_pages, message)

    Returns:
        {'extracted_data': [records...], 'stats': {...}}
    """
    started = time.time()
    config = dict(config or {})
    mode = config.get('performanceMode', 'balanced')
    for lower, upper in (('prabhag', 'Prabhag'), ('boothNo', 'BoothNo'), ('boothName', 'BoothName')):
        config[lower] = config.get(lower) or config.get(upper) or ''

    doc = fitz.open(pdf_path) if pdf_path else fitz.open(stream=pdf_bytes, filetype='pdf')
    try:
        total_pages = len(doc)
        first = max(0, int(config.get('skipPagesStart', 0) or 0))
        last = total_pages - max(0, int(config.get('skipPagesEnd', 0) or 0))
        page_numbers = list(range(first, max(first, last)))
        todo = len(page_numbers)

        results = []
        done = 0
        lock = threading.Lock()

        def report(message=None):
            if progress_cb:
                try:
                    progress_cb(done, todo, message or f'Processed {done} of {todo} pages')
                except Exception:
                    pass

        def collect(result):
            nonlocal done
            with lock:
                results.append(result)
                done += 1
            report()

        workers = get_worker_count()
        pending = set()
        warmer = _KannadaWarmer()

        def finished_page(result):
            warmer.add(result['records'])               # Kannada look-ups start while pages are still read
            collect(result)

        report(f'Reading {todo} pages')
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for page_num in page_numbers:
                    page = doc[page_num]
                    page_height = page.rect.height
                    words = _text_layer_words(page)
                    if _text_layer_usable(words):
                        # Digital page: no OCR at all. Re-OCR of a broken cell stays on this thread.
                        provider = (lambda p=page: _render_page(p, mode))
                        finished_page(_process_page(page_num, words, 'text_layer', page_height, config, provider))
                        continue

                    img, zoom = _render_page(page, mode)
                    pending.add(pool.submit(_ocr_and_process, page_num, img, zoom, page_height, config))
                    del img
                    # Keep only a bounded number of rendered pages in memory
                    while len(pending) >= workers * 2:
                        finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for fut in finished:
                            finished_page(fut.result())
                while pending:
                    finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        finished_page(fut.result())
        finally:
            warmer.finish()                                 # never leave the look-up thread behind
    finally:
        doc.close()

    extraction_seconds = time.time() - started

    results.sort(key=lambda r: r['page'])
    records = [rec for res in results for rec in res['records']]
    skipped = [s for res in results for s in res['skipped']]
    records.sort(key=lambda rec: (rec['page'], rec['row'], rec['column']))
    serials_inferred = _repair_serials(records)

    report('Converting names to Kannada')
    kannada_started = time.time()
    try:
        _add_kannada(records)
    except Exception as e:
        print(f'Kannada conversion failed: {e}')
    kannada_seconds = time.time() - kannada_started

    total_seconds = time.time() - started
    stats = {
        'records_extracted': len(records),
        'cells_processed': len(records) + len(skipped),
        'cells_skipped': len(skipped),
        'skipped_details': skipped[:200],
        'pages_processed': todo,
        'pages_text_layer': sum(1 for r in results if r['source'] == 'text_layer'),
        'pages_ocr': sum(1 for r in results if r['source'] == 'ocr'),
        'cells_reocr': sum(r['reocr'] for r in results),
        'serials_missing': sum(1 for rec in records if not rec.get('serialNo')),
        'serials_inferred': serials_inferred,
        'lines_reread': sum(r['lines_reread'] for r in results),
        'ocr_workers': get_worker_count(),
        'read_time_seconds': round(extraction_seconds, 2),
        'kannada_time_seconds': round(kannada_seconds, 2),
        'extraction_time_seconds': round(total_seconds, 2),
    }
    print(f"Extraction: {len(records)} records from {todo} pages in {total_seconds:.1f}s "
          f"(text layer: {stats['pages_text_layer']} pages, OCR: {stats['pages_ocr']} pages, "
          f"skipped cells: {len(skipped)})")
    return {'extracted_data': records, 'stats': stats}


def test_tesseract():
    """Check that Tesseract is installed and has the language data we need."""
    try:
        print(f'Tesseract version: {pytesseract.get_tesseract_version()}')
        langs = pytesseract.get_languages()
        print(f'Available languages: {langs}')
        if OCR_LANG not in langs:
            print(f"WARNING: language data '{OCR_LANG}' not found")
        return True
    except Exception as e:
        print(f'Tesseract test failed: {e}')
        return False


if __name__ == '__main__':
    test_tesseract()
    print(f'OCR workers: {get_worker_count()}')
