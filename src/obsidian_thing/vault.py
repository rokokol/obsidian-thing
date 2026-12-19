import ctypes
import json
import os
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from hashlib import file_digest, sha256
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, NotRequired, TypedDict
from uuid import uuid4

from .checker import Checker
from .checker_context import build_context
from .frontmatter import FrontmatterState, frontmatter_nodes, property_errors
from .links import Resolver
from .rules import compare, structured_errors
from .structured_documents import BaseChange, CanvasChange, edit_base, edit_canvas

if TYPE_CHECKING:
    from .graph import RenamePlan


class FileRevision(TypedDict):
    path: str
    revision: str


class MutationResult(FileRevision):
    warnings: NotRequired[list[str]]


class TextFile(FileRevision):
    content: str


class TrashedFile(FileRevision):
    trash_id: str


class FileInfo(FileRevision):
    size_bytes: int


class FolderInfo(FileRevision):
    entries: NotRequired[list[str]]


class RenamedFile(FileRevision):
    previous_path: str
    updated: list[MutationResult]


class VaultError(ValueError):
    pass


def _parts(path: str, *, obsidian: bool = False) -> tuple[str, ...]:
    parts = tuple(path.split('/'))
    if '\\' in path or '\0' in path or any(not part or (part.startswith('.') and not (obsidian and index == 0 and part == '.obsidian'))
                                          for index, part in enumerate(parts)):
        raise VaultError('Use a non-hidden path relative to the vault root')
    return parts


def _rename_directory(src: str, dest: str, source_fd: int, dest_fd: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    symbol = {'linux': ('renameat2', 1), 'darwin': ('renameatx_np', 4)}.get(sys.platform)
    if symbol is None or (rename := getattr(libc, symbol[0], None)) is None:
        raise VaultError('This system cannot rename a folder without overwriting an existing path')
    if rename(source_fd, os.fsencode(src), dest_fd, os.fsencode(dest), symbol[1]) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), dest)


def _agent_path(path: str) -> tuple[str, ...]:
    parts = tuple(path.split('/'))
    if (not path or path.startswith('/') or '\\' in path or '\0' in path
            or any(part in ('', '.', '..') for part in parts)):
        raise VaultError('Configure an agent directory as a relative path with plain names')
    return parts


class Vault:
    max_read_bytes = 1_048_576

    def __init__(self, root: Path, allowed: list[str], *, checker: Checker | None = None,
                 protect_frontmatter: bool = False, checks: dict[str, object] | None = None,
                 read_obsidian: bool = True, canvas: bool = True, bases: bool = True,
                 media_gallery: bool = False, agent_dirs: list[str] | None = None):
        from .graph import LinkGraph

        self.agent_roots = [_agent_path(path) for path in agent_dirs or []]

        self.canvas = canvas
        self.bases = bases
        self.media_gallery = media_gallery
        self.read_obsidian = read_obsidian
        self.graph = LinkGraph(self)
        self.checker = checker
        self.protect_frontmatter = protect_frontmatter
        self.checks = {key: value for key, value in (checks or {}).items()
                       if (key != 'canvas' or canvas) and (key != 'bases' or bases)}
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError('The vault root must be a directory')
        self._mutation_lock = Lock()
        self.rules: dict[tuple[str, ...], bool] = {}
        for path in allowed:
            parts = () if path == '.' else _parts(path)
            try:
                with self._open(parts) as fd:
                    mode = os.fstat(fd).st_mode
                    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                        raise VaultError('An allowed path must name a file or directory')
                    self.rules[parts] = stat.S_ISDIR(mode)
            except OSError:
                raise VaultError('An allowed path does not exist or is not accessible') from None

    @property
    def allowed(self) -> list[str]:
        return sorted('/'.join(parts) or '.' for parts in self.rules)

    def _read_parts(self, path: str) -> tuple[str, ...]:
        if self.read_obsidian and path.startswith('.obsidian/'):
            return _parts(path, obsidian=True)
        return self._allowed_parts(path)

    @contextmanager
    def _directory(self, parts: tuple[str, ...]):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        fd = os.open(self.root, flags)
        try:
            for name in parts:
                child = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def _open(self, parts: tuple[str, ...]):
        with self._directory(parts[:-1]) as parent:
            if not parts:
                yield parent
            else:
                with self._entry(parent, parts[-1]) as fd:
                    yield fd

    @staticmethod
    @contextmanager
    def _entry(parent: int, name: str):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            yield fd
        finally:
            os.close(fd)

    def visible_files(self) -> list[str]:
        found: list[str] = []
        for base, dirs, names in os.walk(self.root, followlinks=False):
            directory = Path(base)
            dirs[:] = [name for name in dirs
                       if not name.startswith('.') and not (directory / name).is_symlink()]
            for name in names:
                file = directory / name
                if name.startswith('.') or file.is_symlink() or not file.is_file():
                    continue
                relative = file.relative_to(self.root).as_posix()
                try:
                    self._allowed_parts(relative)
                except VaultError:
                    continue
                found.append(relative)
        return sorted(found)

    def _allowed_parts(self, path: str) -> tuple[str, ...]:
        parts = _parts(path)
        if parts not in self.rules and not any(self.rules.get(parts[:i]) for i in range(len(parts))):
            raise VaultError('The path is not allowed')
        return parts

    def _agent_parts(self, path: str) -> tuple[str, ...]:
        parts = _agent_path(path)
        for root in self.agent_roots:
            if parts[:len(root)] == root and not any(part.startswith('.') for part in parts[len(root):]):
                return parts
        raise VaultError('The path is outside the agent directories')

    def agent_entries(self, path: str) -> list[tuple[str, bool, bool]]:
        parts = self._agent_parts(path)
        try:
            with self._directory(parts) as fd:
                found = []
                for name in os.listdir(fd):
                    if name.startswith('.'):
                        continue
                    try:
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    is_dir = stat.S_ISDIR(info.st_mode)
                    is_file = stat.S_ISREG(info.st_mode)
                    if is_dir or is_file:
                        found.append((name, is_dir, is_file))
                return sorted(found)
        except FileNotFoundError:
            return []
        except OSError:
            raise VaultError('Cannot read the agent directory') from None

    def ensure_agent_dir(self, path: str) -> None:
        parts = self._agent_parts(path)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        try:
            with self._mutation_lock:
                fd = os.open(self.root, flags)
                try:
                    for name in parts:
                        try:
                            child = os.open(name, flags, dir_fd=fd)
                        except FileNotFoundError:
                            os.mkdir(name, 0o700, dir_fd=fd)
                            child = os.open(name, flags, dir_fd=fd)
                        os.close(fd)
                        fd = child
                finally:
                    os.close(fd)
        except OSError:
            raise VaultError('Cannot create the agent directory') from None

    def agent_read(self, path: str) -> TextFile:
        parts = self._agent_parts(path)
        try:
            with self._open(parts) as fd:
                note, _ = self._read_text(path, fd)
                return note
        except OSError:
            raise VaultError('The agent file does not exist or is not accessible') from None

    def agent_write(self, path: str, content: str, expected_revision: str | None) -> MutationResult:
        return self._write(self._agent_parts(path), path, content, expected_revision, note_checks=False)

    def agent_delete(self, path: str, expected_revision: str) -> dict[str, str]:
        parts = self._agent_parts(path)
        name = parts[-1]
        # The file keeps a hidden name beside the others, so a delete leaves a copy to restore
        hidden = f'.{name}.{uuid4().hex[:8]}'
        try:
            with self._mutation_lock, self._directory(parts[:-1]) as parent:
                self._check_revision(path, parent, name, expected_revision)
                os.rename(name, hidden, src_dir_fd=parent, dst_dir_fd=parent)
        except OSError:
            raise VaultError('Cannot delete the agent file') from None
        return {'path': path, 'revision': expected_revision,
                'trash': '/'.join((*parts[:-1], hidden)),
                }

    def _read_text(self, path: str, fd: int) -> tuple[TextFile, int]:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise VaultError('The path must name a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as file:
            data = file.read(self.max_read_bytes + 1)
        if len(data) > self.max_read_bytes:
            raise VaultError('The file exceeds the read limit')
        try:
            content = data.decode('utf-8')
        except UnicodeDecodeError:
            raise VaultError('The file is not UTF-8 text') from None
        if '\0' in content:
            raise VaultError('The file is not UTF-8 text')
        return {'path': path, 'content': content, 'revision': sha256(data).hexdigest()}, mode

    def read(self, path: str) -> TextFile:
        parts = self._read_parts(path)
        try:
            with self._open(parts) as fd:
                note, _ = self._read_text(path, fd)
                return note
        except OSError:
            raise VaultError('The file does not exist or is not accessible') from None

    def _folder_parts(self, path: str) -> tuple[str, ...]:
        if not path.endswith('/'):
            raise VaultError('End a folder path in /')
        if path == './' and self.rules.get(()):
            return ()
        parts = self._allowed_parts(path[:-1])
        if not any(self.rules.get(parts[:i]) for i in range(len(parts) + 1)):
            raise VaultError('The folder is not allowed')
        return parts

    def _protect_folder_allowlist(self, parts: tuple[str, ...]) -> None:
        if any(rule[:len(parts)] == parts for rule in self.rules):
            raise VaultError('The folder contains or names an allowlist entry')

    @staticmethod
    def _folder_revision(fd: int, expected: str | None = None) -> str:
        item = os.fstat(fd)
        stamp = ('folder', item.st_dev, item.st_ino, item.st_mtime_ns, item.st_ctime_ns)
        revision = sha256(repr(stamp).encode('ascii')).hexdigest()
        if expected is not None and revision != expected:
            raise VaultError('The revision does not match; inspect the folder again')
        return revision

    def read_folder(self, path: str, *, content: bool = True) -> FolderInfo:
        parts = self._folder_parts(path)
        try:
            with self._directory(parts) as fd:
                revision = self._folder_revision(fd)
                result: FolderInfo = {'path': path, 'revision': revision}
                if content:
                    entries = []
                    for name in os.listdir(fd):
                        if name.startswith('.'):
                            continue
                        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                        if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
                            entries.append('/'.join((*parts, name)) + ('/' if stat.S_ISDIR(mode) else ''))
                    self._folder_revision(fd, revision)
                    result['entries'] = sorted(entries)
                return result
        except OSError:
            raise VaultError('The folder does not exist or is not accessible') from None

    def file_size(self, path: str) -> int:
        parts = self._allowed_parts(path)
        try:
            with self._open(parts) as fd:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise VaultError('The path must name a regular file')
                return info.st_size
        except OSError:
            raise VaultError('The file does not exist or is not accessible') from None

    @staticmethod
    def _binary_stamp(fd: int, limit: int) -> str:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise VaultError('The path must name a regular file')
        if not 0 < info.st_size <= limit:
            raise VaultError('The attachment is empty or exceeds the size limit')
        stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return sha256(repr(stamp).encode('ascii')).hexdigest()

    def attachment_stamp(self, path: str, limit: int) -> str:
        try:
            with self._open(self._allowed_parts(path)) as fd:
                return self._binary_stamp(fd, limit)
        except OSError:
            raise VaultError('The attachment does not exist or is not accessible') from None

    def read_attachment(self, path: str, limit: int) -> tuple[str, bytes]:
        try:
            with self._open(self._allowed_parts(path)) as fd:
                stamp = self._binary_stamp(fd, limit)
                with os.fdopen(fd, 'rb', closefd=False) as file:
                    data = file.read(limit + 1)
                if len(data) > limit or self._binary_stamp(fd, limit) != stamp:
                    raise VaultError('The attachment changed during the read')
        except OSError:
            raise VaultError('The attachment does not exist or is not accessible') from None
        if self.attachment_stamp(path, limit) != stamp:
            raise VaultError('The attachment changed during the read')
        return stamp, data

    def stat(self, path: str) -> FileInfo:
        parts = self._read_parts(path)
        try:
            with self._directory(parts[:-1]) as parent:
                revision, mode, size = self._binary_revision(parent, parts[-1])
        except OSError:
            raise VaultError('The file does not exist or is not accessible') from None
        return {'path': path, 'revision': revision, 'size_bytes': size}

    def write(self, path: str, content: str | None, expected_revision: str | None) -> MutationResult:
        if path.endswith('/'):
            if content is not None or expected_revision is not None:
                raise VaultError('Omit content and expected_revision to create a folder')
            parts = self._folder_parts(path)
            if not parts:
                raise VaultError('The root folder already exists')
            try:
                with self._mutation_lock, self._directory(parts[:-1]) as parent:
                    os.mkdir(parts[-1], dir_fd=parent)
                    with self._entry(parent, parts[-1]) as fd:
                        if not stat.S_ISDIR(os.fstat(fd).st_mode):
                            raise VaultError('The new path no longer names a folder')
                        return {'path': path, 'revision': self._folder_revision(fd)}
            except FileExistsError:
                raise VaultError('The path already exists') from None
            except OSError:
                raise VaultError('Cannot create this folder; check its parent') from None
        if content is None:
            raise VaultError('Pass content to write a file')
        return self._write(self._allowed_parts(path), path, content, expected_revision, note_checks=True)

    def write_attachment(self, path: str, data_base64: str, expected_revision: str | None) -> FileRevision:
        from .attachment_tools import decode_attachment

        parts = self._allowed_parts(path)
        name = parts[-1]
        data = decode_attachment(path, data_base64)
        try:
            with self._mutation_lock, self._directory(parts[:-1]) as parent:
                mode = None
                if expected_revision is not None:
                    _, mode, _ = self._binary_revision(parent, name, expected_revision)
                self._store_bytes(parent, name, data, mode)
        except FileExistsError:
            raise VaultError('The path already exists; read it before you replace it') from None
        except OSError:
            raise VaultError('Cannot write to this path') from None
        return {'path': path, 'revision': sha256(data).hexdigest()}

    def _write(self, parts: tuple[str, ...], path: str, content: str, expected_revision: str | None,
               *, note_checks: bool) -> MutationResult:
        name = parts[-1]
        try:
            with self._mutation_lock, self._directory(parts[:-1]) as parent:
                mode = None
                before = None
                if expected_revision is not None:
                    note, mode = self._check_revision(path, parent, name, expected_revision)
                    before = note['content']
                elif self.checker is not None or self.protect_frontmatter:
                    try:
                        os.stat(name, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise FileExistsError
                return self._store(path, parent, name, content, mode, operation='write', before=before,
                                   note_checks=note_checks)
        except FileExistsError:
            raise VaultError('The path already exists; read it before you replace it') from None
        except OSError:
            raise VaultError('Cannot write to this path') from None

    def _check_revision(self, path: str, parent: int, name: str, expected: str) -> tuple[TextFile, int]:
        with self._entry(parent, name) as fd:
            note, mode = self._read_text(path, fd)
        if note['revision'] != expected:
            raise VaultError('The revision does not match; read the file again')
        return note, mode

    def update(self, path: str, old: str, new: str, expected_revision: str) -> MutationResult:
        if not old:
            raise VaultError('The old fragment must not be empty')

        def replace(content: str) -> str:
            start = content.find(old)
            if start == -1 or content.find(old, start + 1) != -1:
                raise VaultError('The old fragment must occur exactly once')
            return content[:start] + new + content[start + len(old):]

        return self._update_with(path, expected_revision, replace)

    def canvas_edit(self, path: str, expected_revision: str, changes: list[CanvasChange]) -> MutationResult:
        if not path.lower().endswith('.canvas'):
            raise VaultError('The path must name a Canvas')
        return self._update_with(path, expected_revision, lambda text: edit_canvas(text, changes))

    def base_edit(self, path: str, expected_revision: str, changes: list[BaseChange]) -> MutationResult:
        if not path.lower().endswith('.base'):
            raise VaultError('The path must name a Base')
        return self._update_with(path, expected_revision, lambda text: edit_base(text, changes))

    def _update_with(self, path: str, expected_revision: str, transform: Callable[[str], str]) -> MutationResult:
        parts = self._allowed_parts(path)
        name = parts[-1]
        try:
            with self._mutation_lock, self._directory(parts[:-1]) as parent:
                note, mode = self._check_revision(path, parent, name, expected_revision)
                content = note['content']
                try:
                    after = transform(content)
                except ValueError as error:
                    raise VaultError(str(error)) from None
                return self._store(path, parent, name, after, mode, operation='update', before=content)
        except OSError:
            raise VaultError('Cannot update this path') from None

    def _edit_plugin_settings(self, path: str, transform: Callable[[str], str]) -> None:
        if not self.read_obsidian or not path.startswith('.obsidian/plugins/'):
            raise VaultError('Plugin settings are not accessible')
        parts = _parts(path, obsidian=True)
        try:
            with self._mutation_lock, self._directory(parts[:-1]) as parent:
                name = parts[-1]
                with self._entry(parent, name) as fd:
                    note, mode = self._read_text(path, fd)
                data = transform(note['content']).encode('utf-8')
                if len(data) > self.max_read_bytes:
                    raise VaultError('The plugin settings exceed the size limit')
                temporary = self._stage(parent, data, mode)
                try:
                    self._check_revision(path, parent, name, note['revision'])
                    os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=parent)
        except (OSError, UnicodeError) as error:
            raise VaultError('Cannot update the plugin settings') from error
        except (ValueError, RecursionError) as error:
            if isinstance(error, VaultError):
                raise
            raise VaultError('Cannot parse or serialize the plugin settings') from error

    def delete(self, path: str, expected_revision: str, trash_dir: Path) -> TrashedFile:
        folder = path.endswith('/')
        parts = self._folder_parts(path) if folder else self._allowed_parts(path)
        if folder:
            self._protect_folder_allowlist(parts)
        elif parts in self.rules:
            raise VaultError('Cannot delete a path named in the allowlist')
        name = parts[-1]
        try:
            with self._mutation_lock, self._directory(parts[:-1]) as parent:
                if folder:
                    with self._entry(parent, name) as fd:
                        if not stat.S_ISDIR(os.fstat(fd).st_mode):
                            raise VaultError('The path must name a folder')
                        self._folder_revision(fd, expected_revision)
                        if os.listdir(fd):
                            raise VaultError('Only an empty folder can be deleted')
                        trash_id = self._move_to_trash(parent, name, path, trash_dir, empty_folder=fd)
                else:
                    self._binary_revision(parent, name, expected_revision)
                    self.graph.check_removal(path)
                    self._binary_revision(parent, name, expected_revision)
                    trash_id = self._move_to_trash(parent, name, path, trash_dir)
        except OSError:
            raise VaultError('Cannot move this path to the trash; check the directory and mount') from None
        return {'path': path, 'revision': expected_revision, 'trash_id': trash_id}

    def _binary_revision(self, parent: int, name: str, expected: str | None = None) -> tuple[str, int, int]:
        with self._entry(parent, name) as fd, os.fdopen(fd, 'rb', closefd=False) as file:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise VaultError('The path must name a regular file')
            revision = file_digest(file, 'sha256').hexdigest()
            if expected is not None and revision != expected:
                raise VaultError('The revision does not match; inspect the file again')
            return revision, info.st_mode, info.st_size

    def rename(self, path: str, new_name: str, expected_revision: str) -> RenamedFile:
        folder = path.endswith('/')
        parts = self._folder_parts(path) if folder else self._allowed_parts(path)
        if folder:
            self._protect_folder_allowlist(parts)
        elif parts in self.rules:
            raise VaultError('Cannot rename a path named in the allowlist')
        names = _parts(new_name)
        if len(names) != 1 or new_name != new_name.strip() or any(ord(char) < 32 for char in new_name):
            raise VaultError('Pass a plain name, not a path')
        name = parts[-1]
        if name == new_name or (not folder and Path(name).suffix.lower() != Path(new_name).suffix.lower()):
            raise VaultError('Rename must change the name and keep any file extension')
        new_path = '/'.join((*parts[:-1], new_name)) + ('/' if folder else '')
        if folder:
            self._protect_folder_allowlist(self._folder_parts(new_path))
        else:
            self._allowed_parts(new_path)
        try:
            with self._mutation_lock, self._directory(parts[:-1]) as parent, ExitStack() as stack:
                folder_fd = None
                if folder:
                    folder_fd = stack.enter_context(self._entry(parent, name))
                    if not stat.S_ISDIR(os.fstat(folder_fd).st_mode):
                        raise VaultError('The path must name a folder')
                    self._folder_revision(folder_fd, expected_revision)
                else:
                    self._binary_revision(parent, name, expected_revision)
                try:
                    os.stat(new_name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise VaultError('The new path already exists')
                plan = self.graph.plan_rename(path, new_path)
                if folder_fd is not None:
                    self._folder_revision(folder_fd, expected_revision)
                return self._apply_rename(parent, name, new_name, path, new_path, expected_revision, plan, folder_fd)
        except OSError:
            raise VaultError('Cannot rename this path or update its references') from None

    def _apply_rename(self, parent: int, name: str, new_name: str, path: str, new_path: str,
                      revision: str, plan: 'RenamePlan', folder_fd: int | None) -> RenamedFile:
        def target(source: str) -> str:
            if source == path or (folder_fd is not None and source.startswith(path)):
                return new_path + source[len(path):]
            return source
        updated: list[MutationResult] = []
        staged: list[tuple[str, int, str, str, str]] = []
        retain: set[str] = set()
        renamed_stage = name
        new_revision = revision
        with ExitStack() as stack:
            def cleanup(fd: int, temporary: str) -> None:
                if temporary not in retain:
                    with suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=fd)

            for source, (note, content) in plan.changes.items():
                destination = target(source)
                data, warnings = self._validate_write(destination, content, operation='update',
                                                      before=note['content'], resolver=plan.resolver)
                source_parts = self._allowed_parts(source)
                fd = parent if source == path else stack.enter_context(self._directory(source_parts[:-1]))
                entry = source_parts[-1]
                _, mode, _ = self._binary_revision(fd, entry, note['revision'])
                temporary = self._stage(fd, data, mode)
                stack.callback(cleanup, fd, temporary)
                digest = sha256(data).hexdigest()
                result: MutationResult = {'path': destination, 'revision': digest}
                if warnings:
                    result['warnings'] = warnings
                updated.append(result)
                if source == path:
                    renamed_stage, new_revision = temporary, digest
                    continue
                backup = self._stage(fd, note['content'].encode('utf-8'), mode)
                stack.callback(cleanup, fd, backup)
                staged.append((source, fd, entry, temporary, backup))

            for source, fd, entry, _, _ in staged:
                self._binary_revision(fd, entry, plan.changes[source][0]['revision'])
            if folder_fd is None:
                self._binary_revision(parent, name, revision)
                os.link(renamed_stage, new_name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            else:
                source_info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(source_info, os.fstat(folder_fd)):
                    raise VaultError('The folder changed before rename')
                _rename_directory(name, new_name, parent, parent)
            applied: list[tuple[str, int, str, str, str]] = []
            try:
                for item in staged:
                    _, fd, entry, temporary, _ = item
                    os.replace(temporary, entry, src_dir_fd=fd, dst_dir_fd=fd)
                    applied.append(item)
                if folder_fd is None:
                    os.unlink(name, dir_fd=parent)
            except OSError:
                recovery: list[str] = []
                for source, fd, entry, _, backup in reversed(applied):
                    try:
                        os.replace(backup, entry, src_dir_fd=fd, dst_dir_fd=fd)
                    except OSError:
                        retain.add(backup)
                        recovery.append(str(Path(target(source)).with_name(backup)))
                if not recovery:
                    try:
                        if folder_fd is None:
                            os.unlink(new_name, dir_fd=parent)
                        else:
                            _rename_directory(new_name, name, parent, parent)
                    except (OSError, VaultError):
                        recovery.append(new_path)
                if recovery:
                    raise VaultError('Cannot roll back rename. Check: ' + ', '.join(recovery)) from None
                raise
        if folder_fd is not None:
            new_revision = self._folder_revision(folder_fd)
        return {'previous_path': path, 'path': new_path, 'revision': new_revision, 'updated': updated}

    @staticmethod
    def _move_to_trash(parent: int, name: str, path: str, trash_dir: Path,
                       *, empty_folder: int | None = None) -> str:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        trash = os.open(trash_dir, flags)
        try:
            info = os.fstat(trash)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise VaultError('The trash directory must be private and owned by the server user')
            trash_id = uuid4().hex
            os.mkdir(trash_id, 0o700, dir_fd=trash)
            try:
                entry = os.open(trash_id, flags, dir_fd=trash)
                try:
                    metadata = os.open('path', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=entry)
                    try:
                        with os.fdopen(metadata, 'wb') as file:
                            file.write(os.fsencode(path))
                            file.flush()
                            os.fsync(file.fileno())
                        if empty_folder is None:
                            os.rename(name, 'file', src_dir_fd=parent, dst_dir_fd=entry)
                        else:
                            with suppress(FileNotFoundError):
                                source = os.stat(name, dir_fd=parent, follow_symlinks=False)
                                if not os.path.samestat(source, os.fstat(empty_folder)):
                                    raise VaultError('The folder changed before deletion')
                            _rename_directory(name, 'file', parent, entry)
                            try:
                                moved = os.stat('file', dir_fd=entry, follow_symlinks=False)
                                valid = os.path.samestat(moved, os.fstat(empty_folder)) and not os.listdir(empty_folder)
                            except OSError:
                                valid = False
                            if not valid:
                                try:
                                    _rename_directory('file', name, entry, parent)
                                except (VaultError, OSError):
                                    raise VaultError(f'Cannot restore the changed entry from trash {trash_id}') from None
                                raise VaultError('The folder changed before deletion')
                    except (OSError, VaultError) as error:
                        try:
                            os.stat('file', dir_fd=entry, follow_symlinks=False)
                        except FileNotFoundError:
                            os.unlink('path', dir_fd=entry)
                        else:
                            raise VaultError(f'Check trash entry {trash_id}: {error}') from None
                        raise
                finally:
                    os.close(entry)
            except (OSError, VaultError):
                with suppress(OSError):
                    os.rmdir(trash_id, dir_fd=trash)
                raise
        finally:
            os.close(trash)
        return trash_id

    def _property_types(self) -> dict[str, str]:
        if not self.read_obsidian:
            return {}
        path = '.obsidian/types.json'
        try:
            with self._open(self._read_parts(path)) as fd:
                config = json.loads(self._read_text(path, fd)[0]['content'])
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            raise VaultError(f'Cannot read property types from {path}') from None
        types = config.get('types') if isinstance(config, dict) else None
        if not isinstance(types, dict) or not all(isinstance(value, str) for value in types.values()):
            raise VaultError(f'Invalid property types in {path}')
        return types

    def _frontmatter_warnings(self, before: str | None, after: str) -> list[str]:
        old, old_nodes = frontmatter_nodes(before or '', typed=True)
        new, new_nodes = frontmatter_nodes(after, typed=True)
        if new is FrontmatterState.INVALID:
            if old is FrontmatterState.VALID:
                raise VaultError('The change would make the YAML frontmatter invalid')
            return ['The YAML frontmatter is invalid']
        if old is FrontmatterState.VALID and new is FrontmatterState.ABSENT:
            return ['The change removes the YAML frontmatter']
        if new_nodes is not None and new_nodes.value:
            errors = property_errors(old_nodes, new_nodes, self._property_types())
            if errors:
                raise VaultError('The change has invalid property values: ' + '; '.join(errors[:6]))
        return []

    def _validate_write(self, path: str, content: str, *, operation: str, before: str | None,
                        resolver: Resolver | None = None, note_checks: bool = True) -> tuple[bytes, list[str]]:
        if '\0' in content:
            raise VaultError('The content must be UTF-8 text without NUL characters')
        try:
            data = content.encode('utf-8')
        except UnicodeEncodeError:
            raise VaultError('The content must be UTF-8 text') from None
        if len(data) > self.max_read_bytes:
            raise VaultError('The content exceeds the file size limit')
        enabled = note_checks and (self.canvas or not path.lower().endswith('.canvas')) and (
            self.bases or not path.lower().endswith('.base'))
        malformed = structured_errors(path, content) if enabled else []
        if malformed:
            raise VaultError('The change would produce an invalid document: ' + '; '.join(malformed[:6]))
        warnings = []
        if self.protect_frontmatter and path.lower().endswith('.md'):
            warnings.extend(self._frontmatter_warnings(before, content))
        if resolver is None and note_checks and (self.checker or self.checks.get('broken_links')):
            resolver = Resolver(self, {path: content})
        if note_checks and any(self.checks.values()):
            errors, found = compare(before, content, path, self.checks, resolver)
            if errors:
                raise VaultError('The change breaks a vault rule: ' + '; '.join(errors[:6]))
            warnings.extend(found)
        if self.checker and resolver is not None:
            links = resolver.context(path, content)
            properties = self.checker.vault_context_properties
            context = (build_context(resolver, path, before, content, properties)
                       if properties and path.lower().endswith('.md') else None)
            warnings.extend(self.checker.check(operation, path, before, content, links,
                                               vault_context=context))
        return data, warnings

    @staticmethod
    def _stage(parent: int, data: bytes, mode: int | None) -> str:
        temp = f'.obsidian-thing-{uuid4().hex}'
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temp, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(data)
                file.flush()
                if mode is not None:
                    os.fchmod(file.fileno(), mode & 0o777)
                os.fsync(file.fileno())
        except BaseException:
            os.unlink(temp, dir_fd=parent)
            raise
        return temp

    def _store(self, path: str, parent: int, name: str, content: str, mode: int | None,
               *, operation: str, before: str | None, note_checks: bool = True) -> MutationResult:
        data, warnings = self._validate_write(path, content, operation=operation, before=before,
                                              note_checks=note_checks)
        self._store_bytes(parent, name, data, mode)
        result: MutationResult = {'path': path, 'revision': sha256(data).hexdigest()}
        if warnings:
            result['warnings'] = warnings
        return result

    def _store_bytes(self, parent: int, name: str, data: bytes, mode: int | None) -> None:
        temp = self._stage(parent, data, mode)
        try:
            if mode is None:
                # A hard link fails if another writer creates the target first.
                os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            else:
                os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
                temp = None
        finally:
            if temp is not None:
                os.unlink(temp, dir_fd=parent)
