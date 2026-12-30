"""Shared scratch references and cross-process leases. Canonical source: tools/scratch."""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time
import uuid
from word_ids import WORDS, new_id, valid_id


class ScratchSpace:
    def __init__(self, root: Path | None = None, session: str | None = None):
        default = Path(os.environ.get('CODEX_WORK', str(Path.home() / 'codex-work'))) / 'tmp'
        self.root = Path(root or os.environ.get('SCRATCH_ROOT', default)).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError('scratch root must be an existing directory')
        self.session = session or os.environ.get('CODEX_THREAD_ID') or uuid.uuid4().hex
        self.state = self.root / '.scratch'
        self.state.mkdir(mode=0o700, exist_ok=True)
        if self.state.is_symlink():
            raise ValueError('scratch state must not be a symlink')

    @contextmanager
    def _registry(self):
        fd = os.open(self.state / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            file = self.state / 'registry.json'
            records = json.loads(file.read_text()) if file.exists() else {}
            yield records
        finally:
            os.close(fd)

    def _save(self, records: dict):
        pending = self.state / 'registry.new'
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(records, stream)
        pending.replace(self.state / 'registry.json')

    def _directory(self, record: dict) -> Path:
        name = record['name']
        if not isinstance(name, str) or Path(name).name != name or name in ('.', '..'):
            raise ValueError('invalid scratch directory record')
        root = self.state / 'tmpfs' if 'tmpfs_boot_id' in record else self.root
        return root / name

    def _boot_id(self) -> str:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()

    def _open_exclusive_lock(self, ref: str) -> int:
        fd = os.open(self.state / f'{ref}.lock', os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _retire(self, records: dict, ref: str, session: str):
        records[ref] = dict(session=session, deleted=True)
        (self.state / f'{ref}.lock').unlink(missing_ok=True)

    def _tree_stats(self, path: Path) -> tuple[int, int]:
        """Return (latest_mtime_ns, total_bytes) across path and descendants without following symlinks."""
        root_info = path.lstat()
        latest_mtime_ns = root_info.st_mtime_ns
        root_dev = root_info.st_dev
        total_bytes = 0
        seen_inodes: set[tuple[int, int]] = set()
        stack = [path]
        while stack:
            current = stack.pop()
            with os.scandir(current) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if info.st_dev != root_dev:
                        raise ValueError('scratch directory spans multiple filesystems')
                    if info.st_mtime_ns > latest_mtime_ns:
                        latest_mtime_ns = info.st_mtime_ns
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        key = (info.st_dev, info.st_ino)
                        if info.st_nlink <= 1 or key not in seen_inodes:
                            if info.st_nlink > 1:
                                seen_inodes.add(key)
                            total_bytes += info.st_size
        return latest_mtime_ns, total_bytes

    def _path(self, record: dict) -> Path:
        path = self._directory(record)
        if 'tmpfs_boot_id' in record:
            # tmpfs inodes can be reused after reboot; the registry is durable.
            if record['tmpfs_boot_id'] != self._boot_id():
                raise FileNotFoundError('scratch tmpfs contents expired after reboot')
            device = record['identity'][0]
            if path.parent.is_symlink():
                raise ValueError('scratch tmpfs root must not be a symlink')
        else:
            # Existing disk-backed references survive device renumbering.
            device = self.root.stat().st_dev
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (
                device, record['identity'][1]):
            raise ValueError('scratch directory was replaced; refusing access')
        return path

    def create(self) -> dict:
        with self._registry() as records:
            root = self.state / 'tmpfs'
            root.mkdir(mode=0o700, exist_ok=True)
            if root.is_symlink():
                raise ValueError('scratch tmpfs root must not be a symlink')
            filesystem = subprocess.check_output(['stat', '-f', '-c', '%T', '--', str(root)], text=True).strip()
            if filesystem != 'tmpfs':
                raise ValueError('scratch storage must be tmpfs; run tools/scratch/setup-tmpfs.sh')
            boot_id = self._boot_id()
            for _ in range(100):
                path = root / new_id(records.__contains__)
                try:
                    created_at_ms = time.time_ns() // 1_000_000
                    path.mkdir(mode=0o700)
                    break
                except FileExistsError:
                    continue
            else:
                raise RuntimeError('could not allocate a unique scratch name')
            ref = path.name
            try:
                (self.state / f'{ref}.lock').touch(mode=0o600)
                info = path.stat()
                records[ref] = dict(name=path.name, session=self.session,
                                    created_at_ms=created_at_ms,
                                    tmpfs_boot_id=boot_id,
                                    identity=[info.st_dev, info.st_ino])
                self._save(records)
            except BaseException:
                shutil.rmtree(path)
                (self.state / f'{ref}.lock').unlink(missing_ok=True)
                raise
        return dict(scratch_ref=ref, path=str(path))

    @contextmanager
    def lease(self, scratch_ref: str):
        """Pin the directory until all writes and descendant cleanup have finished."""
        if not isinstance(scratch_ref, str) or not scratch_ref:
            raise ValueError('scratch_ref must be an ID returned by scratch.create')
        with self._registry() as records:
            if scratch_ref not in records or records[scratch_ref].get('deleted'):
                raise ValueError(f'unknown scratch reference: {scratch_ref}')
            path = self._path(records[scratch_ref])
            fd = os.open(self.state / f'{scratch_ref}.lock', os.O_RDONLY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BaseException:
                os.close(fd)
                raise
        try:
            yield path
        finally:
            os.close(fd)

    @contextmanager
    def lease_path(self, path: str | Path):
        """Pin the managed directory containing an existing result or argument file."""
        if not Path(path).is_absolute():
            raise ValueError('scratch file path must be absolute')
        resolved = Path(path).resolve(strict=True)
        with self._registry() as records:
            refs = [ref for ref, record in records.items()
                    if not record.get('deleted') and self._directory(record) in (resolved, *resolved.parents)]
        if len(refs) != 1:
            raise ValueError('path must be inside a directory created by scratch.create')
        with self.lease(refs[0]) as directory:
            # Resolve again after acquiring the lease: deletion/replacement may race lookup.
            if not resolved.is_relative_to(directory) or Path(path).resolve(strict=True) != resolved:
                raise ValueError('scratch path changed during lookup')
            yield resolved

    def list(self, after: str | None = None, limit: int = 40) -> dict:
        """List existing session directories without changing the registry."""
        if not 1 <= limit <= 100:
            raise ValueError('limit must be 1..100')
        result: dict = dict(directories=[], missing=[], errors={})
        with self._registry() as records:
            selected = sorted(ref for ref, record in records.items()
                              if record['session'] == self.session and not record.get('deleted')
                              and (after is None or ref > after))
            for ref in selected[:limit]:
                record = records[ref]
                try:
                    path = self._path(record)
                except FileNotFoundError:
                    result['missing'].append(ref)
                except (OSError, ValueError) as error:
                    result['errors'][ref] = str(error)
                else:
                    result['directories'].append(dict(scratch_ref=ref, path=str(path)))
            if len(selected) > limit:
                result['next_after'] = selected[limit - 1]
        return {key: value for key, value in result.items() if value or key == 'directories'}

    def delete_created_between(self, start_ms: int, end_ms: int) -> dict:
        """Delete known creations in (start, end], preserving normal lease checks."""
        if start_ms > end_ms:
            raise ValueError('invalid scratch cleanup interval')
        with self._registry() as records:
            refs = [ref for ref, record in records.items()
                    if record['session'] == self.session and not record.get('deleted')
                    and 'created_at_ms' in record
                    and start_ms < record['created_at_ms'] <= end_ms]
        return self.delete(refs) if refs else {'deleted': []}

    def delete(self, refs: list[str] | None = None) -> dict:
        result: dict = dict(deleted=[], missing=[], skipped_active=[], errors={})
        with self._registry() as records:
            selected = list(dict.fromkeys(refs)) if refs is not None else [
                ref for ref, record in records.items() if record['session'] == self.session and not record.get('deleted')]
            for ref in selected:
                record = records.get(ref)
                if record is None or record.get('deleted'):
                    result['missing'].append(ref)
                    continue
                if record['session'] != self.session:
                    result['errors'][ref] = 'reference belongs to another session'
                    continue
                fd = None
                try:
                    path = self._path(record)
                    fd = self._open_exclusive_lock(ref)
                    shutil.rmtree(path)
                except BlockingIOError:
                    result['skipped_active'].append(ref)
                    continue
                except FileNotFoundError:
                    # Missing lock files do not authorize deleting an unprotected directory.
                    if ('tmpfs_boot_id' not in record or record['tmpfs_boot_id'] ==
                            self._boot_id()) and self._directory(record).exists():
                        result['errors'][ref] = 'scratch lease file is missing'
                        continue
                    result['missing'].append(ref)
                except (OSError, ValueError) as error:
                    result['errors'][ref] = str(error)
                    continue
                else:
                    result['deleted'].append(ref)
                finally:
                    if fd is not None:
                        os.close(fd)
                self._retire(records, ref, self.session)
            self._save(records)
        return {key: value for key, value in result.items() if value or key == 'deleted'}

    def _normalize_sessions(self, name: str, values: Iterable[str] | None) -> frozenset[str] | None:
        if values is None:
            return None
        if isinstance(values, (str, bytes)):
            raise ValueError(f'{name} must be an iterable of non-empty session IDs, not a string')
        normalized: set[str] = set()
        for item in values:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f'{name} entries must be non-empty strings')
            normalized.add(item)
        return frozenset(normalized)

    def tmpfs_sessions(self) -> set[str]:
        """Return session IDs owning non-deleted managed word-id tmpfs directories."""
        with self._registry() as records:
            return {
                record['session']
                for ref, record in records.items()
                if not record.get('deleted')
                and 'tmpfs_boot_id' in record
                and valid_id(ref)
                and record.get('name') == ref
            }

    def prune(
        self,
        max_age_hours: float = 24.0,
        dry_run: bool = False,
        *,
        sessions: Iterable[str] | None = None,
        ended_sessions: Iterable[str] | None = None,
    ) -> dict:
        """Inspect or prune stale managed tmpfs scratch directories across sessions.

        If ``sessions`` is given, restrict inspection, deletion and missing-entry retirement
        to those session IDs. If ``ended_sessions`` is given, unleased managed tmpfs
        directories belonging to those sessions are eligible regardless of ``max_age_hours``;
        active cross-process leases are still strictly protected.
        """
        if (isinstance(max_age_hours, bool) or not isinstance(max_age_hours, (int, float))
                or not math.isfinite(max_age_hours) or max_age_hours < 0):
            raise ValueError('max_age_hours must be a finite number >= 0')
        session_filter = self._normalize_sessions('sessions', sessions)
        ended_set = self._normalize_sessions('ended_sessions', ended_sessions) or frozenset()
        result: dict = dict(
            dry_run=bool(dry_run),
            max_age_hours=float(max_age_hours),
            candidates=[],
            deleted=[],
            missing=[],
            skipped_active=[],
            skipped_recent=[],
            recent=[],
            active=[],
            errors={},
        )
        boot_id = self._boot_id()
        now_ns = time.time_ns()
        cutoff_ns = now_ns - int(max_age_hours * 3_600_000_000_000)
        with self._registry() as records:
            changed = False
            try:
                for ref in sorted(records):
                    record = records[ref]
                    if record.get('deleted') or 'tmpfs_boot_id' not in record:
                        continue
                    if not valid_id(ref) or record.get('name') != ref:
                        continue
                    owner = record['session']
                    if session_filter is not None and owner not in session_filter:
                        continue
                    try:
                        path = self._path(record)
                    except FileNotFoundError:
                        if record['tmpfs_boot_id'] == boot_id:
                            try:
                                fd = self._open_exclusive_lock(ref)
                            except BlockingIOError:
                                result['skipped_active'].append(ref)
                                result['active'].append(dict(
                                    scratch_ref=ref,
                                    path=str(self._directory(record)),
                                    session=owner,
                                    created_at_ms=record.get('created_at_ms'),
                                    lease='active',
                                    missing=True,
                                ))
                                continue
                            except FileNotFoundError:
                                pass
                            except OSError as error:
                                result['errors'][ref] = str(error)
                                continue
                            else:
                                os.close(fd)
                        result['missing'].append(ref)
                        if not dry_run:
                            self._retire(records, ref, owner)
                            changed = True
                        continue
                    except (OSError, ValueError) as error:
                        result['errors'][ref] = str(error)
                        continue
                    try:
                        fd = self._open_exclusive_lock(ref)
                    except BlockingIOError:
                        result['skipped_active'].append(ref)
                        result['active'].append(dict(
                            scratch_ref=ref,
                            path=str(path),
                            session=owner,
                            created_at_ms=record.get('created_at_ms'),
                            lease='active',
                            missing=False,
                        ))
                        continue
                    except FileNotFoundError:
                        result['errors'][ref] = 'scratch lease file is missing'
                        continue
                    except OSError as error:
                        result['errors'][ref] = str(error)
                        continue
                    try:
                        latest_mtime_ns, size_bytes = self._tree_stats(path)
                        entry = dict(
                            scratch_ref=ref,
                            path=str(path),
                            session=owner,
                            created_at_ms=record.get('created_at_ms'),
                            mtime_ms=latest_mtime_ns // 1_000_000,
                            age_seconds=round(max(0.0, (now_ns - latest_mtime_ns) / 1_000_000_000), 3),
                            size_bytes=size_bytes,
                            lease='none',
                        )
                        is_stale = latest_mtime_ns <= cutoff_ns
                        is_ended = owner in ended_set
                        if not is_stale and not is_ended:
                            result['skipped_recent'].append(ref)
                            result['recent'].append(entry)
                            continue
                        entry['reason'] = 'age' if is_stale else 'ended_session'
                        if not dry_run:
                            shutil.rmtree(path)
                    except (OSError, ValueError) as error:
                        result['errors'][ref] = str(error)
                        continue
                    finally:
                        os.close(fd)
                    if not dry_run:
                        self._retire(records, ref, owner)
                        result['deleted'].append(ref)
                        changed = True
                    result['candidates'].append(entry)
            finally:
                if changed:
                    self._save(records)
        return result
