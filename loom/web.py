from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
import traceback
from urllib.parse import urlsplit

from .errors import LoomError, invalid, missing
from .routes import API, get, post
from .wire import json_body, query_values


STATIC = Path(__file__).resolve().parent.parent / 'static'
ASSET = re.compile(r'/assets/([a-z][a-z-]*\.(?:css|js))\Z')
MIME = {'.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript'}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, array, port, quiet=False):
        self.array = array
        self.quiet = quiet
        super().__init__(('127.0.0.1', port), Handler)
        port = self.server_address[1]
        self.hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        if port == 80:
            self.hosts.update(('localhost', '127.0.0.1'))


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def log_message(self, message, *args):
        if not self.server.quiet:
            super().log_message(message, *args)

    def reply(self, status, content, mime):
        self.send_response(status)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def json(self, status, data):
        self.reply(status, json.dumps(data, ensure_ascii=False).encode(), 'application/json')

    def serve_route(self, write=False):
        try:
            host = self.headers.get('Host')
            if host not in self.server.hosts:
                raise LoomError(403, 'local_only', '仅接受本机工作台访问')
            if write and self.headers.get('Origin', f'http://{host}') != f'http://{host}':
                raise LoomError(403, 'origin_denied', '请从同源工作台发出写入')
            parsed = urlsplit(self.path)
            if parsed.path.startswith(API):
                route = parsed.path[len(API):]
                if write:
                    result = post(self.server.array, route, json_body(self.headers, self.rfile))
                else:
                    result = get(self.server.array, route, query_values(parsed.query))
                self.json(200, result)
            elif write:
                raise missing('未找到写入入口')
            else:
                self.asset(parsed.path)
        except LoomError as error:
            self.json(error.status, dict(error=error.code, message=error.message, details=error.details))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except ValueError:
            error = invalid('请求参数格式不正确')
            self.json(error.status, dict(error=error.code, message=error.message, details={}))
        except sqlite3.OperationalError as error:
            if getattr(error, 'sqlite_errorcode', 0) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self.json(503, dict(error='catalog_busy', message='阵列目录暂忙，可稍后重试', details={}))
            else:
                self.storage_error(error)
        except (OSError, sqlite3.DatabaseError) as error:
            self.storage_error(error)
        except Exception as error:  # 未预期的业务缺陷也要返回 JSON，而不是断连
            traceback.print_exc()
            self.json(500, dict(error='internal_error', message='工作台内部处理失败，请查看服务日志',
                                details=dict(type=type(error).__name__, message=str(error))))

    def storage_error(self, error):
        self.log_error('%s', type(error).__name__)
        self.json(500, dict(error='storage_error', message='介质操作未完成，请核对阵列状态', details={}))

    def asset(self, route):
        match = ASSET.fullmatch(route)
        if route == '/':
            candidate = STATIC / 'index.html'
        elif match:
            candidate = STATIC / match[1]
        else:
            raise missing('未找到该页面')
        if not candidate.is_file():
            raise missing('未找到该资源')
        self.reply(200, candidate.read_bytes(), MIME[candidate.suffix])

    def do_GET(self):
        self.serve_route()

    def do_POST(self):
        self.serve_route(write=True)
