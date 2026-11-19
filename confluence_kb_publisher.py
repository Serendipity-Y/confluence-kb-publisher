#!/usr/bin/env python3
"""Preview and publish a single page to self-managed Confluence."""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from datetime import date
import fcntl
import hashlib
import html
import http.client
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zipfile import ZipFile

NS = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
PAGE_ID = re.compile(r'[1-9][0-9]{0,31}')
SPACE_KEY = re.compile(r'[A-Za-z0-9~][A-Za-z0-9_~-]{0,63}')
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class PublishError(RuntimeError):
    """An error whose message is safe to display without response bodies."""


class Rejected(PublishError):
    """The service explicitly rejected a create request."""


def today():
    return date.today()


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def render(markdown, day):
    from markdown_it import MarkdownIt

    parser = MarkdownIt('commonmark', {'html': False}).enable('table')
    tokens = parser.parse(markdown)
    titles = [i for i, token in enumerate(tokens)
              if token.type == 'heading_open' and token.tag == 'h1' and token.level == 0]
    if len(titles) != 1:
        raise PublishError('The document must have one top-level H1 page title.')
    index = titles[0]

    def visit(items):
        for item in items:
            if item.type == 'image':
                raise PublishError('Images are unsupported. Review the source before publishing.')
            if item.type == 'text':
                item.content = item.content.replace('{{publish_date}}', day.isoformat())
            if item.children:
                visit(item.children)

    visit(tokens[:index])
    visit(tokens[index + 3:])
    title = ''.join(token.content for token in tokens[index + 1].children
                    if token.type in {'text', 'code_inline'}).strip()
    if not title or len(title) > 250:
        raise PublishError('The page title must contain 1 to 250 characters.')
    del tokens[index:index + 3]
    storage = parser.renderer.render(tokens, parser.options, {})
    if not Content(storage).signature()[0]:
        raise PublishError('The article body is empty.')
    return title, storage


def extract_docx(path):
    with ZipFile(path) as archive:
        if sum(i.file_size for i in archive.infolist()) > 64 * 1024 * 1024:
            raise PublishError('The expanded Word file exceeds 64 MiB.')
        root = ET.fromstring(archive.read('word/document.xml'))
        body = root.find('w:body', NS)
        if body is None:
            raise PublishError('Word document has no body.')
        if root.find('.//w:tc/w:tbl', NS) is not None or any(node.tag not in {'{' + NS['w'] + '}' + tag for tag in ('p', 'tbl', 'sectPr')} for node in body):
            raise PublishError('Word contains nested tables or unsupported content blocks.')
        for tag in ('drawing', 'pict', 'ins', 'del', 'altChunk', 'footnoteReference', 'endnoteReference', 'vMerge', 'gridSpan'):
            if root.find('.//w:' + tag, NS) is not None:
                raise PublishError('Word contains images, revisions, or unsupported formatting. Review it first.')
        styles = {}
        if 'word/styles.xml' in archive.namelist():
            for s in ET.fromstring(archive.read('word/styles.xml')).findall('w:style', NS):
                name = s.find('w:name', NS)
                styles[s.get('{' + NS['w'] + '}styleId')] = name.get('{' + NS['w'] + '}val', '') if name is not None else ''
        links = {}
        if 'word/_rels/document.xml.rels' in archive.namelist():
            for link in ET.fromstring(archive.read('word/_rels/document.xml.rels')):
                if link.get('Type', '').endswith('/hyperlink'):
                    links[link.get('Id')] = link.get('Target', '')
    def text(node):
        return ''.join((n.text or '') if n.tag.endswith('}t') else '\n' if n.tag.endswith(('}br', '}cr')) else '\t' if n.tag.endswith('}tab') else '' for n in node.iter())
    def escaped(value):
        return re.sub(r'([\\`*_{}\[\]<>#|])', r'\\\1', value)
    def paragraph(node):
        parts = []
        for child in node:
            if child.tag.endswith('}hyperlink'):
                target = links.get(child.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'), '')
                if urllib.parse.urlsplit(target).scheme not in {'http', 'https'}:
                    raise PublishError('Word contains an unsupported or local hyperlink.')
                parts.append('[' + escaped(text(child)) + '](' + urllib.parse.quote(target, safe=':/?#[]@!$&\'*+,;=%') + ')')
            else:
                parts.append(escaped(text(child)))
        return ''.join(parts)
    result = []
    for node in body:
        if node.tag.endswith('}tbl'):
            rows = [[' '.join(paragraph(p) for p in c.findall('w:p', NS)).replace('\n', ' ') for c in row.findall('w:tc', NS)] for row in node.findall('w:tr', NS)]
            if rows:
                if len({len(row) for row in rows}) != 1:
                    raise PublishError('Word table rows have different widths.')
                result.extend(['| ' + ' | '.join(rows[0]) + ' |', '| ' + ' | '.join(['---'] * len(rows[0])) + ' |'])
                result.extend('| ' + ' | '.join(row) + ' |' for row in rows[1:])
        elif node.tag.endswith('}p') and text(node).strip():
            value = text(node)
            style = node.find('w:pPr/w:pStyle', NS)
            style_id = style.get('{' + NS['w'] + '}val', '') if style is not None else ''
            name = styles.get(style_id, style_id).lower().replace(' ', '')
            if 'code' in name:
                fence = '`' * max(3, max((len(m[0]) + 1 for m in re.finditer(r'`+', value)), default=3))
                result.append(fence + '\n' + value + '\n' + fence)
            elif name == 'title':
                result.append('# ' + paragraph(node))
            elif re.fullmatch(r'heading[1-5]', name):
                result.append('#' * (int(name[-1]) + 1) + ' ' + paragraph(node))
            else:
                prefix = '- ' if 'listbullet' in name else '1. ' if 'listnumber' in name or node.find('w:pPr/w:numPr', NS) is not None else ''
                result.append(prefix + paragraph(node).replace('\n', '  \n'))
        result.append('')
    return '\n'.join(result).strip() + '\n'


def write_new(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(value)


def prepare(source, output, space, parent, day=None):
    day = day or today()
    if not SPACE_KEY.fullmatch(space) or not PAGE_ID.fullmatch(parent):
        raise PublishError('Invalid space key or parent page ID.')
    markdown = Path(source).read_text(encoding='utf-8')
    title, storage = render(markdown, day)
    draft = {'title': title, 'space': space, 'parent': parent, 'date': day.isoformat(),
             'source_sha256': digest(markdown), 'storage_sha256': digest(storage)}
    Path(output).mkdir(mode=0o700, parents=True, exist_ok=False)
    write_new(Path(output) / 'article.md', markdown)
    write_new(Path(output) / 'draft.json', json.dumps(draft, ensure_ascii=False, indent=2))
    preview = '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src &#39;none&#39;; style-src &#39;unsafe-inline&#39;"><style>body{max-width:960px;margin:36px auto;font:16px/1.7 sans-serif;padding:0 20px}table{border-collapse:collapse;max-width:100%}td,th{border:1px solid #ccd;padding:8px}pre{padding:16px;background:#f5f5f5;white-space:pre-wrap;overflow-wrap:anywhere}h2{margin-top:32px}</style>'
    write_new(Path(output) / 'preview.html', preview + '<h1>' + html.escape(title) + '</h1>' + storage)
    return draft


def load_draft(bundle):
    draft = json.loads((Path(bundle) / 'draft.json').read_text())
    if not SPACE_KEY.fullmatch(draft['space']) or not PAGE_ID.fullmatch(draft['parent']):
        raise PublishError('Invalid space key or parent page ID in the draft.')
    markdown = (Path(bundle) / 'article.md').read_text()
    title, storage = render(markdown, date.fromisoformat(draft['date']))
    if title != draft['title'] or digest(markdown) != draft['source_sha256'] or digest(storage) != draft['storage_sha256']:
        raise PublishError('Draft contents changed. Prepare a new preview before publishing.')
    return draft, storage


class Content(HTMLParser):
    BLOCKS = {'p', 'div', 'blockquote', 'pre', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tr', 'td', 'th',
              'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}

    @staticmethod
    def normalized(value):
        return re.sub(r'\s+', ' ', value).strip()

    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.words, self.codes, self.rows, self.links, self.inlines = [], [], [], [], []
        self.code = self.row = self.cell = None
        self.inline = None
        self.heading = None
        self.headings = []
        self.lists = []
        self.feed(value)
    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCKS: self.words.append(' ')
        if tag in self.BLOCKS and self.cell is not None: self.cell.append(' ')
        if tag in {'ul', 'ol', 'li'}:
            self.lists.append((tag, dict(attrs).get('start', '1') if tag == 'ol' else dict(attrs).get('value', '')))
        if re.fullmatch(r'h[1-6]', tag): self.heading = (tag, [])
        if tag == 'pre': self.code = []
        if tag == 'code' and self.code is None: self.inline = []
        if tag == 'a': self.links.append(dict(attrs).get('href', ''))
        if tag == 'tr': self.row = []
        if tag in ('td', 'th'): self.cell = []
        if tag == 'br': self.handle_data('\n')
    def handle_data(self, value):
        self.words.append(value)
        if self.code is not None: self.code.append(value)
        if self.cell is not None: self.cell.append(value)
        if self.inline is not None: self.inline.append(value)
        if self.heading is not None: self.heading[1].append(value)
    def handle_endtag(self, tag):
        if tag in self.BLOCKS: self.words.append(' ')
        if tag in self.BLOCKS and self.cell is not None: self.cell.append(' ')
        if tag in {'ul', 'ol', 'li'}: self.lists.append(('/' + tag, ''))
        if self.heading is not None and tag == self.heading[0]:
            self.headings.append((tag, self.normalized(''.join(self.heading[1])))); self.heading = None
        if tag == 'pre' and self.code is not None:
            self.codes.append(''.join(self.code).replace('\r\n', '\n').rstrip('\n')); self.code = None
        if tag == 'code' and self.inline is not None:
            self.inlines.append(''.join(self.inline)); self.inline = None
        if tag in ('td', 'th') and self.cell is not None:
            if self.row is not None: self.row.append(self.normalized(''.join(self.cell)))
            self.cell = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(self.row); self.row = None
    def signature(self):
        return self.normalized(''.join(self.words)), self.codes, self.rows, self.links, self.inlines, self.headings, self.lists


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


class Confluence:
    def __init__(self, base_url, authorization):
        url = urllib.parse.urlsplit(base_url.strip())
        local_http = url.scheme == 'http' and url.hostname in {'127.0.0.1', '::1'}
        if ((url.scheme != 'https' and not local_http) or not url.hostname or url.username is not None
                or url.query or url.fragment or re.search(r'[\s\\]', base_url.strip())):
            raise PublishError('Set CONFLUENCE_URL to the HTTPS site URL, including any context path.')
        port = url.port
        host = f'[{url.hostname}]' if ':' in url.hostname else url.hostname
        default = {'https': 443, 'http': 80}[url.scheme]
        netloc = f'{host}:{port}' if port is not None and port != default else host
        self.base_url = urllib.parse.urlunsplit((url.scheme, netloc, url.path.rstrip('/'), '', ''))
        self.headers = {'Authorization': authorization, 'Accept': 'application/json'}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    @classmethod
    def from_environment(cls):
        site = os.environ.get('CONFLUENCE_URL', '')
        token = os.environ.get('CONFLUENCE_TOKEN')
        username = os.environ.get('CONFLUENCE_USERNAME')
        password = os.environ.get('CONFLUENCE_PASSWORD')
        if token and not (username or password) and re.fullmatch(r'[!-~]+', token):
            return cls(site, 'Bearer ' + token)
        if not token and username and password and ':' not in username:
            encoded = base64.b64encode(f'{username}:{password}'.encode()).decode('ascii')
            return cls(site, 'Basic ' + encoded)
        raise PublishError('Supply CONFLUENCE_TOKEN or CONFLUENCE_USERNAME and CONFLUENCE_PASSWORD.')

    def request(self, path, *, params=None, payload=None):
        url = self.base_url + '/rest/api/' + path
        if params:
            url += '?' + urllib.parse.urlencode(params)
        headers = dict(self.headers)
        data = None
        if payload is not None:
            headers['Content-Type'] = 'application/json; charset=utf-8'
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=30) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            with error:
                status = error.code
                if payload is not None and status in {400, 401, 403, 404, 413, 415, 422}:
                    if 'json' in error.headers.get('Content-Type', '').lower():
                        try:
                            raw = error.read(16385)
                            detail = json.loads(raw) if len(raw) <= 16384 else None
                        except (ValueError, OSError, http.client.HTTPException):
                            detail = None
                        if (isinstance(detail, dict) and detail.get('statusCode') == status
                                and isinstance(detail.get('message'), str)):
                            raise Rejected(f'Confluence rejected the request (HTTP {status}).') from None
                raise PublishError(f'Confluence returned HTTP {status}.') from None
        except (OSError, http.client.HTTPException) as error:
            raise PublishError(f'Confluence connection failed ({type(error).__name__}).') from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise PublishError('Confluence response exceeds 8 MiB.')
        try:
            value = json.loads(raw)
        except ValueError:
            raise PublishError('Confluence did not return valid JSON.') from None
        if not isinstance(value, dict):
            raise PublishError('Confluence returned an unexpected response.')
        return value


def check_target(client, draft):
    identity = client.request('user/current')
    if identity.get('type') != 'known' or not (identity.get('username') or identity.get('userKey')):
        raise PublishError('Confluence did not confirm an authenticated user.')
    page = client.request('content/' + draft['parent'], params={'expand': 'space,ancestors'})
    if (str(page.get('id')) != draft['parent'] or page.get('type') != 'page'
            or page.get('status') != 'current' or page.get('space', {}).get('key') != draft['space']):
        raise PublishError('The target parent is not a current page in the requested space.')
    return page


def matches(client, draft):
    response = client.request('content', params={'type': 'page', 'status': 'current', 'spaceKey': draft['space'],
                                                'title': draft['title'], 'limit': 2})
    results = response.get('results')
    if not isinstance(results, list) or any(not isinstance(page, dict) or not PAGE_ID.fullmatch(str(page.get('id')))
                                            for page in results):
        raise PublishError('Invalid duplicate check response.')
    if response.get('_links', {}).get('next'):
        raise PublishError('Multiple matching pages exist. Resolve them before publishing.')
    return results


def receipt(client, draft, page_id, status, **details):
    return {'status': status, 'id': page_id, 'title': draft['title'],
            'url': client.base_url + '/pages/viewpage.action?pageId=' + page_id, **details}


def verify(client, draft, storage, page_id):
    if not PAGE_ID.fullmatch(page_id):
        raise PublishError('Invalid page ID in the submission record.')
    page = client.request('content/' + page_id, params={'expand': 'space,ancestors,version,body.storage'})
    if (str(page.get('id')) != page_id or page.get('type') != 'page' or page.get('title') != draft['title']
            or page.get('status') != 'current' or page.get('space', {}).get('key') != draft['space']
            or not page.get('ancestors') or str(page['ancestors'][-1].get('id')) != draft['parent']):
        raise PublishError('The saved page title, space, status or parent differs from the draft.')
    if Content(page['body']['storage']['value']).signature() != Content(storage).signature():
        raise PublishError('The saved page content differs from the draft. Review the page before further changes.')
    return receipt(client, draft, page_id, 'verified', version=page.get('version', {}).get('number'))


def atomic_json(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.submission-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def target_lock(key):
    state = Path(os.environ.get('XDG_STATE_HOME') or (Path.home() / '.local/state')) / 'confluence-kb-publisher'
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.is_symlink() or state.stat().st_uid != os.getuid():
        raise PublishError('The submission state directory must be a real directory owned by the current user.')
    state.chmod(0o700)
    fd = os.open(state / (key + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PublishError('A submission for this page is already running.') from None
        yield state / (key + '.json')


def publish(bundle, client, *, reconcile=False):
    draft, storage = load_draft(bundle)
    check_target(client, draft)
    key = digest(json.dumps([client.base_url, draft['space'], draft['title']], ensure_ascii=False))
    fingerprint = digest(json.dumps([draft['parent'], storage], ensure_ascii=False))
    with target_lock(key) as journal:
        if journal.is_symlink():
            raise PublishError('The submission record must not be a symlink.')
        record = json.loads(journal.read_text()) if journal.exists() else {}
        if record and record['status'] != 'rejected':
            if record['fingerprint'] != fingerprint:
                raise PublishError('This title has a submission record. Reconcile with the original bundle.')
            if record.get('id'):
                page_id = record['id']
            else:
                found = matches(client, draft)
                if len(found) != 1:
                    raise PublishError('The previous create request is unresolved. No second request was sent.')
                page_id = str(found[0]['id'])
        else:
            if reconcile:
                raise PublishError('There is no pending or successful submission record to reconcile.')
            if matches(client, draft):
                raise PublishError('A page with this title already exists in the space.')
            if draft['date'] != today().isoformat():
                raise PublishError('The preview is stale. Prepare a new bundle for the current date.')
            record = {'status': 'sending', 'fingerprint': fingerprint, 'title': draft['title'],
                      'space': draft['space'], 'parent': draft['parent'], 'date': draft['date']}
            atomic_json(journal, record)
            payload = {'type': 'page', 'title': draft['title'], 'space': {'key': draft['space']},
                       'ancestors': [{'id': draft['parent']}],
                       'body': {'storage': {'value': storage, 'representation': 'storage'}}}
            try:
                response = client.request('content', payload=payload)
                page_id = str(response.get('id'))
                if not PAGE_ID.fullmatch(page_id):
                    raise PublishError('The create response did not contain a valid page ID.')
            except Rejected as error:
                atomic_json(journal, {**record, 'status': 'rejected', 'reason': str(error)})
                raise
            except PublishError as error:
                atomic_json(journal, {**record, 'status': 'uncertain', 'reason': str(error)})
                raise PublishError(f'{error} Creation outcome is unknown. Use reconcile with this bundle.') from None
            created = receipt(client, draft, page_id, 'created')
            atomic_json(journal, {**record, **created})
            atomic_json(bundle / 'receipt.json', created)
        verified = verify(client, draft, storage, page_id)
        atomic_json(journal, {**record, **verified})
        atomic_json(bundle / 'receipt.json', verified)
        return verified


def main(argv=None):
    import sys

    parser = argparse.ArgumentParser(description='Preview and publish a page to self-managed Confluence.')
    commands = parser.add_subparsers(dest='command', required=True)
    extract = commands.add_parser('extract', help='extract a reviewable Markdown draft from Word')
    extract.add_argument('source', type=Path)
    extract.add_argument('--output', type=Path, required=True)
    draft = commands.add_parser('prepare', help='generate an offline preview bundle')
    draft.add_argument('source', type=Path)
    draft.add_argument('--output', type=Path, required=True)
    draft.add_argument('--space', required=True)
    draft.add_argument('--parent', required=True)
    for name, help_text in (
            ('check', 'read the target space and look for duplicates'),
            ('publish', 'create one page and verify the saved content'),
            ('reconcile', 'look up a previous submission without creating a page')):
        commands.add_parser(name, help=help_text).add_argument('bundle', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'extract':
            write_new(args.output, extract_docx(args.source))
            result = {'draft': str(args.output), 'review_required': True}
        elif args.command == 'prepare':
            result = prepare(args.source, args.output, args.space, args.parent)
        elif args.command == 'check':
            metadata, _ = load_draft(args.bundle)
            client = Confluence.from_environment()
            parent = check_target(client, metadata)
            result = {'title': metadata['title'], 'space': metadata['space'],
                      'parent_path': [page['title'] for page in parent.get('ancestors', [])] + [parent['title']],
                      'duplicates': [{'id': page['id'], 'title': page.get('title')} for page in matches(client, metadata)]}
        else:
            result = publish(args.bundle, Confluence.from_environment(), reconcile=args.command == 'reconcile')
    except Exception as error:
        message = str(error) if isinstance(error, PublishError) else f'Operation failed ({type(error).__name__}).'
        print(json.dumps({'error': message}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
