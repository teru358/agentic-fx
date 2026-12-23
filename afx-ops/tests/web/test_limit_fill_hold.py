from afx_ops.web.render import render_status


def test_status_displays_limit_fill_hold_and_escapes_its_reason():
    page = render_status({"limit_fill_hold_reason": "daily loss <limit>"}).decode()
    assert "日次損失で指値の約定を停止中" in page
    assert "daily loss &lt;limit&gt;" in page
    assert "日次損失で指値の約定を停止中" not in render_status({}).decode()
