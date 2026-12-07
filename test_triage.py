import unittest

from triage import (Download, Instance, decide_by_rule, split_message,
                    stuck_downloads, validate_llm_decision)

SONARR = Instance("sonarr", "sonarr", "http://sonarr:8989", "key")
RADARR = Instance("radarr", "radarr", "http://radarr:7878", "key")

BY_ID = ("Found matching series via grab history, but release was matched to "
         "series by ID. Automatic import is not possible. See the FAQ for details.")
NOT_UPGRADE = ("Not a Custom Format upgrade for existing episode file(s). New: [] (0) "
               "do not improve on Existing: [NF, WEB Tier 01] (1775)")
QUALITY = {"quality": {"id": 3, "name": "WEBDL-1080p"}, "revision": {"version": 1}}


def queue_record(**overrides) -> dict:
    record = {
        "downloadId": "abc", "title": "Jaehon.hwanghu.S01E04.1080p.DSNP.WEB-DL",
        "status": "completed", "trackedDownloadState": "importBlocked",
        "trackedDownloadStatus": "warning", "seriesId": 575, "episodeId": 42732,
        "seasonNumber": 1, "statusMessages": [{"title": "x", "messages": [BY_ID]}],
    }
    return record | overrides


def candidate(**overrides) -> dict:
    c = {
        "path": "/media/usenet/tv/Jaehon/Jaehon.hwanghu.S01E04.mkv",
        "relativePath": "Jaehon.hwanghu.S01E04.mkv", "folderName": "Jaehon",
        "series": {"id": 575, "title": "The Remarried Empress"},
        "episodes": [{"id": 42732, "seasonNumber": 1, "episodeNumber": 4}],
        "seasonNumber": 1, "quality": QUALITY, "languages": [{"id": 1}],
        "releaseGroup": "playWEB", "releaseType": "singleEpisode",
        "indexerFlags": 0, "rejections": [], "size": 1_500_000_000,
    }
    return c | overrides


def download(**overrides) -> Download:
    d = Download(instance=SONARR, download_id="abc", title="Jaehon.hwanghu.S01E04",
                 messages=[BY_ID], media_id=575, grabbed_episode_ids={42732},
                 season_numbers={1})
    for k, v in overrides.items():
        setattr(d, k, v)
    return d


EPISODES = [{"id": 42732, "seasonNumber": 1, "episodeNumber": 4},
            {"id": 42733, "seasonNumber": 1, "episodeNumber": 5}]


class StuckDownloadsTest(unittest.TestCase):
    def test_keeps_blocked_completed_downloads(self):
        [d] = stuck_downloads(SONARR, [queue_record()])
        self.assertEqual(d.media_id, 575)
        self.assertEqual(d.grabbed_episode_ids, {42732})
        self.assertEqual(d.messages, [BY_ID])

    def test_skips_delayed_and_downloading_items(self):
        records = [queue_record(trackedDownloadState=None, trackedDownloadStatus=None,
                                status="delay"),
                   queue_record(status="downloading", trackedDownloadState="downloading")]
        self.assertEqual(stuck_downloads(SONARR, records), [])

    def test_skips_import_pending_without_warning(self):
        record = queue_record(trackedDownloadState="importPending",
                              trackedDownloadStatus="ok")
        self.assertEqual(stuck_downloads(SONARR, [record]), [])

    def test_groups_season_pack_records_by_download_id(self):
        records = [queue_record(episodeId=1), queue_record(episodeId=2)]
        [d] = stuck_downloads(SONARR, records)
        self.assertEqual(d.grabbed_episode_ids, {1, 2})
        self.assertEqual(d.messages, [BY_ID])


class RuleTest(unittest.TestCase):
    def test_imports_matched_by_id_when_candidates_line_up(self):
        decision = decide_by_rule(download(), [candidate()])
        self.assertEqual(decision.action, "import")
        [f] = decision.files
        self.assertEqual(f["seriesId"], 575)
        self.assertEqual(f["episodeIds"], [42732])
        self.assertEqual(f["downloadId"], "abc")
        self.assertEqual(f["quality"], QUALITY)

    def test_flags_not_an_upgrade(self):
        decision = decide_by_rule(download(messages=[NOT_UPGRADE]), [candidate()])
        self.assertEqual(decision.action, "flag")
        self.assertIn("Not an upgrade", decision.reason)

    def test_flags_when_no_series_linked(self):
        decision = decide_by_rule(download(media_id=None), [candidate()])
        self.assertEqual(decision.action, "flag")

    def test_escalates_when_candidate_has_rejection(self):
        c = candidate(rejections=[{"reason": "Unable to parse", "type": "permanent"}])
        self.assertIsNone(decide_by_rule(download(), [c]))

    def test_escalates_when_file_resolves_to_other_series(self):
        c = candidate(series={"id": 999, "title": "Something Else"})
        self.assertIsNone(decide_by_rule(download(), [c]))

    def test_escalates_when_episode_was_not_grabbed(self):
        c = candidate(episodes=[{"id": 42733, "seasonNumber": 1, "episodeNumber": 5}])
        self.assertIsNone(decide_by_rule(download(), [c]))

    def test_escalates_other_messages(self):
        d = download(messages=["One or more episodes expected in this release were "
                               "not imported or missing"])
        self.assertIsNone(decide_by_rule(d, [candidate()]))

    def test_radarr_matched_by_id_imports_single_file(self):
        d = download(instance=RADARR, messages=[
            "Found matching movie via grab history, but release was matched to movie "
            "by ID. Manual Import required."], media_id=12, grabbed_episode_ids=set())
        c = candidate(series=None, movie={"id": 12}, episodes=[])
        decision = decide_by_rule(d, [c])
        self.assertEqual(decision.action, "import")
        self.assertEqual(decision.files[0]["movieId"], 12)
        self.assertNotIn("seriesId", decision.files[0])


class LlmGateTest(unittest.TestCase):
    def validate(self, raw, d=None, candidates=None):
        return validate_llm_decision(raw, d or download(), candidates or [candidate()],
                                     EPISODES, 0.85)

    def answer(self, **overrides):
        raw = {"action": "import", "confidence": 0.95, "reason": "romanized title",
               "files": [{"path": candidate()["path"], "episode_ids": [42732]}]}
        return raw | overrides

    def test_accepts_confident_valid_import(self):
        decision = self.validate(self.answer())
        self.assertEqual(decision.action, "import")
        self.assertEqual(decision.files[0]["episodeIds"], [42732])

    def test_flags_low_confidence(self):
        decision = self.validate(self.answer(confidence=0.6))
        self.assertEqual(decision.action, "flag")
        self.assertIn("below", decision.reason)

    def test_flags_invented_path(self):
        files = [{"path": "/etc/passwd", "episode_ids": [42732]}]
        self.assertEqual(self.validate(self.answer(files=files)).action, "flag")

    def test_flags_episode_outside_allowed_list(self):
        files = [{"path": candidate()["path"], "episode_ids": [1]}]
        self.assertEqual(self.validate(self.answer(files=files)).action, "flag")

    def test_flags_two_files_on_one_episode(self):
        other = candidate(path="/media/usenet/tv/Jaehon/other.mkv")
        files = [{"path": candidate()["path"], "episode_ids": [42732]},
                 {"path": other["path"], "episode_ids": [42732]}]
        decision = self.validate(self.answer(files=files),
                                 candidates=[candidate(), other])
        self.assertEqual(decision.action, "flag")

    def test_never_imports_a_not_upgrade_file(self):
        c = candidate(rejections=[{"reason": NOT_UPGRADE, "type": "permanent"}])
        self.assertEqual(self.validate(self.answer(), candidates=[c]).action, "flag")

    def test_passes_through_llm_flag(self):
        decision = self.validate({"action": "flag", "confidence": 0.9, "files": [],
                                  "reason": "looks like a different show"})
        self.assertEqual(decision.action, "flag")
        self.assertEqual(decision.reason, "looks like a different show")


class SplitMessageTest(unittest.TestCase):
    def test_splits_on_lines_under_limit(self):
        chunks = split_message("\n".join(["x" * 30] * 10), limit=100)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        self.assertEqual("\n".join(chunks).count("x"), 300)


if __name__ == "__main__":
    unittest.main()
