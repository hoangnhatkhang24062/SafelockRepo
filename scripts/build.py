#!/usr/bin/env python3
"""
Build một APT repo cho Sileo / Zebra / Cydia / Installer từ thư mục debs/.

Đầu vào : debs/*.deb, meta/<package-id>.json (tuỳ chọn), repo.json, assets/, screenshots/
Đầu ra  : _site/  (Packages, Release, depictions, banner, trang web...) -> deploy lên GitHub Pages

Chạy thử trên máy:  python scripts/build.py   (cần: pip install pillow)
"""
import argparse
import bz2
import functools
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    sys.exit("Thiếu Pillow. Chạy: pip install pillow")

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_CFG = {
    "name": "My Repo",
    "description": "APT repository",
    "url": "",
    "fallbackUrl": "http://localhost:8000/",
    "accent": "#7c6cff",
    "iconGlyph": "lock",
    "maintainer": "",
    "suite": "stable",
    "codename": "ios",
    "version": "1.0",
    "links": [],
}

EXTRA_MANAGERS = []

DROP_FIELDS = {
    "filename", "size", "md5sum", "sha1", "sha256", "sha512",
    "depiction", "sileodepiction", "icon", "header",
}


# --------------------------------------------------------------------------- helpers
def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        sys.exit(f"Lỗi JSON trong {path}: {e}")


def base_url(cfg):
    u = (cfg.get("url") or "").strip()
    if not u:
        cname = ROOT / "CNAME"
        if cname.exists() and cname.read_text().strip():
            u = "https://" + cname.read_text().strip()
        elif os.environ.get("GITHUB_REPOSITORY"):
            owner, repo = os.environ["GITHUB_REPOSITORY"].split("/", 1)
            host = f"{owner.lower()}.github.io"
            u = f"https://{host}/" + ("" if repo.lower() == host else repo)
        else:
            u = cfg["fallbackUrl"]
    return u.rstrip("/") + "/"


def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def esc(s):
    return html.escape(str(s), quote=True)


# --------------------------------------------------------------------------- deb parsing
def control_from_ar(path):
    data = Path(path).read_bytes()
    if data[:8] != b"!<arch>\n":
        raise ValueError("không phải file ar/deb")
    pos = 8
    while pos + 60 <= len(data):
        hdr = data[pos:pos + 60]
        name = hdr[:16].decode("ascii", "replace").strip().rstrip("/")
        size = int(hdr[48:58].decode().strip())
        pos += 60
        body = data[pos:pos + size]
        pos += size + (size & 1)
        if name.startswith("control.tar"):
            ext = name[len("control.tar"):]
            if ext not in ("", ".gz", ".xz", ".bz2"):
                raise ValueError(f"định dạng nén chưa hỗ trợ: {name}")
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as tf:
                for m in tf.getmembers():
                    if m.name.lstrip("./") == "control":
                        return tf.extractfile(m).read().decode("utf-8", "replace")
            raise ValueError("không có file control")
    raise ValueError("không tìm thấy control.tar")


def read_control(path):
    try:
        return control_from_ar(path)
    except Exception:
        # ví dụ deb nén zstd -> nhờ dpkg-deb
        return subprocess.run(
            ["dpkg-deb", "-f", str(path)], capture_output=True, text=True, check=True
        ).stdout


def parse_control(text):
    fields = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0] in " \t" and fields:
            fields[-1][1] += "\n" + line
        else:
            k, _, v = line.partition(":")
            fields.append([k.strip(), v.strip()])
    return fields


def fget(fields, key, default=""):
    for k, v in fields:
        if k.lower() == key.lower():
            return v
    return default


def split_description(desc):
    lines = desc.split("\n")
    short = lines[0].strip()
    long_lines = []
    for ln in lines[1:]:
        ln = ln[1:] if ln.startswith(" ") else ln
        long_lines.append("" if ln.strip() == "." else ln)
    return short, "\n".join(long_lines).strip()


# --- so sánh version kiểu dpkg
def _order(c):
    if c == "~":
        return -1
    if c.isdigit():
        return 0
    if c.isalpha():
        return ord(c)
    return ord(c) + 256


def _verrevcmp(a, b):
    i = j = 0
    while i < len(a) or j < len(b):
        while (i < len(a) and not a[i].isdigit()) or (j < len(b) and not b[j].isdigit()):
            ac = _order(a[i]) if i < len(a) else 0
            bc = _order(b[j]) if j < len(b) else 0
            if ac != bc:
                return -1 if ac < bc else 1
            i += 1
            j += 1
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        first = 0
        while i < len(a) and a[i].isdigit() and j < len(b) and b[j].isdigit():
            if not first:
                first = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < len(a) and a[i].isdigit():
            return 1
        if j < len(b) and b[j].isdigit():
            return -1
        if first:
            return 1 if first > 0 else -1
    return 0


def _split_ver(v):
    epoch = 0
    if ":" in v:
        e, v = v.split(":", 1)
        epoch = int(e) if e.isdigit() else 0
    rev = "0"
    if "-" in v:
        v, rev = v.rsplit("-", 1)
    return epoch, v, rev


def vercmp(a, b):
    ea, ua, ra = _split_ver(a)
    eb, ub, rb = _split_ver(b)
    if ea != eb:
        return -1 if ea < eb else 1
    return _verrevcmp(ua, ub) or _verrevcmp(ra, rb)


def file_hashes(path):
    md5, sha1, sha256 = hashlib.md5(), hashlib.sha1(), hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            md5.update(chunk)
            sha1.update(chunk)
            sha256.update(chunk)
    return md5.hexdigest(), sha1.hexdigest(), sha256.hexdigest()


# --------------------------------------------------------------------------- images
FONT_BOLD = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "arialbd.ttf",
]
FONT_REG = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "arial.ttf",
]


def font(size, bold=True):
    for p in FONT_BOLD if bold else FONT_REG:
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def shade(rgb, f):
    return tuple(max(0, min(255, int(c * f))) for c in rgb)


def gradient(size, c1, c2):
    w, h = size
    mask = Image.linear_gradient("L").resize((w, h))
    return Image.composite(Image.new("RGB", size, c2), Image.new("RGB", size, c1), mask)


def draw_lock(d, S, fg, hole):
    bw, bh = S * 0.46, S * 0.36
    x0, y0 = (S - bw) / 2, S * 0.47
    d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=S * 0.06, fill=fg)
    r, cx, lw = bw * 0.31, S / 2, int(S * 0.07)
    top = y0 - r * 1.25
    d.arc([cx - r, top, cx + r, top + 2 * r], 180, 360, fill=fg, width=lw)
    d.rectangle([cx - r, top + r, cx - r + lw, y0 + S * 0.02], fill=fg)
    d.rectangle([cx + r - lw, top + r, cx + r, y0 + S * 0.02], fill=fg)
    kr = S * 0.04
    ky = y0 + bh * 0.42
    d.ellipse([cx - kr, ky - kr, cx + kr, ky + kr], fill=hole)
    d.rounded_rectangle([cx - kr * 0.45, ky, cx + kr * 0.45, ky + bh * 0.3], radius=kr * 0.3, fill=hole)


def make_icon(size, accent, glyph="lock", letter="?"):
    S = size * 4
    c1 = hex_rgb(accent)
    c2 = shade(c1, 0.5)
    img = gradient((S, S), shade(c1, 1.18), c2)
    d = ImageDraw.Draw(img)
    if glyph == "lock":
        draw_lock(d, S, (255, 255, 255), shade(c1, 0.7))
    else:
        f = font(int(S * 0.55))
        d.text((S / 2, S / 2), (letter or "?")[:1].upper(), font=f, fill=(255, 255, 255), anchor="mm")
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.2237), fill=255)
    out = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out.resize((size, size), Image.LANCZOS)


def fit_text(draw, text, max_w, start, bold=True, min_size=20):
    size = start
    while size > min_size:
        f = font(size, bold)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 4
    return font(min_size, bold)


def make_banner(accent, title, subtitle, icon, w=1280, h=720):
    c1 = hex_rgb(accent)
    img = gradient((w, h), shade(c1, 1.1), shade(c1, 0.38)).convert("RGBA")
    ov = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    od.ellipse([w * 0.55, -h * 0.45, w * 1.25, h * 0.7], fill=(255, 255, 255, 28))
    od.ellipse([w * 0.7, h * 0.35, w * 1.4, h * 1.25], fill=(255, 255, 255, 18))
    od.ellipse([-w * 0.2, h * 0.7, w * 0.3, h * 1.5], fill=(0, 0, 0, 40))
    img = Image.alpha_composite(img, ov)

    isz = int(h * 0.36)
    ic = icon.resize((isz, isz), Image.LANCZOS)
    pad = int(w * 0.07)
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        [pad, int(h * 0.2) + 14, pad + isz, int(h * 0.2) + isz + 14], radius=int(isz * 0.22), fill=(0, 0, 0, 90)
    )
    img = Image.alpha_composite(img, shadow)
    img.alpha_composite(ic, (pad, int(h * 0.2)))

    d = ImageDraw.Draw(img)
    tx = pad
    max_w = w - 2 * pad
    f1 = fit_text(d, title, max_w, int(h * 0.15))
    d.text((tx, int(h * 0.2) + isz + int(h * 0.07)), title, font=f1, fill=(255, 255, 255))
    if subtitle:
        f2 = fit_text(d, subtitle, max_w, int(h * 0.058), bold=False, min_size=16)
        d.text((tx, int(h * 0.2) + isz + int(h * 0.07) + f1.size + 14), subtitle, font=f2, fill=(255, 255, 255, 215))
    return img.convert("RGB")


# --------------------------------------------------------------------------- markdown (mini)
def md_inline(s):
    s = esc(s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', s)
    return s


def md_html(text):
    out, para, items = [], [], []

    def flush():
        nonlocal para, items
        if para:
            out.append("<p>" + "<br>".join(md_inline(x) for x in para) + "</p>")
            para = []
        if items:
            out.append("<ul>" + "".join(f"<li>{md_inline(x)}</li>" for x in items) + "</ul>")
            items = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush()
        elif re.match(r"#{1,3}\s", line):
            flush()
            level = min(len(line) - len(line.lstrip("#")) + 2, 5)
            out.append(f"<h{level}>{md_inline(line.lstrip('#').strip())}</h{level}>")
        elif line.startswith(("- ", "* ")):
            if para:
                flush()
            items.append(line[2:])
        else:
            if items:
                flush()
            para.append(line)
    flush()
    return "\n".join(out)


# --------------------------------------------------------------------------- html
def add_buttons(url):
    items = [
        ("Sileo", f"sileo://source/{url}"),
        ("Zebra", f"zbra://sources/add/{url}"),
        ("Installer", f"installer://add/repo={url}"),
        ("Cydia", f"cydia://url/https://cydia.saurik.com/api/share#?source={url}"),
    ]
    out = "".join(f'<a class="btn" href="{esc(h)}">{esc(n)}</a>' for n, h in items)
    for name, tpl in EXTRA_MANAGERS:
        if tpl:
            out += f'<a class="btn" href="{esc(tpl.replace("{url}", url))}">{esc(name)}</a>'
        else:
            out += f'<button class="btn copy" data-copy="{esc(url)}">Copy link cho {esc(name)}</button>'
    return out


def page(cfg, base, title, body, depth=0, desc="", image=None):
    pre = "../" * depth
    img = image or base + "CydiaIcon.png"
    return f"""<!doctype html>
<html lang="vi" style="--accent:{esc(cfg['accent'])}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(desc)}">
<meta property="og:image" content="{esc(img)}">
<meta name="theme-color" content="{esc(cfg['accent'])}">
<link rel="icon" href="{pre}CydiaIcon.png">
<link rel="apple-touch-icon" href="{pre}CydiaIcon.png">
<link rel="stylesheet" href="{pre}style.css">
</head>
<body>
{body}
<script src="{pre}app.js" defer></script>
</body>
</html>
"""


def topbar(cfg, depth):
    pre = "../" * depth
    return f"""<nav class="topbar"><a class="brand" href="{pre}index.html"><img src="{pre}CydiaIcon.png" alt="">
<span>{esc(cfg['name'])}</span></a></nav>"""


def footer(cfg):
    links = " · ".join(f'<a href="{esc(l["url"])}" target="_blank" rel="noopener">{esc(l["title"])}</a>' for l in cfg.get("links", []))
    return f'<footer>{links + " · " if links else ""}© {datetime.now().year} {esc(cfg.get("maintainer") or cfg["name"])}</footer>'


# --------------------------------------------------------------------------- main build
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "_site"))
    ap.add_argument("--debs", default=str(ROOT / "debs"))
    args = ap.parse_args()

    cfg = {**DEFAULT_CFG, **(load_json(ROOT / "repo.json", {}) or {})}
    EXTRA_MANAGERS[:] = [(m["name"], m.get("scheme", "")) for m in cfg.get("managers", [])]
    base = base_url(cfg)
    accent = cfg["accent"]
    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    (out / "debs").mkdir(parents=True)
    (out / "depictions").mkdir()
    (out / "assets" / "generated").mkdir(parents=True)
    print(f"Base URL: {base}")

    # ---- static: web/, assets/, screenshots/, CNAME
    for f in (ROOT / "web").glob("*"):
        if f.is_file():
            shutil.copy2(f, out / f.name)
    for d in ("assets", "screenshots"):
        src = ROOT / d
        if src.is_dir():
            shutil.copytree(src, out / d, dirs_exist_ok=True)
    if (ROOT / "CNAME").exists():
        shutil.copy2(ROOT / "CNAME", out / "CNAME")
    (out / ".nojekyll").write_text("")

    def asset_url(p):
        if not p:
            return ""
        if re.match(r"https?://", p):
            return p
        if not (ROOT / p).exists():
            print(f"  ! cảnh báo: không thấy file {p}")
        return base + p.lstrip("/")

    # ---- repo icon
    repo_icon_img = make_icon(120, accent, cfg["iconGlyph"], cfg["name"][:1])
    custom_icon = ROOT / "assets" / "CydiaIcon.png"
    if custom_icon.exists():
        shutil.copy2(custom_icon, out / "CydiaIcon.png")
    else:
        repo_icon_img.save(out / "CydiaIcon.png")
    make_icon(512, accent, cfg["iconGlyph"], cfg["name"][:1]).save(out / "assets" / "generated" / "repo-icon-512.png")

    # ---- đọc debs
    debs_dir = Path(args.debs)
    entries = []
    for deb in sorted(debs_dir.glob("*.deb")):
        try:
            fields = parse_control(read_control(deb))
        except Exception as e:
            print(f"  ! bỏ qua {deb.name}: {e}")
            continue
        pid, ver, arch = fget(fields, "Package"), fget(fields, "Version"), fget(fields, "Architecture")
        if not (pid and ver and arch):
            print(f"  ! bỏ qua {deb.name}: thiếu Package/Version/Architecture")
            continue
        if " " in deb.name:
            print(f"  ! cảnh báo: tên file có khoảng trắng ({deb.name}), nên đổi tên")
        md5, sha1, sha256 = file_hashes(deb)
        shutil.copy2(deb, out / "debs" / deb.name)
        entries.append({
            "id": pid, "version": ver, "arch": arch, "fields": fields,
            "file": deb.name, "size": deb.stat().st_size,
            "md5": md5, "sha1": sha1, "sha256": sha256,
        })
    print(f"Tìm thấy {len(entries)} file deb")

    # ---- gom theo package, lấy bản mới nhất
    by_id = {}
    for e in entries:
        by_id.setdefault(e["id"], []).append(e)
    packages = {}
    for pid, lst in by_id.items():
        lst.sort(key=functools.cmp_to_key(lambda a, b: vercmp(a["version"], b["version"])))
        latest = lst[-1]
        meta = load_json(ROOT / "meta" / f"{pid}.json", {}) or {}
        fields = latest["fields"]
        short, long_ = split_description(fget(fields, "Description"))
        name = meta.get("name") or fget(fields, "Name") or pid
        tagline = meta.get("tagline") or short
        desc = meta.get("description", long_ or short)
        if isinstance(desc, list):
            desc = "\n".join(desc)
        tint = meta.get("tint", accent)
        glyph = meta.get("glyph", "letter")

        # icon
        if meta.get("icon"):
            icon_url = asset_url(meta["icon"])
            icon_img = None
        else:
            icon_img = make_icon(512, tint, glyph, name[:1])
            icon_img.resize((180, 180), Image.LANCZOS).save(out / "assets" / "generated" / f"{pid}-icon.png")
            icon_url = base + f"assets/generated/{pid}-icon.png"
        # banner
        if meta.get("banner"):
            banner_url = asset_url(meta["banner"])
        else:
            src_icon = icon_img or make_icon(512, tint, glyph, name[:1])
            make_banner(tint, name, tagline, src_icon).save(out / "assets" / "generated" / f"{pid}-banner.jpg", quality=90)
            banner_url = base + f"assets/generated/{pid}-banner.jpg"

        shots = []
        for s in meta.get("screenshots", []):
            shots.append(asset_url(s if isinstance(s, str) else s.get("url", "")))

        packages[pid] = {
            "id": pid, "name": name, "tagline": tagline, "desc": desc, "tint": tint,
            "latest": latest, "versions": lst, "meta": meta,
            "icon": icon_url, "banner": banner_url, "shots": shots,
            "author": meta.get("author") or fget(fields, "Author") or fget(fields, "Maintainer") or cfg["maintainer"],
            "section": fget(fields, "Section", "Tweaks"),
            "requires": meta.get("requires", ""),
            "depends": fget(fields, "Depends"),
            "changelog": meta.get("changelog", []),
            "links": meta.get("links", []),
            "featured": meta.get("featured", True),
            "depiction_json": base + f"depictions/{pid}.json",
            "depiction_web": base + f"depictions/{pid}.html",
        }

    # ---- Packages
    chunks = []
    ordered = []
    for pid in sorted(by_id, key=str.lower):
        ordered.extend(by_id[pid])
    for e in ordered:
        p = packages[e["id"]]
        fields = [[k, v] for k, v in e["fields"] if k.lower() not in DROP_FIELDS and v != ""]
        if not any(k.lower() == "name" for k, _ in fields):
            idx = next((i for i, (k, _) in enumerate(fields) if k.lower() == "package"), -1)
            fields.insert(idx + 1, ["Name", p["name"]])
        if p["meta"].get("name"):
            for f in fields:
                if f[0].lower() == "name":
                    f[1] = p["meta"]["name"]
        if p["meta"].get("author"):
            fields = [f for f in fields if f[0].lower() != "author"] + [["Author", p["meta"]["author"]]]
        if not any(k.lower() == "maintainer" for k, _ in fields) and p["author"]:
            fields.append(["Maintainer", p["author"]])
        if not any(k.lower() == "section" for k, _ in fields):
            fields.append(["Section", p["section"]])
        if not any(k.lower() == "description" for k, _ in fields):
            fields.append(["Description", p["tagline"] or p["name"]])
        fields += [
            ["Filename", f"debs/{e['file']}"],
            ["Size", str(e["size"])],
            ["MD5sum", e["md5"]],
            ["SHA1", e["sha1"]],
            ["SHA256", e["sha256"]],
            ["Icon", p["icon"]],
            ["Header", p["banner"]],
            ["Depiction", p["depiction_web"]],
            ["SileoDepiction", p["depiction_json"]],
        ]
        chunks.append("".join(f"{k}: {v}\n" for k, v in fields) + "\n")
    packages_txt = "".join(chunks).encode("utf-8")

    release_files = {}

    def emit(name, data):
        (out / name).write_bytes(data)
        release_files[name] = data

    emit("Packages", packages_txt)
    emit("Packages.gz", gzip.compress(packages_txt, 9, mtime=0))
    emit("Packages.bz2", bz2.compress(packages_txt, 9))
    emit("Packages.xz", lzma.compress(packages_txt, preset=6))

    # ---- Release
    archs = sorted({e["arch"] for e in entries}) or ["iphoneos-arm"]
    rel = [
        f"Origin: {cfg['name']}",
        f"Label: {cfg['name']}",
        f"Suite: {cfg['suite']}",
        f"Version: {cfg['version']}",
        f"Codename: {cfg['codename']}",
        f"Architectures: {' '.join(archs)}",
        "Components: main",
        f"Description: {cfg['description']}",
        f"Date: {format_datetime(datetime.now(timezone.utc), usegmt=True)}",
    ]
    for label, algo in (("MD5Sum", hashlib.md5), ("SHA1", hashlib.sha1), ("SHA256", hashlib.sha256)):
        rel.append(f"{label}:")
        for fname, data in release_files.items():
            rel.append(f" {algo(data).hexdigest()} {len(data):>10} {fname}")
    (out / "Release").write_text("\n".join(rel) + "\n", encoding="utf-8")

    # ---- Sileo native depictions + web depictions
    for p in packages.values():
        l = p["latest"]
        info = [("Version", l["version"]), ("Developer", p["author"])]
        if p["requires"]:
            info.append(("Compatibility", p["requires"]))
        info += [("Size", human_size(l["size"])), ("Section", p["section"]), ("Architecture", l["arch"]), ("Package ID", p["id"])]
        info = [(k, v) for k, v in info if v]

        details = []
        if p["tagline"]:
            details.append({"class": "DepictionSubheaderView", "title": p["tagline"], "useBoldText": True, "useBottomMargin": False})
        details.append({"class": "DepictionMarkdownView", "markdown": p["desc"] or p["tagline"] or p["name"], "useSpacing": True})
        if p["shots"]:
            details.append({"class": "DepictionSeparatorView"})
            details.append({"class": "DepictionHeaderView", "title": "Screenshots"})
            details.append({
                "class": "DepictionScreenshotsView", "itemCornerRadius": 8, "itemSize": "{160, 346}",
                "screenshots": [{"accessibilityText": f"Screenshot {i + 1}", "url": u, "fullSizeURL": u} for i, u in enumerate(p["shots"])],
            })
        details.append({"class": "DepictionSeparatorView"})
        details.append({"class": "DepictionHeaderView", "title": "Information"})
        for k, v in info:
            details.append({"class": "DepictionTableTextView", "title": k, "text": v})
        links = p["links"]
        if links:
            details.append({"class": "DepictionSeparatorView"})
            for lk in links:
                details.append({"class": "DepictionTableButtonView", "title": lk["title"], "action": lk["url"], "openExternal": True})
        details.append({"class": "DepictionSpacerView", "spacer": 20})

        tabs = [{"tabname": "Details", "class": "DepictionStackView", "views": details}]
        if p["changelog"]:
            cl = []
            for ch in p["changelog"]:
                title = f"Version {ch['version']}" + (f"  ·  {ch['date']}" if ch.get("date") else "")
                cl.append({"class": "DepictionHeaderView", "title": title})
                notes = ch.get("notes", "")
                cl.append({"class": "DepictionMarkdownView", "markdown": "\n".join(notes) if isinstance(notes, list) else notes, "useSpacing": True})
            cl.append({"class": "DepictionSpacerView", "spacer": 20})
            tabs.append({"tabname": "Changelog", "class": "DepictionStackView", "views": cl})

        (out / "depictions" / f"{p['id']}.json").write_text(json.dumps({
            "minVersion": "0.1", "class": "DepictionTabView", "tintColor": p["tint"],
            "headerImage": p["banner"], "tabs": tabs,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        # web depiction (Zebra / Cydia / trình duyệt)
        rows = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in info)
        if p["depends"]:
            rows += f"<tr><th>Depends</th><td>{esc(p['depends'])}</td></tr>"
        shots = ""
        if p["shots"]:
            shots = '<section class="card-block"><h2>Screenshots</h2><div class="shots">' + "".join(
                f'<img src="{esc(u)}" alt="" loading="lazy">' for u in p["shots"]) + "</div></section>"
        chlog = ""
        if p["changelog"]:
            chlog = '<section class="card-block"><h2>Changelog</h2>' + "".join(
                f'<div class="cl"><h3>{esc(c["version"])}{(" · " + esc(c["date"])) if c.get("date") else ""}</h3>'
                f'{md_html(chr(10).join(c["notes"]) if isinstance(c.get("notes"), list) else c.get("notes", ""))}</div>'
                for c in p["changelog"]) + "</section>"
        linkhtml = ""
        if links:
            linkhtml = '<section class="card-block"><h2>Links</h2><div class="btns">' + "".join(
                f'<a class="btn ghost" href="{esc(x["url"])}" target="_blank" rel="noopener">{esc(x["title"])}</a>' for x in links) + "</div></section>"
        older = ""
        if len(p["versions"]) > 1:
            older = '<section class="card-block"><h2>Các phiên bản</h2><ul class="vers">' + "".join(
                f'<li><span>{esc(v["version"])}</span><span class="muted">{esc(v["arch"])} · {human_size(v["size"])}</span>'
                f'<a href="../debs/{esc(v["file"])}">.deb</a></li>' for v in reversed(p["versions"])) + "</ul></section>"

        body = f"""{topbar(cfg, 1)}
<main class="wrap narrow">
<a class="back" href="../index.html">← Tất cả package</a>
<header class="pkg-hero" style="--accent:{esc(p['tint'])}">
  <img class="banner" src="{esc(p['banner'])}" alt="">
  <div class="pkg-head">
    <img class="icon" src="{esc(p['icon'])}" alt="">
    <div><h1>{esc(p['name'])}</h1><p class="muted">{esc(p['tagline'])}</p>
    <p class="chips"><span>v{esc(l['version'])}</span><span>{esc(p['section'])}</span><span>{esc(l['arch'])}</span></p></div>
  </div>
</header>
<section class="card-block"><h2>Mô tả</h2><div class="prose">{md_html(p['desc'] or p['tagline'])}</div></section>
{shots}
<section class="card-block"><h2>Thông tin</h2><table class="info">{rows}</table></section>
{chlog}
{older}
{linkhtml}
<section class="card-block"><h2>Cài đặt</h2>
  <p class="muted">Thêm repo vào trình quản lý gói rồi tìm “{esc(p['name'])}”.</p>
  <div class="btns">{add_buttons(base)}</div>
  <p class="repo-url"><code>{esc(base)}</code><button class="copy" data-copy="{esc(base)}">Copy</button></p>
  <p><a class="btn ghost" href="../debs/{esc(l['file'])}">Tải trực tiếp .deb</a></p>
</section>
</main>
{footer(cfg)}"""
        (out / "depictions" / f"{p['id']}.html").write_text(
            page(cfg, base, f"{p['name']} · {cfg['name']}", body, depth=1, desc=p["tagline"], image=p["banner"]), encoding="utf-8")

    # ---- sileo-featured.json
    banners = [
        {"url": p["banner"], "title": p["name"], "package": p["id"], "repoName": cfg["name"], "hidden": False}
        for p in packages.values() if p["featured"]
    ]
    (out / "sileo-featured.json").write_text(json.dumps({
        "minVersion": "0.1", "class": "FeaturedBannersView",
        "itemSize": "{263, 148}", "itemCornerRadius": 10, "banners": banners,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- index.html
    feat = "".join(
        f'<a class="feat" href="depictions/{esc(p["id"])}.html"><img src="{esc(p["banner"])}" alt="{esc(p["name"])}" loading="lazy"></a>'
        for p in packages.values() if p["featured"])
    cards = ""
    for p in sorted(packages.values(), key=lambda x: x["name"].lower()):
        l = p["latest"]
        cards += f"""<a class="card pkg" href="depictions/{esc(p['id'])}.html" data-search="{esc((p['name'] + ' ' + p['tagline'] + ' ' + p['id']).lower())}">
  <img src="{esc(p['icon'])}" alt="" loading="lazy">
  <div class="pkg-info"><h3>{esc(p['name'])}</h3><p>{esc(p['tagline'])}</p>
  <span class="muted">v{esc(l['version'])} · {esc(p['section'])}</span></div><span class="get">GET</span></a>\n"""
    if not cards:
        cards = '<p class="empty">Chưa có package nào. Thêm file <code>.deb</code> vào thư mục <code>debs/</code> rồi push lên GitHub.</p>'

    body = f"""{topbar(cfg, 0)}
<header class="hero">
  <img class="hero-icon" src="CydiaIcon.png" alt="">
  <h1>{esc(cfg['name'])}</h1>
  <p class="lead">{esc(cfg['description'])}</p>
  <div class="repo-url"><code id="repourl">{esc(base)}</code><button class="copy" data-copy="{esc(base)}">Copy</button></div>
  <p class="muted small">Thêm repo vào trình quản lý gói của bạn:</p>
  <div class="btns">{add_buttons(base)}</div>
</header>
<main class="wrap">
  {('<h2 class="sec">Nổi bật</h2><div class="feats">' + feat + '</div>') if feat and len(packages) else ''}
  <div class="sec-row"><h2 class="sec">Packages <span class="muted" id="count">{len(packages)}</span></h2>
  <input id="q" type="search" placeholder="Tìm tweak…" autocomplete="off"></div>
  <div class="grid" id="list">{cards}</div>
  <p class="empty hidden" id="none">Không tìm thấy kết quả.</p>
</main>
{footer(cfg)}"""
    (out / "index.html").write_text(page(cfg, base, cfg["name"], body, desc=cfg["description"]), encoding="utf-8")

    print(f"Xong: {len(packages)} package, {len(entries)} file deb -> {out}")


if __name__ == "__main__":
    main()
