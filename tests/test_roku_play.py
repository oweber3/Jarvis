"""Playing a link's video or title on the TV and opening the TV's search, against a fake TV."""
import pytest

YOUTUBE_ID = "dQw4w9WgXcQ"


@pytest.fixture
def tv(fake_tv, mock_config):
    mock_config.roku_host = "127.0.0.1"
    return fake_tv


@pytest.fixture(autouse=True)
def _clean_registry():
    from jarvis.tools.registry import BUILTIN_TOOLS
    BUILTIN_TOOLS.pop("tvControl", None)
    yield
    BUILTIN_TOOLS.pop("tvControl", None)


def run(cfg, **args):
    from jarvis.tools.registry import BUILTIN_TOOLS, run_tool_with_retries
    from jarvis.tools.builtin.tv_control import TvControlTool
    BUILTIN_TOOLS.setdefault("tvControl", TvControlTool())
    return run_tool_with_retries(db=None, cfg=cfg, tool_name="tvControl", tool_args=args, system_prompt="",
                                 original_prompt="", redacted_text="", max_retries=1, quiet=True)


def client():
    from jarvis.devices.roku import RokuClient
    return RokuClient("127.0.0.1")


class FakeClipboard:
    def __init__(self, text):
        self.text = text

    def get_text(self):
        return self.text

    def set_text(self, text):
        self.text = text

    def sequence(self):
        return 1

    def content_type(self):
        return "text"


@pytest.fixture
def clipboard():
    from jarvis.platform.windows import input_control
    fake = FakeClipboard("")
    input_control.set_clipboard_backend(fake)
    yield fake
    input_control.set_clipboard_backend(None)


# --- link parsing ----------------------------------------------------------------------------------

@pytest.mark.parametrize("link", [
    f"https://www.youtube.com/watch?v={YOUTUBE_ID}",
    f"https://youtube.com/watch?v={YOUTUBE_ID}&t=42s&list=PL123",
    f"https://m.youtube.com/watch?feature=share&v={YOUTUBE_ID}",
    f"https://youtu.be/{YOUTUBE_ID}?si=abcdef",
    f"https://www.youtube.com/shorts/{YOUTUBE_ID}",
    f"https://www.youtube.com/embed/{YOUTUBE_ID}",
    f"https://www.youtube.com/live/{YOUTUBE_ID}",
    f"youtube.com/watch?v={YOUTUBE_ID}",
    f"  https://youtu.be/{YOUTUBE_ID}  ",
])
def test_youtube_links_give_the_video_id(link):
    from jarvis.devices.roku import parse_link
    parsed = parse_link(link)
    assert parsed is not None and (parsed.service, parsed.content_id) == ("YouTube", YOUTUBE_ID)
    assert parsed.media_type == "live"


@pytest.mark.parametrize("link", [
    "https://www.netflix.com/title/80057281",
    "https://www.netflix.com/gb/title/80057281?s=a&trkid=1",
    "https://netflix.com/watch/80057281",
])
def test_netflix_links_give_the_title_number(link):
    from jarvis.devices.roku import parse_link
    parsed = parse_link(link)
    assert parsed is not None and (parsed.service, parsed.content_id, parsed.media_type) == (
        "Netflix", "80057281", "movie")


@pytest.mark.parametrize("link", [
    "", "   ", None, 42, "play dune", "https://www.youtube.com/", "https://www.youtube.com/watch?v=short",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ/../x", "https://evil.example/watch?v=dQw4w9WgXcQ",
    "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ", "https://www.netflix.com/browse",
    "https://www.netflix.com/title/abc", "ftp://youtu.be/dQw4w9WgXcQ", "javascript:alert(1)",
    "https://www.disneyplus.com/video/0f5c5223-f9ba-4a8a-8bd4-2b2ba5f1e0d1",
])
def test_anything_else_is_not_a_link_jarvis_plays(link):
    from jarvis.devices.roku import parse_link
    assert parse_link(link) is None


# --- client ----------------------------------------------------------------------------------------

def test_launch_with_content_sends_the_deep_link_parameters(tv):
    client().launch("837", content_id=YOUTUBE_ID, media_type="live")
    assert tv.posts() == [f"/launch/837?contentId={YOUTUBE_ID}&mediaType=live"]


@pytest.mark.parametrize("content_id,media_type", [
    ("abc&mediaType=movie", "live"), ("../x", "live"), ("a" * 129, "live"), ("", "live"),
    (YOUTUBE_ID, "film"), (YOUTUBE_ID, None), (None, "live"),
])
def test_bad_content_sends_nothing(tv, content_id, media_type):
    from jarvis.devices.roku import RokuRequestFailed
    with pytest.raises(RokuRequestFailed):
        client().launch("837", content_id=content_id, media_type=media_type)
    assert tv.posts() == []


def test_a_launch_may_take_longer_to_answer_than_other_commands(tv, monkeypatch):
    from jarvis.devices import roku
    monkeypatch.setattr(roku, "TIMEOUT_SEC", 0.2)
    monkeypatch.setattr(roku, "LAUNCH_TIMEOUT_SEC", 3.0)
    tv.launch_delay = 0.6  # the TV answers once the app has started
    client().launch("837", content_id=YOUTUBE_ID, media_type="live")
    client().launch("12")
    assert len(tv.posts()) == 2


def test_a_launch_that_never_answers_still_times_out(tv, monkeypatch):
    from jarvis.devices import roku
    monkeypatch.setattr(roku, "LAUNCH_TIMEOUT_SEC", 0.2)
    tv.launch_delay = 0.6
    with pytest.raises(roku.RokuUnreachable):
        client().launch("12")


def test_media_player_reports_state_and_the_players_app(tv):
    tv.player = ("play", "837")
    state = client().media_player()
    assert (state.state, state.app_id) == ("play", "837")


def test_media_player_with_nothing_open(tv):
    state = client().media_player()
    assert state.state == "none" and state.app_id is None


# --- play ------------------------------------------------------------------------------------------

def test_play_opens_the_video_in_the_tvs_youtube_app_and_confirms_playback(tv, mock_config):
    tv.player_after_launch = ("play", "837")
    result = run(mock_config, action="play", link=f"https://youtu.be/{YOUTUBE_ID}")
    assert result.success
    assert tv.posts() == [f"/launch/837?contentId={YOUTUBE_ID}&mediaType=live"]
    assert "playing" in result.reply_text.lower() and "not confirmed" not in result.reply_text.lower()


def test_play_uses_the_app_id_the_tv_reports(tv, mock_config):
    tv.apps = [("4242", "appl", "YouTube")]
    tv.player_after_launch = ("play", "4242")
    assert run(mock_config, action="play", link=f"https://youtu.be/{YOUTUBE_ID}").success
    assert tv.posts() == [f"/launch/4242?contentId={YOUTUBE_ID}&mediaType=live"]


def test_play_without_a_playing_player_is_reported_as_unconfirmed_not_failed(tv, mock_config):
    tv.player = ("none", "")
    result = run(mock_config, action="play", link="https://www.netflix.com/title/80057281")
    assert result.success
    assert tv.posts() == ["/launch/12?contentId=80057281&mediaType=movie"]
    assert "not confirmed" in result.reply_text.lower()
    assert "who" in result.reply_text.lower()  # Netflix may be asking who is watching


def test_another_apps_player_does_not_count_as_confirmation(tv, mock_config):
    tv.player = ("play", "12")
    result = run(mock_config, action="play", link=f"https://youtu.be/{YOUTUBE_ID}")
    assert result.success and "not confirmed" in result.reply_text.lower()


def test_the_app_already_playing_something_else_is_not_confirmation(tv, mock_config):
    tv.player = ("play", "837")  # an earlier video keeps playing; the deep link changes nothing
    result = run(mock_config, action="play", link=f"https://youtu.be/{YOUTUBE_ID}")
    assert result.success and "not confirmed" in result.reply_text.lower()


@pytest.mark.parametrize("link", [
    f"https://www.youtube.com./watch?v={YOUTUBE_ID}", f"https://music.youtube.com/watch?v={YOUTUBE_ID}",
    f"https://www.youtube.com/v/{YOUTUBE_ID}", "https://www.netflix.com/GB/title/80057281",
])
def test_less_common_link_forms_are_read(link):
    from jarvis.devices.roku import parse_link
    assert parse_link(link) is not None


def test_play_never_echoes_the_link_or_id(tv, mock_config):
    tv.player = ("play", "837")
    result = run(mock_config, action="play", link=f"https://youtu.be/{YOUTUBE_ID}")
    assert YOUTUBE_ID not in result.reply_text and "youtu" not in result.reply_text.replace("YouTube", "")


def test_play_when_the_app_is_not_installed_says_so_and_sends_nothing(tv, mock_config):
    tv.apps = [("12", "appl", "Netflix")]
    result = run(mock_config, action="play", link=f"https://youtu.be/{YOUTUBE_ID}")
    assert not result.success and "YouTube" in result.reply_text
    assert tv.posts() == []


def test_play_refuses_an_unsupported_link_without_touching_the_tv(tv, mock_config):
    result = run(mock_config, action="play", link="https://example.com/video/1")
    assert not result.success and tv.requests == []


def test_play_without_a_link_uses_the_copied_link(tv, mock_config, clipboard):
    clipboard.text = f"https://www.youtube.com/watch?v={YOUTUBE_ID}"
    tv.player_after_launch = ("play", "837")
    result = run(mock_config, action="play")
    assert result.success
    assert tv.posts() == [f"/launch/837?contentId={YOUTUBE_ID}&mediaType=live"]


def test_play_without_a_link_and_nothing_usable_copied_asks_for_one(tv, mock_config, clipboard):
    clipboard.text = "my private shopping list"
    result = run(mock_config, action="play")
    assert not result.success and "link" in result.reply_text.lower()
    assert "shopping" not in result.reply_text and tv.requests == []


def test_play_is_routine(mock_config):
    from jarvis.tools.confirmation import SafetyTier, evaluate_safety
    from jarvis.tools.builtin.tv_control import TvControlTool
    safety = evaluate_safety("tvControl", {"action": "play", "link": f"https://youtu.be/{YOUTUBE_ID}"},
                             mock_config, tool=TvControlTool())
    assert safety.tier == SafetyTier.SAFE


def test_play_and_search_record_the_tv_but_not_the_link_or_title(tv, mock_config):
    import json
    from jarvis.memory.desktop_referents import format_for_model, get_desktop_referents, others_for_request
    get_desktop_referents().clear()
    tv.player = ("play", "837")
    run(mock_config, action="play", link=f"https://youtu.be/{YOUTUBE_ID}")
    run(mock_config, action="search", text="Secret Title")
    others = get_desktop_referents().others(max_age_sec=300)
    shown = format_for_model([], others=others) + json.dumps(others_for_request(others))
    assert [(e.device, e.last_action) for e in others] == [("tv", "search")]
    assert YOUTUBE_ID not in shown and "Secret" not in shown
    get_desktop_referents().clear()


# --- search ----------------------------------------------------------------------------------------

def test_search_opens_the_tvs_search_with_the_title_without_choosing(tv, mock_config):
    result = run(mock_config, action="search", text="Dune Part Two")
    assert result.success
    assert tv.posts() == ["/search/browse?keyword=Dune+Part+Two"]
    assert tv.keys() == []


def test_search_text_cannot_add_parameters(tv, mock_config):
    assert run(mock_config, action="search", text="dune&launch=12").success
    from urllib.parse import parse_qs, urlparse
    (path,) = [p for m, p in tv.requests if m == "POST"]
    assert parse_qs(urlparse(path).query) == {"keyword": ["dune&launch=12"]}


def test_search_never_echoes_the_title(tv, mock_config):
    result = run(mock_config, action="search", text="Breaking Bad")
    assert result.success and "Breaking" not in result.reply_text


@pytest.mark.parametrize("text", [None, "", "x" * 101, "bad\ttext"])
def test_search_with_unusable_text_sends_nothing(tv, mock_config, text):
    result = run(mock_config, action="search", text=text)
    assert not result.success and tv.posts() == []
