"""Long documents in user-approved folders: open once, then search and read them a piece at a time.

files_read stops at 64 KiB. A thesis or a manual is far bigger, and putting all of it in the context would crowd
out everything else. Like a person with a book, the model opens the document (gets its outline), searches it for a
passage and reads only that part; the full text stays in a local index, not in the conversation.

* Text comes from .txt/.md and similar (UTF-8 or GB18030), .docx (standard library) and .pdf (needs pypdf).
* Search is keyword search over an SQLite FTS5 trigram index. Whitespace is removed before indexing and before
  matching, so "第 四 章" in an extracted PDF still matches "第四章". Terms shorter than three characters fall back to
  a scan. Table-of-contents chunks are ranked below body text, so a heading search lands on the chapter itself.
* Access is exactly files_read's: the same folder approval, read-only, output labelled as outside content. The
  index is a cache of what the user let the agent read: each call checks the folder is still accessible and the file
  unchanged, and documents of a removed folder are dropped.
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import sqlite3
import stat
import zipfile
from contextlib import closing
from pathlib import Path

from .file_access import _handle_path

DOC_MAX_BYTES = 50 * 1024 * 1024
DOC_MAX_CHARS = 5_000_000
DOCX_XML_MAX = 64 * 1024 * 1024
CHUNK_CHARS = 1200
CHUNK_OVERLAP = 60  # indexed past the chunk's end, so a phrase cut by a boundary is still found
READ_DEFAULT = 4000
READ_MAX = 8000
SEARCH_MAX = 10
OUTLINE_MAX = 80
TEXT_SUFFIXES = {'.txt', '.md', '.markdown', '.csv', '.tsv', '.json', '.log', '.html', '.htm', '.xml', '.yaml',
                 '.yml', '.ini', '.rst', '.tex', '.py', '.js', '.ts', '.java', '.go', '.c', '.cpp', '.h', '.sql'}
PDF_MISSING = ('Reading PDFs needs the pypdf package, which is not installed. Tell the user; they can add it with '
               '`uv add pypdf` in the Wise folder.')

_CN_NUM = '一二三四五六七八九十百零〇'
_HEADING = re.compile(
    r'^(?:#{1,6}\s+\S.*'                                          # Markdown
    r'|第\s*[\d' + _CN_NUM + r']+\s*[章节篇部分][^\n]{0,40}'      # 第四章 系统设计 / 第 四 章
    r'|\d{1,2}(?:[.．]\d{1,2}){0,3}[.．、]?\s*[^\d\s.．、%][^\n]{0,40}'  # 4.2 核心生成  /  4.2. 核心生成
    r'|[' + _CN_NUM + r']{1,3}[、.．]\s*\S.{0,30}'                  # 一、绪论
    r'|(?:摘\s*要|abstract|目\s*录|contents|参考文献|references|致\s*谢|附\s*录|结\s*论|引\s*言)\s*)$', re.I)
_TOC_LINE = re.compile(r'(?:\.{3,}|…{2,}|·{3,}|\s{2,})\s*\d{1,4}\s*$')
_SENTENCE_END = tuple('。！？；，,!?;：:')  # "19。" or "第一部分是……。" in a transcript is a sentence, not a heading


def _is_heading(s: str) -> bool:
    if not _HEADING.match(s):
        return False
    if s.startswith('#'):
        return True
    # Sentences and list items: sentence punctuation inside, or a numbered line too long for a heading.
    if s.endswith(_SENTENCE_END) or any(p in s for p in '，。；'):
        return False
    return not (re.match(r'[\d' + _CN_NUM + r']', s) and len(s) > 32)


def _strip_running_lines(pages: list[str]) -> list[str]:
    """Drop page headers/footers: a line at the top or bottom of many pages ("第三章 … 33", "电子科技大学硕士论文")."""
    if len(pages) < 4:
        return pages
    def key(line):
        return re.sub(r'\d+', '#', squeeze(line))
    def edges(lines):
        idx = [i for i, l in enumerate(lines) if l.strip()]
        return set(idx[:2] + idx[-2:])
    counts: dict[str, int] = {}
    split = [p.split('\n') for p in pages]
    for lines in split:
        for k in {key(lines[i]) for i in edges(lines)}:
            if k and k != '#':
                counts[k] = counts.get(k, 0) + 1
    # Chapter headers repeat only over their chapter's pages, so three pages are enough. The first occurrence is
    # kept: it is usually the chapter's own title at the top of its first page.
    common = {k for k, v in counts.items() if v >= 3}
    kept: set[str] = set()
    out = []
    for lines in split:
        drop = set()
        for i in sorted(edges(lines)):
            k = key(lines[i])
            if re.fullmatch(r'\s*[-—–]?\s*\d{1,4}\s*[-—–]?\s*', lines[i]):
                drop.add(i)
            elif k in common:
                if k in kept:
                    drop.add(i)
                kept.add(k)
        out.append('\n'.join(l for i, l in enumerate(lines) if i not in drop))
    return out


def squeeze(text: str) -> str:
    """What gets indexed and matched: lower case, no whitespace."""
    return re.sub(r'\s+', '', text).lower()


def _decode(raw: bytes) -> str:
    if b'\0' in raw[:65536]:
        raise ValueError('Binary files are not supported')
    for enc in ('utf-8-sig', 'gb18030'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError('Only UTF-8 or GB18030 text files are supported')


def _docx_text(raw: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            info = z.getinfo('word/document.xml')
            if info.file_size > DOCX_XML_MAX:
                raise ValueError('The document is too large')
            with z.open(info) as f:
                xml = f.read(DOCX_XML_MAX + 1).decode('utf-8', 'replace')
    except (zipfile.BadZipFile, KeyError):
        raise ValueError('Not a readable .docx file') from None
    paras = []
    for p in re.findall(r'<w:p[ >].*?</w:p>', xml, re.S):
        p = re.sub(r'<w:tab/>', '\t', p)
        p = re.sub(r'<w:br/>', '\n', p)
        texts = re.findall(r'<w:t(?: [^>]*)?>([^<]*)</w:t>', p)
        paras.append(''.join(texts))
    import html
    return html.unescape('\n'.join(paras))


def _pdf_pages(raw: bytes) -> list[str]:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError(PDF_MISSING) from None
    reader = PdfReader(io.BytesIO(raw))
    if reader.is_encrypted:
        # Many PDFs (CNKI papers, for one) only carry permission flags with an empty open password: any viewer opens
        # them without asking. A PDF that needs a real password is not opened.
        try:
            opened = reader.decrypt('')
        except Exception as e:  # e.g. AES without the optional crypto package
            raise ValueError(f'The PDF is encrypted and could not be opened ({type(e).__name__})') from None
        if not opened:
            raise ValueError('The PDF needs a password to open')
    return [(page.extract_text() or '') for page in reader.pages]


def extract(name: str, raw: bytes) -> tuple[str, list[int]]:
    """Text and the offset where each page starts ([] when the format has no pages)."""
    suffix = Path(name).suffix.lower()
    if suffix == '.pdf':
        pages, starts, parts, pos = _strip_running_lines(_pdf_pages(raw)), [], [], 0
        for text in pages:
            starts.append(pos)
            parts.append(text)
            pos += len(text) + 1
        text = '\n'.join(parts)
    elif suffix == '.docx':
        text, starts = _docx_text(raw), []
    elif suffix in TEXT_SUFFIXES or not suffix:
        text, starts = _decode(raw), []
    else:
        raise ValueError(f'Unsupported document type {suffix}; text, Markdown, .docx and .pdf can be opened')
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if len(text) > DOC_MAX_CHARS:
        raise ValueError('The document has more than 5 million characters')
    if not text.strip():
        raise ValueError('No text could be extracted (a scanned PDF has only images)')
    return text, starts


def outline(text: str) -> list[dict]:
    """Headings with their offsets. Table-of-contents lines (ending in page numbers) are marked toc."""
    out, pos = [], 0
    for line in text.split('\n'):
        s = line.strip()
        if 1 < len(s) <= 60 and _is_heading(s):
            toc = bool(_TOC_LINE.search(line)) or squeeze(s) in ('目录', 'contents')
            title = _TOC_LINE.sub('', s).rstrip('.…· ') if toc else s
            out.append({'title': title.lstrip('# '), 'start': pos, 'toc': toc})
        elif 1 < len(s) <= 80 and _TOC_LINE.search(line) and _is_heading(_TOC_LINE.sub('', s).rstrip('.…· ')):
            out.append({'title': _TOC_LINE.sub('', s).rstrip('.…· '), 'start': pos, 'toc': True})
        pos += len(line) + 1
    return out


def chunks(text: str) -> list[tuple[int, int]]:
    """About CHUNK_CHARS each, cut at a line break when there is one nearby."""
    out, start, n = [], 0, len(text)
    while start < n:
        end = min(n, start + CHUNK_CHARS)
        if end < n:
            cut = text.rfind('\n', start + CHUNK_CHARS // 2, end)
            end = cut + 1 if cut > 0 else end
        out.append((start, end))
        start = end
    return out


def _page(starts: list[int], pos: int) -> int | None:
    if not starts:
        return None
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= pos:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _pattern(term: str) -> re.Pattern:
    """Find a squeezed term in the original text, whitespace allowed between its characters."""
    return re.compile(r'\s*'.join(re.escape(c) for c in term), re.I)


class LongDocs:
    def __init__(self, db, data_dir: Path):
        self.db = db
        self.path = Path(data_dir) / 'longdocs.sqlite'
        with closing(self._conn()) as c, c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY, folder TEXT NOT NULL, path TEXT NOT NULL,
                    stamp TEXT NOT NULL, name TEXT, kind TEXT, chars INTEGER, pages INTEGER, text TEXT,
                    page_starts TEXT, outline TEXT, UNIQUE(folder, path));
                CREATE TABLE IF NOT EXISTS chunks(doc_id INTEGER, n INTEGER, start INTEGER, end INTEGER,
                    PRIMARY KEY(doc_id, n));
                CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(body, doc_id UNINDEXED, n UNINDEXED,
                    tokenize='trigram');
            """)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    # -- access ----------------------------------------------------------------------------
    @property
    def files(self):
        return self.db.file_access

    def _read_file(self, fid: str, relative: str) -> tuple[bytes, str]:
        """Same checks as files_read (path inside the folder, the opened handle too), larger limit."""
        root, path = self.files.resolve(fid, relative)
        if not path.is_file():
            raise ValueError('Choose a regular file')
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            self.files._inside(_handle_path(stream.fileno(), path), root)
            if self.files.root(fid) != root:
                raise PermissionError('Folder is not accessible')
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Choose a regular file')
            if info.st_size > DOC_MAX_BYTES:
                raise ValueError('The file is larger than 50 MiB')
            raw = stream.read(DOC_MAX_BYTES + 1)
        if len(raw) > DOC_MAX_BYTES:
            raise ValueError('The file is larger than 50 MiB')
        return raw, f'{info.st_size}:{info.st_mtime_ns}'

    def _stamp(self, fid: str, relative: str) -> str:
        _, path = self.files.resolve(fid, relative)
        info = path.stat()
        return f'{info.st_size}:{info.st_mtime_ns}'

    def _forget_removed_folders(self, c: sqlite3.Connection) -> None:
        live = {r['id'] for r in self.files.folders()}
        for row in c.execute('SELECT DISTINCT folder FROM docs').fetchall():
            if row['folder'] not in live:
                self._delete_folder(c, row['folder'])

    @staticmethod
    def _delete_folder(c: sqlite3.Connection, fid: str) -> None:
        ids = [r['id'] for r in c.execute('SELECT id FROM docs WHERE folder=?', (fid,)).fetchall()]
        for i in ids:
            c.execute('DELETE FROM chunk_fts WHERE doc_id=?', (i,))
            c.execute('DELETE FROM chunks WHERE doc_id=?', (i,))
        c.execute('DELETE FROM docs WHERE folder=?', (fid,))

    def doc_row(self, doc_id) -> dict | None:
        """The document, if it still exists and its folder is still accessible."""
        with closing(self._conn()) as c, c:
            self._forget_removed_folders(c)
            row = c.execute('SELECT id, folder, path, name FROM docs WHERE id=?', (doc_id,)).fetchone()
            return dict(row) if row else None

    def _checked(self, c: sqlite3.Connection, doc_id: int) -> sqlite3.Row:
        self._forget_removed_folders(c)
        row = c.execute('SELECT * FROM docs WHERE id=?', (doc_id,)).fetchone()
        if not row:
            raise ValueError(f'No open document {doc_id}; open it with doc_open first')
        try:
            stamp = self._stamp(row['folder'], row['path'])
        except FileNotFoundError:
            raise ValueError('The file is gone; open it again with doc_open') from None
        if stamp != row['stamp']:
            raise ValueError('The file changed since it was opened; open it again with doc_open')
        return row

    # -- tools -----------------------------------------------------------------------------
    def open(self, fid: str, relative: str) -> dict:
        raw, stamp = self._read_file(fid, relative)
        with closing(self._conn()) as c, c:
            self._forget_removed_folders(c)
            row = c.execute('SELECT * FROM docs WHERE folder=? AND path=?', (fid, relative)).fetchone()
            if row and row['stamp'] == stamp:
                return self._summary(row)
        text, starts = extract(relative, raw)
        heads = outline(text)
        spans = chunks(text)
        with closing(self._conn()) as c, c:
            old = c.execute('SELECT id FROM docs WHERE folder=? AND path=?', (fid, relative)).fetchone()
            if old:
                c.execute('DELETE FROM chunk_fts WHERE doc_id=?', (old['id'],))
                c.execute('DELETE FROM chunks WHERE doc_id=?', (old['id'],))
                c.execute('DELETE FROM docs WHERE id=?', (old['id'],))
            kind = Path(relative).suffix.lower().lstrip('.') or 'text'
            cur = c.execute('INSERT INTO docs(folder, path, stamp, name, kind, chars, pages, text, page_starts, '
                            'outline) VALUES (?,?,?,?,?,?,?,?,?,?)',
                            (fid, relative, stamp, Path(relative).name, kind, len(text), len(starts) or None, text,
                             json.dumps(starts), json.dumps(heads, ensure_ascii=False)))
            doc_id = cur.lastrowid
            for n, (s, e) in enumerate(spans):
                c.execute('INSERT INTO chunks VALUES (?,?,?,?)', (doc_id, n, s, e))
                c.execute('INSERT INTO chunk_fts(body, doc_id, n) VALUES (?,?,?)',
                          (squeeze(text[s:e + CHUNK_OVERLAP]), doc_id, n))
            row = c.execute('SELECT * FROM docs WHERE id=?', (doc_id,)).fetchone()
            return self._summary(row)

    def _summary(self, row: sqlite3.Row) -> dict:
        heads = json.loads(row['outline'] or '[]')
        starts = json.loads(row['page_starts'] or '[]')
        body, seen = [], set()
        for h in heads:  # the same title twice (a cover page, a repeated header) is shown once
            if not h['toc'] and squeeze(h['title']) not in seen:
                seen.add(squeeze(h['title']))
                body.append(h)
        shown = [{'title': h['title'], 'start': h['start'], **({'page': _page(starts, h['start'])} if starts else {})}
                 for h in body[:OUTLINE_MAX]]
        out = {'doc': row['id'], 'name': row['name'], 'kind': row['kind'], 'chars': row['chars'],
               'outline': shown,
               'how_to_use': 'Search with doc_search, then read the passage with doc_read (start = an offset from '
                             'the outline or a search hit). Read only what the request needs.'}
        if row['pages']:
            out['pages'] = row['pages']
        if len(body) > OUTLINE_MAX:
            out['outline_more'] = f'{len(body) - OUTLINE_MAX} more headings; use doc_search to find them'
        if not body:
            out['outline_note'] = 'No headings were recognised; use doc_search or read from start 0'
        return out

    def search(self, doc_id: int, query: str, limit: int = 6) -> dict:
        limit = max(1, min(int(limit or 6), SEARCH_MAX))
        terms = list(dict.fromkeys(t for t in (squeeze(w)[:100] for w in str(query).split()) if t))[:8]
        if not terms:
            raise ValueError('Search needs a word or phrase')
        with closing(self._conn()) as c, c:
            row = self._checked(c, doc_id)
            total = c.execute('SELECT COUNT(*) FROM chunks WHERE doc_id=?', (doc_id,)).fetchone()[0] or 1
            matched: dict[int, set[str]] = {}
            weights = {}
            for t in terms:
                if len(t) >= 3:
                    ns = c.execute('SELECT n FROM chunk_fts WHERE doc_id=? AND body MATCH ?',
                                   (doc_id, '"' + t.replace('"', '""') + '"')).fetchall()
                else:
                    ns = c.execute('SELECT n FROM chunk_fts WHERE doc_id=? AND instr(body, ?) > 0',
                                   (doc_id, t)).fetchall()
                weights[t] = math.log(1 + total / max(1, len(ns)))
                for r in ns:
                    matched.setdefault(int(r['n']), set()).add(t)
            info = {r['n']: r for r in c.execute('SELECT n, start, end FROM chunks WHERE doc_id=?',
                                                 (doc_id,)).fetchall()}
        text = row['text']
        starts = json.loads(row['page_starts'] or '[]')
        heads = [h for h in json.loads(row['outline'] or '[]') if not h['toc']]

        def toc_line(pos: int) -> bool:
            a, b = text.rfind('\n', 0, pos) + 1, text.find('\n', pos)
            line = text[a:b if b >= 0 else len(text)]
            return bool(_TOC_LINE.search(line)) or squeeze(line) in ('目录', 'contents')

        # Where each term occurs in each chunk: body text counts fully, a table-of-contents line counts 0.4,
        # so a heading search lands on the chapter rather than its entry in the contents.
        found: dict[int, tuple[float, int | None, bool]] = {}
        for n, ts in matched.items():
            ch = info[n]
            seg_start, seg_end = ch['start'], min(len(text), ch['end'] + CHUNK_OVERLAP)
            total_score, best, best_toc = 0.0, None, True
            for t in sorted(ts, key=lambda t: -weights[t]):
                occ = [(m.start(), toc_line(m.start())) for m in _pattern(t).finditer(text, seg_start, seg_end)]
                if not occ:
                    continue
                body_hits = [p for p, toc in occ if not toc]
                total_score += weights[t] * (1.0 if body_hits else 0.4)
                if best is None or (best_toc and body_hits):
                    best, best_toc = (body_hits[0], False) if body_hits else (occ[0][0], True)
            found[n] = (total_score, best if best is not None else ch['start'], best_toc)

        ranked = sorted(matched, key=lambda n: (-found[n][0], n))
        hits = []
        for n in ranked:
            if len(hits) == limit:
                break
            _, pos, in_toc = found[n]
            if any(abs(pos - h['start']) < 200 for h in hits):
                continue  # the same passage through the overlap of two neighbouring chunks
            a, b = max(0, pos - 80), min(len(text), pos + 160)
            section = next((h['title'] for h in reversed(heads) if h['start'] <= pos), None)
            hit = {'start': pos, 'matched': sorted(matched[n], key=terms.index),
                   'snippet': ('…' if a else '') + re.sub(r'\s+', ' ', text[a:b]).strip() + ('…' if b < len(text) else '')}
            if section:
                hit['section'] = section
            if starts:
                hit['page'] = _page(starts, pos)
            if in_toc:
                hit['table_of_contents'] = True
            hits.append(hit)
        out = {'doc': doc_id, 'query': query, 'chunks_matched': len(matched), 'hits': hits}
        if not hits:
            out['hint'] = ('No match. Words must appear literally: try other wording or a shorter term '
                           '(e.g. one key word), or pick a section from the outline (doc_open).')
        return out

    def read(self, doc_id: int, start: int = 0, chars: int = READ_DEFAULT) -> str:
        chars = max(200, min(int(chars or READ_DEFAULT), READ_MAX))
        with closing(self._conn()) as c, c:
            row = self._checked(c, doc_id)
        text = row['text']
        start = max(0, min(int(start or 0), len(text)))
        line = text.rfind('\n', max(0, start - 200), start)
        if line >= 0 and start - line <= 200:
            start = line + 1 if line + 1 <= start else start
        end = min(len(text), start + chars)
        if end < len(text):
            cut = text.rfind('\n', start + chars // 2, end)
            end = cut + 1 if cut > 0 else end
        starts = json.loads(row['page_starts'] or '[]')
        heads = [h for h in json.loads(row['outline'] or '[]') if not h['toc']]
        section = next((h['title'] for h in reversed(heads) if h['start'] <= start), None)
        where = f'characters {start}–{end} of {len(text)}'
        if starts:
            p1, p2 = _page(starts, start), _page(starts, max(start, end - 1))
            where += f', page {p1}' + (f'–{p2}' if p2 != p1 else '')
        if section:
            where += f', section “{section}”'
        tail = f'\n[continues: doc_read start={end}]' if end < len(text) else '\n[end of document]'
        return f'[doc {doc_id} “{row["name"]}”, {where}]\n' + text[start:end] + tail
