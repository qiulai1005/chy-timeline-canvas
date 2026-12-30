"""智能时间轴本地服务：静态文件 + 火山方舟 /models 跨域代理 + 网络图片搜索 + 文件存储。
支持通过命令行参数区分「开发」与「发布」实例，各自独立端口、独立静态目录、独立数据目录：
  python server.py --port 8765 --root <开发版目录> --data-dir <开发数据目录>
  python server.py --port 8766 --root <发行版目录> --data-dir <发布数据目录>
不带参数时数据保存在脚本所在目录的 data/ 下，不会向上查找或写入其它目录。
"""
import argparse
import base64
import concurrent.futures
import datetime
import gzip
import http.server
import html as html_mod
import json
import mimetypes
import os
import re
import socketserver
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

def _parse_args():
    p = argparse.ArgumentParser(description='smart-timeline server')
    p.add_argument('--port', type=int, default=8765, help='监听端口，默认 8765')
    p.add_argument('--root', default=None, help='静态文件根目录，默认脚本所在目录')
    p.add_argument('--data-dir', default=None, help='数据目录（存 data.json 与 files/），默认脚本所在目录下的 data/')
    return p.parse_args()

_ARGS = _parse_args()
ROOT = os.path.abspath(_ARGS.root) if _ARGS.root else os.path.dirname(os.path.abspath(__file__))
ARK = 'https://ark.cn-beijing.volces.com/api/v3'
PREFIX = '/ark-proxy/'
IMG_PREFIX = '/img-search/'
STATE_PREFIX = '/api/state'
UPLOAD_PREFIX = '/api/upload'
COVER_PREFIX = '/api/cover'
SEARCH_PREFIX = '/api/search'
FETCH_PREFIX = '/api/fetch'
STOCK_PREFIX = '/api/stock'
STOCK_CHART_PREFIX = '/api/stock-chart'
REALTIME_PREFIX = '/api/realtime-quote'
PROVIDERS_PREFIX = '/api/quote-providers'
DAILY_PREFIX = '/api/daily-feed'
UPDATE_DATA_PREFIX = '/api/update-data'
FILE_PREFIX = '/files/'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'

OFFICIAL_DOMAINS = (
    'gov.cn', 'pbc.gov.cn', 'stats.gov.cn', 'csrc.gov.cn', 'cbirc.gov.cn', 'mof.gov.cn',
    'ndrc.gov.cn', 'moe.gov.cn', 'nhc.gov.cn', 'sse.com.cn', 'szse.cn', 'bse.cn',
    'cninfo.com.cn', 'chinaclear.cn', 'chinabond.com.cn', 'shibor.org', 'who.int',
    'imf.org', 'worldbank.org', 'oecd.org', 'fifa.com', 'olympics.com',
)
MEDIA_DOMAINS = (
    'xinhuanet.com', 'news.cn', 'people.com.cn', 'cctv.com', 'cntv.cn', 'chinanews.com.cn',
    'chinadaily.com.cn', 'globaltimes.cn', 'caixin.com', 'yicai.com', '21jingji.com',
    'stcn.com', 'cs.com.cn', 'sina.com.cn', 'qq.com', '163.com', 'sohu.com', 'ifeng.com',
    'thepaper.cn', 'jiemian.com', 'bloomberg.com', 'reuters.com', 'apnews.com', 'bbc.com',
)
PRIVATE_HOSTS = ('localhost', '127.0.0.1', '0.0.0.0', '::1', '[::1]')
PRIVATE_PREFIXES = ('10.', '192.168.', '169.254.', '172.16.', '172.17.', '172.18.', '172.19.',
                    '172.20.', '172.21.', '172.22.', '172.23.', '172.24.', '172.25.',
                    '172.26.', '172.27.', '172.28.', '172.29.', '172.30.', '172.31.')


def _host_of(url):
    try:
        return (urllib.parse.urlparse(url).hostname or '').lower()
    except Exception:
        return ''


def _is_private_url(url):
    h = _host_of(url)
    if not h or h in PRIVATE_HOSTS or h.startswith(PRIVATE_PREFIXES) or h.endswith(('.local', '.internal')):
        return True
    return False


def _credibility(host):
    h = (host or '').lower()
    if any(h == d or h.endswith('.' + d) for d in OFFICIAL_DOMAINS):
        return '高（官方/权威机构）'
    if any(h == d or h.endswith('.' + d) for d in MEDIA_DOMAINS):
        return '中（主流媒体）'
    return '低（百科/自媒体/其他）'


def _strip_tags(s):
    s = re.sub(r'<(script|style|noscript|svg|iframe)[^>]*>.*?</\1>', ' ', s or '', flags=re.S | re.I)
    s = re.sub(r'<br\s*/?>|</p>|</div>|</li>|</h\d>|</tr>', '\n', s, flags=re.I)
    s = re.sub(r'<[^>]+>', ' ', s)
    s = html_mod.unescape(s)
    s = re.sub(r'[\u2002\u2003\u00a0\t\r\f\v]+', ' ', s)
    s = re.sub(r'[ \u3000]+', ' ', s)
    s = re.sub(r'\n\s*\n+', '\n', s)
    return s.strip()


def _date_from_text(s):
    m = re.search(r'(20\d{2})[年/\-\.](\d{1,2})[月/\-\.](\d{1,2})日?', s or '')
    if m:
        return '%04d-%02d-%02d' % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r'(20\d{2})[年/\-\.](\d{1,2})月?', s or '')
    if m:
        return '%04d-%02d' % (int(m.group(1)), int(m.group(2)))
    return ''


def _decode_html(raw, ctype):
    m = re.search(r'charset\s*=\s*["\']?([a-z0-9_\-]+)', ctype or '', re.I)
    enc = m.group(1) if m else None
    if not enc:
        m = re.search(rb'charset\s*=\s*["\']?([a-z0-9_\-]+)', raw[:4096], re.I)
        enc = m.group(1).decode('ascii', 'ignore') if m else None
    for candidate in ([enc] if enc else []) + ['utf-8', 'gb18030', 'gbk']:
        try:
            return raw.decode(candidate)
        except Exception:
            continue
    return raw.decode('utf-8', 'ignore')


def _bing_query(q, time_range, sources):
    q = (q or '').strip()[:300]
    tr = (time_range or '').strip().lower()
    extra = []
    if tr in ('past_week', 'week', '近7天', '近一周', '本周', '最近一周'):
        extra.append('qft=+filterui:age-lt7')
    elif tr in ('past_month', 'month', '近30天', '近一月', '近一个月', '本月', '最近一月'):
        extra.append('qft=+filterui:age-lt30')
    elif tr in ('past_year', 'year', '近一年', '今年', '最近一年'):
        extra.append('qft=+filterui:age-lt365')
    else:
        m = re.match(r'^(\d{4})(?:-(\d{1,2}))?(?:\.\.|-|~|至)(\d{4})(?:-(\d{1,2}))?$', tr)
        if m:
            a = m.group(1) + ('-%02d' % int(m.group(2)) if m.group(2) else '-01-01')
            b = m.group(3) + ('-%02d' % int(m.group(4)) if m.group(4) else '-12-31')
            q += ' after:%s before:%s' % (a, b)
        elif re.match(r'^\d{4}(-\d{1,2})?$', tr):
            parts = tr.split('-')
            if len(parts) == 1:
                q += ' after:%s-01-01 before:%s-12-31' % (parts[0], parts[0])
            else:
                q += ' after:%s-%02d-01 before:%s-%02d-31' % (parts[0], int(parts[1]), parts[0], int(parts[1]))
    srcs = sources if isinstance(sources, list) else ([sources] if sources else [])
    doms = []
    for s in srcs:
        d = re.sub(r'^https?://', '', str(s or '')).split('/')[0].strip().lower()
        if re.match(r'^[a-z0-9.\-]+\.[a-z]{2,}$', d) and d not in doms:
            doms.append(d)
    if doms:
        q += ' (' + ' OR '.join('site:' + d for d in doms[:5]) + ')'
    return q, extra


def _parse_bing(page):
    out, seen = [], set()
    for blk in re.findall(r'<li class="b_algo".*?</li>', page, re.S):
        hm = re.search(r'<h2[^>]*>(.*?)</h2>', blk, re.S)
        if not hm:
            continue
        am = re.search(r'<a[^>]*href="([^"]+)"', hm.group(1), re.I)
        if not am:
            continue
        url = html_mod.unescape(am.group(1))
        if not url.startswith(('http://', 'https://')) or url in seen:
            continue
        seen.add(url)
        title = _strip_tags(hm.group(1))
        pm = re.search(r'<p[^>]*>(.*?)</p>', blk, re.S)
        snippet = _strip_tags(pm.group(1)) if pm else ''
        tm = re.search(r'<div class="tptt"[^>]*>(.*?)</div>', blk, re.S)
        host = _host_of(url)
        source = _strip_tags(tm.group(1)) if tm else host
        pub = ''
        dm = re.search(r'datetime="(20\d{2}-\d{2}-\d{2})', blk)
        if dm:
            pub = dm.group(1)
        if not pub:
            pub = _date_from_text(snippet)
        out.append({'title': title, 'source': source, 'published_at': pub,
                    'snippet': snippet[:600], 'url': url,
                    'credibility': _credibility(host)})
    return out

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _em_get_json(url, timeout=12):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Referer': 'https://quote.eastmoney.com/', 'Accept-Encoding': 'identity'})
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read(2_000_000)
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        return json.loads(raw.decode('utf-8-sig', 'ignore'))


# 个股/上市公司层面消息不写入画布（仅保留宏观市场消息）
_STOCK_NEWS_PAT = re.compile(
    r'\d{6}|立案|留置|冻结银行账户|被调查|被处罚|行政处罚'
    r'|重大资产重组|突发公告|资产重组|停牌|复牌|净利润|业绩预告|业绩快报'
    r'|股价年内|腰斩|第一大股东|实际控制人|减持|增持|回购|中标'
)

_CONCEPT_SKIP = re.compile(r'昨日|今日|板块|自贸区|创业板|创业综|科创|深股通|沪股通|陆股通|融资融券|融资|融券|机构重仓|QFII|题材股|反转股|破发股|高市净率|高市盈率|久不分红|疑似|风险提示|连续亏损|新高|涨停|炸板|触板|振幅|专精特新|新股|次新|首板|连板|含一字|解禁|减持|增持|举牌|重仓|指数|低价股|高价股|小盘|大盘|中盘|活跃股|高换手|龙虎榜|福建|江西|广东|湖北|北京|上海|深圳|江苏|浙江|山东|四川|湖南|安徽|河南|河北|辽宁|陕西|重庆|天津|新疆|西藏|内蒙古|广西|云南|贵州|海南|甘肃|青海|宁夏|吉林|黑龙江|山西|东北|长三角|珠三角')

def _em_stock_concepts(code):
    """取个股所属题材概念（东方财富 F10），过滤交易标签与地域板块，最多返回 3 个。"""
    code = str(code or '').strip()
    if not re.match(r'^\d{6}$', code):
        return []
    sec = ('BJ' if (code[0] in '48' or code.startswith('920'))
           else 'SH' if code[0] in '69' else 'SZ') + code
    u = 'https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax?code=' + sec
    try:
        j = _em_get_json(u, 8)
        # ssbk 前 3 条为行业分类、第 4 条为地域板块，跳过后才是题材概念
        boards = [str(x.get('BOARD_NAME') or '').strip()
                  for x in (j.get('ssbk') or [])
                  if x.get('BOARD_NAME') and (x.get('BOARD_RANK') or 99) > 4]
    except Exception:
        return []
    return [b for b in boards if not _CONCEPT_SKIP.search(b)][:3]


def _sym_of(code, name=''):
    """6 位代码 → 行情市场前缀：北交所 bj，沪市 sh，其余 sz。"""
    code = str(code or '')
    if code.startswith('92') or code[:1] in ('4', '8'):
        return 'bj' + code
    if code[:1] in ('5', '6', '9') or (code == '000001' and '指数' in (name or '')):
        return 'sh' + code
    return 'sz' + code


def _em_kline_closes(code, limit=90):
    """前复权日K收盘价 {YYYY-MM-DD: close}：优先东方财富（eastmoney-web 技能口径 push2his klt=101&fqt=1），
    若当前网络阻断 push2his，则回退新浪前复权日K（与东财收盘价一致）。"""
    code = str(code or '').strip()
    if not re.match(r'^\d{6}$', code):
        return {}
    sec = ('1.' if code[0] in '569' else '0.') + code
    u = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=' + sec
         + '&klt=101&fqt=1&lmt=' + str(limit) + '&end=20500101'
         + '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57')
    try:
        j = _em_get_json(u, 7)
        out = {}
        for line in ((j.get('data') or {}).get('klines') or []):
            p = line.split(',')
            if len(p) >= 3:
                try:
                    out[p[0][:10]] = float(p[2])
                except Exception:
                    pass
        if len(out) >= 10:
            return out
    except Exception:
        pass
    sym = _sym_of(code)
    u = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
         'CN_MarketData.getKLineData?symbol=' + sym + '&scale=240&ma=no&datalen=' + str(limit))
    for attempt in range(3):
        try:
            req = urllib.request.Request(u, headers={'User-Agent': UA, 'Referer': 'https://finance.sina.com.cn/'})
            arr = json.loads(_DIRECT_OPENER.open(req, timeout=10).read(1_000_000).decode('utf-8', 'ignore'))
            out = {str(x.get('day'))[:10]: float(x.get('close'))
                   for x in arr or [] if x.get('day') and x.get('close')}
            if len(out) >= 10:
                return out
        except Exception:
            pass
        time.sleep(0.25)
    return {}


def _ts_to_date(ms):
    try:
        return datetime.datetime.fromtimestamp(int(ms) / 1000, datetime.timezone.utc).strftime('%Y-%m-%d')
    except Exception:
        return ''


def _date_to_ts(d):
    try:
        return int(datetime.datetime.strptime(d, '%Y-%m-%d').replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
    except Exception:
        return 0


def _refresh_canvas_curves(cv):
    """用最新收盘价重算当前画布内所有证券曲线（保持各自起涨日/基准日口径与退潮终止日）。"""
    chrono = cv.get('chrono') or []
    codes = set()
    for x in chrono:
        if not isinstance(x, dict) or 'curve' not in x:
            continue
        m = re.search(r'[（(](\d{6})[）)]', str(x.get('title') or x.get('label') or ''))
        if m:
            codes.add(m.group(1))
    if not codes:
        return {'checked': 0, 'updated': 0, 'points': 0, 'latest': '', 'source': 'none'}

    closes_by_code = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = {code: ex.submit(_em_kline_closes, code, 90) for code in codes}
        for code, fut in futs.items():
            try:
                closes_by_code[code] = fut.result() or {}
            except Exception:
                closes_by_code[code] = {}
    all_days = sorted({d for m in closes_by_code.values() for d in m})
    if not all_days:
        return {'checked': 0, 'updated': 0, 'points': 0, 'latest': '', 'source': 'failed'}
    latest = all_days[-1]

    checked = updated = points = 0
    for x in chrono:
        if not isinstance(x, dict) or 'curve' not in x:
            continue
        cur = x.get('curve') or {}
        if not isinstance(cur, dict) or not cur.get('pts'):
            continue
        m = re.search(r'[（(](\d{6})[）)]', str(x.get('title') or x.get('label') or ''))
        if not m:
            continue
        code = m.group(1)
        closes = closes_by_code.get(code) or {}
        days = sorted(closes)
        if len(days) < 2:
            continue
        checked += 1
        pts = cur.get('pts') or []
        old_pts = json.dumps(pts, ensure_ascii=False, sort_keys=True)
        t0, t1 = int(pts[0].get('t') or 0), int(pts[-1].get('t') or 0)
        d0, d1 = _ts_to_date(t0), _ts_to_date(t1)
        # 基准日：标题中的 MM/DD=0 或 YYYY/MM/DD=0；否则取曲线首日
        tm = re.search(r'(\d{4})/(\d{2})/(\d{2})=0', str(x.get('title') or ''))
        if tm:
            bday = tm.group(1) + '-' + tm.group(2) + '-' + tm.group(3)
        else:
            sm = re.search(r'(\d{2})/(\d{2})=0', str(x.get('title') or ''))
            bday = ('2026-' + sm.group(1) + '-' + sm.group(2)) if sm else d0
        base_days = [d for d in days if d >= bday]
        if not base_days:
            continue
        base = closes[base_days[0]]
        if not base:
            continue
        # 末端接近最新交易日时自动延伸，已退潮终止的曲线保持原窗口
        end_day = latest if (d1 >= latest and d1 <= latest) or (d1 and _date_to_ts(d1) >= _date_to_ts(latest) - 5 * 86400000) else d1
        if end_day > latest:
            end_day = latest
        new_pts = []
        if t0 and _date_to_ts(base_days[0]) > t0:
            new_pts.append({'t': t0, 'v': 0})
        for d in days:
            if d < base_days[0] or d > end_day:
                continue
            v = 0 if d == base_days[0] else round((closes[d] / base - 1) * 10000) / 100
            new_pts.append({'t': _date_to_ts(d), 'v': v})
        if not new_pts:
            continue
        cur['pts'] = new_pts
        cur['base'] = 0
        cur['unit'] = '%'
        x['from'] = new_pts[0]['t']
        x['to'] = new_pts[-1]['t']
        x['time'] = {'start': x['from'], 'end': x['to']}
        # 同步基准起点滑块的原始收盘价序列
        if isinstance(cur.get('series'), list) and cur['series']:
            ser0 = int(cur['series'][0].get('t') or t0)
            sd0 = _ts_to_date(ser0)
            first_close_day = next((d for d in days if d >= sd0), days[0])
            new_ser = [{'t': ser0, 'close': closes[first_close_day]}] if ser0 < _date_to_ts(first_close_day) else []
            for d in days:
                if d >= first_close_day and d <= end_day:
                    new_ser.append({'t': _date_to_ts(d), 'close': closes[d]})
            if len(new_ser) >= 2:
                cur['series'] = new_ser
        if json.dumps(new_pts, ensure_ascii=False, sort_keys=True) != old_pts:
            updated += 1
        points += len(new_pts)
    return {'checked': checked, 'updated': updated, 'points': points, 'latest': latest, 'codes': len(codes)}


def _em_resolve_code(kw):
    kw = (kw or '').strip()[:40]
    if not kw:
        return '', ''
    u = ('https://searchapi.eastmoney.com/api/suggest/get?input=' + urllib.parse.quote(kw)
         + '&type=14&token=D43BF722C8E33BDC906FB84D85E326E8&count=5')
    try:
        j = _em_get_json(u, 10)
        for x in ((j.get('QuotationCodeTable') or {}).get('Data') or []):
            c = str(x.get('Code') or '').strip()
            if re.match(r'^\d{6}$', c) and str(x.get('SecurityType') or '') == '25':
                return c, str(x.get('Name') or '').strip()
    except Exception:
        pass
    return '', kw


# 时间点消息情绪配色：利好红/红字、利空绿/绿字、中性黄/黄字
_POINT_SENTIMENT = {
    'bull': ('#e74c3c', '#ff6b6b', '每日利好'),
    'bear': ('#2ecc71', '#5ee08a', '每日利空'),
    'neutral': ('#f1c40f', '#ffd54f', '每日中性'),
}
_BULL_WORDS = ('利好', '上涨', '拉升', '涨停', '反弹', '突破', '新高', '增持', '回购',
               '降准', '降息', '稳市', '支持', '获批', '改革', '优化', '放宽', '减税',
               '刺激', '超预期', '复苏', '回暖', '入市', '业绩预增', '中标', '加仓',
               '提振', '减费', '长期资金', '国家队', '走强', '做多', '看多', '加码')
_BEAR_WORDS = ('利空', '下跌', '跌停', '重挫', '暴跌', '立案', '调查', '处罚', '退市',
               '减持', '解禁', '亏损', '预亏', '下滑', '回落', '加息', '关税', '制裁',
               '管制', '禁令', '封锁', '冲突', '爆雷', '风险', '警示', '监管函',
               '问询', '违规', '违约', '破产', '失守', '蒸发', '恐慌', '抛售',
               '承压', '不及预期', '转负', '收缩', '收紧', '重挫')


def _daily_sentiment(title):
    """按标题语义判定利好/利空/中性，不依赖检索来源关键词。"""
    t = title or ''
    bs = sum(1 for w in _BULL_WORDS if w in t)
    br = sum(1 for w in _BEAR_WORDS if w in t)
    if bs > br:
        return 'bull'
    if br > bs:
        return 'bear'
    return 'neutral'


_NEWS_NUM_PAT = re.compile(
    r'\d+(?:\.\d+)?(?:派\d+元|万亿元|万亿|亿元|亿|万元|万|元|%|点|倍|家|年|月|日)')


def _news_grams(title):
    """标题去标点后按二字词片切分，用于近似新闻重合度判断。"""
    s = re.sub(r'[^\w\u4e00-\u9fff]+', '', title or '').lower()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _news_nums(title):
    """提取标题里的事件数字（如 2.5万亿元、10派10元），忽略纯年份。"""
    return {t for t in _NEWS_NUM_PAT.findall(title or '')
            if not re.fullmatch(r'(?:19|20)\d{2}年', t)}


def _news_is_duplicate(title, seen_titles):
    """近似新闻去重：同数字事件或高重合词片视为同一条新闻，避免换标题重复入库。"""
    a = _news_grams(title)
    na = _news_nums(title)
    for prev in seen_titles:
        if prev == title:
            return True
        b = _news_grams(prev)
        if not a or not b:
            continue
        inter = a & b
        contain = len(inter) / min(len(a), len(b))
        dice = 2 * len(inter) / (len(a) + len(b))
        if contain >= 0.62 or dice >= 0.58:
            return True
        if na & _news_nums(prev) and contain >= 0.30:
            return True
    return False


def _sina_top_gainers(num=12):
    """新浪 A 股涨幅榜：代码/名称/涨跌幅/现价，作为领涨龙头实时依据。"""
    u = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/'
         'Market_Center.getHQNodeData?page=1&num=%d&sort=changepercent&asc=0'
         '&node=hs_a&symbol=&_s_r_a=page' % num)
    req = urllib.request.Request(u, headers={'User-Agent': UA, 'Referer': 'https://finance.sina.com.cn/'})
    with urllib.request.urlopen(req, timeout=10) as resp:
        arr = json.loads(resp.read(1_000_000).decode('utf-8', 'ignore'))
    out = []
    for x in arr or []:
        name = x.get('name') or ''
        if name.startswith('N') or name.startswith('*'):
            continue
        try:
            pct = float(x.get('changepercent') or 0)
        except Exception:
            pct = 0
        out.append({'code': x.get('code') or '', 'name': name, 'pct': pct, 'price': x.get('trade') or ''})
    return out


_SECTOR_PAT = re.compile(r'([\u4e00-\u9fa5A-Za-z0-9]{2,10})(?:板块|概念)(领涨|涨幅居前|走强|拉升|活跃|异动|冲高|大涨|反弹)')


def _extract_sector_names(title):
    """从"A股收评/板块异动"标题中提取领涨板块或概念名。"""
    if not title or '港股' in title or '恒生' in title:
        return []
    found = []
    for m in _SECTOR_PAT.finditer(title):
        name = m.group(1)
        name = re.split(r'[、，,：:；;与和及\s]', name)[-1]
        if len(name) < 2 or name in ('三大', '相关', '部分', '多个', 'A股', '两市', '今日'):
            continue
        if name not in found:
            found.append(name)
    return found


def _em_news(kw, size=18):
    kw = (kw or '').strip()[:60]
    if not kw:
        return []
    param = {
        'uid': '', 'keyword': kw, 'type': ['cmsArticleWebOld'],
        'client': 'web', 'clientType': 'web', 'clientVersion': 'curr',
        'param': {'cmsArticleWebOld': {'searchScope': 'default', 'sort': 'default',
                                       'pageIndex': 1, 'pageSize': size, 'preTag': '', 'postTag': ''}}
    }
    u = ('https://search-api-web.eastmoney.com/search/jsonp?cb=jQuery&param='
         + urllib.parse.quote(json.dumps(param, ensure_ascii=False)))
    req = urllib.request.Request(u, headers={'User-Agent': UA, 'Referer': 'https://so.eastmoney.com/'})
    with urllib.request.urlopen(req, timeout=12) as resp:
        t = resp.read(2_000_000).decode('utf-8', 'ignore')
    j = json.loads(t[t.find('(') + 1:t.rfind(')')])
    return (j.get('result') or {}).get('cmsArticleWebOld') or []


def _em_stock_bundle(code, name, period=''):
    secucode = ('SH' if code[0] in '69' else 'BJ' if code[0] in '48' else 'SZ') + code
    tasks = {
        'survey': 'https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code=' + secucode,
        'core': 'https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax?code=' + secucode,
        'finance': ('https://datacenter.eastmoney.com/securities/api/data/v1/get?reportName=RPT_LICO_FN_CPD'
                    '&columns=ALL&filter=' + urllib.parse.quote('(SECURITY_CODE="%s")' % code)
                    + '&pageNumber=1&pageSize=6&sortTypes=-1&sortColumns=REPORTDATE&source=HSF10&client=PC'),
    }
    out = {'ok': True, 'code': code, 'name': name, 'secucode': secucode, 'period': period,
           'profile': {}, 'concepts': [], 'themes': [], 'finance': [], 'news': [],
           'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S')}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = {k: ex.submit(_em_get_json, u) for k, u in tasks.items()}
        news_keywords = [x for x in [name, (name + ' 涨停') if name else '', code] if x]
        nfuts = [ex.submit(_em_news, kw) for kw in news_keywords]
        for k, f in futs.items():
            try:
                j = f.result()
            except Exception:
                continue
            if k == 'survey':
                jb = (j.get('jbzl') or [{}])[0] or {}
                out['name'] = out['name'] or jb.get('SECURITY_NAME_ABBR') or ''
                out['profile'] = {'industry': jb.get('INDUSTRYCSRC1') or '',
                                  'org_profile': (jb.get('ORG_PROFILE') or '').strip()[:1200],
                                  'business_scope': (jb.get('BUSINESS_SCOPE') or '').strip()[:700]}
            elif k == 'core':
                out['concepts'] = [x.get('BOARD_NAME') for x in (j.get('ssbk') or []) if x.get('BOARD_NAME')]
                keep = ('经营范围', '技术优势', '行业', '优势', '服务', '蛋白', '业务', '产品', '研发')
                out['themes'] = [{'keyword': x.get('KEYWORD') or '',
                                  'content': (x.get('MAINPOINT_CONTENT') or '').strip()[:700]}
                                 for x in (j.get('hxtc') or [])
                                 if any(w in (x.get('KEYWORD') or '') for w in keep)][:10]
            elif k == 'finance':
                for r in ((j.get('result') or {}).get('data') or []):
                    d = str(r.get('REPORTDATE') or '')[:10]
                    if not d:
                        continue
                    out['finance'].append({
                        'date': d,
                        'revenue': r.get('TOTAL_OPERATE_INCOME'),
                        'revenue_yoy': r.get('YSTZ'),
                        'net_profit': r.get('PARENT_NETPROFIT'),
                        'net_profit_yoy': r.get('SJLTZ'),
                        'eps': r.get('BASIC_EPS'),
                        'gross_margin': r.get('XSMLL'),
                    })
        seen, articles = set(), []
        for f in nfuts:
            try:
                items = f.result()
            except Exception:
                continue
            for x in items:
                key = str(x.get('code') or x.get('url') or x.get('title') or '')
                if not key or key in seen:
                    continue
                seen.add(key)
                articles.append({
                    'title': _strip_tags(x.get('title') or ''),
                    'date': (x.get('date') or '')[:10],
                    'source': x.get('mediaName') or '',
                    'content': _strip_tags(x.get('content') or '')[:600],
                    'url': x.get('url') or '',
                })
        def _news_rank(a):
            text = (a.get('title') or '') + ' ' + (a.get('content') or '')
            s = 0
            if name and name in text:
                s += 6
            if code in text:
                s += 6
            if re.search(r'涨停|上涨|异动|概念|拉升|催化|业绩|公告|龙虎榜|调研|法案|原因', text):
                s += 4
            if period and (a.get('date') or '').startswith(period[:7]):
                s += 10
            return (s, a.get('date') or '')
        articles.sort(key=_news_rank, reverse=True)
        out['news'] = articles[:30]
    return out


# Office / 常见文档 MIME 兜底（mimetypes 在部分系统识别不全）
MIME_MAP = {
    'doc': 'application/msword',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'xls': 'application/vnd.ms-excel',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'ppt': 'application/vnd.ms-powerpoint',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'pdf': 'application/pdf',
    'txt': 'text/plain; charset=utf-8',
    'md': 'text/markdown; charset=utf-8',
    'csv': 'text/csv; charset=utf-8',
    'zip': 'application/zip',
    'rar': 'application/vnd.rar',
    '7z': 'application/x-7z-compressed',
}


def _pptx_first_image(data):
    """从 pptx（zip）里按页序找第一张出现在幻灯片中的图片，返回图片字节。"""
    import io
    try:
        import zipfile
        z = zipfile.ZipFile(io.BytesIO(data))
        pres = z.read('ppt/presentation.xml').decode('utf-8', 'ignore')
        prels = z.read('ppt/_rels/presentation.xml.rels').decode('utf-8', 'ignore')
        relmap = dict(re.findall(r'Id="(rId\d+)"[^>]*Target="([^"]+)"', prels))
        slides = []
        for rid in re.findall(r'<p:sldId [^>]*r:id="(rId\d+)"', pres):
            t = relmap.get(rid, '').lstrip('/')
            if t and not t.startswith('ppt/'):
                t = 'ppt/' + t
            if t:
                slides.append(t)
        if not slides:
            slides = sorted((n for n in z.namelist() if re.match(r'ppt/slides/slide\d+\.xml$', n)),
                            key=lambda n: int(re.search(r'(\d+)', n).group(1)))
        for s in slides:
            sdir, sbase = s.rsplit('/', 1)
            try:
                sxml = z.read(s).decode('utf-8', 'ignore')
                srels = z.read(sdir + '/_rels/' + sbase + '.rels').decode('utf-8', 'ignore')
            except KeyError:
                continue
            srelmap = dict(re.findall(r'Id="(rId\d+)"[^>]*Target="([^"]+)"', srels))
            # 优先按 <p:pic> 在页面里的出现顺序取
            pics = []
            for m in re.finditer(r'<p:pic>.*?</p:pic>', sxml, re.S):
                em = re.search(r'r:embed="(rId\d+)"', m.group(0))
                if em:
                    pics.append(srelmap.get(em.group(1), ''))
            if not pics:
                pics = [t for _, t in re.findall(r'Id="(rId\d+)"[^>]*Target="([^"]+)"', srels)]
            for t in pics:
                if not re.search(r'\.(jpe?g|png|bmp|tiff?|gif|webp)$', t, re.I):
                    continue
                media = t.replace('\\', '/')
                if media.startswith('/'):
                    media = media[1:]
                else:
                    media = os.path.normpath(os.path.join(sdir, media)).replace('\\', '/')
                try:
                    return z.read(media)
                except KeyError:
                    continue
    except Exception:
        pass
    return None


def _pptx_cover_jpeg(raw):
    """把 pptx 里提取到的图片压成 720px 宽的 JPEG 字节；失败返回 None。"""
    import io
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        im.load()
        im = im.convert('RGB')
        if im.width > 720:
            h = max(1, round(im.height * 720 / im.width))
            im = im.resize((720, h))
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=78)
        return buf.getvalue()
    except Exception:
        return None


def _extract_cover_for(fname):
    """为 FILE_DIR 里已落盘的 pptx 生成封面缩略图 <stem>_cover.jpg，返回 url 或 None。"""
    stem = os.path.splitext(fname)[0]
    out = os.path.join(FILE_DIR, stem + '_cover.jpg')
    if os.path.isfile(out):
        return FILE_PREFIX + urllib.parse.quote(stem + '_cover.jpg')
    src = os.path.join(FILE_DIR, fname)
    if not os.path.isfile(src):
        return None
    with open(src, 'rb') as f:
        raw_img = _pptx_first_image(f.read())
    if not raw_img:
        return None
    jpeg = _pptx_cover_jpeg(raw_img)
    if not jpeg:
        return None
    with open(out, 'wb') as f:
        f.write(jpeg)
    return FILE_PREFIX + urllib.parse.quote(stem + '_cover.jpg')




DATA_DIR = os.path.abspath(_ARGS.data_dir) if _ARGS.data_dir else os.path.join(ROOT, 'data')
DATA_FILE = os.path.join(DATA_DIR, 'data.json')
FILE_DIR = os.path.join(DATA_DIR, 'files')


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _http_text(url, headers=None, encoding='utf-8', timeout=12):
    req = urllib.request.Request(url, headers=headers or {'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(2_000_000).decode(encoding, 'ignore')


def _tx_quote(sym):
    """腾讯实时行情：价格/涨跌/市值/换手/市盈/市净/振幅/涨跌停等。"""
    raw = _http_text('https://qt.gtimg.cn/q=' + sym,
                     {'User-Agent': UA, 'Referer': 'https://gu.qq.com/'}, 'gbk', 10)
    m = re.search(r'="([^"]+)"', raw)
    if not m:
        return {}
    a = m.group(1).split('~')
    g = lambda i: _num(a[i]) if i < len(a) else None
    s = lambda i: (a[i].strip() if i < len(a) else '')
    ts = s(30)
    t = (ts[:4] + '-' + ts[4:6] + '-' + ts[6:8] + ' ' + ts[8:10] + ':' + ts[10:12] + ':' + ts[12:14]) if len(ts) >= 14 else ''
    return {'name': s(1), 'code': s(2), 'price': g(3), 'prev': g(4), 'open': g(5),
            'volume': g(6), 'time': t, 'change': g(31), 'pct': g(32), 'high': g(33), 'low': g(34),
            'amount': g(37), 'turnover': g(38), 'pe': g(39), 'floatCap': g(44), 'totalCap': g(45),
            'pb': g(46), 'limitUp': g(47), 'limitDown': g(48), 'amplitude': g(43),
            'high52': g(53), 'low52': g(52), 'type': s(61)}


def _tx_kline(sym, num=120):
    """腾讯前复权日K：日期/开/收/高/低/成交量（手）。"""
    u = ('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param='
         + sym + ',day,,,' + str(num) + ',qfq')
    j = json.loads(_http_text(u, {'User-Agent': UA}, 'utf-8', 12))
    d = ((j.get('data') or {}).get(sym) or {})
    arr = d.get('qfqday') or d.get('day') or []
    return [{'d': x[0], 'o': _num(x[1]), 'c': _num(x[2]), 'h': _num(x[3]),
             'l': _num(x[4]), 'v': _num(x[5])} for x in arr if len(x) >= 6]


def _tx_trends(sym):
    """腾讯当日分时：时间/价格/累计成交量(手)/累计成交额。"""
    u = 'https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=' + sym
    j = json.loads(_http_text(u, {'User-Agent': UA}, 'utf-8', 12))
    d = ((j.get('data') or {}).get(sym) or {}).get('data') or {}
    out = []
    for line in (d.get('data') or []):
        p = line.split()
        if len(p) >= 3:
            out.append({'t': p[0], 'p': _num(p[1]), 'v': _num(p[2]),
                        'a': _num(p[3]) if len(p) > 3 else None})
    return out


def _sina_quote(sym):
    """新浪实时行情兜底。"""
    raw = _http_text('https://hq.sinajs.cn/list=' + sym,
                     {'User-Agent': UA, 'Referer': 'https://finance.sina.com.cn'}, 'gbk', 10)
    m = re.search(r'="([^"]+)"', raw)
    if not m:
        return {}
    a = m.group(1).split(',')
    if len(a) < 32:
        return {}
    prev, price = _num(a[2]), _num(a[3])
    return {'name': a[0], 'code': sym[2:], 'price': price, 'prev': prev, 'open': _num(a[1]),
            'high': _num(a[4]), 'low': _num(a[5]), 'volume': _num(a[8]), 'amount': _num(a[9]),
            'change': (price - prev) if (price is not None and prev) else None,
            'pct': ((price - prev) / prev * 100) if (price is not None and prev) else None,
            'turnover': None, 'pe': None, 'pb': None, 'floatCap': None, 'totalCap': None,
            'time': (a[30] + ' ' + a[31]) if len(a) > 31 else ''}


def _sina_kline(sym, num=120):
    """新浪日K兜底。"""
    u = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_t=/CN_MarketDataService.getKLineData?'
         'symbol=' + sym + '&scale=240&ma=no&datalen=' + str(num))
    raw = _http_text(u, {'User-Agent': UA, 'Referer': 'https://finance.sina.com.cn'}, 'utf-8', 12)
    m = re.search(r'\((\[.*\])\)', raw, re.S)
    if not m:
        return []
    return [{'d': x['day'][:10], 'o': _num(x['open']), 'c': _num(x['close']),
             'h': _num(x['high']), 'l': _num(x['low']), 'v': _num(x['volume'])}
            for x in json.loads(m.group(1))]


def _load_api_keys():
    """从 DATA_DIR/api_keys.json 或环境变量加载实时行情 API 密钥（不置于网页根目录）。"""
    cfg = {}
    try:
        p = os.path.join(DATA_DIR, 'api_keys.json')
        if os.path.exists(p):
            with open(p, encoding='utf-8') as f:
                cfg = json.load(f) or {}
    except Exception:
        cfg = {}
    out = {}
    for k, env, base_def in (('tickflow', 'TICKFLOW_API_KEY', 'https://api.tickflow.org'),
                             ('ths', 'THS_API_KEY', 'https://fuyao.aicubes.cn')):
        item = cfg.get(k) or {}
        out[k] = {'api_key': (os.environ.get(env) or item.get('api_key') or '').strip(),
                  'base': (item.get('base') or base_def).rstrip('/')}
    return out


API_KEYS = _load_api_keys()


def _ts_ms_str(ms):
    try:
        return datetime.datetime.fromtimestamp(float(ms) / 1000).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return ''


def _exchange_symbol(code, name=''):
    """6 位代码 → 交易所后缀格式，如 301053.SZ / 600519.SH / 920505.BJ。"""
    s = _sym_of(code, name)
    return str(code) + '.' + s[:2].upper()


def _tickflow_quotes(codes, name=''):
    """TickFlow POST /v1/quotes（x-api-key），返回按 6 位代码索引的标准化行情。"""
    key = API_KEYS.get('tickflow', {}).get('api_key')
    if not key or not codes:
        return {}
    syms = [_exchange_symbol(c, name) for c in codes]
    body = json.dumps({'symbols': syms}).encode('utf-8')
    req = urllib.request.Request(API_KEYS['tickflow']['base'] + '/v1/quotes', data=body,
                                 headers={'x-api-key': key, 'Content-Type': 'application/json',
                                          'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=12) as resp:
        j = json.loads(resp.read(2_000_000).decode('utf-8', 'ignore'))
    out = {}
    for x in (j.get('data') or []):
        code = str(x.get('symbol') or '').split('.')[0]
        ext = x.get('ext') or {}
        pct = _num(ext.get('change_pct'))
        amp = _num(ext.get('amplitude'))
        trn = _num(ext.get('turnover_rate'))
        out[code] = {'name': ext.get('name') or '', 'code': code,
                     'price': _num(x.get('last_price')), 'prev': _num(x.get('prev_close')),
                     'open': _num(x.get('open')), 'high': _num(x.get('high')),
                     'low': _num(x.get('low')),
                     'volume': (_num(x.get('volume')) or 0) / 100.0,
                     'amount': (_num(x.get('amount')) or 0) / 10000.0,
                     'change': _num(ext.get('change_amount')),
                     'pct': (pct * 100.0) if pct is not None else None,
                     'amplitude': (amp * 100.0) if amp is not None else None,
                     'turnover': (trn * 100.0) if trn is not None else None,
                     'time': _ts_ms_str(x.get('timestamp')), 'provider': 'TickFlow'}
    return out


def _ths_quotes(codes, name=''):
    """同花顺浮瑶 GET /api/a-share/prices/snapshot（X-api-key）。"""
    key = API_KEYS.get('ths', {}).get('api_key')
    if not key or not codes:
        return {}
    syms = ','.join(_exchange_symbol(c, name) for c in codes)
    u = (API_KEYS['ths']['base'] + '/api/a-share/prices/snapshot?thscodes='
         + urllib.parse.quote(syms))
    j = json.loads(_http_text(u, {'X-api-key': key, 'User-Agent': UA}, 'utf-8', 12))
    if j.get('code') not in (0, '0'):
        return {}
    data = j.get('data') or {}
    out = {}
    for x in (data.get('item') or []):
        code = str(x.get('ticker') or str(x.get('thscode') or '').split('.')[0])
        out[code] = {'name': '', 'code': code,
                     'price': _num(x.get('last_price')), 'prev': _num(x.get('prev_price')),
                     'open': _num(x.get('open_price')), 'high': _num(x.get('high_price')),
                     'low': _num(x.get('low_price')),
                     'volume': (_num(x.get('volume')) or 0) / 100.0,
                     'amount': (_num(x.get('turnover')) or 0) / 10000.0,
                     'change': _num(x.get('price_change')),
                     'pct': _num(x.get('price_change_ratio_pct')),
                     'time': _ts_ms_str(data.get('timestamp')), 'provider': '同花顺'}
    return out


def _live_quotes(codes, name=''):
    """统一调用 TickFlow / 同花顺实时行情；TickFlow 优先，同花顺补缺。"""
    merged, providers = {}, {}
    for key, fn in (('tickflow', _tickflow_quotes), ('ths', _ths_quotes)):
        try:
            q = fn(codes, name)
        except Exception:
            continue
        if q:
            providers[key] = q
        for c, v in q.items():
            cur = merged.setdefault(c, {})
            for k, val in v.items():
                if val not in (None, '') and k not in cur:
                    cur[k] = val
    return merged, providers


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Authorization,Content-Type')
        self.send_header('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path.startswith(PREFIX):
            return self._proxy('GET', self.path[len(PREFIX):])
        if self.path.startswith(IMG_PREFIX):
            return self._img_search(self.path[len(IMG_PREFIX):])
        if self.path.startswith(STATE_PREFIX):
            return self._state_get()
        if self.path.startswith(COVER_PREFIX):
            return self._cover_get()
        if self.path.startswith(SEARCH_PREFIX):
            return self._web_search(self.path[len(SEARCH_PREFIX):])
        if self.path.startswith(FETCH_PREFIX):
            return self._web_fetch(self.path[len(FETCH_PREFIX):])
        if self.path.startswith(STOCK_CHART_PREFIX):
            return self._stock_chart(self.path[len(STOCK_CHART_PREFIX):])
        if self.path.startswith(REALTIME_PREFIX):
            return self._realtime_quote(self.path[len(REALTIME_PREFIX):])
        if self.path.startswith(PROVIDERS_PREFIX):
            return self._quote_providers()
        if self.path.startswith(STOCK_PREFIX):
            return self._stock_info(self.path[len(STOCK_PREFIX):])
        if self.path.startswith(DAILY_PREFIX):
            return self._daily_feed(self.path[len(DAILY_PREFIX):])
        if self.path.startswith(UPDATE_DATA_PREFIX):
            return self._update_data(self.path[len(UPDATE_DATA_PREFIX):])
        if self.path.startswith(FILE_PREFIX):
            return self._serve_file(self.path[len(FILE_PREFIX):])
        super().do_GET()

    def do_POST(self):
        if self.path.startswith(PREFIX):
            return self._proxy('POST', self.path[len(PREFIX):])
        if self.path.startswith(STATE_PREFIX):
            return self._state_post()
        if self.path.startswith(UPLOAD_PREFIX):
            return self._upload_file()
        self.send_response(405)
        self.end_headers()

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def _state_get(self):
        try:
            with open(DATA_FILE, 'r', encoding='utf-8') as f:
                return self._json({'ok': True, 'data': json.load(f)})
        except FileNotFoundError:
            return self._json({'ok': True, 'data': None})
        except Exception as err:
            return self._json({'ok': False, 'error': str(err)})

    def _state_post(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length).decode('utf-8') if length else '{}'
            payload = json.loads(body)
            # 拒绝旧页面的迟到保存（关闭/刷新时的 sendBeacon）覆盖较新的数据
            try:
                with open(DATA_FILE, 'r', encoding='utf-8') as f:
                    current = json.load(f)
                cur, inc = current.get('savedAt'), payload.get('savedAt')
                if isinstance(cur, (int, float)) and isinstance(inc, (int, float)) and inc < cur:
                    return self._json({'ok': True, 'ignored': True, 'error': 'stale savedAt'})
                # 防倒退：未刷新的旧窗口内存里只有旧内容段，若提交完全不含已注入的复盘内容段，
                # 说明是旧缓存回写，直接忽略，避免吞掉外部写入的新内容（用户刷新后即可正常保存）
                cur_cs, inc_cs = current.get('canvases') or {}, payload.get('canvases') or {}
                for cid, cv in cur_cs.items():
                    if not isinstance(cv, dict):
                        continue
                    cur_ids = {str(x.get('id')) for x in (cv.get('chrono') or []) if isinstance(x, dict) and x.get('id')}
                    iv = inc_cs.get(cid)
                    if not isinstance(iv, dict):
                        continue
                    inc_ids = {str(x.get('id')) for x in (iv.get('chrono') or []) if isinstance(x, dict) and x.get('id')}
                    # 新闻去重守卫：拒绝旧窗口把已筛掉的重复新闻回写
                    inc_news = [str(x.get('title') or x.get('label') or '') for x in (iv.get('chrono') or [])
                                if isinstance(x, dict) and x.get('kind') == 'point'
                                and str(x.get('id', '')).startswith(('daily_', 'ud_'))]
                    seen_nt = []
                    for _t in inc_news:
                        if _news_is_duplicate(_t, seen_nt):
                            return self._json({'ok': True, 'ignored': True, 'error': 'stale dup news'})
                        seen_nt.append(_t)
                    # 个股消息不写入画布：拒绝旧窗口回写带回的个股新闻
                    if any(isinstance(x, dict)
                           and str(x.get('id', '')).startswith(('daily_', 'ud_'))
                           and x.get('kind') == 'point'
                           and _STOCK_NEWS_PAT.search(str(x.get('title') or x.get('label') or ''))
                           for x in (iv.get('chrono') or [])):
                        return self._json({'ok': True, 'ignored': True, 'error': 'stale stock news'})
                    for pref in ('daily_', 'ud_', 'curve_'):
                        n_cur = sum(1 for x in (cv.get('chrono') or []) if isinstance(x, dict) and str(x.get('id', '')).startswith(pref))
                        n_inc = sum(1 for x in (iv.get('chrono') or []) if isinstance(x, dict) and str(x.get('id', '')).startswith(pref))
                        if n_cur > n_inc:
                            return self._json({'ok': True, 'ignored': True, 'error': 'stale canvas subset'})
                    # 基准起点滑块守卫：旧窗口不含起点滑块时拒绝回写；合法右移基准允许曲线点数减少
                    def _rb_year(bundle):
                        for _n in (bundle.get('nodes') or []):
                            if isinstance(_n, dict) and (_n.get('id') == 'curve_rebase_slider' or _n.get('isRebaseSlider') is True):
                                return _n.get('year')
                        return None
                    cur_rby, inc_rby = _rb_year(cv), _rb_year(iv)
                    if cur_rby is not None and inc_rby is None:
                        return self._json({'ok': True, 'ignored': True, 'error': 'stale rebase slider'})
                    rebase_advanced = (cur_rby is not None and inc_rby is not None and float(inc_rby) >= float(cur_rby))
                    # 收盘价序列升级守卫：旧窗口缓存缺少 series 时拒绝回写，避免抹掉基准重算所需数据
                    cur_with_series = sum(1 for x in (cv.get('chrono') or []) if isinstance(x, dict) and len(((x.get('curve') or {}).get('series') or [])) > 1)
                    inc_with_series = sum(1 for x in (iv.get('chrono') or []) if isinstance(x, dict) and len(((x.get('curve') or {}).get('series') or [])) > 1)
                    if cur_with_series > inc_with_series:
                        return self._json({'ok': True, 'ignored': True, 'error': 'stale curve series'})
                    # 曲线控制点版本守卫：拒绝旧窗口用更少控制点的缓存覆盖已重算的曲线
                    cur_cv = {str(x.get('id')): x for x in (cv.get('chrono') or [])
                              if isinstance(x, dict) and str(x.get('id', '')).startswith('curve_')}
                    inc_cv = {str(x.get('id')): x for x in (iv.get('chrono') or [])
                              if isinstance(x, dict) and str(x.get('id', '')).startswith('curve_')}
                    for k, cx in cur_cv.items():
                        ix = inc_cv.get(k)
                        if ix is not None:
                            np_cur = len(((cx.get('curve') or {}).get('pts') or []))
                            np_inc = len(((ix.get('curve') or {}).get('pts') or []))
                            if not rebase_advanced and np_cur > np_inc:
                                return self._json({'ok': True, 'ignored': True, 'error': 'stale curve points'})
            except FileNotFoundError:
                pass
            except Exception:
                pass
            # 避免无标题新闻：丢弃标题为空的每日/更新新闻点，并补齐 label 字段
            for _cv in (payload.get('canvases') or {}).values():
                if not isinstance(_cv, dict):
                    continue
                _clean = []
                for _x in (_cv.get('chrono') or []):
                    if not isinstance(_x, dict):
                        continue
                    if str(_x.get('id') or '').startswith(('daily_', 'ud_')):
                        _t = str(_x.get('title') or _x.get('label') or '').strip()
                        if not _t or _t in ('未命名', '无标题', 'undefined', 'null'):
                            continue
                        _x['title'] = _t
                        _x['label'] = _t
                    _clean.append(_x)
                _cv['chrono'] = _clean
            os.makedirs(DATA_DIR, exist_ok=True)
            # 直接覆盖已存在的 data.json：部分受限运行环境禁止在 data 目录新建 .tmp 文件，
            # 原子替换（写 tmp + os.replace）会因此静默失败；直接写已存在文件在这些环境下仍可行。
            # data.json 必然已存在（首次由前端/安装创建），故直接覆盖安全。
            if os.path.exists(DATA_FILE):
                with open(DATA_FILE, 'w', encoding='utf-8') as f:
                    json.dump(payload, f, ensure_ascii=False)
            else:
                # 文件不存在时仍需新建，尽力而为
                with open(DATA_FILE, 'w', encoding='utf-8') as f:
                    json.dump(payload, f, ensure_ascii=False)
            return self._json({'ok': True})
        except Exception as err:
            return self._json({'ok': False, 'error': str(err)})

    def _upload_file(self):
        """接收 base64 文件，落盘到 data/files，data.json 只存轻量元信息。"""
        try:
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length).decode('utf-8') if length else '{}'
            payload = json.loads(body)
            name = os.path.basename(str(payload.get('name') or 'file'))[:180] or 'file'
            data = str(payload.get('data') or '')
            if ',' in data and data.strip().lower().startswith('data:'):
                data = data.split(',', 1)[1]
            raw = base64.b64decode(data)
            if not raw:
                raise ValueError('文件为空')
            if len(raw) > 200 * 1024 * 1024:
                raise ValueError('文件超过 200MB 限制')
            ext = os.path.splitext(name)[1].lower().lstrip('.')
            mime = MIME_MAP.get(ext) or mimetypes.guess_type(name)[0] or 'application/octet-stream'
            os.makedirs(FILE_DIR, exist_ok=True)
            fid = time.strftime('%Y%m%d%H%M%S') + '_' + uuid.uuid4().hex[:10]
            disk = os.path.join(FILE_DIR, fid + (('.' + ext) if ext else ''))
            tmp = disk + '.tmp'
            with open(tmp, 'wb') as f:
                f.write(raw)
            os.replace(tmp, disk)
            url = FILE_PREFIX + urllib.parse.quote(os.path.basename(disk))
            cover = None
            if ext == 'pptx':
                # 提取封面图片作为缩略图；失败不影响上传本身
                cover = _extract_cover_for(os.path.basename(disk))
            self._json({'ok': True, 'id': fid, 'name': name, 'size': len(raw),
                        'mime': mime, 'ext': ext, 'url': url, 'cover': cover})
        except Exception as err:
            self._json({'ok': False, 'error': str(err)})

    def _cover_get(self):
        """?file=<已上传的pptx文件名>：按需为存量文件补一张封面缩略图，返回 {cover: url}。"""
        try:
            rel = urllib.parse.unquote(self.path.split('?', 1)[1].split('#', 1)[0])
            params = urllib.parse.parse_qs(rel)
            fname = os.path.basename((params.get('file') or [''])[0])
            if not fname:
                return self._json({'ok': False, 'error': '缺少 file 参数'})
            if os.path.splitext(fname)[1].lower() != '.pptx':
                return self._json({'ok': True, 'cover': None})
            cover = _extract_cover_for(fname)
            self._json({'ok': True, 'cover': cover})
        except Exception as err:
            self._json({'ok': False, 'error': str(err), 'cover': None})

    def _serve_file(self, rel):
        """提供已上传文件的在线预览/下载，支持 Range 以便视频拖动。"""
        try:
            rel = urllib.parse.unquote(rel.split('?', 1)[0].split('#', 1)[0])
            fname = os.path.basename(rel)
            path = os.path.join(FILE_DIR, fname)
            if not fname or not os.path.isfile(path):
                self.send_error(404, 'File not found')
                return
            ext = os.path.splitext(fname)[1].lower().lstrip('.')
            ctype = MIME_MAP.get(ext) or mimetypes.guess_type(fname)[0] or 'application/octet-stream'
            size = os.path.getsize(path)
            start, end = 0, size - 1
            rng = self.headers.get('Range')
            status = 200
            if rng and rng.startswith('bytes='):
                m = re.match(r'bytes=(\d*)-(\d*)', rng)
                if m:
                    if m.group(1):
                        start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                    status = 206
            length = max(0, end - start + 1)
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(length))
            self.send_header('Content-Disposition', "inline; filename*=UTF-8''" + urllib.parse.quote(fname))
            self._cors()
            self.end_headers()
            with open(path, 'rb') as f:
                f.seek(start)
                self.wfile.write(f.read(length))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            try:
                self.send_error(500)
            except Exception:
                pass

    def _proxy(self, method, path):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else None
        req = urllib.request.Request(
            ARK + '/' + path,
            data=body,
            method=method,
            headers={
                'Authorization': self.headers.get('Authorization', ''),
                'Content-Type': self.headers.get('Content-Type', 'application/json'),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data, code = resp.read(), resp.status
        except urllib.error.HTTPError as err:
            data, code = err.read(), err.code
        except Exception as err:
            data = json.dumps({'error': {'message': str(err)}}).encode('utf-8')
            code = 502
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)


    def _img_search(self, query):
        """?q=关键词&n=数量：Bing 图片搜索后由服务端下载图片转 base64 返回。"""
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
            q = (params.get('q') or [''])[0].strip()
            n = max(1, min(6, int((params.get('n') or ['3'])[0])))
            if not q:
                raise ValueError('缺少关键词')
            search_url = 'https://cn.bing.com/images/search?q=' + urllib.parse.quote(q) + '&form=HDRSC2'
            req = urllib.request.Request(search_url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=15) as resp:
                page = resp.read().decode('utf-8', 'ignore')
            urls = re.findall(r'murl&quot;:&quot;(https?://[^&]+)', page)
            results = []
            seen = set()
            for u in urls:
                u = html_mod.unescape(u)
                if u in seen:
                    continue
                seen.add(u)
                try:
                    ireq = urllib.request.Request(u, headers={'User-Agent': UA, 'Referer': 'https://cn.bing.com/'})
                    with urllib.request.urlopen(ireq, timeout=12) as r:
                        raw = r.read()
                    ctype = r.headers.get('Content-Type', '')
                    if 'image' not in ctype or len(raw) < 3000 or len(raw) > 3_000_000:
                        continue
                    ext = 'jpeg' if 'jpeg' in ctype or 'jpg' in ctype else ('png' if 'png' in ctype else 'jpeg')
                    b64 = base64.b64encode(raw).decode('ascii')
                    results.append({'src': 'data:image/' + ext + ';base64,' + b64, 'url': u})
                except Exception:
                    continue
                if len(results) >= n:
                    break
            data = json.dumps({'images': results}, ensure_ascii=False).encode('utf-8')
            code = 200
        except Exception as err:
            data = json.dumps({'images': [], 'error': str(err)}, ensure_ascii=False).encode('utf-8')
            code = 200
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)


    def _web_search(self, query):
        """?q=关键词&time_range=...&sources=domain1,domain2：Bing 网页检索，返回标题/来源/发布时间/摘要/链接。"""
        tried = []
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
            q = (params.get('q') or [''])[0].strip()
            tr = (params.get('time_range') or [''])[0].strip()
            sources = params.get('sources') or []
            if sources and len(sources) == 1 and ',' in sources[0]:
                sources = [x.strip() for x in sources[0].split(',') if x.strip()]
            if not q:
                return self._json({'ok': False, 'error': '缺少检索关键词 q', 'tried': [], 'results': []})
            bq, extra = _bing_query(q, tr, sources)
            tried.append(bq)
            url = 'https://www.bing.com/search?q=' + urllib.parse.quote(bq) + '&setlang=zh-Hans&cc=CN'
            if extra:
                url += '&' + '&'.join(extra)
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9'})
            with urllib.request.urlopen(req, timeout=12) as resp:
                page = resp.read(2_000_000).decode('utf-8', 'ignore')
            results = _parse_bing(page)
            return self._json({'ok': True, 'provider': 'Bing', 'query': bq,
                               'time_range': tr, 'sources': sources,
                               'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                               'tried': tried, 'count': len(results), 'results': results[:10]})
        except Exception as err:
            return self._json({'ok': False, 'provider': 'Bing', 'error': str(err),
                               'tried': tried, 'results': [], 'count': 0})

    def _daily_feed(self, query):
        """?date=YYYY-MM-DD&canvas=<id>：抓取当日利好/利空/领涨板块概念/龙头个股，去重追加到画布。"""
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
            date = (params.get('date') or [time.strftime('%Y-%m-%d')])[0].strip()
            canvas_id = (params.get('canvas') or [''])[0].strip()
            preview = str((params.get('preview') or ['0'])[0]).strip() == '1'
            if not re.match(r'^\d{4}-\d{2}-\d{2}$', date):
                return self._json({'ok': False, 'error': '日期格式应为 YYYY-MM-DD'})
            with open(DATA_FILE, 'r', encoding='utf-8') as f:
                bundle = json.load(f)
            canvases = bundle.get('canvases') or {}
            cv = canvases.get(canvas_id)
            if not isinstance(cv, dict):
                return self._json({'ok': False, 'error': '未找到画布 ' + canvas_id})
            chrono = cv.get('chrono') or []
            existing = {str(x.get('id')) for x in chrono if isinstance(x, dict)}
            queries = [('A股 利好', 'bull'), ('A股 利空', 'bear'),
                       ('概念 涨停', 'concept'), ('板块 拉升', 'sector'), ('揭秘涨停', 'leader')]
            collected = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
                futs = [(cat, ex.submit(_em_news, kw, 20)) for kw, cat in queries]
                for cat, fut in futs:
                    try:
                        items = fut.result()
                    except Exception:
                        continue
                    for x in items:
                        if (x.get('date') or '')[:10] != date:
                            continue
                        title = _strip_tags(x.get('title') or '').strip()
                        if not title:
                            continue
                        collected.append({'cat': cat, 'title': title,
                                          'content': _strip_tags(x.get('content') or '').strip()[:280],
                                          'source': x.get('mediaName') or '', 'url': x.get('url') or ''})
            ts = int(time.mktime(time.strptime(date, '%Y-%m-%d')) + 12 * 3600) * 1000
            day_start = int(time.mktime(time.strptime(date, '%Y-%m-%d'))) * 1000
            day_end = day_start + 86400 * 1000 - 1
            caps = {'bull': 3, 'bear': 3, 'concept': 3, 'sector': 2, 'leader': 3}
            counts, added = dict.fromkeys(caps, 0), []
            seen_title = {str(x.get('title') or x.get('label') or '') for x in chrono
                          if isinstance(x, dict) and str(x.get('id', '')).startswith(('daily_', 'ud_'))}
            sent_counts = dict.fromkeys(_POINT_SENTIMENT, 0)
            tag = date.replace('-', '')
            for a in collected:
                cat, title = a['cat'], a['title']
                if counts[cat] >= caps[cat]:
                    continue
                if cat in ('bull', 'bear') and _STOCK_NEWS_PAT.search(title):
                    continue
                if _news_is_duplicate(title, seen_title):
                    continue
                seen_title.add(title)
                counts[cat] += 1
                short = title[:40]
                body = (a['content'] or a['title'])[:240]
                if cat in ('bull', 'bear'):
                    sent = _daily_sentiment(title)
                    sent_counts[sent] += 1
                    cid = 'daily_%s_%s_%02d' % (tag, sent, sent_counts[sent])
                    if cid in existing:
                        continue
                    color, text_color, tag_name = _POINT_SENTIMENT[sent]
                    item = {'id': cid, 'kind': 'point', 'type': 'timePoint', 'from': ts, 'to': ts,
                            'title': short, 'label': short, 'content': body, 'tags': [tag_name, date],
                            'color': color, 'textColor': text_color,
                            'style': {'strokeWidth': 1.2}, 'links': [a['url']] if a['url'] else []}
                else:
                    cid = 'daily_%s_%s_%02d' % (tag, cat, counts[cat])
                    if cid in existing:
                        continue
                    lead = cat == 'leader'
                    item = {'id': cid, 'kind': 'span', 'type': 'contentSegment',
                            'from': day_start, 'to': day_end, 'title': short, 'label': short, 'content': body,
                            'tags': ['每日龙头' if lead else '每日板块', date],
                            'color': '#ff7043' if lead else '#8e5bd6',
                            'textColor': '#ffab91' if lead else '#c39bff',
                            'barStyle': 'thick' if lead else 'line', 'style': {'strokeWidth': 1} if lead else {},
                            'links': [a['url']] if a['url'] else []}
                added.append(item)
                existing.add(cid)
            if added and not preview:
                cv['chrono'] = chrono + added
                bundle['savedAt'] = int(time.time() * 1000)
                tmp = DATA_FILE + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(bundle, f, ensure_ascii=False)
                os.replace(tmp, DATA_FILE)
            return self._json({'ok': True, 'date': date, 'canvas': canvas_id,
                               'scanned': len(collected), 'added': len(added),
                               'counts': counts, 'items': added,
                               'titles': [x['title'] for x in added]})
        except Exception as err:
            return self._json({'ok': False, 'error': str(err)})

    def _update_data(self, query):
        """?canvas=<id>：更新当天重大信息（利好红/利空绿/中性黄）、最新领涨脉冲板块与领涨龙头。"""
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
            canvas_id = (params.get('canvas') or [''])[0].strip()
            preview = str((params.get('preview') or ['0'])[0]).strip() == '1'
            date = time.strftime('%Y-%m-%d')
            tag = date.replace('-', '')
            with open(DATA_FILE, 'r', encoding='utf-8') as f:
                bundle = json.load(f)
            cv = (bundle.get('canvases') or {}).get(canvas_id)
            if not isinstance(cv, dict):
                return self._json({'ok': False, 'error': '未找到画布 ' + canvas_id})
            curves_res = {'checked': 0, 'updated': 0, 'points': 0, 'latest': '', 'source': 'none'}
            curves_res = _refresh_canvas_curves(cv)
            chrono = cv.get('chrono') or []
            existing = {str(x.get('id')) for x in chrono if isinstance(x, dict)}
            seen_key = {re.sub(r'\s+', '', str(x.get('title') or x.get('label') or ''))[:28]
                        for x in chrono if isinstance(x, dict)}
            ts = int(time.mktime(time.strptime(date, '%Y-%m-%d')) + 12 * 3600) * 1000
            day_start = int(time.mktime(time.strptime(date, '%Y-%m-%d'))) * 1000
            day_end = day_start + 86400 * 1000 - 1
            cutoff = (datetime.date.today() - datetime.timedelta(days=3)).isoformat()
            # 名称含「股票 / 股市 / A股」的画布同步当日重大信息、领涨板块与领涨龙头
            is_stock_timeline = any(k in str(cv.get('name') or '') for k in ('股票', '股市', 'A股'))
            queries = [('A股 利好', 'news'), ('A股 利空', 'news'), ('板块 领涨', 'sector'),
                       ('概念 涨停', 'sector'), ('板块 涨幅', 'sector'), ('涨停 龙头', 'leader')]
            collected, gainers = [], []
            if is_stock_timeline:
                with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
                    futs = [(cat, ex.submit(_em_news, kw, 20)) for kw, cat in queries]
                    f_gainers = ex.submit(_sina_top_gainers, 12)
                    for cat, fut in futs:
                        try:
                            items = fut.result()
                        except Exception:
                            continue
                        for x in items:
                            d = (x.get('date') or '')[:10]
                            if d < cutoff or d > date:
                                continue
                            title = _strip_tags(x.get('title') or '').strip()
                            if not title:
                                continue
                            collected.append({'cat': cat, 'title': title, 'date': d,
                                              'content': _strip_tags(x.get('content') or '').strip()[:240],
                                              'source': x.get('mediaName') or '', 'url': x.get('url') or ''})
                    try:
                        gainers = f_gainers.result()
                    except Exception:
                        gainers = []
            # 用 TickFlow / 同花顺实时行情校准领涨龙头的现价与涨跌幅
            if gainers:
                try:
                    lq, _ = _live_quotes([g['code'] for g in gainers[:6]])
                    for g in gainers:
                        q = lq.get(g['code']) or {}
                        if q.get('price') is not None:
                            g['price'] = q['price']
                        if q.get('pct') is not None:
                            g['pct'] = q['pct']
                        if q.get('name'):
                            g['name'] = q['name']
                        if q.get('provider'):
                            g['live_source'] = q['provider']
                except Exception:
                    pass
            collected.sort(key=lambda a: (a['date'], a['title']), reverse=True)
            added, counts = [], {'point': 0, 'sector': 0, 'leader': 0, 'extended': 0, 'dup_news': 0}
            news_titles = {str(x.get('title') or x.get('label') or '') for x in chrono
                           if isinstance(x, dict) and x.get('kind') == 'point'
                           and str(x.get('id', '')).startswith(('daily_', 'ud_'))}
            p_counts = dict.fromkeys(_POINT_SENTIMENT, 0)
            p_caps = {'bull': 3, 'bear': 3, 'neutral': 2}
            _norm = lambda s: re.sub(r'\s+', '', s or '')[:28]

            def push(item, key, bucket):
                k = _norm(key)
                if k in seen_key or item['id'] in existing:
                    return False
                seen_key.add(k)
                existing.add(item['id'])
                added.append(item)
                counts[bucket] += 1
                return True

            # 1) 当天重大信息：按语义分利好红 / 利空绿 / 中性黄时间点（仅宏观，过滤个股消息）
            for a in collected:
                if a['cat'] != 'news':
                    continue
                if _STOCK_NEWS_PAT.search(a['title']):
                    continue
                if _news_is_duplicate(a['title'], news_titles):
                    counts['dup_news'] += 1
                    continue
                sent = _daily_sentiment(a['title'])
                if p_counts[sent] >= p_caps[sent]:
                    continue
                idx = p_counts[sent] + 1
                cid = 'ud_%s_%s_%02d' % (tag, sent, idx)
                color, text_color, tag_name = _POINT_SENTIMENT[sent]
                if push({'id': cid, 'kind': 'point', 'type': 'timePoint', 'from': ts, 'to': ts,
                         'title': a['title'][:44], 'label': a['title'][:44],
                         'content': (a['content'] or a['title'])[:240],
                         'tags': ['更新数据', tag_name, date], 'color': color, 'textColor': text_color,
                         'style': {'strokeWidth': 1.2}, 'links': [a['url']] if a['url'] else []},
                        a['title'], 'point'):
                    news_titles.add(a['title'])
                    p_counts[sent] = idx

            # 2) 最新领涨脉冲板块：紫字紫细线内容段；同一板块次日延续时续接到原线段，不另起一条
            def _span_bounds(x):
                t = x.get('time') if isinstance(x.get('time'), dict) else {}
                f = x.get('from')
                if f is None:
                    f = t.get('start', t.get('date'))
                e = x.get('to')
                if e is None:
                    e = t.get('end', f)
                try:
                    return int(f or 0), int(e if e is not None else (f or 0))
                except (TypeError, ValueError):
                    return 0, 0

            pulse_prev = {}
            for x in chrono:
                if not isinstance(x, dict) or x.get('color') != '#8e5bd6':
                    continue
                if '领涨脉冲板块' not in (x.get('tags') or []):
                    continue
                lbl = str(x.get('label') or x.get('title') or '')
                if not lbl.endswith(' · 领涨脉冲'):
                    continue
                k = _norm(lbl[:-len(' · 领涨脉冲')])
                if not k:
                    continue
                _s, _e = _span_bounds(x)
                old = pulse_prev.get(k)
                if old is None or _e > _span_bounds(old)[1]:
                    pulse_prev[k] = x

            sector_hits = []
            for a in collected:
                if a['cat'] != 'sector':
                    continue
                for name in _extract_sector_names(a['title']):
                    if not any(x[0] == name for x in sector_hits):
                        sector_hits.append((name, a))
            extended = []
            for name, a in sector_hits[:4]:
                sector = re.sub(r'\s*·\s*领涨脉冲\s*$', '', name).strip()
                key = _norm(sector)
                body = a['title'] + ('：' + a['content'][:160] if a['content'] else '')
                prev = pulse_prev.get(key)
                if prev is not None:
                    _s, prev_end = _span_bounds(prev)
                    if prev_end >= day_end:
                        continue
                    if prev_end >= day_start - 86400000:
                        # 与已有脉冲段相邻（次日延续）：延长同一条线的结束时间并并入当日内容
                        prev['to'] = day_end
                        if isinstance(prev.get('time'), dict):
                            prev['time']['end'] = day_end
                        tags = prev.setdefault('tags', [])
                        if date not in tags:
                            tags.append(date)
                        if '延续' not in tags:
                            tags.append('延续')
                        prev_content = str(prev.get('content') or '').strip()
                        if body and body not in prev_content:
                            prev['content'] = (prev_content + '\n' + date + ' ' + body).strip()[-1500:]
                        links = prev.setdefault('links', [])
                        if a.get('url') and a['url'] not in links:
                            links.append(a['url'])
                        pulse_prev[key] = prev
                        extended.append({'id': prev.get('id'), 'label': prev.get('label'), 'to': day_end})
                        counts['extended'] += 1
                        continue
                idx = counts['sector'] + 1
                cid = 'ud_%s_sector_%02d' % (tag, idx)
                label = name + ' · 领涨脉冲'
                item = {'id': cid, 'kind': 'span', 'type': 'contentSegment',
                        'from': day_start, 'to': day_end, 'label': label, 'title': label,
                        'content': body, 'tags': ['领涨脉冲板块', '更新数据', date],
                        'color': '#8e5bd6', 'textColor': '#c39bff', 'barStyle': 'line',
                        'style': {}, 'links': [a['url']] if a['url'] else []}
                if push(item, name + '板块', 'sector'):
                    counts['sector'] = idx
                    pulse_prev[key] = item

            # 3) 领涨龙头：橙色橙字粗线内容段（新浪实时涨幅榜 + 龙头资讯补充 + 相关概念）
            for g in gainers[:4]:
                idx = counts['leader'] + 1
                cid = 'ud_%s_leader_%02d' % (tag, idx)
                concepts = _em_stock_concepts(g['code'])
                label = '%s %s · +%.1f%%' % (g['name'], g['code'], g['pct'])
                if concepts:
                    label += ' · ' + '、'.join(concepts)
                rel = next((a['title'] for a in collected if g['name'] in a['title']), '')
                body = '涨幅 %.2f%%' % g['pct'] + ('，现价 %s 元' % g['price'] if g['price'] else '')
                if concepts:
                    body += '｜相关概念：' + '、'.join(concepts)
                if rel:
                    body += '｜' + rel
                if push({'id': cid, 'kind': 'span', 'type': 'contentSegment',
                         'from': day_start, 'to': day_end, 'label': label, 'title': label,
                         'content': body, 'tags': ['领涨龙头', '更新数据', date],
                         'color': '#ff7043', 'textColor': '#ffab91', 'barStyle': 'thick',
                         'style': {'strokeWidth': 1}, 'links': []}, label, 'leader'):
                    counts['leader'] = idx
            if not gainers:
                for a in collected:
                    if a['cat'] != 'leader' or counts['leader'] >= 3:
                        continue
                    m = re.search(r'([\u4e00-\u9fa5A-Za-z0-9]{2,6})(?:龙头|涨停)', a['title'])
                    if not m:
                        continue
                    idx = counts['leader'] + 1
                    cid = 'ud_%s_leader_%02d' % (tag, idx)
                    label = m.group(1) + ' · 龙头'
                    if push({'id': cid, 'kind': 'span', 'type': 'contentSegment',
                             'from': day_start, 'to': day_end, 'label': label, 'title': label,
                             'content': a['title'][:240], 'tags': ['领涨龙头', '更新数据', date],
                             'color': '#ff7043', 'textColor': '#ffab91', 'barStyle': 'thick',
                             'style': {'strokeWidth': 1}, 'links': [a['url']] if a['url'] else []},
                            label, 'leader'):
                        counts['leader'] = idx

            if (added or curves_res.get('updated')) and not preview:
                cv['chrono'] = chrono + added
                bundle['savedAt'] = max(int(time.time() * 1000), int(bundle.get('savedAt') or 0) + 1000)
                tmp = DATA_FILE + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(bundle, f, ensure_ascii=False)
                os.replace(tmp, DATA_FILE)
            return self._json({'ok': True, 'date': date, 'canvas': canvas_id,
                               'scanned': len(collected), 'gainers': len(gainers),
                               'added': len(added), 'counts': counts, 'items': added,
                               'extended': extended, 'curves': curves_res,
                               'titles': [x.get('label') or x.get('title') for x in added]})
        except Exception as err:
            return self._json({'ok': False, 'error': str(err)})

    def _quote_providers(self):
        """返回已配置的实时行情 API 状态（密钥脱敏，不回传明文）。"""
        out = {}
        for k, v in API_KEYS.items():
            key = v.get('api_key') or ''
            out[k] = {'configured': bool(key), 'base': v.get('base'),
                      'masked_key': (key[:6] + '***' + key[-4:]) if key else ''}
        return self._json({'ok': True, 'providers': out})

    def _realtime_quote(self, query):
        """?code=600519 或 ?codes=600519,301053：直接调用 TickFlow / 同花顺实时行情 API。"""
        params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
        raw = params.get('codes') or params.get('code') or ['']
        codes = [c.strip() for c in ','.join(raw).split(',') if re.match(r'^\d{6}$', c.strip())]
        if not codes:
            return self._json({'ok': False, 'error': '请提供 6 位股票代码'})
        name = (params.get('name') or [''])[0]
        merged, providers = _live_quotes(codes, name)
        return self._json({'ok': bool(merged), 'codes': codes, 'quotes': merged,
                           'providers': {k: list(v.keys()) for k, v in providers.items()},
                           'updated': time.strftime('%Y-%m-%d %H:%M:%S')})

    def _stock_chart(self, query):
        """?code=688489&name=三未信安：实时行情 + 日K + 分时 + 基本面。"""
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
            code = (params.get('code') or [''])[0].strip()
            name = (params.get('name') or [''])[0].strip()
            if not re.match(r'^\d{6}$', code):
                return self._json({'ok': False, 'error': '无效股票代码'})
            sym = _sym_of(code, name)
            quote, kline, trends, errs = {}, [], [], []
            try:
                quote = _tx_quote(sym)
            except Exception as e:
                errs.append('quote:' + str(e)[:80])
            try:
                kline = _tx_kline(sym, 120)
            except Exception as e:
                errs.append('kline:' + str(e)[:80])
            try:
                trends = _tx_trends(sym)
            except Exception as e:
                errs.append('trends:' + str(e)[:80])
            if not quote.get('price') or not quote.get('name'):
                try:
                    quote = _sina_quote(sym) or quote
                except Exception as e:
                    errs.append('sina_quote:' + str(e)[:80])
            if len(kline) < 10:
                try:
                    kline = _sina_kline(sym, 120) or kline
                except Exception as e:
                    errs.append('sina_kline:' + str(e)[:80])
            # 实时价格优先使用 TickFlow / 同花顺 API，腾讯行情补充估值/市值/涨跌停等字段
            live, live_providers = _live_quotes([code], name)
            lq = live.get(code) or {}
            if lq.get('price') is not None:
                for k in ('price', 'prev', 'open', 'high', 'low', 'volume', 'amount',
                          'change', 'pct', 'amplitude', 'turnover', 'time', 'name'):
                    if lq.get(k) not in (None, ''):
                        quote[k] = lq[k]
                live_source = lq.get('provider') or ''
            else:
                live_source = ''
            concepts = []
            try:
                concepts = _em_stock_concepts(code)
            except Exception:
                pass
            return self._json({'ok': bool(quote or kline), 'code': code,
                               'name': quote.get('name') or name, 'symbol': sym.upper(),
                               'quote': quote, 'kline': kline, 'trends': trends,
                               'concepts': concepts, 'updated': time.strftime('%Y-%m-%d %H:%M:%S'),
                               'source': live_source or ('腾讯财经' if quote.get('time') else '新浪财经'),
                               'live_providers': list(live_providers.keys()), 'errors': errs})
        except Exception as err:
            return self._json({'ok': False, 'error': str(err)})

    def _stock_info(self, query):
        """?code=688137&period=2026-09 或 ?name=近岸蛋白：东方财富个股基本面/概念/业绩/资讯聚合。"""
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
            code = (params.get('code') or [''])[0].strip()
            name = (params.get('name') or [''])[0].strip()
            period = (params.get('period') or [''])[0].strip()
            if not re.match(r'^\d{6}$', code):
                code, name = _em_resolve_code(name or code)
            if not re.match(r'^\d{6}$', code):
                return self._json({'ok': False, 'error': '未识别到 A 股 6 位代码', 'name': name, 'code': ''})
            return self._json(_em_stock_bundle(code, name, period))
        except Exception as err:
            return self._json({'ok': False, 'error': str(err), 'code': '', 'name': ''})

    def _web_fetch(self, query):
        """?url=...：抓取网页正文（仅公网 http/https），返回标题/来源/发布时间/正文。"""
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(query).query)
            url = (params.get('url') or [''])[0].strip()
            if not url.startswith(('http://', 'https://')):
                return self._json({'ok': False, 'error': '仅支持 http/https 链接', 'url': url})
            if _is_private_url(url):
                return self._json({'ok': False, 'error': '出于安全限制，禁止抓取内网或本机地址', 'url': url})
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9'})
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read(2_000_000)
                ctype = resp.headers.get('Content-Type', '')
                final_url = resp.geturl()
            if _is_private_url(final_url):
                return self._json({'ok': False, 'error': '重定向目标为内网地址，已拒绝', 'url': url})
            text = _decode_html(raw, ctype)
            title, pub = '', ''
            if 'html' in ctype.lower() or '<html' in text[:4096].lower():
                tm = re.search(r'<title[^>]*>(.*?)</title>', text, re.S | re.I)
                title = _strip_tags(tm.group(1)) if tm else ''
                pm = re.search(r'<meta[^>]+(?:name|property)=["\'](?:article:published_time|pubdate|publishdate|date|og:updated_time)["\'][^>]+content=["\']([^"\']+)["\']', text, re.I)
                if pm:
                    pub = _date_from_text(pm.group(1))
                body = _strip_tags(text)
            else:
                body = text
            if not pub:
                pub = _date_from_text(body[:2000])
            body = re.sub(r'\s+', ' ', body).strip()[:12000]
            return self._json({'ok': True, 'url': final_url, 'title': title,
                               'source': _host_of(final_url), 'published_at': pub,
                               'text': body, 'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S')})
        except Exception as err:
            return self._json({'ok': False, 'error': str(err), 'url': params.get('url', [''])[0] if 'params' in locals() else ''})


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == '__main__':
    os.makedirs(DATA_DIR, exist_ok=True)
    print('smart-timeline running at http://127.0.0.1:%d/' % _ARGS.port)
    print('  root   = %s' % ROOT)
    print('  data   = %s' % DATA_DIR)
    print('  file   = %s' % DATA_FILE)
    sys.stdout.flush()
    with Server(('127.0.0.1', _ARGS.port), Handler) as httpd:
        httpd.serve_forever()
