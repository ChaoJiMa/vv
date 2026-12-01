"""小贝客服独立网页启动入口：链接token验权后绑定用户及报告，不另行登录。"""

import argparse
import os
from pathlib import Path


if __name__ == '__main__':
    # web入口独立运行，不让main的启动兼容逻辑误启动终端问答。
    from importlib.util import find_spec
    import subprocess
    import sys
    secure_python = Path(__file__).parent / '.venv-web' / 'Scripts' / 'python.exe'
    if (secure_python.is_file() and Path(sys.executable).resolve() != secure_python.resolve()) or not all(find_spec(name) for name in ('dotenv', 'httpx', 'jwt', 'openai', 'zai')):
        # 客服专用环境优先，不改系统Anaconda及原终端环境；旧入口仍自动进入受维护运行时。
        python = secure_python if secure_python.is_file() else Path(__file__).parent / '.venv' / 'Scripts' / 'python.exe'
        if python.is_file() and Path(sys.executable).resolve() != python.resolve():
            raise SystemExit(subprocess.call([str(python), '-X', 'utf8', '-u', str(Path(__file__).resolve()), *sys.argv[1:]]))
    if sys.version_info < (3, 11):
        raise SystemExit('客服网页需要受维护的Python版本，请先创建Python 3.14专用环境。')

from dotenv import load_dotenv
from report_assistant.runtime.config import ModelSettings
from report_assistant.runtime.logging import configure_private_logging
from report_assistant.ui.web_app import WebAssistant
from report_assistant.ui.web_sessions import WebSessions
from report_assistant.ui.web_server import make_server


def main():
    """默认连接真实业务接口；只有显式演示参数才启用虚构报告和隔离历史。"""
    parser = argparse.ArgumentParser(description='小贝客服独立网页')
    parser.add_argument('--demo', action='store_true', help='仅使用虚构演示报告')
    parser.add_argument('--offline', action='store_true', help='关闭外部模型请求')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    configure_private_logging()
    if not args.demo:
        load_dotenv(Path(__file__).with_name('.env'))
    external = os.getenv('REPORT_EXTERNAL_MODEL', 'off').strip()
    if external not in {'on', 'off'}:
        raise ValueError('模型开关配置无效。')
    enabled = not args.offline and external == 'on'
    settings = ModelSettings.from_env(enabled=enabled)
    # 正常入口只等待链接token/reportId，不启动验证码登录，也不绑定本机配置账号。
    legacy_mode = os.getenv('REPORT_WEB_ALLOW_LEGACY_LINK', 'on').strip()
    if legacy_mode not in {'on', 'off'}:
        raise ValueError('网页入口兼容配置无效。')
    app = (WebAssistant(settings, source='demo',
             history_path=Path(__file__).parent / '.eval' / 'web-demo' / 'history.sqlite3')
           if args.demo else WebSessions(settings, base_url=os.getenv('REPORT_API_BASE_URL', '').strip(),
               allow_legacy=legacy_mode == 'on'))
    server = None
    try:
        server = make_server(app, args.port)
        print(f'小贝客服页面：http://127.0.0.1:{server.server_port}', flush=True)
        server.serve_forever()
    finally:
        if server is not None:
            server.server_close()
        app.close()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('小贝客服页面已关闭。')
    except Exception:
        print('页面暂时无法启动，请检查本地服务配置和端口。')
        raise SystemExit(1)
