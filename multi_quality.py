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


def downscale_video_args(plan: dict, height: int) -> list:
    """Build independent video settings for a lower-resolution encode.

    Preserve the selected encoder's speed and pixel/color settings, but never
    inherit the master's bitrate limits. Lossless remains lossless; other modes
    use the requested CRF for the two selectable lower resolutions.
    """
    master_args = plan['vargs']
    if len(master_args) % 2:
        raise ValueError('Invalid video encoding arguments')
    options = dict(zip(master_args[::2], master_args[1::2]))
    encoder = options.get('-c:v')
    if encoder not in {'libx264', 'libx265', 'libaom-av1', 'libsvtav1', 'libvpx-vp9'}:
        raise ValueError(f'Unsupported downscale encoder: {encoder}')

    args = ['-c:v', encoder]
    # These are encoding-speed or output-compatibility settings, not rate limits.
    for key in ('-preset', '-deadline', '-cpu-used', '-pix_fmt', '-profile:v', '-tag:v',
                '-color_primaries', '-color_trc', '-colorspace', '-color_range'):
        if key in options:
            args += [key, options[key]]

    lossless = bool(getattr(plan.get('policy'), 'lossless', False))
    if lossless:
        if encoder == 'libx264':
            args += ['-qp', '0']
        elif encoder == 'libx265':
            args += ['-x265-params', 'log-level=error:lossless=1']
        elif encoder == 'libaom-av1':
            args += ['-crf', '0', '-b:v', '0', '-aom-params', 'lossless=1']
        elif encoder == 'libvpx-vp9':
            args += ['-lossless', '1', '-b:v', '0']
        else:
            raise ValueError(f'Lossless downscaling is not supported by {encoder}')
    else:
        crf = {720: '21', 480: '23'}.get(height, options.get('-crf'))
        if crf is None:
            raise ValueError(f'No CRF configured for {height}p downscaling')
        args += ['-crf', str(crf)]
        # FFmpeg's VP9/libaom constant-quality mode requires zero target bitrate.
        if encoder in {'libvpx-vp9', 'libaom-av1'}:
            args += ['-b:v', '0']
        if encoder == 'libx265':
            args += ['-x265-params', 'log-level=error']
    return args
