from apis.types import MediaItem


def media_content_type(item: MediaItem, raw: bytes) -> str:
    if item.media_type != "photo":
        return "video/mp4"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return "image/jpeg"
