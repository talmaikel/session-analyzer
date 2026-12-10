from common.youtube import youtube_link


def test_turn_time_is_added_to_the_excerpt_start():
    # Excerpt at 02:00, turn at 00:15 -> opens the video at 02:15.
    assert youtube_link("https://www.youtube.com/watch?v=abc123", 120, 15) == \
        "https://www.youtube.com/watch?v=abc123&t=135"


def test_short_links_and_fractions():
    assert youtube_link("https://youtu.be/abc123", 0, 7.9) == "https://youtu.be/abc123?t=7"


def test_an_existing_timestamp_is_replaced():
    assert youtube_link("https://www.youtube.com/watch?v=abc123&t=42s&list=L1", 60, 0) == \
        "https://www.youtube.com/watch?v=abc123&list=L1&t=60"
