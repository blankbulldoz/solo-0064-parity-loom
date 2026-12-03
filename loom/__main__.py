import argparse
from pathlib import Path

from .demo import seed
from .errors import LoomError
from .geometry import Geometry
from .service import Array
from .web import Server


def main():
    parser = argparse.ArgumentParser(description='启动栅衡本机存储工作台')
    parser.add_argument('--root', type=Path, default=Path('.loom-local'))
    parser.add_argument('--port', type=int, default=8724)
    parser.add_argument('--create', nargs=3, type=int, metavar=('成员数', '条带数', '块字节'))
    parser.add_argument('--demo', action='store_true', help='以 4 成员演示几何启动，并在空阵列填入五个条带')
    parser.add_argument('--quiet', action='store_true')
    args = parser.parse_args()
    geometry = args.create or ([4, 16, 16] if args.demo else None)
    try:
        array = Array(args.root.resolve(), Geometry(*geometry) if geometry else None)
        if args.demo:
            seed(array)
        with Server(array, args.port, args.quiet) as server:
            print(f'http://127.0.0.1:{server.server_address[1]}/', flush=True)
            server.serve_forever()
    except (LoomError, OSError, OverflowError) as error:
        parser.exit(1, f'栅衡：{error}\n')
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
