// Keep old receipts readable and never mistake a different post or a longer ID for this one.
const source = /^https:\/\/x\.com\/[A-Za-z0-9_-]+\/status\/([0-9]{1,30})$/;
const label = 'X 原帖编号 ';
const escaped = value => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

export function sourceMatcher(url) {
  const match = source.exec(url);
  if (!match) throw new Error('TWEET_CAPTION_SOURCE_MISMATCH');
  // Playwright concatenates neighbouring DOM nodes. The next UI label can start
  // immediately after an ID. Match candidates by complete decimal ID, then the
  // caller checks the exact caption and target account before reusing anything.
  return new RegExp('(?:' + escaped(url) + '|' + label + match[1] + ')(?![0-9])', 'u');
}

export function captionBinding(caption, url) {
  if (typeof caption !== 'string' || typeof url !== 'string') return null;
  const match = source.exec(url);
  if (!match) return null;
  const token = label + match[1];
  const labelled = caption.split(/\r?\n/).filter(line => line.startsWith(label));
  if (labelled.length) {
    return labelled.length === 1 && labelled[0] === token && !/https?:\/\//i.test(caption)
      ? { key: 'source_id', token } : null;
  }
  return new RegExp(escaped(url) + '(?![A-Za-z0-9_/?#])', 'u').test(caption)
    ? { key: 'source_url', token: url } : null;
}
