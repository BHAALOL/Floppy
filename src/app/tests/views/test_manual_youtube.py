"""Regression coverage for selective YouTube URL imports."""

from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from app.manual_youtube_views import parse_video_url
from app.models import Item, Status, Video, VideoPlay

VIDEO_ID = "BVIrLKjYu4Q"
URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
METADATA = {
    "title": "Example interview",
    "author_name": "Example channel",
    "thumbnail_url": f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg",
}


class ParseVideoURLTests(SimpleTestCase):
    def test_supported_links(self):
        for url in (
            URL + "&t=4498s",
            f"https://youtu.be/{VIDEO_ID}?si=xyz",
            f"https://www.youtube.com/live/{VIDEO_ID}",
            f"https://m.youtube.com/embed/{VIDEO_ID}",
        ):
            with self.subTest(url=url):
                self.assertEqual(parse_video_url(url), (VIDEO_ID, URL))
        short = f"https://www.youtube.com/shorts/{VIDEO_ID}"
        self.assertEqual(parse_video_url(short), (VIDEO_ID, short))

    def test_rejects_non_video_or_non_youtube_urls(self):
        for url in (
            "https://127.0.0.1/watch?v=" + VIDEO_ID,
            "https://www.youtube.com.evil.example/watch?v=" + VIDEO_ID,
            "https://www.youtube.com@evil.example/watch?v=" + VIDEO_ID,
            "https://www.youtube.com:443/watch?v=" + VIDEO_ID,
            "http://www.youtube.com/watch?v=" + VIDEO_ID,
            "https://www.youtube.com/playlist?list=abc",
            URL + "&v=aaaaaaaaaaa",
        ):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                parse_video_url(url)


class ManualYouTubeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="manual-watcher")
        self.client.force_login(self.user)
        self.endpoint = reverse("manual_youtube_add")

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.endpoint).status_code, 302)

    @patch("app.manual_youtube_views.fetch_metadata", return_value=METADATA)
    def test_planning_creates_no_history(self, fetch):
        response = self.client.post(self.endpoint, {"url": URL, "status": Status.PLANNING.value})
        self.assertEqual(response.status_code, 302)
        video = Video.objects.get(user=self.user)
        self.assertEqual(video.status, Status.PLANNING.value)
        self.assertEqual(video.item.title, METADATA["title"])
        self.assertEqual(video.channel, METADATA["author_name"])
        self.assertEqual(video.watch_url, URL)
        self.assertFalse(VideoPlay.objects.exists())
        fetch.assert_called_once_with(URL)

    @patch("app.manual_youtube_views.fetch_metadata", return_value=METADATA)
    def test_watched_and_duplicate(self, fetch):
        data = {"url": URL + "&t=4498s", "status": Status.COMPLETED.value, "watched_seconds": 120}
        self.assertEqual(self.client.post(self.endpoint, data).status_code, 302)
        self.assertEqual(self.client.post(self.endpoint, data).status_code, 302)
        video = Video.objects.get(user=self.user)
        self.assertEqual(video.status, Status.COMPLETED.value)
        self.assertEqual(video.plays.get().observed_seconds, 120)
        self.assertEqual(Item.objects.filter(media_type="video").count(), 1)
        fetch.assert_called_once_with(URL)

    @patch("app.manual_youtube_views.fetch_metadata", return_value=METADATA)
    def test_timestamp_is_not_watch_time(self, _fetch):
        self.client.post(self.endpoint, {"url": URL + "&t=4498s", "status": Status.IN_PROGRESS.value})
        play = VideoPlay.objects.get()
        self.assertIsNone(play.observed_seconds)
        self.assertEqual(play.progress, 0)

    @patch("app.manual_youtube_views.fetch_metadata", side_effect=requests.Timeout)
    def test_metadata_failure_does_not_create_video(self, _fetch):
        response = self.client.post(self.endpoint, {"url": URL, "status": Status.COMPLETED.value})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Video.objects.exists())

    @patch("app.manual_youtube_views.fetch_metadata")
    def test_bad_url_never_contacts_provider(self, fetch):
        response = self.client.post(self.endpoint, {"url": "https://evil.example/", "status": Status.COMPLETED.value})
        self.assertEqual(response.status_code, 200)
        fetch.assert_not_called()
