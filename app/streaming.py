"""Single byte ranges shared by the browser and Subsonic passthrough."""
import asyncio
import re

from starlette.responses import Response, StreamingResponse

CHUNK = 128 * 1024


def byte_range(header, size):
    if not header or not header.lower().startswith("bytes=") or "," in header:
        # Multiple ranges are optional. Ignore the whole header, never splice ranges.
        return 0, size - 1, False
    match = re.fullmatch(r"([0-9]{0,20})-([0-9]{0,20})", header[6:].strip())
    if not match or size <= 0:
        raise ValueError
    left, right = match.groups()
    if left:
        start = int(left)
        end = min(int(right), size - 1) if right else size - 1
    else:
        start, end = max(0, size - int(right)), size - 1
    if start > end:
        raise ValueError
    return start, end, True


def unavailable():
    return Response(status_code=503, headers={"Retry-After": "3", "Cache-Control": "no-store"})


async def stream_bytes(request, storage, tid, size, media_type):
    try:
        start, end, partial = byte_range(request.headers.get("range"), size)
    except ValueError:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    if not size:
        return Response(media_type=media_type)

    async def read(pos):
        stop = min(end, pos + CHUNK - 1)
        result = await storage.read_file_range(tid, pos, stop)
        if not result or result[1:] != (pos, stop) or len(result[0]) != stop - pos + 1:
            raise OSError("Incomplete audio range")
        return result[0]

    try:
        first = await asyncio.wait_for(read(start), 14)
    except (OSError, asyncio.TimeoutError):
        return unavailable()

    async def body():
        yield first
        pos = start + len(first)
        while pos <= end:
            # After headers, abort a failed response so clients can resume at
            # their actual offset. Never pad missing pieces or report success.
            chunk = await read(pos)
            yield chunk
            pos += len(chunk)

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)}
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(body(), status_code=206 if partial else 200,
                             media_type=media_type, headers=headers)
