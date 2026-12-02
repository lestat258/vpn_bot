import ast
import unittest
from pathlib import Path

class RouteOrder(unittest.TestCase):
    def test_admin_fallback_is_last(self):
        tree=ast.parse(Path("handlers/admin.py").read_text())
        callbacks=[]
        for node in tree.body:
            if isinstance(node,ast.AsyncFunctionDef):
                for dec in node.decorator_list:
                    if isinstance(dec,ast.Call) and ast.unparse(dec.func)=="router.callback_query":
                        callbacks.append((node.name,len(dec.args),len(dec.keywords)))
        self.assertEqual(callbacks[-1],("unknown_callback_help",0,0))
        self.assertTrue(any(x[0]=="admin_sync_menu" for x in callbacks))
        self.assertEqual(sum(not a and not k for _,a,k in callbacks),1)

if __name__=="__main__":
    unittest.main()
