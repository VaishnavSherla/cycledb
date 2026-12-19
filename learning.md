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