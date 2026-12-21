- Read n write files
    1. write() -> writes to Python's buffer.
    2. flush() -> sends buffered data to OS.
    3. fsync() -> asks OS to sync file to storage.
    4. Order: write -> flush -> fsync -> close -> update keydir.
    5. tell() -> current byte offset. seek(offset) -> move cursor.
    6. Flush pending writes before switching to reading. Not needed before every read.
    7. ab -> append, rb -> read, wb -> clears existing file.

- File should describe its own boundaries using metadata
    1. Length-prefixed record: [value len: 4 bytes][value].
    2. For KV: [key len: 4][value len: 4][key][value].
    3. struct.Struct(">II") -> two unsigned 4-byte integers.
    4.Record size = 8 + len(key) + len(value).

- Big-endian vs little-endian 
    1. Big -> most significant byte first. Little -> least significant byte first.
    2. Changes the byte order - not the bits inside each byte.
    3. (>) big, (<) little. Pick one explicitly; don't depend on native layout.
    4. Network byte order is big-endian, and hex dumps are easier to read in big-endian. Either format works for our code.

- Missing vs Empty
    1. `None` -> missing key / no next record.
    2. `b""` -> empty record, which is valid and contains an empty value.
    3. Use `is None`, not `if not value`.
    4. The same applies to offsets: `0` is a valid offset, not a missing one. 

- Keydir = in-memory index
    1. key -> latest record offset.
    2. Updates append new records; old ones stay.
    3. Startup scans file to rebuild keydir.
    4. Get -> lookup offset, seek, read record.

- Errors n limits
    1. Partial header/value -> error, not clean EOF.
    2. Failed write -> stop using instance; outcome may be uncertain.
    3. fsync doesn't make writes atomic.

- Checksums
    1. Detects corruption, it does not fix or prevent it.
    2. CRC32 is calculated from record data, usually key and value, maybe header fields too.
    3. On read, calculate again and compare with stored checksum.
    4. Mismatch -> data may be corrupted or layout/endianness is wrong.

- File header
  1. [magic: 4 bytes][version: 4 bytes], once at file start.
  2. Magic identifies our format; version identifies its layout.
  3. Validate before rebuilding keydir.
  4. First record now starts at offset 8.
  5. Reject unsupported files; don't silently rewrite them.

- Crash recovery
  After a crash, the last put might have been cut off mid-write. So on startup we walk the file from the beginning and keep every record that is fully there and checks out. After each good record we remember where it ended. That spot is last_good_end.

  If we hit the real end of the file with nothing leftover, we're done. If a record is complete but the checksum is wrong, or the lengths are nonsense, that's corruption. We stop and error. We don't chop the file.

  If the file just dies in the middle of a record — half a checksum, half a header, half a value — that's an incomplete tail. By default we refuse to open it. We don't assume those leftover bytes are junk.

  Repair is opt-in. If we do repair, we first save the leftover bytes, then cut the file back to last_good_end, then flush and fsync so the shorter file is actually on disk.

- Incomplete-tail backup
  A short last record does not prove the write was interrupted. The disk could also have lost the end of a record that used to be complete. Once we truncate, those leftover bytes are gone, so we copy them first into `<db>.tail`.

  We only copy the tail, not the whole DB. Repair never touches anything before last_good_end, and the leftover piece is at most one record, so this stays cheap even if the file is huge.

  Save the tail, flush it, fsync it, then fsync the parent directory so the backup file actually exists after a crash. Only after that do we truncate the DB. If saving the tail fails, we leave the original file alone.

- Directory sync
  The bytes in a file and the filename in the folder are stored separately. fsync on the file pushes the bytes to disk. It does not promise the name is saved too.

  So when we create a new DB file we write the header, flush, fsync the file, then fsync the parent directory. Otherwise a crash can leave the header on disk with no filename, or a filename pointing at missing data.

  For now the parent folder has to already exist. Making new folders is a separate problem, because each new folder name would also need a sync.

  A normal put only appends to a file that already has a name, so syncing the file is enough.

  On Linux we open the parent directory and fsync that. Windows directory flush is skipped for now.

- Single-writer lock
  1. Only one instance should own an open CycleDB at a time.
  2. Multiple instances have separate keydirs. Concurrent writes can leave indexes stale or corrupt the log, so locking only during writes isn’t enough.
  3. Why a separate lock file instead of `flock()` on `cycle.db`?
     * Rotation n compaction may replace data files. A separate lock file gives us one stable ownership target.
     * Same `flock()`, just applied to a file that stays unchanged while data files come n go.
  4. The OS holds the actual lock. The `.lock` file existing doesn’t mean it’s locked.
  5. Hold the lock until `close()`. Don’t delete or replace the lock file.

- Delete using tombstones
  1. Removing keydir entry alone doesn't persist deletion.
  2. Append DELETE record, sync, then remove from keydir.
  3. Replay PUT -> set offset; DELETE -> remove key.
  4. Empty value isn't deletion; operation field distinguishes them.
  5. Old bytes stay until compaction.

- TTL
  1. Store absolute expiration timestamp; 0 -> no TTL, so it survives restart.
  2. Lazy expiration -> check deadline during get().
  3. Expired bytes stay until compaction.

- Log rotation
  1. Split log into numbered segments.
  2. One active segment; older ones would become immutable.
  3. Keydir -> key to (segment ID, offset).
  4. Rotate before exceeding target; oversized record gets its own segment.
  5. Replay segments oldest to newest.

- Flush n fsync
  1. flush() pushes Python's buffer to the OS.
  2. fsync() asks the OS to persist that file.
  3. Keep them together so a durable write is one step.

- Manifest
  1. JSON file listing the live segment IDs, oldest to newest.
  2. Directory listing alone is not enough after compaction, because leftover files can remain.
  3. Write MANIFEST.tmp, flush n fsync, replace MANIFEST, then fsync the directory.
  4. The replace is the commit point. Crash before it keeps the old segments; crash after it keeps the new ones.
  5. Existing `.log` files with no manifest -> reject. Only a fresh empty directory is initialized automatically.
  6. Open order: read manifest, check listed files, replay, sync, then clean up leftovers.
  7. Invalid JSON, wrong magic/version, or a bad segment list -> reject.

- Log compaction
  1. Copy live PUTs into new segments. Drop stale values, tombstones, n expired keys.
  2. Build a new keydir while writing those segments, then swap it in after the manifest is durable.
  3. Order: write replacement segments, flush n fsync, fsync dir, publish manifest, switch keydir, delete originals, fsync dir.
  4. After the new segments exist, measure total bytes from the files. Don't keep those totals while copying.
  5. Compact when dead bytes are a large share of the log, and the log is big enough to be worth rewriting.
  6. Startup deletes unpublished temps n any `.log` files missing from the manifest only after a successful open.
