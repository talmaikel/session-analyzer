"""Links that open the original YouTube video at a moment of the excerpt."""

from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse


def youtube_link(youtube_url: str, excerpt_start: float, turn_start: float) -> str:
    """Open `youtube_url` at excerpt_start + turn_start seconds.

    Turn times are seconds from the start of the excerpt, so if the excerpt starts
    at 02:00, a turn at 00:15 opens the video at 02:15 (t=135).
    """
    seconds = int(excerpt_start + turn_start)  # YouTube's t= takes whole seconds
    url = urlparse(youtube_url)
    query = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True) if k not in ("t", "start")]
    query.append(("t", str(seconds)))
    return urlunparse(url._replace(query=urlencode(query)))
