"""Jinja environment: sandbox, StrictUndefined, shell quoting, includes."""

from __future__ import annotations

import pytest

from hive_cli.work import templates


def render(text, ctx=None, *, shell=False, search=()):
    return templates.render(text, ctx or {}, shell=shell, search=list(search))


class TestShellQuoting:
    def test_outputs_are_quoted(self):
        out = render("echo {{ t }}", {"t": "a b; rm -rf ~"}, shell=True)
        assert out == "echo 'a b; rm -rf ~'"

    def test_unquoted_opts_out(self):
        assert render("{{ t | unquoted }}", {"t": "a b"}, shell=True) == "a b"

    def test_literal_text_is_untouched(self):
        assert render("make test && echo ok", shell=True) == "make test && echo ok"

    def test_non_shell_fields_are_not_quoted(self):
        assert render("{{ t }}", {"t": "a b"}) == "a b"

    def test_unquoted_filter_exists_outside_shell_too(self):
        assert render("{{ t | unquoted }}", {"t": "a b"}) == "a b"


def test_strict_undefined():
    with pytest.raises(templates.RenderError, match="nope"):
        render("{{ ticket.nope }}", {"ticket": {"id": 1}})


def test_sandbox_blocks_dunder_access():
    with pytest.raises(templates.RenderError):
        render("{{ ticket.__class__.__mro__ }}", {"ticket": {}})


def test_include_searches_workflow_folder_then_global_partials(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    shared = templates.global_partials_dir()
    shared.mkdir(parents=True)
    (shared / "rules.md").write_text("global rules")
    folder = tmp_path / "wf"
    folder.mkdir()
    search = templates.search_paths(folder)
    assert render('{% include "rules.md" %}', search=search) == "global rules"
    (folder / "rules.md").write_text("local rules")
    assert render('{% include "rules.md" %}', search=search) == "local rules"


class TestCheck:
    def test_clean_template(self):
        assert templates.check("{{ ticket.title }}", shell=False, search=[]) == []

    def test_jinja_loop_attributes_are_not_ours(self):
        text = "{% for f in findings %}{{ loop.index }}{% endfor %}{{ loop.round }}"
        assert templates.check(text, shell=False, search=[]) == []

    def test_dynamic_variables_take_any_attribute(self):
        text = "{{ artifacts.plan.body }} {{ feedback[0].step }}"
        assert templates.check(text, shell=False, search=[]) == []

    def test_unknown_variable_with_hint(self):
        (problem,) = templates.check("{{ tickt.id }}", shell=False, search=[])
        assert problem.hint == 'did you mean "ticket"?'
