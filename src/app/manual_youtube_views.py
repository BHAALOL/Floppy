"""Add an individual YouTube video without connecting a Google account."""

import re
from urllib.parse import parse_qs, urlsplit

import requests
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from app.helpers import has_real_image
from app.models import Item, MediaTypes, Sources, Status, Video
from app.services import video_format
from app.video_helpers import approved_thumbnail_url, set_channel_as_author

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
OEMBED_URL = "https://www.youtube.com/oembed"


def parse_video_url(raw):
    """Return a validated ID and canonical URL; never fetch the pasted URL."""
    try:
        parts = urlsplit(raw.strip())
        if (
            parts.scheme != "https"
            or parts.username is not None
            or parts.password is not None
            or parts.port is not None
        ):
            raise ValueError
        segments = parts.path.strip("/").split("/")
        is_short = False
        if parts.hostname == "youtu.be" and len(segments) == 1:
            media_id = segments[0]
        elif parts.hostname in YOUTUBE_HOSTS and parts.path == "/watch":
            values = parse_qs(parts.query).get("v", [])
            media_id = values[0] if len(values) == 1 else ""
        elif (
            parts.hostname in YOUTUBE_HOSTS
            and len(segments) == 2
            and segments[0] in {"shorts", "live", "embed"}
        ):
            media_id = segments[1]
            is_short = segments[0] == "shorts"
        else:
            raise ValueError
        if not VIDEO_ID.fullmatch(media_id):
            raise ValueError
    except ValueError as error:
        raise forms.ValidationError(_("Enter a valid HTTPS YouTube video URL.")) from error

    url = (
        f"https://www.youtube.com/shorts/{media_id}"
        if is_short
        else f"https://www.youtube.com/watch?v={media_id}"
    )
    return media_id, url


def fetch_metadata(url):
    """Only contact the fixed HTTPS oEmbed endpoint, without following redirects."""
    response = requests.get(
        OEMBED_URL,
        params={"url": url, "format": "json"},
        timeout=(3, 8),
        allow_redirects=False,
    )
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("Unexpected oEmbed response")
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("title"), str):
        raise ValueError("Missing video metadata")
    if not data["title"].strip():
        raise ValueError("Empty video title")
    return data


class AddYouTubeForm(forms.Form):
    """An explicit selection, not an import of the user's watch history."""

    url = forms.CharField(
        label=_("YouTube URL"),
        max_length=2048,
        widget=forms.URLInput(attrs={"placeholder": "https://www.youtube.com/watch?v=...", "autofocus": True}),
    )
    status = forms.ChoiceField(
        label=_("Status"),
        choices=[
            (Status.COMPLETED.value, _("Watched")),
            (Status.IN_PROGRESS.value, _("In progress")),
            (Status.PLANNING.value, _("Watch later")),
        ],
        initial=Status.COMPLETED.value,
    )
    watched_seconds = forms.IntegerField(
        label=_("Time watched in seconds (optional)"),
        min_value=1,
        max_value=2147483647,
        required=False,
        help_text=_("Only enter time actually watched. A timestamp in a URL is not watch time."),
    )

    def clean_url(self):
        """Validate before any network request."""
        return parse_video_url(self.cleaned_data["url"])

    def clean(self):
        """A planned video has no viewing session."""
        cleaned = super().clean()
        if cleaned.get("status") == Status.PLANNING.value and cleaned.get("watched_seconds") is not None:
            self.add_error("watched_seconds", _("Leave watch time empty for Watch later."))
        return cleaned


def _detail(video):
    return redirect(
        "media_details",
        source=Sources.YOUTUBE.value,
        media_type=MediaTypes.VIDEO.value,
        media_id=video.item.media_id,
        title=slugify(video.item.title) or "video",
    )


def _existing_video(user, media_id):
    return Video.objects.select_related("item").filter(
        user=user,
        item__source=Sources.YOUTUBE.value,
        item__media_type=MediaTypes.VIDEO.value,
        item__media_id=media_id,
    ).first()


@login_required
@require_http_methods(["GET", "POST"])
def add_video(request):
    """Create one native Video and, if watched, one native VideoPlay."""
    form = AddYouTubeForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        media_id, url = form.cleaned_data["url"]
        existing = _existing_video(request.user, media_id)
        if existing:
            messages.info(request, _("This video is already in your library."))
            return _detail(existing)
        try:
            metadata = fetch_metadata(url)
        except (requests.RequestException, ValueError):
            form.add_error("url", _("Could not retrieve this video from YouTube. Check that it is public and try again."))
        else:
            channel = str(metadata.get("author_name") or "")[:255]
            thumbnail = approved_thumbnail_url(metadata.get("thumbnail_url"), media_id)
            with transaction.atomic():
                item, _created = Item.objects.get_or_create(
                    media_id=media_id,
                    source=Sources.YOUTUBE.value,
                    media_type=MediaTypes.VIDEO.value,
                    library_media_type=MediaTypes.VIDEO.value,
                    defaults={"title": metadata["title"].strip()},
                )
                if thumbnail and not has_real_image(item.image):
                    item.image = thumbnail
                    item.save(update_fields=["image"])
                set_channel_as_author(item, channel)
                if video_format.is_shorts_url(url):
                    video_format.record(item, video_format.SHORT, video_format.SOURCE_SHORTS_URL)
                status = form.cleaned_data["status"]
                video, created = Video.objects.get_or_create(
                    item=item,
                    user=request.user,
                    defaults={
                        "channel": channel,
                        "watch_url": url,
                        "status": status,
                    },
                )
                if created and status != Status.PLANNING.value:
                    now = timezone.now()
                    # One canonical viewing per user/video/day, just like the native API.
                    key = f"youtube:{media_id}:{timezone.localdate(now).isoformat()}"
                    video.upsert_play(
                        key,
                        0,
                        end_date=now,
                        observed_seconds=form.cleaned_data["watched_seconds"],
                    )
            messages.success(request, _("Video added.") if created else _("This video is already in your library."))
            return _detail(video)
    return render(request, "app/manual_youtube_add.html", {"form": form})
