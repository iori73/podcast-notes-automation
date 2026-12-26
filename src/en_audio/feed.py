"""Private podcast feed: RSS 2.0 + iTunes tags, hosted on Cloudflare R2 (free tier).

Layout in the bucket (everything under an unguessable token):
    <token>/feed.xml
    <token>/cover.jpg
    <token>/audio/<episode_id>.mp3

Without R2 credentials everything is written to data/english_audio/public/<token>/
instead, and `english_audio.py republish` uploads it once R2 is configured.
"""

from __future__ import annotations

import html
import shutil
import subprocess
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import List, Optional
from xml.sax.saxutils import escape

from .config import DATA_DIR, EnglishAudioConfig

FEED_TITLE = "Your Episodes — in English"
FEED_DESC = ("Private, personal-use feed: Japanese podcast episodes saved on Spotify, "
             "translated into natural English with AI and voiced locally.")
LOCAL_ROOT = DATA_DIR / "public"


class Publisher:
    def __init__(self, cfg: EnglishAudioConfig):
        self.cfg = cfg
        self.r2 = cfg.r2
        self._s3 = None

    # ------------------------------------------------------------ storage
    @property
    def remote(self) -> bool:
        return self.r2.enabled

    def base_url(self) -> str:
        if self.remote:
            return f"{self.r2.public_base_url.rstrip('/')}/{self.cfg.feed_prefix}"
        return (LOCAL_ROOT / self.cfg.feed_prefix).as_uri()

    def feed_url(self) -> str:
        return f"{self.base_url()}/feed.xml"

    def s3(self):
        if self._s3 is None:
            import boto3

            self._s3 = boto3.client(
                "s3",
                endpoint_url=f"https://{self.r2.account_id}.r2.cloudflarestorage.com",
                aws_access_key_id=self.r2.access_key_id,
                aws_secret_access_key=self.r2.secret_access_key,
                region_name="auto",
            )
        return self._s3

    def put(self, local: Path, key: str, content_type: str) -> None:
        if self.remote:
            self.s3().upload_file(str(local), self.r2.bucket, f"{self.cfg.feed_prefix}/{key}",
                                  ExtraArgs={"ContentType": content_type})
        else:
            dest = LOCAL_ROOT / self.cfg.feed_prefix / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            if local.resolve() != dest.resolve():
                shutil.copyfile(local, dest)

    def delete(self, key: str) -> None:
        if self.remote:
            self.s3().delete_object(Bucket=self.r2.bucket, Key=f"{self.cfg.feed_prefix}/{key}")
        else:
            (LOCAL_ROOT / self.cfg.feed_prefix / key).unlink(missing_ok=True)

    # ------------------------------------------------------------ publishing
    def publish_episode(self, ep: dict, mp3: Path) -> None:
        self.put(mp3, f"audio/{ep['id']}.mp3", "audio/mpeg")

    def publish_feed(self, episodes: List[dict]) -> Path:
        """episodes: published, newest first. Trims to keep_items; returns expired ones."""
        keep, expired = episodes[: self.cfg.keep_items], episodes[self.cfg.keep_items:]
        for ep in expired:
            self.delete(f"audio/{ep['id']}.mp3")
            ep["status"] = "expired"
        cover = ensure_channel_cover()
        if cover:
            self.put(cover, "cover.jpg", "image/jpeg")
        xml_path = DATA_DIR / "feed.xml"
        xml_path.write_text(build_feed(keep, self.base_url(), has_cover=bool(cover)))
        self.put(xml_path, "feed.xml", "application/rss+xml; charset=utf-8")
        return xml_path


def safe_name(text: str) -> str:
    import re

    return re.sub(r'[\\/:*?"<>|]', "", text).strip()[:150]


def copy_name(ep: dict) -> str:
    """Readable file name; series episodes get a zero-padded order prefix so they
    sort in listening order (【26-10】 would otherwise sort before 【26-2】)."""
    name = safe_name(f"[EN] {ep.get('show_name', '')} - {ep.get('title', ep['id'])}")
    if ep.get("series_index"):
        name = f"{int(ep['series_index']):02d} {name}"
    return name


def copy_to_folder(ep: dict, mp3: Path, folder: str) -> Optional[Path]:
    """Copy the MP3 (and its English script) into a synced folder such as iCloud
    Drive, under a readable name. No-op when folder is empty."""
    if not folder:
        return None
    dest = Path(folder).expanduser()
    if ep.get("series"):  # one folder per series, episodes numbered in series order
        dest = dest / safe_name(ep["series"])
    dest.mkdir(parents=True, exist_ok=True)
    name = copy_name(ep)
    shutil.copyfile(mp3, dest / f"{name}.mp3")
    script = mp3.with_name("script.md")
    if script.exists():
        shutil.copyfile(script, dest / f"{name} (script).md")
    return dest / f"{name}.mp3"


def _rfc2822(iso: Optional[str]) -> str:
    try:
        dt = datetime.fromisoformat(iso) if iso else datetime.now(timezone.utc)
    except ValueError:
        dt = datetime.now(timezone.utc)
    return format_datetime(dt)


def _hms(seconds: Optional[float]) -> str:
    s = int(seconds or 0)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def item_notes_html(ep: dict, script_md: str = "") -> str:
    parts = [
        f"<p><b>Original:</b> {html.escape(ep.get('title', ''))} — {html.escape(ep.get('show_name', ''))}<br>",
        f"<a href=\"{html.escape(ep.get('url', ''))}\">Listen to the original on Spotify</a></p>",
    ]
    if ep.get("summary"):
        parts.append(f"<p>{html.escape(ep['summary'])}</p>")
    parts.append("<p><i>AI translation (Gemini) and AI voices (Kokoro). Speaker turns are "
                 "inferred, so voices may occasionally switch at the wrong moment.</i></p>")
    if script_md:
        body = "".join(f"<p>{html.escape(p)}</p>" for p in script_md.split("\n\n")[4:] if p.strip())
        parts.append("<hr>" + body.replace("**", ""))
    return "".join(parts)


def build_feed(episodes: List[dict], base_url: str, has_cover: bool = True) -> str:
    items = []
    for ep in episodes:
        audio_url = f"{base_url}/audio/{ep['id']}.mp3"
        script_md = ""
        script_path = DATA_DIR / "episodes" / ep["id"] / "script.md"
        if script_path.exists():
            script_md = script_path.read_text()
        notes = item_notes_html(ep, script_md)
        image = (f'    <itunes:image href="{escape(ep["cover_image_url"])}"/>\n'
                 if ep.get("cover_image_url") else "")
        items.append(
            "  <item>\n"
            f"    <title>{escape('[EN] ' + ep.get('title', ''))}</title>\n"
            f"    <guid isPermaLink=\"false\">spotify-en-{escape(ep['id'])}</guid>\n"
            f"    <pubDate>{_rfc2822(ep.get('published_at'))}</pubDate>\n"
            f"    <enclosure url=\"{escape(audio_url)}\" length=\"{int(ep.get('mp3_bytes') or 0)}\" type=\"audio/mpeg\"/>\n"
            f"    <itunes:duration>{_hms(ep.get('duration_s'))}</itunes:duration>\n"
            f"    <itunes:author>{escape(ep.get('show_name', ''))}</itunes:author>\n"
            f"    <itunes:subtitle>{escape(ep.get('title_en', ''))}</itunes:subtitle>\n"
            f"    <description>{escape(notes)}</description>\n"
            f"    <content:encoded><![CDATA[{notes.replace(']]>', ']]&gt;')}]]></content:encoded>\n"
            f"{image}"
            "    <itunes:explicit>false</itunes:explicit>\n"
            "  </item>"
        )
    cover = f'  <itunes:image href="{escape(base_url)}/cover.jpg"/>\n' if has_cover else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/">\n'
        "<channel>\n"
        f"  <title>{escape(FEED_TITLE)}</title>\n"
        f"  <description>{escape(FEED_DESC)}</description>\n"
        "  <link>https://open.spotify.com/collection/your-episodes</link>\n"
        "  <language>en</language>\n"
        "  <itunes:author>Personal feed</itunes:author>\n"
        "  <itunes:block>yes</itunes:block>\n"
        "  <itunes:explicit>false</itunes:explicit>\n"
        '  <itunes:category text="Education"/>\n'
        f"{cover}"
        + "\n".join(items) + "\n"
        "</channel>\n</rss>\n"
    )


def ensure_channel_cover() -> Optional[Path]:
    """A plain 1400×1400 cover (Apple Podcasts needs a square ≥1400px image)."""
    path = DATA_DIR / "cover.jpg"
    if path.exists():
        return path
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
             "color=c=0x1f6f4a:s=1400x1400:d=1", "-vf",
             "drawtext=text='EN':fontcolor=white:fontsize=520:x=(w-text_w)/2:y=(h-text_h)/2",
             "-frames:v", "1", str(path)], check=True)
    except Exception:
        try:  # ffmpeg built without drawtext: a solid square still satisfies Apple
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=0x1f6f4a:s=1400x1400:d=1", "-frames:v", "1", str(path)],
                           check=True)
        except Exception:
            return None
    return path
