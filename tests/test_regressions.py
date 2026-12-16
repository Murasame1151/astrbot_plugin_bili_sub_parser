"""Offline tests: python -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, patch

# Stub the platform and media backends, not the polling or download logic.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
PKG = ROOT.name
from importlib import import_module

models = import_module(f'{PKG}.core.models')
stubs = {name: MagicMock() for name in ('astrbot.api', 'astrbot.core.star', 'aiohttp')}
for name in ('bilibili.client', 'bilibili.parser', 'bilibili.media', 'services.sender',
             'services.ai_summary', 'core.data_manager'):
    stubs[f'{PKG}.{name}'] = MagicMock()
stubs[f'{PKG}.bilibili.media'].generate_file_name.side_effect = lambda url, suffix: url + suffix
with patch.dict(sys.modules, stubs):
    Listener = import_module(f'{PKG}.services.listener').DynamicListener
    downloads = import_module(f'{PKG}.bilibili.downloader')
sys.path.pop(0)


class Polling(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sub = models.SubscriptionRecord(uid=1)
        async def save(user, uid, ids):
            for item in ids:
                self.sub.record_dynamic(item, 4)
        async def live(user, uid, state):
            self.sub.is_live = state
        db = Obj(record_dynamics=save, update_live_status=live, update_last_matched=AsyncMock())
        sender = Obj(enabled=True, push_header=True, deliver=AsyncMock())
        parser = Obj(parse_live_start=AsyncMock(return_value=Obj(dyn_id='start')),
                     parse_live_end=lambda *a, **kw: Obj(dyn_id='end'))
        self.listener = Listener(None, db, None, parser, sender, None, {}, startup_ts=1)
        self.listener.find_latest_matched_message = lambda *args, **kw: None
        self.listener._parse_and_filter_dynamics = lambda d, s, **kw: [
            Obj(dyn_id=x['id_str'], has_item=lambda: True)
            for x in self.listener._get_dynamic_items(d, s)]
        self.send = self.listener.deliver_dynamic_candidate = AsyncMock(return_value=True)

    async def poll(self, count):
        data = {'items': [dict(id_str=str(i), modules={}) for i in range(count, 0, -1)]}
        await self.listener._check_single_up('group', self.sub, data, shared_payload=True)

    async def test_limit_preserves_newest(self):
        await self.poll(7)
        self.assertEqual(self.sub.last, '5')
        await self.poll(7)
        await self.poll(7)
        self.assertEqual([c.kwargs['candidate'].dyn_id for c in self.send.await_args_list],
                         list('1234567'))

    async def test_retry_in_order(self):
        self.send.side_effect = [False, True, True]
        await self.poll(2)
        self.assertFalse(self.sub.last)
        await self.poll(2)
        self.assertEqual(self.sub.last, '2')
        self.assertEqual(self.send.await_count, 3)

    async def test_bounded_retry(self):
        self.send.side_effect = [False, False, False, True]
        for _ in range(3):
            await self.poll(2)
        self.assertEqual(self.sub.last, '2')

    async def test_disabled(self):
        self.listener.sender.enabled = False
        await self.poll(7)
        self.send.assert_not_awaited()
        self.assertEqual(self.sub.last, '7')

    async def test_live_retries_both_transitions(self):
        for status in (1, 0):
            for success in (False, True):
                self.listener.sender.deliver.return_value = Obj(any_sent=success)
                await self.listener._handle_live_status('group', self.sub,
                    dict(live_status=status, live_time=2, room_id=1))
                self.assertEqual(self.sub.is_live, bool(status) if success else not status)

    async def test_live_bounded_retry(self):
        self.listener.sender.deliver.return_value = Obj(any_sent=False, should_retry=True)
        for _ in range(2):
            await self.listener._handle_live_status('group', self.sub, dict(live_status=1, live_time=2, room_id=1))
            self.assertFalse(self.sub.is_live)
        await self.listener._handle_live_status('group', self.sub, dict(live_status=1, live_time=2, room_id=1))
        self.assertTrue(self.sub.is_live)

    async def test_live_start_noop_syncs_state(self):
        self.listener.sender.deliver.return_value = Obj(any_sent=False, should_retry=False)
        await self.listener._handle_live_status('group', self.sub, dict(live_status=1, live_time=2, room_id=1))
        self.assertTrue(self.sub.is_live)

    async def test_media_only_noop_does_not_retry_or_block(self):
        self.listener.deliver_dynamic_candidate = Listener.deliver_dynamic_candidate.__get__(self.listener, Listener)
        self.listener.parser.parse_dynamic_item = AsyncMock(side_effect=lambda item: models.ParseResult(kind='draw', dyn_id=item['id_str']))
        self.listener._check_atall_permission = AsyncMock(return_value=False)
        self.listener.sender = Obj(enabled=True, push_header=False, push_preview_card=False, push_parsed_media=True,
                                   deliver=AsyncMock(return_value=Obj(any_sent=False, should_retry=False)))
        self.listener._parse_and_filter_dynamics = lambda d, s, **kw: [
            models.DynamicCandidate(dyn_id=x['id_str'], raw_item=x, dyn_type='DYNAMIC_TYPE_WORD')
            for x in self.listener._get_dynamic_items(d, s)]
        await self.poll(2)
        self.assertEqual(self.sub.last, '2')
        self.assertEqual(self.listener._failures, {})


class Download(unittest.IsolatedAsyncioTestCase):
    async def test_missing_head_size(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dl = downloads.BiliDownloader(root)
            dl.max_size_bytes = 10
            dl.probe_size = AsyncMock(return_value=0)
            def download(url, *, file_name, **kwargs):
                path = root / file_name
                path.write_bytes(b'123456')
                return Obj(get_path=AsyncMock(return_value=path))
            dl.download = download
            output = root / 'out.mp4'
            with self.assertRaises(models.SizeLimitError):
                await dl.download_av_and_merge('video', 'audio', output_path=output)
            self.assertFalse(output.exists())
            dl.max_size_bytes = 12
            async def merge(**kw):
                kw['output_path'].write_bytes(b'x' * 13)
            with patch.object(downloads, 'merge_av', merge):
                with self.assertRaises(models.SizeLimitError):
                    await dl.download_av_and_merge('video', 'audio', output_path=output)
            self.assertFalse(output.exists())


class Filters(unittest.TestCase):
    def setUp(self):
        self.sender = Obj(push_header=True, push_preview_card=False, push_parsed_media=False)
        self.ai = Obj(enabled=False)
        self.listener = Listener(None, None, None, None, self.sender, self.ai, {}, startup_ts=100)
        self.sub = models.SubscriptionRecord(uid=1)
        self.major = {"archive": {"title": "news", "desc": "details", "bvid": "BV1"}}
        self.item = {"type": "DYNAMIC_TYPE_AV", "id_str": "10", "modules": {
            "module_author": {"name": "user", "pub_ts": 90},
            "module_dynamic": {"desc": {"text": "post"}, "major": self.major}}}
        self.data = {"items": [self.item]}

    def test_shared_fields_independent_rules(self):
        cache = {}
        find = self.listener.find_latest_matched_dynamic
        self.sub.include_regex = ["title:news"]
        with patch.object(self.listener, '_extract_candidate', wraps=self.listener._extract_candidate) as extract:
            self.assertEqual(find(self.data, self.sub, basics=cache).text, 'post\ndetails')
            other = models.SubscriptionRecord(uid=1, filter_regex=['body:details'])
            self.assertIsNone(find(self.data, other, basics=cache))
            self.assertEqual(extract.call_count, 1)
        self.sub.include_regex = ['body:news']
        self.assertIsNone(find(self.data, self.sub))

    def test_forward_lottery(self):
        self.item['type'] = 'DYNAMIC_TYPE_FORWARD'
        self.major.clear()
        self.item['orig'] = {'modules': {'module_dynamic': {'major': {'opus': {
            'title': 'original', 'summary': {'rich_text_nodes': [{'text': '互动抽奖'}]}}}}}}
        self.sub.filter_regex = ['body:original']
        find = self.listener.find_latest_matched_dynamic
        self.assertIn('original', find(self.data, self.sub).text)
        self.sub.filter_types = ['forward_lottery']
        self.assertIsNone(find(self.data, self.sub))

    def test_startup_and_preview(self):
        result = self.listener._parse_and_filter_dynamics(self.data, self.sub, min_pub_ts=100)
        self.assertEqual(result[0].reason, 'before_startup')
        self.assertEqual(self.listener.find_latest_matched_message(self.data, self.sub).dyn_id, '10')

    def test_header_only(self):
        cand = self.listener.find_latest_matched_dynamic(self.data, self.sub)
        fast = self.listener._header_only_result
        self.assertEqual(fast(cand).url, 'https://www.bilibili.com/video/BV1')
        for extra in ('push_preview_card', 'push_parsed_media'):
            setattr(self.sender, extra, True)
            self.assertIsNone(fast(cand))
            setattr(self.sender, extra, False)
        self.ai.enabled = True
        self.assertIsNone(fast(cand))
        self.ai.enabled = False
        legacy_article = models.DynamicCandidate(
            dyn_id='20', raw_item={'modules': {'module_dynamic': {'major': {'type': 'MAJOR_TYPE_ARTICLE'}}}},
            dyn_type='DYNAMIC_TYPE_ARTICLE', url='https://www.bilibili.com/read/cv123', author_name='user')
        self.assertEqual(fast(legacy_article).url, 'https://www.bilibili.com/read/cv123')

    def test_types(self):
        for kind, rule in [('AV', 'video'), ('ARTICLE', 'article'), ('DRAW', 'draw'), ('WORD', 'draw'), ('FORWARD', 'forward')]:
            self.item['type'] = 'DYNAMIC_TYPE_' + kind
            self.sub.filter_types = [rule]
            self.assertIsNone(self.listener.find_latest_matched_dynamic(self.data, self.sub))

    def test_migration(self):
        utils = import_module(f'{PKG}.core.utils')
        cfg = {'only_push_after_startup': False, 'reuse_parser_credential': False,
               'push_header': False, 'dynamic_limit': 2, 'push_sub_settings': {'dynamic_limit': 7}}
        self.assertTrue(utils.migrate_v2_config(cfg))
        self.assertFalse(utils.migrate_v2_config(cfg))
        push = utils.get_settings(cfg, 'push_sub_settings')
        self.assertEqual(push['dynamic_limit'], 7)
        self.assertFalse(push['push_header'])
        self.assertEqual(push['startup_catchup_minutes'], -1)
        self.assertFalse(cfg['auth_network_settings']['reuse_external_cookie'])
