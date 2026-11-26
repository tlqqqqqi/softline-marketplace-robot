"""DOCX -> PDF with headless LibreOffice (`soffice`), installed in the worker image only.

Each conversion uses its own throw-away LibreOffice profile, so parallel conversions do not fight
over the user profile lock. A PDF that was already there and is not rewritten by the run is refused
(callers convert into a fresh directory anyway). Synchronous: call it from a thread (`asyncio.to_thread`) in async code.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

TIMEOUT_SECONDS = 120


class PdfUnavailable(RuntimeError):
    """LibreOffice is missing or the conversion failed; the DOCX stays valid."""


def soffice_binary() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def convert_to_pdf(docx: Path, out_dir: Path, *, timeout: float = TIMEOUT_SECONDS) -> Path:
    binary = soffice_binary()
    if binary is None:
        raise PdfUnavailable("soffice not found")
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf = out_dir / (docx.stem + ".pdf")
    before = pdf.stat().st_mtime_ns if pdf.exists() else None
    with tempfile.TemporaryDirectory(prefix="lo-profile-") as profile:
        cmd = [
            binary, f"-env:UserInstallation={Path(profile).as_uri()}", "--headless", "--norestore",
            "--convert-to", "pdf", "--outdir", str(out_dir), str(docx),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise PdfUnavailable(f"soffice timed out after {timeout:.0f} s") from exc
    if result.returncode != 0 or not pdf.exists():
        raise PdfUnavailable(f"soffice failed ({result.returncode}): {(result.stderr or result.stdout)[-500:]}")
    if before is not None and pdf.stat().st_mtime_ns == before:
        raise PdfUnavailable("soffice reported success but wrote no new PDF")
    if pdf.stat().st_size == 0:
        raise PdfUnavailable("soffice wrote an empty PDF")
    return pdf
