# CycleDB - Disk Based Key Value Store!

- [ ] Naive store and get data
    1. Append only log
    2. Read entire file - even for missing records
    3. Freq updates would increase log size.

- [ ] Introduce an in-memory index (key -> file offset)

- [ ] Use checksum to detect corrupted records

- [ ] TTL (Lazy expiration for now, background thread later if needed)

- [ ] Crash recovery (Rebuild in-memory index by replaying the log)

- [ ] Log compaction (Remove stale records and reclaim disk space)