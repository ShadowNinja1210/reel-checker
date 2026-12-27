import pytest

from common import canonical_reel_url


@pytest.mark.parametrize("url, expected", [
    ("https://www.instagram.com/reel/De7abc_1-/?utm_source=ig_web_copy_link&igsh=xyz",
     "https://www.instagram.com/reel/De7abc_1-/"),
    ("instagram.com/reels/ABC", "https://www.instagram.com/reel/ABC/"),
    ("https://instagram.com/p/Cxyz/?igsh=1", "https://www.instagram.com/p/Cxyz/"),
    ("www.instagram.com/tv/T1", "https://www.instagram.com/tv/T1/"),
])
def test_accepts_and_cleans_reel_links(url, expected):
    assert canonical_reel_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://evil.com/reel/abc",
    "https://www.instagram.com.evil.com/reel/abc/",
    "https://www.instagram.com/reel/abc/../../accounts/",
    "https://www.instagram.com/someuser/",
    "javascript:alert(1)",
    "",
    None,
])
def test_rejects_everything_else(url):
    assert canonical_reel_url(url) is None
