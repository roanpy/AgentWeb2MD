import json
from pathlib import Path

from extract_generic import (
    _fetch_crawl,
    _fetch_sitemap,
    _inherit_run_state,
    _llm_complete,
    _llm_refine,
    _retry_get,
    _same_origin,
    _web_fetch_product_children,
    collect_all_items,
    convert_html_to_md,
    download_image,
    download_resource,
    detect_changes,
    load_config,
    load_baseline,
    refresh_baseline,
    save_baseline,
    sanitize,
    validate_config,
)
from agentweb2md_paths import validate_site_id
from config_schema import normalize_entity_types
from discovery_controls import apply_discovery_controls
from http_utils import ResponseTooLarge
from init_site import _infer_url_patterns
from library_docs import write_standard_docs
from quality_report import _local_destination, _markdown_links, build_report, empty_heading_issues


ROOT = Path(__file__).resolve().parents[1]


def test_public_configs_validate():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    errors, _warnings = validate_config(config)
    assert errors == []


def test_discovery_controls_apply_exclusions_before_limit():
    items = [("product", "https://example.com/keep", "Keep", "Pages"), ("product", "https://example.com/private", "Private", "Pages")]
    assert apply_discovery_controls(items, {"url_exclude_patterns": ["private"], "max_pages": 1}) == [items[0]]


def test_resource_sidecar_points_to_page_not_resource_directory(tmp_path, monkeypatch):
    class Response:
        content = b"x" * 2048
        headers = {"content-disposition": 'attachment; filename="guide.pdf"'}
        url = "https://example.com/guide.pdf"
        status_code = 200

    monkeypatch.setattr("extract_generic._retry_get", lambda *_args, **_kwargs: Response())
    page_dir = tmp_path / "pages" / "Demo"
    config = {
        "base_url": "https://example.com",
        "output_root": str(tmp_path),
        "output_structure": {"resource_subdir": "resources"},
        "filters": {},
        "__resource_records": [],
    }

    download_resource("https://example.com/guide.pdf", str(page_dir / "resources"), "Guide", config, "Demo")

    assert config["__resource_records"][0].rel_path == "pages/Demo"


def test_generic_conversion_removes_page_chrome():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    html = "<body><nav>Menu</nav><main><h1>Example</h1><p>Useful text.</p></main><footer>Legal</footer></body>"
    markdown = convert_html_to_md(html, config)
    assert "Example" in markdown
    assert "Useful text." in markdown
    assert "Menu" not in markdown
    assert "Legal" not in markdown


def test_url_list_keeps_explicit_root_url():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    items = collect_all_items(config)
    assert [(kind, url, name) for kind, url, name, _category, _item in items] == [
        ("product", "https://example.com", "Example Domain")
    ]


def test_standard_docs_create_empty_output_root(tmp_path):
    output_root = tmp_path / "new-output"
    paths = write_standard_docs(str(output_root), {"site_id": "generic", "site_name": "Generic"})
    assert all(Path(path).exists() for path in paths.values())
    assert "agentweb2md --site generic" in Path(paths["readme"]).read_text(encoding="utf-8")


def test_quality_report_scores_markdown(tmp_path):
    (tmp_path / "page.md").write_text("# Example\n\nUseful text.\n", encoding="utf-8")
    report = build_report(str(tmp_path), site="generic")
    assert report["files_scored"] == 1
    assert report["site_score"] > 0
    json.dumps(report)


def test_quality_report_checks_generic_local_links_and_ignores_remote(tmp_path):
    (tmp_path / "ok.txt").write_text("ok", encoding="utf-8")
    page = tmp_path / "page.md"
    page.write_text(
        "# Example\n\n" + "Useful text. " * 30
        + "\n\n[ok](ok.txt) [missing](missing.txt) [remote](https://example.com/x)\n"
        + "![remote](https://example.com/image.jpg) ![missing](missing.jpg)",
        encoding="utf-8",
    )

    report = build_report(str(tmp_path), site="generic")

    item = report["per_file"][0]
    assert "broken-resource x1" in item["issues"]
    assert "broken-image x1" in item["issues"]
    assert item["resource_count"] == 2
    assert item["image_count"] == 2


def test_same_level_heading_closes_empty_section():
    issues = empty_heading_issues(["# A", "", "## Empty", "", "## Filled", "", "body"])

    assert "empty-section:Empty" in issues
    assert "empty-section:Filled" not in issues


def test_quality_report_link_parser_handles_parentheses_and_angle_destinations():
    text = r'[a](assets/a(b).pdf) [b](<assets/a b.pdf>) ![c](assets/a\(c\).png)'

    assert _markdown_links(text) == ["assets/a(b).pdf", "assets/a b.pdf"]
    assert _markdown_links(text, image=True) == [r"assets/a\(c\).png"]


def test_quality_report_ignores_malformed_remote_uri_without_crashing():
    assert _local_destination("https://[bad/x.png") is None


def test_quality_verdict_rejects_empty_content_even_with_high_average(tmp_path):
    (tmp_path / "good.md").write_text("# Good\n\n" + "content " * 200, encoding="utf-8")
    (tmp_path / "empty.md").write_text("# Heading only\n", encoding="utf-8")
    (tmp_path / "raw.md").write_text("# Raw\n\n" + "content " * 200 + "\n<div>raw</div>", encoding="utf-8")

    report = build_report(str(tmp_path), site="generic")

    assert report["site_score"] >= 70
    assert report["agent_verdict"]["ok"] is False
    assert "empty-content" in report["agent_verdict"]["reasons"]
    assert "raw-html" not in report["agent_verdict"]["reasons"]


def test_automatic_discovery_stays_on_origin():
    assert _same_origin("https://example.com/products/1", "https://example.com")
    assert not _same_origin("https://cdn.example.net/file", "https://example.com")
    assert not _same_origin("http://example.com/products/1", "https://example.com")
    assert not _same_origin("file:///etc/passwd", "https://example.com")


def test_sitemap_and_crawl_drop_external_urls(monkeypatch):
    class SitemapResponse:
        encoding = "utf-8"
        text = (
            "https://example.com/products/inside.html "
            "https://other.example/products/outside.html"
        )

    monkeypatch.setattr("extract_generic._retry_get", lambda *_args, **_kwargs: SitemapResponse())
    config = {"base_url": "https://example.com"}
    menu = _fetch_sitemap(config, {"product_pattern": "/products/"})
    assert [item["id"] for item in menu["productTypeList"][0]["children"]] == [
        "https://example.com/products/inside.html"
    ]

    html = (
        '<a href="/products/inside">Inside</a>'
        '<a href="https://other.example/products/outside">Outside</a>'
    )
    monkeypatch.setattr("extract_generic.fetch_page", lambda *_args, **_kwargs: html)
    menu = _fetch_crawl(config, {"product_pattern": "/products/", "nav_selector": "a"})
    assert [item["id"] for item in menu["productTypeList"][0]["children"]] == [
        "https://example.com/products/inside"
    ]


def test_sanitize_blocks_parent_segments():
    assert sanitize("..") == "_"
    assert sanitize(".") == "_"


def test_config_rejects_inline_llm_key():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["llm_refine"] = {"api_key": "placeholder"}
    errors, _warnings = validate_config(config)
    assert "llm_refine.api_key is not allowed; use api_key_env" in errors


def test_llm_key_is_loaded_from_environment(monkeypatch):
    captured = {}

    class Response:
        headers = {}

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

        def close(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def post(_url, **kwargs):
        captured.update(kwargs)
        return Response()

    monkeypatch.setenv("AGENTWEB2MD_TEST_KEY", "test-token")
    monkeypatch.setattr("requests.post", post)
    result = _llm_complete("prompt", {"provider": "minimax", "api_key_env": "AGENTWEB2MD_TEST_KEY"})
    assert result == "ok"
    assert captured["headers"] == {"Authorization": "Bearer test-token"}


def test_remote_llm_requires_configured_environment_key(monkeypatch):
    monkeypatch.delenv("AGENTWEB2MD_MISSING_KEY", raising=False)
    try:
        _llm_complete("prompt", {"provider": "minimax", "api_key_env": "AGENTWEB2MD_MISSING_KEY"})
    except ValueError as error:
        assert "api_key_env" in str(error)
    else:
        raise AssertionError("missing LLM key must fail before any request")


def test_config_rejects_output_path_escape():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["output_structure"]["products_dir"] = "../outside"
    errors, _warnings = validate_config(config)
    assert "output_structure.products_dir must stay relative to output_root" in errors


def test_config_accepts_auto_render_mode():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["render_mode"] = "auto"
    errors, _warnings = validate_config(config)
    assert errors == []


def test_config_rejects_unbounded_response_limit():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["rate_limit"]["max_response_bytes"] = 0
    errors, _warnings = validate_config(config)
    assert "rate_limit.max_response_bytes must be >= 1" in errors


def test_config_rejects_invalid_section_type():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["html_components"] = []
    errors, _warnings = validate_config(config)
    assert "html_components must be an object, got list" in errors


def test_config_rejects_empty_required_values_and_non_http_base_url():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["site_id"] = ""
    config["base_url"] = "file:///etc/passwd"
    config["output_root"] = ""
    errors, _warnings = validate_config(config)
    assert "'site_id' is required but missing or empty" in errors
    assert "base_url must be an absolute HTTP(S) URL" in errors
    assert "'output_root' is required but missing or empty" in errors

    config["site_id"] = "generic"
    config["base_url"] = "https://user:password@example.com"
    config["output_root"] = "/tmp/example"
    errors, _warnings = validate_config(config)
    assert "base_url must not contain embedded credentials" in errors


def test_config_rejects_invalid_nested_values():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["discovery"]["mode"] = "automatic"
    config["discovery"]["urls"] = [{"title": "Missing URL"}]
    config["discovery"]["url_include_patterns"] = ["("]
    errors, _warnings = validate_config(config)
    assert "'discovery.mode' contains unsupported value 'automatic'" in errors
    assert "'discovery.urls[0].url' is required but missing or empty" in errors
    assert any(error.startswith("discovery.url_include_patterns is not a valid regular expression") for error in errors)


def test_config_file_root_must_be_an_object(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text("[]", encoding="utf-8")
    try:
        load_config(str(config_path))
    except ValueError as error:
        assert "Config root must be a JSON object" in str(error)
    else:
        raise AssertionError("non-object config must be rejected")


def test_url_list_accepts_string_entries():
    config = load_config(str(ROOT / "config" / "generic" / "common.json"), page_type="product")
    config["discovery"]["urls"] = ["https://example.com/page"]
    errors, _warnings = validate_config(config)
    assert errors == []


def test_solution_discovery_uses_industry_pipeline():
    probe = {
        "base_url": "https://example.com",
        "sample_urls": {
            "product": [],
            "industry": [],
            "solution": ["https://example.com/solutions/cloud/example"],
        },
    }
    assert _infer_url_patterns(probe)["industry_pattern"] == "/solutions/"
    assert normalize_entity_types(["product", "solution", "industry"]) == ["product", "industry"]


def test_legacy_solution_profile_loads_as_industry(tmp_path):
    common = json.loads((ROOT / "config" / "generic" / "common.json").read_text(encoding="utf-8"))
    (tmp_path / "common.json").write_text(json.dumps(common), encoding="utf-8")
    (tmp_path / "solution.json").write_text('{"page_type": "solution"}', encoding="utf-8")
    config = load_config(str(tmp_path / "common.json"), page_type="industry")
    assert config["page_type"] == "solution"
    assert config["__engine_page_type"] == "industry"


def test_baseline_round_trip_preserves_numeric_item_identity(tmp_path, monkeypatch):
    path = tmp_path / "baseline.json"
    config = {}
    monkeypatch.setattr("extract_generic.fetch_product_detail", lambda *_args: {"html": "same"})
    assert refresh_baseline([("product", 42, "Example", "", {})], config, str(path)) == []
    state = load_baseline(str(path))
    assert "42" in state["products"]
    monkeypatch.setattr("extract_generic.fetch_menu", lambda _config: {
        "productTypeList": [{"children": [{"id": 42, "name": "Example"}]}],
        "industryList": [],
    })
    changes = detect_changes(state, config)
    assert changes == {"new": [], "changed": [], "errors": []}


def test_atomic_baseline_write_keeps_previous_state_on_serialization_error(tmp_path):
    path = tmp_path / "baseline.json"
    path.write_text('{"stable": true}', encoding="utf-8")
    try:
        save_baseline({"bad": object()}, str(path))
    except TypeError:
        pass
    else:
        raise AssertionError("invalid state must fail serialization")
    assert json.loads(path.read_text(encoding="utf-8")) == {"stable": True}
    assert list(tmp_path.glob("*.tmp")) == []


def test_child_discovery_resolves_relative_url_and_rejects_external(monkeypatch):
    from bs4 import BeautifulSoup

    html = '<a href="child">Child</a><a href="https://other.example/item">External</a>'
    monkeypatch.setattr("extract_generic._web_fetch", lambda _url, _config: BeautifulSoup(html, "html.parser"))
    config = {
        "base_url": "https://example.com",
        "web_fallback": {"enabled": True, "children_selector": "a"},
    }
    children = _web_fetch_product_children("https://example.com/products/parent", config)
    assert [item["id"] for item in children] == ["https://example.com/products/child"]


def test_image_title_cannot_escape_save_dir(tmp_path, monkeypatch):
    class Response:
        status_code = 200
        content = b"image" * 2048

    monkeypatch.setattr("extract_generic._retry_get", lambda *_args, **_kwargs: Response())
    config = {
        "base_url": "https://example.com",
        "output_structure": {"image_subdir": "images"},
        "filters": {},
        "templates": {},
    }
    rel = download_image("https://example.com/image.png", str(tmp_path), "Page", "../../outside", config)
    assert rel.startswith("images/")
    assert [path.parent for path in tmp_path.iterdir()] == [tmp_path]


def test_site_id_rejects_path_escape():
    for site_id in ("..", "../private", "site/name", "site\\name"):
        try:
            validate_site_id(site_id)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe site ID accepted: {site_id}")


def test_response_limit_rejects_declared_oversize(monkeypatch):
    class Response:
        status_code = 200
        encoding = "utf-8"
        apparent_encoding = "utf-8"
        headers = {}

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield b"too large!!"

        def close(self):
            return None

    monkeypatch.setattr("requests.get", lambda *_args, **_kwargs: Response())
    try:
        _retry_get("https://example.com", {"rate_limit": {"max_retries": 1, "max_response_bytes": 10}})
    except ResponseTooLarge:
        pass
    else:
        raise AssertionError("oversized response must be rejected")


def test_page_config_inherits_run_state():
    specs = []
    resources = []
    page = _inherit_run_state(
        {"__llm_refine_cli": True, "__spec_records": specs, "__resource_records": resources},
        {},
    )
    assert page["llm_refine"]["enabled"] is True
    assert page["__spec_records"] is specs
    assert page["__resource_records"] is resources


def test_explicit_llm_refine_failure_is_not_silent(monkeypatch):
    monkeypatch.setattr("extract_generic._llm_complete", lambda *_args: (_ for _ in ()).throw(RuntimeError("failed")))
    try:
        _llm_refine("content", {"llm_refine": {"enabled": True}, "__llm_refine_cli": True}, {})
    except RuntimeError:
        pass
    else:
        raise AssertionError("explicit LLM failures must stop the run")


def test_cli_returns_failure_when_an_item_fails(tmp_path, monkeypatch):
    config_path = tmp_path / "common.json"
    config_path.write_text((ROOT / "config" / "generic" / "common.json").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "product.json").write_text('{"page_type": "product"}', encoding="utf-8")

    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["output_root"] = str(tmp_path / "output")
    config_path.write_text(json.dumps(config), encoding="utf-8")

    monkeypatch.setattr("extract_generic.collect_all_items", lambda _config: [
        ("product", "1", "Broken", "Samples", {}),
    ])
    monkeypatch.setattr("extract_generic.extract_product_recursive", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")))

    from extract_generic import main

    assert main(["--config", str(config_path)]) == 1


def test_cli_uses_configured_industries_directory(tmp_path, monkeypatch):
    config_path = tmp_path / "common.json"
    config = json.loads((ROOT / "config" / "generic" / "common.json").read_text(encoding="utf-8"))
    config["output_root"] = str(tmp_path / "output")
    config["output_structure"]["industries_dir"] = "industries"
    config["extraction"]["entity_types"] = ["industry"]
    config["document"] = {"generate_index": False, "generate_summary": False}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "industry.json").write_text('{"page_type": "industry"}', encoding="utf-8")

    captured = {}
    monkeypatch.setattr("extract_generic.collect_all_items", lambda _config: [
        ("industry", "1", "Example", "Cloud", {}),
    ])
    monkeypatch.setattr(
        "extract_generic.extract_industry",
        lambda *_args, **kwargs: captured.setdefault("save_dir", kwargs["save_dir"]) and "# Example",
    )

    from extract_generic import main

    assert main(["--config", str(config_path)]) == 0
    assert Path(captured["save_dir"]).relative_to(config["output_root"]).parts[0] == "industries"


def test_incremental_changes_are_extractable_items(monkeypatch):
    monkeypatch.setattr("extract_generic.fetch_menu", lambda _config: {
        "productTypeList": [{"children": [{"id": "1", "name": "Example"}]}],
        "industryList": [],
    })
    monkeypatch.setattr("extract_generic.fetch_product_detail", lambda *_args: {"html": "changed"})
    changes = detect_changes({"products": {}, "industries": {}}, {})
    assert changes["new"] == [("product", "1", "Example", "", {"id": "1", "name": "Example"})]
