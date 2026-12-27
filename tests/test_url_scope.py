from extract_generic import _fetch_url_list, sanitize


def test_excluded_urls_do_not_consume_page_budget():
    menu = _fetch_url_list({"base_url": "https://example.org"}, {
        "urls": ["/skip", "/first", "/first", "/second", "/third"],
        "url_exclude_patterns": ["skip"], "max_pages": 2,
    })
    assert [x["id"].split("/")[-1] for x in menu["productTypeList"][0]["children"]] == ["first", "second"]
    assert sanitize("..") == "_"
