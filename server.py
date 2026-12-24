"""CHY 智能时间轴画布 · 本地服务（仅监听 127.0.0.1）。

提供静态页面、数据持久化（data/data.json）、文件上传、火山方舟 /models 跨域代理
以及 Bing 图片搜索代理。数据默认保存在本目录的 data/ 下，不会向上查找或写入其它目录。

用法：
  python server.py                       # 默认 http://127.0.0.1:8765/
  python server.py --port 9000           # 自定义端口
  python server.py --data-dir ./mydata   # 自定义数据目录

注意：本服务仅供本机使用，请勿暴露到公网；API Key 只保存在本地，不要提交到仓库。
"""
import argparse
import base64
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
FILE_PREFIX = '/files/'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36'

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


DATA_DIR = os.path.abspath(_ARGS.data_dir) if _ARGS.data_dir else os.path.join(ROOT, 'data')
DATA_FILE = os.path.join(DATA_DIR, 'data.json')
FILE_DIR = os.path.join(DATA_DIR, 'files')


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
            except FileNotFoundError:
                pass
            except Exception:
                pass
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
            self._json({'ok': True, 'id': fid, 'name': name, 'size': len(raw),
                        'mime': mime, 'ext': ext, 'url': url})
        except Exception as err:
            self._json({'ok': False, 'error': str(err)})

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
