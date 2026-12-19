"""Versioned JSON serialization, atomic save, path resolution, and missing-audio search."""
from dataclasses import dataclass
import json
import math
import os
import tempfile
from typing import Dict, List, Optional, Tuple

from engine.channel import DEFAULT_TRACK_COLORS, MIN_FADER_DB
from project.bundle import create_project_backup
from project.model import (
    EFFECT_ORDER,
    PROJECT_EXTENSION,
    PROJECT_FORMAT_VERSION,
    EffectState,
    ExportPrefsModel,
    MasterModel,
    ProjectModel,
    TimelineModel,
    TrackModel,
    is_valid_hex_color,
)


@dataclass
class MissingAudioRef:
    track_index: int
    track_name: str
    expected_source: str
    fallback_abs: Optional[str] = None


def _clamp_finite(val, default, lo, hi):
    try:
        f = float(val)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(f):
        return float(default)
    return max(float(lo), min(float(hi), f))


def _to_portable_source(filepath, project_dir):
    """Store relative POSIX path when inside project_dir (or same drive), else absolute path."""
    if not filepath:
        return None
    norm = str(filepath).replace("/", os.sep)
    if os.path.isabs(norm):
        abs_path = os.path.abspath(norm)
    elif project_dir:
        abs_path = os.path.abspath(os.path.join(project_dir, norm))
    else:
        abs_path = os.path.abspath(norm)
    if not project_dir:
        return abs_path
    proj_abs = os.path.abspath(project_dir)
    try:
        rel = os.path.relpath(abs_path, proj_abs)
    except ValueError:
        return abs_path
    # Prefer relative paths for files inside the project directory (including Audio/)
    if not rel.startswith("..") and not os.path.isabs(rel):
        return rel.replace(os.sep, "/")
    return abs_path


def project_to_dict(project: ProjectModel, project_dir: Optional[str] = None) -> dict:
    """Serialize a ProjectModel into a versioned JSON-compatible dictionary."""
    tracks_data = []
    for idx, tr in enumerate(project.tracks):
        src_raw = tr.source
        src_portable = _to_portable_source(src_raw, project_dir) if src_raw else None
        src_abs = (
            os.path.abspath(src_raw)
            if src_raw and os.path.isabs(src_raw)
            else (
                os.path.abspath(os.path.join(project_dir, src_raw))
                if src_raw and project_dir
                else tr.source_abs
            )
        )
        effects_data = []
        for fx in tr.effects:
            entry = {"type": str(fx.type), "enabled": bool(fx.enabled)}
            for k, v in (fx.params or {}).items():
                if isinstance(v, (int, float)) and math.isfinite(float(v)):
                    entry[str(k)] = float(v)
            effects_data.append(entry)

        tracks_data.append(
            {
                "id": int(tr.id if tr.id else idx + 1),
                "name": str(tr.name or f"Channel {idx + 1}"),
                "color": tr.color if is_valid_hex_color(tr.color) else DEFAULT_TRACK_COLORS[idx % 4],
                "source": src_portable,
                "source_abs": src_abs,
                "gain_db": float(tr.gain_db),
                "pan": float(tr.pan),
                "mute": bool(tr.mute),
                "solo": bool(tr.solo),
                "polarity_invert": bool(tr.polarity_invert),
                "rec_armed": bool(tr.rec_armed),
                "effects": effects_data,
            }
        )

    return {
        "format_version": int(PROJECT_FORMAT_VERSION),
        "name": str(project.name or "Untitled"),
        "sample_rate": int(project.sample_rate),
        "tempo": float(project.tempo),
        "tracks": tracks_data,
        "master": {
            "gain_db": float(project.master.gain_db),
            "limiter_enabled": bool(project.master.limiter_enabled),
            "limiter_ceiling_db": float(project.master.limiter_ceiling_db),
            "limiter_release_ms": float(project.master.limiter_release_ms),
        },
        "timeline": {
            "playhead_sec": max(0.0, float(project.timeline.playhead_sec)),
        },
        "export": {
            "mix_name": str(project.export.mix_name or ""),
            "bounce_bitdepth": int(project.export.bounce_bitdepth),
            "bounce_sample_format": str(project.export.bounce_sample_format),
            "bounce_dither": bool(project.export.bounce_dither),
            "rec_bitdepth": int(project.export.rec_bitdepth),
            "rec_sample_format": str(project.export.rec_sample_format),
        },
    }


def dict_to_project(data: dict) -> ProjectModel:
    """Deserialize and validate a JSON dict into a ProjectModel."""
    if not isinstance(data, dict):
        raise ValueError("Invalid project file: root JSON value must be an object.")

    raw_ver = data.get("format_version", 1)
    try:
        fmt_ver = int(raw_ver)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid format_version: {raw_ver!r}") from exc
    if fmt_ver < 1 or fmt_ver > PROJECT_FORMAT_VERSION:
        raise ValueError(
            f"Unsupported project format_version {fmt_ver} "
            f"(supported: 1..{PROJECT_FORMAT_VERSION})."
        )

    name = str(data.get("name") or "Untitled").strip() or "Untitled"
    try:
        sample_rate = int(data.get("sample_rate", 44100))
        if sample_rate <= 0:
            sample_rate = 44100
    except (TypeError, ValueError):
        sample_rate = 44100
    tempo = _clamp_finite(data.get("tempo", 120.0), 120.0, 20.0, 300.0)

    raw_tracks = data.get("tracks")
    if not isinstance(raw_tracks, list):
        raw_tracks = []

    tracks = []
    for idx in range(max(4, len(raw_tracks))):
        if idx >= 4:
            break  # v2.3 supports 4 mixer channels; ignore extra tracks gracefully
        tr_raw = raw_tracks[idx] if idx < len(raw_tracks) and isinstance(raw_tracks[idx], dict) else {}
        default_name = f"Channel {idx + 1}"
        default_col = DEFAULT_TRACK_COLORS[idx % len(DEFAULT_TRACK_COLORS)]
        raw_col = tr_raw.get("color", default_col)
        col = raw_col.strip().lower() if is_valid_hex_color(raw_col) else default_col

        raw_fx_list = tr_raw.get("effects")
        fx_map = {}
        if isinstance(raw_fx_list, list):
            for fx_entry in raw_fx_list:
                if not isinstance(fx_entry, dict):
                    continue
                fx_type = str(fx_entry.get("type", "")).strip().lower()
                if fx_type not in EFFECT_ORDER:
                    continue
                params = {
                    k: float(v)
                    for k, v in fx_entry.items()
                    if k not in ("type", "enabled")
                    and isinstance(v, (int, float))
                    and math.isfinite(float(v))
                }
                fx_map[fx_type] = EffectState(
                    type=fx_type,
                    enabled=bool(fx_entry.get("enabled", False)),
                    params=params,
                )

        effects = [
            fx_map.get(fx_key, EffectState(type=fx_key, enabled=False, params={}))
            for fx_key in EFFECT_ORDER
        ]

        src = tr_raw.get("source")
        src = str(src) if isinstance(src, str) and src.strip() else None
        src_abs = tr_raw.get("source_abs")
        src_abs = str(src_abs) if isinstance(src_abs, str) and src_abs.strip() else None

        tracks.append(
            TrackModel(
                id=idx + 1,
                name=str(tr_raw.get("name") or default_name).strip() or default_name,
                color=col,
                source=src,
                source_abs=src_abs,
                gain_db=_clamp_finite(tr_raw.get("gain_db", 0.0), 0.0, MIN_FADER_DB, 6.0),
                pan=_clamp_finite(tr_raw.get("pan", 0.5), 0.5, 0.0, 1.0),
                mute=bool(tr_raw.get("mute", False)),
                solo=bool(tr_raw.get("solo", False)),
                polarity_invert=bool(tr_raw.get("polarity_invert", False)),
                rec_armed=bool(tr_raw.get("rec_armed", False)),
                effects=effects,
            )
        )

    master_raw = data.get("master") if isinstance(data.get("master"), dict) else {}
    master = MasterModel(
        gain_db=_clamp_finite(master_raw.get("gain_db", 0.0), 0.0, MIN_FADER_DB, 6.0),
        limiter_enabled=bool(master_raw.get("limiter_enabled", False)),
        limiter_ceiling_db=_clamp_finite(master_raw.get("limiter_ceiling_db", -0.3), -0.3, -6.0, 0.0),
        limiter_release_ms=_clamp_finite(master_raw.get("limiter_release_ms", 60.0), 60.0, 10.0, 500.0),
    )

    tl_raw = data.get("timeline") if isinstance(data.get("timeline"), dict) else {}
    timeline = TimelineModel(
        playhead_sec=_clamp_finite(tl_raw.get("playhead_sec", 0.0), 0.0, 0.0, 1e7),
    )

    exp_raw = data.get("export") if isinstance(data.get("export"), dict) else {}
    b_sfmt = "float" if exp_raw.get("bounce_sample_format") == "float" else "pcm"
    try:
        b_bd = int(exp_raw.get("bounce_bitdepth", 16))
    except (TypeError, ValueError):
        b_bd = 16
    if b_sfmt == "float":
        b_bd = 32
    elif b_bd not in (16, 24, 32):
        b_bd = 16

    r_sfmt = "float" if exp_raw.get("rec_sample_format") == "float" else "pcm"
    try:
        r_bd = int(exp_raw.get("rec_bitdepth", 16))
    except (TypeError, ValueError):
        r_bd = 16
    if r_sfmt == "float":
        r_bd = 32
    elif r_bd not in (16, 24):
        r_bd = 16

    export = ExportPrefsModel(
        mix_name=str(exp_raw.get("mix_name") or ""),
        bounce_bitdepth=b_bd,
        bounce_sample_format=b_sfmt,
        bounce_dither=bool(exp_raw.get("bounce_dither", b_bd == 16 and b_sfmt == "pcm")),
        rec_bitdepth=r_bd,
        rec_sample_format=r_sfmt,
    )

    return ProjectModel(
        format_version=fmt_ver,
        name=name,
        sample_rate=sample_rate,
        tempo=tempo,
        tracks=tracks,
        master=master,
        timeline=timeline,
        export=export,
    )


def resolve_track_audio_path(source: Optional[str], source_abs: Optional[str], project_dir: str) -> Optional[str]:
    """Resolve a track's audio file relative to *project_dir*, Audio/ subdir, or fallback absolute path."""
    candidates = []
    if source:
        norm_src = source.replace("/", os.sep)
        if os.path.isabs(norm_src):
            candidates.append(norm_src)
        else:
            candidates.append(os.path.abspath(os.path.join(project_dir, norm_src)))
        basename = os.path.basename(norm_src)
        if basename:
            candidates.append(os.path.abspath(os.path.join(project_dir, "Audio", basename)))
    if source_abs:
        candidates.append(os.path.abspath(source_abs))
        basename_abs = os.path.basename(source_abs)
        if basename_abs:
            candidates.append(os.path.abspath(os.path.join(project_dir, "Audio", basename_abs)))

    seen = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        if os.path.isfile(cand):
            return cand
    return None


def save_project(
    project: ProjectModel,
    filepath: str,
    create_backup: bool = True,
    max_backups: int = 10,
) -> str:
    """Atomically write *project* to *filepath* (.mdaw) and optionally rotate a backup in Backups/."""
    target = os.path.abspath(filepath)
    if not target.lower().endswith(PROJECT_EXTENSION):
        target += PROJECT_EXTENSION
    project_dir = os.path.dirname(target)
    os.makedirs(project_dir, exist_ok=True)

    # Derive project display name from filename if still "Untitled"
    if not project.name or project.name == "Untitled":
        stem = os.path.splitext(os.path.basename(target))[0].strip()
        if stem:
            project.name = stem

    # Back up the previous on-disk project version before overwriting
    if create_backup and os.path.isfile(target):
        try:
            create_project_backup(target, max_backups=max_backups)
        except OSError as exc:
            print(f"Warning: could not create pre-save project backup: {exc}")

    payload = project_to_dict(project, project_dir=project_dir)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    fd, tmp_path = tempfile.mkstemp(prefix=".mdaw_tmp_", suffix=".json", dir=project_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(serialized)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise

    return target


def load_project(filepath: str) -> Tuple[ProjectModel, List[MissingAudioRef]]:
    """Load a .mdaw project file, resolving track paths and reporting any missing audio files."""
    target = os.path.abspath(filepath)
    project_dir = os.path.dirname(target)
    with open(target, "r", encoding="utf-8") as fp:
        data = json.load(fp)

    project = dict_to_project(data)
    missing: List[MissingAudioRef] = []
    for idx, tr in enumerate(project.tracks):
        if not tr.source and not tr.source_abs:
            continue
        resolved = resolve_track_audio_path(tr.source, tr.source_abs, project_dir)
        if resolved is not None:
            tr.source = resolved
            tr.source_abs = resolved
        else:
            missing.append(
                MissingAudioRef(
                    track_index=idx,
                    track_name=tr.name,
                    expected_source=tr.source or tr.source_abs or "",
                    fallback_abs=tr.source_abs,
                )
            )
            tr.source = None

    return project, missing


def search_folder_for_missing(missing_refs: List[MissingAudioRef], search_dir: str) -> Dict[int, str]:
    """Search *search_dir* recursively for missing audio basenames; returns ``{track_index: path}``."""
    if not search_dir or not os.path.isdir(search_dir) or not missing_refs:
        return {}

    wanted = {}
    for ref in missing_refs:
        bname = os.path.basename((ref.expected_source or "").replace("/", os.sep)).lower()
        if not bname and ref.fallback_abs:
            bname = os.path.basename(ref.fallback_abs).lower()
        if bname:
            wanted.setdefault(bname, []).append(ref.track_index)

    found: Dict[int, str] = {}
    if not wanted:
        return found

    for root, _dirs, files in os.walk(search_dir):
        for fname in files:
            key = fname.lower()
            if key in wanted:
                full = os.path.abspath(os.path.join(root, fname))
                for t_idx in wanted.pop(key):
                    found[t_idx] = full
                if not wanted:
                    return found
    return found
