- Read and write to files
    1. fsync for durability
    2. seek to move cursor, tell (for grabbing curr position)
    3. Flush data before reading

- We should make our file describe it's own boundaries by introducing metadata.
    1. We can go for something like length prefixed record
        [value len: 4 bytes][value: that many bytes]
    2. Big-endian versus little-endian
        - Big endian puts MSB first, Lil endian puts LSB first.
        - It changes the byte order - not the bits inside each byte. use > (big) <(lil)
        - The hex dump is easy to read, because it follows the written order, we can choose anything rather than computer's native layout, which would corrupt data if we send data out. Network byte order is Big-endian so use it for normal ones.
        - Neither is faster, conversion between byte orders can add overhead
    3. Missing vs Empty
        None -> no next record
        b"" -> Empty record which is a valid one containing empty value
        Never use if not val -> because it returns true for both of these.

