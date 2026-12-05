"""User-selected folders. Configuration has no agent tool; all content access is read-only."""
from __future__ import annotations

import itertools
import os
from pathlib import Path, PureWindowsPath
import stat
import uuid

MAX_BYTES = 64 * 1024
MAX_ENTRIES = 100
MAX_SCAN = 1000
MAX_SEARCH_BYTES = 1024 * 1024
MAX_HITS = 30
TOO_LARGE = 'File exceeds the 64 KiB read limit; open it with doc_open to search and read it in parts'


def _identity(path: Path) -> str:
    s = path.stat()
    return f"{s.st_dev}:{s.st_ino}"


def _handle_path(fd: int, requested: Path) -> Path:
    """Check the opened object, so swapping a link between resolve and open cannot escape."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        import msvcrt
        get_path = ctypes.WinDLL('kernel32', use_last_error=True).GetFinalPathNameByHandleW
        get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        get_path.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = get_path(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            raise PermissionError('Cannot verify the opened file')
        name = buffer.value
        if name.startswith('\\\\?\\UNC\\'):
            name = '\\\\' + name[8:]
        elif name.startswith('\\\\?\\'):
            name = name[4:]
        return Path(name).resolve(strict=True)
    proc = Path(f'/proc/self/fd/{fd}')
    if proc.exists():
        return proc.resolve(strict=True)
    before, opened = requested.stat(), os.fstat(fd)
    if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
        raise PermissionError('The file changed while opening it')
    return requested.resolve(strict=True)


class FileAccess:
    def __init__(self, db, data_dir: Path):
        self.db = db
        # Mail/channel credentials remain write-only even if the user selects a parent folder.
        self.private = (data_dir / 'channels').absolute()

    def folders(self) -> list[dict]:
        return self.db.all('SELECT id, path FROM accessible_folders ORDER BY created, id')

    def add(self, raw: str) -> dict:
        if not isinstance(raw, str) or not Path(raw).is_absolute():
            raise ValueError('Choose an absolute folder path')
        root = Path(raw).resolve(strict=True)
        if not root.is_dir():
            raise ValueError('Choose a folder')
        self._inside(root, root)
        path = os.path.normcase(str(root))
        existing = self.db.one('SELECT id, path FROM accessible_folders WHERE path=?', (path,))
        if existing:
            # Re-adding a replaced folder requires a new id and a fresh grant.
            row = self.db.get('accessible_folders', existing['id'])
            if row['identity'] == _identity(root):
                return existing
            raise ValueError('Remove and add this folder again')
        fid = uuid.uuid4().hex
        self.db.insert('accessible_folders', id=fid, path=path, identity=_identity(root), created=self.db.clock.now())
        return {'id': fid, 'path': path}

    def _inside(self, path: Path, root: Path) -> None:
        if not path.is_relative_to(root):
            raise PermissionError('Path is outside the selected folder')
        for private in (self.private, self.private.resolve()):
            if path == private or path.is_relative_to(private):
                raise PermissionError('Private application credentials are not accessible')

    def root(self, fid: str) -> Path:
        row = self.db.get('accessible_folders', fid)
        if not row:
            raise PermissionError('Folder is not accessible')
        root = Path(row['path'])
        if root.resolve(strict=True) != root or not root.is_dir() or _identity(root) != row['identity']:
            raise PermissionError('Remove and add this folder again')
        self._inside(root, root)
        return root

    def resolve(self, fid: str, relative: str = '.') -> tuple[Path, Path]:
        if not isinstance(relative, str) or not relative or len(relative) > 2048 or '\0' in relative:
            raise ValueError('Use a relative file path')
        p, win = Path(relative), PureWindowsPath(relative)
        if p.is_absolute() or win.drive or win.root or '..' in p.parts or '..' in win.parts or ':' in relative:
            raise PermissionError('Use a relative path without parent traversal')
        root = self.root(fid)
        path = (root / p).resolve(strict=True)
        self._inside(path, root)
        return root, path

    def read(self, fid: str, relative: str) -> str:
        root, path = self.resolve(fid, relative)
        if not path.is_file():
            raise ValueError('Choose a regular text file')
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            self._inside(_handle_path(stream.fileno(), path), root)
            if self.root(fid) != root:
                raise PermissionError('Folder is not accessible')
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Choose a regular text file')
            if info.st_size > MAX_BYTES:
                raise ValueError(TOO_LARGE)
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError(TOO_LARGE)
        if any(b < 9 or 13 < b < 32 for b in raw):
            raise ValueError('Binary files are not supported')
        try:
            return raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError('Only UTF-8 text files are supported') from None

    def listing(self, fid: str, relative: str = '.') -> dict:
        root, path = self.resolve(fid, relative)
        if not path.is_dir():
            raise ValueError('Choose a folder')
        entries = []
        for child in itertools.islice(path.iterdir(), MAX_SCAN):
            try:
                self.resolve(fid, str(child.relative_to(root)))
                entries.append({'path': str(child.relative_to(root)), 'directory': child.is_dir()})
            except (OSError, ValueError):
                continue
            if len(entries) == MAX_ENTRIES:
                break
        self.resolve(fid, relative)  # fail if the folder was removed/replaced during enumeration
        return {'entries': entries, 'limit': MAX_ENTRIES}

    def search(self, fid: str, query: str, relative: str = '.') -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            raise ValueError('Search needs 1 to 200 characters')
        root, start = self.resolve(fid, relative)
        if not start.is_dir():
            raise ValueError('Choose a folder')
        pending, hits, seen, scanned, spent = [start], [], set(), 0, 0
        while pending and scanned < MAX_SCAN and spent < MAX_SEARCH_BYTES:
            directory = pending.pop()
            try:
                _, directory = self.resolve(fid, str(directory.relative_to(root)))
                if directory in seen:
                    continue
                seen.add(directory)
                for child in directory.iterdir():
                    scanned += 1
                    if scanned > MAX_SCAN:
                        break
                    try:
                        rel = str(child.relative_to(root))
                        _, safe = self.resolve(fid, rel)
                        if child.is_symlink() or child.is_junction():
                            continue
                        if safe.is_dir():
                            pending.append(safe)
                            continue
                        size = safe.stat().st_size
                        if size > MAX_BYTES or spent + size > MAX_SEARCH_BYTES:
                            continue
                        text = self.read(fid, rel)
                        spent += len(text.encode('utf-8'))
                        if spent > MAX_SEARCH_BYTES:
                            return {'matches': hits, 'limited': True}
                        for number, line in enumerate(text.splitlines(), 1):
                            if query.casefold() in line.casefold():
                                hits.append({'path': rel, 'line': number, 'text': line[:300]})
                                if len(hits) == MAX_HITS:
                                    return {'matches': hits, 'limited': True}
                    except (OSError, ValueError):
                        continue  # inaccessible links, large files and binary files are never searched
            except (OSError, ValueError):
                continue
        self.root(fid)
        return {'matches': hits, 'limited': bool(pending) or scanned >= MAX_SCAN or spent >= MAX_SEARCH_BYTES}
