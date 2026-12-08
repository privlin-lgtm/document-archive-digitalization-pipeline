"""Pins the minimum versions of libraries that had open security advisories
in the 6 Dec 2026 code-health review (pip-audit against uv.lock).

Pillow matters most: it decodes every uploaded TIFF, PNG and JPEG, so it is
the main attack surface for untrusted scans. CI's pip-audit step catches new
advisories; this test catches a lock file that silently slides back below a
known-fixed version.
"""

from importlib.metadata import version

import pytest
from packaging.version import Version

FLOORS = {
    "pillow": "13.0.0",
    "urllib3": "2.8.0",
    "setuptools": "84.1.0",
}


@pytest.mark.parametrize(("package", "floor"), sorted(FLOORS.items()))
def test_installed_version_is_at_or_above_the_fixed_release(package: str, floor: str) -> None:
    assert Version(version(package)) >= Version(floor), (
        f"{package} {version(package)} is below {floor}, the first release "
        "without the advisories pip-audit reported"
    )
