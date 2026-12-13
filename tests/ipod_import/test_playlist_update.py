import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from crate_music_importer.ipod_import.manifest import ManagedPaths, load_manifest, new_manifest, save_manifest, set_album, set_playlist, upsert_recording
from crate_music_importer.ipod_import.music import MusicAutomationError
from crate_music_importer.ipod_import.spotify import _finalize_source
from crate_music_importer.ipod_import.playlist_update import apply_playlist_update, build_playlist_update_preview, refresh_playlist_covers, resume_playlist_update, save_pending_update, saved_playlists


URL = "https://open.spotify.com/playlist/37i9dQZF1DXTESTFIXTURE1"


def track(spotify_id, title=None):
	return {"sp_id": spotify_id, "title": title or spotify_id, "artists": "Artist", "album": "Album", "duration_ms": 180000}


class PlaylistUpdateTests(unittest.TestCase):
	def fixture(self, ids=("a", "b")):
		root = Path(self.directory.name)
		paths = ManagedPaths(root)
		manifest = new_manifest(paths)
		items = []
		music = []
		for position, spotify_id in enumerate(ids, start=1):
			key, recording = upsert_recording(manifest, track(spotify_id))
			persistent_id = f"PID-{spotify_id.upper()}"
			recording["music_binding"] = {"persistent_id": persistent_id}
			items.append({"position": position, "recording_id": key, "spotify_id": spotify_id, "status": "reused_music"})
			music.append({"title": spotify_id, "artist": "Artist", "album": "Album", "duration_s": 180, "persistent_id": persistent_id, "database_id": str(position), "location": f"/Music/{spotify_id}.m4a", "comment": ""})
		playlist = set_playlist(manifest, {"id": "saved", "name": "Saved", "url": URL, "cover_url": "https://example.test/saved.jpg", "complete": True, "total_count": len(items)}, items)
		playlist["music_playlist_persistent_id"] = "PLAYLIST-PID"
		return paths, manifest, music

	def setUp(self):
		self.directory = tempfile.TemporaryDirectory()

	def tearDown(self):
		self.directory.cleanup()

	def preview(self, manifest, music, current_ids, **values):
		music_membership = values.pop("music_membership", [
			str((manifest["recordings"][item["recording_id"]].get("music_binding") or {}).get("persistent_id") or "")
			for item in sorted(manifest["playlists"]["saved"].get("items") or [], key=lambda item: int(item.get("position") or 0))
		])
		current = {"id": "saved", "name": "Saved", "url": URL, "tracks": [track(value) for value in current_ids], "total_count": len(current_ids), "complete": True}
		current.update(values)
		return build_playlist_update_preview(
			current,
			music,
			manifest,
			ManagedPaths(Path(self.directory.name)),
			status_checker=lambda _name, pid: ("FOUND", pid),
			membership_reader=lambda _name, _pid: music_membership,
		)

	def test_lists_saved_playlists_with_count_and_link(self):
		_paths, manifest, _music = self.fixture(("a", "a", "b"))
		self.assertEqual(saved_playlists(manifest)[0]["track_count"], 3)
		self.assertEqual(saved_playlists(manifest)[0]["spotify_url"], URL)
		self.assertEqual(saved_playlists(manifest)[0]["cover_url"], "https://example.test/saved.jpg")

	def test_resume_retains_confirmed_plan_and_refreshes_downloaded_and_chosen_additions(self):
		paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("b", "c", "d", "c"))
		pending = save_pending_update(preview, paths)
		items = pending["addition_items"]
		c = preview.manifest["recordings"][items[0]["recording_id"]]
		file = paths.root / "tracks/c.mp3"
		file.parent.mkdir(parents=True)
		file.write_bytes(b"audio")
		c["managed_file"] = {"relative_path": "tracks/c.mp3", "managed_by_crate": True}
		d = preview.manifest["recordings"][items[1]["recording_id"]]
		d["youtube"] = {"url": "https://www.youtube.com/watch?v=chosen", "selected_by": "manual_candidate"}
		items[1]["status"] = "failed"
		current = {"id": "saved", "url": URL, "tracks": [track(value) for value in ("b", "c", "d", "c")], "total_count": 4, "complete": True}
		with patch("crate_music_importer.ipod_import.pipeline.managed_duration_is_valid", return_value=True):
			resumed, plan = resume_playlist_update(current, music, preview.manifest, paths, pending["confirmation_token"])
		self.assertEqual([item["status"] for item in plan["addition_items"]], ["managed_existing", "ready_to_download", "managed_existing"])
		for field in ("confirmation_token", "created_at", "spotify_snapshot", "removals", "reorders", "music_baseline", "saved_items"):
			self.assertEqual(plan[field], pending[field])
		self.assertEqual(resumed["playlists"]["saved"]["items"], manifest["playlists"]["saved"]["items"])
		self.assertEqual(resumed["recordings"][items[0]["recording_id"]]["pending_playlist_memberships"]["saved"], [3, 5])
		self.assertNotIn("saved", resumed["recordings"][items[0]["recording_id"]]["playlist_memberships"])
		self.assertEqual(d["youtube"], resumed["recordings"][items[1]["recording_id"]]["youtube"])

	def test_resume_blocks_changed_order_duplicates_incomplete_data_and_wrong_confirmation(self):
		paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("b", "b", "c"))
		pending = save_pending_update(preview, paths)
		current = {"id": "saved", "url": URL, "tracks": [track(value) for value in ("b", "b", "c")], "total_count": 3, "complete": True}
		cases = [
			(dict(current, tracks=[track(value) for value in ("b", "c", "b")]), pending["confirmation_token"]),
			(dict(current, total_count=4), pending["confirmation_token"]),
			(dict(current, complete=False), pending["confirmation_token"]),
			(dict(current, url=URL + "changed"), pending["confirmation_token"]),
			(current, None), (current, "wrong"),
		]
		before = paths.manifest.read_bytes()
		for source, token in cases:
			with self.subTest(source=source, token=token), self.assertRaises(ValueError):
				resume_playlist_update(source, music, preview.manifest, paths, token)
		self.assertEqual(before, paths.manifest.read_bytes())

	def test_resume_does_not_replan_a_partial_music_checkpoint(self):
		paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("b", "c"))
		pending = save_pending_update(preview, paths)
		pending["music_checkpoint"] = {"baseline": ["PID-A", "PID-B"], "survivors": [], "append_ids": ["PID-B", "PID-C"], "final": ["PID-B", "PID-C"]}
		current = {"id": "saved", "url": URL, "tracks": [track("b"), track("c")], "total_count": 2, "complete": True}
		with patch("crate_music_importer.ipod_import.pipeline.build_preview", side_effect=AssertionError("must retain checkpoint")):
			resumed, plan = resume_playlist_update(current, music, preview.manifest, paths, pending["confirmation_token"])
		self.assertEqual(plan, pending)
		self.assertIsNot(resumed, preview.manifest)

	def test_retry_after_membership_apply_preserves_original_occurrences_and_avoids_duplicate_edits(self):
		paths, manifest, music = self.fixture(("a", "b", "c"))
		preview = self.preview(manifest, music, ("c", "b", "c"))
		save_pending_update(preview, paths)
		membership = ["PID-A", "PID-B", "PID-C"]
		edits = []
		def editor(_name, _pid, expected, removals, additions):
			self.assertEqual(expected, membership)
			edits.append((removals, additions))
			membership[:] = [value for index, value in enumerate(expected) if index not in removals] + additions
			return list(membership)
		kwargs = dict(exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None), cache_updater=lambda _track: None, cache_remover=lambda _ids: 0, membership_reader=lambda *_args: list(membership), membership_editor=editor, status_checker=lambda _name, pid: ("FOUND", pid))
		with patch("crate_music_importer.ipod_import.playlist_update.write_playlist_m3u8", side_effect=OSError("write interrupted")), self.assertRaises(OSError):
			apply_playlist_update(preview.manifest, "saved", paths, music, **kwargs)
		interrupted = load_manifest(paths)
		self.assertEqual([item["spotify_id"] for item in interrupted["playlists"]["saved"]["items"]], ["c", "b", "c"])
		current = {"id": "saved", "url": URL, "tracks": [track(value) for value in ("c", "b", "c")], "total_count": 3, "complete": True}
		resumed, _pending = resume_playlist_update(current, music, interrupted, paths, preview.confirmation_token())
		apply_playlist_update(resumed, "saved", paths, music, **kwargs)
		self.assertEqual(len(edits), 1)
		self.assertEqual(membership, ["PID-C", "PID-B", "PID-C"])
		self.assertEqual([item["spotify_id"] for item in resumed["playlists"]["saved"]["items"]], ["c", "b", "c"])
		self.assertNotIn("pending_update", load_manifest(paths)["playlists"]["saved"])

	def test_refreshes_changed_playlist_covers_and_preserves_failed_fetches(self):
		_paths, manifest, _music = self.fixture()
		manifest["playlists"]["saved"].pop("cover_url")
		manifest["playlists"]["cached"] = {
			"name": "Cached",
			"spotify_url": "https://open.spotify.com/playlist/37i9dQZF1DXCACHEDFIXTURE",
			"cover_url": "https://example.test/cached.jpg",
			"items": [],
		}
		seen = []
		updated = refresh_playlist_covers(
			manifest,
			lambda url: seen.append(url) or ("https://example.test/backfilled.jpg" if url == URL else None),
		)
		self.assertEqual(updated, {"saved": (URL, "https://example.test/backfilled.jpg")})
		self.assertEqual(set(seen), {URL, manifest["playlists"]["cached"]["spotify_url"]})
		self.assertEqual(manifest["playlists"]["saved"]["cover_url"], "https://example.test/backfilled.jpg")
		self.assertEqual(manifest["playlists"]["cached"]["cover_url"], "https://example.test/cached.jpg")
		self.assertEqual(refresh_playlist_covers(manifest, lambda _url: "https://example.test/new.jpg"), {
			"saved": (URL, "https://example.test/new.jpg"),
			"cached": (manifest["playlists"]["cached"]["spotify_url"], "https://example.test/new.jpg"),
		})

	def test_first_update_backfills_and_detects_reorder_only_change(self):
		_paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("b", "a"))
		self.assertTrue(preview.baseline_backfilled)
		self.assertEqual(preview.state, "ready")
		self.assertEqual(preview.additions, [])
		self.assertEqual(preview.removals, [])
		self.assertEqual(
			[(row["spotify_id"], row["from_position"], row["to_position"]) for row in preview.reorders],
			[("b", 2, 1), ("a", 1, 2)],
		)
		self.assertEqual(preview.music_changes, [])

	def test_occurrence_diff_detects_duplicate_addition_and_removal(self):
		_paths, manifest, music = self.fixture(("a", "b"))
		added = self.preview(manifest, music, ("a", "a", "b"))
		self.assertEqual([row["spotify_id"] for row in added.additions], ["a"])
		removed = self.preview(manifest, music, ("b",))
		self.assertEqual([row["spotify_id"] for row in removed.removals], ["a"])

	def test_duplicate_occurrences_reorder_and_persist_in_spotify_order(self):
		paths, manifest, music = self.fixture(("a", "b", "a"))
		preview = self.preview(manifest, music, ("a", "a", "b"))
		self.assertEqual(preview.additions, [])
		self.assertEqual(preview.removals, [])
		self.assertEqual([(row["spotify_id"], row["from_position"], row["to_position"]) for row in preview.reorders], [("a", 3, 2), ("b", 2, 3)])
		save_pending_update(preview, paths)
		calls = []
		def editor(_name, _pid, expected, removals, additions):
			calls.append((expected, removals, additions))
			return [value for index, value in enumerate(expected) if index not in set(removals)] + additions
		result = apply_playlist_update(
			preview.manifest,
			"saved",
			paths,
			music,
			exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			cache_updater=lambda _track: None,
			cache_remover=lambda _ids: 0,
			membership_reader=lambda _name, _pid: ["PID-A", "PID-B", "PID-A"],
			membership_editor=editor,
			music_deleter=lambda *_args: False,
			status_checker=lambda _name, pid: ("FOUND", pid),
		)
		self.assertEqual(calls, [(["PID-A", "PID-B", "PID-A"], [1, 2], ["PID-A", "PID-B"])])
		self.assertEqual(result["reorders"], 2)
		playlist = preview.manifest["playlists"]["saved"]
		self.assertEqual([item["spotify_id"] for item in playlist["items"]], ["a", "a", "b"])
		self.assertEqual([row["saved_position"] for row in playlist["spotify_occurrence_snapshot"]], [1, 2, 3])

	def test_addition_snapshot_records_its_saved_position_for_future_updates(self):
		_paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("a", "b", "c"))
		addition = preview.addition_items[0]
		snapshot = preview.spotify_snapshot[2]
		self.assertEqual(snapshot["recording_id"], addition["recording_id"])
		self.assertEqual(snapshot["saved_position"], addition["position"])

	def test_partial_legacy_baseline_blocks_exact_sync(self):
		_paths, manifest, music = self.fixture(("a", "b"))
		item = manifest["playlists"]["saved"]["items"][1]
		item.pop("spotify_id")
		for occurrence in manifest["recordings"][item["recording_id"]]["source_occurrences"]:
			occurrence["spotify_id"] = None
		preview = self.preview(manifest, music, ("a",))
		self.assertEqual(preview.state, "incomplete_baseline")
		self.assertTrue(preview.to_dict()["blocked"])
		self.assertEqual(preview.removals, [])
		self.assertIn("exact full-playlist sync", preview.warning)

	def test_legacy_item_recovers_unique_spotify_id_for_exact_sync(self):
		_paths, manifest, music = self.fixture(("a", "b"))
		manifest["playlists"]["saved"]["items"][1].pop("spotify_id")
		preview = self.preview(manifest, music, ("a", "b"))
		self.assertTrue(preview.baseline_backfilled)
		self.assertEqual(preview.state, "up_to_date")
		self.assertEqual([row["spotify_id"] for row in preview.spotify_snapshot], ["a", "b"])

	def test_music_only_discrepancy_is_previewed_and_queueable(self):
		_paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("a", "b"), music_membership=["PID-B", "MANUAL", "PID-A"])
		self.assertEqual(preview.additions, [])
		self.assertEqual(preview.removals, [])
		self.assertEqual(preview.reorders, [])
		self.assertEqual(preview.state, "ready")
		self.assertEqual([row["kind"] for row in preview.music_changes], ["reorder", "reorder", "remove"])

	def test_unverified_spotify_rows_never_propose_removals(self):
		_paths, manifest, music = self.fixture()
		for rows in ([], [track("a")]):
			current = _finalize_source([{"name": "Saved", "tracks": rows}], [], "playlist", "saved", URL)
			preview = self.preview(manifest, music, [], **current.to_dict())
			self.assertEqual(preview.state, "incomplete_data")
			self.assertEqual(preview.removals, [])
		self.assertEqual(self.preview(manifest, music, [], tracks=None).state, "incomplete_data")

	def test_incomplete_fetch_blocks_even_when_spotify_reports_more(self):
		_paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("a",), total_count=2)
		self.assertEqual(preview.state, "incomplete_data")
		self.assertTrue(preview.to_dict()["blocked"])

	def test_missing_music_playlist_and_collision_are_blocked(self):
		paths, manifest, music = self.fixture(("a",))
		manifest["playlists"]["saved"]["music_playlist_persistent_id"] = None
		missing = build_playlist_update_preview({"id": "saved", "name": "Saved", "url": URL, "tracks": [track("a")], "total_count": 1, "complete": True}, music, manifest, paths, status_checker=lambda _name, pid: ("FOUND", pid))
		self.assertEqual(missing.state, "missing_music_playlist")
		manifest["playlists"]["saved"]["music_playlist_persistent_id"] = "PID"
		collision = build_playlist_update_preview({"id": "saved", "name": "Saved", "url": URL, "tracks": [track("a")], "total_count": 1, "complete": True}, music, manifest, paths, status_checker=lambda _name, _pid: ("COLLISION", "OTHER"))
		self.assertEqual(collision.state, "playlist_collision")

	def test_removal_reference_count_selects_unlink_or_permanent_delete(self):
		paths, manifest, music = self.fixture(("a", "b", "c"))
		items = manifest["playlists"]["saved"]["items"]
		by_spotify = {item["spotify_id"]: item["recording_id"] for item in items}
		manifest["recordings"][by_spotify["a"]]["playlist_memberships"]["other"] = [1]
		manifest["playlists"]["other"] = {"name": "Other", "items": [{"position": 1, "recording_id": by_spotify["a"], "spotify_id": "a"}]}
		set_album(manifest, {"id": "album", "name": "Album", "url": "url", "complete": True, "total_count": 1}, [{"position": 1, "recording_id": by_spotify["b"], "spotify_id": "b"}])
		c = manifest["recordings"][by_spotify["c"]]
		c["managed_file"] = {"relative_path": "tracks/c.mp3", "managed_by_crate": True, "metadata_profile": "playlist", "audio_sha256": "audio-c"}
		preview = self.preview(manifest, music, ())
		self.assertEqual({row["spotify_id"]: row["action"] for row in preview.removals}, {"a": "unlink", "b": "unlink", "c": "delete"})

	def test_apply_removes_manual_entries_and_exactly_matches_spotify(self):
		paths, manifest, music = self.fixture(("a", "b"))
		b_item = manifest["playlists"]["saved"]["items"][1]
		b = manifest["recordings"][b_item["recording_id"]]
		managed_path = paths.root / "tracks/b.mp3"
		managed_path.parent.mkdir(parents=True)
		managed_path.write_bytes(b"mp3")
		b["managed_file"] = {"relative_path": "tracks/b.mp3", "managed_by_crate": True, "metadata_profile": "playlist", "audio_sha256": "audio-b"}
		next(row for row in music if row["persistent_id"] == "PID-B")["location"] = str(managed_path)
		music.append({"title": "c", "artist": "Artist", "album": "Album", "duration_s": 180, "persistent_id": "PID-C", "database_id": "3", "location": "/Music/c.m4a", "comment": ""})
		preview = self.preview(manifest, music, ("a", "c"), music_membership=["MANUAL-1", "PID-A", "PID-B", "MANUAL-2"])
		self.assertEqual([row["kind"] for row in preview.music_changes], ["reorder", "reorder", "remove", "remove"])
		self.assertEqual({row["persistent_id"] for row in preview.music_changes if row["kind"] == "remove"}, {"MANUAL-1", "MANUAL-2"})
		save_pending_update(preview, paths)
		membership_calls = []
		def editor(_name, _pid, expected, removals, additions):
			membership_calls.append((expected, removals, additions))
			return [value for index, value in enumerate(expected) if index not in set(removals)] + additions
		deleted = []
		def delete_music(pid, managed_file):
			deleted.append((pid, managed_file))
			music[:] = [track for track in music if track["persistent_id"] != pid]
			return True
		result = apply_playlist_update(
			preview.manifest,
			"saved",
			paths,
			music,
			exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			cache_updater=lambda _track: None,
			cache_remover=lambda ids: len(ids),
			membership_reader=lambda _name, _pid: ["MANUAL-1", "PID-A", "PID-B", "MANUAL-2"],
			membership_editor=editor,
			music_deleter=delete_music,
			status_checker=lambda _name, pid: ("FOUND", pid),
			audio_hasher=lambda _path: "audio-b",
		)
		self.assertEqual(membership_calls[0], (["MANUAL-1", "PID-A", "PID-B", "MANUAL-2"], [0, 1, 2, 3], ["PID-A", "PID-C"]))
		self.assertEqual(result["additions"], 1)
		self.assertEqual(result["removals"], 1)
		self.assertEqual(len(deleted), 1)
		self.assertFalse(managed_path.exists())
		self.assertNotIn(b_item["recording_id"], preview.manifest["recordings"])
		self.assertEqual([item["spotify_id"] for item in preview.manifest["playlists"]["saved"]["items"]], ["a", "c"])

	def test_apply_combines_reorder_and_addition_in_exact_spotify_order(self):
		paths, manifest, music = self.fixture(("a", "b"))
		music.append({"title": "c", "artist": "Artist", "album": "Album", "duration_s": 180, "persistent_id": "PID-C", "database_id": "3", "location": "/Music/c.m4a", "comment": ""})
		preview = self.preview(manifest, music, ("b", "c", "a"), music_membership=["MANUAL-1", "PID-A", "MANUAL-2", "PID-B", "MANUAL-3"])
		save_pending_update(preview, paths)
		membership_calls = []
		def editor(_name, _pid, expected, removals, additions):
			membership_calls.append((expected, removals, additions))
			return [value for index, value in enumerate(expected) if index not in set(removals)] + additions
		result = apply_playlist_update(
			preview.manifest,
			"saved",
			paths,
			music,
			exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			cache_updater=lambda _track: None,
			cache_remover=lambda _ids: 0,
			membership_reader=lambda _name, _pid: ["MANUAL-1", "PID-A", "MANUAL-2", "PID-B", "MANUAL-3"],
			membership_editor=editor,
			music_deleter=lambda *_args: False,
			status_checker=lambda _name, pid: ("FOUND", pid),
		)
		self.assertEqual(membership_calls, [(
			["MANUAL-1", "PID-A", "MANUAL-2", "PID-B", "MANUAL-3"],
			[0, 1, 2, 3, 4],
			["PID-B", "PID-C", "PID-A"],
		)])
		self.assertEqual(result["additions"], 1)
		playlist = preview.manifest["playlists"]["saved"]
		self.assertEqual([item["spotify_id"] for item in playlist["items"]], ["b", "c", "a"])
		self.assertEqual([item["position"] for item in playlist["items"]], [1, 2, 3])
		self.assertEqual([item["saved_position"] for item in playlist["spotify_occurrence_snapshot"]], [1, 2, 3])

	def test_reorder_combined_with_addition_and_removal_fully_syncs(self):
		paths, manifest, music = self.fixture(("a", "b", "d"))
		music.append({"title": "c", "artist": "Artist", "album": "Album", "duration_s": 180, "persistent_id": "PID-C", "database_id": "4", "location": "/Music/c.m4a", "comment": ""})
		preview = self.preview(manifest, music, ("d", "c", "a"))
		self.assertEqual([row["spotify_id"] for row in preview.additions], ["c"])
		self.assertEqual([row["spotify_id"] for row in preview.removals], ["b"])
		self.assertEqual([(row["spotify_id"], row["to_position"]) for row in preview.reorders], [("d", 1), ("a", 3)])
		save_pending_update(preview, paths)
		calls = []
		def editor(_name, _pid, expected, removals, additions):
			calls.append((expected, removals, additions))
			return [value for index, value in enumerate(expected) if index not in set(removals)] + additions
		result = apply_playlist_update(
			preview.manifest,
			"saved",
			paths,
			music,
			exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			cache_updater=lambda _track: None,
			cache_remover=lambda _ids: 0,
			membership_reader=lambda _name, _pid: ["PID-A", "PID-B", "PID-D"],
			membership_editor=editor,
			music_deleter=lambda *_args: False,
			status_checker=lambda _name, pid: ("FOUND", pid),
		)
		self.assertEqual(calls, [(["PID-A", "PID-B", "PID-D"], [0, 1, 2], ["PID-D", "PID-C", "PID-A"])])
		self.assertEqual(result["additions"], 1)
		self.assertEqual(result["removals"], 1)
		self.assertEqual(result["reorders"], 2)
		playlist = preview.manifest["playlists"]["saved"]
		self.assertEqual([item["spotify_id"] for item in playlist["items"]], ["d", "c", "a"])
		self.assertEqual([row["spotify_id"] for row in playlist["spotify_occurrence_snapshot"]], ["d", "c", "a"])

	def test_retry_recovers_import_that_succeeded_before_process_crash(self):
		paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("a", "b", "c"))
		pending = save_pending_update(preview, paths)
		addition = pending["addition_items"][0]
		recording = preview.manifest["recordings"][addition["recording_id"]]
		managed_path = paths.root / "tracks/c.mp3"
		managed_path.parent.mkdir(parents=True)
		managed_path.write_bytes(b"verified managed audio")
		recording["managed_file"] = {
			"relative_path": "tracks/c.mp3", "managed_by_crate": True,
			"audio_sha256": "audio-proof", "duration_ms": 180000,
		}
		save_manifest(paths, preview.manifest)
		calls = []
		def crash_after_import(path):
			calls.append(path)
			music.append({
				"title": "c", "artist": "Artist", "album": "Album", "duration_s": 180,
				"persistent_id": "PID-C", "database_id": "3", "location": str(managed_path), "comment": "",
			})
			raise RuntimeError("simulated process crash after Music accepted the file")
		kwargs = dict(
			exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			cache_updater=lambda _track: None, cache_remover=lambda _ids: 0,
			membership_reader=lambda *_args: ["PID-A", "PID-B"],
			membership_editor=lambda _name, _pid, expected, removals, additions: [value for i, value in enumerate(expected) if i not in set(removals)] + additions,
			status_checker=lambda _name, pid: ("FOUND", pid),
		)
		with patch("crate_music_importer.ipod_import.playlist_update.audio_sha256", return_value="audio-proof"), \
			patch("crate_music_importer.ipod_import.playlist_update.import_managed_file", side_effect=crash_after_import), \
			self.assertRaisesRegex(RuntimeError, "simulated process crash"):
			apply_playlist_update(preview.manifest, "saved", paths, music, **kwargs)
		resumed = load_manifest(paths)
		self.assertTrue(resumed["recordings"][addition["recording_id"]].get("music_import_pending"))
		with patch("crate_music_importer.ipod_import.playlist_update.audio_sha256", return_value="audio-proof"), \
			patch("crate_music_importer.ipod_import.playlist_update.import_managed_file", side_effect=AssertionError("must not duplicate when fresh Music index lacks the pending import")), \
			self.assertRaisesRegex(MusicAutomationError, "Refresh Library Health"):
			apply_playlist_update(resumed, "saved", paths, music[:2], **kwargs)
		with patch("crate_music_importer.ipod_import.playlist_update.audio_sha256", return_value="audio-proof"), \
			patch("crate_music_importer.ipod_import.playlist_update.import_managed_file", side_effect=AssertionError("must recover exact imported file")):
			apply_playlist_update(resumed, "saved", paths, list(music), **kwargs)
		self.assertEqual(len(calls), 1)
		self.assertEqual(resumed["recordings"][addition["recording_id"]]["music_binding"]["persistent_id"], "PID-C")
		self.assertNotIn("music_import_pending", resumed["recordings"][addition["recording_id"]])

	def test_delete_retries_after_each_irreversible_boundary(self):
		from crate_music_importer.ipod_import.playlist_update import _safe_delete_file
		for boundary in ("music", "cache", "file", "recording_persistence"):
			with self.subTest(boundary=boundary):
				paths, manifest, music = self.fixture(("a", "b"))
				b_item = manifest["playlists"]["saved"]["items"][1]
				b_id = b_item["recording_id"]
				managed_path = paths.root / "tracks/b.mp3"
				managed_path.parent.mkdir(parents=True, exist_ok=True)
				managed_path.write_bytes(b"verified managed audio")
				manifest["recordings"][b_id]["managed_file"] = {
					"relative_path": "tracks/b.mp3", "managed_by_crate": True,
					"metadata_profile": "playlist", "audio_sha256": "audio-proof",
				}
				music[1]["location"] = str(managed_path)
				preview = self.preview(manifest, music, ("a",))
				save_pending_update(preview, paths)
				manifest = preview.manifest
				membership = ["PID-A", "PID-B"]
				def editor(_name, _pid, expected, removals, additions):
					result = [value for i, value in enumerate(expected) if i not in set(removals)] + additions
					membership[:] = result
					return result
				def lookup(pid):
					return next((row for row in music if row["persistent_id"] == pid), None)
				def run_deleter(pid, _path):
					music[:] = [row for row in music if row["persistent_id"] != pid]
					if boundary == "music" and not crashed[0]:
						crashed[0] = True
						raise RuntimeError("simulated crash after Music delete")
					return True
				def remove_cache(ids):
					cache_removed.extend(ids)
					if boundary == "cache" and not crashed[0]:
						crashed[0] = True
						raise RuntimeError("simulated crash after cache removal")
					return len(ids)
				def remove_file(root, relative):
					_safe_delete_file(root, relative)
					if boundary == "file" and not crashed[0]:
						crashed[0] = True
						raise RuntimeError("simulated crash after file unlink")
				def persist_then_crash(root, value):
					save_manifest(root, value)
					if boundary == "recording_persistence" and b_id not in value.get("recordings", {}) and not crashed[0]:
						crashed[0] = True
						raise RuntimeError("simulated crash after manifest persistence")
				crashed = [False]
				cache_removed = []
				kwargs = dict(
					exact_lookup=lookup, cache_updater=lambda _track: None,
					cache_remover=remove_cache, membership_reader=lambda *_args: list(membership),
					membership_editor=editor, music_deleter=run_deleter,
					status_checker=lambda _name, pid: ("FOUND", pid),
					audio_hasher=lambda _path: "audio-proof",
				)
				with patch("crate_music_importer.ipod_import.playlist_update.audio_sha256", return_value="audio-proof"), \
					patch("crate_music_importer.ipod_import.playlist_update._safe_delete_file", side_effect=remove_file), \
					patch("crate_music_importer.ipod_import.playlist_update.save_manifest", side_effect=persist_then_crash), \
					self.assertRaisesRegex(RuntimeError, "simulated crash"):
					apply_playlist_update(manifest, "saved", paths, music, **kwargs)
				resumed = load_manifest(paths)
				if boundary == "recording_persistence":
					self.assertNotIn(b_id, resumed["recordings"])
				kwargs["membership_reader"] = lambda *_args: ["PID-A"]
				with patch("crate_music_importer.ipod_import.playlist_update.audio_sha256", return_value="audio-proof"), \
					patch("crate_music_importer.ipod_import.playlist_update.import_managed_file", side_effect=AssertionError("no import expected")):
					apply_playlist_update(resumed, "saved", paths, list(music), **kwargs)
				self.assertNotIn(b_id, resumed["recordings"])
				self.assertFalse(managed_path.exists())

	def test_delete_retry_refuses_to_remove_file_if_music_id_reappears(self):
		paths, manifest, music = self.fixture(("a", "b"))
		b_item = manifest["playlists"]["saved"]["items"][1]
		b_id = b_item["recording_id"]
		managed_path = paths.root / "tracks/b.mp3"
		managed_path.parent.mkdir(parents=True)
		managed_path.write_bytes(b"verified managed audio")
		manifest["recordings"][b_id]["managed_file"] = {
			"relative_path": "tracks/b.mp3", "managed_by_crate": True,
			"metadata_profile": "playlist", "audio_sha256": "audio-proof",
		}
		music[1]["location"] = str(managed_path)
		preview = self.preview(manifest, music, ("a",))
		save_pending_update(preview, paths)
		membership = ["PID-A", "PID-B"]
		crashed = [False]
		def editor(_name, _pid, expected, removals, additions):
			membership[:] = [value for index, value in enumerate(expected) if index not in set(removals)] + additions
			return list(membership)
		def deleter(pid, _path):
			music[:] = [row for row in music if row["persistent_id"] != pid]
			return True
		def cache_remover(_ids):
			if not crashed[0]:
				crashed[0] = True
				raise RuntimeError("interrupt after delete checkpoint")
			return 1
		kwargs = dict(
			exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			cache_updater=lambda _track: None, cache_remover=cache_remover,
			membership_reader=lambda *_args: list(membership), membership_editor=editor,
			music_deleter=deleter, status_checker=lambda _name, pid: ("FOUND", pid),
			audio_hasher=lambda _path: "audio-proof",
		)
		with patch("crate_music_importer.ipod_import.playlist_update.audio_sha256", return_value="audio-proof"), self.assertRaisesRegex(RuntimeError, "interrupt"):
			apply_playlist_update(preview.manifest, "saved", paths, music, **kwargs)
		resumed = load_manifest(paths)
		music.append({"title": "b", "artist": "Artist", "album": "Album", "duration_s": 180, "persistent_id": "PID-B", "location": str(managed_path), "comment": ""})
		with patch("crate_music_importer.ipod_import.playlist_update.audio_sha256", return_value="audio-proof"), self.assertRaisesRegex(MusicAutomationError, "reappeared after its deletion checkpoint"):
			apply_playlist_update(resumed, "saved", paths, list(music), **kwargs)
		self.assertTrue(managed_path.exists())
		self.assertEqual(resumed["recordings"][b_id]["music_binding"]["persistent_id"], "PID-B")

	def test_refresh_after_music_keeps_deleted_song_preserves_order_and_cleanup_proof(self):
		paths, manifest, music = self.fixture(("a", "b", "c"))
		b_id = manifest["playlists"]["saved"]["items"][1]["recording_id"]
		file = paths.root / "b.mp3"
		file.write_bytes(b"managed")
		manifest["recordings"][b_id]["managed_file"] = {"relative_path": file.name, "audio_sha256": "proof", "managed_by_crate": True}
		music[1]["location"] = str(file)
		first = self.preview(manifest, music, ("c", "a"))
		save_pending_update(first, paths)
		options = dict(
			exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			cache_updater=lambda row: None, cache_remover=lambda ids: None,
			membership_reader=lambda *_: ["PID-A", "PID-B", "PID-C"], membership_editor=lambda *_: ["PID-C", "PID-A"],
			music_deleter=lambda *_: True, status_checker=lambda _, pid: ("FOUND", pid), audio_hasher=lambda _: "proof",
		)
		with patch.dict(options, music_deleter=Mock(side_effect=RuntimeError("interrupted"))), self.assertRaisesRegex(RuntimeError, "interrupted"):
			apply_playlist_update(first.manifest, "saved", paths, music, **options)
		checkpoint = paths.manifest.read_bytes()
		options["membership_reader"] = lambda *_: ["PID-C", "PID-A"]
		for missing_file in (False, True):
			with self.subTest(missing_file=missing_file):
				paths.manifest.write_bytes(checkpoint)
				if missing_file:
					file.unlink()
					music[1]["location"] = None
				deleter = Mock(return_value=True)
				with patch.dict(options, music_deleter=deleter):
					result = apply_playlist_update(load_manifest(paths), "saved", paths, music, **options)
				self.assertEqual(deleter.call_count, 0 if missing_file else 1)
				self.assertEqual(result["kept_in_library"], ["Artist — b"])
				self.assertEqual(result["deleted"], 0)
				final = load_manifest(paths)
				self.assertNotIn("pending_update", final["playlists"]["saved"])
				self.assertIn(b_id, final["recordings"])
				self.assertEqual(file.is_file(), not missing_file)
		paths.manifest.write_bytes(checkpoint)
		file.write_bytes(b"managed")
		music[1]["location"] = str(file)
		recovered = load_manifest(paths)
		second = self.preview(recovered, music, ("a", "c", "a"))
		self.assertEqual([row["spotify_id"] for row in second.additions], ["a"])
		self.assertEqual([row["recording_id"] for row in second.removals], [b_id])
		proof = recovered["playlists"]["saved"]["pending_update"]["deletion_checkpoints"][b_id]
		self.assertEqual(save_pending_update(second, paths)["deletion_checkpoints"][b_id], proof)
		restored = self.preview(recovered, music, ("c", "b", "a"))
		self.assertFalse(restored.removals)
		options.update(membership_reader=lambda *_: ["PID-C", "PID-A"], membership_editor=lambda *_: ["PID-A", "PID-C", "PID-A"])
		music[:] = [row for row in music if row["persistent_id"] != "PID-B"]
		apply_playlist_update(second.manifest, "saved", paths, music, **options)
		self.assertEqual([row["spotify_id"] for row in second.manifest["playlists"]["saved"]["items"]], ["a", "c", "a"])
		self.assertFalse(file.exists())

	def test_unknown_missing_recording_without_complete_checkpoint_is_refused(self):
		from crate_music_importer.ipod_import.playlist_update import _validate_permanent_deletions
		paths, manifest, music = self.fixture(("a", "b"))
		b_item = manifest["playlists"]["saved"]["items"][1]
		b_id = b_item["recording_id"]
		manifest["recordings"].pop(b_id)
		removal = {"action": "delete", "recording_id": b_id}
		with self.assertRaisesRegex(MusicAutomationError, "missing Crate-managed file provenance"):
			_validate_permanent_deletions(
				manifest,
				[removal],
				paths,
				audio_hasher=lambda _path: "audio-proof",
				exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
			)

	def test_retry_accepts_already_applied_suffix_and_refuses_drift(self):
		paths, manifest, music = self.fixture(("a",))
		c_key, c = upsert_recording(manifest, track("c"))
		c["music_binding"] = {"persistent_id": "PID-C"}
		music.append({"title": "c", "artist": "Artist", "album": "Album", "duration_s": 180, "persistent_id": "PID-C", "database_id": "3", "location": "/Music/c.m4a", "comment": ""})
		manifest["playlists"]["saved"]["pending_update"] = {
			"spotify_snapshot": [{"spotify_id": "a", "recording_id": manifest["playlists"]["saved"]["items"][0]["recording_id"], "saved_position": 1, "spotify_position": 1}, {"spotify_id": "c", "recording_id": c_key, "saved_position": 2, "spotify_position": 2}],
			"addition_items": [{"position": 2, "spotify_position": 2, "recording_id": c_key, "spotify_id": "c", "status": "reused_music"}], "removals": [], "removal_positions": [],
			"music_checkpoint": {"baseline": ["PID-A"], "survivors": ["PID-A"], "append_ids": ["PID-C"], "remove_indexes": []},
		}
		edits = []
		result = apply_playlist_update(manifest, "saved", paths, music, exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None), cache_updater=lambda _track: None, cache_remover=lambda _ids: 0, membership_reader=lambda _name, _pid: ["PID-A", "PID-C"], membership_editor=lambda *args: edits.append(args) or [], music_deleter=lambda *_args: False, status_checker=lambda _name, pid: ("FOUND", pid))
		self.assertEqual(result["additions"], 1)
		self.assertEqual(edits, [])

		paths, manifest, music = self.fixture(("a",))
		manifest["playlists"]["saved"]["pending_update"] = {
			"spotify_snapshot": [], "addition_items": [], "removals": [], "removal_positions": [],
			"music_checkpoint": {"baseline": ["PID-A"], "survivors": ["PID-A"], "append_ids": ["PID-C"], "remove_indexes": []},
		}
		with self.assertRaisesRegex(MusicAutomationError, "changed unexpectedly"):
			apply_playlist_update(manifest, "saved", paths, music, exact_lookup=lambda _pid: None, cache_updater=lambda _track: None, cache_remover=lambda _ids: 0, membership_reader=lambda _name, _pid: ["DRIFT"], membership_editor=lambda *_args: [], music_deleter=lambda *_args: False, status_checker=lambda _name, pid: ("FOUND", pid))

	def test_apply_refuses_music_changes_made_after_preview(self):
		paths, manifest, music = self.fixture(("a", "b"))
		preview = self.preview(manifest, music, ("b", "a"))
		save_pending_update(preview, paths)
		with self.assertRaisesRegex(MusicAutomationError, "changed after its update preview"):
			apply_playlist_update(
				preview.manifest,
				"saved",
				paths,
				music,
				exact_lookup=lambda pid: next((row for row in music if row["persistent_id"] == pid), None),
				cache_updater=lambda _track: None,
				cache_remover=lambda _ids: 0,
				membership_reader=lambda _name, _pid: ["PID-A", "MANUAL", "PID-B"],
				membership_editor=lambda *_args: [],
				music_deleter=lambda *_args: False,
				status_checker=lambda _name, pid: ("FOUND", pid),
			)


if __name__ == "__main__":
	unittest.main()
