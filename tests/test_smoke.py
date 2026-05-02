"""Smoke tests — package imports and core symbols are reachable."""


def test_package_imports():
    import delta_cube  # noqa: F401


def test_cube_class_available():
    from delta_cube.cube import DeltaCodeCube
    assert DeltaCodeCube is not None


def test_server_exposes_mcp():
    from delta_cube.server import mcp
    assert mcp is not None
