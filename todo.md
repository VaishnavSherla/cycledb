# CycleDB - Disk Based Key Value Store!

- [x] Naive put n get
  1. Append-only log.
  2. Initially scanned entire file, even for missing keys.
  3. Frequent updates increase log size.
- [x] Length-prefixed key-value records
  1. [key len: 4 bytes][value len: 4 bytes][key][value].
  2. Validate lengths n reject incomplete records.
- [x] In-memory index (key -> latest record offset)
  1. Rebuild by replaying log on startup.
  2. Seek directly to record for get.
- [x] Sync writes before updating index
  1. write -> flush -> fsync -> close -> update keydir.
  2. Stop using instance after write I/O failure.
- [x] Checksums to detect corrupted records
- [x] File header with magic bytes n format version
- [x] Crash recovery
  1. Define incomplete-tail recovery policy.
  2. Don't silently discard corrupted records.
  3. Backup incomplete tail before truncate.
  4. Directory sync for durable file creation.
- [ ] Single-writer locking
- [ ] Delete using tombstones
- [ ] TTL
  1. Lazy expiration first.
  2. Background cleanup later if needed.
- [ ] Log rotation into multiple files
- [ ] Log compaction
  1. Remove stale records n reclaim disk space.
  2. Safely handle tombstones n expired records.
  3. Publish compacted files crash-safely.
- [ ] Failure-injection n crash-recovery tests