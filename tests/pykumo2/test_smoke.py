def test_import() -> None:
    import custom_components.ha_kumo_ws.pykumo2 as pykumo2

    assert pykumo2 is not None
