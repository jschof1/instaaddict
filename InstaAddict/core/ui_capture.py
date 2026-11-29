"""Bounded private UI hierarchy captures for warnings that need selector evidence."""
import logging
import os
import re
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

CAPTURE_DIR_ENV = "INSTAADDICT_UI_CAPTURE_DIR"
MAX_PER_RUN = 6
MAX_KEPT = 60
_saved_this_run = 0


def capture_ui(device, reason):
    """Save the current XML hierarchy when the worker enabled captures. Never raises."""
    global _saved_this_run
    target = os.environ.get(CAPTURE_DIR_ENV)
    if not target or _saved_this_run >= MAX_PER_RUN:
        return None
    try:
        folder = Path(target)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        if sum(1 for _ in folder.glob("*.xml")) >= MAX_KEPT:
            return None
        _saved_this_run += 1
        xml = device.deviceV2.dump_hierarchy(compressed=False)
        slug = re.sub(r"[^a-z0-9]+", "-", reason.lower()).strip("-")
        path = folder / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + slug + ".xml")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(xml)
        logger.info(f"Saved UI capture for review: {path}")
        return path
    except Exception as err:
        logger.debug(f"UI capture skipped: {err}")
        return None
