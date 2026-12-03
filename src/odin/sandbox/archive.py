"""Reading a ``docker cp <container>:<file> -`` tar stream in memory (never extracted by name)."""

import io
import tarfile

from odin.sandbox.errors import SandboxError


def single_regular_file(tar_bytes: bytes, limit: int) -> bytes:
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            members = tar.getmembers()
            if len(members) != 1 or not members[0].isreg() or members[0].size > limit:
                raise SandboxError("bundle export is not a single regular file", transient=False)
            f = tar.extractfile(members[0])
            if f is None:
                raise SandboxError("bundle export is unreadable", transient=False)
            data = f.read()
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise SandboxError(f"bundle export is not a valid tar: {type(exc).__name__}", transient=False) from exc
    if len(data) != members[0].size:
        raise SandboxError("bundle export is truncated", transient=False)
    return data
