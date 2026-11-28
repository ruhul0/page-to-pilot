"""Client routes load the app shell; data and media prefixes never do."""

import unittest

from autopipeline.dashboard import is_page_route


class PageRouteTests(unittest.TestCase):
    def test_client_routes_serve_shell(self):
        for path in ["/", "/dashboard", "/profiles", "/beyond-the-pages", "/beyond-the-pages/series",
                     "/beyond-the-pages/series/taranath", "/beyond-the-pages/series/taranath/",
                     "/beyond-the-pages/series/taranath/episode/story-04", "/beyond-the-pages/reviews"]:
            self.assertTrue(is_page_route(path), path)

    def test_data_and_unsafe_paths_do_not(self):
        for path in ["/api/status", "/media/story-01/episode.mp4", "/cover/story-01.png",
                     "/oauth/google/callback", "//evil", "/a//b", "/<script>", "/x" * 200]:
            self.assertFalse(is_page_route(path), path)


if __name__ == "__main__":
    unittest.main()
