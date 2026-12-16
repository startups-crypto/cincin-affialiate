"""Public social statistics via Apify. Network calls never expose credentials."""
import asyncio
import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlparse
import requests
from core import iso, now

PLATFORMS={'youtube':'▶️ YouTube Shorts','tiktok':'🎵 TikTok','instagram':'📸 Instagram Reels'}

class SocialUnavailable(ValueError): pass

def profile_name(platform,text):
    value=text.strip()
    if value.startswith('@'):value=value[1:]
    elif '://' in value:
        p=urlparse(value)
        hosts={'tiktok':('tiktok.com','www.tiktok.com'),'instagram':('instagram.com','www.instagram.com')}
        if p.scheme!='https' or p.hostname not in hosts[platform] or p.username or p.password:
            raise ValueError('Отправьте HTTPS-ссылку на профиль выбранной площадки.')
        value=p.path.strip('/').lstrip('@')
    if not re.fullmatch(r'[A-Za-z0-9_.]{1,30}',value) or value.lower() in ('reel','reels','p','explore','video'):
        raise ValueError('Нужна ссылка на профиль или @имя, а не на публикацию.')
    return value.lower()

def publication(platform,url):
    p=urlparse(url.strip())
    if p.scheme!='https' or p.username or p.password:raise ValueError('Отправьте полную HTTPS-ссылку на ролик.')
    if platform=='tiktok' and p.hostname in ('tiktok.com','www.tiktok.com','m.tiktok.com'):
        m=re.fullmatch(r'/@([A-Za-z0-9_.]+)/video/(\d{10,25})/?',p.path)
        if m:return 'tt_'+m[2],f'https://www.tiktok.com/@{m[1]}/video/{m[2]}'
    if platform=='instagram' and p.hostname in ('instagram.com','www.instagram.com'):
        m=re.fullmatch(r'/(?:reel|reels)/([A-Za-z0-9_-]{5,20})/?',p.path)
        if m:return 'ig_'+m[1],'https://www.instagram.com/reel/'+m[1]+'/'
    raise ValueError('Нужна прямая ссылка на ролик выбранной площадки. Для TikTok: tiktok.com/@имя/video/…; для Reels: instagram.com/reel/…')

def resolve_tiktok_url(url):
    current=url.strip()
    allowed={'vm.tiktok.com','vt.tiktok.com','www.tiktok.com','tiktok.com','m.tiktok.com'}
    for _ in range(5):
        p=urlparse(current)
        if p.scheme!='https' or p.hostname not in allowed or p.username or p.password or p.port not in (None,443):
            raise ValueError('Нужна публичная HTTPS-ссылка TikTok.')
        try:
            return publication('tiktok',current)[1]
        except ValueError:pass
        try:
            with requests.get(current,allow_redirects=False,stream=True,timeout=(8,15)) as response:
                if response.status_code not in (301,302,303,307,308):break
                from urllib.parse import urljoin
                current=urljoin(current,response.headers.get('Location',''))
        except requests.RequestException:break
    raise ValueError('Не удалось раскрыть короткую ссылку. Откройте ролик в браузере и скопируйте tiktok.com/@имя/video/…')

def account_key(platform,remote_id):
    return hashlib.sha256((platform+':'+str(remote_id)).encode()).hexdigest()[:24]

def count(value):
    if isinstance(value,bool) or not isinstance(value,(int,str)) or not re.fullmatch(r'\d+',str(value)):
        raise SocialUnavailable('Площадка не вернула достоверный счётчик просмотров. Попробуйте позже.')
    return int(value)

def normalize_video(platform,item):
    if item.get('error') or item.get('errorDescription'):raise SocialUnavailable('Ролик недоступен для проверки. Попробуйте позже.')
    if platform=='tiktok':
        if item.get('isSlideshow') or item.get('isStory'):raise SocialUnavailable('Принимаются видеоролики, а не Stories или слайд-шоу.')
        author=item.get('authorMeta') or {}
        raw_id=str(item.get('id',''))
        username=author.get('name','');remote_id=author.get('id')
        url=item.get('webVideoUrl') or f'https://www.tiktok.com/@{username}/video/{raw_id}'
        vid,canonical=publication(platform,url)
        if vid!='tt_'+raw_id:raise SocialUnavailable('Не совпадает идентификатор ролика.')
        published=item.get('createTimeISO')
        if not published and item.get('createTime'):published=datetime.fromtimestamp(int(item['createTime']),timezone.utc).isoformat()
        views=count(item.get('playCount'))
        description=item.get('text')
        duration=(item.get('videoMeta') or {}).get('duration')
    else:
        raw_id=str(item.get('shortCode',''))
        url=item.get('url') or 'https://www.instagram.com/reel/'+raw_id+'/'
        # Instagram may expose the same Reel via /p/ in its response. User input remains /reel/.
        parsed=urlparse(url)
        if parsed.hostname in ('www.instagram.com','instagram.com') and parsed.path.startswith('/p/'):
            url='https://www.instagram.com/reel/'+parsed.path.split('/')[2]+'/'
        vid,canonical=publication(platform,url)
        if raw_id and vid!='ig_'+raw_id:raise SocialUnavailable('Не совпадает идентификатор Reels.')
        username=item.get('ownerUsername','');remote_id=item.get('ownerId')
        published=item.get('timestamp')
        # Keep one well-defined metric: plays. Missing plays is not zero and must not fall back to a different metric.
        views=count(item.get('videoPlayCount'))
        description=item.get('caption');duration=item.get('videoDuration')
    if not remote_id or not username or not isinstance(description,str) or not published:
        raise SocialUnavailable('Не хватает данных об авторе, описании или дате ролика. Начисления сохранены; повторите проверку позже.')
    try:
        dt=datetime.fromisoformat(published.replace('Z','+00:00'))
        if dt.tzinfo is None:raise ValueError()
    except (ValueError,TypeError):raise SocialUnavailable('Площадка вернула некорректную дату публикации.') from None
    return {'id':vid,'url':canonical,'platform':platform,'account_id':account_key(platform,remote_id),'username':username,
            'snippet':{'channelId':account_key(platform,remote_id),'title':description[:160] or 'Ролик','description':description,'publishedAt':dt.isoformat()},
            'statistics':{'viewCount':views},'status':{'privacyStatus':'public'},'duration':duration}

def video_url(video):
    keys=video.keys()
    return video['url'] if 'url' in keys and video['url'] else 'https://youtube.com/shorts/'+video['id']

def stored_url(store,video):
    rows=store.rows('SELECT url FROM video_sources WHERE video_id=?',(video['id'],))
    return rows[0]['url'] if rows else video_url(video)

class Apify:
    def __init__(self,store,settings):
        self.store=store;self.settings=settings;self.lock=asyncio.Lock()

    @property
    def enabled(self):return self.settings.apify_enabled and bool(self.settings.apify_token)

    def request(self,method,path,**kwargs):
        try:
            r=requests.request(method,'https://api.apify.com/v2/'+path,headers={'Authorization':'Bearer '+self.settings.apify_token},timeout=(10,35),**kwargs)
            if not r.ok:raise SocialUnavailable('Apify недоступен или исчерпан лимит. Статистика сохранена; попробуйте позже.')
            return r.json()
        except (requests.RequestException,ValueError) as e:
            if isinstance(e,SocialUnavailable):raise
            raise SocialUnavailable('Не удалось получить данные Apify. Последняя статистика сохранена.') from None

    async def run(self,actor,payload,ttl=300):
        if not self.enabled:raise SocialUnavailable('Сбор статистики этой площадки пока не подключён.')
        key=hashlib.sha256(json.dumps([actor,payload],sort_keys=True).encode()).hexdigest()
        async with self.lock:
            job=self.store.one('SELECT * FROM social_runs WHERE cache_key=?',(key,))
            if job and job['result'] and (now()-datetime.fromisoformat(job['updated'])).total_seconds()<ttl:
                return json.loads(job['result'])
            if not job or job['result'] or job['status'] in ('FAILED','ABORTED','TIMED-OUT'):
                today=now().date().isoformat()
                reserved=self.store.one('SELECT COALESCE(SUM(reserved),0) n FROM social_spend WHERE day=?',(today,))['n']
                cap=self.settings.apify_run_cap
                if reserved+cap>self.settings.apify_daily_cap+1e-9:
                    raise SocialUnavailable('Дневной лимит сбора статистики исчерпан. Данные сохранены; проверка продолжится позже.')
                # Reserve before network I/O, including uncertain starts: a retry cannot overspend the local limit.
                spend_id=self.store.run('INSERT INTO social_spend(day,reserved) VALUES(?,?)',(today,cap)).lastrowid
                data=await asyncio.to_thread(self.request,'POST','acts/'+actor.replace('/','~')+'/runs',params={'maxTotalChargeUsd':cap,'timeout':180},json=payload)
                run=data['data']
                self.store.run('INSERT INTO social_runs VALUES(?,?,?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET run_id=excluded.run_id,status=excluded.status,result=NULL,updated=excluded.updated,spend_id=excluded.spend_id',(key,run['id'],actor,run['status'],None,iso(),spend_id))
                job=self.store.one('SELECT * FROM social_runs WHERE cache_key=?',(key,))
            run_id=job['run_id']
            for _ in range(5):
                data=await asyncio.to_thread(self.request,'GET','actor-runs/'+run_id,params={'waitForFinish':10})
                run=data['data'];status=run['status']
                self.store.run('UPDATE social_runs SET status=?,updated=? WHERE cache_key=?',(status,iso(),key))
                if status in ('SUCCEEDED','FAILED','ABORTED','TIMED-OUT') and isinstance(run.get('usageTotalUsd'),(int,float)) and run['usageTotalUsd']>=0:
                    self.store.run('UPDATE social_spend SET reserved=? WHERE rowid=?',(run['usageTotalUsd'],job['spend_id']))
                if status=='SUCCEEDED':
                    items=await asyncio.to_thread(self.request,'GET','datasets/'+run['defaultDatasetId']+'/items',params={'clean':'true','limit':100})
                    if not isinstance(items,list):raise SocialUnavailable('Apify вернул некорректный результат.')
                    self.store.run('UPDATE social_runs SET result=?,updated=? WHERE cache_key=?',(json.dumps(items),iso(),key))
                    return items
                if status in ('FAILED','ABORTED','TIMED-OUT'):raise SocialUnavailable('Сбор статистики не завершился. Повторите проверку позже.')
                await asyncio.sleep(2)
            raise SocialUnavailable('Apify ещё проверяет ссылку. Повторите отправку через минуту — повторный запуск не потребуется.')

    async def profile(self,platform,name):
        name=profile_name(platform,name)
        if platform=='tiktok':
            items=await self.run(self.settings.apify_tiktok_actor,{'profiles':[name],'resultsPerPage':1,'scrapeAdditionalAuthorMeta':True,'shouldDownloadVideos':False,'shouldDownloadCovers':False})
            author=next((i.get('authorMeta') for i in items if (i.get('authorMeta') or {}).get('name','').lower()==name),None)
            if not author:raise SocialUnavailable('Профиль не найден. TikTok-аккаунт должен быть публичным и содержать хотя бы один ролик.')
            remote_id=author.get('id');bio=author.get('signature');title=author.get('nickName') or name
            url='https://www.tiktok.com/@'+name
        else:
            items=await self.run(self.settings.apify_instagram_profile_actor,{'usernames':[name],'includeAboutSection':False})
            author=next((i for i in items if i.get('username','').lower()==name),None)
            if not author or author.get('private'):raise SocialUnavailable('Нужен доступный публичный Instagram-профиль.')
            remote_id=author.get('id');bio=author.get('biography');title=author.get('fullName') or name
            url='https://www.instagram.com/'+name+'/'
        if platform=='tiktok' and author.get('privateAccount'):raise SocialUnavailable('Нужен публичный TikTok-аккаунт.')
        if not remote_id or not isinstance(bio,str):raise SocialUnavailable('Не удалось прочитать описание профиля.')
        return {'id':account_key(platform,remote_id),'remote_id':str(remote_id),'username':name,'title':title,'bio':bio,'url':url}

    async def videos(self,platform,urls,ttl=300):
        canonical=[publication(platform,url)[1] for url in urls]
        if platform=='tiktok':
            actor=self.settings.apify_tiktok_actor
            payload={'postURLs':canonical,'shouldDownloadVideos':False,'shouldDownloadCovers':False,'scrapeRelatedVideos':False,'commentsPerPost':0}
        else:
            actor=self.settings.apify_instagram_actor
            payload={'username':canonical,'resultsLimit':1,'includeTranscript':False,'includeDownloadedVideo':False,'includeSharesCount':False}
        items=await self.run(actor,payload,ttl)
        expected={publication(platform,url)[0] for url in canonical};result=[]
        for item in items:
            if item.get('error'):continue
            normalized=normalize_video(platform,item)
            if normalized['id'] not in expected:raise SocialUnavailable('Apify вернул чужой ролик; обновление отменено.')
            result.append(normalized)
        return result
