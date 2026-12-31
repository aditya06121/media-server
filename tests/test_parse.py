"""Filename parsing, including deliberately hostile and renamed cases."""

import unittest

from stream_server import parse
from stream_server.parse import parse_media_path, parse_name, normalize_key, desep


def P(*parts):
    return parse_media_path(parts)


class TestSeparators(unittest.TestCase):
    def test_dots_become_spaces(self):
        self.assertEqual(desep("The.Bear"), "The Bear")

    def test_acronym_survives(self):
        self.assertEqual(desep("S.W.A.T."), "S.W.A.T.")
        self.assertEqual(desep("A.I.Artificial.Intelligence"),
                         "A.I. Artificial Intelligence")

    def test_underscores(self):
        self.assertEqual(desep("Some_Movie_Name"), "Some Movie Name")

    def test_normalize_key_groups_variants(self):
        self.assertEqual(normalize_key("The.Office"), normalize_key("The Office"))
        self.assertEqual(normalize_key("Marvel's Daredevil"), "marvel s daredevil")


class TestSeriesNames(unittest.TestCase):
    def test_standard_scene_release(self):
        r = P("The.Bear.S03E01.1080p.WEB-DL.DDP5.1.H.264-NTb.mkv")
        self.assertEqual(r.kind, "series")
        self.assertEqual(r.title, "The Bear")
        self.assertEqual((r.season, r.episode), (3, 1))
        self.assertTrue(r.confident)

    def test_lowercase_and_x_notation(self):
        r = P("breaking.bad.1x02.cats.in.the.bag.720p.hdtv.x264.mkv")
        self.assertEqual(r.title, "breaking bad")
        self.assertEqual((r.season, r.episode), (1, 2))

    def test_multi_episode(self):
        r = P("Show.Name.S01E02E03.1080p.WEB.h264.mkv")
        self.assertEqual((r.season, r.episode, r.episode_end), (1, 2, 3))

    def test_multi_episode_dash(self):
        r = P("Show.Name.S01E02-E03.1080p.mkv")
        self.assertEqual((r.season, r.episode, r.episode_end), (1, 2, 3))

    def test_acronym_title_with_episode(self):
        r = P("S.W.A.T.S05E10.720p.HDTV.x264-SYNCOPY.mkv")
        self.assertEqual(r.title, "S.W.A.T.")
        self.assertEqual((r.season, r.episode), (5, 10))

    def test_season_episode_words(self):
        r = P("Chernobyl Season 1 Episode 3 1080p.mkv")
        self.assertEqual(r.title, "Chernobyl")
        self.assertEqual((r.season, r.episode), (1, 3))

    def test_episode_title_captured_separately(self):
        r = P("The.Office.US.S02E01.The.Dundies.1080p.WEB-DL.mkv")
        self.assertEqual(r.title, "The Office US")
        self.assertEqual(r.episode_title, "The Dundies")
        self.assertEqual((r.season, r.episode), (2, 1))

    def test_year_shaped_title_keeps_both_spellings(self):
        r = P("Space.1999.S01E01.720p.BluRay.x264.mkv")
        self.assertEqual((r.season, r.episode), (1, 1))
        titles = [r.title] + list(r.alts)
        self.assertTrue(any(normalize_key(t) == "space 1999" for t in titles),
                        f"expected 'Space 1999' among {titles}")

    def test_series_with_real_year(self):
        r = P("The.Office.US.2005.S01E01.1080p.WEB.mkv")
        self.assertEqual((r.season, r.episode), (1, 1))
        self.assertIn("office", normalize_key(r.title))


class TestFolderContext(unittest.TestCase):
    def test_season_folder_supplies_season(self):
        r = P("Breaking Bad", "Season 1", "ep2.mp4")
        self.assertEqual(r.kind, "series")
        self.assertEqual((r.season, r.episode), (1, 2))
        self.assertEqual(normalize_key(r.title), "breaking bad")

    def test_bare_number_in_season_folder(self):
        r = P("Dark", "Season 02", "05.mkv")
        self.assertEqual((r.season, r.episode), (2, 5))
        self.assertEqual(normalize_key(r.title), "dark")

    def test_s03_folder_form(self):
        r = P("Severance", "S03", "E04.mkv")
        self.assertEqual((r.season, r.episode), (3, 4))
        self.assertEqual(normalize_key(r.title), "severance")

    def test_makemkv_junk_falls_back_to_folder(self):
        r = P("Interstellar (2014)", "title_t00.mkv")
        self.assertEqual(normalize_key(r.title), "interstellar")
        self.assertEqual(r.year, 2014)

    def test_release_folder_beats_renamed_file(self):
        r = P("The.Bear.S03.1080p.WEB-DL-NTb", "episode 4.mkv")
        self.assertEqual(normalize_key(r.title), "the bear")
        self.assertEqual(r.episode, 4)


class TestMovieNames(unittest.TestCase):
    def test_parenthesised_year(self):
        r = P("Blade Runner 2049 (2017) [1080p] [YTS.MX].mp4")
        self.assertEqual(r.kind, "movie")
        self.assertEqual(r.title, "Blade Runner 2049")
        self.assertEqual(r.year, 2017)

    def test_year_shaped_title_dotted(self):
        r = P("Blade.Runner.2049.2017.2160p.UHD.BluRay.x265.mkv")
        self.assertEqual(r.title, "Blade Runner 2049")
        self.assertEqual(r.year, 2017)

    def test_numeric_title(self):
        r = P("2012.2009.1080p.BluRay.x264.mkv")
        self.assertEqual(r.title, "2012")
        self.assertEqual(r.year, 2009)

    def test_numeric_title_1917(self):
        r = P("1917.2019.1080p.WEBRip.x264-RARBG.mp4")
        self.assertEqual(r.title, "1917")
        self.assertEqual(r.year, 2019)

    def test_site_prefix_stripped(self):
        r = P("www.Torrenting.com - Dune.Part.Two.2024.1080p.WEBRip.mkv")
        self.assertEqual(r.title, "Dune Part Two")
        self.assertEqual(r.year, 2024)

    def test_mad_max_not_cut_by_audio_marker(self):
        r = P("Mad.Max.Fury.Road.2015.1080p.BluRay.x264.mkv")
        self.assertEqual(r.title, "Mad Max Fury Road")

    def test_hyphenated_title(self):
        r = P("Spider-Man.No.Way.Home.2021.1080p.WEB-DL.DDP5.1.H.264.mkv")
        self.assertIn("spider man", normalize_key(r.title))


class TestAnime(unittest.TestCase):
    def test_group_prefix_and_absolute_numbering(self):
        r = P("[SubsPlease] Frieren - 12 (1080p) [A1B2C3D4].mkv")
        self.assertEqual(r.kind, "series")
        self.assertEqual(normalize_key(r.title), "frieren")
        self.assertEqual(r.episode, 12)

    def test_group_prefix_with_se(self):
        r = P("[Erai-raws] Some Show - S02E05 [1080p][Multiple Subtitle].mkv")
        self.assertEqual((r.season, r.episode), (2, 5))


class TestHostileNames(unittest.TestCase):
    """Names a parser cannot resolve - they must be flagged, not guessed."""

    def test_hash_name_is_low_confidence(self):
        r = P("a3f9c2e1b4d7.mp4")
        self.assertFalse(r.confident)

    def test_dvd_structure_name_is_low_confidence(self):
        r = P("VTS_01_1.mp4")
        self.assertFalse(r.confident)

    def test_camera_name_is_low_confidence(self):
        r = P("IMG_1234.mp4")
        self.assertFalse(r.confident)

    def test_generic_name_is_low_confidence(self):
        r = P("movie.mp4")
        self.assertFalse(r.confident)
        self.assertEqual(r.kind, "unknown")

    def test_empty_stem(self):
        r = P(".mkv")
        self.assertFalse(r.confident)

    def test_confident_names_are_confident(self):
        for name in [
            "The.Bear.S03E01.1080p.WEB-DL.mkv",
            "Dune.Part.Two.2024.1080p.WEBRip.mkv",
            "Chernobyl Season 1 Episode 3 1080p.mkv",
        ]:
            self.assertTrue(P(name).confident, name)


class TestJunkFiltering(unittest.TestCase):
    def test_sample_directory(self):
        self.assertTrue(parse.is_junk_path(("The.Bear.S03", "Sample", "x.mkv")))

    def test_sample_suffix(self):
        self.assertTrue(parse.is_junk_path(("Movie.2024.1080p-sample.mkv",)))

    def test_extras(self):
        self.assertTrue(parse.is_junk_path(("Movie (2024)", "Extras", "x.mkv")))

    def test_normal_path_is_not_junk(self):
        self.assertFalse(parse.is_junk_path(("The.Bear.S03", "e01.mkv")))


class TestSeasonDirNames(unittest.TestCase):
    def test_variants(self):
        for name, expected in [
            ("Season 1", 1), ("Season 01", 1), ("season.2", 2), ("S03", 3),
            ("s3", 3), ("Staffel 4", 4), ("Series 2", 2), ("Temporada 5", 5),
        ]:
            self.assertEqual(parse.season_from_dirname(name), expected, name)

    def test_non_season_dirs(self):
        for name in ["Breaking Bad", "Extras", "Movies", "S.W.A.T."]:
            self.assertIsNone(parse.season_from_dirname(name), name)


if __name__ == "__main__":
    unittest.main()
