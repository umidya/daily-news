"""Enrolment Data Watch: gating, the IRCC arithmetic, and report-once state.
No network: the fetchers are monkeypatched."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from daily_news import data_watch as dw
from daily_news import pipeline
from daily_news.db import connect

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
HEADER = "EN_YEAR\tEN_QUARTER\tEN_MONTH\tEN_PROVINCE_TERRITORY\tEN_STUDY_LEVEL\tTOTAL\n"


@pytest.fixture(autouse=True)
def _small_tables(monkeypatch):
    # Fixtures here have a handful of cells; the production floor is ~half a real month.
    monkeypatch.setattr(dw, "IRCC_MIN_CELLS", 1)


def _csv(rows):
    return HEADER + "".join(f"{y}\tQ1\t{m}\t{p}\t{lv}\t{t}\n" for y, m, p, lv, t in rows)


def _table(latest_2026="Feb"):
    rows = [
        (2025, "Jan", "Ontario", "Post Secondary", "1000"),
        (2025, "Feb", "Ontario", "Post Secondary", "1000"),
        (2025, "Feb", "Ontario", "Secondary or less", "500"),
        (2025, "Mar", "Ontario", "Post Secondary", "9000"),  # outside the Jan-Feb window
        (2026, "Jan", "Ontario", "Post Secondary", "1200"),
        (2026, "Jan", "Yukon", "Post Secondary", "--"),  # suppressed cell
    ]
    if latest_2026 == "Feb":
        rows += [
            (2026, "Feb", "Ontario", "Post Secondary", "400"),
            (2026, "Feb", "Ontario", "Secondary or less", "600"),
        ]
    return _csv(rows)


def _atom(entries):
    body = "".join(
        f"<entry><title>{t}</title><link href='{u}'/><id>{u}</id>"
        f"<updated>{d.isoformat()}</updated><summary>{s}</summary></entry>"
        for t, u, d, s in entries
    )
    return f"<feed xmlns='http://www.w3.org/2005/Atom'><title>x</title>{body}</feed>".encode()


def _patch(monkeypatch, feeds=None, csv_text=None):
    feeds = feeds or {}

    def fake_fetch(url):
        if url == dw.IRCC_CSV_URL:
            return csv_text.encode() if csv_text is not None else None
        return feeds.get(url)

    monkeypatch.setattr(dw, "_fetch_one", fake_fetch)
    monkeypatch.setattr(
        dw, "_fetch_page_text",
        lambda url: "<html><article>" + "Arrivals fell 18% to 28,205 through July. " * 20 + "</article></html>",
    )


def test_busy_feeds_need_a_numbers_signal():
    icef = next(f for f in dw.WATCH_FEEDS if f.name == "ICEF Monitor")
    statcan = next(f for f in dw.WATCH_FEEDS if f.busy is False and "Statistics" in f.name)
    assert dw.matches_watch(icef, "Canada: new survey shows fall intake rebounds", "")
    assert not dw.matches_watch(icef, "Canada welcomes a new agent partner", "A profile.")
    assert not dw.matches_watch(icef, "UK visa data for 2026", "numbers and figures")
    ircc = next(f for f in dw.WATCH_FEEDS if f.name == "IRCC News")
    assert dw.matches_watch(statcan, "Tuition fees for degree programs, 2026/2027", "")
    assert dw.matches_watch(ircc, "Canada sets 2027 cap on study permits", "")
    assert dw.matches_watch(ircc, "New rules for DLIs", "")
    # Substring traps: princi-PAL, hea-DLI-ne, dea-DLI-ne, han-DLI-ng, re-CAP.
    for feed in (statcan, ircc):
        assert not dw.matches_watch(feed, "Production of principal field crops", "corn and wheat")
        assert not dw.matches_watch(feed, "Consumer Price Index: headline inflation eases", "")
        assert not dw.matches_watch(feed, "Canada extends application deadline for wildfire evacuees", "A recap.")
        assert not dw.matches_watch(feed, "Railway carloadings: handling of grain", "")


def test_ircc_figures_are_year_to_date_first_and_ignore_later_months():
    update = dw.build_ircc_update(dw.parse_ircc_csv(_table()), NOW)
    assert (update.year, update.month) == (2026, 2)
    text = "\n".join(update.lines)
    # YTD Jan-Feb: post-secondary 1,600 vs 2,000 = -20.0%; March 2025 excluded.
    assert "Post-secondary: about 1,600 in 2026 vs about 2,000 in 2025 (-20.0%)" in text
    assert "Secondary or less (K-12): about 600 in 2026 vs about 500 in 2025 (+20.0%)" in text
    assert text.index("YEAR TO DATE") < text.index("THE NEW MONTH ON ITS OWN")
    assert "9,000" not in text


def test_first_run_baselines_then_a_new_month_is_reported_once(tmp_path, monkeypatch):
    db = tmp_path / "a.db"
    _patch(monkeypatch, csv_text=_table(latest_2026="Jan"))
    with connect(db) as conn:
        first = dw.collect(conn, "2026-12-08", now=NOW)
        assert first.ircc is None and not first  # baseline, nothing announced

    _patch(monkeypatch, csv_text=_table(latest_2026="Feb"))
    with connect(db) as conn:
        second = dw.collect(conn, "2026-12-09", now=NOW)
        assert second.ircc is not None and second.ircc.month_label == "February 2026"
        block = dw.build_block(second)
        assert "NEW MONTH: February 2026" in block and 'Never say "new permits"' in block
    # The run failed before publishing: nothing was committed, so it is offered again.
    with connect(db) as conn:
        assert dw.collect(conn, "2026-12-10", now=NOW).ircc is not None
        retry = dw.collect(conn, "2026-12-10", now=NOW)
        dw.commit(conn, retry, "2026-12-10")
    with connect(db) as conn:
        assert dw.collect(conn, "2026-12-10", now=NOW).ircc is not None  # same-day forced re-run
        assert dw.collect(conn, "2026-12-11", now=NOW).ircc is None      # next morning: done


def test_feed_items_are_fresh_gated_enriched_and_not_repeated(tmp_path, monkeypatch):
    icef = next(f for f in dw.WATCH_FEEDS if f.name == "ICEF Monitor")
    feed = _atom([
        ("Canada arrivals data for 2026", "https://monitor.icef.com/a", NOW - timedelta(hours=5), "New data."),
        ("Canada arrivals data, old", "https://monitor.icef.com/old", NOW - timedelta(days=9), "New data."),
        ("Agent awards night in Canada", "https://monitor.icef.com/b", NOW - timedelta(hours=5), "A gala."),
    ])
    _patch(monkeypatch, feeds={icef.url: feed})
    db = tmp_path / "a.db"
    with connect(db) as conn:
        watch = dw.collect(conn, "2026-12-08", now=NOW)
        assert [i.url for i in watch.items] == ["https://monitor.icef.com/a"]
        assert "28,205" in watch.items[0].excerpt  # page text, not the RSS teaser
        assert "https://monitor.icef.com/a" in dw.build_block(watch)
        dw.commit(conn, watch, "2026-12-08")
    with connect(db) as conn:
        assert len(dw.collect(conn, "2026-12-08", now=NOW).items) == 1  # same-day re-run
        assert not dw.collect(conn, "2026-12-09", now=NOW)               # next day: not repeated


def test_quiet_day_adds_nothing_and_failures_never_raise(tmp_path, monkeypatch):
    def boom(url):
        raise RuntimeError("network down")

    monkeypatch.setattr(dw, "_fetch_one", boom)
    with connect(tmp_path / "a.db") as conn:
        watch = dw.collect(conn, "2026-12-08", now=NOW)
    assert not watch
    assert dw.build_block(watch) == "" and dw.build_block(None) == ""


def test_ircc_refuses_a_month_that_does_not_look_like_a_release(monkeypatch):
    data = dw.parse_ircc_csv(_table())
    monkeypatch.setattr(dw, "IRCC_MIN_CELLS", 20)
    assert dw.build_ircc_update(data, NOW) is None  # two cells: a partly posted month
    monkeypatch.setattr(dw, "IRCC_MIN_CELLS", 1)
    typo = dw.parse_ircc_csv(_table() + "2027\tQ1\tMar\tOntario\tPost Secondary\t10\n")
    assert dw.build_ircc_update(typo, NOW) is None  # a row dated after today
    no_prior = dw.parse_ircc_csv(_csv([(2026, "Jan", "Ontario", "Post Secondary", "100")]))
    assert dw.build_ircc_update(no_prior, NOW) is None  # nothing to compare with


def test_january_is_one_block_and_small_figures_keep_their_tens():
    data = dw.parse_ircc_csv(_csv([
        (2025, "Jan", "Ontario", "Post Secondary", "1150"),
        (2026, "Jan", "Ontario", "Post Secondary", "1250"),
    ]))
    text = "\n".join(dw.build_ircc_update(data, NOW).lines)
    assert "THE NEW MONTH ON ITS OWN" not in text and "first month of the year" in text
    # Rounded to the hundred these would both read 1,200 beside a +8.7%.
    assert "about 1,250 in 2026 vs about 1,150 in 2025 (+8.7%)" in text


def test_an_article_already_run_as_an_ordinary_story_is_not_new_data(tmp_path, monkeypatch):
    icef = next(f for f in dw.WATCH_FEEDS if f.name == "ICEF Monitor")
    url = "https://monitor.icef.com/a"
    _patch(monkeypatch, feeds={icef.url: _atom([("Canada arrivals data", url, NOW - timedelta(hours=30), "New data.")])})
    uid = dw.url_hash(dw.canonicalize_url(url))
    with connect(tmp_path / "a.db") as conn:
        conn.execute(
            "INSERT INTO articles(url_hash, canonical_url, original_url, title, title_normalized, source, "
            "fetched_at, digest_date, used) VALUES(?,?,?,?,?,?,?,?,1)",
            (uid, url, url, "t", "t", "ICEF Monitor", NOW.isoformat(), "2026-12-07"),
        )
        assert not dw.collect(conn, "2026-12-08", now=NOW)


def test_comment_links_above_the_body_do_not_cut_the_article():
    body = "<p>" + "Permits fell 9.3% in the first nine months of the year. " * 40 + "</p>"
    html = (
        "<html><body>" + "<div class='x'>menu</div>" * 150
        + "<span class='comments-link'><a href='#'>3 comments</a></span>"
        + body + "<div id='comments'><p>" + "A reader disagrees at some length here. " * 10 + "</p></div></body></html>"
    )
    text = dw.page_excerpt(html)
    assert "9.3%" in text and "reader disagrees" not in text


def test_a_state_failure_never_stops_the_briefing(tmp_path, monkeypatch):
    """commit() runs after Claude and TTS are paid for; it must not be able to
    throw the finished briefing away."""
    import inspect
    src = inspect.getsource(pipeline.run)
    assert src.index("record_digest(") < src.index("data_watch.commit(")
    assert src.index("data_watch.commit(") < src.index("write_app_briefing(")
    tail = src[src.index("data_watch.commit(") - 200: src.index("data_watch.commit(") + 200]
    assert "try:" in tail and "except Exception" in tail
