"""Optional Playwright review using synthetic data and artifacts under /tmp.

Run: python tests/dashboard/check_browser_ui.py --browser /usr/bin/chromium
"""
from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from pathlib import Path
from tempfile import mkdtemp

import uvicorn
from playwright.sync_api import sync_playwright
from test_app import dashboard_client

from hina_bot.core.memory_items import MEMORY_CONTENT_MAX_CHARS
from hina_bot.core.observability import CURRENT_TURN_ID
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store

PROPOSAL_PREFIX = "같은 범위에서 수집한 한국어 운영 메모입니다. " * 38
PROPOSAL_CONTENTS = (
    PROPOSAL_PREFIX + "기존 값을 유지합니다.",
    PROPOSAL_PREFIX + "변경된 값을 적용합니다.",
)


def build_fixture(root: Path):
    app = dashboard_client(root).app
    store = Store.create(str(root / "hina.sqlite3"))
    scope = Scope(None, 10, 100)
    content = "긴 한국어 본문과 식별자의 줄바꿈·모바일 탐색을 확인합니다. " * 35
    for index in range(55):
        token = CURRENT_TURN_ID.set(f"browser-trace-{index}")
        try:
            store.add(scope, 1000 + index, content, "합성 응답입니다. " * 30,
                      name="화면 검증 사용자")
        finally:
            CURRENT_TURN_ID.reset(token)
        store.add_memory_item(scope, content[:MEMORY_CONTENT_MAX_CHARS], kind="fact", disclosure="local", confidence=0.7)
    with store.db:
        store.db.executemany("UPDATE memory_items SET content=? WHERE id=?", (
            (body, item_id) for item_id, body in enumerate(PROPOSAL_CONTENTS, start=1)
        ))
    store.close()
    long_id = "long-trace-" + "0123456789abcdef" * 12
    timestamp = "2026-09-22T00:00:00+00:00"
    streams = {
        "events.jsonl": [
            {"at": timestamp, "turn_id": "trace-ui", "event": "turn.completed",
             "status": "completed", "memory_failures": 2},
        ],
        "discord-usage.jsonl": [
            {"at": timestamp, "turn_id": "partial-data", "calls": 0},
        ],
        "usage.jsonl": [
            {"at": timestamp, "turn_id": long_id, "operation": "answer", "total_tokens": 20},
        ],
    }
    for turn_id, model in (
        ("trace-wrap-compact", "synthetic-3.8-flash"),
        ("trace-wrap-long", "synthetic-model-" + "longidentifier" * 14),
    ):
        streams["events.jsonl"].extend([
            {"at": timestamp, "turn_id": turn_id, "event": "turn.reply_delivered",
             "elapsed_ms": 10741},
            {"at": timestamp, "turn_id": turn_id, "event": "turn.completed",
             "status": "completed", "scope": "guild", "elapsed_ms": 10744, "memory_failures": 1},
        ])
        streams["usage.jsonl"].append(
            {"at": timestamp, "turn_id": turn_id, "operation": "answer",
             "model": model, "model_tier": "fixed", "total_tokens": 11165},
        )
    streams["usage.jsonl"].append({
        "at": timestamp, "turn_id": "trace-wrap-long", "operation": "answer",
        "provider": "gemini", "model": "synthetic-model-" + "longidentifier" * 14,
        "request_id": "trace-wrap-tokens", "input_tokens": 987654321, "output_tokens": 123456789,
    })
    for name, rows in streams.items():
        with (root / name).open("a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    return app, long_id


def review_proposal(browser, base_url, screenshots, errors):
    results = []
    for width in (320, 360, 390, 420, 720, 721, 768, 1024, 1440, 1920):
        context = browser.new_context(
            viewport={"width": width, "height": 900},
            is_mobile=width <= 420, has_touch=width <= 420,
            permissions=["clipboard-read", "clipboard-write"],
        )
        try:
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            path = "/reconciliation/1"
            assert page.goto(base_url + path).status == 200
            comparison = page.locator(".proposal-comparison")
            cards = comparison.locator(".compare-card")
            old, new = cards.all()
            old_body, new_body = comparison.locator("[data-copy-block]").all()
            compact = width <= 720
            assert old_body.is_visible() is not compact
            assert new_body.is_visible() is not compact
            old_box, new_box = old.bounding_box(), new.bounding_box()
            assert (old_box["x"] == new_box["x"]) is compact
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.screenshot(path=str(screenshots / f"{width}-proposal.png"))
            if compact:
                assert old.locator(".proposal-preview").inner_text().endswith("기존 값을 유지합니다.")
                assert new.locator(".proposal-preview").inner_text().endswith("변경된 값을 적용합니다.")
                opener = old.get_by_text("Full content and metadata", exact=False)
                opener.focus()
                page.keyboard.press("Enter")
                assert old_body.inner_text() == PROPOSAL_CONTENTS[0]
                assert new_body.is_hidden()
                old.get_by_role("button", name="Copy", exact=True).click()
                assert page.evaluate("navigator.clipboard.readText()") == PROPOSAL_CONTENTS[0]
                new.locator("summary").first.click()
                assert new_body.inner_text() == PROPOSAL_CONTENTS[1]
            else:
                assert old_body.inner_text() == PROPOSAL_CONTENTS[0]
                assert new_body.inner_text() == PROPOSAL_CONTENTS[1]
            assert comparison.get_by_role("link", name="Memory #1").get_attribute("href") == "/memory/1"
            assert comparison.get_by_role("link", name="Memory #2").get_attribute("href") == "/memory/2"
            assert page.get_by_role("heading", name="Source / provenance").is_visible()
            results.append({"width": width, "path": path, "status": 200})
        finally:
            context.close()
    with browser.new_context(java_script_enabled=False, viewport={"width": 390, "height": 900}) as context:
        page = context.new_page()
        page.goto(base_url + "/reconciliation/1")
        target = page.locator(".proposal-comparison .compare-card").first
        target.locator("summary").first.click()
        assert target.locator("[data-copy-block]").inner_text() == PROPOSAL_CONTENTS[0]
    return results


def assert_single_line(cell, value: str):
    lines = cell.evaluate("""(cell, value) => {
        const range = document.createRange();
        const text = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
        while (text.nextNode()) {
            const start = text.currentNode.textContent.indexOf(value);
            if (start === -1) continue;
            range.setStart(text.currentNode, start);
            range.setEnd(text.currentNode, start + value.length);
            return new Set([...range.getClientRects()].map(rect => rect.y)).size;
        }
        return 0;
    }""", value)
    assert lines == 1, (value, lines)


def review(base_url: str, root: Path, long_id: str, browser_path: str | None):
    paths = [
        "/", "/traces?memory_failure=yes", "/memory?origin_scope_type=dm", "/reconciliation",
        "/traces/trace-ui", "/analytics", "/memory?confidence_min=2",
        "/traces?after=bad-date", "/memory?q=no-results", "/memory/999999", "/traces?page=bad",
        "/conversations?q=한국어&page=2", "/summaries", "/memory/cursors", "/state",
        "/relationships", "/traces/" + long_id, "/usage", "/server-memory",
    ]
    screenshots = root / "screenshots"
    screenshots.mkdir()
    results = []
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=browser_path, args=["--no-sandbox"])
        try:
            for width in (1440, 768, 390):
                page = browser.new_page(viewport={"width": width, "height": 1000},
                                        is_mobile=width == 390, has_touch=width == 390)
                page.on("pageerror", lambda error: errors.append(str(error)))
                for index, path in enumerate(paths):
                    response = page.goto(base_url + path)
                    expected_status = 404 if path == "/memory/999999" else (
                        422 if path == "/traces?page=bad" else 200)
                    assert response.status == expected_status, (path, response.status)
                    page.screenshot(path=str(screenshots / f"{width}-{index:02d}.png"), full_page=True)
                    overflow = page.evaluate("document.documentElement.scrollWidth > innerWidth")
                    assert not overflow, (width, path, "viewport overflow")
                    unlabeled = page.locator("input:not([type=hidden]), select").evaluate_all(
                        "els => els.filter(e => !e.labels?.length).map(e => e.name)")
                    assert not unlabeled, (path, unlabeled)
                    results.append({"width": width, "path": path, "status": response.status})
                page.goto(base_url + "/memory?confidence_min=2")
                assert page.locator("[name=confidence_min]").input_value() == "2"
                assert page.locator("[name=confidence_min]").get_attribute("aria-invalid") == "true"
                page.goto(base_url + "/traces?after=2026-09-21T00%3A00%3A12.345678Z")
                assert page.locator("[name=after]").input_value() == "2026-09-21T09:00:12.345678"
                page.goto(base_url + "/traces?after=2026-09-21T00%3A00%3A12.123Z")
                assert page.locator("[name=after]").get_attribute("type") == "datetime-local"
                assert page.locator("[name=after]").input_value() == "2026-09-21T09:00:12.123"
                page.goto(base_url + "/memory?origin_scope_type=dm")
                assert page.locator(".mobile-result-list").is_visible() == (width == 390)
                assert page.locator(".desktop-result-list").is_visible() == (width != 390)
                if width == 390:
                    page.locator(".mobile-result-card > details > summary").first.click()
                    assert page.locator(".mobile-result-card > details").first.get_attribute("open") is not None
                    menu = page.locator(".mobile-nav")
                    toggle = menu.locator("summary")
                    toggle.focus()
                    page.keyboard.press("Enter")
                    menu.locator("nav a").last.focus()
                    page.keyboard.press("Escape")
                    assert menu.get_attribute("open") is None
                    assert toggle.evaluate("el => document.activeElement === el")

                    page.keyboard.press("Enter")
                    menu.locator("nav a").last.focus()
                    page.keyboard.press("Tab")
                    assert menu.get_attribute("open") is None
                    assert page.locator("main :focus").is_visible()

                    toggle.click()
                    page.locator(".mobile-nav-panel a[href='/traces']").click()
                    assert page.url.endswith("/traces")
                page.close()
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            for width in (1158, 768):
                page.set_viewport_size({"width": width, "height": 1000})
                page.goto(base_url + "/traces?q=trace-wrap-")
                table = page.get_by_role("table")
                for value in ("2026-09-22 09:00:00 KST", "guild", "fixed", "11165", "10741 ms", "10744 ms"):
                    cell = table.get_by_role("cell", name=value, exact=True).first
                    assert_single_line(cell, value)
                assert page.locator(".brand-copy strong").evaluate("el => el.scrollWidth === el.clientWidth")
                assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
                page.screenshot(path=str(screenshots / f"{width}-trace-wrap.png"), full_page=True)

            results.extend(review_proposal(browser, base_url, screenshots, errors))
            page.set_viewport_size({"width": 1440, "height": 1000})
            page.goto(base_url + "/memory?origin_scope_type=dm&page=2")
            page.keyboard.press("Tab")
            assert page.locator(":focus").inner_text() == "본문 바로가기"
            page.keyboard.press("Enter")
            assert page.locator(":focus").get_attribute("id") == "main-content"
            page.locator(".desktop-result-list a").first.click()
            page.locator("a.back").click()
            assert "page=2" in page.url and "origin_scope_type=dm" in page.url
            page.goto(base_url + "/memory?origin_scope_type=guild&origin_guild_id=1&origin_channel_id=20&page=2")
            page.locator(".filter-chip[title='Remove origin_scope_type filter']").click()
            assert "origin_" not in page.url and "page=" not in page.url
            page.goto(base_url + "/memory")
            page.locator(".advanced-filters > summary").click()
            page.locator(".scope-picker input[value=any]").focus()
            page.keyboard.press("ArrowRight")
            assert page.locator(".scope-picker input[value=guild]").is_checked()
            assert page.locator("[name=origin_guild_id]").is_enabled()
            page.keyboard.press("ArrowRight")
            assert page.locator(".scope-picker input[value=dm]").is_checked()
            assert page.locator("[name=origin_guild_id]").is_disabled()
            page.goto(base_url + "/traces/trace-ui")
            for link in page.locator("[aria-label='Trace sections'] a").all():
                target = link.get_attribute("href")
                assert page.locator(target).count() == 1
            page.goto(base_url + "/traces/" + long_id)
            page.locator(".trace-identifier > summary").click()
            assert page.locator(".trace-identifier .message").inner_text() == long_id
            page.goto(base_url + "/memory?origin_scope_type=dm")
            page.locator('main a[href^="/server-memory?"]').click()
            assert page.locator(".sidebar-nav a[aria-current=page]").get_attribute("href") == "/server-memory"
            assert page.locator("a.back").get_attribute("href") == "/memory?origin_scope_type=dm"
            page.locator(".sidebar-nav a[href='/memory']").click()
            page.locator(".sidebar-nav a[href='/server-memory']").click()
            assert page.url.endswith("/server-memory")
            page.set_viewport_size({"width": 390, "height": 1000})
            page.locator(".mobile-nav summary").click()
            assert page.locator(".mobile-nav-panel a[aria-current=page]").get_attribute("href") == "/server-memory"
            page.locator(".mobile-nav-panel a[href='/memory']").click()
            page.locator(".mobile-nav summary").click()
            page.locator(".mobile-nav-panel a[href='/server-memory']").click()
            assert page.url.endswith("/server-memory")
            page.goto(base_url + "/usage?period=custom&start=2026-09-20&end=2026-09-25")
            assert page.locator(".cards").bounding_box()["y"] < 1000
            assert page.locator(".usage-chart-scroll").first.bounding_box()["y"] <= 1300
            assert page.locator('[name="start"]').is_visible()
            page.locator("#usage-period").select_option("14")
            assert page.locator('[name="start"]').is_hidden()
            page.locator(".usage-chart-panel a[href='#usage-daily-values']").first.click()
            assert page.locator("#usage-daily-values").get_attribute("open") is not None
            token_cell = page.locator("#usage-model-breakdown td.numeric").filter(has_text="987,654,321")
            assert_single_line(token_cell, "987,654,321")
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

            page.goto(base_url + "/traces/trace-ui")
            page.locator("#trace-latency details summary").click()
            assert_single_line(page.get_by_role("cell", name="4001 ms", exact=True).first, "4001 ms")
            decisions = page.get_by_role("region", name="Gemini Decisions")
            assert_single_line(decisions.get_by_role("cell", name="620 / 9000"), "9000")

            page.goto(base_url + "/memory/1")
            assert_single_line(page.get_by_role("cell", name="0.97", exact=True).first, "0.97")

            page.goto(base_url + "/analytics")
            operation = page.locator("section.panel").filter(
                has=page.get_by_role("heading", name="By operation", exact=True))
            assert_single_line(operation.get_by_role("cell", name="4001", exact=True).last, "4001")
            page.evaluate("window.scrollTo(0, 900)")
            assert page.locator(".sidebar").bounding_box()["y"] == 0
            scrollable = next(region for region in page.locator(".table-wrap").all()
                              if region.evaluate("el => el.scrollWidth > el.clientWidth"))
            scrollable.focus()
            page.keyboard.press("ArrowRight")
            page.wait_for_function("el => el.scrollLeft > 0", arg=scrollable.element_handle())
            assert not errors, errors
        finally:
            browser.close()
    (root / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(results)} screens passed; artifacts: {root}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="Chromium executable; omit to use Playwright's installed browser")
    args = parser.parse_args()
    root = Path(mkdtemp(prefix="hina-dashboard-browser-", dir="/tmp"))
    app, long_id = build_fixture(root)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Fixture server did not start")
                time.sleep(0.05)
            review(f"http://127.0.0.1:{port}", root, long_id, args.browser)
        finally:
            server.should_exit = True
            thread.join(timeout=10)


if __name__ == "__main__":
    main()
