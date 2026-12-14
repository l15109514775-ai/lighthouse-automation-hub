import pytest
from services.hub.tweet_caption import caption_binding, caption_header


def test_public_caption_and_history_match_one_source():
    post_id = '9000000000000000123'
    url = 'https://x.com/example_handle_b/status/' + post_id
    old = '主播｜原帖中文翻译（非原图） 原帖：' + url
    new = caption_header('主播', url, post_id) + '\n附被引用原帖及主播引推。'
    assert 'http' not in new
    assert caption_binding(new,url)==('source_id','X 原帖编号 '+post_id)
    assert caption_binding(old,url)==('source_url',url)
    assert caption_binding(old+'9',url) is None
    assert caption_binding(new.replace(post_id,post_id+'9'),url) is None
    assert caption_binding(new+'\nX 原帖编号 '+post_id,url) is None
    assert caption_binding(new+'\n'+url,url) is None
    with pytest.raises(ValueError,match='SOURCE_MISMATCH'):
        caption_header('主播',url,post_id+'9')
