from bilibili_api import Credential, ResourceType
from bilibili_api.channel_series import ChannelSeriesType

from videoflow.downloader import _parse_bilibili_link, _parse_lists_link


def test_parse_space_lists_season_link():
    credential = Credential()
    obj = _parse_lists_link(
        "https://space.bilibili.com/525307767/lists/8543238?type=season",
        credential,
    )

    assert obj is not None
    assert obj.get_type() == ChannelSeriesType.SEASON
    assert obj.get_id() == 8543238


def test_parse_bilibili_link_routes_lists_season_to_channel_series():
    import asyncio

    obj, resource_type = asyncio.run(
        _parse_bilibili_link(
            "https://space.bilibili.com/525307767/lists/8543238?type=season",
            Credential(),
        )
    )

    assert resource_type == ResourceType.CHANNEL_SERIES
    assert obj.get_type() == ChannelSeriesType.SEASON
