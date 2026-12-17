"""Combine the Playground and versioned documentation sitemaps."""

import argparse
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit


SITE_URL = "https://annetutil.github.io/annet/"
NAMESPACE = "http://www.sitemaps.org/schemas/sitemap/0.9"


def build_sitemap(site_dir: Path) -> None:
    sources = sorted(
        path
        for path in site_dir.glob("*/sitemap.xml")
        if path.parent.name == "main" or re.fullmatch(r"v\d+\.\d+\.\d+", path.parent.name)
    )
    if not sources:
        raise ValueError("No documentation sitemaps found")
    destination = site_dir / "sitemap.xml"
    if destination.exists():
        sources.append(destination)

    # Older Playground releases have no sitemap; the landing page still belongs in it.
    urls = {SITE_URL}
    for source in sources:
        root = ET.parse(source).getroot()
        if root.tag != f"{{{NAMESPACE}}}urlset":
            raise ValueError(f"Expected a sitemap urlset in {source}")
        for location in root.findall(f"{{{NAMESPACE}}}url/{{{NAMESPACE}}}loc"):
            url = (location.text or "").strip()
            parsed = urlsplit(url)
            if not url.startswith(SITE_URL) or parsed.fragment or parsed.query:
                raise ValueError(f"Invalid sitemap URL in {source}: {url}")
            urls.add(url)

    ET.register_namespace("", NAMESPACE)
    root = ET.Element(f"{{{NAMESPACE}}}urlset")
    for url in sorted(urls):
        entry = ET.SubElement(root, f"{{{NAMESPACE}}}url")
        ET.SubElement(entry, f"{{{NAMESPACE}}}loc").text = url
    ET.indent(root, space="  ")
    ET.ElementTree(root).write(destination, encoding="utf-8", xml_declaration=True)
    print(f"Wrote {len(urls)} URLs to {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site_dir", type=Path)
    build_sitemap(parser.parse_args().site_dir)
