"""Offline replay of the 10 Dec 2026 'Like state unreadable' captures (Instagram 457).

Profile-grid videos opened in the feed layout: the heart is row_feed_button_like,
not the Reels like_button. The fixture keeps the captured structure with the
account name removed.
"""
import re
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from InstaAddict.core.views import OpenedPostView

APP = "com.instagram.android:id/"


def hierarchy(*hearts, reel_heart=None):
    nodes = [
        f'<node resource-id="{APP}video_container" content-desc="" bounds="[0,160][720,1140]" />',
        f'<node resource-id="{APP}row_feed_profile_header" content-desc="tradesperson posted a video December 2" bounds="[0,160][720,264]" />',
    ]
    for i, desc in enumerate(hearts):
        top = 1162 + i * 900
        nodes.append(f'<node resource-id="{APP}row_feed_button_like" content-desc="{desc}" selected="false" bounds="[24,{top}][72,{top + 48}]" />')
    if reel_heart is not None:
        nodes.append(f'<node resource-id="{APP}like_button" content-desc="{reel_heart}" bounds="[640,700][700,760]" />')
    return "<hierarchy><node>" + "".join(nodes) + "</node></hierarchy>"


class XmlView:
    def __init__(self, nodes, device):
        self.nodes, self.device = nodes, device

    def exists(self, *_a, **_k):
        return bool(self.nodes)

    def count_items(self):
        return len(self.nodes)

    def get_desc(self):
        return self.nodes[0].get("content-desc")

    def click(self, *_a, **_k):
        self.device.taps.append(("click", self.nodes[0].get("resource-id")))

    def double_click(self, *_a, **_k):
        self.device.taps.append(("double_click", self.nodes[0].get("resource-id")))


class XmlDevice:
    def __init__(self, xml):
        self.root = ET.fromstring(xml)
        self.taps = []

    def find(self, resourceIdMatches=None, **_k):
        pattern = re.compile(resourceIdMatches)
        return XmlView([n for n in self.root.iter("node") if pattern.fullmatch(n.get("resource-id", ""))], self)


def opened_view(xml):
    view = object.__new__(OpenedPostView)
    view.device = XmlDevice(xml)
    return view


class FeedVideoLikeStateTests(unittest.TestCase):
    def test_captured_feed_video_heart_reads_as_not_liked(self):
        state, button = opened_view(hierarchy("Like"))._is_video_liked()
        self.assertIs(state, False)
        self.assertEqual(button.count_items(), 1)

    def test_feed_video_heart_reads_liked_labels(self):
        for label in ("Liked", "Unlike"):
            with self.subTest(label=label):
                self.assertIs(opened_view(hierarchy(label))._is_video_liked()[0], True)

    def test_two_feed_hearts_on_screen_stay_unknown(self):
        self.assertEqual(opened_view(hierarchy("Like", "Liked"))._is_video_liked(), (None, None))

    def test_no_heart_stays_unknown(self):
        self.assertEqual(opened_view(hierarchy())._is_video_liked(), (None, None))

    def test_unfamiliar_feed_label_stays_unknown(self):
        self.assertIsNone(opened_view(hierarchy("Like this post"))._is_video_liked()[0])

    def test_reel_heart_still_wins_over_feed_heart(self):
        self.assertIs(opened_view(hierarchy("Like", reel_heart="Liked"))._is_video_liked()[0], True)

    def test_feed_video_like_double_taps_once_without_extra_taps(self):
        view = opened_view(hierarchy("Like"))
        states = iter([(False, None), (True, None)])
        with patch.object(OpenedPostView, "_is_video_liked", lambda self: next(states)), \
                patch("InstaAddict.core.views.UniversalActions.detect_block"):
            self.assertIs(view.like_video(), True)
        self.assertEqual(view.device.taps, [("double_click", APP + "video_container")])

    def test_unreadable_after_double_tap_reveals_sidebar_once_then_rereads(self):
        view = opened_view(hierarchy())
        states = iter([(False, None), (None, None), (True, None)])
        with patch.object(OpenedPostView, "_is_video_liked", lambda self: next(states)), \
                patch("InstaAddict.core.views.UniversalActions.detect_block"):
            self.assertIs(view.like_video(), True)
        self.assertEqual(view.device.taps, [("double_click", APP + "video_container"), ("click", APP + "video_container")])


if __name__ == "__main__":
    unittest.main()
