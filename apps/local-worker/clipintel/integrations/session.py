"""Private foreground entry. The prompted provider and server share one process."""
import argparse
import getpass
import os
import re
from pathlib import Path
import socket
import sys
from urllib.parse import urlsplit
import warnings

import uvicorn
from ..api import create_app
from .secrets import CredentialError, MemoryCredentialStore
from .youtube_secrets import MemoryYouTubeKeyStore


def _origin_port(origin):
    parsed = urlsplit(origin)
    port = parsed.port if parsed.port is not None else 80
    if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1'
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment or not 1 <= port <= 65535):
        raise CredentialError('Use explicit HTTP IPv4 loopback origins with valid ports.')
    return port


def session_main(argv=None):
    parser = argparse.ArgumentParser(description='Run ClipIntel with hidden, session-only provider credentials.')
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--web-origin', default=os.environ.get('CLIPINTEL_WEB_ORIGIN', 'http://127.0.0.1:3000'))
    parser.add_argument('--api-origin', default=os.environ.get('CLIPINTEL_API_ORIGIN', 'http://127.0.0.1:8765'))
    parser.add_argument('--provider', choices=('twitch','youtube'), default='twitch')
    parser.add_argument('--project-reference', default='')
    parser.add_argument('--youtube-console-limit', type=int, default=10000)
    args = parser.parse_args(argv)
    store = MemoryYouTubeKeyStore() if args.provider=='youtube' else MemoryCredentialStore()
    app = None
    client = secret = None
    try:
        if args.provider=='youtube' and (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}',args.project_reference) or args.youtube_console_limit<1):
            raise CredentialError('Provide a stable nonsecret project reference and actual positive console quota.')
        port = _origin_port(args.api_origin)
        _origin_port(args.web_origin)
        # Refuse an occupied port before private entry or creating application data.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if os.name == 'nt':
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(('127.0.0.1', port))
        if not sys.stdin.isatty():
            raise CredentialError('Run the session in your own local terminal.')
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            if args.provider=='youtube':
                secret = getpass.getpass('YouTube API key (hidden, session only): ')
            else:
                client = getpass.getpass('Twitch Client ID (hidden, session only): ')
                secret = getpass.getpass('Twitch Client secret (hidden, session only): ')
        if args.provider=='youtube': store.store_key(secret,args.project_reference)
        else: store.store_twitch(client, secret)
        client = secret = None
        config = {'data_dir': args.data_dir, 'web_origin': args.web_origin,
                  'api_origin': args.api_origin,
                  'secure_cookies': os.environ.get('CLIPINTEL_SECURE_COOKIES') == '1'}
        if args.provider=='youtube':
            config['youtube_console_limit']=args.youtube_console_limit
            app = create_app(config, youtube_key_store=store)
        else:
            app = create_app(config, credential_store=store)
        print('Credentials held in this worker session only. Live discovery remains separately gated.')
        print('Keep this terminal open. Ctrl+C ends the session; restart requires private re-entry.')
        uvicorn.run(app, host='127.0.0.1', port=port, access_log=False)
        return 0
    except (Exception, KeyboardInterrupt, SystemExit):
        # Exceptions can contain credential values from lower layers; never echo them.
        print('Session stopped or could not start. Check loopback ports and local configuration; no secret is included.')
        return 1
    finally:
        client = secret = None
        store.clear()
        if app is not None:
            app.state.discovery.close()


if __name__ == '__main__':
    raise SystemExit(session_main())
