"""Sphinx configuration for the geodetic-engine documentation."""

from __future__ import annotations

import os
import sys
from html import escape
from pathlib import Path
from urllib.parse import quote

import pyproj
from pyproj.database import get_database_metadata

DOCS = Path(__file__).resolve().parent
sys.path.insert(0, str(DOCS / "_ext"))
# ipykernel runs PYTHONSTARTUP at start (IPython's exec_PYTHONSTARTUP), so every
# kernel that executes a page runs this file; see it for what it sets up.
os.environ["PYTHONSTARTUP"] = str(DOCS / "_ext" / "kernel_startup.py")

import geodetic_engine  # noqa: E402

project = "geodetic-engine"
version = geodetic_engine.__version__
release = version

REPOSITORY = "https://github.com/equinor/geodetic-engine"
PAGES = "https://equinor.github.io/geodetic-engine"
# CI sets DOCS_BRANCH to the branch or release tag being built, and
# DOCS_REF_TYPE to 'tag' on tag runs; a local build reads as main.
BRANCH = os.environ.get("DOCS_BRANCH", "main")
RELEASED = os.environ.get("DOCS_REF_TYPE") == "tag" and f"v{version}" == BRANCH
HAS_STABLE = os.environ.get("DOCS_HAS_STABLE", "1") != "0"

extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.autosummary",
    "sphinx.ext.napoleon",
    "sphinx_autodoc_typehints",
    "sphinx.ext.intersphinx",
    "sphinx.ext.viewcode",
    "sphinx.ext.doctest",
    "myst_nb",
    "sphinx_copybutton",
    "sphinx_design",
    "sphinxcontrib.mermaid",
    "sphinxarg.ext",
    "geodetic_docs",
]

exclude_patterns = ["_build", "jupyter_execute", "**.ipynb_checkpoints"]
templates_path = ["_templates"]
html_static_path = ["_static"]
html_css_files = ["custom.css"]
html_js_files = [
    ("expand-nav.js", {"defer": "defer"}),
    ("clear-target.js", {"defer": "defer"}),
    ("theme-toggle.js", {"defer": "defer"}),
]

# -- Cross-references ---------------------------------------------------------

nitpicky = True
nitpick_ignore = [
    # httpx publishes its documentation with MkDocs, so has no Sphinx inventory.
    ("py:class", "httpx.Client"),
    ("py:class", "httpx.BaseTransport"),
    ("py:class", "httpx.Response"),
    # numpy files NDArray as data and float64/int64 as attributes, so the class
    # references NDArray[np.float64] / NDArray[np.int64] render as cannot resolve.
    ("py:class", "numpy._typing._array_like.NDArray"),
    ("py:class", "numpy.float64"),
    ("py:class", "numpy.int64"),
    # The class every Shapely geometry is, which Shapely documents as
    # shapely.Geometry without an inventory entry for this path.
    ("py:class", "shapely.lib.Geometry"),
]

intersphinx_mapping = {
    "python": ("https://docs.python.org/3", None),
    "pyproj": ("https://pyproj4.github.io/pyproj/stable", None),
    "numpy": ("https://numpy.org/doc/stable", None),
    "pandas": ("https://pandas.pydata.org/docs", None),
}

# -- API reference ------------------------------------------------------------

autosummary_generate = True
autosummary_ignore_module_all = False
autosummary_imported_members = True
autodoc_member_order = "bysource"
# StrEnum's __new__ would otherwise be listed among an enum's members.
autodoc_default_options = {"exclude-members": "__new__"}
autoclass_content = "both"
autodoc_class_signature = "separated"
autodoc_preserve_defaults = True

napoleon_google_docstring = True
napoleon_numpy_docstring = False
napoleon_use_rtype = False
napoleon_attr_annotations = True

typehints_use_signature = False
typehints_use_signature_return = False
always_use_bars_union = True
typehints_defaults = "comma"

# -- Executed examples --------------------------------------------------------

myst_enable_extensions = [
    "amsmath",
    "colon_fence",
    "deflist",
    "dollarmath",
    "fieldlist",
    "substitution",
]
myst_heading_anchors = 3
myst_fence_as_directive = ["mermaid"]
# The extension otherwise forces every diagram to 500px tall.
mermaid_height = "auto"
mermaid_light_theme = "neutral"
nb_execution_mode = "cache"
nb_execution_raise_on_error = True
nb_execution_timeout = 600
nb_execution_show_tb = True
nb_merge_streams = True

doctest_global_setup = "import numpy as np"

# -- HTML ---------------------------------------------------------------------

html_theme = "furo"
html_title = f"geodetic-engine {version}"
html_short_title = "geodetic-engine"
html_logo = "_static/logo.svg"
html_favicon = "_static/favicon.svg"
html_show_sourcelink = False
html_show_copyright = False
html_copy_source = False
html_theme_options = {
    "sidebar_hide_name": True,
    "navigation_with_keys": True,
    "top_of_page_buttons": ["view"],
    "source_repository": REPOSITORY,
    "source_branch": quote(BRANCH, safe="/"),
    "source_directory": "docs/",
    "announcement": (
        (
            f"Documentation of release {escape(version)}, built"
            if RELEASED
            else f"Development documentation, built from <code>{escape(BRANCH)}</code>"
        )
        + f" against PROJ {pyproj.proj_version_str}. Every example on this site "
        "was executed during the build."
        + (
            f' <a href="{PAGES}/dev/">Development documentation</a>'
            if RELEASED
            else f' <a href="{PAGES}/stable/">Latest release</a>'
            if HAS_STABLE
            else ""
        )
    ),
    "light_css_variables": {
        "color-brand-primary": "#0b6b86",
        "color-brand-content": "#0b6b86",
        "color-brand-visited": "#0b6b86",
        "color-announcement-background": "#0b6b86",
        "color-announcement-text": "#ffffff",
        "color-sidebar-background": "#f7f9fa",
        "color-highlight-on-target": "#0b6b8622",
        "color-admonition-title--note": "#0b6b86",
        "color-admonition-title-background--note": "#0b6b861a",
        "font-stack": (
            '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, '
            '"Helvetica Neue", Arial, sans-serif'
        ),
        "font-stack--monospace": (
            '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace'
        ),
        "font-stack--headings": (
            '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, '
            '"Helvetica Neue", Arial, sans-serif'
        ),
    },
    "dark_css_variables": {
        "color-brand-primary": "#5cc0dd",
        "color-brand-content": "#5cc0dd",
        "color-brand-visited": "#5cc0dd",
        "color-announcement-background": "#0b3d4c",
        "color-announcement-text": "#e6f4f8",
        "color-sidebar-background": "#161b1f",
        "color-highlight-on-target": "#a916bd25",
        "color-admonition-title--note": "#5cc0dd",
        "color-admonition-title-background--note": "#5cc0dd1a",
    },
    "footer_icons": [
        {
            "name": "GitHub",
            "url": REPOSITORY,
            "html": (
                '<svg stroke="currentColor" fill="currentColor" stroke-width="0" '
                'viewBox="0 0 16 16"><path fill-rule="evenodd" d="M8 0C3.58 0 0 '
                "3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01"
                "-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13"
                "-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 "
                "2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31"
                "-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 "
                "1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 "
                "1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 "
                "3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55"
                '.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8z"></path></svg>'
            ),
            "class": "",
        },
    ],
}

pygments_style = "friendly"
pygments_dark_style = "material"

# Pages write {{ proj_version }} etc.; values follow the PROJ the docs build against.
VERSIONS = {
    "proj_version": pyproj.proj_version_str,
    "pyproj_version": pyproj.__version__,
    "epsg_version": get_database_metadata("EPSG.VERSION"),
    "proj_data_version": get_database_metadata("PROJ_DATA.VERSION"),
}
rst_prolog = "".join(
    f".. |{name}| replace:: {value}\n" for name, value in VERSIONS.items()
)
myst_substitutions = VERSIONS

linkcheck_ignore = [
    # Placeholder hosts used in configuration examples.
    r"https://georepository\.example\.com.*",
    r"https://login\.example\.com.*",
]
