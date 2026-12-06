"""Fake Immich on port 2283, with synthetic photos (used by tests/smoke.sh)."""
import uvicorn

from tests.fake_immich import make_app, sample_photos
from tests.test_e2e import samples

if __name__ == "__main__":
    uvicorn.run(make_app(sample_photos(samples())), host="0.0.0.0", port=2283, log_level="warning")
