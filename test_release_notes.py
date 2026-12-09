import json
import unittest
from unittest.mock import patch, AsyncMock, MagicMock
from release_notes import validate, describe, FALLBACK, ROOT, MAX_BYTES

BASE="a"*40
TARGET="b"*40
def raw(**changes):
    return json.dumps(dict(base=BASE,version="V19",changes=["Новые функции"]) | changes).encode()

class NotesTests(unittest.IsolatedAsyncioTestCase):
    def test_strict_notes(self):
        self.assertEqual(validate(raw(),BASE),"🆕 Что нового в V19:\n• Новые функции")
        for value in (raw(base=TARGET),raw(version="main"),raw(changes=[]),
                      raw(changes=["<b>bad"]),raw(changes=["first\nsecond"]),
                      raw(changes=["x"*181]),b"x"*(MAX_BYTES+1),b"bad"):
            with self.assertRaises(ValueError):
                validate(value,BASE)
    def test_candidate_notes_match_schema(self):
        from pathlib import Path
        from release_notes import parse
        raw=(Path(__file__).resolve().parent/"release_notes_data.py").read_bytes()
        base=json.loads(raw)["base"]
        self.assertEqual(parse(raw,base)["base"],base)

    async def test_exact_revision_and_no_redirects(self):
        async def chunks(size):
            yield raw()
        response=MagicMock(status=200)
        response.content.iter_chunked=chunks
        request=MagicMock()
        request.__aenter__=AsyncMock(return_value=response)
        request.__aexit__=AsyncMock(return_value=False)
        session=MagicMock()
        session.get.return_value=request
        context=MagicMock()
        context.__aenter__=AsyncMock(return_value=session)
        context.__aexit__=AsyncMock(return_value=False)
        with patch("release_notes.aiohttp.ClientSession",return_value=context) as factory:
            self.assertIn("Новые функции",await describe(BASE,TARGET))
            session.get.assert_called_once_with(ROOT+TARGET+"/release_notes_data.py",allow_redirects=False)
            self.assertFalse(factory.call_args.kwargs["trust_env"])
            self.assertEqual(await describe(BASE,"../main"),FALLBACK)
            self.assertEqual(session.get.call_count,1)
            response.status=404
            self.assertEqual(await describe(BASE,TARGET),FALLBACK)
