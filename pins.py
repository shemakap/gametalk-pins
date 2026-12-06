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


def find_font(size, italic=False, weight=800):
    """Montserrat ExtraBold (variable font next to this script); falls back to a system bold font."""
    p = os.path.join(HERE, "Montserrat-Italic-VF.ttf" if italic else "Montserrat-VF.ttf")
    if os.path.exists(p):
        try:
            f = ImageFont.truetype(p, size)
            try:
                f.set_variation_by_axes([weight])
            except Exception:
                pass
            return f
        except Exception:
            pass
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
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


GRAD = [(0.0, (85, 107, 226)), (0.5, (142, 106, 222)), (1.0, (232, 103, 203))]   # blue -> purple -> pink


def grad_color(t):
    t = max(0.0, min(1.0, t))
    for (a, ca), (b, cb) in zip(GRAD, GRAD[1:]):
        if a <= t <= b:
            u = (t - a) / (b - a)
            return tuple(int(ca[k] + (cb[k] - ca[k]) * u) for k in range(3))
    return GRAD[-1][1]


def is_split_screen(photo):
    """True for two-panel 'side by side' images (a wide picture with a clear vertical seam near the middle).
    Those are shown whole on a blurred backdrop; every other photo is cropped to fill the card."""
    try:
        import numpy as np
        g = np.asarray(photo.convert("L").resize((400, max(1, int(400 * photo.height / photo.width)))), dtype=np.float32)
        if g.shape[1] / g.shape[0] < 1.45:
            return False
        d = np.abs(np.diff(g, axis=1))
        col = d.mean(0)
        lo, hi = int(0.42 * len(col)), int(0.58 * len(col))
        band = col[lo:hi]
        rest = np.concatenate([col[:lo], col[hi:]])
        c = lo + int(band.argmax())
        rows = (d[:, max(0, c - 1):c + 2].max(1) > 40).mean()          # seam runs the full height
        return bool(band.max() / (np.median(rest) + 1e-3) > 8 and band.max() > 60 and rows > 0.8)
    except Exception:
        return False


def make_pin(title, photo):
    """1000x1500 Pin: photo fills the top ~75% (light fade at its bottom edge), then a black strip with the
    gradient NEWS pill, the big white title and the site address. Round "G" badge top right."""
    PH = 1130
    if photo is not None and is_split_screen(photo):               # side-by-side image: whole image on a blurred backdrop
        sc = max(W / photo.width, PH / photo.height)
        bgi = photo.resize((int(photo.width * sc) + 1, int(photo.height * sc) + 1), Image.LANCZOS)
        l, t = (bgi.width - W) // 2, (bgi.height - PH) // 2
        bgi = bgi.crop((l, t, l + W, t + PH)).filter(ImageFilter.GaussianBlur(30))
        top_img = Image.blend(bgi.convert("RGB"), Image.new("RGB", (W, PH), (0, 0, 0)), 0.55)
        fh = int(photo.height * W / photo.width)
        top_img.paste(photo.resize((W, fh), Image.LANCZOS).convert("RGB"), (0, (PH - fh) // 2 - 30))
    elif photo is not None:
        sc = max(W / photo.width, PH / photo.height)
        img = photo.resize((int(photo.width * sc) + 1, int(photo.height * sc) + 1), Image.LANCZOS)
        l, t = (img.width - W) // 2, int((img.height - PH) * 0.30)
        top_img = img.crop((l, t, l + W, t + PH)).convert("RGB")
    else:                                                          # text-only pin: dark gradient instead of a photo
        top_img = Image.new("RGB", (W, PH))
        td = ImageDraw.Draw(top_img)
        for y in range(PH):
            c = grad_color(y / PH)
            k = 0.22 + 0.10 * (y / PH)
            td.line([(0, y), (W, y)], fill=tuple(int(10 + (v - 10) * k) for v in c))
    canvas = Image.new("RGB", (W, H), BLACK)
    canvas.paste(top_img, (0, 0))
    fade = Image.new("L", (1, H), 0)
    for y in range(H):
        t = (y - (PH - 210)) / 210
        fade.putpixel((0, y), int(max(0.0, min(1.0, t)) ** 1.3 * 255))
    canvas = Image.composite(Image.new("RGB", (W, H), BLACK), canvas, fade.resize((W, H)))
    d = ImageDraw.Draw(canvas)

    area_w = W - 100
    for max_lines in (3, 4):
        for size in range(108, 52, -2):
            f = find_font(size)
            lines = wrap(d, title.upper(), f, area_w)
            lh = int(size * 1.0)
            if len(lines) <= max_lines and max(d.textlength(x, font=f) for x in lines) <= area_w:
                break
        else:
            continue
        break
    credit_y = H - 84
    top_text = credit_y - 44 - lh * len(lines)
    for i, line in enumerate(lines):
        d.text(((W - d.textlength(line, font=f)) / 2, top_text + i * lh), line, font=f, fill=WHITE)

    pw, ph = 214, 64
    py, px0 = top_text - 46 - ph, (W - pw) // 2
    g = Image.new("RGB", (pw, ph))
    gd = ImageDraw.Draw(g)
    for x in range(pw):
        gd.line([(x, 0), (x, ph)], fill=grad_color(x / (pw - 1)))
    m = Image.new("L", (pw, ph), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, pw - 1, ph - 1], radius=10, fill=255)
    canvas.paste(g, (px0, py), m)
    fn, gap = find_font(38, italic=True), 5
    tw = sum(d.textlength(c, font=fn) for c in "NEWS") + gap * 3
    x = px0 + (pw - tw) / 2
    for c in "NEWS":
        d.text((x, py + 8), c, font=fn, fill=WHITE)
        x += d.textlength(c, font=fn) + gap
    ly = py + ph // 2
    d.rectangle([78, ly - 2, px0 - 26, ly + 2], fill=WHITE)
    d.rectangle([px0 + pw + 26, ly - 2, W - 78, ly + 2], fill=WHITE)

    t2 = BLOG_URL.replace("https://", "").replace("http://", "").replace("www.", "").upper()
    fc, gap = find_font(28), 4
    tw = sum(d.textlength(c, font=fc) for c in t2) + gap * (len(t2) - 1)
    x = (W - tw) / 2
    for i, c in enumerate(t2):
        d.text((x, credit_y), c, font=fc, fill=grad_color(i / max(1, len(t2) - 1)))
        x += d.textlength(c, font=fc) + gap

    r, cx, cy = 44, W - 92, 92
    d.ellipse([cx - r - 5, cy - r - 5, cx + r + 5, cy + r + 5], fill=WHITE)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=BLACK)
    fb = find_font(62)
    d.text((cx - d.textlength("G", font=fb) / 2, cy - 39), "G", font=fb, fill=WHITE)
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
