"""Minimal coordinate-sorted indexed BAM writer for tests."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pysam


def write_indexed_bam(
    bam_path: Path,
    contigs: Sequence[tuple[str, int, str]],
    *,
    reads_per_contig: int = 15,
) -> Path:
    """Write a coordinate-sorted BAM and its ``.bai`` index for *contigs*.

    Each entry in *contigs* is ``(contig_name, contig_length, read_seq)`` and emits
    *reads_per_contig* aligned forward-strand reads starting at position 0 with MAPQ 60.
    """
    header = {
        'HD': {'VN': '1.0', 'SO': 'coordinate'},
        'SQ': [{'SN': name, 'LN': length} for name, length, _ in contigs],
    }
    with pysam.AlignmentFile(str(bam_path), 'wb', header=header) as bam:
        for ref_idx, (_, _, read_seq) in enumerate(contigs):
            quals = pysam.qualitystring_to_array('I' * len(read_seq))
            cigar = ((0, len(read_seq)),)
            for i in range(reads_per_contig):
                seg = pysam.AlignedSegment()
                seg.query_name = f'r_{ref_idx}_{i}'
                seg.query_sequence = read_seq
                seg.flag = 0
                seg.reference_id = ref_idx
                seg.reference_start = 0
                seg.mapping_quality = 60
                seg.cigar = cigar
                seg.query_qualities = quals
                seg.next_reference_id = -1
                seg.next_reference_start = -1
                seg.template_length = 0
                bam.write(seg)
    pysam.index(str(bam_path))
    return bam_path
