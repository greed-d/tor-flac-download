"""Audio validation and duplicate detection."""

from __future__ import annotations

from flacdl.metadata.audio import AudioInfo, Verification, probe, verify_file
from flacdl.metadata.duplicates import OutputIndex

__all__ = ["AudioInfo", "OutputIndex", "Verification", "probe", "verify_file"]
