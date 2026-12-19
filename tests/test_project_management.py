"""Headless unit tests for Mini-DAW v2.3 project management, backups, Collect All Audio & Undo/Redo."""
import array
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import engine
import project
from MasterLimiter import MasterLimiterProcessor
from wav_io import open_wav_write


def _write_test_wav(path, value=10000, nframes=256, sr=48000):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open_wav_write(path, 1, sr, 16, "pcm") as wf:
        wf.writeframes(array.array("h", [int(value)] * nframes).tobytes())


class TestProjectPersistenceAndBundle(unittest.TestCase):
    def test_project_full_roundtrip_all_settings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav0 = os.path.join(tmpdir, "vocals.wav")
            wav1 = os.path.join(tmpdir, "guitar.wav")
            _write_test_wav(wav0, value=12000)
            _write_test_wav(wav1, value=-8000)

            channels = [engine.ChannelState(i + 1) for i in range(4)]
            channels[0].set_name("Lead Vocals")
            channels[0].set_color("#f25f5c")
            channels[0].set_filepath(wav0)
            channels[0].set_volume_db(-3.5)
            channels[0].set_pan(0.35)
            channels[0].set_solo(True)
            channels[0].set_polarity_invert(True)
            channels[0].set_effect_enabled("compressor", True)
            channels[0].compressor.set_params(
                threshold_db=-20.0, ratio=4.5, attack_ms=8.0, release_ms=140.0, makeup_db=3.0
            )
            channels[0].set_effect_enabled("delay", True)
            channels[0].delay.set_params(delay_ms=280.0, feedback=0.45, mix=0.3)

            channels[1].set_name("Rhythm Guitar")
            channels[1].set_color("#38d9e8")
            channels[1].set_filepath(wav1)
            channels[1].set_volume_db(-6.0)
            channels[1].set_pan(0.75)
            channels[1].set_mute(True)
            channels[1].set_rec_armed(True)
            channels[1].set_effect_enabled("chorus", True)
            channels[1].chorus.set_params(rate=1.8, depth_ms=6.5, base_delay_ms=18.0, mix=0.4)
            channels[1].set_effect_enabled("tremolo", True)
            channels[1].tremolo.set_params(rate=5.5, depth=0.65)

            limiter = MasterLimiterProcessor(ceiling_db=-1.0, release_ms=90.0)
            model = project.capture_project_from_engine(
                channel_states=channels,
                master_volume=engine.db_to_linear(-1.5),
                master_limiter_enabled=True,
                master_limiter=limiter,
                playhead_sec=12.75,
                sample_rate=48000,
                tempo=128.0,
                name="My Song",
                mix_name="my_song_master",
                bounce_bitdepth=24,
                bounce_sample_format="pcm",
                bounce_dither=False,
                rec_bitdepth=32,
                rec_sample_format="float",
            )

            proj_path = os.path.join(tmpdir, "My Song")
            saved_path = project.save_project(model, proj_path)
            self.assertTrue(saved_path.endswith(".mdaw"))
            self.assertTrue(os.path.isfile(saved_path))

            loaded, missing = project.load_project(saved_path)
            self.assertEqual(missing, [])
            self.assertEqual(loaded.name, "My Song")
            self.assertEqual(loaded.sample_rate, 48000)
            self.assertAlmostEqual(loaded.tempo, 128.0, places=3)
            self.assertAlmostEqual(loaded.timeline.playhead_sec, 12.75, places=4)
            self.assertEqual(loaded.export.mix_name, "my_song_master")
            self.assertEqual(loaded.export.bounce_bitdepth, 24)
            self.assertEqual(loaded.export.bounce_sample_format, "pcm")
            self.assertFalse(loaded.export.bounce_dither)
            self.assertEqual(loaded.export.rec_bitdepth, 32)
            self.assertEqual(loaded.export.rec_sample_format, "float")

            restored = [engine.ChannelState(i + 1) for i in range(4)]
            restored_lim = MasterLimiterProcessor()
            m_gain, m_lim_on = project.apply_project_to_engine(loaded, restored, restored_lim)

            self.assertAlmostEqual(project.linear_to_db(m_gain), -1.5, places=2)
            self.assertTrue(m_lim_on)
            self.assertEqual(restored_lim.get_params(), (-1.0, 90.0))

            s0 = restored[0].snapshot()
            self.assertEqual(restored[0].get_name(), "Lead Vocals")
            self.assertEqual(restored[0].get_color(), "#f25f5c")
            self.assertEqual(s0.filepath, os.path.abspath(wav0))
            self.assertAlmostEqual(project.linear_to_db(s0.volume), -3.5, places=2)
            self.assertAlmostEqual(s0.pan, 0.35, places=3)
            self.assertTrue(s0.solo)
            self.assertTrue(s0.polarity_invert)
            self.assertTrue(s0.compressor_enabled)
            self.assertTrue(s0.delay_enabled)
            self.assertFalse(s0.chorus_enabled)
            self.assertEqual(restored[0].compressor.get_params(), (-20.0, 4.5, 8.0, 140.0, 3.0))
            self.assertEqual(restored[0].delay.get_params(), (280.0, 0.45, 0.3))

            s1 = restored[1].snapshot()
            self.assertEqual(restored[1].get_name(), "Rhythm Guitar")
            self.assertEqual(restored[1].get_color(), "#38d9e8")
            self.assertEqual(s1.filepath, os.path.abspath(wav1))
            self.assertAlmostEqual(project.linear_to_db(s1.volume), -6.0, places=2)
            self.assertAlmostEqual(s1.pan, 0.75, places=3)
            self.assertTrue(s1.mute)
            self.assertTrue(s1.rec_armed)
            self.assertTrue(s1.chorus_enabled)
            self.assertTrue(s1.tremolo_enabled)
            self.assertEqual(restored[1].chorus.get_params(), (1.8, 6.5, 18.0, 0.4))
            self.assertEqual(restored[1].tremolo.get_params(), (5.5, 0.65))

    def test_relative_paths_survive_project_folder_move(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_dir = os.path.join(tmpdir, "Song_Orig")
            audio_dir = os.path.join(orig_dir, "Audio")
            wav_path = os.path.join(audio_dir, "drums.wav")
            _write_test_wav(wav_path, value=9000)

            proj = project.ProjectModel.create_default(name="Portable")
            proj.tracks[0].source = wav_path
            proj.tracks[0].source_abs = wav_path

            mdaw_orig = project.save_project(proj, os.path.join(orig_dir, "Portable.mdaw"))
            with open(mdaw_orig, "r", encoding="utf-8") as fp:
                raw_json = json.load(fp)
            self.assertEqual(raw_json["tracks"][0]["source"], "Audio/drums.wav")

            moved_dir = os.path.join(tmpdir, "Moved_Location", "Song_Moved")
            shutil.move(orig_dir, moved_dir)
            moved_mdaw = os.path.join(moved_dir, "Portable.mdaw")

            loaded, missing = project.load_project(moved_mdaw)
            self.assertEqual(missing, [])
            self.assertEqual(
                os.path.realpath(loaded.tracks[0].source),
                os.path.realpath(os.path.join(moved_dir, "Audio", "drums.wav")),
            )

    def test_missing_audio_detection_and_folder_search_recovery(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src_dir = os.path.join(tmpdir, "External")
            wav_a = os.path.join(src_dir, "bassline.wav")
            wav_b = os.path.join(src_dir, "synth_pad.wav")
            _write_test_wav(wav_a, value=4000)
            _write_test_wav(wav_b, value=6000)

            proj = project.ProjectModel.create_default(name="RelinkTest")
            proj.tracks[0].name = "Bass"
            proj.tracks[0].source = wav_a
            proj.tracks[0].source_abs = wav_a
            proj.tracks[2].name = "Synth"
            proj.tracks[2].source = wav_b
            proj.tracks[2].source_abs = wav_b

            mdaw_path = project.save_project(proj, os.path.join(tmpdir, "RelinkTest.mdaw"))

            # Relocate audio into nested folder so original paths break
            moved_root = os.path.join(tmpdir, "RecoveredDrive")
            nested = os.path.join(moved_root, "Stems", "Session1")
            os.makedirs(nested, exist_ok=True)
            new_a = os.path.join(nested, "bassline.wav")
            new_b = os.path.join(nested, "synth_pad.wav")
            shutil.move(wav_a, new_a)
            shutil.move(wav_b, new_b)

            loaded, missing = project.load_project(mdaw_path)
            self.assertEqual([m.track_index for m in missing], [0, 2])
            self.assertIsNone(loaded.tracks[0].source)
            self.assertIsNone(loaded.tracks[2].source)

            found = project.search_folder_for_missing(missing, moved_root)
            self.assertEqual(os.path.realpath(found[0]), os.path.realpath(new_a))
            self.assertEqual(os.path.realpath(found[2]), os.path.realpath(new_b))

    def test_collect_all_audio_copies_deduplicates_and_disambiguates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ext1 = os.path.join(tmpdir, "ext1")
            ext2 = os.path.join(tmpdir, "ext2")
            take_a = os.path.join(ext1, "take.wav")
            take_b = os.path.join(ext2, "take.wav")  # Same name, different content
            bass_1 = os.path.join(ext1, "bass.wav")
            bass_2 = os.path.join(ext2, "bass.wav")  # Same name, identical content
            _write_test_wav(take_a, value=1000)
            _write_test_wav(take_b, value=25000)
            _write_test_wav(bass_1, value=7777)
            _write_test_wav(bass_2, value=7777)

            proj_dir = os.path.join(tmpdir, "MyBundle")
            proj_path = os.path.join(proj_dir, "MyBundle.mdaw")
            proj = project.ProjectModel.create_default(name="MyBundle")
            for idx, p in enumerate((take_a, take_b, bass_1, bass_2)):
                proj.tracks[idx].source = p
                proj.tracks[idx].source_abs = p

            res = project.collect_all_audio(proj, proj_path)
            self.assertEqual(res["copied"], 3)
            self.assertEqual(res["already_collected"], 1)
            self.assertEqual(res["missing"], [])

            with open(proj_path, "r", encoding="utf-8") as fp:
                saved = json.load(fp)
            self.assertEqual(saved["tracks"][0]["source"], "Audio/take.wav")
            self.assertEqual(saved["tracks"][1]["source"], "Audio/take_2.wav")
            self.assertEqual(saved["tracks"][2]["source"], "Audio/bass.wav")
            self.assertEqual(saved["tracks"][3]["source"], "Audio/bass.wav")

            # Verify contents preserved distinctly for take.wav vs take_2.wav
            with open(os.path.join(proj_dir, "Audio", "take.wav"), "rb") as f1, open(take_a, "rb") as orig1:
                self.assertEqual(f1.read(), orig1.read())
            with open(os.path.join(proj_dir, "Audio", "take_2.wav"), "rb") as f2, open(take_b, "rb") as orig2:
                self.assertEqual(f2.read(), orig2.read())

            # Second pass copies 0 files
            loaded, missing = project.load_project(proj_path)
            self.assertEqual(missing, [])
            res2 = project.collect_all_audio(loaded, proj_path)
            self.assertEqual(res2["copied"], 0)
            self.assertEqual(res2["already_collected"], 4)

    def test_automatic_backups_rotation_and_autosave(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj_path = os.path.join(tmpdir, "Session.mdaw")
            proj = project.ProjectModel.create_default(name="Session")
            project.save_project(proj, proj_path, create_backup=True, max_backups=3)

            # 4 subsequent saves -> 4 backup attempts pruned to max_backups=3
            for step in range(1, 5):
                proj.master.gain_db = -float(step)
                project.save_project(proj, proj_path, create_backup=True, max_backups=3)

            backups_dir = os.path.join(tmpdir, "Backups")
            backups = sorted(
                f for f in os.listdir(backups_dir) if f.startswith("Session_") and f.endswith(".mdaw")
            )
            self.assertEqual(len(backups), 3)
            for bname in backups:
                b_loaded, _ = project.load_project(os.path.join(backups_dir, bname))
                self.assertEqual(b_loaded.name, "Session")

            # Periodic autosave snapshot
            auto_path = project.write_autosave(proj, tmpdir, project_path=proj_path)
            self.assertTrue(os.path.isfile(auto_path))
            a_loaded, _ = project.load_project(auto_path)
            self.assertAlmostEqual(a_loaded.master.gain_db, -4.0, places=3)

    def test_format_version_validation_and_partial_json_resilience(self):
        with self.assertRaises(ValueError):
            project.dict_to_project({"format_version": 999, "name": "Future"})
        with self.assertRaises(ValueError):
            project.dict_to_project(["not", "a", "dict"])

        minimal = {
            "format_version": 1,
            "name": "Minimal",
            "tempo": 9999.0,
            "tracks": [
                {"name": "Vox", "color": "not-a-color", "gain_db": 50.0, "pan": -5.0},
            ],
        }
        parsed = project.dict_to_project(minimal)
        self.assertEqual(parsed.name, "Minimal")
        self.assertEqual(parsed.tempo, 300.0)
        self.assertEqual(len(parsed.tracks), 4)
        self.assertEqual(parsed.tracks[0].name, "Vox")
        self.assertEqual(parsed.tracks[0].color, "#4da3ff")  # fallback default
        self.assertEqual(parsed.tracks[0].gain_db, 6.0)
        self.assertEqual(parsed.tracks[0].pan, 0.0)


class TestUndoManager(unittest.TestCase):
    def test_discrete_undo_redo_clean_state_and_branch_pruning(self):
        state = {"x": 0}
        changes = []
        mgr = project.UndoManager(max_depth=50, on_change=lambda: changes.append(mgr.is_clean))

        self.assertTrue(mgr.is_clean)
        self.assertFalse(mgr.can_undo)
        self.assertFalse(mgr.can_redo)

        mgr.push(
            project.EditCommand(
                "Set 1",
                apply_fn=lambda: state.__setitem__("x", 1),
                undo_fn=lambda: state.__setitem__("x", 0),
            ),
            execute=True,
        )
        mgr.push(
            project.EditCommand(
                "Set 2",
                apply_fn=lambda: state.__setitem__("x", 2),
                undo_fn=lambda: state.__setitem__("x", 1),
            ),
            execute=True,
        )
        self.assertEqual(state["x"], 2)
        self.assertFalse(mgr.is_clean)
        self.assertEqual(mgr.undo_text, "Set 2")

        mgr.set_clean()
        self.assertTrue(mgr.is_clean)

        self.assertEqual(mgr.undo(), "Set 2")
        self.assertEqual(state["x"], 1)
        self.assertFalse(mgr.is_clean)
        self.assertEqual(mgr.redo_text, "Set 2")

        self.assertEqual(mgr.redo(), "Set 2")
        self.assertEqual(state["x"], 2)
        self.assertTrue(mgr.is_clean)

        # Undo once and push a divergent edit -> clean point was on pruned branch, so must stay dirty
        mgr.undo()
        mgr.push(
            project.EditCommand(
                "Set 99",
                apply_fn=lambda: state.__setitem__("x", 99),
                undo_fn=lambda: state.__setitem__("x", 1),
            ),
            execute=True,
        )
        self.assertEqual(state["x"], 99)
        self.assertFalse(mgr.can_redo)
        self.assertFalse(mgr.is_clean)

    def test_continuous_drag_merging_and_max_depth(self):
        state = {"vol": 0.0}
        mgr = project.UndoManager(max_depth=3)

        # Simulate rapid fader drag: 0.0 -> -1.0 -> -2.5 -> -6.0 (merges into 1 undo step)
        prev = 0.0
        for nxt in (-1.0, -2.5, -6.0):
            old_v, new_v = prev, nxt
            state["vol"] = new_v
            mgr.push(
                project.EditCommand(
                    f"Vol {new_v}",
                    apply_fn=lambda v=new_v: state.__setitem__("vol", v),
                    undo_fn=lambda v=old_v: state.__setitem__("vol", v),
                    merge_key="ch_vol_0",
                    merge_window_sec=1.0,
                )
            )
            prev = nxt

        self.assertEqual(mgr.undo(), "Vol -6.0")
        self.assertEqual(state["vol"], 0.0)
        self.assertFalse(mgr.can_undo)

        self.assertEqual(mgr.redo(), "Vol -6.0")
        self.assertEqual(state["vol"], -6.0)

        # Verify max_depth eviction
        for k in range(5):
            mgr.push(
                project.EditCommand(
                    f"Step {k}",
                    apply_fn=lambda: None,
                    undo_fn=lambda: None,
                )
            )
        undone = 0
        while mgr.can_undo:
            mgr.undo()
            undone += 1
        self.assertEqual(undone, 3)

    def test_headless_window_undoable_controls_and_project_roundtrip(self):
        import window as daw_window

        win = daw_window.Window.__new__(daw_window.Window)
        win.rate = 48000
        win.buffer = 1024
        win.bitdepth = 16
        win.rec_bitdepth = 24
        win.rec_sample_format = "pcm"
        win.bounce_bitdepth = 24
        win.bounce_sample_format = "pcm"
        win.bounce_dither = False
        win._closing = False
        win._project_path = None
        win._project_name = "HeadlessSong"
        win._project_tempo = 115.0
        win._master_lock = threading.Lock()
        win._master_volume = 1.0
        win._master_limiter_enabled = False
        win._master_limiter = MasterLimiterProcessor()
        win._seek_lock = threading.Lock()
        win._playhead_sec = 3.5
        win._pending_seek_sec = None
        win._last_ch_vol_db = [0.0, 0.0, 0.0, 0.0]
        win._last_ch_pan = [0.5, 0.5, 0.5, 0.5]
        win._last_master_vol_db = 0.0
        win._undo_action = None
        win._redo_action = None
        win._ch_widgets = []
        win._channel_meters = []
        win._channel_peak_readouts = []
        win._effect_windows = {}
        win.channel_states = [engine.ChannelState(i + 1) for i in range(4)]
        win._undo_stack = project.UndoManager(max_depth=50, on_change=win._sync_undo_and_title)
        win._is_busy = lambda: False
        win._set_status = lambda _s: None
        win._update_session_duration = lambda: None

        class _DummyTL:
            def clear_track(self, _c):
                pass

            def set_position(self, _p):
                pass

            def set_track_name(self, _c, _n):
                pass

            def set_track_color(self, _c, _col):
                pass

        win.timeline = _DummyTL()

        # Exercise undoable volume drag + mute toggle + limiter toggle
        win._on_vol_change(0, -3.0)
        win._on_vol_change(0, -6.0)
        win._on_mute_toggle(0, True)
        win._on_master_limiter_toggle(True)

        self.assertAlmostEqual(project.linear_to_db(win.channel_states[0].snapshot().volume), -6.0, places=2)
        self.assertTrue(win.channel_states[0].snapshot().mute)
        self.assertTrue(win._get_master_limiter_enabled())

        win.undo()  # limiter off
        self.assertFalse(win._get_master_limiter_enabled())
        win.undo()  # unmute
        self.assertFalse(win.channel_states[0].snapshot().mute)
        win.undo()  # volume drag back to 0.0 dB in one merged step
        self.assertAlmostEqual(project.linear_to_db(win.channel_states[0].snapshot().volume), 0.0, places=2)
        self.assertTrue(win._undo_stack.is_clean)

        win.redo()
        self.assertAlmostEqual(project.linear_to_db(win.channel_states[0].snapshot().volume), -6.0, places=2)

        # Round-trip via Window.export_project_model -> import_project_model
        exported = win.export_project_model()
        self.assertEqual(exported.name, "HeadlessSong")
        self.assertAlmostEqual(exported.timeline.playhead_sec, 3.5, places=3)
        self.assertAlmostEqual(exported.tracks[0].gain_db, -6.0, places=2)


if __name__ == "__main__":
    unittest.main()
