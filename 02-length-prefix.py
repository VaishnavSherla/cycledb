import struct

# Struct >I -> unsigned int (4 bytes)
LENGTH_PREFIX_FORMAT = '>I'  # Big-endian unsigned int (4 bytes)

LENGTH_CODEC = struct.Struct(LENGTH_PREFIX_FORMAT)

MAX_LENGTH = 1024 * 1024  # 1 MB

class InvalidRecordError(Exception):
    """Raised when a record is invalid."""
    pass

def encode_record(record: bytes) -> bytes:
    """Encodes a record with a length prefix."""
    length = len(record)
    if length > MAX_LENGTH:
        raise InvalidRecordError(f"Record length {length} exceeds maximum allowed length of {MAX_LENGTH}.")
    return LENGTH_CODEC.pack(length) + record

def decode_record(file) -> bytes | None:
    header = file.read(LENGTH_CODEC.size) # Read the length prefix
    if header == b'':  # End of file
        return None
    if header is None or len(header) < LENGTH_CODEC.size:
        raise InvalidRecordError("Incomplete length prefix read from file.")
    
    (value_length,) = LENGTH_CODEC.unpack(header)  # Unpack the length prefix
    if value_length > MAX_LENGTH:
        raise InvalidRecordError(f"Record length {value_length} exceeds maximum allowed length of {MAX_LENGTH}.")
    record = file.read(value_length)
    if len(record) != value_length:
        raise InvalidRecordError("Incomplete record data read from file.")
    return record

values = [
    b"xd",
    b"hello world",
    b"",
    b"a" * 1024 * 1024 * 2
]

with open("data/records.data", "wb") as file:
    for value in values:
        try:
            encoded_record = encode_record(value)
            file.write(encoded_record)
        except InvalidRecordError as e:
            print(f"Error encoding record: {e}")

recovered = []
with open("data/records.data", "rb") as file:
    while True:
        record_offset = file.tell()
        value = decode_record(file)
        if value is None:
            break
        recovered.append(value)
        print(f"Recovered record at offset {record_offset}: {value}")

