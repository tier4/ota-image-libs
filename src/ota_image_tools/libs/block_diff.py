# Copyright 2026 TIER IV, INC. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""The partition delta of spec/partition_image.md: a block diff, and its container.

The new image is described as runs of 4 KiB blocks that are copies of blocks the old
image already has (named by offset) or all zeros, and literal runs of any length
between them; the literals travel zstd-compressed. A literal run of any length is what
lets the runs after it follow a target whose data is not on its own 4 KiB grid, such
as an image inside an archive whose members start on 512-byte boundaries. The
container is a tar of `ops.json` then `literals.zst`, in that order, so that it can be
applied from a stream that cannot seek.

Only the encoder needs the `zstandard` module: the reader and the reconstruction are
the standard library, for a consumer (the USB installer) that vendors this package
without its dependencies.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import queue
import tarfile
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    BinaryIO,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Tuple,
    Union,
)

if TYPE_CHECKING:
    import zstandard
    from typing_extensions import TypeGuard

OPS_MEMBER = "ops.json"
LITERALS_MEMBER = "literals.zst"

BLOCK_SIZE = 4096  # ext4's block size
# Where the encoder looks for the source again in a literal stretch: an archive's
# members start on 512-byte boundaries, so an image inside one lies on this grid.
RESYNC_STEP = 512
LITERALS_WINDOW_LOG = 27  # 128 MiB: the largest window a plain `zstd -d` accepts

COPY = "c"
LITERAL = "l"
ZERO = "z"

# A read of this size is made into memory the allocator hands back each time; one of
# tens of megabytes is mapped anew at every read, which costs more than the read does.
_READ_SIZE = 4 * 1024 * 1024
_HASH_SIZE = 16
# How much of a block's beginning is kept beside its hash: enough that a window which
# is no block of the source seldom begins as one, and is told so without being hashed.
_PREFIX_SIZE = 16
# What one process hashes of the source at a time: a source of fewer than two is
# hashed where it is, since a process takes longer to start than that takes.
_INDEX_SPAN = 256 * 1024 * 1024
# The most blocks of the target compared with the source's in one piece.
_SAME_BLOCKS = 1024
# How many chunks wait for a sha256 that a thread of its own takes of them.
_HASH_AHEAD = 2

# What one run may take in `ops.json` as the encoder writes it, `["c",<length>,<offset>],`
# with both numbers at most 20 digits, and the object around the runs: the bound
# `ops.json` is held to before it is read.
_OPS_JSON_PER_RUN = 64
_OPS_JSON_HEAD = 4096


class BlockDiffError(ValueError):
    """A delta that cannot be read, or cannot be what it says it is."""


class Op(NamedTuple):
    """One run of the target: `length` bytes copied from the source at
    `source_offset`, or zeros, or the next `length` literal bytes.

    A tuple, not an object with a dict: a delta of a large, fragmented image holds
    millions of them."""

    kind: str
    length: int
    source_offset: int = 0

    def to_json(self) -> list:
        if self.kind == COPY:
            return [self.kind, self.length, self.source_offset]
        return [self.kind, self.length]


@dataclass(frozen=True)
class Ops:
    """The runs that make up the target, in order, with the sizes they are for."""

    block_size: int
    target_size: int
    source_size: int
    ops: List[Op]

    def to_json(self) -> bytes:
        return json.dumps(
            {
                "block_size": self.block_size,
                "target_size": self.target_size,
                "source_size": self.source_size,
                "ops": [op.to_json() for op in self.ops],
            },
            separators=(",", ":"),
        ).encode()

    @classmethod
    def from_json(
        cls,
        data: bytes,
        *,
        target_size: Optional[int] = None,
        source_size: Optional[int] = None,
    ) -> "Ops":
        """Parse and check the runs; with `target_size` and `source_size`, also check
        that they are for the image and the source the descriptor names."""
        try:
            obj = json.loads(data)
        except (ValueError, UnicodeDecodeError) as e:
            raise BlockDiffError(f"{OPS_MEMBER} is not JSON: {e}") from e
        if not isinstance(obj, dict):
            raise BlockDiffError(f"{OPS_MEMBER} is not an object")
        block_size = _positive_int(obj.get("block_size"), "block_size")
        if block_size != BLOCK_SIZE:
            raise BlockDiffError(
                f"{OPS_MEMBER}: block_size is {block_size}, not {BLOCK_SIZE}"
            )
        t_size = _positive_int(obj.get("target_size"), "target_size")
        s_size = obj.get("source_size")
        if not _is_int(s_size) or s_size < 0:
            raise BlockDiffError(f"{OPS_MEMBER}: source_size is {s_size!r}")
        if target_size is not None and t_size != target_size:
            raise BlockDiffError(
                f"the delta reconstructs {t_size} bytes but the image is {target_size}"
            )
        if source_size is not None and s_size != source_size:
            raise BlockDiffError(
                f"the delta applies to {s_size} bytes but its descriptor names {source_size}"
            )
        raw = obj.get("ops")
        if not isinstance(raw, list) or not raw:
            raise BlockDiffError(f"{OPS_MEMBER}: ops is not a non-empty list")
        ops: List[Op] = []
        total = 0
        last = len(raw) - 1
        for n, item in enumerate(raw):
            if not isinstance(item, list) or len(item) not in (2, 3):
                raise BlockDiffError(f"{OPS_MEMBER}: op {n} is malformed: {item!r}")
            kind = item[0]
            length = _positive_int(item[1], f"op {n} length")
            # Copies and zeros are whole blocks; only the last run may end in the
            # image's partial one. A literal run may be of any length: it is what
            # moves the runs after it onto the grid the source's blocks lie on.
            if kind != LITERAL and n != last and length % block_size:
                raise BlockDiffError(
                    f"{OPS_MEMBER}: op {n} is {length} bytes, not whole blocks"
                )
            # Two literal runs in a row are one: what bounds the runs per block.
            if kind == LITERAL and ops and ops[-1].kind == LITERAL:
                raise BlockDiffError(
                    f"{OPS_MEMBER}: op {n} is a literal run after a literal run"
                )
            if kind == COPY:
                if len(item) != 3:
                    raise BlockDiffError(f"{OPS_MEMBER}: op {n} copies from nowhere")
                offset = item[2]
                if not _is_int(offset) or offset < 0 or offset + length > s_size:
                    raise BlockDiffError(
                        f"{OPS_MEMBER}: op {n} copies {length} bytes from {offset!r}, "
                        f"outside the {s_size}-byte source"
                    )
                if offset % block_size:
                    raise BlockDiffError(
                        f"{OPS_MEMBER}: op {n} copies from {offset}, not a block boundary"
                    )
                ops.append(Op(COPY, length, offset))
            elif kind in (LITERAL, ZERO):
                if len(item) != 2:
                    raise BlockDiffError(f"{OPS_MEMBER}: op {n} has a stray field")
                ops.append(Op(kind, length))
            else:
                raise BlockDiffError(f"{OPS_MEMBER}: op {n} has unknown kind {kind!r}")
            total += length
        if total != t_size:
            raise BlockDiffError(
                f"{OPS_MEMBER}: the ops produce {total} bytes, not the {t_size} of the image"
            )
        return cls(
            block_size=block_size, target_size=t_size, source_size=s_size, ops=ops
        )

    def bytes_of(self, kind: str) -> int:
        return sum(op.length for op in self.ops if op.kind == kind)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _positive_int(value: object, what: str) -> int:
    if not _is_int(value) or value <= 0:
        raise BlockDiffError(
            f"{OPS_MEMBER}: {what} is {value!r}, not a positive integer"
        )
    return value


# --- encoding -----------------------------------------------------------------------


@dataclass(frozen=True)
class Stats:
    """What the delta carries, for the log of whoever built it."""

    target_size: int
    source_size: int
    target_digest: str
    """Hex sha256 of the target, hashed on the way: what the image descriptor says."""
    source_digest: str
    """Hex sha256 of the source: what the delta descriptor names as its source."""
    copied: int
    """Bytes the device reads from its own slot."""
    zero: int
    literal: int
    """Bytes that travel, before compression."""
    literal_compressed: int
    """Bytes that travel."""
    runs: int


def _hash(block: bytes) -> bytes:
    return hashlib.blake2b(block, digest_size=_HASH_SIZE).digest()


def _hashes(chunk: bytes) -> bytes:
    """The hash of each block of `chunk`, one after the other: of what is left where
    it ends within a block, too."""
    view = memoryview(chunk)
    return b"".join(
        [
            hashlib.blake2b(view[i : i + BLOCK_SIZE], digest_size=_HASH_SIZE).digest()
            for i in range(0, len(chunk), BLOCK_SIZE)
        ]
    )


def _prefixes(chunk: bytes) -> bytes:
    """The first bytes of each block of `chunk`, one after the other: of what is left
    where it ends within a block, too, which may be fewer."""
    return b"".join(
        [chunk[i : i + _PREFIX_SIZE] for i in range(0, len(chunk), BLOCK_SIZE)]
    )


def _range_index(path: str, start: int, end: int) -> Tuple[bytes, bytes]:
    """`_hashes` and `_prefixes` of the file's bytes from `start`, a block boundary,
    to `end`."""
    parts = []
    prefix_parts = []
    with open(path, "rb") as f:
        f.seek(start)
        while start < end:
            chunk = f.read(min(_READ_SIZE, end - start))
            if not chunk:
                break
            parts.append(_hashes(chunk))
            prefix_parts.append(_prefixes(chunk))
            start += len(chunk)
    return b"".join(parts), b"".join(prefix_parts)


def _index(
    path: Path, workers: int
) -> Tuple[bytes, bytes, int, Union[_Sha256, _FileSha256]]:
    """The hash of every block of the file and how each begins (`_prefixes`), its
    size, and its sha256 as a thread of its own takes it.

    With `workers` above 1 the blocks are hashed by that many processes, each a part
    of the file: the hashes are the same ones, in the same order. The thread then
    reads the file by itself, and the blocks are there before the sha256 is, which
    takes the longest where the processor has no instructions for it.
    """
    with open(path, "rb") as f:
        end = f.seek(0, os.SEEK_END)
        f.seek(0)
        spans = range(0, end, _INDEX_SPAN)
        workers = min(workers, len(spans))
        if workers < 2:
            sha = _Sha256()
            try:
                parts = []
                prefix_parts = []
                size = 0
                while chunk := f.read(_READ_SIZE):
                    sha.update(chunk)
                    parts.append(_hashes(chunk))
                    prefix_parts.append(_prefixes(chunk))
                    size += len(chunk)
            except BaseException:
                sha.abandon()
                raise
            return b"".join(parts), b"".join(prefix_parts), size, sha
    # Imported here: only this index starts processes, and what applies a delta
    # imports the module too.
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    whole = _FileSha256(path, end)
    try:
        # Started anew, not forked: the caller may hold threads and locks.
        with ProcessPoolExecutor(
            workers, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            ranges = [
                pool.submit(
                    _range_index, os.fspath(path), at, min(at + _INDEX_SPAN, end)
                )
                for at in spans
            ]
            try:
                indexed = [r.result() for r in ranges]
                hashes = b"".join([h for h, _ in indexed])
                prefixes = b"".join([p for _, p in indexed])
            except BaseException:
                for r in ranges:
                    r.cancel()
                raise
        if len(hashes) != -(-end // BLOCK_SIZE) * _HASH_SIZE:
            raise OSError(f"{path} changed while it was read")
    except BaseException:
        whole.abandon()
        raise
    return hashes, prefixes, end, whole


class _Sha256:
    """The sha256 of the chunks `update` is given, in their order, taken in a thread
    of its own: what gives the chunks goes on with them meanwhile, and no more than
    `_HASH_AHEAD` of them wait for the hash.

    `hexdigest` is of all that was given: it waits for the thread to have hashed
    it, as `close` does. What kept the thread from hashing a chunk is raised by
    both, and by `update` from then on. `abandon` gives the digest up: it ends the
    thread for an encoding that will not ask for it, and raises nothing.
    """

    def __init__(self) -> None:
        self._sha = hashlib.sha256()
        self._chunks: queue.Queue[Optional[bytes]] = queue.Queue(_HASH_AHEAD)
        self._error: Optional[BaseException] = None
        self._thread = threading.Thread(
            target=self._run, name="sha256-chunks", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        # Every chunk is taken, whether it is hashed or not: a thread that ended at
        # the one it could not hash would leave `update` waiting for room for ever.
        while (chunk := self._chunks.get()) is not None:
            if self._error is None:
                try:
                    self._sha.update(chunk)
                except BaseException as error:
                    self._error = error

    def update(self, chunk: bytes) -> None:
        self._raise_error()
        self._chunks.put(chunk)

    def close(self) -> None:
        self._end()
        self._raise_error()

    def abandon(self) -> None:
        # The few chunks that wait are hashed still: the thread ends after them.
        self._end()

    def _end(self) -> None:
        if self._thread.is_alive():
            self._chunks.put(None)
            self._thread.join()

    def _raise_error(self) -> None:
        if self._error is not None:
            raise self._error

    def hexdigest(self) -> str:
        self.close()
        return self._sha.hexdigest()


class _FileSha256:
    """The sha256 of a file of `size` bytes, taken in a thread of its own that reads
    the file from its start.

    `hexdigest` waits for the thread, and raises what kept it from the digest: a
    file that could not be read, or was not of that size. `abandon` gives the
    digest up, and ends the thread where it has got to.
    """

    def __init__(self, path: Path, size: int) -> None:
        self._path = path
        self._size = size
        self._given_up = False
        self._digest = ""
        self._error: Optional[BaseException] = None
        self._thread = threading.Thread(
            target=self._run, name="sha256-file", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        try:
            sha = hashlib.sha256()
            size = 0
            with open(self._path, "rb") as f:
                while not self._given_up and (chunk := f.read(_READ_SIZE)):
                    sha.update(chunk)
                    size += len(chunk)
            if size != self._size:
                raise OSError(f"{self._path} changed while it was read")
            self._digest = sha.hexdigest()
        except BaseException as error:
            self._error = error

    def abandon(self) -> None:
        self._given_up = True
        self._thread.join()

    def hexdigest(self) -> str:
        self._thread.join()
        if self._error is not None:
            raise self._error
        return self._digest


def compressor(level: int) -> zstandard.ZstdCompressor:
    """What the literals, and every compressed blob, are made with: long-range
    matching over the window the device's plain `zstd -d` accepts."""
    import zstandard  # imported here so that the reader side stays stdlib-only

    params = zstandard.ZstdCompressionParameters.from_level(
        level,
        window_log=LITERALS_WINDOW_LOG,
        enable_ldm=True,
        threads=-1,
        write_checksum=1,
        write_content_size=1,
    )
    return zstandard.ZstdCompressor(compression_params=params)


def encode(
    source: Path,
    target: Union[Path, BinaryIO],
    out: BinaryIO,
    *,
    level: int = 19,
    resync: bool = False,
    workers: int = 1,
) -> Stats:
    """Write the delta that turns `source` into `target` onto `out`.

    `source` is a regular file that can be sought, and that does not change while it
    is encoded: it is read more than once (for its block hashes, for its digest, and
    where the target is compared with it), and a change of its content that keeps its
    size is not detected. `target` is a file, or a binary stream read once and in
    order (a pipe will do): its size and digest are taken on the way, in `Stats`.
    Memory holds the source's block hashes and how each block begins, the runs and a
    read buffer, never the target.

    Every block of the target is looked up among the blocks of the source: at the same
    offset first, so that an unchanged region is one long copy, then anywhere. The same
    offset is looked at in the source itself, read again where it lies, many blocks at
    once; only a block that is not there, and that begins as some block of the source
    does, is hashed, to be found anywhere. A block found nowhere starts a literal
    stretch, which runs block by block on the target's grid until the target meets the
    source again: every run is then whole blocks, as a consumer before ota-image-libs
    0.11.0 requires. Partition images, which share their source's grid, are encoded
    so.

    With `resync`, a literal stretch is also searched in between, in steps of
    `RESYNC_STEP` bytes, for a whole block of the source: a window is hashed only if
    it begins as some block of the source does. One found off the grid moves
    the grid there, so that a target holding the source at an offset that is not a
    multiple of the block size (a partition image inside an archive) is found block by
    block too. A block on the grid wins over one off it, and only a source block moves
    the grid: a zero window says nothing about where the source lies. Its literal runs
    may be of any length, which only a consumer from 0.11.0 on reads: a delta that an
    older consumer may be given is encoded without it.

    With `workers` above 1, the blocks of a large source are hashed by that many
    processes: the delta is the same, byte for byte. They are started with the spawn
    method, which imports the caller's main module again: it must be one that can be
    imported without running the program (`if __name__ == "__main__":`).

    The sha256 of the target, and of a source hashed by processes, are each taken by
    a thread of its own: the target is encoded while they are, and both are waited
    for before the delta is written. An encoding that fails for one, as for a source
    that changed while it was hashed, leaves nothing in `out`.
    """
    with contextlib.ExitStack() as stack:
        if isinstance(target, (str, os.PathLike)):
            if Path(target).stat().st_size == 0:
                raise ValueError(f"{target} is empty")
            target = stack.enter_context(open(target, "rb"))
        # The source is indexed before the target's first byte is asked for: a target
        # streamed as it downloads is not kept waiting while the index is built.
        src = _SourceBlocks(source, workers)
        stack.callback(src.close)
        tgt = _ReadAhead(target)
        stack.callback(tgt.sha.abandon)
        if tgt.reach(BLOCK_SIZE, 0) == 0:
            raise ValueError("the target is empty")

        ops: List[Op] = []

        def push(kind: str, length: int, source_offset: int = 0) -> None:
            if ops:
                last = ops[-1]
                if last.kind == kind and (
                    kind != COPY or last.source_offset + last.length == source_offset
                ):
                    ops[-1] = Op(kind, last.length + length, last.source_offset)
                    return
            ops.append(Op(kind, length, source_offset))

        literals = stack.enter_context(tempfile.TemporaryFile())
        with compressor(level).stream_writer(literals, closefd=False) as writer:
            pos = 0
            while tgt.reach(pos + BLOCK_SIZE, pos) > pos:
                same = src.same(tgt, pos)
                if same:
                    for run in src.runs(pos - src.shift, same):
                        push(*run)
                    pos += same
                    continue
                block = tgt.window(pos)
                found = src.match(block, pos)
                if found is None:
                    end = _literal_stretch(src, tgt, writer, pos, resync=resync)
                    push(LITERAL, end - pos)
                    pos = end
                else:
                    push(found[0], len(block), found[1])
                    pos += len(block)
        literal_compressed = literals.tell()
        literals.seek(0)

        result = Ops(BLOCK_SIZE, tgt.end, src.size, ops)
        ops_json = result.to_json()
        # Waited for here, where a large source is still being hashed, and before
        # the first byte is written: a source found changed, or a chunk that could
        # not be hashed, leaves no delta in `out`.
        source_digest = src.sha.hexdigest()
        target_digest = tgt.sha.hexdigest()
        with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
            tar.addfile(_member(OPS_MEMBER, len(ops_json)), io.BytesIO(ops_json))
            tar.addfile(_member(LITERALS_MEMBER, literal_compressed), literals)

    return Stats(
        target_size=tgt.end,
        source_size=src.size,
        target_digest=target_digest,
        source_digest=source_digest,
        copied=result.bytes_of(COPY),
        zero=result.bytes_of(ZERO),
        literal=result.bytes_of(LITERAL),
        literal_compressed=literal_compressed,
        runs=len(ops),
    )


class _SourceBlocks:
    """The source's blocks: by hash, for the target's windows to be found among, and
    where they lie, for a stretch of the target to be compared with."""

    def __init__(self, path: Path, workers: int = 1) -> None:
        self.zero = bytes(BLOCK_SIZE)
        zero_hash = _hash(self.zero)
        # Every block's hash by block number, for the same-offset check, the first
        # offset of each distinct hash, for a block that moved, and which blocks are
        # zeros.
        self.hashes, prefixes, self.size, self.sha = _index(path, workers)
        try:
            # How every block begins: a window that begins as none of them is none
            # of them, and is told so without being hashed. Most of a stretch of
            # literals is told so, eight windows a block where the grid is sought.
            # Only the last block's beginning may be shorter, and it comes last.
            self.prefixes = {
                prefixes[i : i + _PREFIX_SIZE]
                for i in range(0, len(prefixes), _PREFIX_SIZE)
            }
            # The run of them is of no use from here on, and is let go before the
            # rest is built.
            del prefixes
            self.first: dict = {}
            self.zeros = bytearray(len(self.hashes) // _HASH_SIZE)
            first = self.first.setdefault
            for n in range(len(self.zeros)):
                h = self.hashes[n * _HASH_SIZE : (n + 1) * _HASH_SIZE]
                if h == zero_hash:
                    self.zeros[n] = 1
                else:
                    first(h, n * BLOCK_SIZE)
            # Target offset minus source offset on the grid the target is read on: 0
            # until a source block is found off the grid, then that block's.
            self.shift = 0
            # How many blocks `same` compares at once: one where the target is not
            # the source, twice as many each time all of them are.
            self._stretch = 1
            self._fd = os.open(path, os.O_RDONLY)
        except BaseException:
            self.sha.abandon()
            raise

    def close(self) -> None:
        self.sha.abandon()
        os.close(self._fd)

    def same(self, tgt: _ReadAhead, at: int) -> int:
        """How many bytes of the target from `at` on, of those held, are the source's
        at the same place on the grid: whole blocks, up to the first that is not.

        The bytes themselves are compared, many blocks at once: where the target is
        its source, which is most of an image, no block of it is hashed. What `match`
        says of each of these blocks is what `runs` says of them all.
        """
        s = at - self.shift
        if s < 0 or s % BLOCK_SIZE:
            return 0
        blocks = min(
            self._stretch,
            (tgt.end - at) // BLOCK_SIZE,
            (self.size - s) // BLOCK_SIZE,
        )
        if blocks < 1:
            return 0
        theirs = os.pread(self._fd, blocks * BLOCK_SIZE, s)
        if len(theirs) != blocks * BLOCK_SIZE:
            return 0
        i = at - tgt.base
        if tgt.buf.startswith(theirs, i):
            self._stretch = min(2 * self._stretch, _SAME_BLOCKS)
            return len(theirs)
        # The first `low` blocks are the same, the first `high` are not all.
        low, high = 0, blocks
        while high - low > 1:
            mid = (low + high) // 2
            if tgt.buf.startswith(
                theirs[low * BLOCK_SIZE : mid * BLOCK_SIZE], i + low * BLOCK_SIZE
            ):
                low = mid
            else:
                high = mid
        self._stretch = 1
        return low * BLOCK_SIZE

    def runs(self, offset: int, length: int) -> Iterator[Tuple[str, int, int]]:
        """The source's whole blocks from `offset` on, `length` bytes of them, as runs
        of a target that is the same there: zeros for its zero blocks, copies for the
        others."""
        n, end = offset // BLOCK_SIZE, (offset + length) // BLOCK_SIZE
        while n < end:
            zero = self.zeros.find(1, n, end)
            if zero < 0:
                zero = end
            if zero > n:
                yield COPY, (zero - n) * BLOCK_SIZE, n * BLOCK_SIZE
            if zero == end:
                return
            n = self.zeros.find(0, zero, end)
            if n < 0:
                n = end
            yield ZERO, (n - zero) * BLOCK_SIZE, 0

    def match(self, block: bytes, at: int) -> Optional[Tuple[str, int]]:
        """What the target's window at `at`, on the grid, is: zeros, or a copy from the
        source, at the same place first; None if neither."""
        if block == self.zero[: len(block)]:
            return ZERO, 0
        if block[:_PREFIX_SIZE] not in self.prefixes:
            return None
        h = _hash(block)
        s = at - self.shift
        if s >= 0 and not s % BLOCK_SIZE:
            i = s // BLOCK_SIZE * _HASH_SIZE
            if self.hashes[i : i + _HASH_SIZE] == h:
                return COPY, s
        found = self.first.get(h)
        return None if found is None else (COPY, found)

    def find(self, tgt: _ReadAhead, at: int) -> Optional[int]:
        """Where in the source the target's whole block at `at`, off the grid, is, if
        it is a block of the source other than zeros.

        Most windows of a literal stretch begin as no block of the source does: such
        a window is none of them, and is neither cut out of the target nor hashed.
        """
        if tgt.window(at, _PREFIX_SIZE) not in self.prefixes:
            return None
        return self.first.get(_hash(tgt.window(at)))


class _ReadAhead:
    """The target, read once and in order, and hashed on the way by a thread of its
    own: held in memory from the earliest byte still to be written to the furthest
    window looked at."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self.sha = _Sha256()
        self.buf = b""
        self.base = 0  # the target offset of buf[0]
        self.end = 0  # the target offset the buffer reaches
        self.eof = False

    def reach(self, need: int, keep: int) -> int:
        """Hold the target up to offset `need`, or to its end, reading on and dropping
        what lies before `keep`; the offset it is held up to."""
        if need <= self.end or self.eof:
            return self.end
        parts = [self.buf[keep - self.base :]]
        while self.end < need:
            chunk = self._stream.read(_READ_SIZE)
            if not chunk:
                self.eof = True
                break
            self.sha.update(chunk)
            parts.append(chunk)
            self.end += len(chunk)
        self.buf = b"".join(parts)
        self.base = keep
        return self.end

    def window(self, at: int, size: int = BLOCK_SIZE) -> bytes:
        """The target's `size` bytes at `at`, fewer where it ends."""
        i = at - self.base
        return self.buf[i : i + size]

    def view(self, start: int, end: int) -> memoryview:
        return memoryview(self.buf)[start - self.base : end - self.base]


def _literal_stretch(
    src: _SourceBlocks,
    tgt: _ReadAhead,
    writer: BinaryIO,
    start: int,
    *,
    resync: bool,
) -> int:
    """Write the literal bytes from `start`, whose window matched nothing, on to the next
    window that matches; that window's offset, or the target's end.

    Each step looks a block on, at the next window on the grid. With `resync` it first
    looks at the windows before that one, `RESYNC_STEP` bytes apart, for a block of the
    source: the first found moves the grid there, unless the window on the grid matches
    as well.
    """
    written = at = start
    while True:
        nxt = at + BLOCK_SIZE
        end = tgt.reach(nxt + BLOCK_SIZE, written)
        resume = None
        if resync:
            for q in range(
                at + RESYNC_STEP, min(nxt, end - BLOCK_SIZE + 1), RESYNC_STEP
            ):
                found = src.find(tgt, q)
                if found is None:
                    continue
                if nxt < end and src.match(tgt.window(nxt), nxt) is not None:
                    resume = nxt
                else:
                    resume = q
                    src.shift = q - found
                break
        if resume is None:
            if nxt >= end:
                resume = end
            elif src.match(tgt.window(nxt), nxt) is not None:
                resume = nxt
        if resume is not None:
            writer.write(tgt.view(written, resume))
            return resume
        # Nothing before `nxt` matches: written as it is passed, so that memory holds
        # a few blocks of a literal stretch, however long.
        writer.write(tgt.view(written, nxt))
        written = at = nxt


def _member(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = 0o644
    return info


# --- reading ------------------------------------------------------------------------


@dataclass
class Delta:
    ops: Ops
    literals: BinaryIO
    """`literals.zst` as a stream, still compressed: the caller decodes it."""


@contextlib.contextmanager
def open_delta(
    stream: BinaryIO,
    *,
    target_size: Optional[int] = None,
    source_size: Optional[int] = None,
) -> Iterator[Delta]:
    """Open a delta read from a stream: the ops, then the literals still compressed.

    The literal member is readable only while the tar is, hence a context manager.
    With `target_size` and `source_size`, the ops are checked against them.
    """
    try:
        tar = tarfile.open(fileobj=stream, mode="r|")
    except tarfile.TarError as e:
        raise BlockDiffError(f"the delta is not a readable tar: {e}") from e
    try:
        try:
            ops_member = tar.next()
            if ops_member is None or ops_member.name != OPS_MEMBER:
                raise BlockDiffError(
                    f"the delta does not start with {OPS_MEMBER}: "
                    f"{ops_member.name if ops_member else 'nothing'}"
                )
            ops_file = tar.extractfile(ops_member)
            if ops_file is None:
                raise BlockDiffError(f"{OPS_MEMBER} is not a file")
            if target_size is not None and ops_member.size > ops_json_limit(
                target_size
            ):
                raise BlockDiffError(
                    f"{OPS_MEMBER} is {ops_member.size} bytes, more than the runs of a "
                    f"{target_size}-byte image take"
                )
            ops = Ops.from_json(
                ops_file.read(), target_size=target_size, source_size=source_size
            )
            literals_member = tar.next()
            if literals_member is None or literals_member.name != LITERALS_MEMBER:
                raise BlockDiffError(
                    f"{LITERALS_MEMBER} does not follow {OPS_MEMBER}: "
                    f"{literals_member.name if literals_member else 'nothing'}"
                )
            literals = tar.extractfile(literals_member)
            if literals is None:
                raise BlockDiffError(f"{LITERALS_MEMBER} is not a file")
        except tarfile.TarError as e:
            raise BlockDiffError(f"the delta is not a readable tar: {e}") from e
        yield Delta(ops=ops, literals=literals)  # type: ignore[arg-type]
    finally:
        with contextlib.suppress(tarfile.TarError):
            tar.close()


def ops_json_limit(target_size: int) -> int:
    """The most `ops.json` can take for an image of `target_size` bytes: two runs per
    block at most, since copies and zeros are whole blocks and a literal run never
    follows a literal run. The few runs past that bound fit in the head's allowance."""
    return _OPS_JSON_HEAD + 2 * -(-target_size // BLOCK_SIZE) * _OPS_JSON_PER_RUN


class Reconstruction(io.RawIOBase):
    """The target image as a readable stream, produced run by run from the source
    device, the zero block and the decoded literals."""

    def __init__(self, ops: Ops, source_fd: int, literals: BinaryIO) -> None:
        super().__init__()
        self._ops = ops.ops
        self._fd = source_fd
        self._literals = literals
        self._i = 0
        self._pos = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:  # type: ignore[override]
        while self._i < len(self._ops):
            op = self._ops[self._i]
            left = op.length - self._pos
            if left == 0:
                self._i += 1
                self._pos = 0
                continue
            # One unchanged region is one run, often of gigabytes: a read is bounded
            # whatever the caller asks for.
            take = min(left, _READ_SIZE) if size < 0 else min(size, left, _READ_SIZE)
            if op.kind == COPY:
                at = op.source_offset + self._pos
                try:
                    data = os.pread(self._fd, take, at)
                except OSError as e:
                    raise BlockDiffError(f"cannot read the source at {at}: {e}") from e
                if len(data) != take:
                    raise BlockDiffError(
                        f"the source ended at {op.source_offset + self._pos + len(data)}; "
                        f"the delta copies up to {op.source_offset + op.length}"
                    )
            elif op.kind == ZERO:
                data = bytes(take)
            else:
                data = _read_exact(self._literals, take)
            self._pos += len(data)
            return data
        return b""


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    parts = []
    got = 0
    while got < n:
        chunk = stream.read(n - got)
        if not chunk:
            raise BlockDiffError(
                f"the literal stream ended {n - got} bytes short of what the ops use"
            )
        parts.append(chunk)
        got += len(chunk)
    return b"".join(parts) if len(parts) != 1 else parts[0]
