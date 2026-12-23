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

"""The block diff: what it carries, what it finds, and what it refuses.

An image is blocks, so the tests are built from blocks: a source of distinct random
blocks and targets that keep, move, zero or replace some of them. The reconstruction
runs through the same applier a device uses, `zstd` and all.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
import types
from pathlib import Path
from typing import Callable

import pytest
import zstandard

from ota_image_tools.libs import block_diff
from ota_image_tools.libs.block_diff import (
    COPY,
    LITERAL,
    LITERALS_MEMBER,
    OPS_MEMBER,
    ZERO,
    BlockDiffError,
    Op,
    Ops,
    encode,
    open_delta,
)
from ota_image_tools.libs.deploy_partition_image import (
    PartitionDeployError,
    apply_delta,
    can_apply_delta,
    write_compressed_image,
)

BS = block_diff.BLOCK_SIZE
zstd_needed = pytest.mark.skipif(not can_apply_delta(), reason="zstd is not installed")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _block(seed: int) -> bytes:
    return hashlib.sha256(str(seed).encode()).digest() * (BS // 32)


def _image(*seeds: int) -> bytes:
    """One random-looking block per seed; 0 is the zero block."""
    return b"".join(bytes(BS) if s == 0 else _block(s) for s in seeds)


def _encode(
    tmp_path: Path, source: bytes, target: bytes, **kw
) -> tuple[bytes, block_diff.Stats]:
    src = tmp_path / "source.img"
    tgt = tmp_path / "target.img"
    src.write_bytes(source)
    tgt.write_bytes(target)
    out = io.BytesIO()
    stats = encode(src, tgt, out, **kw)
    return out.getvalue(), stats


def _ops_of(delta: bytes) -> Ops:
    with open_delta(io.BytesIO(delta)) as d:
        return d.ops


def _apply(tmp_path: Path, delta: bytes, source: bytes, target: bytes, **kw) -> bytes:
    slot = tmp_path / "slot"
    slot.write_bytes(source + b"\xff" * BS)  # a partition is bigger than its image
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * (len(target) + BS))
    apply_delta(
        io.BytesIO(delta),
        dst,
        source_dev=slot,
        source_digest_hex=_sha(source),
        source_size=len(source),
        target_size=len(target),
        target_digest=kw.pop("target_digest", _sha(target)),
        **kw,
    )
    return dst.read_bytes()[: len(target)]


# --- what the encoder finds -----------------------------------------------------------


def test_an_unchanged_region_is_one_copy_and_a_changed_block_travels(tmp_path):
    source = _image(1, 2, 3, 4)
    target = _image(1, 2, 9, 4)
    delta, stats = _encode(tmp_path, source, target)
    ops = _ops_of(delta)
    assert [op.to_json() for op in ops.ops] == [
        [COPY, 2 * BS, 0],
        [LITERAL, BS],
        [COPY, BS, 3 * BS],
    ]
    assert (stats.copied, stats.literal, stats.zero, stats.runs) == (3 * BS, BS, 0, 3)
    assert stats.target_digest == _sha(target) and stats.source_digest == _sha(source)


def test_a_block_that_moved_is_found_where_it_went(tmp_path):
    source = _image(1, 2, 3, 4)
    target = _image(4, 1, 2, 3)
    delta, stats = _encode(tmp_path, source, target)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [COPY, BS, 3 * BS],
        [COPY, 3 * BS, 0],
    ]
    assert stats.literal == 0


def _alike(seed: int, other: int) -> bytes:
    """A block that begins as `_block(seed)` does and goes on as `_block(other)`."""
    return _block(seed)[:64] + _block(other)[64:]


def test_blocks_that_begin_alike_are_told_apart(tmp_path):
    """How a block begins only tells that it is no block of the source: one that
    begins as a block of the source does is hashed whole, and is found or not by
    that."""
    source = _image(1, 2) + _alike(1, 3)
    target = _alike(1, 3) + _alike(1, 4) + _alike(2, 5) + _image(1)
    delta, stats = _encode(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [COPY, BS, 2 * BS],
        [LITERAL, 2 * BS],
        [COPY, BS, 0],
    ]
    assert (stats.copied, stats.literal) == (2 * BS, 2 * BS)


def _hashed_one_by_one(monkeypatch) -> list:
    """The blocks hashed one by one from here on, which a target's windows are: the
    blocks of a source are hashed many at a time."""
    hashed: list = []
    hash_of = block_diff._hash

    def recording(block: bytes) -> bytes:
        hashed.append(bytes(block))
        return hash_of(block)

    monkeypatch.setattr(block_diff, "_hash", recording)
    return hashed


def test_a_window_that_begins_as_no_block_of_the_source_is_not_hashed(
    tmp_path, monkeypatch
):
    """Where the grid is sought, eight windows of every literal block are looked
    at. One that begins as no block of the source does cannot be one, and is
    passed without its hash: a long stretch of literals costs no hash of the
    target at all."""
    hashed = _hashed_one_by_one(monkeypatch)
    source = _image(*range(1, 33))
    target = _image(*range(101, 133))
    delta, _ = _encode(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [[LITERAL, 32 * BS]]
    assert [block for block in hashed if block in target] == []


def test_a_window_that_begins_as_a_block_of_the_source_is_hashed(tmp_path, monkeypatch):
    """How it begins does not tell it from that block: its hash does, as before."""
    hashed = _hashed_one_by_one(monkeypatch)
    source = _image(*range(1, 33))
    target = b"".join(_alike(n, 100 + n) for n in range(1, 33))
    delta, _ = _encode(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [[LITERAL, 32 * BS]]
    assert {target[i : i + BS] for i in range(0, len(target), BS)} <= set(hashed)


def test_a_window_is_looked_up_by_how_it_begins_itself(tmp_path):
    """The blocks of the tests around repeat every 32 bytes, so that all the windows
    of one begin alike. Nothing repeats here: the source off the grid is found only
    where each window is looked up by its own beginning."""
    import random

    rng = random.Random(512)
    source = rng.randbytes(8 * BS)
    target = (
        rng.randbytes(1536) + source[: 3 * BS] + rng.randbytes(BS) + source[4 * BS :]
    )
    delta, _ = _encode(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [LITERAL, 1536],
        [COPY, 3 * BS, 0],
        [LITERAL, BS],
        [COPY, 4 * BS, 4 * BS],
    ]


def test_zero_blocks_travel_as_nothing(tmp_path):
    source = _image(1, 2)
    target = _image(1, 0, 0, 2, 0)
    delta, stats = _encode(tmp_path, source, target)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [COPY, BS, 0],
        [ZERO, 2 * BS],
        [COPY, BS, BS],
        [ZERO, BS],
    ]
    assert stats.zero == 3 * BS and stats.literal == 0


def test_the_same_offset_wins_over_an_earlier_duplicate(tmp_path):
    """A source with the same block twice: the copy stays contiguous."""
    source = _image(1, 2, 1, 3)
    target = _image(1, 2, 1, 3)
    delta, _ = _encode(tmp_path, source, target)
    assert [op.to_json() for op in _ops_of(delta).ops] == [[COPY, 4 * BS, 0]]


def test_a_partial_last_block_is_compared_as_it_is(tmp_path):
    source = _image(1, 2) + b"tail"
    same_tail = _image(1, 2) + b"tail"
    other_tail = _image(1, 2) + b"tale"
    delta, _ = _encode(tmp_path, source, same_tail)
    assert [op.to_json() for op in _ops_of(delta).ops] == [[COPY, 2 * BS + 4, 0]]
    delta, stats = _encode(tmp_path, source, other_tail)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [COPY, 2 * BS, 0],
        [LITERAL, 4],
    ]
    assert stats.literal == 4


def test_a_target_longer_than_the_source_carries_the_rest(tmp_path):
    source = _image(1)
    target = _image(1, 2, 3)
    delta, stats = _encode(tmp_path, source, target)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [COPY, BS, 0],
        [LITERAL, 2 * BS],
    ]
    assert stats.source_size == BS and stats.target_size == 3 * BS


def test_the_delta_is_a_tar_with_the_ops_first(tmp_path):
    delta, _ = _encode(tmp_path, _image(1), _image(2))
    with tarfile.open(fileobj=io.BytesIO(delta)) as tar:
        assert tar.getnames() == [OPS_MEMBER, LITERALS_MEMBER]
        literals = tar.extractfile(LITERALS_MEMBER).read()
    assert zstandard.ZstdDecompressor().decompress(
        literals, max_output_size=BS
    ) == _image(2)


def test_the_literals_are_compressed_with_a_window_a_plain_decoder_accepts(tmp_path):
    delta, _ = _encode(tmp_path, _image(1), _image(2, 3))
    with tarfile.open(fileobj=io.BytesIO(delta)) as tar:
        literals = tar.extractfile(LITERALS_MEMBER).read()
    params = zstandard.get_frame_parameters(literals)
    assert params.window_size <= 1 << block_diff.LITERALS_WINDOW_LOG


def test_an_empty_target_is_refused(tmp_path):
    with pytest.raises(ValueError, match="empty"):
        _encode(tmp_path, _image(1), b"")
    with pytest.raises(ValueError, match="empty"):
        encode(tmp_path / "source.img", _Pipe(b""), io.BytesIO())


# --- a target off the source's grid -----------------------------------------------------


class _Pipe:
    """A stream that cannot seek nor say its size, and reads short: what the encoder
    takes from a decoder."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._data.read(min(size, 1000) if size > 0 else size)


def _encode_stream(
    tmp_path: Path, source: bytes, target: bytes, **kw
) -> tuple[bytes, block_diff.Stats]:
    src = tmp_path / "source.img"
    src.write_bytes(source)
    out = io.BytesIO()
    stats = encode(src, _Pipe(target), out, **kw)
    return out.getvalue(), stats


def _junk(n: int, seed: int = 0) -> bytes:
    return (hashlib.sha256(f"junk{seed}".encode()).digest() * (n // 32 + 1))[:n]


SHIFTED_SOURCE = _image(*range(1, 33))
# The source 2560 bytes in, one block of it changed, and bytes after it.
SHIFTED_TARGET = (
    _junk(2560)
    + SHIFTED_SOURCE[: 5 * BS]
    + _block(99)
    + SHIFTED_SOURCE[6 * BS :]
    + b"t" * 100
)


def test_a_source_off_the_targets_grid_is_found_block_by_block(tmp_path):
    """The source's first block is found 2560 bytes in; from there the target is read
    on the source's grid, so the changed block is one block of literal bytes."""
    delta, stats = _encode_stream(tmp_path, SHIFTED_SOURCE, SHIFTED_TARGET, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [LITERAL, 2560],
        [COPY, 5 * BS, 0],
        [LITERAL, BS],
        [COPY, 26 * BS, 6 * BS],
        [LITERAL, 100],
    ]
    assert stats.target_size == len(SHIFTED_TARGET)
    assert stats.target_digest == _sha(SHIFTED_TARGET)
    assert (stats.copied, stats.literal) == (31 * BS, 2560 + BS + 100)


@zstd_needed
def test_a_source_off_the_targets_grid_is_reconstructed(tmp_path):
    delta, _ = _encode_stream(tmp_path, SHIFTED_SOURCE, SHIFTED_TARGET, resync=True)
    assert _apply(tmp_path, delta, SHIFTED_SOURCE, SHIFTED_TARGET) == SHIFTED_TARGET


def test_a_stream_and_a_file_give_the_same_delta(tmp_path):
    from_file, _ = _encode(tmp_path, SHIFTED_SOURCE, SHIFTED_TARGET, resync=True)
    from_stream, _ = _encode_stream(
        tmp_path, SHIFTED_SOURCE, SHIFTED_TARGET, resync=True
    )
    assert from_file == from_stream


def test_the_target_is_first_read_once_the_source_is_indexed(tmp_path, monkeypatch):
    """A target streamed as it downloads is not left waiting while the source is
    indexed, which for a large source takes minutes."""
    indexed = []

    class Indexed(block_diff._SourceBlocks):
        def __init__(self, path: Path, workers: int) -> None:
            super().__init__(path, workers)
            indexed.append(path)

    class Target(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert indexed, "the target was read before the source was indexed"
            return super().read(size)

    monkeypatch.setattr(block_diff, "_SourceBlocks", Indexed)
    source = tmp_path / "source"
    source.write_bytes(SHIFTED_SOURCE)
    stats = block_diff.encode(source, Target(SHIFTED_TARGET), io.BytesIO())
    assert stats.target_digest == _sha(SHIFTED_TARGET)


def test_the_encoder_stays_on_the_grid_unless_asked(tmp_path):
    """A delta an older consumer may be given (a partition's, a data image's) is
    encoded on the grid unless the caller asks for `resync`."""
    default, _ = _encode_stream(tmp_path, SHIFTED_SOURCE, SHIFTED_TARGET)
    on_grid, _ = _encode_stream(tmp_path, SHIFTED_SOURCE, SHIFTED_TARGET, resync=False)
    assert default == on_grid


def test_without_resync_every_run_stays_on_the_grid(tmp_path):
    """What a consumer before literal runs of any length reads: nothing is found."""
    delta, stats = _encode_stream(
        tmp_path, SHIFTED_SOURCE, SHIFTED_TARGET, resync=False
    )
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [LITERAL, len(SHIFTED_TARGET)]
    ]
    assert stats.copied == 0


@zstd_needed
def test_an_image_inside_a_streamed_archive_is_found_and_reconstructed(tmp_path):
    """A package: an archive whose image member starts on a 512-byte boundary that is
    not a block boundary, between members the source does not have. The image is a
    rebuild of the source: two blocks changed, one moved, a run of zeros."""
    source = _image(*range(1, 65)) + _image(0, 0, 0) + _image(*range(65, 97))
    blocks = [source[i : i + BS] for i in range(0, len(source), BS)]
    blocks[10] = _block(1000)
    blocks[40] = _block(1001)
    blocks[20], blocks[90] = blocks[90], blocks[20]
    image = b"".join(blocks)
    archive = _tar(
        [("boot.bin", _junk(5000, 1)), ("rootfs.img", image), ("manifest", b"{}")]
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        assert tar.getmember("rootfs.img").offset_data % BS == 2048

    delta, stats = _encode_stream(tmp_path, source, archive, resync=True)
    ops = _ops_of(delta).ops
    assert all(op.source_offset % BS == 0 for op in ops if op.kind == COPY)
    assert stats.copied + stats.zero >= len(image) - 2 * BS
    assert stats.literal <= len(archive) - len(image) + 2 * BS + 2 * BS
    assert _apply(tmp_path, delta, source, archive) == archive


def test_a_source_block_across_two_changed_blocks_moves_the_grid(tmp_path):
    """The one case a target on its source's grid encodes otherwise than block by
    block: the 4 KiB across two changed blocks is a block of the source. It is copied,
    and the grid moves back at the next block that matches on it."""
    source = _image(1, 2)
    target = _junk(3584) + _block(1) + _junk(512, 1) + _block(2)
    delta, _ = _encode_stream(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [LITERAL, 3584],
        [COPY, BS, 0],
        [LITERAL, 512],
        [COPY, BS, BS],
    ]


def test_a_block_on_the_grid_wins_over_one_off_it(tmp_path):
    """Where the next block on the grid matches, the stretch ends there, even when a
    window off the grid inside the stretch is a block of the source: the delta is the
    one the grid gives."""
    b2 = _block(2)
    lead = _junk(3584, 7) + b2[:512]
    source = lead + b2
    target = _junk(512, 1) + lead[:3584] + b2
    delta, _ = _encode_stream(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [LITERAL, BS],
        [COPY, BS, BS],
    ]
    on_grid, _ = _encode_stream(tmp_path, source, target, resync=False)
    assert delta == on_grid


def test_after_a_block_off_the_grid_the_target_is_read_on_the_new_grid(tmp_path):
    """Once the source is found 512 bytes in, the blocks after it are looked up at the
    same offset on that grid first: one copy of the whole source, not a copy per
    block found anywhere."""
    a, b, c = _block(1), _block(2), _block(3)
    source = a + b + a + c
    target = _junk(512, 1) + source
    delta, _ = _encode_stream(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [LITERAL, 512],
        [COPY, 4 * BS, 0],
    ]


def test_a_zero_window_does_not_move_the_grid(tmp_path):
    """Zeros say nothing about where the source lies: two changed blocks whose 4 KiB
    across are zeros stay two literal blocks, as before."""
    source = _image(1, 2)
    target = _junk(2048) + bytes(4096) + _junk(2048, 1) + _block(2)
    delta, _ = _encode_stream(tmp_path, source, target, resync=True)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [LITERAL, 2 * BS],
        [COPY, BS, BS],
    ]


def _grid_runs(source: bytes, target: bytes) -> list:
    """The runs of a target read block by block on its source's grid: zeros, the same
    offset, anywhere, or literal bytes; what the encoder has always written."""
    blocks = [source[i : i + BS] for i in range(0, len(source), BS)]
    first: dict = {}
    for n, b in enumerate(blocks):
        if b != bytes(BS):
            first.setdefault(b, n * BS)
    runs: list = []
    for at in range(0, len(target), BS):
        b = target[at : at + BS]
        if b == bytes(len(b)):
            run = [ZERO, len(b)]
        elif at < len(source) and blocks[at // BS] == b:
            run = [COPY, len(b), at]
        elif b in first:
            run = [COPY, len(b), first[b]]
        else:
            run = [LITERAL, len(b)]
        last = runs[-1] if runs else None
        if last and last[0] == run[0] and (run[0] != COPY or sum(last[1:]) == run[2]):
            last[1] += run[1]
        else:
            runs.append(run)
    return runs


def test_a_target_on_its_sources_grid_encodes_as_before(tmp_path):
    """Partition image against partition image: changed blocks that are half zeros,
    blocks of one byte repeated, moved and duplicated blocks, partial last blocks.
    The runs are the block-by-block ones and the delta is the one `resync=False`
    writes, byte for byte."""
    import random

    rng = random.Random(4096)

    def block() -> bytes:
        cut = rng.randrange(512, BS, 512)
        return rng.choice(
            [
                bytes(BS),
                b"\xff" * BS,
                rng.randbytes(BS),
                rng.randbytes(cut) + bytes(BS - cut),
                bytes(cut) + rng.randbytes(BS - cut),
                b"\xff" * cut + rng.randbytes(BS - cut),
            ]
        )

    for _ in range(60):
        src_blocks = [block() for _ in range(rng.randint(1, 24))]
        tgt_blocks = []
        for n in range(rng.randint(1, 28)):
            kept = src_blocks[min(n, len(src_blocks) - 1)]
            tgt_blocks.append(
                rng.choice([kept, kept, rng.choice(src_blocks), block(), block()])
            )
        source = b"".join(src_blocks) + rng.randbytes(rng.choice([0, 0, 100]))
        target = b"".join(tgt_blocks) + rng.randbytes(rng.choice([0, 0, 1000]))
        delta, _ = _encode(tmp_path, source, target, level=3, resync=True)
        assert [op.to_json() for op in _ops_of(delta).ops] == _grid_runs(source, target)
        on_grid, _ = _encode(tmp_path, source, target, level=3, resync=False)
        assert delta == on_grid


@pytest.mark.parametrize("at_once", [1, 5, 1024])
@pytest.mark.parametrize("stream", [False, True])
def test_a_long_stretch_of_the_source_is_the_runs_of_its_blocks(
    tmp_path, monkeypatch, at_once, stream
):
    """Where the target is its source, the two are compared many blocks at once: the
    runs are still the block-by-block ones, the source's zero blocks as zeros and a
    changed block found wherever it lies among the blocks compared."""
    monkeypatch.setattr(block_diff, "_SAME_BLOCKS", at_once)
    seeds = list(range(1, 701))
    for start, length in [(40, 1), (41, 3), (200, 64), (699, 1)]:
        seeds[start : start + length] = [0] * length
    source = _image(*seeds)
    changed = dict.fromkeys([0, 1, 2, 4, 8, 16, 32, 150, 357, 600, 698], 1000)
    changed.update({45: 0, 300: 0, 301: 0, 42: 2000, 210: 5, 230: 5})
    target = _image(*(changed.get(n, seed) for n, seed in enumerate(seeds)))
    target += _block(3000) * 2 + source[-BS:] + b"tail"
    delta, stats = (_encode_stream if stream else _encode)(tmp_path, source, target)
    assert [op.to_json() for op in _ops_of(delta).ops] == _grid_runs(source, target)
    assert stats.target_digest == _sha(target)


def test_a_large_source_is_hashed_by_several_processes_to_the_same_delta(
    tmp_path, monkeypatch
):
    """`workers` changes how long the index takes, and nothing of the delta."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    started = []

    class Pool(concurrent.futures.ProcessPoolExecutor):
        def __init__(self, max_workers, **kw):
            started.append(max_workers)
            super().__init__(max_workers, **kw)

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", Pool)
    source = _image(*range(1, 12), 0, 0, 5) + b"the source's partial block"
    target = _junk(1536) + source[: 9 * BS] + _block(77) + source[10 * BS :]
    alone, stats_alone = _encode(tmp_path, source, target, resync=True)
    assert started == []
    shared, stats = _encode(tmp_path, source, target, resync=True, workers=3)
    assert started == [3]
    assert shared == alone
    assert stats == stats_alone
    assert (stats.source_digest, stats.source_size) == (_sha(source), len(source))


@pytest.mark.parametrize("workers", [1, 3])
def test_a_block_of_any_read_and_span_of_the_source_is_found_where_it_moved(
    tmp_path, monkeypatch, workers
):
    """The source is indexed in several reads, and by several processes in several
    spans. A block is found away from its place only if how it begins was kept, so
    every read's and every span's are, in the source's order: the partial last
    block's is shorter than the others', and must come last."""
    monkeypatch.setattr(block_diff, "_READ_SIZE", 2 * BS)
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    source = _image(*range(1, 15)) + b"tail"
    target = _image(*reversed(range(1, 15))) + b"tail"
    delta, stats = _encode(tmp_path, source, target, workers=workers)
    assert [op.to_json() for op in _ops_of(delta).ops] == _grid_runs(source, target)
    assert stats.literal == 0


def test_a_process_reads_its_span_of_the_source_in_several_reads(tmp_path, monkeypatch):
    """What a process hands back for its span is every block's hash and beginning,
    however many reads the span takes: here two blocks a read, from the second block
    to the file's end, which lies within a block."""
    monkeypatch.setattr(block_diff, "_READ_SIZE", 2 * BS)
    data = _image(*range(1, 8)) + b"tail"
    path = tmp_path / "source.img"
    path.write_bytes(data)
    assert block_diff._range_index(str(path), BS, len(data)) == (
        block_diff._hashes(data[BS:]),
        block_diff._prefixes(data[BS:]),
    )


def test_a_small_source_is_hashed_without_another_process(tmp_path, monkeypatch):
    """A process takes longer to start than a small source takes to hash."""

    def no_pool(*args, **kw):
        raise AssertionError("a process was started")

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", no_pool)
    delta, stats = _encode(tmp_path, _image(1, 2, 3), _image(1, 9, 3), workers=8)
    assert [op.to_json() for op in _ops_of(delta).ops] == [
        [COPY, BS, 0],
        [LITERAL, BS],
        [COPY, BS, 2 * BS],
    ]


def test_the_module_is_imported_without_what_starts_processes():
    """Only the encoder's index of a large source starts processes: what applies a
    delta imports the module too, and does not load what they are started with."""
    src = Path(block_diff.__file__).parents[2]
    code = (
        f"import sys; sys.path.insert(0, {str(src)!r}); "
        "import ota_image_tools.libs.block_diff; "
        "print(sorted(name for name in sys.modules "
        "if name.split('.')[0] in ('concurrent', 'multiprocessing')))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


def _hashing(monkeypatch, before: Callable[[bytes], None]) -> None:
    """Has every sha256 the encoder takes call `before` with a chunk, in the thread
    that hashes it, before it is hashed: to hold a hash, to slow it or to fail it."""

    class Sha256:
        def __init__(self) -> None:
            self._sha = hashlib.sha256()

        def update(self, data: bytes) -> None:
            before(bytes(data))
            self._sha.update(data)

        def hexdigest(self) -> str:
            return self._sha.hexdigest()

    monkeypatch.setattr(
        block_diff,
        "hashlib",
        types.SimpleNamespace(sha256=Sha256, blake2b=hashlib.blake2b),
    )


def _in_time(call: Callable[[], object], seconds: float = 10) -> None:
    """Calls `call` in a thread of its own, and raises what it raises: a call that
    is not done in `seconds` fails its test, and does not keep the others waiting."""
    raised = []

    def run() -> None:
        try:
            call()
        except BaseException as error:
            raised.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"not done in {seconds} seconds"
    if raised:
        raise raised[0]


def test_the_target_is_read_on_while_it_is_hashed(tmp_path, monkeypatch):
    """The target's sha256 is a thread's work beside the encoding: the encoder does
    not wait for a chunk's hash before it reads the next."""
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    source, target = _image(1, 2, 3), _image(4, 5, 6, 7, 8, 9)
    read_on = threading.Event()
    in_time = []

    def before(chunk: bytes) -> None:
        if chunk == target[:BS]:
            in_time.append(read_on.wait(10))

    class Target(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            if self.tell() == 2 * BS:
                read_on.set()
            return super().read(size)

    _hashing(monkeypatch, before)
    (tmp_path / "source.img").write_bytes(source)
    stats = encode(tmp_path / "source.img", Target(target), io.BytesIO())
    assert in_time == [True], "the third chunk was not read while the first was hashed"
    assert stats.target_digest == _sha(target)


def test_few_chunks_of_the_target_wait_for_its_hash(tmp_path, monkeypatch):
    """A hash slower than the reading holds the reading back: memory holds a few
    chunks more for it, whatever the target's size."""
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    source, target = _image(1, 2, 3), _image(*range(10, 74))
    chunks = {target[at : at + BS] for at in range(0, len(target), BS)}
    hashed = []
    waiting = []

    def before(chunk: bytes) -> None:
        if chunk in chunks:
            time.sleep(0.002)
            hashed.append(chunk)

    class Target(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            waiting.append(self.tell() // BS - len(hashed))
            return super().read(size)

    _hashing(monkeypatch, before)
    (tmp_path / "source.img").write_bytes(source)
    stats = encode(tmp_path / "source.img", Target(target), io.BytesIO())
    # One with the hash, and those that wait for it.
    assert max(waiting) <= block_diff._HASH_AHEAD + 1
    assert stats.target_digest == _sha(target)


def test_the_digests_are_of_every_chunk_however_slow_the_hash(tmp_path, monkeypatch):
    """The encoder is done with a chunk long before a slow hash is: the digests it
    reports are waited for."""
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    _hashing(monkeypatch, lambda chunk: time.sleep(0.05))
    source, target = _image(1, 2, 3), _image(1, 9, 3)
    _, stats = _encode(tmp_path, source, target)
    assert (stats.source_digest, stats.target_digest) == (_sha(source), _sha(target))


def test_the_target_is_read_while_a_large_source_is_still_hashed(tmp_path, monkeypatch):
    """With processes for the blocks, the source's sha256 is what takes longest of the
    index: the encoder goes on to the target without it, and waits for it at the end."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    source = _image(*range(1, 12))
    target = source[: 9 * BS] + _block(77) + source[10 * BS :]
    read = threading.Event()
    in_time = []

    def before(chunk: bytes) -> None:
        if chunk == source:
            in_time.append(read.wait(10))
            # The encoder is done with so small a target before this ends.
            time.sleep(0.2)

    class Target(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            data = super().read(size)
            if not data:
                read.set()
            return data

    _hashing(monkeypatch, before)
    (tmp_path / "source.img").write_bytes(source)
    stats = encode(tmp_path / "source.img", Target(target), io.BytesIO(), workers=3)
    assert in_time == [True], "the target was not read before the source was hashed"
    assert (stats.source_digest, stats.source_size) == (_sha(source), len(source))
    assert stats.target_digest == _sha(target)


def test_a_source_that_cannot_be_hashed_fails_the_encoding(tmp_path, monkeypatch):
    """What keeps the thread from the source's sha256 is raised where the digest is
    waited for: no delta names a source by a digest that was not taken."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    source = _image(*range(1, 12))

    def before(chunk: bytes) -> None:
        if chunk == source:
            raise OSError("the source could not be read")

    _hashing(monkeypatch, before)
    with pytest.raises(OSError, match="could not be read"):
        _encode(tmp_path, source, _image(1, 9, 3), workers=3)


@pytest.mark.parametrize(
    "failing", ["the source's first", "the target's first", "the target's last"]
)
def test_a_chunk_that_cannot_be_hashed_fails_the_encoding(
    tmp_path, monkeypatch, failing
):
    """What keeps a thread from hashing a chunk is raised to the encoder, which is
    not left waiting for room among the chunks that wait, and writes no delta:
    wherever the chunk lies, the last one too, which no other is given after."""
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    source, target = _image(*range(1, 9)), _image(*range(11, 19))
    chunk_of = {
        "the source's first": source[:BS],
        "the target's first": target[:BS],
        "the target's last": target[-BS:],
    }

    def before(chunk: bytes) -> None:
        if chunk == chunk_of[failing]:
            raise TypeError("not what a hash takes")

    _hashing(monkeypatch, before)
    (tmp_path / "source.img").write_bytes(source)
    out = io.BytesIO()
    threads = threading.active_count()
    with pytest.raises(TypeError, match="not what a hash takes"):
        _in_time(lambda: encode(tmp_path / "source.img", io.BytesIO(target), out))
    assert threading.active_count() == threads
    assert out.getvalue() == b""


def test_a_hash_that_failed_is_raised_by_all_that_ask_for_it(monkeypatch):
    """`update`, `close` and `hexdigest` each raise what kept the thread from a
    chunk; `abandon`, which gives the digest up, raises nothing."""

    def before(chunk: bytes) -> None:
        if chunk == b"bad":
            raise TypeError("not what a hash takes")

    _hashing(monkeypatch, before)
    threads = threading.active_count()

    def failed() -> block_diff._Sha256:
        sha = block_diff._Sha256()
        sha.update(b"bad")
        return sha

    def give_more(sha: block_diff._Sha256) -> None:
        # More than can wait: the thread goes on taking them, and has failed by
        # the time there is room for the last.
        for _ in range(block_diff._HASH_AHEAD + 3):
            sha.update(b"good")

    sha = failed()
    with pytest.raises(TypeError, match="not what a hash takes"):
        _in_time(lambda: give_more(sha))
    with pytest.raises(TypeError, match="not what a hash takes"):
        _in_time(sha.close)
    with pytest.raises(TypeError, match="not what a hash takes"):
        _in_time(sha.hexdigest)
    _in_time(failed().abandon)
    assert threading.active_count() == threads


def test_a_source_that_grows_while_it_is_hashed_is_refused(tmp_path, monkeypatch):
    """The blocks looked up and the bytes hashed are read apart: a digest of more, or
    of fewer, than the blocks is not the digest of what the delta was encoded from.
    It is refused as a file that cannot be read is, which a caller already handles."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    source = tmp_path / "source.img"
    source.write_bytes(_image(*range(1, 12)))
    grown = []

    def before(chunk: bytes) -> None:
        if chunk == _block(1) and not grown:
            with open(source, "ab") as f:
                f.write(_block(99))
            grown.append(chunk)

    _hashing(monkeypatch, before)
    with pytest.raises(OSError, match="changed while it was read"):
        encode(source, _Pipe(_image(1, 9, 3)), io.BytesIO(), workers=3)
    assert grown


def test_a_source_that_shrinks_before_its_blocks_are_hashed_is_refused(
    tmp_path, monkeypatch
):
    """The processes find fewer blocks than the size taken before them has: the
    index is refused, before the target's first byte is asked for."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    source = tmp_path / "source.img"
    source.write_bytes(_image(*range(1, 12)))

    class Pool(concurrent.futures.ProcessPoolExecutor):
        def __init__(self, max_workers, **kw):
            os.truncate(source, 6 * BS)
            super().__init__(max_workers, **kw)

    class Target(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise AssertionError("the target was read")

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", Pool)
    out = io.BytesIO()
    with pytest.raises(OSError, match="changed while it was read"):
        encode(source, Target(_image(9, 2, 3)), out, workers=3)
    assert out.getvalue() == b""


def test_a_source_that_shrinks_while_it_is_hashed_is_refused(tmp_path, monkeypatch):
    """The thread reads fewer bytes than the blocks were hashed of: the digest it
    would give is of another source than the one the delta was encoded from."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    source = tmp_path / "source.img"
    source.write_bytes(_image(*range(1, 12)))
    indexed = threading.Event()
    shrunk = []

    def before(chunk: bytes) -> None:
        if chunk == _block(1):
            # The blocks are all hashed by the time the target is first read.
            shrunk.append(indexed.wait(10))
            os.truncate(source, 6 * BS)

    class Target(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            indexed.set()
            return super().read(size)

    _hashing(monkeypatch, before)
    out = io.BytesIO()
    with pytest.raises(OSError, match="changed while it was read"):
        encode(source, Target(_image(9, 2, 3)), out, workers=3)
    assert shrunk == [True], "the source did not shrink after its blocks were hashed"
    assert out.getvalue() == b""


def test_a_source_found_changed_leaves_no_delta_behind(tmp_path, monkeypatch):
    """The source's sha256 is waited for before the first byte of the delta is
    written: a caller that goes on after the failure finds nothing in `out` that it
    could take for a delta."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    source = tmp_path / "source.img"
    source.write_bytes(_image(*range(1, 12)))
    grown = []

    def before(chunk: bytes) -> None:
        if chunk == _block(1) and not grown:
            with open(source, "ab") as f:
                f.write(_block(99))
            grown.append(chunk)

    _hashing(monkeypatch, before)
    out = io.BytesIO()
    with pytest.raises(OSError, match="changed while it was read"):
        encode(source, _Pipe(_image(1, 9, 3)), out, workers=3)
    assert grown
    assert out.getvalue() == b""


def test_an_encoding_that_fails_does_not_wait_for_the_sources_sha256(
    tmp_path, monkeypatch
):
    """The thread stops where it has got to: a large source takes minutes to hash."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    source = _image(*range(1, 65))
    blocks = {source[at : at + BS] for at in range(0, len(source), BS)}
    failing = threading.Event()
    hashed = []

    def before(chunk: bytes) -> None:
        if chunk in blocks:
            if hashed:
                time.sleep(0.01)
            else:
                failing.wait(10)
            hashed.append(chunk)

    class Broken(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            failing.set()
            raise OSError("the target's stream broke")

    _hashing(monkeypatch, before)
    (tmp_path / "source.img").write_bytes(source)
    with pytest.raises(OSError, match="broke"):
        encode(tmp_path / "source.img", Broken(), io.BytesIO(), workers=3)
    assert 0 < len(hashed) < len(blocks)


def test_the_threads_that_hash_are_told_apart_by_name(tmp_path, monkeypatch):
    """A dump of the threads of an encoding says which one is on the chunks of the
    target and which one reads the source."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    source, target = _image(*range(1, 12)), _image(1, 9, 3)
    names = {}

    def before(chunk: bytes) -> None:
        names[chunk] = threading.current_thread().name

    _hashing(monkeypatch, before)
    _encode(tmp_path, source, target, workers=3)
    assert len({names[source], names[target], threading.current_thread().name}) == 3


def test_no_thread_outlives_the_encoding(tmp_path, monkeypatch):
    """The threads that hash end with the encoding, whether it finishes or not."""
    monkeypatch.setattr(block_diff, "_INDEX_SPAN", 4 * BS)
    source = tmp_path / "source.img"
    source.write_bytes(_image(*range(1, 12)))
    before = threading.active_count()

    class Broken(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            if self.tell():
                raise OSError("the target's stream broke")
            return super().read(BS)

    for workers in (1, 3):
        encode(source, _Pipe(_image(1, 3)), io.BytesIO(), workers=workers)
        assert threading.active_count() == before
        with pytest.raises(ValueError, match="empty"):
            encode(source, _Pipe(b""), io.BytesIO(), workers=workers)
        assert threading.active_count() == before
        with pytest.raises(OSError, match="broke"):
            encode(source, Broken(_image(1, 3, 5)), io.BytesIO(), workers=workers)
        assert threading.active_count() == before


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_the_source_is_not_left_open(tmp_path):
    """The encoder reads the source where it lies while it encodes, and closes it
    whether it finishes or not."""
    source = tmp_path / "source.img"
    source.write_bytes(_image(1, 2))
    before = len(os.listdir("/proc/self/fd"))
    encode(source, _Pipe(_image(1, 3)), io.BytesIO())
    with pytest.raises(ValueError, match="empty"):
        encode(source, _Pipe(b""), io.BytesIO())
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_long_literal_stretch_is_held_a_few_blocks_at_a_time(tmp_path, monkeypatch):
    """The target is never held whole: a literal stretch is written as it is passed."""
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    held = []
    reach = block_diff._ReadAhead.reach

    def recording(self, need, keep):
        end = reach(self, need, keep)
        held.append(len(self.buf))
        return end

    monkeypatch.setattr(block_diff._ReadAhead, "reach", recording)
    source = _image(*range(1, 17))
    target = _junk(64 * BS + 1536) + source + _junk(64 * BS, 1)
    delta, stats = _encode_stream(tmp_path, source, target, resync=True)
    assert max(held) <= 3 * BS
    assert stats.copied == len(source)
    assert [op.kind for op in _ops_of(delta).ops] == [LITERAL, COPY, LITERAL]


def test_ops_json_of_a_target_that_shifts_at_every_block_is_within_the_bound(
    tmp_path,
):
    """512 bytes before each block of the source: a literal run and a copy per block,
    the most runs the encoder writes."""
    source = _image(*range(1, 65))
    target = b"".join(_junk(512, n) + source[n * BS : (n + 1) * BS] for n in range(64))
    delta, stats = _encode_stream(tmp_path, source, target, resync=True)
    assert stats.runs == 128 and stats.copied == len(source)
    with open_delta(io.BytesIO(delta), target_size=len(target)) as d:
        assert d.ops.ops[:2] == [Op(LITERAL, 512), Op(COPY, BS, 0)]


# --- the ops ----------------------------------------------------------------------------


def test_ops_round_trip_through_json():
    ops = Ops(BS, 3 * BS, 2 * BS, [Op(COPY, BS, BS), Op(ZERO, BS), Op(LITERAL, BS)])
    assert Ops.from_json(ops.to_json(), target_size=3 * BS, source_size=2 * BS) == ops


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda o: o.update(ops=[[COPY, BS, 0]]), "produce 4096 bytes, not the 8192"),
        (lambda o: o.update(ops=[[COPY, 2 * BS, BS]]), "outside the 8192-byte source"),
        (lambda o: o.update(ops=[["x", 2 * BS]]), "unknown kind 'x'"),
        (lambda o: o.update(ops=[[COPY, 2 * BS]]), "copies from nowhere"),
        (lambda o: o.update(ops=[[ZERO, 2 * BS, 0]]), "stray field"),
        (
            lambda o: o.update(ops=[[LITERAL, 0], [ZERO, 2 * BS]]),
            "not a positive integer",
        ),
        (lambda o: o.update(ops=[]), "not a non-empty list"),
        (lambda o: o.update(block_size=0), "block_size"),
        (lambda o: o.update(block_size=512), "block_size is 512, not 4096"),
        (
            lambda o: o.update(ops=[[COPY, BS + 1, 0], [ZERO, BS - 1]]),
            "op 0 is 4097 bytes, not whole blocks",
        ),
        (
            lambda o: o.update(ops=[[COPY, BS, 1], [ZERO, BS]]),
            "copies from 1, not a block boundary",
        ),
        (
            lambda o: o.update(target_size=BS),
            "reconstructs 4096 bytes but the image is 8192",
        ),
        (
            lambda o: o.update(source_size=BS),
            "applies to 4096 bytes but its descriptor names 8192",
        ),
    ],
)
def test_ops_that_cannot_be_what_they_say_are_refused(change, message):
    obj = {
        "block_size": BS,
        "target_size": 2 * BS,
        "source_size": 2 * BS,
        "ops": [[COPY, 2 * BS, 0]],
    }
    change(obj)
    with pytest.raises(BlockDiffError, match=message):
        Ops.from_json(json.dumps(obj).encode(), target_size=2 * BS, source_size=2 * BS)


def test_only_the_last_run_may_end_in_a_partial_block():
    obj = {
        "block_size": BS,
        "target_size": 2 * BS - 100,
        "source_size": 2 * BS,
        "ops": [[COPY, BS, 0], [ZERO, BS - 100]],
    }
    ops = Ops.from_json(json.dumps(obj).encode(), target_size=2 * BS - 100)
    assert ops.ops == [Op(COPY, BS, 0), Op(ZERO, BS - 100)]


def test_a_literal_run_may_be_of_any_length():
    """What moves the copies after it off the target's grid: the source's blocks may
    lie at any offset of the target, a copy still starts on a block of the source."""
    runs = [[LITERAL, 2560], [COPY, BS, BS], [LITERAL, 1], [ZERO, 2 * BS]]
    runs += [[LITERAL, BS - 1], [COPY, 100, 0]]
    obj = {
        "block_size": BS,
        "target_size": 2560 + 4 * BS + 100,
        "source_size": 2 * BS,
        "ops": runs,
    }
    ops = Ops.from_json(json.dumps(obj).encode(), target_size=obj["target_size"])
    assert [op.to_json() for op in ops.ops] == runs
    assert Ops.from_json(ops.to_json()) == ops


@pytest.mark.parametrize(
    "runs, message",
    [
        ([[LITERAL, 100], [ZERO, BS + 1], [LITERAL, BS - 101]], "op 1 is 4097 bytes"),
        ([[LITERAL, 100], [COPY, BS - 100, 0], [ZERO, BS]], "op 1 is 3996 bytes"),
        (
            [[LITERAL, 100], [COPY, BS, 512], [LITERAL, BS - 100]],
            "not a block boundary",
        ),
        (
            [[LITERAL, 100], [LITERAL, BS - 100], [ZERO, BS]],
            "op 1 is a literal run after a literal run",
        ),
    ],
)
def test_off_the_grid_only_literal_runs_are_free(runs, message):
    """A copy or a zero run is still whole blocks, a copy still starts on a block of
    the source, and two literal runs in a row are one: what bounds the runs."""
    obj = {"block_size": BS, "target_size": 2 * BS, "source_size": 2 * BS, "ops": runs}
    with pytest.raises(BlockDiffError, match=message):
        Ops.from_json(json.dumps(obj).encode(), target_size=2 * BS)


def test_ops_json_of_two_runs_per_block_is_within_the_bound():
    """A literal run and a copy per block, the most the rules allow: read, not refused
    as too large, even padded out to the bound."""
    blocks = 8
    runs = [Op(LITERAL, 1), Op(COPY, BS, 0)] * (blocks - 1) + [Op(LITERAL, BS - 7)]
    ops = Ops(BS, blocks * BS, BS, runs).to_json()
    limit = block_diff.ops_json_limit(blocks * BS)
    assert limit == 4096 + 128 * blocks  # the bound the spec states
    assert len(ops) < limit
    padded = ops + b" " * (limit - len(ops))
    delta = _tar([(OPS_MEMBER, padded), (LITERALS_MEMBER, b"")])
    with open_delta(io.BytesIO(delta), target_size=blocks * BS) as d:
        assert d.ops.ops == runs
    over = _tar([(OPS_MEMBER, padded + b" "), (LITERALS_MEMBER, b"")])
    with pytest.raises(BlockDiffError, match="more than the runs"):
        with open_delta(io.BytesIO(over), target_size=blocks * BS):
            pass


def test_ops_json_larger_than_the_runs_of_the_image_take_is_not_read(monkeypatch):
    """The bound is checked on the tar header, before a byte of the member is read."""
    ops = Ops(BS, BS, BS, [Op(COPY, BS, 0)]).to_json()
    padded = ops + b" " * block_diff.ops_json_limit(BS)
    read = []
    monkeypatch.setattr(
        Ops, "from_json", classmethod(lambda cls, *a, **kw: read.append(a))
    )
    with pytest.raises(BlockDiffError, match="more than the runs of a 4096-byte image"):
        with open_delta(
            io.BytesIO(_tar([(OPS_MEMBER, padded), (LITERALS_MEMBER, b"")])),
            target_size=BS,
        ):
            pass
    assert read == []


def test_a_source_that_cannot_be_read_is_a_delta_error(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY)  # a directory: pread fails with EISDIR
    try:
        rec = block_diff.Reconstruction(
            Ops(BS, BS, BS, [Op(COPY, BS, 0)]), fd, io.BytesIO()
        )
        with pytest.raises(BlockDiffError, match="cannot read the source at 0"):
            rec.read(BS)
    finally:
        os.close(fd)


def test_one_long_run_is_read_in_bounded_pieces(tmp_path, monkeypatch):
    monkeypatch.setattr(block_diff, "_READ_SIZE", BS)
    src = tmp_path / "src"
    src.write_bytes(_image(1, 2, 3))
    fd = os.open(src, os.O_RDONLY)
    try:
        rec = block_diff.Reconstruction(
            Ops(BS, 3 * BS, 3 * BS, [Op(COPY, 3 * BS, 0)]), fd, io.BytesIO()
        )
        assert [len(rec.read(-1)) for _ in range(4)] == [BS, BS, BS, 0]
    finally:
        os.close(fd)


def test_ops_that_are_not_json_are_refused():
    with pytest.raises(BlockDiffError, match="not JSON"):
        Ops.from_json(b"{")
    with pytest.raises(BlockDiffError, match="not an object"):
        Ops.from_json(b"[]")


def _tar(members: list[tuple[str, bytes]]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_a_delta_whose_members_are_out_of_order_is_refused():
    ops = Ops(BS, BS, BS, [Op(COPY, BS, 0)]).to_json()
    with pytest.raises(BlockDiffError, match="does not start with ops.json"):
        with open_delta(io.BytesIO(_tar([(LITERALS_MEMBER, b""), (OPS_MEMBER, ops)]))):
            pass
    with pytest.raises(BlockDiffError, match="literals.zst does not follow"):
        with open_delta(io.BytesIO(_tar([(OPS_MEMBER, ops)]))):
            pass


def test_something_that_is_not_a_tar_is_refused():
    with pytest.raises(BlockDiffError, match="not a readable tar"):
        with open_delta(io.BytesIO(b"not a tar at all" * 100)):
            pass


# --- applying -----------------------------------------------------------------------


@zstd_needed
def test_a_rebuild_is_reconstructed_from_the_slot_and_the_literals(tmp_path):
    source = _image(1, 2, 3, 4, 0, 5)
    target = _image(5, 1, 9, 0, 0, 4) + b"tail"
    delta, _ = _encode(tmp_path, source, target)
    assert _apply(tmp_path, delta, source, target) == target


@zstd_needed
def test_runs_off_the_target_grid_are_reconstructed(tmp_path):
    source = _image(1, 2)
    head = b"h" * 2560
    target = head + _image(2) + b"x" + _image(1, 0) + b"t" * 100
    runs = [Op(LITERAL, 2560), Op(COPY, BS, BS), Op(LITERAL, 1), Op(COPY, BS, 0)]
    runs += [Op(ZERO, BS), Op(LITERAL, 100)]
    delta = _delta_with_literals(
        Ops(BS, len(target), len(source), runs), head + b"x" + b"t" * 100
    )
    assert _apply(tmp_path, delta, source, target) == target


@zstd_needed
def test_the_source_is_read_where_it_lies_and_never_copied(tmp_path, monkeypatch):
    """Nothing is staged: the applier must not need free space for the source."""
    import shutil

    monkeypatch.setattr(
        shutil, "disk_usage", lambda p: (_ for _ in ()).throw(AssertionError("staged"))
    )
    source = _image(1, 2)
    target = _image(2, 1)
    delta, _ = _encode(tmp_path, source, target)
    assert _apply(tmp_path, delta, source, target) == target


@zstd_needed
def test_a_reconstruction_that_is_not_the_image_is_refused(tmp_path):
    source = _image(1, 2)
    target = _image(1, 3)
    delta, _ = _encode(tmp_path, source, target)
    with pytest.raises(
        PartitionDeployError, match="hashes to .*, not the .* its descriptor says"
    ):
        _apply(tmp_path, delta, source, target, target_digest="a" * 64)


@zstd_needed
def test_a_delta_for_another_image_size_is_refused_before_writing(tmp_path):
    source = _image(1, 2)
    target = _image(1, 3)
    delta, _ = _encode(tmp_path, source, target)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 4 * BS)
    slot = tmp_path / "slot"
    slot.write_bytes(source)
    with pytest.raises(
        PartitionDeployError, match="reconstructs 8192 bytes but the image is 12288"
    ):
        apply_delta(
            io.BytesIO(delta),
            dst,
            source_dev=slot,
            source_digest_hex=_sha(source),
            source_size=len(source),
            target_size=3 * BS,
            target_digest=_sha(target),
        )
    assert dst.read_bytes() == b"\0" * 4 * BS


def _delta_with_literals(ops: Ops, literals: bytes) -> bytes:
    return _tar(
        [(OPS_MEMBER, ops.to_json()), (LITERALS_MEMBER, zstandard.compress(literals))]
    )


@zstd_needed
def test_a_literal_stream_that_ends_short_is_refused(tmp_path):
    source = _image(1)
    target = _image(2, 3)
    ops = Ops(BS, 2 * BS, BS, [Op(LITERAL, 2 * BS)])
    delta = _delta_with_literals(ops, _block(2))  # one block, two needed
    with pytest.raises(
        PartitionDeployError, match="literal stream ended 4096 bytes short"
    ):
        _apply(tmp_path, delta, source, target)


@zstd_needed
def test_literal_bytes_the_runs_do_not_use_are_refused(tmp_path):
    source = _image(1)
    target = _image(2)
    ops = Ops(BS, BS, BS, [Op(LITERAL, BS)])
    delta = _delta_with_literals(ops, _block(2) + b"extra")
    with pytest.raises(
        PartitionDeployError, match="more literal bytes than its runs use"
    ):
        _apply(tmp_path, delta, source, target)


@zstd_needed
def test_literals_that_are_not_zstd_are_refused(tmp_path):
    source = _image(1)
    target = _image(2)
    ops = Ops(BS, BS, BS, [Op(LITERAL, BS)])
    delta = _tar([(OPS_MEMBER, ops.to_json()), (LITERALS_MEMBER, b"not zstd" * 512)])
    with pytest.raises(PartitionDeployError):
        _apply(tmp_path, delta, source, target)


@zstd_needed
def test_a_source_that_does_not_hold_what_the_delta_names_is_refused(tmp_path):
    source = _image(1, 2)
    target = _image(2, 1)
    delta, _ = _encode(tmp_path, source, target)
    slot = tmp_path / "slot"
    slot.write_bytes(_image(1, 3))
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 2 * BS)
    with pytest.raises(PartitionDeployError, match="not at the version"):
        apply_delta(
            io.BytesIO(delta),
            dst,
            source_dev=slot,
            source_digest_hex=_sha(source),
            source_size=len(source),
            target_size=len(target),
            target_digest=_sha(target),
        )


# --- compressed images ------------------------------------------------------------------


@zstd_needed
def test_a_compressed_image_is_decoded_on_the_way_to_the_partition(tmp_path):
    image = _image(1, 2, 3)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 4 * BS)
    written = write_compressed_image(
        io.BytesIO(zstandard.compress(image)), len(image), dst, digest=_sha(image)
    )
    assert written == len(image)
    assert dst.read_bytes()[: len(image)] == image


@zstd_needed
def test_a_compressed_image_that_is_cut_short_is_refused(tmp_path):
    image = _image(1, 2, 3)
    compressed = zstandard.compress(image)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 4 * BS)
    with pytest.raises(PartitionDeployError, match="zstd exited"):
        write_compressed_image(
            io.BytesIO(compressed[:-20]), len(image), dst, digest=_sha(image)
        )


@zstd_needed
def test_a_compressed_image_that_decodes_to_more_than_its_size_is_refused(tmp_path):
    """A second frame after the image's: the bytes written check out, the blob does
    not, and the excess is not read into memory to find that out."""
    image = _image(1, 2, 3)
    blob = zstandard.compress(image) + zstandard.compress(_image(4) * 64)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 4 * BS)
    with pytest.raises(
        PartitionDeployError, match="more bytes than its descriptor says"
    ):
        write_compressed_image(io.BytesIO(blob), len(image), dst, digest=_sha(image))


@zstd_needed
def test_garbage_after_the_frame_is_refused_even_unchecked(tmp_path):
    image = _image(1, 2, 3)
    blob = zstandard.compress(image) + b"not a frame" * 100
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 4 * BS)
    with pytest.raises(PartitionDeployError, match="zstd exited"):
        write_compressed_image(io.BytesIO(blob), len(image), dst, digest=None)


@zstd_needed
def test_only_zstd_is_handed_to_the_decoder(tmp_path):
    """`zstd -d` decodes gzip and xz as well: an unchecked blob of another format is
    not given the chance."""
    import gzip

    image = _image(1)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 2 * BS)
    with pytest.raises(PartitionDeployError, match="not a zstd stream"):
        write_compressed_image(
            io.BytesIO(gzip.compress(image)), len(image), dst, digest=None
        )


class _FailingSource:
    """Gives `good`, then fails as a pulled USB stick does."""

    def __init__(self, good: bytes) -> None:
        self._good = io.BytesIO(good)

    def read(self, size: int = -1) -> bytes:
        chunk = self._good.read(size)
        if not chunk:
            raise OSError(5, "Input/output error")
        return chunk


@zstd_needed
def test_a_source_that_fails_is_reported_as_itself(tmp_path):
    image = os.urandom(8 * BS)
    compressed = zstandard.compress(image)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 9 * BS)
    with pytest.raises(PartitionDeployError, match="cannot read the compressed stream"):
        write_compressed_image(
            _FailingSource(compressed[: len(compressed) // 2]),
            len(image),
            dst,
            digest=None,
        )


@zstd_needed
def test_a_consumer_that_fails_mid_stream_raises_its_own_error(tmp_path, monkeypatch):
    """The feeder is still writing when the consumer gives up: what the caller sees is
    the consumer's error, not the broken pipe the decoder's exit leaves behind."""
    image = os.urandom(256 * BS)  # incompressible: more than a pipe holds
    compressed = zstandard.compress(image)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 257 * BS)
    real_open = os.open

    def no_write(path, flags, *a, **kw):
        if Path(path) == dst and flags & os.O_WRONLY:
            raise PermissionError(13, "Permission denied")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", no_write)
    for _ in range(10):
        with pytest.raises(PartitionDeployError, match="cannot open .* for writing"):
            write_compressed_image(io.BytesIO(compressed), len(image), dst, digest=None)


@zstd_needed
def test_a_compressed_image_that_decodes_to_something_else_is_refused(tmp_path):
    image = _image(1, 2, 3)
    dst = tmp_path / "dst"
    dst.write_bytes(b"\0" * 4 * BS)
    with pytest.raises(PartitionDeployError, match="its descriptor says"):
        write_compressed_image(
            io.BytesIO(zstandard.compress(image)), len(image), dst, digest="b" * 64
        )


def test_without_zstd_the_applier_says_so(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(PartitionDeployError, match="no zstd"):
        apply_delta(
            io.BytesIO(b""),
            tmp_path / "dst",
            source_dev=tmp_path / "slot",
            source_digest_hex="a" * 64,
            source_size=BS,
            target_size=BS,
            target_digest="a" * 64,
        )
    with pytest.raises(PartitionDeployError, match="no zstd"):
        write_compressed_image(io.BytesIO(b""), BS, tmp_path / "dst", digest=None)
