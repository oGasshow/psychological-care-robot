"""Generate the report's public test QR with Segno (pip install segno)."""

from pathlib import Path

import segno


URL = "http://8.134.12.11/psych-test/"
DESTINATION = Path(__file__).resolve().parents[1] / "frontend/public/psych-test-qr.svg"


if __name__ == "__main__":
    code = segno.make_qr(URL, error="q", boost_error=False)
    code.save(DESTINATION, border=4, dark="#000", light="#fff", omitsize=True)
