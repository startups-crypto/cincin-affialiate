import unittest
from unittest.mock import Mock,patch
from dataclasses import replace
from core import Store
from settings import Settings
from social import publication,profile_name,normalize_video,SocialUnavailable,Apify,account_key

def tt(views=250000):
    return {'id':'7534061113365859586','webVideoUrl':'https://www.tiktok.com/@creator/video/7534061113365859586','authorMeta':{'id':'123','name':'creator','signature':'CINCIN-code'},'createTimeISO':'2026-12-16T10:00:00Z','text':'https://partner.test/a','playCount':views,'videoMeta':{'duration':20}}

def ig(views=350000):
    return {'shortCode':'ABC_def123','url':'https://www.instagram.com/reel/ABC_def123/','ownerId':'321','ownerUsername':'creator','caption':'https://partner.test/a','timestamp':'2026-12-16T10:00:00Z','videoPlayCount':views}

class SocialParsingTests(unittest.TestCase):
    def test_platform_and_tracking_query_canonicalization(self):
        self.assertEqual(publication('instagram','https://www.instagram.com/reel/ABC_def123/?igsh=abc')[0],'ig_ABC_def123')
        self.assertEqual(publication('tiktok',tt()['webVideoUrl'])[0],'tt_7534061113365859586')
    def test_rejects_wrong_platform_lookalikes_and_private_network(self):
        for url in ('https://www.instagram.com.attacker.test/reel/ABC_def123/','https://127.0.0.1/reel/ABC_def123/','https://user@www.instagram.com/reel/ABC_def123/','http://www.instagram.com/reel/ABC_def123/'):
            with self.assertRaises(ValueError):publication('instagram',url)
        with self.assertRaises(ValueError):publication('tiktok',ig()['url'])
    def test_profiles_cannot_be_publications(self):
        self.assertEqual(profile_name('tiktok','https://www.tiktok.com/@Creator'),'creator')
        with self.assertRaises(ValueError):profile_name('instagram',ig()['url'])
    def test_normalized_identity_and_counts(self):
        a=normalize_video('tiktok',tt());b=normalize_video('instagram',ig())
        self.assertEqual(a['account_id'],account_key('tiktok','123'))
        self.assertEqual(b['statistics']['viewCount'],350000)
        self.assertNotEqual(a['id'],b['id'])
    def test_missing_counts_never_default_to_zero_or_other_metric(self):
        for data,platform in ((tt(None),'tiktok'),(ig(None),'instagram'),(tt(-1),'tiktok')):
            data['videoViewCount']=999
            with self.assertRaises(SocialUnavailable):normalize_video(platform,data)
        self.assertEqual(normalize_video('tiktok',tt(0))['statistics']['viewCount'],0)
    def test_missing_identity_or_description_is_rejected(self):
        data=tt();data['authorMeta'].pop('id')
        with self.assertRaises(SocialUnavailable):normalize_video('tiktok',data)
        data=ig();data.pop('caption')
        with self.assertRaises(SocialUnavailable):normalize_video('instagram',data)

class ApifyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store=Store(':memory:');self.addCleanup(self.store.db.close)
        self.api=Apify(self.store,Settings(apify_enabled=True,apify_token='secret'))
    def request(self,method,path,**kw):
        if method=='POST':return {'data':{'id':'run1','status':'RUNNING'}}
        if path.startswith('actor-runs/'):return {'data':{'status':'SUCCEEDED','defaultDatasetId':'ds'}}
        return [tt()]
    async def test_cached_result_does_not_charge_again(self):
        self.api.request=Mock(side_effect=self.request)
        a=await self.api.videos('tiktok',[tt()['webVideoUrl']]);await self.api.videos('tiktok',[tt()['webVideoUrl']])
        self.assertEqual(a[0]['statistics']['viewCount'],250000)
        self.assertEqual(self.store.one('SELECT count(*) n FROM social_spend')['n'],1)
    async def test_pending_run_reused_after_restart(self):
        self.api.request=Mock(side_effect=self.request)
        await self.api.videos('tiktok',[tt()['webVideoUrl']])
        self.store.run('UPDATE social_runs SET result=NULL,status=\'RUNNING\'')
        self.api.request.reset_mock()
        await self.api.videos('tiktok',[tt()['webVideoUrl']])
        self.assertFalse(any(c.args[0]=='POST' for c in self.api.request.call_args_list))
    async def test_daily_cap_blocks_before_network(self):
        self.api.settings=replace(self.api.settings,apify_daily_cap=.10)
        self.store.run("INSERT INTO social_spend VALUES(date('now'),.10)")
        self.api.request=Mock()
        with self.assertRaises(SocialUnavailable):await self.api.videos('tiktok',[tt()['webVideoUrl']])
        self.api.request.assert_not_called()
    async def test_unexpected_video_not_credited(self):
        self.api.request=Mock(side_effect=self.request)
        with self.assertRaises(SocialUnavailable):await self.api.videos('tiktok',['https://www.tiktok.com/@creator/video/7534061113365859587'])
    async def test_uncertain_start_reserves_budget(self):
        self.api.request=Mock(side_effect=SocialUnavailable('timeout'))
        with self.assertRaises(SocialUnavailable):await self.api.videos('tiktok',[tt()['webVideoUrl']])
        self.assertEqual(self.store.one('SELECT count(*) n FROM social_spend')['n'],1)

class LinkResolutionTests(unittest.TestCase):
    def test_short_url_cannot_redirect_to_private_network(self):
        from social import resolve_tiktok_url
        response=Mock(status_code=302,headers={'Location':'https://127.0.0.1/internal'})
        response.__enter__=Mock(return_value=response);response.__exit__=Mock()
        with patch('social.requests.get',return_value=response) as get:
            with self.assertRaises(ValueError):resolve_tiktok_url('https://vm.tiktok.com/abc/')
            self.assertEqual(get.call_count,1)
    def test_full_url_needs_no_network(self):
        from social import resolve_tiktok_url
        with patch('social.requests.get') as get:
            self.assertEqual(resolve_tiktok_url(tt()['webVideoUrl']),tt()['webVideoUrl'])
            get.assert_not_called()
    def test_instagram_p_alias_for_reel(self):
        data=ig();data['url']='https://www.instagram.com/p/ABC_def123/'
        self.assertEqual(normalize_video('instagram',data)['id'],'ig_ABC_def123')
