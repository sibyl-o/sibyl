"""Explicit native-boundary doubles for pre-existing trainer mechanics tests.

These tests inject synthetic features and test fitting/splitting/serialization,
not native extraction. Real capture/worker/serving checks are exercised separately
in shared/test_sports_native_provenance.py.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from sibyl.domains.shared.sports_native_provenance import capture_native_profile


@contextmanager
def mock_native_extractor(domain):
    profile = capture_native_profile(domain)
    factory = MagicMock()
    with (
        patch(f"sibyl.domains.{domain}.trainer.capture_native_profile", return_value=profile),
        patch.object(profile, "new_extractor", side_effect=lambda db=None: factory(db)),
    ):
        yield factory


def fixture_feature_batch(trainer, domain, frame):
    def extract(*args, **kwargs):
        trainer._native_profile = capture_native_profile(domain)
        return frame

    return extract
