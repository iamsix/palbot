#from utils import ordinal
import re
from urllib.parse import quote as uriquote
import asyncio
from bs4 import BeautifulSoup
from collections import OrderedDict
from collections.abc import Mapping
from utils.context import MoreContext
from utils.context import Location
from utils.context import AuthorInfo
from utils.paginator import Paginator
from utils.units import units

ordinal = lambda n: "%d%s" % (n,"tsnrhtdd"[(n//10%10!=1)*(n%10<4)*n%10::4])


tagregex = re.compile(r'<.*?>')
def remove_html_tags(data):
    #removes all html tags from a given string
    return tagregex.sub('', data)


class LimitedSizeDict(OrderedDict):
    def __init__(self, maxlen, *args, **kwargs):
        self.maxlen = maxlen
        super().__init__(*args, **kwargs)

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        # If we exceed the max length, remove the oldest item (FIFO)
        if len(self) > self.maxlen:
            self.popitem(last=False)

async def google_for_urls(bot, search_term, *, url_regex=None, return_full_data=False):
    url = 'https://www.googleapis.com/customsearch/v1?key={}&cx={}&q={}'
    url = url.format(bot.config.gsearchapi, 
            bot.config.gsearchcx, uriquote(search_term))

    async with bot.session.get(url) as resp:
        json = await resp.json()
        bot.logger.debug(json)
        if resp.status != 200:
            print(f"g_4_url: {search_term}", resp, json)
            return
        if return_full_data:
            # A 200 with zero results has no 'items' key; return an empty
            # list rather than raising KeyError in callers that index it.
            return json.get('items', [])
        if 'items' not in json:
            return None
            
        results = []
        for result in json['items']:
            if url_regex:
                check = re.search(url_regex, result['link'])
                if not check:
                    continue
            results.append(result['link'].replace('%25', '%'))

        return results

# Realistic desktop-browser headers — sites and CDNs commonly 403 anything
# that doesn't look like a real browser (the old 'Mozilla/5.0 PalBot' UA was
# a dead giveaway).
BROWSER_HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'),
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
}

async def bs_from_url(bot, url, return_url=False, *, headers={}):
    if not headers:
        headers = BROWSER_HEADERS
    async with bot.session.get(url, headers=headers) as resp:
        if resp.status != 200:
            print(f"bs from {url}", resp.status)
        # assert "text" in resp.headers['Content-Type']
        data = await resp.read()
        page = BeautifulSoup(data, 'lxml')
        if return_url:
            return page, resp.url
        else:
            return page

def dict_merge(dct, merge_dct):
    for k, v in merge_dct.items():
        if (k in dct and isinstance(dct[k], dict)
                and isinstance(merge_dct[k], Mapping)):
            dict_merge(dct[k], merge_dct[k])
        else:
            dct[k] = merge_dct[k]


