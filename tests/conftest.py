import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _arch(flip=False):
    """Demi-anneau ouvert, grossièrement en forme d'arcade."""
    import pyvista as pv

    m = pv.ParametricTorus(ringradius=25, crosssectionradius=5,
                           u_res=120, v_res=40)
    m = m.clip(normal="y", origin=(0, 0, 0))
    m = m.clip(normal="-z" if flip else "z", origin=(0, 0, 0))
    return m.extract_surface(algorithm="dataset_surface").triangulate()


@pytest.fixture
def synthetic_lot(tmp_path):
    """Lot de deux cas synthétiques : arcade, scanbody, antagoniste."""
    import pyvista as pv

    lot = tmp_path / "lot"
    for name in ("cas_a", "cas_b"):
        d = lot / name
        d.mkdir(parents=True)
        upper = _arch()
        lower = _arch(flip=True).translate((0, 0, -0.05))
        cyl = pv.Cylinder(center=(25, -0.5, 3), direction=(0, 0, 1),
                          radius=2, height=8).triangulate()
        zone = upper.clip_box((18, 32, -8, 8, -10, 20), invert=False)
        scanbody = pv.merge([
            zone.extract_surface(algorithm="dataset_surface"), cyl,
        ]).extract_surface(algorithm="dataset_surface").triangulate()
        upper.save(d / "UpperJaw.stl")
        lower.save(d / "LowerJaw.stl")
        scanbody.save(d / "ScanbodyUpper.stl")
    return lot
