# Configuration file for the Sphinx documentation builder.
#
# This file only contains a selection of the most common options. For a full
# list see the documentation:
# https://www.sphinx-doc.org/en/master/usage/configuration.html

# -- Path setup --------------------------------------------------------------

# If extensions (or modules to document with autodoc) are in another directory,
# add these directories to sys.path here. If the directory is relative to the
# documentation root, use os.path.abspath to make it absolute, like shown here.
#
# # import sys
# sys.path.insert(0, os.path.abspath('.'))


from pathlib import Path

from sphinx.application import Sphinx
from sphinx.config import Config


# -- Project information -----------------------------------------------------

project = "annet"
copyright = "2024, annetutil"
author = "Tishka17"
master_doc = "index"

# -- General configuration ---------------------------------------------------

# Add any Sphinx extension module names here, as strings. They can be
# extensions coming with Sphinx (named 'sphinx.ext.*') or your custom
# ones.
extensions = [
    "sphinx.ext.autodoc",
    "sphinx_multiversion",
    "sphinx.ext.githubpages",
    "sphinx_llm.txt",
    "sphinx_reredirects",
    "sphinx_sitemap",
]
autodoc_type_aliases: dict[str, str] = {}
autodoc_typehints = "description"
smv_tag_whitelist = "$^"
smv_branch_whitelist = "main"

redirects = {
    "usage/tutorial": "https://annetutil.github.io/annet/lab/",
}
# Resolve against the shared configuration directory when building older tags.
redirect_html_template_file = str(Path(__file__).parent / "_templates" / "redirect.html")
llms_txt_exclude = list(redirects)

html_baseurl = "https://annetutil.github.io/annet/"
sitemap_url_scheme = "{link}"
sitemap_excludes = ["search.html", "genindex.html", "py-modindex.html", *[f"{page}.html" for page in redirects]]

# Add any paths that contain templates here, relative to this directory.
templates_path = ["_templates"]
html_sidebars = {
    "**": [
        "sidebar/scroll-start.html",
        "sidebar/brand.html",
        "sidebar/search.html",
        "sidebar/navigation.html",
        "sidebar/ethical-ads.html",
        "sidebar/scroll-end.html",
        "versioning.html",
    ],
}
# List of patterns, relative to source directory, that match files and
# directories to ignore when looking for source files.
# This pattern also affects html_static_path and html_extra_path.
exclude_patterns: list[str] = []


# -- Options for HTML output -------------------------------------------------

# The theme to use for HTML and HTML Help pages.  See the documentation for
# a list of builtin themes.
#
html_theme = "furo"
html_favicon = "_static/favicon.ico"

# Add any paths that contain custom static files (such as style sheets) here,
# relative to this directory. They are copied after the builtin static files,
# so a file named "default.css" will overwrite the builtin "default.css".
html_static_path: list[str] = []


def configure_baseurl(app: Sphinx, config: Config) -> None:
    config.html_baseurl = f"{config.html_baseurl}{config.smv_current_version or 'main'}/"


def setup(app: Sphinx) -> None:
    app.connect("config-inited", configure_baseurl)
