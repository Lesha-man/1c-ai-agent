from __future__ import annotations


def source_windows(
    content: str,
    lines: set[int],
    context: int,
) -> tuple[tuple[str, int, int], ...]:
    split = content.splitlines()
    if not split:
        return ((content, 1, 1),)
    if not lines:
        end = min(len(split), max(1, context * 2 + 1))
        return (("\n".join(split[:end]), 1, end),)

    clamped = sorted({min(max(line, 1), len(split)) for line in lines})
    intervals: list[tuple[int, int]] = []
    for line in clamped:
        start = max(1, line - context)
        end = min(len(split), line + context)
        if intervals and start <= intervals[-1][1] + 1:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], end))
        else:
            intervals.append((start, end))
    return tuple(
        ("\n".join(split[start - 1 : end]), start, end)
        for start, end in intervals
    )


def source_excerpt(
    content: str,
    lines: set[int],
    context: int,
) -> tuple[str, int, int]:
    return source_windows(content, lines, context)[0]
