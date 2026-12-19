import struct
from pathlib import Path

# What we will store? [key length, value length, key, value]

HEADER = struct.Struct('>II')
MAX_KEY_SIZE = 64 * 1024  # 64 KB
MAX_VALUE_SIZE = 1024 * 1024  # 1 MB

class InvalidRecordError(Exception):
    pass

def validate_key(key: bytes):
    if not isinstance(key, bytes):
        raise InvalidRecordError("Key must be bytes.")
    if not (1 <= len(key) <= MAX_KEY_SIZE):
        raise InvalidRecordError(f"Key length {len(key)} is out of bounds (1-{MAX_KEY_SIZE}).")

def validate_value(value: bytes):
    if not isinstance(value, bytes):
        raise InvalidRecordError("Value must be bytes.")
    if len(value) > MAX_VALUE_SIZE:
        raise InvalidRecordError(f"Value length {len(value)} exceeds maximum allowed length of {MAX_VALUE_SIZE}.")

def encode_record(key: bytes, value: bytes) -> bytes:
    validate_key(key)
    validate_value(value)

    key_length = len(key)
    value_length = len(value)

    header = HEADER.pack(key_length, value_length)
    return header + key + value

def decode_record(file) -> tuple[bytes, bytes] | None:
    header = file.read(HEADER.size)
    if header == b"":
        return None # EOF
    if len(header) != HEADER.size:
        raise InvalidRecordError("Incomplete header read from file.")
    key_length, value_length = HEADER.unpack(header)
    if not (1 <= key_length <= MAX_KEY_SIZE):
        raise InvalidRecordError(f"Key length {key_length} is out of bounds (1-{MAX_KEY_SIZE}).")
    if value_length > MAX_VALUE_SIZE:
        raise InvalidRecordError(f"Value length {value_length} exceeds maximum allowed length of {MAX_VALUE_SIZE}.")
    
    key = file.read(key_length) # cursor now after length
    value = file.read(value_length)

    if len(key) != key_length or len(value) != value_length:
        raise InvalidRecordError("Incomplete record read from file.")
    
    return key, value


class Database:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)
        self.keydir : dict[bytes, int] = {}
        self._rebuild_keydir()
    
    def put(self, key: bytes, value: bytes) -> int:
        record = encode_record(key, value)
        with self.path.open('ab') as f:
            offset = f.tell()
            written = f.write(record)
            if written != len(record):
                raise IOError("Failed to write the complete record to the file.")
        # closing the file could raise error sometimes,
        # so update the keydir after closing the file
        self.keydir[key] = offset
        return self.keydir[key]
    
    def get(self, key: bytes) -> bytes | None:
        validate_key(key)
        offset = self.keydir.get(key)
        if offset is None:
            return None
        
        with self.path.open('rb') as f:
            f.seek(offset)
            record = decode_record(f)
            if record is None:
                raise InvalidRecordError(f"KeyDir points to EOF at offset {offset}, which is invalid.")
            
            stored_key, stored_value = record
            if stored_key != key:
                raise InvalidRecordError("Key mismatch in stored record.")
            return stored_value
    
    def _rebuild_keydir(self):
        self.keydir.clear()
        with self.path.open('rb') as f:
            while True:
                offset = f.tell()
                record = decode_record(f)
                if record is None:
                    break
                key, _ = record
                self.keydir[key] = offset

from tempfile import TemporaryDirectory

with TemporaryDirectory() as tmpdir:
    path = Path(tmpdir) / "test.db"
    db = Database(path)
    db.put(b"key1", b"value1")
    db.put(b"key2", b"value2")
    db.put(b"key1", b"value3") 

    assert db.get(b"key1") == b"value3"
    assert db.get(b"key2") == b"value2"
    assert db.get(b"missing") is None
    
    reopened = Database(path)
    assert reopened.get(b"key1") == b"value3"
    print("All tests passed.")