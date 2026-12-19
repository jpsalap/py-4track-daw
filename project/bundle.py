"""Project bundle management: automatic backups, autosave, and Collect All Audio."""
import hashlib
import os
import shutil
import tempfile
import time
from typing import Dict, List, Optional

from project.model import PROJECT_EXTENSION, ProjectModel


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _files_identical(path_a: str, path_b: str) -> bool:
    try:
        if os.path.realpath(path_a) == os.path.realpath(path_b):
            return True
        if os.path.getsize(path_a) != os.path.getsize(path_b):
            return False
        return _file_sha256(path_a) == _file_sha256(path_b)
    except OSError:
        return False


def _atomic_copy_file(src: str, dst: str) -> None:
    dst_dir = os.path.dirname(os.path.abspath(dst))
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".mdaw_copy_", suffix=".tmp", dir=dst_dir)
    os.close(fd)
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def create_project_backup(project_path: str, max_backups: int = 10) -> Optional[str]:
    """Copy an existing .mdaw file into `<project_dir>/Backups/` with bounded retention."""
    src = os.path.abspath(project_path)
    if not os.path.isfile(src):
        return None
    proj_dir = os.path.dirname(src)
    backups_dir = os.path.join(proj_dir, "Backups")
    os.makedirs(backups_dir, exist_ok=True)

    stem = os.path.splitext(os.path.basename(src))[0]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    candidate = os.path.join(backups_dir, f"{stem}_{stamp}{PROJECT_EXTENSION}")
    idx = 2
    while os.path.exists(candidate):
        candidate = os.path.join(backups_dir, f"{stem}_{stamp}_{idx}{PROJECT_EXTENSION}")
        idx += 1

    _atomic_copy_file(src, candidate)
    _prune_backups(backups_dir, stem, max_backups=max(1, int(max_backups)))
    return candidate


def _prune_backups(backups_dir: str, stem: str, max_backups: int = 10) -> None:
    prefix = f"{stem}_"
    try:
        entries = []
        for fname in os.listdir(backups_dir):
            if fname.startswith(prefix) and fname.lower().endswith(PROJECT_EXTENSION):
                full = os.path.join(backups_dir, fname)
                if os.path.isfile(full):
                    entries.append((os.path.getmtime(full), fname, full))
        entries.sort(key=lambda item: (item[0], item[1]))
        while len(entries) > max_backups:
            _mt, _fn, old_path = entries.pop(0)
            try:
                os.remove(old_path)
            except OSError:
                pass
    except OSError:
        pass


def write_autosave(project: ProjectModel, base_dir: str, project_path: Optional[str] = None) -> str:
    """Write an atomic periodic autosave snapshot into Backups/."""
    from project.serializer import save_project

    if project_path:
        proj_dir = os.path.dirname(os.path.abspath(project_path))
        stem = os.path.splitext(os.path.basename(project_path))[0]
    else:
        proj_dir = os.path.abspath(base_dir)
        stem = "untitled"
    backups_dir = os.path.join(proj_dir, "Backups")
    os.makedirs(backups_dir, exist_ok=True)
    autosave_path = os.path.join(backups_dir, f"autosave_{stem}{PROJECT_EXTENSION}")
    return save_project(project, autosave_path, create_backup=False)


def collect_all_audio(project: ProjectModel, project_path: str) -> Dict[str, object]:
    """Copy all referenced track audio into `<project_dir>/Audio/` and rewrite project paths.

    Creates `Audio/` and `Exports/` folders alongside the project file, avoids duplicating
    identical files, disambiguates basename collisions, and saves the updated `.mdaw` file.
    """
    from project.serializer import save_project

    proj_abs = os.path.abspath(project_path)
    if not proj_abs.lower().endswith(PROJECT_EXTENSION):
        proj_abs += PROJECT_EXTENSION
    proj_dir = os.path.dirname(proj_abs)
    audio_dir = os.path.join(proj_dir, "Audio")
    os.makedirs(audio_dir, exist_ok=True)

    copied = 0
    already_collected = 0
    missing: List[str] = []
    relinked_paths: Dict[int, str] = {}

    for idx, tr in enumerate(project.tracks):
        src = tr.source or tr.source_abs
        if not src:
            continue
        src_abs = src if os.path.isabs(src) else os.path.abspath(os.path.join(proj_dir, src))
        if not os.path.isfile(src_abs):
            missing.append(src)
            continue

        # Already inside Audio/ folder
        try:
            in_audio = os.path.commonpath([os.path.realpath(src_abs), os.path.realpath(audio_dir)]) == os.path.realpath(audio_dir)
        except ValueError:
            in_audio = False

        if in_audio:
            rel = os.path.relpath(src_abs, proj_dir).replace(os.sep, "/")
            tr.source = rel
            tr.source_abs = src_abs
            relinked_paths[idx] = src_abs
            already_collected += 1
            continue

        basename = os.path.basename(src_abs)
        stem, ext = os.path.splitext(basename)
        dst = os.path.join(audio_dir, basename)
        if os.path.exists(dst):
            if _files_identical(src_abs, dst):
                rel = os.path.relpath(dst, proj_dir).replace(os.sep, "/")
                tr.source = rel
                tr.source_abs = dst
                relinked_paths[idx] = dst
                already_collected += 1
                continue
            counter = 2
            while True:
                cand = os.path.join(audio_dir, f"{stem}_{counter}{ext}")
                if not os.path.exists(cand):
                    dst = cand
                    break
                if _files_identical(src_abs, cand):
                    dst = cand
                    break
                counter += 1
            if os.path.exists(dst):
                rel = os.path.relpath(dst, proj_dir).replace(os.sep, "/")
                tr.source = rel
                tr.source_abs = dst
                relinked_paths[idx] = dst
                already_collected += 1
                continue

        _atomic_copy_file(src_abs, dst)
        rel = os.path.relpath(dst, proj_dir).replace(os.sep, "/")
        tr.source = rel
        tr.source_abs = dst
        relinked_paths[idx] = dst
        copied += 1

    saved_path = save_project(project, proj_abs, create_backup=True)
    return {
        "project_path": saved_path,
        "audio_dir": audio_dir,
        "copied": copied,
        "already_collected": already_collected,
        "missing": missing,
        "relinked_paths": relinked_paths,
    }
