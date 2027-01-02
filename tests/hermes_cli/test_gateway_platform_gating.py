"""Host-specific gating in ``hermes_cli.gateway._all_platforms()``.

Fork note: the setup surfaces offer every registered platform (Telegram
included); they are not Telegram-only in the merged tree. Upstream:
native Windows can install the base Matrix extra without python-olm, so
Matrix is no longer hidden there — it is hidden only where its extra
cannot install (``_matrix_unsupported``).
"""

import pytest


def test_all_platforms_includes_telegram():
    import hermes_cli.gateway as gateway_mod

    platforms = gateway_mod._all_platforms()
    keys = [platform["key"] for platform in platforms]
    assert "telegram" in keys
    assert len(keys) == len(set(keys))


@pytest.mark.platforms("windows")
def test_plain_matrix_visible_on_windows():
    import hermes_cli.gateway as gateway_mod

    keys = [row["key"] for row in gateway_mod._all_platforms()]
    assert keys.count("matrix") == 1
