"""Free backup voice: Microsoft Edge's neural text-to-speech through the edge-tts package (no API key).

It is an unofficial endpoint, so it is only used when Gemini speech is unavailable (quota, errors) or when
WALLE_TTS_PROVIDER=edge. Audio arrives as MP3 chunks, which ffmpeg decodes while they stream in.
"""

import logging

log = logging.getLogger("walle.edge")


async def stream(text: str, voice: str):
    """Yield MP3 chunks for `text`. Raises if the service can't be reached or returns no audio."""
    import edge_tts  # imported late: a missing package only disables this backup

    async for chunk in edge_tts.Communicate(text, voice, connect_timeout=10, receive_timeout=30).stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            yield bytes(chunk["data"])
