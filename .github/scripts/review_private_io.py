"""Bounded content-addressed files inside an established owner-private runtime.

Callers own payload schemas, identities, inventory limits and recovery policy.
This module authorizes no verdict or remote write. The trusted runtime root must
already exist; callers must validate directory ownership/ACLs during provisioning.
POSIX syncs directory entries. Windows supports file fsync and process-restart
recovery here, without an equivalent power-loss directory durability claim.
"""
import hashlib
import os
import stat


def sync_directory(directory):
    if os.name == 'nt':
        return
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    try:
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ValueError('Not a private state directory')
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def ensure_private_directory(runtime, directory):
    """Sync contained directories; restore owner access only on new POSIX ones."""
    current = runtime
    chain = [runtime]
    for component in directory.relative_to(runtime).parts:
        current = current / component
        created = False
        try:
            current.mkdir(mode=0o700)
            created = True
        except FileExistsError:
            pass
        if current.is_symlink() or not current.is_dir() or not current.resolve().is_relative_to(runtime.resolve()):
            raise ValueError('Private state directory escaped its runtime')
        if created and os.name != 'nt':
            os.chmod(current, 0o700, follow_symlinks=False)
        chain.append(current)
    for current in reversed(chain):
        sync_directory(current)


def validate_bound(max_bytes):
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError('An explicit nonnegative byte limit is required')


def read_synced_record(path, max_bytes):
    """Read a SHA256-named regular file, validating and resyncing before use."""
    validate_bound(max_bytes)
    if path.is_symlink():
        raise ValueError('Private record cannot be a symlink')
    descriptor = os.open(path, os.O_RDWR | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(descriptor, 'r+b') as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            raise ValueError('Invalid private record file')
        if os.name != 'nt' and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
            raise ValueError('Private record is not owner-private')
        raw = bytearray()
        while len(raw) <= max_bytes:
            chunk = stream.read(min(65536, max_bytes - len(raw) + 1))
            if not chunk:
                break
            raw.extend(chunk)
        raw = bytes(raw)
        if len(raw) > max_bytes or hashlib.sha256(raw).hexdigest() != path.stem:
            raise ValueError('Private record content digest mismatch')
        os.fsync(stream.fileno())
    sync_directory(path.parent)
    return raw


def write_private_record(runtime, directory, encoded, max_bytes):
    """Create immutable bytes exclusively, or validate/resync identical bytes.

    Encoded data must be exact built-in bytes, so its length matches its buffer.
    Never replace conflicting or partial files. A sync error propagates even if
    an entry is visible; a later successful resync is required before reuse.
    No per-directory inventory or semantic recovery decision is made here.
    """
    validate_bound(max_bytes)
    if type(encoded) is not bytes or len(encoded) > max_bytes:
        raise ValueError('Private record exceeds its explicit byte limit')
    ensure_private_directory(runtime, directory)
    path = directory / (hashlib.sha256(encoded).hexdigest() + '.json')
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    except FileExistsError:
        if read_synced_record(path, max_bytes) != encoded:
            raise ValueError('Conflicting private record')
        return path
    with os.fdopen(descriptor, 'wb') as stream:
        if os.name != 'nt':
            os.fchmod(stream.fileno(), 0o600)
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(directory)
    return path
