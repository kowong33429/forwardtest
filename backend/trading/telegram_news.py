"""Listing news from the exchanges' official public Telegram channels, read from the web preview t.me/s/<channel> (no account, no key). Times in UTC.
NOT used for trading yet: the news status page checks whether this server can read them. Research (lab e516, e517): Upbit's channel carried 160 of 160
listing notices within a minute (Aug 2025 - Dec 2026); OKX's two channels carry most, its pair list fills the rest."""
import html
import re

import pandas as pd
import requests

UA = {"User-Agent": "Mozilla/5.0"}
UPBIT, OKX_EN, OKX_CN = "upbit_news", "OKXAnnouncements", "OKXAnnouncements_CN"
FEED = "NewListingsFeed"      # a private feed of all exchanges' listings, not an official channel


def posts(channel):
    """[(time, text)] of the channel's newest page (about 20 posts)."""
    r = requests.get(f"https://t.me/s/{channel}", headers=UA, timeout=10)
    r.raise_for_status()
    out = []
    for b in r.text.split('<div class="tgme_widget_message_wrap')[1:]:
        t = re.search(r'<time[^>]*datetime="([^"]+)"', b)
        x = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', b, re.S)
        if t:
            text = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", x.group(1)))) if x else ""
            out.append((pd.Timestamp(t.group(1)).tz_convert(None), text))
    if not out:
        raise ValueError("page answered but no post was recognised")
    return out
