import json
import os
import re
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
import errno
import fcntl

MAGIC = b"CYDB"
FORMAT_VERSION = 3  # TTL format version
FILE_HEADER = struct.Struct(">4sI") # 8 bytes: magic, version

HEADER = struct.Struct(">BIIQ")  # op, key length, value length, expires_at_ms
MAX_KEY_SIZE = 64 * 1024  # 64 KiB
MAX_VALUE_SIZE = 1024 * 1024  # 1 MiB
CHECKSUM = struct.Struct(">I")  # 4 bytes
# [CHECKSUM][HEADER(op, KEY LENGTH, VALUE LENGTH, EXPIRES_AT_MS)][KEY][VALUE]
MAX_TIMESTAMP = 2**64 - 1  # unsigned 64-bit millisecond timestamp
PUT = 1
DELETE = 2
DEFAULT_MAX_SEGMENT_SIZE = 64 * 1024 * 1024  # 64 MiB
DEFAULT_COMPACTION_MIN_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_COMPACTION_GARBAGE_RATIO = 0.5
SEGMENT_NAME = re.compile(r"^(\d{8})\.log$")
TEMP_SEGMENT_NAME = re.compile(r"^(\d{8})\.log\.tmp$")
MANIFEST_NAME = "MANIFEST"
TEMP_MANIFEST_NAME = "MANIFEST.tmp"
MANIFEST_MAGIC = "CYMF"
MANIFEST_VERSION = 1


@dataclass(frozen=True)
class Entry:
    segment_id: int
    offset: int
    size: int


def now_ms() -> int:
    return int(time.time() * 1000)


def is_expired(expires_at_ms: int, now: int | None = None) -> bool:
    if expires_at_ms == 0:
        return False
    if now is None:
        now = now_ms()
    return now >= expires_at_ms

class InvalidRecordError(Exception):
    """Stored bytes do not form a valid record."""

class InvalidFileError(Exception):
    """Stored bytes do not form a valid file."""

class IncompleteRecordError(InvalidRecordError):
    """Record ends before checksum, header, or payload is complete."""

class DatabaseLockedError(Exception):
    pass

def fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def flush_and_sync(file: BinaryIO) -> None:
    file.flush()
    os.fsync(file.fileno())

def backup_incomplete_tail(db_path: Path, tail: bytes) -> None:
    # Incomplete does not prove an interrupted append.
    # Keep the dropped bytes before truncating.
    backup_path = db_path.with_name(db_path.name + ".tail")
    with backup_path.open("xb") as backup:
        written = backup.write(tail)
        if written != len(tail):
            raise OSError("Incomplete tail backup write.")
        flush_and_sync(backup)
    fsync_directory(backup_path.parent)

def read_file_header(file: BinaryIO) -> None:
    raw = file.read(FILE_HEADER.size)
    if len(raw) != FILE_HEADER.size:
        raise InvalidFileError("Incomplete file header.")
    magic, version = FILE_HEADER.unpack(raw)
    if magic != MAGIC:
        raise InvalidFileError("Invalid magic bytes.")
    if version != FORMAT_VERSION:
        raise InvalidFileError(f"Unsupported format version: {version}.")


def encode_manifest(segment_ids: list[int]) -> bytes:
    if not segment_ids:
        raise InvalidFileError("Manifest must list at least one segment.")
    previous = 0
    for segment_id in segment_ids:
        if not isinstance(segment_id, int) or isinstance(segment_id, bool) or segment_id <= previous:
            raise InvalidFileError("Manifest segment ids must be strictly increasing.")
        previous = segment_id
    payload = {
        "magic": MANIFEST_MAGIC,
        "version": MANIFEST_VERSION,
        "segments": segment_ids,
    }
    return (json.dumps(payload, indent=2) + "\n").encode("utf-8")


def decode_manifest(data: bytes) -> list[int]:
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise InvalidFileError("Manifest is not valid JSON.") from error
    if not isinstance(payload, dict):
        raise InvalidFileError("Manifest must be a JSON object.")
    if payload.get("magic") != MANIFEST_MAGIC:
        raise InvalidFileError("Invalid manifest magic.")
    if payload.get("version") != MANIFEST_VERSION:
        raise InvalidFileError(f"Unsupported manifest version: {payload.get('version')}.")
    segments = payload.get("segments")
    if not isinstance(segments, list) or not segments:
        raise InvalidFileError("Manifest segment list is invalid.")
    ids: list[int] = []
    previous = 0
    for segment_id in segments:
        if not isinstance(segment_id, int) or isinstance(segment_id, bool) or segment_id <= previous:
            raise InvalidFileError("Manifest segment ids must be strictly increasing.")
        ids.append(segment_id)
        previous = segment_id
    return ids


def validate_key(key: bytes) -> None:
    if not isinstance(key, bytes):
        raise TypeError("Key must be bytes.")
    if not 1 <= len(key) <= MAX_KEY_SIZE:
        raise ValueError(f"Key length must be between 1 and {MAX_KEY_SIZE} bytes.")


def validate_value(value: bytes) -> None:
    if not isinstance(value, bytes):
        raise TypeError("Value must be bytes.")
    if len(value) > MAX_VALUE_SIZE:
        raise ValueError(f"Value must not exceed {MAX_VALUE_SIZE} bytes.")

def encode_record(key: bytes, value: bytes, operation: int, expires_at_ms: int = 0) -> bytes:
    validate_key(key)
    validate_value(value)
    if operation not in (PUT, DELETE):
        raise ValueError("Unknown operation.")
    if not isinstance(expires_at_ms, int):
        raise TypeError("Expiration must be integer")
    if not 0 <= expires_at_ms <= MAX_TIMESTAMP:
        raise ValueError("Expiration is out of bounds")
    if operation == DELETE and value != b"":
        raise ValueError("DELETE records must have an empty value")
    if operation == DELETE and expires_at_ms != 0:
        raise ValueError("DELETE records must not have an expiration")
    
    header = HEADER.pack(operation, len(key), len(value), expires_at_ms)
    body = header + key + value
    checksum = zlib.crc32(body)
    return CHECKSUM.pack(checksum) + body

def read_record(file: BinaryIO) -> tuple[int, bytes, bytes, int] | None:
    # Intended for blocking, buffered regular files.
    offset = file.tell()
    checksum_bytes = file.read(CHECKSUM.size)
    if checksum_bytes == b"":
        return None
    if len(checksum_bytes) != CHECKSUM.size:
        raise IncompleteRecordError(f"Incomplete record checksum at offset {offset}.")
    
    (stored_checksum,) = CHECKSUM.unpack(checksum_bytes)

    header = file.read(HEADER.size)
    if len(header) != HEADER.size:
        raise IncompleteRecordError(f"Incomplete record header at offset {offset}.")

    operation, key_length, value_length, expires_at_ms = HEADER.unpack(header)
    
    if operation not in (PUT, DELETE):
        raise InvalidRecordError("Unknown Operation")
    if not 1 <= key_length <= MAX_KEY_SIZE:
        raise InvalidRecordError(f"Stored key length is out of bounds at offset {offset}.")
    if value_length > MAX_VALUE_SIZE:
        raise InvalidRecordError(f"Stored value length is out of bounds at offset {offset}.")
    if operation == DELETE and value_length != 0:
        raise InvalidRecordError(f"DELETE has a value at offset {offset}")
    if operation == DELETE and expires_at_ms != 0:
        raise InvalidRecordError(f"DELETE has an expiration at offset {offset}")
    key = file.read(key_length)
    value = file.read(value_length)
    if len(key) != key_length or len(value) != value_length:
        raise IncompleteRecordError(f"Incomplete record payload at offset {offset}.")
    
    body = header + key + value

    if zlib.crc32(body) != stored_checksum:
        raise InvalidRecordError(f"Checksum mismatch at offset {offset}; data may be corrupted.")
    
    return operation, key, value, expires_at_ms


class Database:
    def __init__(
        self,
        path: str | Path,
        repair_incomplete_tail: bool = False,
        max_segment_size: int = DEFAULT_MAX_SEGMENT_SIZE,
        compaction_min_bytes: int = DEFAULT_COMPACTION_MIN_BYTES,
        compaction_garbage_ratio: float = DEFAULT_COMPACTION_GARBAGE_RATIO,
    ):
        self.path = Path(path).resolve()

        if not self.path.parent.is_dir():
            raise FileNotFoundError(f"Parent directory does not exist: {self.path.parent}")
        if not isinstance(max_segment_size, int) or max_segment_size <= FILE_HEADER.size:
            raise ValueError("max_segment_size must be an integer larger than the file header.")
        if not isinstance(compaction_min_bytes, int) or compaction_min_bytes < 0:
            raise ValueError("compaction_min_bytes must be a non-negative integer.")
        if not isinstance(compaction_garbage_ratio, (int, float)) or not 0 < compaction_garbage_ratio <= 1:
            raise ValueError("compaction_garbage_ratio must be in (0, 1].")
        
        self._failed = False
        self._closed = True
        self.keydir: dict[bytes, Entry] = {}
        self.repair_incomplete_tail = repair_incomplete_tail
        self.max_segment_size = max_segment_size
        self.compaction_min_bytes = compaction_min_bytes
        self.compaction_garbage_ratio = float(compaction_garbage_ratio)
        self.active_segment_id = 1
        self.segment_ids: list[int] = []
        self.total_bytes = 0
        self.live_bytes = 0
        self._lock_file = self._acquire_lock()

        try:
            self._prepare_database_directory()
            self._read_or_create_manifest()
            self._check_listed_files()
            self._rebuild_keydir()
            self._sync_selected_state()
            self._cleanup_unpublished_files()
            self._refresh_byte_counts()
            self._closed = False
        finally:
            # If startup fails, then release the lock.
            if self._closed:
                self._lock_file.close()

    def _segment_path(self, segment_id: int) -> Path:
        return self.path / f"{segment_id:08d}.log"

    def _temp_segment_path(self, segment_id: int) -> Path:
        return self.path / f"{segment_id:08d}.log.tmp"

    def _manifest_path(self) -> Path:
        return self.path / MANIFEST_NAME

    def _temp_manifest_path(self) -> Path:
        return self.path / TEMP_MANIFEST_NAME

    def _prepare_database_directory(self) -> None:
        created = False
        try:
            self.path.mkdir()
            created = True
        except FileExistsError:
            if not self.path.is_dir():
                raise InvalidFileError(f"Database path is not a directory: {self.path}")
        if created:
            fsync_directory(self.path.parent)

    def _read_or_create_manifest(self) -> None:
        manifest_path = self._manifest_path()
        if manifest_path.exists():
            if not manifest_path.is_file():
                raise InvalidFileError(f"Manifest path is not a file: {manifest_path}")
            self.segment_ids = self._read_manifest()
            return

        for child in self.path.iterdir():
            if SEGMENT_NAME.fullmatch(child.name) is not None:
                raise InvalidFileError("Database has segment files but no manifest.")
            if self._is_temporary_name(child.name):
                raise InvalidFileError("Database has temporary files but no manifest.")
        self._create_segment(1)
        self.segment_ids = [1]
        self._write_manifest(self.segment_ids)

    def _check_listed_files(self) -> None:
        for segment_id in self.segment_ids:
            path = self._segment_path(segment_id)
            if not path.is_file():
                raise InvalidFileError(f"Manifest lists missing segment {path.name}.")

        for child in self.path.iterdir():
            if child.name == MANIFEST_NAME or self._is_temporary_name(child.name):
                if not child.is_file():
                    raise InvalidFileError(f"Unexpected path in database directory: {child.name}")
                continue
            match = SEGMENT_NAME.fullmatch(child.name)
            if match is None or not child.is_file():
                raise InvalidFileError(f"Unexpected path in database directory: {child.name}")

        self.active_segment_id = self.segment_ids[-1]

    def _sync_selected_state(self) -> None:
        with self._segment_path(self.active_segment_id).open("rb") as file:
            os.fsync(file.fileno())
        fsync_directory(self.path)
        fsync_directory(self.path.parent)

    def _is_temporary_name(self, name: str) -> bool:
        return name == TEMP_MANIFEST_NAME or TEMP_SEGMENT_NAME.fullmatch(name) is not None

    def _cleanup_unpublished_files(self) -> None:
        live = set(self.segment_ids)
        removed = False
        for child in list(self.path.iterdir()):
            if self._is_temporary_name(child.name):
                if not child.is_file():
                    raise InvalidFileError(f"Unexpected path in database directory: {child.name}")
                child.unlink()
                removed = True
                continue
            match = SEGMENT_NAME.fullmatch(child.name)
            if match is None:
                continue
            segment_id = int(match.group(1))
            if segment_id in live:
                continue
            if not child.is_file():
                raise InvalidFileError(f"Unexpected path in database directory: {child.name}")
            child.unlink()
            removed = True
        if removed:
            fsync_directory(self.path)

    def _scan_segment_ids(self) -> list[int]:
        ids: list[int] = []
        for child in self.path.iterdir():
            if child.name == MANIFEST_NAME or self._is_temporary_name(child.name):
                if not child.is_file():
                    raise InvalidFileError(f"Unexpected path in database directory: {child.name}")
                continue
            match = SEGMENT_NAME.fullmatch(child.name)
            if match is None or not child.is_file():
                raise InvalidFileError(f"Unexpected path in database directory: {child.name}")
            ids.append(int(match.group(1)))
        ids.sort()
        return ids

    def _read_manifest(self) -> list[int]:
        return decode_manifest(self._manifest_path().read_bytes())

    def _write_manifest(self, segment_ids: list[int]) -> None:
        tmp_path = self._temp_manifest_path()
        if tmp_path.exists():
            raise InvalidFileError(f"Temporary manifest already exists: {tmp_path.name}")
        payload = encode_manifest(segment_ids)
        with tmp_path.open("xb") as file:
            if file.write(payload) != len(payload):
                raise OSError("Incomplete manifest write.")
            flush_and_sync(file)
        os.replace(tmp_path, self._manifest_path())
        fsync_directory(self.path)

    def _allocate_segment_id(self) -> int:
        ids = self._scan_segment_ids()
        for child in self.path.iterdir():
            match = TEMP_SEGMENT_NAME.fullmatch(child.name)
            if match is not None:
                ids.append(int(match.group(1)))
        if not ids:
            return 1
        return max(ids) + 1

    def _create_segment(self, segment_id: int) -> None:
        path = self._segment_path(segment_id)
        tmp_path = self._temp_segment_path(segment_id)
        if path.exists():
            raise InvalidFileError(f"Segment already exists: {path.name}")
        if tmp_path.exists():
            raise InvalidFileError(f"Temporary segment already exists: {tmp_path.name}")
        with tmp_path.open("xb") as file:
            header = FILE_HEADER.pack(MAGIC, FORMAT_VERSION)
            if file.write(header) != len(header):
                raise OSError("Incomplete file-header write.")
            flush_and_sync(file)
        if path.exists():
            raise InvalidFileError(f"Segment already exists: {path.name}")
        os.rename(tmp_path, path)
        fsync_directory(self.path)
    
    def _acquire_lock(self) -> BinaryIO:
        lock_path = self.path.with_name(self.path.name + ".lock")
        lock_file = lock_path.open("a+b")

        try:
            fcntl.flock(
                lock_file.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except OSError as error:
            lock_file.close()
            if error.errno in (errno.EACCES, errno.EAGAIN):
                raise DatabaseLockedError(
                    f"Another application instance is using this database - {self.path}"
                ) from error
            raise
        return lock_file

    def _ensure_usable(self) -> None:
        if self._closed:
            raise RuntimeError("Database is closed.")
        
        if self._failed:
            raise RuntimeError("Database is in a failed state; recovery is required.")

    def _refresh_byte_counts(self) -> None:
        self.total_bytes = sum(
            self._segment_path(segment_id).stat().st_size
            for segment_id in self.segment_ids
        )
        self.live_bytes = sum(entry.size for entry in self.keydir.values())

    def _maybe_rotate(self, record_size: int) -> None:
        active_path = self._segment_path(self.active_segment_id)
        size = active_path.stat().st_size

        has_records = size > FILE_HEADER.size
        would_exceed = size + record_size > self.max_segment_size

        if not has_records or not would_exceed:
            return

        next_id = self._allocate_segment_id()
        try:
            self._create_segment(next_id)
        except (OSError, InvalidFileError):
            # Publication may have left a temp or renamed segment on disk.
            self._failed = True
            raise
        self.segment_ids.append(next_id)
        self.active_segment_id = next_id
        self.total_bytes += FILE_HEADER.size
        try:
            self._write_manifest(self.segment_ids)
        except (OSError, InvalidFileError):
            self._failed = True
            raise

    def _append_record(self, record: bytes) -> Entry:
        try:
            self._maybe_rotate(len(record))
            with self._segment_path(self.active_segment_id).open("r+b") as file:
                file.seek(0, os.SEEK_END)
                offset = file.tell()
                written = file.write(record)
                if written != len(record):
                    raise OSError("Incomplete record write.")
                flush_and_sync(file)
        except (OSError, InvalidFileError):
            self._failed = True
            raise

        self.total_bytes += len(record)
        return Entry(self.active_segment_id, offset, len(record))

    def _maybe_compact(self) -> None:
        if self.total_bytes < self.compaction_min_bytes:
            return
        header_bytes = len(self.segment_ids) * FILE_HEADER.size
        garbage_bytes = self.total_bytes - self.live_bytes - header_bytes
        if garbage_bytes <= 0:
            return
        if garbage_bytes / self.total_bytes < self.compaction_garbage_ratio:
            return
        self.compact()
    
    def put(self, key: bytes, value: bytes, ttl_ms: int | None = None) -> None:
        self._ensure_usable()
        expires_at_ms = 0
        if ttl_ms is not None:
            if not isinstance(ttl_ms, int):
                raise TypeError("TTL must be an integer.")
            if ttl_ms < 0:
                raise ValueError("TTL must not be negative.")
            expires_at_ms = now_ms() + ttl_ms
            if expires_at_ms > MAX_TIMESTAMP:
                raise ValueError("Expiration is out of bounds")
        record = encode_record(key, value, PUT, expires_at_ms)
        old = self.keydir.get(key)
        entry = self._append_record(record)
        self.keydir[key] = entry
        if old is None:
            self.live_bytes += entry.size
        else:
            self.live_bytes += entry.size - old.size
        self._maybe_compact()

    def delete(self, key: bytes) -> None:
        self._ensure_usable()
        record = encode_record(key, b"", DELETE)
        old = self.keydir.get(key)
        self._append_record(record)
        self.keydir.pop(key, None)
        if old is not None:
            self.live_bytes -= old.size
        self._maybe_compact()
    
    def get(self, key: bytes) -> bytes | None:
        self._ensure_usable()
        validate_key(key)
        entry = self.keydir.get(key)
        if entry is None:
            return None

        value, expires_at_ms = self._read_validated_put(key, entry)
        if is_expired(expires_at_ms):
            self.keydir.pop(key, None)
            self.live_bytes -= entry.size
            return None
        return value

    def _read_validated_put(self, key: bytes, entry: Entry) -> tuple[bytes, int]:
        try:
            with self._segment_path(entry.segment_id).open("rb") as file:
                file.seek(entry.offset)
                record = read_record(file)
        except OSError:
            self._failed = True
            raise
        if record is None:
            raise InvalidRecordError(
                f"Keydir points to EOF in segment {entry.segment_id} at offset {entry.offset}."
            )
        operation, stored_key, value, expires_at_ms = record
        if operation != PUT:
            raise InvalidRecordError(
                f"Keydir points to a non-PUT record in segment {entry.segment_id} at offset {entry.offset}."
            )
        if stored_key != key:
            raise InvalidRecordError(
                f"Key mismatch in segment {entry.segment_id} at offset {entry.offset}."
            )
        return value, expires_at_ms

    def compact(self) -> None:
        self._ensure_usable()
        try:
            self._compact()
        except (OSError, InvalidFileError, InvalidRecordError):
            self._failed = True
            raise

    def _compact(self) -> None:
        compact_now_ms = now_ms()
        new_keydir: dict[bytes, Entry] = {}
        new_segment_ids: list[int] = []
        writer_id: int | None = None
        writer_file: BinaryIO | None = None
        writer_tmp: Path | None = None
        writer_size = 0

        def finish_writer() -> None:
            nonlocal writer_id, writer_file, writer_tmp, writer_size
            if writer_file is None or writer_id is None or writer_tmp is None:
                return
            flush_and_sync(writer_file)
            writer_file.close()
            path = self._segment_path(writer_id)
            if path.exists():
                raise InvalidFileError(f"Segment already exists: {path.name}")
            os.rename(writer_tmp, path)
            new_segment_ids.append(writer_id)
            writer_id = None
            writer_file = None
            writer_tmp = None
            writer_size = 0

        def start_writer() -> None:
            nonlocal writer_id, writer_file, writer_tmp, writer_size
            finish_writer()
            writer_id = self._allocate_segment_id()
            writer_tmp = self._temp_segment_path(writer_id)
            path = self._segment_path(writer_id)
            if path.exists() or writer_tmp.exists():
                raise InvalidFileError(f"Segment already exists: {path.name}")
            writer_file = writer_tmp.open("xb")
            header = FILE_HEADER.pack(MAGIC, FORMAT_VERSION)
            if writer_file.write(header) != len(header):
                raise OSError("Incomplete file-header write.")
            writer_size = FILE_HEADER.size

        def append_live(record: bytes) -> Entry:
            nonlocal writer_size
            if (
                writer_file is None
                or (
                    writer_size > FILE_HEADER.size
                    and writer_size + len(record) > self.max_segment_size
                )
            ):
                start_writer()
            assert writer_file is not None and writer_id is not None
            offset = writer_size
            written = writer_file.write(record)
            if written != len(record):
                raise OSError("Incomplete record write.")
            writer_size += len(record)
            return Entry(writer_id, offset, len(record))

        try:
            # copy
            for key, entry in self.keydir.items():
                value, expires_at_ms = self._read_validated_put(key, entry)
                if is_expired(expires_at_ms, compact_now_ms):
                    continue
                record = encode_record(key, value, PUT, expires_at_ms)
                new_keydir[key] = append_live(record)
            finish_writer()

            # sync
            active_id = self._allocate_segment_id()
            self._create_segment(active_id)
            new_segment_ids.append(active_id)
            fsync_directory(self.path)

            # publish
            old_segment_ids = list(self.segment_ids)
            self._write_manifest(new_segment_ids)

            # switch
            self.keydir = new_keydir
            self.segment_ids = new_segment_ids
            self.active_segment_id = active_id

            # cleanup
            for segment_id in old_segment_ids:
                self._segment_path(segment_id).unlink()
            fsync_directory(self.path)
            self._refresh_byte_counts()
        except Exception:
            if writer_file is not None:
                writer_file.close()
            raise

    def _rebuild_keydir(self) -> None:
        rebuilt: dict[bytes, Entry] = {}
        replay_now_ms = now_ms()
        if not self.segment_ids:
            raise InvalidFileError("Database directory has no segments.")

        for index, segment_id in enumerate(self.segment_ids):
            is_newest = index == len(self.segment_ids) - 1
            repair = self.repair_incomplete_tail and is_newest
            self._replay_segment(segment_id, rebuilt, replay_now_ms, repair)

        self.active_segment_id = self.segment_ids[-1]
        self.keydir = rebuilt

    def _replay_segment(
        self,
        segment_id: int,
        rebuilt: dict[bytes, Entry],
        replay_now_ms: int,
        repair: bool,
    ) -> None:
        mode = "r+b" if repair else "rb"
        with self._segment_path(segment_id).open(mode) as file:
            read_file_header(file)
            last_good_end = file.tell()
            while True:
                try:
                    record = read_record(file)
                except IncompleteRecordError:
                    if not repair:
                        raise
                    file.seek(last_good_end)
                    tail = file.read()
                    backup_incomplete_tail(self.path, tail)
                    file.seek(last_good_end)
                    file.truncate()
                    flush_and_sync(file)
                    break

                if record is None:
                    break
                operation, key, _, expires_at_ms = record
                record_size = file.tell() - last_good_end
                if operation == PUT:
                    if is_expired(expires_at_ms, replay_now_ms):
                        rebuilt.pop(key, None)
                    else:
                        rebuilt[key] = Entry(segment_id, last_good_end, record_size)
                else:
                    rebuilt.pop(key, None)
                last_good_end = file.tell()

    def close(self) -> None:
        if self._closed:
            return

        self._closed = True
        self._lock_file.close()


    def __enter__(self):
        self._ensure_usable()
        return self
        
    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

def run_tests() -> None:
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        path = Path(directory) / "test.db"
        db = Database(path)

        db.put(b"key1", b"value1")
        assert db.get(b"key1") == b"value1"
        db.put(b"key2", b"value2")
        db.put(b"key1", b"value3")
        db.put(b"empty", b"")
        db.put(b"binary", b"a\n\x00b")
        assert db.get(b"key1") == b"value3"
        assert db.get(b"key2") == b"value2"
        assert db.get(b"empty") == b""
        assert db.get(b"binary") == b"a\n\x00b"
        assert db.get(b"missing") is None

        try:
            db.put(b"", b"invalid")
        except ValueError:
            pass
        else:
            raise AssertionError("Empty key should be rejected.")
        assert db.get(b"key1") == b"value3"

        # Sequential reopening only. Do not keep using both instances.
        db.close()
        reopened = Database(path)
        assert reopened.get(b"key1") == b"value3"
        assert reopened.get(b"empty") == b""
        assert reopened.get(b"binary") == b"a\n\x00b"
        reopened.close()

        # Dedicated disposable directory: startup rejects a truncated record.
        broken_path = Path(directory) / "broken.db"
        broken_path.mkdir()
        (broken_path / "00000001.log").write_bytes(
            FILE_HEADER.pack(MAGIC, FORMAT_VERSION) +
            encode_record(b"key", b"value", PUT)[:-1]
        )
        (broken_path / "MANIFEST").write_bytes(encode_manifest([1]))
        try:
            Database(broken_path)
        except InvalidRecordError:
            pass
        else:
            raise AssertionError("Truncated record should be rejected.")
        first = Database(path)
        try:
            second = Database(path)
        except DatabaseLockedError:
            pass
        else:
            second.close()
            raise AssertionError("Second open should fail.")
        first.close()

        ttl_path = Path(directory) / "ttl.db"
        ttl_db = Database(ttl_path)
        ttl_db.put(b"ttl-key", b"ttl-val", ttl_ms=20)
        assert ttl_db.get(b"ttl-key") == b"ttl-val"
        time.sleep(0.05) # 50 ms
        assert ttl_db.get(b"ttl-key") is None
        ttl_db.close()

        rotate_path = Path(directory) / "rotate.db"
        rotate_db = Database(rotate_path, max_segment_size=64)
        rotate_db.put(b"rot-a", b"value-a")
        rotate_db.put(b"rot-b", b"value-b")
        rotate_db.put(b"rot-c", b"value-c")
        assert rotate_db.get(b"rot-a") == b"value-a"
        assert rotate_db.get(b"rot-b") == b"value-b"
        assert rotate_db.get(b"rot-c") == b"value-c"
        assert rotate_db.active_segment_id > 1
        rotate_db.close()
        rotate_reopened = Database(rotate_path, max_segment_size=64)
        assert rotate_reopened.get(b"rot-a") == b"value-a"
        assert rotate_reopened.get(b"rot-b") == b"value-b"
        assert rotate_reopened.get(b"rot-c") == b"value-c"
        rotate_reopened.close()

        leftover_path = Path(directory) / "leftover.db"
        leftover_db = Database(leftover_path)
        leftover_db.put(b"keep", b"value")
        leftover_db.close()
        (leftover_path / "00000002.log.tmp").write_bytes(b"CY")
        leftover_reopened = Database(leftover_path)
        assert leftover_reopened.get(b"keep") == b"value"
        assert not (leftover_path / "00000002.log.tmp").exists()
        leftover_reopened.close()

        fail_path = Path(directory) / "publish-fail.db"
        fail_db = Database(fail_path, max_segment_size=64)
        fail_db.put(b"rot-a", b"value-a")
        original_rename = os.rename

        def fail_rename(src, dst):
            raise OSError("segment publication failed")

        os.rename = fail_rename
        try:
            try:
                fail_db.put(b"rot-b", b"value-b")
            except OSError:
                pass
            else:
                raise AssertionError("Failed publication should surface.")
            try:
                fail_db.get(b"rot-a")
            except RuntimeError:
                pass
            else:
                raise AssertionError("Failed publication must stop further operations.")
        finally:
            os.rename = original_rename
            fail_db.close()

        compact_path = Path(directory) / "compact.db"
        compact_db = Database(compact_path, max_segment_size=80)
        compact_db.put(b"keep", b"value-1")
        compact_db.put(b"drop", b"gone")
        compact_db.put(b"keep", b"value-2")
        compact_db.put(b"ttl", b"soon", ttl_ms=20)
        compact_db.delete(b"drop")
        time.sleep(0.05)
        before_bytes = compact_db.total_bytes
        compact_db.compact()
        assert compact_db.get(b"keep") == b"value-2"
        assert compact_db.get(b"drop") is None
        assert compact_db.get(b"ttl") is None
        assert compact_db.total_bytes < before_bytes
        assert (compact_path / "MANIFEST").is_file()
        compact_db.close()
        compact_reopened = Database(compact_path, max_segment_size=80)
        assert compact_reopened.get(b"keep") == b"value-2"
        assert compact_reopened.get(b"drop") is None
        compact_reopened.close()

        orphan_path = Path(directory) / "orphan.db"
        orphan_db = Database(orphan_path)
        orphan_db.put(b"keep", b"value")
        orphan_db.close()
        (orphan_path / "00000002.log").write_bytes(FILE_HEADER.pack(MAGIC, FORMAT_VERSION))
        (orphan_path / "MANIFEST.tmp").write_bytes(b"CY")
        orphan_reopened = Database(orphan_path)
        assert orphan_reopened.get(b"keep") == b"value"
        assert not (orphan_path / "00000002.log").exists()
        assert not (orphan_path / "MANIFEST.tmp").exists()
        orphan_reopened.close()

        missing_manifest_path = Path(directory) / "no-manifest.db"
        missing_manifest_path.mkdir()
        (missing_manifest_path / "00000001.log").write_bytes(
            FILE_HEADER.pack(MAGIC, FORMAT_VERSION) +
            encode_record(b"keep", b"value", PUT)
        )
        try:
            Database(missing_manifest_path)
        except InvalidFileError:
            pass
        else:
            raise AssertionError("Existing segments without a manifest should be rejected.")
        assert (missing_manifest_path / "00000001.log").is_file()

        missing_listed_path = Path(directory) / "missing-listed.db"
        missing_listed_db = Database(missing_listed_path)
        missing_listed_db.put(b"keep", b"value")
        missing_listed_db.close()
        (missing_listed_path / "MANIFEST").write_bytes(encode_manifest([2]))
        try:
            Database(missing_listed_path)
        except InvalidFileError:
            pass
        else:
            raise AssertionError("Manifest listing a missing segment should be rejected.")
        assert (missing_listed_path / "00000001.log").is_file()

        expired_put_path = Path(directory) / "expired-put.db"
        expired_put_db = Database(
            expired_put_path,
            compaction_min_bytes=1,
            compaction_garbage_ratio=0.1,
        )
        expired_put_db.put(b"keep", b"value")
        expired_put_db.put(b"gone", b"soon", ttl_ms=0)
        expired_put_db.close()

        failed_open_path = Path(directory) / "failed-open.db"
        failed_open_db = Database(failed_open_path)
        failed_open_db.put(b"keep", b"value")
        failed_open_db.close()
        live_log = failed_open_path / "00000001.log"
        live_log.write_bytes(live_log.read_bytes()[:-1])
        (failed_open_path / "00000002.log").write_bytes(FILE_HEADER.pack(MAGIC, FORMAT_VERSION))
        (failed_open_path / "00000003.log.tmp").write_bytes(b"CY")
        (failed_open_path / "MANIFEST.tmp").write_bytes(b"CY")
        before_failed_open = sorted(child.name for child in failed_open_path.iterdir())
        try:
            Database(failed_open_path)
        except InvalidRecordError:
            pass
        else:
            raise AssertionError("Truncated live segment should be rejected.")
        after_failed_open = sorted(child.name for child in failed_open_path.iterdir())
        assert after_failed_open == before_failed_open

    print("All tests passed.")


if __name__ == "__main__":
    run_tests()
