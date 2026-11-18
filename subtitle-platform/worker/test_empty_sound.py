import tempfile
import unittest
from pathlib import Path
import worker

class EmptySoundTests(unittest.TestCase):
    def test_translation_and_review_continue(self):
        rows = [dict(id=68, text='い', start=0, end=1), dict(id=69, text='です', start=1, end=2)]
        for first, second in [('', ''), ('  ', '伊'), ('伊', '')]:
            def response(value):
                return [dict(id=68, zh=value), dict(id=69, zh='是')]
            translated = worker.merge(rows, response(first))
            reviewed = worker.merge(translated, response(second))
            self.assertEqual([r['zh'] for r in reviewed], ['〔单音，待听校〕', '是'])
            self.assertTrue(reviewed[0]['review'])
            self.assertEqual(worker.quality(reviewed, 2)['cue_count'], 2)
            with tempfile.TemporaryDirectory() as directory:
                worker.export(reviewed, Path(directory))
                self.assertIn('〔单音，待听校〕', (Path(directory)/'Chinese.srt').read_text('utf-8-sig'))

    def test_reject_malformed_and_missing_translation(self):
        for source, reply in [('こんにちは', [{'id':1,'zh':''}]), ('い', []),
                              ('い', [{'id':2,'zh':''}]), ('い', [{'id':1}]),
                              ('い', [{'id':1,'zh':None}]), ('…', [{'id':1,'zh':''}])]:
            with self.subTest(source=source, reply=reply), self.assertRaises(ValueError):
                worker.merge([dict(id=1,text=source)],reply)

if __name__=='__main__':
    unittest.main()
