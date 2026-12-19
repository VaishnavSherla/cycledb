from pathlib import Path

path = Path("data/experiment.data")

# Multiple options
# wb (write binary, data overwrite, create if not exists)
# wb+ (write binary, data overwrite, create if not exists, read)
# rb (read binary, no data overwrite, must exist)
# rb+ (read binary, no data overwrite, create if not exists)

with path.open("wb+") as f:
    first_offset = f.tell()
    first_length = f.write(b"xd") # returns no.of bytes written

    second_offset = f.tell()
    second_length = f.write(b"Goodbye, world!")

    print(f"First offset: {first_offset}, length: {first_length}")
    print(f"Second offset: {second_offset}, length: {second_length}")

    # flush is not necessary in this case, because the file is opened in "wb+" mode, which allows reading and writing. However, it's a good practice to flush the buffer before reading the data.
    # flush pushes it's in memory buffer to OS.
    # it doesn't guarantee that data is written to disk, it ensures that the data is handed to Operating System for writing to disk.
    # for durable writes, you can use os.fsync(f.fileno()). - fileno returns FD
    f.flush()
    
    # move the file pointer to the first offset
    f.seek(first_offset)
    first_data = f.read(first_length)

    f.seek(second_offset)
    second_data = f.read(second_length)
    
    assert first_data == b"xd"
    assert second_data == b"Goodbye, world!"

    print(f"First data: {first_data}")
    print(f"Second data: {second_data}")

with path.open("rb") as f:
    f.seek(second_offset)
    print(f.read(second_length))