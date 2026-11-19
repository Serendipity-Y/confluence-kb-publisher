from contextlib import redirect_stderr
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import confluence_kb_publisher as publisher


EXAMPLE = Path(__file__).resolve().parents[1] / 'examples/article.md'


class PreviewTests(unittest.TestCase):
    def test_preview_retains_content_and_renders_information(self):
        sample = EXAMPLE.read_text() + '\n```text\n  {{publish_date}}\n```\n'
        title, storage = publisher.render(sample, date(2030, 2, 1))
        content = publisher.Content(storage)
        self.assertEqual(title, 'Troubleshoot a delayed backup')
        self.assertIn(['Publication date', '2030-02-01'], content.rows)
        self.assertIn('  {{publish_date}}', content.codes)
        self.assertIn('scheduled', content.inlines)
        self.assertIn('https://example.org/backup-runbook', content.links)

    def test_word_extraction_uses_only_document_data(self):
        with tempfile.TemporaryDirectory() as root:
            docx = Path(root) / 'fictional.docx'
            with ZipFile(docx, 'w') as archive:
                archive.writestr('word/document.xml', f'''<w:document xmlns:w="{publisher.NS['w']}"><w:body>
                <w:p><w:pPr><w:pStyle w:val="Title"/></w:pPr><w:r><w:t>Example title</w:t></w:r></w:p>
                <w:p><w:r><w:t>Synthetic paragraph.</w:t></w:r></w:p></w:body></w:document>''')
            self.assertEqual(publisher.extract_docx(docx), '# Example title\n\nSynthetic paragraph.\n')


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.bundle = self.root / 'draft'
        self.posts, self.mode, self.page = 0, 'normal', None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, status, value, content_type='application/json', **headers):
                raw = json.dumps(value).encode() if content_type == 'application/json' else value.encode()
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(raw)))
                for name, content in headers.items():
                    self.send_header(name, content)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get('Authorization') != 'Bearer fixture-token':
                    self.reply(401, {})
                    return
                url = urlsplit(self.path)
                if url.path == '/wiki/rest/api/user/current':
                    self.reply(200, {'type': 'known', 'username': 'fixture'})
                elif url.path == '/wiki/rest/api/content/12345':
                    self.reply(200, {'id': '12345', 'type': 'page', 'status': 'current',
                                     'space': {'key': 'DEMO'}, 'title': 'Example parent'})
                elif url.path == '/wiki/rest/api/content' and parse_qs(url.query).get('title') == ['Troubleshoot a delayed backup']:
                    self.reply(200, {'results': [{'id': '67890'}] if owner.page else []})
                elif url.path == '/wiki/rest/api/content/67890' and owner.page:
                    self.reply(200, owner.page)
                else:
                    self.reply(404, {})

            def do_POST(self):
                if self.path != '/wiki/rest/api/content' or self.headers.get('Authorization') != 'Bearer fixture-token':
                    self.reply(401, {})
                    return
                owner.posts += 1
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if owner.mode == 'html403':
                    self.reply(403, '<html>fixture refused</html>', 'text/html')
                    return
                if owner.mode == 'redirect':
                    self.reply(307, {}, Location='/wiki/rest/api/content')
                    return
                owner.page = {**payload, 'id': '67890', 'status': 'current', 'version': {'number': 1}}
                if owner.mode == 'lost_reply':
                    self.close_connection = True
                else:
                    self.reply(200, {'id': '67890'})

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join()))
        environment = {'CONFLUENCE_URL': f'http://127.0.0.1:{server.server_port}/wiki',
                       'CONFLUENCE_TOKEN': 'fixture-token', 'XDG_STATE_HOME': str(self.root / 'state')}
        self.enter_environment(environment)
        publisher.prepare(EXAMPLE, self.bundle, 'DEMO', '12345')
        self.client = publisher.Confluence.from_environment()

    def enter_environment(self, environment):
        manager = patch.dict('os.environ', environment, clear=True)
        manager.start()
        self.addCleanup(manager.stop)

    def test_check_and_publish_then_read_back_once(self):
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(publisher.main(['check', str(self.bundle)]), 0)
        self.assertEqual(json.loads(output.getvalue())['parent_path'], ['Example parent'])
        self.assertEqual(self.posts, 0)
        result = publisher.publish(self.bundle, self.client)
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result, json.loads((self.bundle / 'receipt.json').read_text()))
        self.assertEqual(publisher.publish(self.bundle, self.client, reconcile=True), result)
        self.assertEqual(self.posts, 1)

    def test_lost_create_reply_reconciles_without_duplicate(self):
        self.mode = 'lost_reply'
        with self.assertRaisesRegex(publisher.PublishError, 'outcome is unknown'):
            publisher.publish(self.bundle, self.client)
        self.assertEqual(publisher.publish(self.bundle, self.client, reconcile=True)['id'], '67890')
        self.assertEqual(self.posts, 1)

    def test_html_403_blocks_retries(self):
        self.mode = 'html403'
        with redirect_stderr(io.StringIO()) as output:
            self.assertEqual(publisher.main(['publish', str(self.bundle)]), 2)
        self.assertIn('HTTP 403', output.getvalue())
        self.assertNotIn('fixture refused', output.getvalue())
        with self.assertRaisesRegex(publisher.PublishError, 'unresolved'):
            publisher.publish(self.bundle, self.client)
        self.assertEqual(self.posts, 1)

    def test_create_does_not_follow_redirects(self):
        self.mode = 'redirect'
        with self.assertRaisesRegex(publisher.PublishError, 'HTTP 307'):
            publisher.publish(self.bundle, self.client)
        self.assertEqual(self.posts, 1)

    def test_changed_remote_content_fails_verification(self):
        publisher.publish(self.bundle, self.client)
        self.page['body']['storage']['value'] = '<p>Changed content</p>'
        with self.assertRaisesRegex(publisher.PublishError, 'differs'):
            publisher.publish(self.bundle, self.client, reconcile=True)
        self.assertEqual(self.posts, 1)

    def test_authenticated_destination_cannot_be_remote_plain_http(self):
        with self.assertRaisesRegex(publisher.PublishError, 'HTTPS'):
            publisher.Confluence('http://confluence.example.org', 'Bearer fixture-token')
