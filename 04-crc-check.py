# Checksum encoding the key and value using CRC32.
import zlib
import struct

CHECKSUM = struct.Struct(">I") # 4 bytes
HEADER = struct.Struct(">II") # 8 bytes: key length, value length

def encode(key, value):
    header = HEADER.pack(len(key), len(value))
    body = header + key + value # concat
    checksum = zlib.crc32(body) # returns an integer
    print(f"Checksum: {checksum}")
    return CHECKSUM.pack(checksum) + body # pack that checksum + body

def decode(encoded_record) -> (bytes, bytes):
    checksum_bytes = encoded_record[:CHECKSUM.size]
    body = encoded_record[CHECKSUM.size:]
    stored_checksum, = CHECKSUM.unpack(checksum_bytes)
    calculated_checksum = zlib.crc32(body)
    if stored_checksum != calculated_checksum:
        raise ValueError("Checksum does not match, data may be corrupted.")
    header = body[:HEADER.size]
    key_length, value_length = HEADER.unpack(header)
    key = body[HEADER.size:HEADER.size + key_length]
    value = body[HEADER.size + key_length:HEADER.size + key_length + value_length]
    return key, value

key = b"username"
value = b"john"
encoded_record = encode(key, value)
decoded_key, decoded_value = decode(encoded_record)
print(f"Decoded Key: {decoded_key}, Decoded Value: {decoded_value}")
