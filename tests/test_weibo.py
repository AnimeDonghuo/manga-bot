import pytest

from weibo import FeedInputError, enumerate_renditions, parse_feed_input, parse_mblog, split_text_exact


@pytest.mark.parametrize("raw,uid", [
    ("7453780346", "7453780346"),
    ("  7453780346 ", "7453780346"),
    ("https://weibo.com/u/7453780346", "7453780346"),
    ("https://weibo.com/7453780346", "7453780346"),
    ("https://m.weibo.cn/profile/7453780346", "7453780346"),
    ("weibo.com/u/7453780346/", "7453780346"),
])
def test_valid_feed_inputs(raw, uid):
    assert parse_feed_input(raw) == uid


@pytest.mark.parametrize("raw", [
    "", "abc", "123", "https://evil.example.com/u/7453780346", "ftp://weibo.com/u/7453780346",
    "https://weibo.com/u/7453780346/../../admin", "https://weibo.com/x/y", "x" * 400,
    "javascript:alert(1)", "https://weibo.com/u/12",
])
def test_invalid_feed_inputs(raw):
    with pytest.raises(FeedInputError):
        parse_feed_input(raw)


def test_text_raw_is_kept_exactly():
    raw = "  第一行 #话题#  \n\n emoji 🎬🔥 & <b>html</b>\t tab   trailing  "
    post = parse_mblog({"id": 5379987788267776, "bid": "Pabc", "text_raw": raw, "text": "<a>cleaned</a>",
                        "created_at": "Mon Dec 25"}, "7453780346")
    assert post.text_raw == raw
    assert post.post_id == "5379987788267776"
    assert post.kind == "text"


def test_media_kinds_and_urls():
    img = parse_mblog({"id": 1, "text_raw": "a", "pics": [{"large": {"url": "https://wx1.sinaimg.cn/large/a.jpg"}}]}, "7453780346")
    vid = parse_mblog({"id": 2, "text_raw": "", "page_info": {"type": "video"}}, "7453780346")
    assert img.kind == "image" and img.image_urls == ["https://wx1.sinaimg.cn/large/a.jpg"]
    assert vid.kind == "video" and vid.url == "https://weibo.com/7453780346/2"


def test_desktop_shape_pic_infos_images_and_mid_id():
    post = parse_mblog({"mid": "5379000000000099", "bid": "Pdesk", "text_raw": "x",
                        "pic_ids": ["b", "a"],
                        "pic_infos": {"a": {"type": "pic", "largest": {"url": "https://wx1.sinaimg.cn/large/a.jpg"}},
                                      "b": {"type": "pic", "largest": {"url": "https://wx1.sinaimg.cn/large/b.jpg"}}}},
                       "7453780346")
    assert post.post_id == "5379000000000099"
    assert post.image_urls == ["https://wx1.sinaimg.cn/large/b.jpg",
                               "https://wx1.sinaimg.cn/large/a.jpg"]  # pic_ids order


def test_video_detection_mix_media_and_retweet():
    mix = parse_mblog({"id": 1, "text_raw": "",
                       "mix_media_info": {"items": [{"type": "pic", "data": {}}, {"type": "video", "data": {}}]}},
                      "7453780346")
    assert mix.has_video is True
    rt = parse_mblog({"id": 2, "text_raw": "fwd", "page_info": {"type": "repost"},
                      "retweeted_status": {"id": 3, "text_raw": "orig",
                                           "pics": [{"large": {"url": "https://wx1.sinaimg.cn/large/r.jpg"}}],
                                           "page_info": {"type": "video"}}},
                     "7453780346")
    assert rt.has_video is True
    assert rt.image_urls == ["https://wx1.sinaimg.cn/large/r.jpg"]  # falls back to original's pics
    assert rt.text_raw == "fwd"  # outer text kept exactly, never replaced


def test_split_text_exact_round_trip_and_limits():
    text = ("句子一。" * 400) + "\n" + ("word " * 1200) + "🎬" * 3000
    chunks = split_text_exact(text, limit=4096)
    assert "".join(chunks) == text
    assert all(len(c.encode("utf-16-le")) // 2 <= 4096 for c in chunks)
    assert len(chunks) >= 3


def test_split_short_text_is_single_chunk_and_empty_ok():
    assert split_text_exact("hi") == ["hi"]
    assert split_text_exact("") == [""]


def _fmt(fid, h, fps, vcodec, acodec, tbr=1000, ext="mp4", w=None, **kw):
    d = {"format_id": fid, "height": h, "width": w or int(h * 16 / 9), "fps": fps, "vcodec": vcodec,
         "acodec": acodec, "ext": ext, "tbr": tbr, "abr": 128 if acodec not in (None, "none") and vcodec == "none" else None}
    d.update(kw)
    return d


TEST_POST_FORMATS = [
    _fmt("mp4_480p", 480, 30, "avc1.4d401f", "mp4a.40.2", 600),
    _fmt("mp4_720p", 720, 30, "avc1.640028", "mp4a.40.2", 1200),
    _fmt("mp4_1080p", 1080, 30, "avc1.640028", "mp4a.40.2", 2400),
    _fmt("mp4_1440p60", 1440, 60, "avc1.640033", "none", 6000),
    _fmt("mp4_2160p60", 2160, 60, "hev1.2.4.L153", "none", 12000),
    _fmt("hevc_1080p", 1080, 30, "hev1.1.6.L120", "mp4a.40.2", 1800),
    {"format_id": "audio_aac", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128, "tbr": 128},
    {"format_id": "subs_zh", "ext": "vtt", "vcodec": "none", "acodec": "none", "format_note": "subtitles"},
    {"format_id": "thumb_1", "ext": "jpg", "vcodec": "none", "acodec": "none", "height": 300, "width": 500},
    {"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none", "height": 90, "width": 160},
]


def test_enumerates_all_distinct_renditions_dynamically():
    plan = enumerate_renditions(TEST_POST_FORMATS)
    keys = [r.key for r in plan.renditions]
    assert keys == ["480p30-avc1", "720p30-avc1", "1080p30-avc1", "1080p30-hev1", "1440p60-avc1", "2160p60-hev1"]
    by = {r.key: r for r in plan.renditions}
    assert by["1440p60-avc1"].needs_merge is True
    assert by["1440p60-avc1"].format_id == "mp4_1440p60+audio_aac"
    assert by["720p30-avc1"].needs_merge is False
    assert by["720p30-avc1"].format_id == "mp4_720p"
    assert "subs_zh" not in str(plan.renditions) and "thumb_1" not in str(plan.renditions)
    assert plan.unresolved == []


def test_no_hardcoded_list_new_format_is_picked_up():
    extra = TEST_POST_FORMATS + [_fmt("mp4_4320p120", 4320, 120, "av01.0.12M.08", "mp4a.40.2", 40000)]
    keys = [r.key for r in enumerate_renditions(extra).renditions]
    assert "4320p120-av01" in keys


def test_video_only_without_any_audio_is_reported_not_dropped():
    plan = enumerate_renditions([_fmt("v_only", 720, 30, "avc1.640028", "none")])
    assert plan.renditions == []
    assert plan.unresolved == ["v_only"]


def test_duplicate_same_key_keeps_highest_bitrate():
    plan = enumerate_renditions([_fmt("a", 720, 30, "avc1.1", "mp4a.1", 500), _fmt("b", 720, 30, "avc1.2", "mp4a.1", 900)])
    assert len(plan.renditions) == 1 and plan.renditions[0].format_id == "b"
