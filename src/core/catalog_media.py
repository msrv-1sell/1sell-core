import json
import re
import subprocess
from hashlib import sha256

from sqlalchemy import case, cast, func
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

SELLER_CLIP_PATH = r"/seller-(products|variants)/[0-9a-f]{64}/gallery/[0-9a-f]{64}[.]mp4$"
SELLER_CLIP = re.compile(SELLER_CLIP_PATH)
VIDEO_LIMIT = 10 * 1024 * 1024


def catalog_media_kind(url):
    return "video" if SELLER_CLIP.search(url) else "image"


def catalog_media_urls(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [url for url in value if isinstance(url, str) and url] if isinstance(value, list) else []


def catalog_photo_id(url):
    return sha256(url.encode()).hexdigest()


def catalog_gallery_items(urls, alts=None):
    items = []
    for url in urls:
        kind = catalog_media_kind(url)
        item = {"kind": kind, "url": url}
        alt = alts.get(catalog_photo_id(url)) if kind == "image" and alts else None
        if alt:
            item["alt"] = alt
        items.append(item)
    return items


def update_catalog_images(current, incoming):
    """Image imports replace photos while preserving clips added by the seller."""
    column_type = current.type
    current, incoming = cast(current, JSONB), cast(incoming, JSONB)
    clause = f'@ like_regex "{SELLER_CLIP_PATH}"'
    clips = func.jsonb_path_query_array(current, cast(f"$[*] ? ({clause})", JSONPATH))
    photos = func.jsonb_path_query_array(current, cast(f"$[*] ? (!({clause}))", JSONPATH))
    replacement = case((func.jsonb_typeof(incoming) == "array", incoming), else_=cast([], JSONB))
    missing_clips = func.jsonb_path_query_array(
        clips, cast("$[*] ? (!(@ == $incoming[*]))", JSONPATH),
        func.jsonb_build_object("incoming", replacement),
    )
    merged = case(
        (func.coalesce(func.jsonb_array_length(clips), 0) == 0, incoming),
        (photos == replacement, current),
        else_=replacement.op("||")(missing_clips),
    )
    return cast(merged, column_type)


def validate_clip(data):
    # Require an MP4 file type box before invoking the demuxer. Limit it to
    # stdin and parse metadata without decoding or following media references.
    if len(data) < 16 or data[4:8] != b"ftyp" or data[8:12] == b"qt  ":
        raise ValueError("Expected an MP4 file")
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-f", "mov", "-protocol_whitelist", "pipe",
             "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,pix_fmt:stream_disposition=attached_pic",
             "-of", "json", "-i", "pipe:0"],
            input=data, capture_output=True, timeout=5, check=True,
        )
        metadata = json.loads(result.stdout)
        duration = float(metadata["format"]["duration"])
        tracks = metadata["streams"]
        video, = [track for track in tracks if track["codec_type"] == "video"]
        if (
            not 0 < duration <= 120
            or video.get("codec_name") != "h264"
            or video.get("pix_fmt") not in {"yuv420p", "yuvj420p"}
            or video["disposition"]["attached_pic"]
            or not 1 <= video["width"] <= 1920
            or not 1 <= video["height"] <= 1920
            or any(track["codec_type"] != "video" and track.get("codec_name") != "aac" for track in tracks)
        ):
            raise ValueError("Unsupported video tracks")
    except (subprocess.SubprocessError, KeyError, TypeError) as exc:
        raise ValueError("Invalid MP4 file") from exc
