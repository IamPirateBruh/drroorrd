"""Resolution selection and filenames for sequential subtitle renders."""
import re
from pathlib import Path

QUALITY_LEVELS = (1080, 720, 480)
_QUALITY_TOKEN = re.compile(r"(?<![A-Za-z0-9])(?:[0-9]{3,4})p(?![A-Za-z0-9])", re.IGNORECASE)


def available_qualities(height: int) -> tuple:
    """Only offer resolutions that do not upscale the source's coded height."""
    return tuple(level for level in QUALITY_LEVELS if level <= int(height or 0))


def validate_qualities(values, height: int) -> list:
    """Reject empty, invalid or upscaled selections; normalize to descending order."""
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("Select at least one output quality.")
    if any(type(value) is not int for value in values):
        raise ValueError("Invalid output quality.")
    allowed = set(available_qualities(height))
    if any(value not in allowed for value in values):
        raise ValueError("A selected quality is unavailable for this source.")
    return sorted(set(values), reverse=True)


def quality_filename(original: str, quality: int, extension: str = "") -> str:
    """Replace the existing quality token, or add one before the extension."""
    path = Path(original)
    stem, suffix = path.stem, extension or path.suffix
    match = _QUALITY_TOKEN.search(stem)
    if match:
        stem = stem[:match.start()] + f"{quality}p" + stem[match.end():]
    else:
        stem += f".{quality}p"
    return stem + suffix
