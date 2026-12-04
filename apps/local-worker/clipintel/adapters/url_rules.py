"""Conservative offline normalization; never resolves a handle or contacts a host."""
import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, unquote
from clipintel.management.errors import ManagementError


def normalize_url(value: str) -> str:
    try:
        if len(value)>2048 or any(c.isspace() or ord(c)<32 for c in value) or '\\' in value:
            raise ValueError()
        parsed = urlsplit(value)
        host = (parsed.hostname or '').encode('idna').decode('ascii').lower()
        if parsed.scheme != 'https' or not host or parsed.username or parsed.password or parsed.fragment:
            raise ValueError()
        if parsed.port not in (None,443) or host.endswith('.') or host in ('localhost',) or '.' not in host:
            raise ValueError()
        if host.endswith(('.localhost','.local','.internal')):
            raise ValueError()
        try:
            if not ipaddress.ip_address(host).is_global:
                raise ValueError('private address')
        except ValueError as err:
            if str(err) == 'private address' or ':' in host or re.fullmatch(r'[0-9.]+',host):
                raise ValueError() from None
        if not re.fullmatch(r'[a-z0-9.-]+',host):
            raise ValueError()
        path = parsed.path or '/'
        if any(ord(c)<32 for c in unquote(path)) or re.search(r'(?i)(token|signature|secret|password|api[_-]?key)[=:]',unquote(path)):
            raise ValueError()
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        if len({key for key,_ in pairs}) != len(pairs):
            raise ValueError()
        # Provider-specific aliases are restricted to known public URL forms.
        if host in ('youtube.com','www.youtube.com','m.youtube.com','youtu.be'):
            if any(key not in ('v','list','t','index','start') or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}',val) for key,val in pairs):
                raise ValueError()
            if host == 'youtu.be':
                video = path.strip('/')
                if not re.fullmatch(r'[A-Za-z0-9_-]+',video):
                    raise ValueError()
                pairs = [('v',video)] + [(k,v) for k,v in pairs if k!='v']
                path = '/watch'
            else:
                path = path.rstrip('/') or '/'
            host = 'www.youtube.com'
        elif pairs or parsed.query:
            raise ValueError()
        return urlunsplit(('https',host,path,urlencode(sorted(pairs)),''))
    except (ValueError,UnicodeError):
        raise ManagementError(422,'unsafe_url','Use a public HTTPS URL without credentials or unknown query/fragment fields.', ['url']) from None
