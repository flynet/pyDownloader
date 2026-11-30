"""URL helpers: candidate classification, normalization and resolving of relative links."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

MANIFEST_EXTENSIONS = (".m3u8", ".mpd")

MANIFEST_CONTENT_TYPES = {
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "application/dash+xml",
}
MP4_CONTENT_TYPE = "video/mp4"
#: Content types of an audio file: the source is saved as ``.mp3`` (spec 5.2 p.4).
#: ``audio/mpegurl`` is a playlist, so it stays in the manifest list above.
AUDIO_CONTENT_TYPES = {
    "audio/mpeg",
    "audio/mp3",
    "audio/mp4",
    "audio/aac",
    "audio/x-m4a",
    "audio/ogg",
    "audio/opus",
    "audio/flac",
    "audio/wav",
    "audio/x-wav",
    "audio/x-aiff",
}
#: Extensions of an audio file in the path, the sign of a direct audio source.
AUDIO_EXTENSIONS = {".mp3", ".ogg", ".opus", ".flac", ".wav", ".aac"}

# Query parameters that carry per-session tokens: they change between requests,
# so URLs are deduplicated without them.
VOLATILE_QUERY_KEYS = {
    "auth",
    "authkey",
    "amz",
    "ck",
    "expires",
    "expiry",
    "expire",
    "hash",
    "key",
    "kv",
    # phncdn CDN: h= signature, e= expiry, f= flag — all per-file volatile.
    "h",
    "e",
    "f",
    # phncdn signs the same path with a time window on the page load: the window
    # is per request, not a name of the clip, so the key of the row drops it.
    "validfrom",
    "validto",
    "policy",
    "session",
    "sid",
    "sig",
    "signature",
    "ss",
    "token",
    "tok",
    "x-amz-credential",
    "x-amz-date",
    "x-amz-expires",
    "x-amz-signature",
}


#: phncdn signs a file two ways: ``h``/``e``/``f`` is spent by the first request
#: (the player consumes it), ``validfrom``/``validto``/``hash`` is a window of time
#: in which the file answers to any client of the session (spec 6.1).
WINDOW_QUERY_KEYS = {"validfrom", "validto"}


def is_windowed(url: str) -> bool:
    """``True`` for a URL signed with a time window, not for a single-use signature."""
    keys = {key.lower() for key, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}
    return all(key in keys for key in WINDOW_QUERY_KEYS)


#: phncdn serves one file from many mirror hosts (``hv-h``, ``ev-h``, ``ss``, ``cd``).
#: Which mirror the player asks for is chosen per load of the page: the page opened
#: by the browser is signed on ``hv-h``, its reload makes the player play ``ev-h``.
#: A path on two mirrors is the same file, so the mirror is dropped from the keys
#: of a stream: without that, one reload adds a second row for the same clip.
CDN_MIRROR_DOMAINS = ("phncdn.com",)


def canonical_host(url: str) -> str:
    """``scheme://host`` with the mirror host of a CDN replaced by its domain."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    for domain in CDN_MIRROR_DOMAINS:
        if host == domain or host.endswith("." + domain):
            netloc = domain
            port = parts.port
            if port:
                default = 443 if parts.scheme == "https" else 80
                if port != default:
                    netloc = f"{domain}:{port}"
            return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return url


def normalize_content_type(content_type: str | None) -> str:
    """Content type without parameters, lower case (``charset`` part is dropped)."""
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def is_audio_content_type(content_type: str | None) -> bool:
    """``True`` for the content type of an audio file, ``False`` for a manifest."""
    return normalize_content_type(content_type) in AUDIO_CONTENT_TYPES


def is_audio_path(url: str) -> bool:
    """``True`` when the path of a URL is a direct audio file (``.mp3`` and friends)."""
    return path_extension(url) in AUDIO_EXTENSIONS


def path_extension(url: str) -> str:
    """Extension of the path part, lower case, ignoring the query string."""
    path = urlsplit(url).path
    dot = path.rfind(".")
    if dot == -1:
        return ""
    return path[dot:].lower()


def is_manifest_url(url: str) -> bool:
    """``True`` if the URL points to an HLS or DASH manifest (``.m3u8``/``.mpd``)."""
    ext = path_extension(url)
    if ext in MANIFEST_EXTENSIONS:
        return True
    # Some CDN serve manifests without a recognizable extension in the path.
    return any(ext in url for ext in MANIFEST_EXTENSIONS)


def normalize_url(url: str, volatile_keys: set[str] = VOLATILE_QUERY_KEYS) -> str:
    """Key for duplicate detection: fragment removed, volatile query params dropped.

    Remaining query parameters (tokens, signatures) are kept, because for many
    sites the full URL is the only reliable identifier.
    """
    parts = urlsplit(canonical_host(url))
    kept = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in volatile_keys
    ]
    query = "&".join(f"{k}={v}" for k, v in kept)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def resolve_url(base: str, target: str) -> str:
    """Resolve a relative link against the URL of the manifest that contains it.

    A relative reference without a query inherits the query of the manifest
    (token/signature inheritance). Absolute references are returned unchanged:
    their own query is authoritative. This mirrors the Java app, where a CDN
    signature on the playlist applies to the segments below it.
    """
    if not target:
        return base
    ref = urlsplit(target)
    if ref.scheme:
        return target
    resolved = urljoin(base, target)
    if ref.query:
        return resolved
    base_query = urlsplit(base).query
    if not base_query:
        return resolved
    parts = urlsplit(resolved)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, base_query, parts.fragment))


def path_of(url: str) -> str:
    """Path part of a URL, query and fragment stripped."""
    return urlsplit(url).path


def page_key(url: str) -> str:
    """Address of a page of the browser, without the marks a redirect adds.

    A video site opens ``www.`` in front of the host, adds a trailing slash, and
    writes the parameters of its player in an order of its own, so the address the
    row keeps and the address of the window are the same page in another spelling.
    Only the domain of the site is kept: a mirror of it (``rt.pornhub.com``) serves
    the same page.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    labels = host.split(".")
    suffixes = {"co", "com", "net", "org", "ac", "gov", "edu"}
    if len(labels) >= 3 and labels[-2] in suffixes:
        domain = ".".join(labels[-3:])
    elif len(labels) >= 2:
        domain = ".".join(labels[-2:])
    else:
        domain = host
    path = parts.path.rstrip("/")
    query = "&".join(sorted(f"{key}={value}" for key, value in parse_qsl(parts.query)))
    return f"{domain}{path}?{query}"


def last_segment(url: str) -> str:
    """File name of a URL (last path segment), query and fragment stripped."""
    path = urlsplit(url).path
    return path.rsplit("/", 1)[-1] if "/" in path else path


def dir_prefix(url: str) -> str:
    """Directory of a URL as ``scheme://host/dir/`` (query stripped, mirror hosts merged)."""
    parts = urlsplit(canonical_host(url))
    path = parts.path
    trimmed = path.rsplit("/", 1)[0] if "/" in path else ""
    return urlunsplit((parts.scheme, parts.netloc, trimmed + "/", "", ""))


#: Height of the quality written in the path of a CDN: phncdn keeps every quality
#: in its own folder (``1080P_4000K_394692231.mp4``), so the folder name is the
#: only mark of the quality the address of the page carries.
_HEIGHT_IN_PATH = re.compile(r"(?:^|[/_.])(\d{3,4})[Pp](?:_|\b)")


def height_of_url(url: str) -> int:
    """Height of the quality named in the path of a URL, ``0`` when the path has none."""
    match = _HEIGHT_IN_PATH.search(urlsplit(url).path)
    return int(match.group(1)) if match else 0


#: Extensions that identify a media segment of an HLS stream.
SEGMENT_EXTENSIONS = {".m4s", ".ts", ".mp2t", ".m4v", ".m4a", ".aac", ".ac3", ".ec3"}
#: A media segment including the name phncdn gives its fragments (``f1a1-1.mp4``).
MEDIA_EXTENSIONS = SEGMENT_EXTENSIONS | {".mp4"}


def is_segment_path(url: str) -> bool:
    """``True`` for a media segment or key file of a stream."""
    ext = path_extension(url)
    return ext in SEGMENT_EXTENSIONS or ext == ".key"


def base_dir_url(final_url: str) -> str:
    """URL of the directory containing the manifest, for ``urljoin`` of relative links."""
    parts = urlsplit(final_url)
    path = parts.path
    if path.endswith("/"):
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    trimmed = path.rsplit("/", 1)[0] if "/" in path else ""
    return urlunsplit((parts.scheme, parts.netloc, trimmed + "/", "", ""))


def name_pattern(url: str) -> str:
    """File name of a URL with every run of digits replaced: ``seg-12.m4s`` -> ``seg-#.m4s``.

    The segment index is the part of a name that changes inside one stream, so the
    pattern is the shape of the names a clip uses.
    """
    return re.sub(r"\d+", "#", last_segment(url))


def stable_query(url: str) -> str:
    """Query of a URL without the volatile signature tokens, in sorted order.

    The tokens a CDN gives to every file (``h``, ``e``, ``token``) are dropped, the
    parameters that name the clip on the page stay: they are the only mark that
    separates two clips served from one directory.
    """
    parts = urlsplit(url)
    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in VOLATILE_QUERY_KEYS
    ]
    return "&".join(f"{key}={value}" for key, value in sorted(kept))


def clip_key(url: str) -> str:
    """One clip of a page: its directory and the parameters that name it."""
    return f"{dir_prefix(url)}#{stable_query(url)}"


def stream_key(url: str) -> str:
    """Group of files of one stream: directory, shape of the names, stable query.

    A feed that plays many clips from one CDN directory gives every clip its own
    names (``seg-1.ts``, ``seg-2.ts`` …) and its own token. This key keeps the files
    of one clip together and apart from the files of the next clip.
    """
    return f"{clip_key(url)}#{name_pattern(url)}"


def origin_of(url: str) -> str:
    """``Origin`` header value for a URL (``scheme://host[:port]``)."""
    parts = urlsplit(url)
    netloc = parts.netloc
    host = parts.hostname or ""
    port = parts.port
    if port and host:
        default = 443 if parts.scheme == "https" else 80
        if port == default:
            netloc = host
    return urlunsplit((parts.scheme, netloc, "", "", ""))
