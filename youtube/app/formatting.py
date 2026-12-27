"""Shape raw caption snippets into a compact, citable, pageable response."""

import re
import unicodedata
from typing import Any


WHITESPACE_RE = re.compile(r"\s+")


def clean_text(text: str) -> str:
    return WHITESPACE_RE.sub(" ", text or "").strip()


def fold_text(text: str) -> str:
    """Case-fold and strip diacritics so accent-insensitive searches match cleanly."""
    normalized = unicodedata.normalize("NFD", text or "")
    stripped = "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    return WHITESPACE_RE.sub(" ", stripped).strip().casefold()


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def window(snippets: list[dict[str, Any]], start: float | None, end: float | None) -> list[dict[str, Any]]:
    """Keep the snippets that begin inside [start, end)."""
    return [
        snippet
        for snippet in snippets
        if (start is None or snippet["start"] >= start) and (end is None or snippet["start"] < end)
    ]


def paragraphs(snippets: list[dict[str, Any]], paragraph_seconds: float) -> list[dict[str, Any]]:
    """Merge consecutive snippets into blocks spanning about `paragraph_seconds`.

    Captions arrive as 2-4 second fragments; one timestamp per fragment would double
    the token count for no gain. A block keeps the start of its first fragment so the
    agent can still cite a position.
    """
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for snippet in snippets:
        text = clean_text(snippet["text"])
        if not text:
            continue
        if current is None or snippet["start"] - current["start"] >= paragraph_seconds:
            current = {"start": snippet["start"], "parts": []}
            blocks.append(current)
        current["parts"].append(text)
    return [
        {"start": block["start"], "text": f"[{format_timestamp(block['start'])}] {' '.join(block['parts'])}"}
        for block in blocks
    ]


def paginate(items: list[dict[str, Any]], max_chars: int, key: str = "text") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Cut `items` at the last whole item under `max_chars`.

    Always keeps at least one item so a single oversized block still makes progress.
    Returns the kept items and the paging fields (`truncated`, `next_start`, ...).
    """
    total_chars = sum(len(item[key]) + 1 for item in items)
    kept: list[dict[str, Any]] = []
    used = 0
    for item in items:
        cost = len(item[key]) + 1
        if kept and used + cost > max_chars:
            break
        kept.append(item)
        used += cost
    truncated = len(kept) < len(items)
    paging: dict[str, Any] = {"chars": used, "total_chars": total_chars, "truncated": truncated}
    if truncated:
        # Never rounded: rounding 49.226 up to 49.23 would make the next page's
        # `start >= next_start` window skip the caption at the boundary.
        paging["next_start"] = items[len(kept)]["start"]
    return kept, paging


def render(
    snippets: list[dict[str, Any]],
    *,
    output: str,
    start: float | None,
    end: float | None,
    max_chars: int,
    paragraph_seconds: float,
) -> dict[str, Any]:
    selected = window(snippets, start, end)
    if output == "segments":
        # `start` stays raw for paging; `t` is the rounded value shown to the agent.
        items = [
            {
                "start": snippet["start"],
                "t": round(snippet["start"], 2),
                "d": round(snippet["duration"], 2),
                "text": clean_text(snippet["text"]),
            }
            for snippet in selected
            if clean_text(snippet["text"])
        ]
        kept, paging = paginate(items, max_chars)
        return {"segments": [{k: v for k, v in item.items() if k != "start"} for item in kept], **paging}

    blocks = paragraphs(selected, paragraph_seconds)
    kept, paging = paginate(blocks, max_chars)
    return {"text": "\n".join(block["text"] for block in kept), **paging}


def duration(snippets: list[dict[str, Any]]) -> float | None:
    if not snippets:
        return None
    last = snippets[-1]
    return round(last["start"] + last["duration"], 2)


def search_snippets(
    snippets: list[dict[str, Any]],
    query: str,
    *,
    context_segments: int = 1,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Case-insensitive, accent-folded substring or multi-word search across caption snippets."""
    cleaned_query = clean_text(query)
    folded_query = fold_text(cleaned_query)
    ctx_n = max(0, min(5, int(context_segments)))
    cleaned = [
        {
            "start": float(snippet["start"]),
            "duration": float(snippet["duration"]),
            "text": text,
            "folded": fold_text(text),
        }
        for snippet in snippets
        if (text := clean_text(snippet.get("text", "")))
    ]
    if not folded_query or not cleaned:
        return {"query": cleaned_query, "match_count": 0, "matches": []}

    words = folded_query.split()
    all_matches: list[dict[str, Any]] = []
    n = len(cleaned)
    for idx, item in enumerate(cleaned):
        haystack = item["folded"]
        if len(words) == 1:
            matched = folded_query in haystack
        else:
            matched = folded_query in haystack or all(word in haystack for word in words)
            if not matched and idx + 1 < n:
                next_haystack = cleaned[idx + 1]["folded"]
                if folded_query in f"{haystack} {next_haystack}" and folded_query not in next_haystack:
                    matched = True
        if not matched:
            continue
        lo = max(0, idx - ctx_n)
        hi = min(n, idx + ctx_n + 1)
        context_text = " ".join(cleaned[j]["text"] for j in range(lo, hi))
        all_matches.append(
            {
                "start": round(item["start"], 2),
                "duration": round(item["duration"], 2),
                "timestamp": format_timestamp(item["start"]),
                "text": item["text"],
                "context": context_text,
            }
        )

    if max_chars is not None and max_chars > 0 and all_matches:
        kept: list[dict[str, Any]] = []
        used = 0
        for match in all_matches:
            cost = len(match["context"]) + len(match["text"]) + 32
            if kept and used + cost > max_chars:
                break
            kept.append(match)
            used += cost
        if len(kept) < len(all_matches):
            return {
                "query": cleaned_query,
                "match_count": len(kept),
                "total_matches": len(all_matches),
                "truncated": True,
                "matches": kept,
            }

    return {"query": cleaned_query, "match_count": len(all_matches), "matches": all_matches}


def format_transcript_response(
    result: dict[str, Any],
    *,
    output: str = "text",
    start: float | None = None,
    end: float | None = None,
    max_chars: int,
    paragraph_seconds: float = 45,
    include_languages: bool = False,
    q: str | None = None,
    context_segments: int = 1,
) -> dict[str, Any]:
    """Assemble the public /transcript (and MCP youtube_transcript) payload."""
    data: dict[str, Any] = {
        key: result[key]
        for key in ("video_id", "url", "title", "channel", "language_code", "language", "is_generated", "fallback")
        if result.get(key) is not None
    }
    data["duration"] = result.get("length_seconds") or duration(result["snippets"])
    if start is not None:
        data["start"] = start
    if end is not None:
        data["end"] = end
    if q is not None:
        selected = window(result["snippets"], start, end)
        data.update(search_snippets(selected, q, context_segments=context_segments, max_chars=max_chars))
    else:
        data.update(
            render(
                result["snippets"],
                output=output,
                start=start,
                end=end,
                max_chars=max_chars,
                paragraph_seconds=paragraph_seconds,
            )
        )
    if include_languages or result.get("fallback"):
        # On a fallback the agent needs the list to decide whether to retry.
        data["available_languages"] = result["available_languages"]
    data["cached"] = result["cached"]
    return data
