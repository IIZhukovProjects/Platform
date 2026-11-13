"""Bounded Markdown compilation; no repository extensions or executable templates."""

import hashlib
import json
import posixpath
import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

import bleach
import markdown
import yaml
from platform_backend.common.errors import DomainError

from .models import ASSET_TYPES, Page, relative_path

EXTENSIONS = [
    "extra",
    "toc",
    "admonition",
    "pymdownx.superfences",
    "pymdownx.highlight",
    "pymdownx.tasklist",
    "pymdownx.tilde",
    "pymdownx.magiclink",
    "pymdownx.details",
]
TAGS = {
    "p",
    "br",
    "hr",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "a",
    "img",
    "ul",
    "ol",
    "li",
    "blockquote",
    "pre",
    "code",
    "em",
    "strong",
    "del",
    "s",
    "table",
    "thead",
    "tbody",
    "tr",
    "td",
    "th",
    "dl",
    "dt",
    "dd",
    "sup",
    "sub",
    "abbr",
    "div",
    "span",
    "details",
    "summary",
    "input",
}


def bad(message):
    raise DomainError("invalid_input", message)


def asset_type(path):
    return ASSET_TYPES.get(posixpath.splitext(path)[1].lower())


class StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            bad("YAML aliases are not supported")
        self.depth = getattr(self, "depth", 0) + 1
        if self.depth > 25:
            bad("Documentation YAML is too deeply nested")
        try:
            return super().compose_node(parent, index)
        finally:
            self.depth -= 1

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(k, deep=deep) for k, _ in node.value]
        if len(set(keys)) != len(keys):
            bad("Duplicate documentation YAML keys")
        return super().construct_mapping(node, deep=deep)


class Links(HTMLParser):
    def __init__(self, current, pages, assets, source_id, build_id):
        super().__init__(convert_charrefs=False)
        self.current, self.pages, self.assets = current, pages, assets
        self.source, self.build = source_id, build_id
        self.output = []

    def url(self, value, image=False):
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc:
            if (
                image
                or parsed.scheme not in ("http", "https", "mailto")
                or not parsed.scheme
            ):
                return None
            return value
        if value.startswith("#") and not image:
            return value
        if parsed.query or "\\" in value or parsed.path.startswith("/"):
            return None
        target = posixpath.normpath(
            posixpath.join(posixpath.dirname(self.current), unquote(parsed.path))
        )
        if target.startswith("../") or target == "..":
            return None
        if image:
            if target not in self.assets:
                bad("Image is not included in the documentation: " + target)
            return (
                f"/api/v1/documentation/sources/{self.source}/builds/{self.build}/assets/"
                + self.assets[target]
            )
        if target in self.pages:
            return f"/documentation/{self.source}?page={self.pages[target]}" + (
                "#" + parsed.fragment if parsed.fragment else ""
            )
        return None

    def handle_starttag(self, tag, attrs):
        if tag == "input":
            self.output.append(
                '<input type="checkbox" disabled'
                + (" checked" if any(k == "checked" for k, v in attrs) else "")
                + ">"
            )
            return
        clean = []
        safe_classes = {
            "admonition",
            "note",
            "warning",
            "tip",
            "danger",
            "info",
            "important",
            "attention",
            "caution",
            "error",
            "example",
            "abstract",
            "success",
            "question",
            "quote",
            "bug",
            "details",
            "summary",
            "highlight",
            "codehilite",
            "toc",
            "toclink",
            "task-list",
            "task-list-item",
            "task-list-control",
            "task-list-indicator",
            "hll",
            "c",
            "c1",
            "cm",
            "cp",
            "cs",
            "k",
            "kc",
            "kd",
            "kn",
            "kp",
            "kr",
            "kt",
            "l",
            "ld",
            "m",
            "mb",
            "mf",
            "mh",
            "mi",
            "mo",
            "s",
            "sa",
            "sb",
            "sc",
            "dl",
            "sd",
            "s2",
            "se",
            "sh",
            "si",
            "sx",
            "sr",
            "s1",
            "ss",
            "na",
            "nb",
            "nc",
            "no",
            "nd",
            "ni",
            "ne",
            "nf",
            "fm",
            "nl",
            "nn",
            "nx",
            "py",
            "nt",
            "nv",
            "vc",
            "vg",
            "vi",
            "vm",
            "w",
            "o",
            "ow",
            "p",
        }
        for key, value in attrs:
            if key == "class":
                value = " ".join(c for c in (value or "").split() if c in safe_classes)
                if not value:
                    continue
            if key in ("href", "src"):
                value = self.url(value or "", image=key == "src")
                if value is None:
                    continue
            if value is not None:
                clean.append(f'{key}="{escape(value, quote=True)}"')
            else:
                clean.append(key)
        self.output.append("<" + tag + (" " + " ".join(clean) if clean else "") + ">")

    def handle_endtag(self, tag):
        self.output.append("</" + tag + ">")

    def handle_data(self, data):
        self.output.append(escape(data))

    def handle_entityref(self, name):
        self.output.append("&" + name + ";")

    def handle_charref(self, name):
        self.output.append("&#" + name + ";")


class DocumentationRenderer:
    def compile(self, source, build_id, files):
        if len(files) > 500 or sum(len(v) for v in files.values()) > 12 * 1024 * 1024:
            bad("Documentation exceeds 500 files or 12 MiB")
        for path, value in files.items():
            try:
                relative_path(path)
            except ValueError:
                bad("Invalid documentation file path")
            if len(value) > 2 * 1024 * 1024:
                bad("Documentation file exceeds 2 MiB")
        manifest = files.get(source.manifest)
        if not manifest or len(manifest) > 65536:
            bad("Documentation manifest missing or exceeds 64 KiB")
        try:
            config = yaml.load(manifest.decode("utf-8"), Loader=StrictLoader)
        except (ValueError, yaml.YAMLError, TypeError, RecursionError):
            bad("Invalid documentation YAML")
        if not isinstance(config, dict) or set(config) != {"docs"}:
            bad("Manifest must contain a docs mapping")
        paths, count = {}, 0

        def nodes(mapping, parent="", depth=0):
            nonlocal count
            if not isinstance(mapping, dict) or depth > 10:
                bad("Invalid documentation navigation")
            result = []
            for key, value in mapping.items():
                count += 1
                if (
                    count > 200
                    or not isinstance(key, str)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key)
                    or not isinstance(value, dict)
                    or set(value) - {"name", "path", "children"}
                ):
                    bad("Invalid documentation navigation entry")
                name, path = value.get("name"), value.get("path")
                if not isinstance(name, str) or not 1 <= len(name) <= 200:
                    bad("Documentation entry requires a name")
                identity = (parent + "." if parent else "") + key
                if path is not None:
                    if not isinstance(path, str):
                        bad("Page path must be a string")
                    try:
                        relative_path(path)
                    except ValueError:
                        bad("Unsafe Markdown path")
                    if (
                        not path.endswith((".md", ".markdown"))
                        or path not in files
                        or path in paths
                    ):
                        bad(
                            "Page must reference a unique existing Markdown file: "
                            + path
                        )
                    paths[path] = identity
                children = nodes(value.get("children", {}), identity, depth + 1)
                if path is None and not children:
                    bad("Navigation entry needs a page or children")
                result.append(
                    Page(id=identity, name=name, path=path, children=children)
                )
            return result

        navigation = nodes(config["docs"])
        if not paths:
            bad("Documentation must include at least one page")
        for path, content in files.items():
            media = asset_type(path)
            if media and not (
                media == "image/png"
                and content.startswith(b"\x89PNG\r\n\x1a\n")
                or media == "image/jpeg"
                and content.startswith(b"\xff\xd8\xff")
                or media == "image/gif"
                and content.startswith((b"GIF87a", b"GIF89a"))
                or media == "image/webp"
                and content.startswith(b"RIFF")
                and content[8:12] == b"WEBP"
            ):
                bad("Unsupported image content: " + path)
        assets = {
            path: hashlib.sha256(path.encode()).hexdigest()
            for path in files
            if asset_type(path)
        }
        objects = {
            assets[p]: (v, asset_type(p)) for p, v in files.items() if p in assets
        }
        for path, identity in paths.items():
            if len(files[path]) > 256 * 1024:
                bad("Markdown page exceeds 256 KiB")
            try:
                text = files[path].decode("utf-8")
            except UnicodeError:
                bad("Markdown must be UTF-8")
            html = markdown.markdown(
                text,
                extensions=EXTENSIONS,
                extension_configs={
                    "pymdownx.highlight": {"css_class": "highlight"},
                    "pymdownx.tasklist": {"custom_checkbox": False},
                },
            )
            html = bleach.clean(
                html,
                tags=TAGS,
                attributes={
                    "*": ["class", "id"],
                    "a": ["href", "title"],
                    "img": ["src", "alt", "title"],
                    "td": ["colspan", "rowspan", "align"],
                    "th": ["colspan", "rowspan", "align"],
                    "input": ["type", "checked", "disabled"],
                    "abbr": ["title"],
                },
                protocols={"http", "https", "mailto"},
                strip=True,
            )
            links = Links(path, paths, assets, source.id, build_id)
            links.feed(html)
            rendered = "".join(links.output).encode()
            if len(rendered) > 2 * 1024 * 1024:
                bad("Rendered Markdown page exceeds 2 MiB")
            objects["page-" + identity] = (
                rendered,
                "text/html; charset=utf-8",
            )
        digest = hashlib.sha256()
        digest.update(b"platform-docs-renderer-v1\0")
        for path, content in sorted(files.items()):
            digest.update(json.dumps([path, len(content)]).encode())
            digest.update(content)
        return navigation, objects, digest.hexdigest()
