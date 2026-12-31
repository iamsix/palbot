import discord
from discord.ext import commands
import asyncio
import aiohttp
import instaloader
import re
from yarl import URL
from io import BytesIO
import subprocess
import xml.etree.ElementTree as ET
import tempfile
from datetime import datetime, timezone
import html

class Pics(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command()
    async def bimage(self, ctx, *, search: str):
        """Google Image Search and return the results in a switchable embed"""
        if ctx.invoked_with.lower() == "gif":
            search += " gif -site:tiktok.com"

        url = "https://api.search.brave.com/res/v1/images/search"
        
        params = {
            "q": search,
            "count": 10,
        }

        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "X-Subscription-Token": self.bot.config.bravesearch
        }

        if ctx.channel.is_nsfw():
            params['safesearch'] = "off"

        
        async with self.bot.session.get(url, params=params, headers=headers) as resp:
            if resp.status != 200:
                print(f"brave image search ", resp.status)
                print(await resp.read())
                return

#            print(resp.url)
            data = await resp.json()
#            print(data)
            if 'results' not in data:
                await ctx.send(f"There are no images of `{search}` on Brave Image Search")
                return

            data = data['results']
            pages = self.bot.utils.Paginator(ctx, data, self.image_callback)
            await pages.start()

    async def image_callback(self, data, pg):
        title = f"{pg + 1}. {data[pg]['title']}"
        title = title[:255]
        e = discord.Embed(title=title, url=data[pg]['url'])
        e.set_image(url=data[pg]['thumbnail']['src'])
        return None, e



    @commands.command(name='image', aliases=['pic', 'gif'])
    async def gimage(self, ctx, *, search: str):
        """Google Image Search and return the results in a switchable embed"""
        if ctx.invoked_with.lower() == "gif":
            search += " gif -site:tiktok.com"

        url = 'https://www.googleapis.com/customsearch/v1'
        params = {'key': self.bot.config.gsearch2, 'cx': self.bot.config.gsearchcx,
                   'q': search, 'searchType': 'image'}
        if not ctx.channel.is_nsfw():
            params['safe'] = "medium"
        
        async with self.bot.session.get(url, params=params) as resp:
            if resp.status != 200:
                print(f"google image search ", resp.status)
                print(await resp.read())
                return

#            print(resp.url)
            data = await resp.json()
#            print(data)
            if 'items' not in data:
                await ctx.send(f"There are no images of `{search}` on Google Image Search")
                return

            data = data['items']
            pages = self.bot.utils.Paginator(ctx, data, self.gimage_callback)
            await pages.start()

    async def gimage_callback(self, data, pg):
        title = f"{pg + 1}. {data[pg]['title']}"
        e = discord.Embed(title=title, url=data[pg]['image']['contextLink'])
        if 'x-raw-image' not in data[pg]['link']:
            e.set_image(url=data[pg]['link'])
        else:
            e.set_image(url=data[pg]['image']['thumbnailLink'])
        return None, e


    @commands.command(name='rpics', aliases=['cats', 'dogs', 'birds', 'sloths', 'rats'])
    async def reddit_pics(self, ctx, *, subreddit: str = ""):
        """Search a subreddit for any image files and return 2 random ones"""

        reddits = {'rpics': 'pics',
                    'cats': 'catpictures+cats',
                    'dogs': 'dogpictures+dogs',
                    'birds': 'birdpics',
                    'sloths': 'sloths',
                    'rats': 'rats'}
        if not subreddit:
            subreddit = reddits[ctx.invoked_with.lower()]
        url = f"https://oauth.reddit.com/r/{subreddit}/?raw_json=1&api_type=json"

        token = await reddittoken(self)
        headers = {'User-Agent': 'Palbot/1.0 by u/mrsix', 'Authorization': "bearer " + token}
        async with self.bot.session.get(url, headers=headers) as resp:
            data = await resp.json()
        if 'data' not in data or not data['data']['children']:
            await ctx.send(f"Failed to load pics for r/{subreddit}")
            return
        catlist = []
        for cat in data['data']['children']:
            url = cat['data']['url']
            if '.gifv' not in url and ('.jpg' in url or '.gif' in url or ".png" in url or ".jpeg" in url):
                if cat['data']['over_18'] and not ctx.channel.is_nsfw():
                    continue
                catlist.append(cat['data'])
        
        if catlist:
            pages = self.bot.utils.Paginator(ctx, catlist, self.reddit_pics_callback)
            await pages.start()
        else:
            await ctx.send(f"Couldn't find any suitable pics in r/{subreddit}")
    
    async def reddit_pics_callback(self, data, pg):
        url = "https://reddit.com" + data[pg]['permalink']
        e = discord.Embed(title=html.unescape(data[pg]['title'][:255]), url=url)
        e.set_image(url=data[pg]['url'])
        e.set_footer(text=f"Result {pg+1} of {len(data)}")
        return None, e

        



_IG_POST_PATH = re.compile(r"^/(p|reel|tv)/([A-Za-z0-9_-]+)/?$")
_IG_SHARE_PATH = re.compile(r"^/share/(?:(?:p|reel)/)?[A-Za-z0-9_-]+/?$")
_IG_HOSTS = ("instagram.com", "www.instagram.com")


def _absolute_instagram_url(match):
    # Only the matched text, never match.string (the whole message):
    # URL(match.string) is a relative URL whenever the message has any
    # surrounding text, and with_host() then raises ValueError.
    text = match.group(0)
    if "://" not in text:
        text = "https://" + text
    return URL(text)


def _post_from_url(url):
    """Return (kind, shortcode) for a canonical post URL, else None."""
    if url.scheme != "https" or url.host not in _IG_HOSTS:
        return None
    found = _IG_POST_PATH.match(url.path)
    if not found:
        return None
    return found.group(1), found.group(2)


def _is_share_url(url):
    return (url.scheme == "https" and url.host in _IG_HOSTS
            and bool(_IG_SHARE_PATH.match(url.path)))


def _mirror_url(url):
    # Fallback embed host. Caller must pass an absolute URL with a host;
    # _absolute_instagram_url guarantees that for matched URLs.
    return url.with_host("kkinstagram.com").with_query(None)


class Vids(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.il = instaloader.Instaloader()

    #TODO : Reddit video (on_message)

    @commands.command(name='yt')
    async def youtube(self, ctx, *, search: str):
        """Search for a youtube video and return some info along with an embedded link"""
        key = self.bot.config.gsearch2
        url = "https://www.googleapis.com/youtube/v3/search"
        params = {'part' : 'snippet', 'q': search, 'type': 'video',
                  'maxResults': 10, 'key' : key, 'regionCode': 'US'}
        
        async with self.bot.session.get(url, params=params) as resp:
            if resp.status != 200:
                print(f"!yt ", resp.status)
                print(await resp.read())
                return
            data = await resp.json()
            if data['items']:
                pages = self.bot.utils.Paginator(ctx, data['items'], self.yt_callback)
                await pages.start()
            else:
                await ctx.send(f"Unable to find a youtube video for `{search}`")
                return
            
   
    async def yt_callback(self, data, pg):
        key = self.bot.config.gsearch2
        yt_id = data[pg]['id']['videoId']

        link = f"https://youtu.be/{yt_id}"
        url = "https://www.googleapis.com/youtube/v3/videos"
        params = {'part': "snippet,contentDetails,statistics",
                'hl' : 'en', 'id': yt_id,  'key': key, 'regionCode': 'US'}
        async with self.bot.session.get(url, params=params) as resp:
            ytjson = await resp.json()
            if ytjson['items']:
                ytjson = ytjson['items'][0]
            else:
                return f"Failed to load video info for `{link}`", None

        
        title = ytjson['snippet']['title']
        uploader = ytjson['snippet']['channelTitle']
        pubdate = ytjson['snippet']['publishedAt'][:10]
        likes = int(ytjson['statistics'].get('likeCount', 0))
        viewcount = int(ytjson['statistics'].get('viewCount', 0))

        duration = ytjson['contentDetails']['duration'][2:].lower()

        category = ""
        catid = ytjson['snippet']['categoryId']
        url = "https://www.googleapis.com/youtube/v3/videoCategories"
        params = {'part': 'snippet', 'id': catid, 'key': key}
        async with self.bot.session.get(url, params=params) as resp:
            catjson = await resp.json()
            category = catjson['items'][0]['snippet']['title']

        out = ""
        if 'contentRating' in ytjson['contentDetails'] and \
          ytjson['contentDetails']['contentRating']:
            self.bot.logger.info(f"NSFW yt {yt_id} : {ytjson['contentDetails']}")
            out = "**NSFW** : "
            link = f"|| {link} ||"

        out += (f"{title} [{category}] :: Length: {duration} - Likes: {likes:,} - "
                f"{viewcount:,} views - {uploader} on {pubdate} - {link}")
        
        return out, None

    REDDIT_URL = re.compile(r'v\.redd\.it|reddit\.com/r/')
    REDDIT_GIF = re.compile(r'preview.redd.it/.+\.gif\?format=mp4')
    # kind is p/reel/tv/share and is required: without it a bare
    # profile URL (instagram.com/<username>/) would match with the
    # username captured as the code. A /share/ token is not a
    # shortcode and must be resolved first (see _resolve_share_url).
    # Code charset excludes '.' so a trailing sentence period is
    # not captured.
    IG_URL = re.compile(
        # Username must not swallow a reserved segment: without the
        # lookahead, /share/<token> parses as username='share'.
        r"\binstagram\.com/(?:(?!p/|reel/|tv/|share/)(?P<username>[A-Za-z0-9._-]+)/)?"
        r"(?P<kind>p|reel|tv|share)(?:/(?P<subkind>p|reel))?/"
        r"(?P<code>[A-Za-z0-9_-]+)/?")
    URL_REGEX = re.compile(r"(?i)\b((?:https?://|www\d{0,3}[.]|[a-z0-9.\-]+[.][a-z]{2,4}/)(?:[^\s()<>]+|\(([^\s()<>])*\))+(?:\(([^\s()<>])*\)|[^\s`!()\[\]{};:'\".,<>?«»“”‘’]))")
    @commands.Cog.listener()
    async def on_message(self, message):
        user = getattr(self.bot, "user", None)
        if user is not None and getattr(message, "author", None) is not None \
                and message.author.id == user.id:
            return

        reddit = self.REDDIT_URL.search(message.content)
        if reddit:
            url = self.URL_REGEX.search(message.content).group(0)
            if not url:
                return
            await self.reddit_video(message, url)
        redgif = self.REDDIT_GIF.search(message.content)
        if redgif:
            url = self.URL_REGEX.search(message.content).group(0)
            if not url:
                return
            await self.reddit_gif(message, url)

        ig = self.IG_URL.search(message.content)
        if ig:
            await self.ig_url(message, ig)

    async def _resolve_share_url(self, share_url):
        """Resolve an instagram.com/share/<token> URL to a canonical
        /p/<shortcode>/ or /reel/<shortcode>/ URL, or return None.

        Instagram answers a bare Mozilla/5.0 user agent with a 302 whose
        Location is the real post; a full browser user agent gets a
        login-walled page that only redirects via JavaScript. Follow
        redirects manually, only ever requesting instagram.com/share/
        hops, and rebuild the result from the validated path instead of
        trusting the raw Location header. None means unresolvable:
        login wall, expired token, non-Instagram redirect, loop, or
        timeout. No retries, no body scraping."""
        if not _is_share_url(share_url):
            return None
        current = share_url
        seen = set()
        for _ in range(5):
            if str(current) in seen:
                return None
            seen.add(str(current))
            try:
                async with self.bot.session.get(
                        current, allow_redirects=False,
                        headers={'User-Agent': 'Mozilla/5.0'},
                        timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status not in (301, 302, 303, 307, 308):
                        return None
                    location = resp.headers.get('Location')
                    if not location:
                        return None
                    nxt = URL(current).join(URL(location))
            except Exception as x:
                print("IG share resolve exception:", x)
                return None
            post = _post_from_url(nxt)
            if post:
                return URL(f"https://www.instagram.com/{post[0]}/{post[1]}/")
            if _is_share_url(nxt):
                current = nxt
                continue
            return None
        return None

    async def ig_url(self, message, match):
        ctx = await self.bot.get_context(message, cls=self.bot.utils.MoreContext)
        headers = {'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:144.0) Gecko/20100101 Firefox/144.0"}

        async with message.channel.typing():
            pass
        canonical = _absolute_instagram_url(match)
        shortcode = match.group('code')
        if match.group('kind') == 'share':
            resolved = await self._resolve_share_url(canonical)
            parsed = _post_from_url(resolved) if resolved else None
            if not parsed:
                # No URL in the reply: on_message would re-match an
                # instagram.com URL here and loop forever.
                await ctx.send(
                    "Could not resolve Instagram share link. "
                    "Send the post's own /p/ or /reel/ link instead.")
                return
            canonical = resolved
            shortcode = parsed[1]
        try:
            post = instaloader.Post.from_shortcode(self.il.context, shortcode)
        except Exception as x:
            print("IG exception:", x)
            try:
                mirror = _mirror_url(canonical)
            except ValueError:
                await ctx.send("Failed to load IG post, might be 18+?")
            else:
                await ctx.send(f"Failed to load IG post, might be 18+? This URL might work:\n{mirror}")
            return
        if post.is_video:
            filename = shortcode + ".mp4"
            async with self.bot.session.get(post.video_url, headers=headers) as resp:
                viddata = await resp.read()

            await ctx.send(file=discord.File(BytesIO(viddata), filename=filename))

        else:
            await ctx.send(post.url)

        #await ctx.send(url)
        try:
            await asyncio.sleep(1)
            await message.edit(suppress=True)
        except Exception as e:
            print(e)
        

    async def reddit_gif(self, message, url):
        ctx = await self.bot.get_context(message, cls=self.bot.utils.MoreContext)
        filesize = message.guild.filesize_limit if message.guild else 8388608
        vid = None
        async with self.bot.session.get(url) as resp:
            if resp.status != 200:
                return await ctx.send("Failed to load reddit gif-video")
            vidsize = int(resp.headers['Content-Length'])
            if vidsize >= filesize:
                fs = int(resp.headers['Content-Length']) / 1024 / 1024
                return await ctx.send(f"gif is too big. ({fs:.1f}mb)")
            vid = await resp.read()
        if vid:
            await ctx.send(file=discord.File(BytesIO(vid), filename="rgif.mp4"))



    async def reddit_video(self, message, url):
        # This is a reddit url... but now I need the mpd URL...

        spoiler = False
        if "spoiler" in message.content.lower():
            spoiler = True
        if message.author.id == self.bot.user.id:
            return
        token = await reddittoken(self)
        headers = {'User-Agent': 'Palbot/1.0 by u/mrsix', 'Authorization': "bearer " + token}
        if "v.redd.it" in url:
            url = url.split('?')[0]
            if url.lower().endswith("dashplaylist.mpd"):
                url = url[:-16]
            if url.lower().endswith("hlsplaylist.m3u8"):
                url = url[:-16]
#            else:
#                url = url[:url.rfind("/")]

            async with self.bot.session.get(url, headers=headers) as resp:
                url = str(resp.url)
        if url.lower().startswith("https://www.reddit.com/over18?dest="):
            url = url[35:]

        if "/s/" in url.lower():
            async with self.bot.session.get(url, headers=headers) as resp:
                url = str(resp.url)
#        url = url.replace("www", "oauth")
        url = url[:url.rfind("/")] + "/.json"
        # Might be able to do all the above easier with URL
        url = URL(url)
        url = url.with_host("oauth.reddit.com")
        async with self.bot.session.get(url, headers=headers) as resp:
            if resp.status != 200:
                print(f"reddit get {url} = ", resp.status)
                print(await resp.read())
                return
            try:
                data = await resp.json()
            except Exception as e:
                print("Redditvideo json error on", url, e)
            try:
                submission = data[0]['data']['children'][0]['data']
            except (KeyError, TypeError, IndexError):
                return

            try:
                media = submission['media']['reddit_video']
            except (KeyError, TypeError):
                try:
                    # maybe it's a cross post
                    crosspost = submission['crosspost_parent_list'][0]
                    media = crosspost['media']['reddit_video']
                except (KeyError, TypeError, IndexError):
                    # Not a reddit video.. don't care about it
                    return

            filename = submission.get('title', '')
            if not filename:
                filename = submission.get('name', 'redditvideo')
            filename += ".mp4"
            mpdurl = submission['url'] + "/DASHPlaylist.mpd"
        
        try:
            await message.edit(suppress=True)
        except Exception as e:
            print(e)
            
        async with message.channel.typing():
            pass

        if mpdurl:
            filesize = message.guild.filesize_limit if message.guild else 8388608
            
            ctx = await self.bot.get_context(message, cls=self.bot.utils.MoreContext)
            
            async with self.bot.session.get(mpdurl, headers=headers) as resp:
                if resp.status != 200:
                    return await ctx.send("Failed to load reddit video MPD")

                mpd = ET.fromstring(await resp.read())

            sets = mpd.findall('.//{*}AdaptationSet')
            audio = None
            for el in sets:
                if el.attrib['contentType'] == "video":
                    best = 0
                    for vid in el.findall('.//{*}BaseURL'):
                        qual = re.search(r".*_(\d+).mp4", vid.text)
                        if qual and int(qual.group(1)) > best:
                            best = int(qual.group(1))
                            besturl = vid.text
                elif el.attrib['contentType'] == "audio":
                    audio = el.find('.//{*}BaseURL').text

            vidurl = submission['url'] + "/" +  besturl
            vidsize = 0
            async with self.bot.session.get(vidurl, headers=headers) as resp:
                if resp.status != 200:
                    self.bot.logger.info(f"Failed to load {vidurl} code {resp.status}" )
                    return await ctx.send("Failed to load reddit video")
                vidsize = int(resp.headers['Content-Length'])    
                if vidsize >= filesize:
                    fs = int(resp.headers['Content-Length']) / 1024 / 1024
                    return await ctx.send(f"Video is too big to be uploaded. ({fs:.1f}mb)")

                viddata = await resp.read()

            if audio:
                audiourl = submission['url'] + "/" + audio
                
                async with self.bot.session.get(audiourl, headers=headers) as resp:
                    if resp.status != 200:
                        audiodata = None
                        print(f"Failed to load {audiourl} though this should have audio")
                    else:
                        if vidsize + int(resp.headers['Content-Length']) >= filesize:
                            await ctx.send(f"Audio makes the video too big to upload so it's muted.")
                            audiodata = None
                        else: 
                            audiodata = await resp.read()
            else:
                audiodata = None
                
            if audiodata:
                v = tempfile.NamedTemporaryFile(suffix=".m4v")
                a = tempfile.NamedTemporaryFile(suffix=".m4a")
                o = tempfile.NamedTemporaryFile(suffix=".mp4")

                v.write(viddata)
                v.flush()

                a.write(audiodata)
                a.flush()
                
                cmd = f"ffmpeg -y -i {v.name} -i {a.name} -c copy {o.name}"
               # print(cmd)
                subprocess.call(cmd, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                
                message = f"{ctx.author.mention} <{submission['url']}>"
                await ctx.send(content=message, file=discord.File(o.name, filename=filename)) 
                  
                v.close()
                a.close()
                o.close()
    
            else:
                message = f"{ctx.author.mention} <{submission['url']}>" 
                
                await ctx.send(content=message, file=discord.File(BytesIO(viddata), filename=filename))


# This should probably be inside the confi.py file or something...
rtoken = {'timestamp': 0, 'token': ""}
async def reddittoken(self):
        if int(datetime.now(timezone.utc).timestamp()) - rtoken['timestamp'] < 3600:
            return rtoken['token']

        un = self.bot.config.reddituser
        pw = self.bot.config.redditpw
        cid = self.bot.config.redditclient
        secret = self.bot.config.redditsecret

        auth = aiohttp.helpers.BasicAuth(cid, secret)
        data = {"grant_type": "password", "username": un, "password": pw}
        headers = {"User-Agent": "Palbot/0.1 by mrsix"}
        url = 'https://www.reddit.com/api/v1/access_token'
        async with self.bot.session.post(url, auth=auth, headers=headers, data=data) as resp:
            data = await resp.json()
            rtoken['timestamp'] = int(datetime.now(timezone.utc).timestamp())
            rtoken['token'] = data['access_token']

        return rtoken['token']
            







async def setup(bot):
    await bot.add_cog(Pics(bot))
    await bot.add_cog(Vids(bot))
