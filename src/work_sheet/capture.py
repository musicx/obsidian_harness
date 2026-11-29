"""Deterministic capture of URLs and local files (including globs, directories, and Obsidian links) into raw/."""

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import yaml
from markitdown import MarkItDown

from work_sheet.vault import dump_frontmatter, now, parse_frontmatter

MIN_CONTENT = 200
MAX_EXPAND = 20
USER_AGENT = "Mozilla/5.0 (compatible; worksheet-capture)"
FETCH_FAILED = "抓取失败或内容为空，可能需要登录或页面依赖 JS 渲染；请下载后把文件拖进来"
PERMISSION_DENIED = "无权读取文件或目录（请检查系统目录权限，或把文件拖进笔记作为附件）"
MARKDOWN_LINK = re.compile(r"^!?\[[^\]]*\]\(\s*<?([^>\n]+?)>?\s*\)$")
BACKSLASH_ESCAPE = re.compile(r"\\([ _()\[\]])")


class CaptureError(Exception):
    pass


def normalize_item(item: str) -> str:
    """Strip Markdown/Obsidian wrappers around a URL or path (`code`, quotes, `![[link]]`, `[t](p)`, `file://`)."""
    s = item.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("`", '"', "'"):
        s = s[1:-1].strip()
    if s.startswith("![[") and s.endswith("]]"):
        s = s[3:-2].split("|", 1)[0].split("#", 1)[0].strip()
    elif s.startswith("[[") and s.endswith("]]"):
        s = s[2:-2].split("|", 1)[0].split("#", 1)[0].strip()
    elif m := MARKDOWN_LINK.match(s):
        s = unquote(m.group(1).strip())
    if s.startswith("file://"):
        s = unquote(urlsplit(s).path)
    return s


def is_external_local_path(item: str) -> bool:
    """True when `item` points to a host-local path outside the vault (`~/...` or `/...`)."""
    s = normalize_item(item)
    return not s.startswith(("http://", "https://")) and s.startswith(("~/", "/"))


def clean_url(url: str) -> str:
    parts = urlsplit(url)
    if (parts.hostname or "").removeprefix("www.") in {"x.com", "twitter.com"}:
        query = ""
    else:
        query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                           if not k.startswith("utm_")])
    return urlunsplit(parts._replace(query=query))


def download(url: str) -> tuple[str, bytes] | None:
    """GET the URL; returns (Content-Type, body), or None when the request fails."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.headers.get("Content-Type", ""), response.read()
    except OSError:
        return None


def fetch_url(url: str) -> dict:
    """Return defuddle's JSON (title, content, author, published, ...) for a web page."""
    try:
        proc = subprocess.run(["npx", "--yes", "defuddle", "parse", url, "--markdown", "--json"],
                              capture_output=True, text=True, timeout=120)
        if proc.returncode:
            raise CaptureError(FETCH_FAILED)
        return json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        raise CaptureError(FETCH_FAILED)


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9぀-ヿ㐀-鿿가-힯]+", "-", title.lower()).strip("-")
    return slug[:60].strip("-") or "untitled"


def find_duplicate(root: Path, sha: str) -> str | None:
    for source in sorted((root / "raw").glob("**/source.md")):
        try:
            meta, _ = parse_frontmatter(source.read_text())
        except (yaml.YAMLError, ValueError):
            continue
        if meta.get("sha256") == sha:
            return source.parent.relative_to(root).as_posix()
    return None


def write_entry(root: Path, title: str, markdown: str, meta: dict, sha: str,
                original: Path | None = None) -> str:
    if existing := find_duplicate(root, sha):
        return existing
    today = now()
    base = f"raw/{today:%Y/%m}/{today:%Y-%m-%d}-{slugify(title)}"
    entry, n = base, 1
    while (root / entry).exists():
        n += 1
        entry = f"{base}-{n}"
    (root / entry).mkdir(parents=True)
    fm = {"title": title, **meta, "captured": f"{today:%Y-%m-%dT%H:%M}", "sha256": sha}
    (root / entry / "source.md").write_text(dump_frontmatter(fm, markdown))
    if original:
        shutil.copyfile(original, root / entry / f"original{original.suffix.lower()}")
    return entry


def doc_title(markdown: str) -> str:
    """First Markdown heading, else first non-empty line, at most 100 characters."""
    lines = [line.strip() for line in markdown.splitlines() if line.strip()]
    heading = next((line.lstrip("#").strip() for line in lines if re.match(r"#{1,6}\s", line)), None)
    return (heading or lines[0])[:100]


def capture_file(root: Path, path: Path, source: str) -> str:
    try:
        data = path.read_bytes()
    except PermissionError:
        raise CaptureError(PERMISSION_DENIED)
    except OSError as e:
        raise CaptureError(f"无法读取文件：{e.strerror or e}")
    sha = hashlib.sha256(data).hexdigest()
    if path.suffix.lower() in {".md", ".txt"}:
        return write_entry(root, path.stem, data.decode("utf-8", errors="replace"), {"source": source}, sha)
    try:
        markdown = MarkItDown().convert(str(path)).text_content
    except Exception:
        raise CaptureError("不支持或无法转换的文件格式")
    if len(markdown.strip()) < MIN_CONTENT:
        raise CaptureError(FETCH_FAILED)
    return write_entry(root, doc_title(markdown), markdown, {"source": source}, sha, original=path)


def _expand_glob(pattern: str) -> list[Path]:
    try:
        hits = glob.glob(pattern, recursive="**" in pattern)
    except PermissionError:
        raise CaptureError(PERMISSION_DENIED)
    except OSError as e:
        raise CaptureError(f"无法读取目录：{e.strerror or e}")
    files = sorted(Path(p) for p in hits if Path(p).is_file() and not Path(p).name.startswith("."))
    if len(files) > MAX_EXPAND:
        raise CaptureError(f"匹配到 {len(files)} 个文件，超过上限 {MAX_EXPAND}，请缩小范围")
    return files


def _resolve_once(raw: str, root: Path) -> list[Path] | None:
    """Resolve one candidate path, glob, directory, or Obsidian attachment/note to non-hidden files."""
    if not raw:
        return None
    expanded = os.path.expanduser(raw)
    if glob.has_magic(expanded):
        if Path(expanded).is_absolute():
            return _expand_glob(expanded) or None
        for base in (root, root / "inbox" / "attachments"):
            if files := _expand_glob(str(base / expanded)):
                return files
        return None

    path = Path(expanded)
    candidates = [path] if path.is_absolute() else [
        root / path,
        *([root / f"{raw}.md"] if not path.suffix else []),
        root / "inbox" / "attachments" / path,
        *([root / "inbox" / "attachments" / f"{raw}.md"] if not path.suffix else []),
    ]
    for cand in candidates:
        try:
            if cand.is_file():
                return [cand]
            if cand.is_dir():
                files = sorted(p for p in cand.iterdir() if p.is_file() and not p.name.startswith("."))
                if not files:
                    raise CaptureError("目录里没有可采集的文件")
                if len(files) > MAX_EXPAND:
                    raise CaptureError(f"目录里有 {len(files)} 个文件，超过上限 {MAX_EXPAND}，请缩小范围")
                return files
        except PermissionError:
            raise CaptureError(PERMISSION_DENIED)

    # Prefix fallback: e.g. `~/Downloads/2026_11_29_` when the user gave a filename prefix without `*`.
    if not raw.endswith("/"):
        bases = [path] if path.is_absolute() else [root / path, root / "inbox" / "attachments" / path]
        for cand in bases:
            if not cand.suffix and cand.name.endswith(("_", "-")):
                try:
                    if cand.parent.is_dir():
                        if files := _expand_glob(str(cand.parent / (glob.escape(cand.name) + "*"))):
                            return files
                except PermissionError:
                    raise CaptureError(PERMISSION_DENIED)
    return None


def resolve_local(item: str, root: Path) -> list[Path]:
    """Resolve a local path, glob pattern, directory, prefix, or Obsidian link to concrete files."""
    raw = normalize_item(item)
    if files := _resolve_once(raw, root):
        return files
    unescaped = BACKSLASH_ESCAPE.sub(r"\1", raw)
    if unescaped != raw and (files := _resolve_once(unescaped, root)):
        return files
    if glob.has_magic(raw) or glob.has_magic(unescaped):
        raise CaptureError("找不到匹配的文件")
    raise CaptureError("找不到文件")


def _source_label(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _capture_url(url: str, root: Path) -> str:
    url = clean_url(url)
    # The response, not the URL suffix, decides: arXiv PDFs have no .pdf suffix and some .pdf links serve HTML.
    response = download(url)
    if response and (response[0].lower().startswith("application/pdf") or response[1].startswith(b"%PDF")):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "download.pdf"
            pdf.write_bytes(response[1])
            return capture_file(root, pdf, url)
    page = fetch_url(url)
    content = page.get("content") or ""
    if len(content) < MIN_CONTENT:
        raise CaptureError(FETCH_FAILED)
    title = page.get("title") or Path(urlsplit(url).path).stem or urlsplit(url).hostname
    meta = {"source": url}
    if page.get("author"):
        meta["author"] = page["author"]
    if page.get("published"):
        meta["doc_date"] = page["published"]
    return write_entry(root, title, content, meta, hashlib.sha256(content.encode()).hexdigest())


def capture_many(item: str, root: Path) -> list[str]:
    """Capture a URL, local file, directory, glob, or Obsidian link into raw/; return entry dirs."""
    normalized = normalize_item(item)
    if normalized.startswith(("http://", "https://")):
        return [_capture_url(normalized, root)]
    paths = resolve_local(item, root)
    entries = [capture_file(root, path, _source_label(path, root)) for path in paths]
    return list(dict.fromkeys(entries))


def capture_all(items: list[str], root: Path, mode: str = "all") -> tuple[list[str], list[str], str | None]:
    """Capture the items. Returns (entry dirs, failures as `` `<item>`：<reason> ``, block summary if the task
    must block). Mode `all` blocks on the first failure; `any` blocks only when every item fails."""
    context, failed = [], []

    def fail(label: str, error: CaptureError) -> tuple[list[str], list[str], str] | None:
        failed.append(f"`{label}`：{error}")
        return ([], failed, f"材料采集失败：{failed[0]}") if mode == "all" else None

    for item in items:
        normalized = normalize_item(item)
        if normalized.startswith(("http://", "https://")):
            try:
                entry = _capture_url(normalized, root)
                if entry not in context:
                    context.append(entry)
            except CaptureError as e:
                if blocked := fail(item, e):
                    return blocked
            continue
        try:
            paths = resolve_local(item, root)
        except CaptureError as e:
            if blocked := fail(item, e):
                return blocked
            continue
        for path in paths:
            label = item if len(paths) == 1 else _source_label(path, root)
            try:
                entry = capture_file(root, path, _source_label(path, root))
                if entry not in context:
                    context.append(entry)
            except CaptureError as e:
                if blocked := fail(label, e):
                    return blocked
    if failed and not context:
        return [], failed, "\n".join(f"材料采集失败：{f}" for f in failed)
    return context, failed, None


def capture(item: str, root: Path) -> str:
    """Capture a single URL or local path into raw/; return the entry dir relative to root."""
    entries = capture_many(item, root)
    if len(entries) > 1:
        raise CaptureError(f"匹配到 {len(entries)} 个文件，请改用 capture_many")
    return entries[0]
