"""rule34.us: the post page embeds its video directly (<video><source src=....mp4>); the mp4 is fetched as it is."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
import downloadContent as dc  # noqa: E402


class El:
    def __init__(self, **attrs):
        self.attrs = attrs

    def get_attribute(self, name):
        return self.attrs.get(name)


class Driver:
    def __init__(self, sources=(), videos=()):
        self.sources, self.videos, self.got = list(sources), list(videos), None

    def get(self, url):
        self.got = url

    def find_elements(self, _by, selector):
        return self.sources if selector == 'video source' else self.videos


MP4 = El(src='https://video.rule34.us/images/b9/49/x.mp4', type='video/mp4')
WEBM = El(src='https://video.rule34.us/images/b9/49/x.webm', type='video/webm')


class Rule34UsTests(unittest.TestCase):
    def run_handler(self, driver):
        with mock.patch.object(dc.time, 'sleep'), mock.patch.object(dc, '_direct_fetch', return_value=True) as fetch:
            ok = dc.download_rule34us(driver, 'https://rule34.us/index.php?r=posts/view&id=1', '/tmp/x')
        return ok, fetch

    def test_the_site_is_known_and_has_a_handler(self):
        self.assertEqual(dc.check_domain('https://rule34.us/index.php?r=posts/view&id=1'), 'rule34.us')
        self.assertIs(dc.DOMAIN_HANDLERS['rule34.us'], dc.download_rule34us)

    def test_the_mp4_is_fetched_even_when_the_webm_is_listed_first(self):
        ok, fetch = self.run_handler(Driver(sources=[WEBM, MP4]))
        self.assertTrue(ok)
        self.assertEqual(fetch.call_args.args[0], 'https://video.rule34.us/images/b9/49/x.mp4')
        self.assertEqual(fetch.call_args.args[3], {'Referer': 'https://rule34.us/'})

    def test_a_webm_only_page_still_downloads(self):
        ok, fetch = self.run_handler(Driver(sources=[WEBM]))
        self.assertEqual(fetch.call_args.args[0], 'https://video.rule34.us/images/b9/49/x.webm')

    def test_a_video_tag_with_its_own_src_is_used_when_there_are_no_source_children(self):
        ok, fetch = self.run_handler(Driver(videos=[El(src='https://video.rule34.us/images/a/b/y.mp4')]))
        self.assertEqual(fetch.call_args.args[0], 'https://video.rule34.us/images/a/b/y.mp4')

    def test_an_image_post_is_not_a_video_and_downloads_nothing(self):
        ok, fetch = self.run_handler(Driver())
        self.assertFalse(ok)
        fetch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
