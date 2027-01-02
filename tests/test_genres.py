"""The genre browser's separator awareness (#12): the tree split, the
tag_rollup keys, and the child-path joins all follow the library's
configured tags hierarchy separator; the dot default is unchanged."""

import unittest
from unittest import mock

from hermitage.app import HermitageApp
from hermitage.database import Book
from hermitage.genres import _build_tag_tree, _rolled_counts


class TestSeparatorThreading(unittest.TestCase):
    def _books(self, *tag_lists):
        return [
            Book(
                id=n,
                title=f"T{n}",
                sort=f"T{n}",
                authors=["A"],
                path=f"p{n}",
                has_cover=False,
                tags=list(tags),
            )
            for n, tags in enumerate(tag_lists)
        ]

    def test_finish_library_load_forwards_tag_separator(self):
        app = mock.Mock(spec=HermitageApp)
        win = mock.Mock(_load_cancelled=False)
        with (
            mock.patch("hermitage.app.set_default_scale"),
            mock.patch("hermitage.app.warm_cache"),
            mock.patch("hermitage.app.warm_color_cache"),
        ):
            HermitageApp._finish_library_load(app, win, [], {}, [], [], tag_sep="/")

        app._build_layout.assert_called_once_with(
            win, app._build_grid.return_value, tag_sep="/"
        )

    def test_comma_separator_splits_the_tree(self):
        books = self._books(["Fantasy,Epic"], ["Fantasy,Epic"], ["Fantasy,Dark"])
        tree = _build_tag_tree(books, sep=",")
        fantasy = tree["children"]["Fantasy"]
        self.assertEqual(sorted(fantasy["children"].keys()), ["Dark", "Epic"])
        self.assertEqual(fantasy["_count"], 0)

    def test_dot_default_is_unchanged(self):
        books = self._books(["Fantasy.Epic"])
        tree = _build_tag_tree(books)
        self.assertIn("Fantasy.Epic"[: -len(".Epic")], tree["children"])
        fantasy = tree["children"]["Fantasy"]
        self.assertIn("Epic", fantasy["children"])

    def test_rolled_counts_join_with_the_separator(self):
        books = self._books(["Fantasy,Epic"], ["Fantasy,Epic"], ["Fantasy,Dark"])
        rolled = _rolled_counts(books, sep=",")
        self.assertEqual(rolled["Fantasy,Epic"], 2)
        self.assertEqual(rolled["Fantasy,Dark"], 1)
        self.assertEqual(rolled["Fantasy"], 3)

    def test_rolled_counts_dot_default(self):
        books = self._books(["Fantasy.Epic"])
        rolled = _rolled_counts(books)
        self.assertEqual(rolled["Fantasy.Epic"], 1)
        self.assertEqual(rolled["Fantasy"], 1)


if __name__ == "__main__":
    unittest.main()
