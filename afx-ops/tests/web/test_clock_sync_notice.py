from afx_ops.web.render import render_status


def test_status_page_shows_the_clock_notice_only_while_it_holds():
    shown = render_status({"clock_sync": {"code": "clock_sync_unconfirmed",
                                          "since": "2026-07-10T00:00:00+00:00"}}).decode()
    assert "時計の同期を確認できない" in shown and "rtcsync" in shown
    assert "時計の同期" not in render_status({}).decode()
