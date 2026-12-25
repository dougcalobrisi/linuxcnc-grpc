"""
Unit tests for scripts/check-docs-links.py, the docs build's check of internal links and anchors.
"""

import importlib.util
from pathlib import Path

import pytest

BASE_URL = "https://example.org/docs/site/"


@pytest.fixture
def link_checker():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "check-docs-links.py"
    script_spec = importlib.util.spec_from_file_location("check_docs_links_script", script_path)
    assert script_spec is not None and script_spec.loader is not None
    script_module = importlib.util.module_from_spec(script_spec)
    script_spec.loader.exec_module(script_module)
    return script_module


def _write_page(site_root, relative_path, body):
    page_path = site_root / relative_path
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text(f"<!doctype html><html><body>{body}</body></html>", encoding="utf-8")


@pytest.fixture
def built_site(tmp_path):
    _write_page(tmp_path, "index.html", '<a href="server/">Server</a><a href=guide/#step-one>Step</a>')
    _write_page(tmp_path, "server/index.html", '<h2 id="security-considerations">Security</h2>')
    _write_page(tmp_path, "guide/index.html", "<h2 id=step-one>One</h2><a name=legacy-anchor></a>")
    return tmp_path


class TestFindBrokenLinks:
    def test_links_to_existing_pages_and_anchors_pass(self, link_checker, built_site):
        assert link_checker.find_broken_links(built_site, BASE_URL) == []

    def test_a_missing_anchor_is_reported(self, link_checker, built_site):
        _write_page(built_site, "faq/index.html", '<a href="../server/#no-such-section">x</a>')
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("faq/index.html", "../server/#no-such-section", "no anchor #no-such-section")
        ]

    def test_a_missing_page_is_reported(self, link_checker, built_site):
        _write_page(built_site, "faq/index.html", '<a href="/docs/site/gone/">x</a>')
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("faq/index.html", "/docs/site/gone/", "no such page")
        ]

    def test_absolute_links_to_the_published_site_are_checked(self, link_checker, built_site):
        _write_page(built_site, "faq/index.html", f'<a href="{BASE_URL}server/#nope">x</a>')
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("faq/index.html", f"{BASE_URL}server/#nope", "no anchor #nope")
        ]

    def test_same_page_anchors_and_a_name_targets_are_checked(self, link_checker, built_site):
        _write_page(built_site, "faq/index.html", '<a name=top></a><a href="#top">ok</a><a href="#bottom">bad</a>')
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("faq/index.html", "#bottom", "no anchor #bottom")
        ]

    def test_external_links_and_paths_outside_the_site_are_ignored(self, link_checker, built_site):
        _write_page(
            built_site,
            "faq/index.html",
            '<a href="https://github.com/x#y">gh</a><a href="mailto:a@b">m</a><a href="/other/">o</a>',
        )
        assert link_checker.find_broken_links(built_site, BASE_URL) == []


    def test_link_resources_must_exist(self, link_checker, built_site):
        (built_site / "manifest.json").write_text("{}", encoding="utf-8")
        _write_page(
            built_site,
            "faq/index.html",
            '<link rel=manifest href=/docs/site/manifest.json><link rel=icon href=/docs/site/favicon.png>',
        )
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("faq/index.html", "/docs/site/favicon.png", "no such file")
        ]

    def test_svg_use_fragments_must_be_ids_of_the_svg_file(self, link_checker, built_site):
        (built_site / "icons.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"><symbol id="menu"/><symbol id="toc"/></svg>',
            encoding="utf-8",
        )
        _write_page(
            built_site,
            "faq/index.html",
            '<svg><use href="/docs/site/icons.svg#menu"/></svg>'
            '<svg><use xlink:href="/docs/site/icons.svg#gone"/></svg>'
            '<svg><use href="/docs/site/missing.svg#menu"/></svg>',
        )
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("faq/index.html", "/docs/site/icons.svg#gone", "no anchor #gone"),
            ("faq/index.html", "/docs/site/missing.svg#menu", "no such file"),
        ]

    def test_inline_use_references_must_match_an_id_of_the_page(self, link_checker, built_site):
        _write_page(
            built_site,
            "faq/index.html",
            '<svg><symbol id="arrow"/></svg><svg><use href="#arrow"/></svg><svg><use href="#missing"/></svg>',
        )
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("faq/index.html", "#missing", "no anchor #missing")
        ]

    def test_top_needs_no_id_on_a_page(self, link_checker, built_site):
        _write_page(built_site, "faq/index.html", '<a href="#top">up</a><a href="../server/#TOP">server top</a>')
        assert link_checker.find_broken_links(built_site, BASE_URL) == []

    def test_svg_use_of_top_needs_a_real_id(self, link_checker, built_site):
        _write_page(built_site, "faq/index.html", '<svg><use href="#top"/></svg>')
        assert link_checker.find_broken_links(built_site, BASE_URL) == [("faq/index.html", "#top", "no anchor #top")]

    def test_a_page_whose_name_ends_in_index_html_keeps_its_own_url(self, link_checker, built_site):
        _write_page(built_site, "searchindex.html", '<h2 id="intro">Intro</h2><a href="#intro">here</a>')
        _write_page(built_site, "faq/index.html", '<a href="../searchindex.html#intro">search</a>')
        assert link_checker.find_broken_links(built_site, BASE_URL) == []

    def test_an_alias_page_redirecting_to_a_missing_anchor_or_page_is_reported(self, link_checker, built_site):
        # Hugo's alias page: a canonical link and a meta refresh to the page's new address.
        alias_head = (
            '<!DOCTYPE html><html lang="en"><head><title>{0}</title><link rel="canonical" href="{0}">'
            '<meta charset="utf-8"><meta http-equiv="refresh" content="0; url={0}"></head></html>'
        )
        for alias_path, destination in (
            ("old-server/index.html", "/docs/site/server/#security-considerations"),
            ("old-guide/index.html", "/docs/site/guide/#renamed-step"),
            ("old-faq/index.html", "/docs/site/faq/"),
        ):
            (built_site / alias_path).parent.mkdir(parents=True)
            (built_site / alias_path).write_text(alias_head.format(destination), encoding="utf-8")
        # A refresh alone, without the canonical link, is checked too.
        (built_site / "older-guide").mkdir()
        (built_site / "older-guide/index.html").write_text(
            "<meta http-equiv=Refresh content='0;URL=/docs/site/guide/#gone-step'>", encoding="utf-8"
        )
        # Both the canonical link and the refresh of a broken alias are reported.
        assert link_checker.find_broken_links(built_site, BASE_URL) == [
            ("old-faq/index.html", "/docs/site/faq/", "no such page"),
            ("old-faq/index.html", "/docs/site/faq/", "no such page"),
            ("old-guide/index.html", "/docs/site/guide/#renamed-step", "no anchor #renamed-step"),
            ("old-guide/index.html", "/docs/site/guide/#renamed-step", "no anchor #renamed-step"),
            ("older-guide/index.html", "/docs/site/guide/#gone-step", "no anchor #gone-step"),
        ]

    def test_a_base_url_without_a_trailing_slash_resolves_like_one_with_it(self, link_checker, built_site):
        _write_page(built_site, "faq/index.html", '<a href="../server/#nope">x</a><a href="../guide/">ok</a>')
        expected_problems = [("faq/index.html", "../server/#nope", "no anchor #nope")]
        assert link_checker.find_broken_links(built_site, BASE_URL.rstrip("/")) == expected_problems
        assert link_checker.find_broken_links(built_site, BASE_URL) == expected_problems


class TestMain:
    def test_exit_status_is_one_for_a_broken_link(self, link_checker, built_site, capsys):
        _write_page(built_site, "faq/index.html", '<a href="../server/#nope">x</a>')
        assert link_checker.main([str(built_site), "--base-url", BASE_URL]) == 1
        assert "faq/index.html: ../server/#nope: no anchor #nope" in capsys.readouterr().out

    def test_exit_status_is_zero_when_every_link_resolves(self, link_checker, built_site):
        assert link_checker.main([str(built_site), "--base-url", BASE_URL]) == 0

    def test_a_site_that_was_not_built_is_an_error(self, link_checker, tmp_path):
        assert link_checker.main([str(tmp_path), "--base-url", BASE_URL]) == 1

    def test_a_base_url_is_required(self, link_checker, built_site):
        with pytest.raises(SystemExit):
            link_checker.main([str(built_site)])

    @pytest.mark.parametrize("configured_base_url", [BASE_URL, BASE_URL.rstrip("/")])
    def test_the_base_url_is_read_from_the_hugo_config(
        self, link_checker, built_site, tmp_path_factory, capsys, configured_base_url
    ):
        config_path = tmp_path_factory.mktemp("config") / "hugo.toml"
        config_path.write_text(f'baseURL = "{configured_base_url}"\ntitle = "Site"\n', encoding="utf-8")
        _write_page(built_site, "faq/index.html", f'<a href="{BASE_URL}server/#nope">x</a>')
        assert link_checker.main([str(built_site), "--hugo-config", str(config_path)]) == 1
        assert f"faq/index.html: {BASE_URL}server/#nope: no anchor #nope" in capsys.readouterr().out

    def test_a_hugo_config_without_a_base_url_is_an_error(
        self, link_checker, built_site, tmp_path_factory, capsys
    ):
        config_path = tmp_path_factory.mktemp("config") / "hugo.toml"
        config_path.write_text('title = "Site"\n', encoding="utf-8")
        assert link_checker.main([str(built_site), "--hugo-config", str(config_path)]) == 1
        assert "sets no baseURL" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "config_text",
        [
            'baseURL = "https://example.org/docs/site/"\ntitle = "Site"\n',
            "baseurl = 'https://example.org/docs/site/'  # comment\n",
            'title = "Site"\nbaseURL = "https://example.org/docs/site/"\n[params]\n  baseURL = "https://other/"\n',
        ],
    )
    def test_the_base_url_is_read_without_tomllib(self, link_checker, tmp_path, monkeypatch, config_text):
        # Python 3.10 has no tomllib: the checker falls back to reading the top-level line.
        monkeypatch.setitem(__import__("sys").modules, "tomllib", None)
        config_path = tmp_path / "hugo.toml"
        config_path.write_text(config_text, encoding="utf-8")
        assert link_checker.base_url_from_hugo_config(config_path) == BASE_URL

    def test_a_base_url_inside_a_table_does_not_count_without_tomllib(self, link_checker, tmp_path, monkeypatch):
        monkeypatch.setitem(__import__("sys").modules, "tomllib", None)
        config_path = tmp_path / "hugo.toml"
        config_path.write_text('[params]\n  baseURL = "https://other/"\n', encoding="utf-8")
        with pytest.raises(ValueError, match="sets no baseURL"):
            link_checker.base_url_from_hugo_config(config_path)


class TestPublishedUrls:
    @pytest.fixture
    def run_with_list(self, link_checker, built_site):
        def run(list_text):
            list_path = built_site.parent / "published-urls.txt"
            list_path.write_text(list_text, encoding="utf-8")
            return link_checker.main([str(built_site), "--base-url", BASE_URL, "--published-urls", str(list_path)])

        return run

    def test_a_complete_list_passes(self, run_with_list):
        assert run_with_list("# comment\n\n/\n/guide/\n/server/\n") == 0

    def test_a_removed_page_without_an_alias_fails(self, run_with_list, capsys):
        assert run_with_list("/\n/guide/\n/server/\n/old-page/\n") == 1
        assert "/old-page/: published before, now missing" in capsys.readouterr().out

    def test_an_alias_page_keeps_the_old_url(self, run_with_list, built_site):
        alias_path = built_site / "old-page" / "index.html"
        alias_path.parent.mkdir()
        alias_path.write_text(
            f'<html><head><meta http-equiv=refresh content="0; url={BASE_URL}guide/"></head></html>', encoding="utf-8"
        )
        assert run_with_list("/\n/guide/\n/server/\n/old-page/\n") == 0

    def test_a_new_page_must_be_listed(self, run_with_list, capsys):
        assert run_with_list("/\n/guide/\n") == 1
        assert "/server/: new page" in capsys.readouterr().out

    def test_a_url_without_both_slashes_is_an_error(self, run_with_list, capsys):
        assert run_with_list("/\n/guide\n/server/\n") == 1
        assert "must start and end with a slash" in capsys.readouterr().err

    def test_a_missing_list_is_an_error(self, link_checker, built_site):
        missing_list = str(built_site.parent / "no-such-list.txt")
        assert link_checker.main([str(built_site), "--base-url", BASE_URL, "--published-urls", missing_list]) == 1
