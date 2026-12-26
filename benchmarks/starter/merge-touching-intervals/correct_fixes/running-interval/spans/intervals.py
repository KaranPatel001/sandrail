def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping closed intervals ``[start, end]``.

    Intervals that share an endpoint overlap. The result is sorted and
    disjoint.
    """
    merged: list[tuple[int, int]] = []
    current: tuple[int, int] | None = None
    for start, end in sorted(intervals):
        if current is not None and start <= current[1]:
            current = (current[0], max(current[1], end))
            continue
        if current is not None:
            merged.append(current)
        current = (start, end)
    if current is not None:
        merged.append(current)
    return merged


def total_covered(intervals: list[tuple[int, int]]) -> int:
    """Total length covered by the intervals, counting overlaps once."""
    return sum(end - start for start, end in merge_intervals(intervals))
