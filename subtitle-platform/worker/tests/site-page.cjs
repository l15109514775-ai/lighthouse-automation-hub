'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {execFileSync} = require('node:child_process');

// Python is already required by the platform and worker offline checks. Use its
// HTML parser so comments, data-src attributes and inline JS are not entry points.
const parsePage = `
from html.parser import HTMLParser
import json, sys
class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts, self.ids, self.inert = [], [], []
    def handle_starttag(self, tag, attrs):
        if tag in ('template', 'noscript', 'textarea', 'title'):
            self.inert.append(tag)
        if self.inert:
            return
        attrs = dict(attrs)
        if attrs.get('id'):
            self.ids.append(attrs['id'])
        if tag == 'script' and attrs.get('src'):
            self.scripts.append(attrs['src'])
    def handle_endtag(self, tag):
        if self.inert and self.inert[-1] == tag:
            self.inert.pop()
page = Page()
page.feed(sys.stdin.buffer.read().decode('utf-8'))
page.close()
print(json.dumps({'sources': page.scripts, 'ids': page.ids}))
`;

const families = {
  workers: /^cloud-jobs\.workers(?:-[\d-]+)?\.js$/,
  tools: /^cloud-job-tools\.ops(?:-[\d-]+)?\.js$/,
  requests: /^subtitle-requests\.[\w-]+\.js$/,
  qqBinding: /^qq-binding\.bridge(?:-[\d-]+)?\.js$/,
  priority: /^priority-features(?:-[\d-]+)?\.js$/,
  passwordReset: /^password-reset(?:-[\d-]+)?\.js$/,
};

function readSitePage(site = path.resolve(__dirname, '../../site')) {
  const root = fs.realpathSync(site);
  const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
  const {sources, ids} = JSON.parse(execFileSync('python', ['-I', '-c', parsePage], {input: html, encoding: 'utf8'}));
  return {html, ids, script(family) {
    const matches = sources.map((src, index) => ({name: src.split(/[?#]/, 1)[0], index}))
      .filter(({name}) => families[family].test(path.posix.basename(name)));
    if (matches.length !== 1) throw Error(`index.html: expected one ${family} script, found ${matches.length}`);
    const {name, index} = matches[0];
    // Site entries are local relative paths. Reject traversal, remote URLs and
    // symlinks outside site/ instead of silently reading a different artifact.
    if (!/^(?:\.\/)?(?:[\w.-]+\/)*[\w.-]+$/.test(name) || name.split('/').includes('..'))
      throw Error(`index.html: non-local ${family} script: ${name}`);
    const file = fs.realpathSync(path.join(root, name));
    const relative = path.relative(root, file);
    if (relative === '..' || relative.startsWith('..' + path.sep) || path.isAbsolute(relative) || !fs.statSync(file).isFile())
      throw Error(`index.html: ${family} script is not a file inside site/: ${name}`);
    return {file, index};
  }};
}

module.exports = {readSitePage};
