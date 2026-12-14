import assert from 'node:assert/strict';
import {test} from 'node:test';
import {captionBinding, sourceMatcher} from '../adapters/tweet_caption.mjs';

test('find the same submitted source across both caption formats', () => {
  const id='9000000000000000123',url='https://x.com/example_handle_b/status/'+id;
  const legacy='主播 原帖：'+url, current='主播｜原帖中文翻译（非原图）\nX 原帖编号 '+id+'\n附被引用原帖及主播引推。';
  const match=sourceMatcher(url);
  assert.deepEqual(captionBinding(current,url),{key:'source_id',token:'X 原帖编号 '+id});
  assert.deepEqual(captionBinding(legacy,url),{key:'source_url',token:url});
  for(const text of [current,legacy,current.replaceAll('\n',' ')]) assert.ok(match.test(text));
  for(const text of [legacy+'1',current.replace(id,id+'1'),id,'引用编号 '+id]) assert.ok(!match.test(text));
  assert.equal(captionBinding(current+'\nX 原帖编号 '+id,url),null);
  assert.equal(captionBinding(current+'\n'+url,url),null);
});
