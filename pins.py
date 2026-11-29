#!/usr/bin/env python3
"""
GameTalk Pin feed builder
  Blogger posts -> vertical Pin images (1000x1500) -> rss.xml with the image attached

Pinterest's "Auto-publish" reads rss.xml and creates one Pin per item.
Runs on GitHub Actions; results are saved in this (public) repo and served by GitHub Pages.
"""
import html
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
from urllib.parse import urlparse, urlunparse
from xml.etree import ElementTree as ET

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# ------------------------------------------------------------------ settings
BLOG_URL = os.environ.get("BLOG_URL", "https://www.gametalkdaily.com").rstrip("/")
BRAND = os.environ.get("BRAND", "GAMETALK")            # shown as  GAME | TALK  on every Pin
SITE_NAME = os.environ.get("SITE_NAME", "GameTalk Daily")
MAX_AGE_DAYS = int(os.environ.get("MAX_AGE_DAYS", "7"))   # only posts from the last N days
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "5"))
TEXT_ONLY_PINS = os.environ.get("TEXT_ONLY_PINS", "1") == "1"   # make a title card when a post has no image
KEEP_ITEMS = 60

HERE = os.path.dirname(os.path.abspath(__file__))
PINS_DIR = os.path.join(HERE, "pins")
STATE_FILE = os.path.join(HERE, "state.json")
FEED_FILE = os.path.join(HERE, "rss.xml")
UA = "Mozilla/5.0 (compatible; GameTalkPinBot/1.0)"

repo = os.environ.get("GITHUB_REPOSITORY", "")      # e.g. "shemakap/gametalk-pins"
if os.environ.get("PAGES_BASE"):
    PAGES_BASE = os.environ["PAGES_BASE"].rstrip("/")
elif repo:
    owner, name = repo.split("/", 1)
    PAGES_BASE = f"https://{owner.lower()}.github.io/{name}"
else:
    PAGES_BASE = "https://example.github.io/gametalk-pins"

W, H = 1000, 1500
BLACK, WHITE = (10, 10, 10), (255, 255, 255)


# ------------------------------------------------------------------ helpers
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("items", [])
    return s


def save_state(s):
    s["items"] = s["items"][:KEEP_ITEMS]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1, ensure_ascii=False)


def find_font(size):
    for p in (os.path.join(HERE, "BarlowCondensed-ExtraBold.ttf"),
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def text_of(html_str):
    t = re.sub(r"(?is)<!--.*?-->|<(script|style)\b.*?</\1>", " ", html_str)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def first_image(content):
    """Best picture URL in the post: the big version if the image is a link, else the <img> itself."""
    m = re.search(r'(?is)<a[^>]+href=["\']([^"\']+)["\'][^>]*>\s*<img[^>]+src=["\']([^"\']+)["\']', content)
    cands = []
    if m:
        cands.append(m.group(1))
        cands.append(m.group(2))
    cands += re.findall(r'(?is)<img[^>]+src=["\']([^"\']+)["\']', content)
    for u in cands:
        if re.search(r"\.(jpe?g|png|webp)(\?|$)|googleusercontent|blogspot|bp\.blogspot|jsdelivr|githubusercontent", u, re.I):
            # ask Blogger for the large size
            u = re.sub(r"/(s\d+|w\d+-h\d+[^/]*)(-c)?/", "/s1600/", u)
            u = re.sub(r"=(s|w)\d+[^/?]*$", "=s1600", u)
            return u
    return None


def to_blog_domain(link):
    """Pinterest only accepts links on the claimed domain, so force the custom domain."""
    a, b = urlparse(link), urlparse(BLOG_URL)
    return urlunparse((b.scheme, b.netloc, a.path, "", "", ""))


def wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for word in text.split():
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def draw_logo(draw, cx, y, size=64):
    f = find_font(size)
    a, b = BRAND[:4], BRAND[4:]
    wa, wb = draw.textlength(a, font=f), draw.textlength(b, font=f)
    pad = int(size * 0.16)
    total = wa + 10 + wb + pad * 2
    x = cx - total / 2
    asc = int(size * 0.9)
    draw.text((x, y), a, font=f, fill=WHITE)
    bx = x + wa + 10
    draw.rectangle([bx, y + 2, bx + wb + pad * 2, y + asc + int(size * 0.2)], fill=WHITE)
    draw.text((bx + pad, y), b, font=f, fill=BLACK)


def make_pin(title, photo):
    """1000x1500 Pin: blurred backdrop, the post image on top, big title, logo at the bottom."""
    if photo is not None:
        bg = photo.copy()
        sc = max(W / bg.width, H / bg.height)
        bg = bg.resize((int(bg.width * sc) + 1, int(bg.height * sc) + 1), Image.LANCZOS)
        l, t = (bg.width - W) // 2, (bg.height - H) // 2
        bg = bg.crop((l, t, l + W, t + H)).filter(ImageFilter.GaussianBlur(28))
        bg = Image.blend(bg, Image.new("RGB", (W, H), BLACK), 0.62)
    else:
        bg = Image.new("RGB", (W, H), BLACK)
    canvas = bg.convert("RGB")
    d = ImageDraw.Draw(canvas)

    y = 90
    if photo is not None:
        w = 920
        ph = photo.resize((w, int(photo.height * w / photo.width)), Image.LANCZOS)
        ph = ph.crop((0, 0, w, min(ph.height, 640)))          # keep it from getting too tall
        canvas.paste(ph, ((W - w) // 2, y))
        y += ph.height + 60
    else:
        y = 260

    # title: largest size that fits in at most 6 lines
    area_bottom = H - 230
    for size in range(120, 50, -4):
        f = find_font(size)
        lines = wrap(d, title.upper(), f, 860)
        lh = int(size * 1.08)
        if len(lines) <= 6 and y + lh * len(lines) <= area_bottom:
            break
    if photo is None:                                   # title card: centre the text vertically
        y = max(120, (area_bottom - lh * len(lines)) // 2)
    for i, line in enumerate(lines):
        d.text((70, y + i * lh), line, font=f, fill=WHITE)

    d.rectangle([70, H - 215, 190, H - 207], fill=WHITE)            # small accent bar
    draw_logo(d, W / 2, H - 170, 70)
    f2 = find_font(34)
    t2 = BLOG_URL.replace("https://", "").replace("http://", "").replace("www.", "")
    d.text(((W - d.textlength(t2, font=f2)) / 2, H - 70), t2, font=f2, fill=(190, 190, 190))
    return canvas


def download_image(url):
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
        r.raise_for_status()
        return Image.open(io.BytesIO(r.content)).convert("RGB")
    except Exception as e:
        print("  could not use image:", e)
        return None


# ------------------------------------------------------------------ main
def fetch_posts():
    r = requests.get(f"{BLOG_URL}/feeds/posts/default?alt=json&max-results=30",
                     headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    out = []
    for e in r.json().get("feed", {}).get("entry", []):
        link = next((l["href"] for l in e.get("link", []) if l.get("rel") == "alternate"), None)
        if not link:
            continue
        pid = re.search(r"post-(\d+)", e["id"]["$t"])
        content = (e.get("content") or {}).get("$t", "")
        out.append({
            "id": pid.group(1) if pid else re.sub(r"\W+", "", e["id"]["$t"])[-16:],
            "title": e["title"]["$t"].strip(),
            "link": to_blog_domain(link),
            "published": e["published"]["$t"],
            "content": content,
            "labels": [c["term"] for c in e.get("category", [])],
        })
    return out


def build_feed(items):
    rss = ET.Element("rss", version="2.0")
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = SITE_NAME
    ET.SubElement(ch, "link").text = BLOG_URL
    ET.SubElement(ch, "description").text = f"Latest posts from {SITE_NAME}"
    ET.SubElement(ch, "lastBuildDate").text = format_datetime(datetime.now(timezone.utc))
    for it in items:
        e = ET.SubElement(ch, "item")
        ET.SubElement(e, "title").text = it["title"][:100]
        ET.SubElement(e, "link").text = it["link"]
        ET.SubElement(e, "description").text = it["desc"]
        ET.SubElement(e, "guid", isPermaLink="false").text = it["id"]
        ET.SubElement(e, "pubDate").text = format_datetime(datetime.fromisoformat(it["published"]))
        ET.SubElement(e, "enclosure", url=it["image"], type="image/jpeg", length=str(it["bytes"]))
    ET.indent(rss)
    ET.ElementTree(rss).write(FEED_FILE, encoding="utf-8", xml_declaration=True)


def main():
    os.makedirs(PINS_DIR, exist_ok=True)
    state = load_state()
    known = {i["id"] for i in state["items"]}
    cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)

    posts = fetch_posts()
    print(f"blog returned {len(posts)} published posts; {len(known)} already have Pins")
    made = 0
    for p in sorted(posts, key=lambda x: x["published"]):               # oldest first
        if p["id"] in known or made >= MAX_NEW_PER_RUN:
            continue
        if datetime.fromisoformat(p["published"]) < cutoff:
            continue
        print("new post:", p["title"])
        url = first_image(p["content"])
        photo = download_image(url) if url else None
        if photo is None and not TEXT_ONLY_PINS:
            print("  no usable image, skipped")
            continue
        pin = make_pin(p["title"], photo)
        path = os.path.join(PINS_DIR, f"{p['id']}.jpg")
        pin.save(path, "JPEG", quality=86, optimize=True)
        tags = " ".join("#" + re.sub(r"\W+", "", l) for l in p["labels"] if l.lower() not in ("news", "featured"))
        body = text_of(p["content"])
        body = re.sub(r"(?i)header image: ai-generated illustration\.?", "", body).strip()
        desc = (body[:300].rsplit(" ", 1)[0] + "...") if len(body) > 300 else body
        desc = f"{desc} {tags} #gaming #gamingnews".strip()[:495]
        state["items"].insert(0, {
            "id": p["id"], "title": p["title"], "link": p["link"], "published": p["published"],
            "desc": desc, "image": f"{PAGES_BASE}/pins/{p['id']}.jpg", "bytes": os.path.getsize(path)})
        made += 1
        print("  Pin image saved", "(with photo)" if photo else "(title card)")

    state["items"].sort(key=lambda i: i["published"], reverse=True)
    save_state(state)
    build_feed(state["items"])
    print(f"done: {made} new Pin(s); feed has {len(state['items'])} item(s) -> {PAGES_BASE}/rss.xml")


if __name__ == "__main__":
    main()
