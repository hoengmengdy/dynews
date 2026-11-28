"""Recognize video links and build official embeds.

Videos are embedded with each platform's own player, never downloaded or
re-hosted: the creator keeps control (they can delete the post or disable
embedding) and the platform's terms are respected.
"""
import re
from urllib.parse import parse_qs, quote, urlparse

PROVIDERS = "Instagram, YouTube, TikTok or Facebook"

_INSTAGRAM = re.compile(r"^/(?:[A-Za-z0-9._]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]{5,40})/?$")
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_TIKTOK = re.compile(r"^/@[A-Za-z0-9._-]+/video/(\d{8,25})/?$")


SOCIAL_HOSTS = ("instagram.com", "instagr.am", "youtube.com", "youtu.be", "tiktok.com", "facebook.com", "fb.watch")


def is_social_link(url):
    """True for links to social-media post/video pages (which are not images or articles)."""
    try:
        host = (urlparse(url.strip() if re.match(r"^https?://", url.strip(), re.I) else "https://" + url.strip()).hostname or "")
    except (ValueError, AttributeError):
        return False
    host = host.lower().removeprefix("www.").removeprefix("m.").removeprefix("web.")
    return any(host == h or host.endswith("." + h) for h in SOCIAL_HOSTS)


def parse_video(url):
    """Return embed info for a supported video URL, or ``None``.

    Result keys: ``provider``, ``url`` (canonical link), ``embed`` (iframe src,
    when the platform uses an iframe), ``vertical`` (portrait player).
    """
    if not url:
        return None
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    path = parsed.path or "/"

    if host in ("instagram.com", "instagr.am"):
        match = _INSTAGRAM.match(path)
        if match:
            kind = "reel" if match.group(1) in ("reel", "reels") else match.group(1)
            canonical = f"https://www.instagram.com/{kind}/{match.group(2)}/"
            return {"provider": "instagram", "url": canonical, "embed": None, "vertical": kind == "reel"}
        return None

    if host in ("youtube.com", "youtube-nocookie.com", "youtu.be", "music.youtube.com"):
        video_id, vertical = None, False
        if host == "youtu.be":
            video_id = path.strip("/").split("/")[0]
        elif path == "/watch":
            video_id = (parse_qs(parsed.query).get("v") or [""])[0]
        else:
            parts = path.strip("/").split("/")
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
                video_id, vertical = parts[1], parts[0] == "shorts"
        if video_id and _YOUTUBE_ID.match(video_id):
            return {"provider": "youtube", "url": f"https://www.youtube.com/watch?v={video_id}",
                    "embed": f"https://www.youtube-nocookie.com/embed/{video_id}?rel=0", "vertical": vertical}
        return None

    if host == "tiktok.com":
        match = _TIKTOK.match(path)
        if match:
            return {"provider": "tiktok", "url": f"https://www.tiktok.com{path.rstrip('/')}",
                    "embed": f"https://www.tiktok.com/embed/v2/{match.group(1)}", "vertical": True}
        return None

    if host in ("facebook.com", "fb.watch", "web.facebook.com"):
        is_video = host == "fb.watch" or "/videos/" in path or path.startswith(("/watch", "/reel/", "/share/v/", "/share/r/"))
        if is_video:
            canonical = f"https://{'www.facebook.com' if host != 'fb.watch' else 'fb.watch'}{path}" + (
                f"?{parsed.query}" if parsed.query and path.startswith("/watch") else "")
            return {"provider": "facebook", "url": canonical,
                    "embed": "https://www.facebook.com/plugins/video.php?show_text=false&href=" + quote(canonical, safe=""),
                    "vertical": path.startswith(("/reel/", "/share/r/"))}
        return None
    return None
