import ast
import unittest
from pathlib import Path

class RouteOrder(unittest.TestCase):
    def test_cancel_command_not_advertised_in_customer_form_prompts(self):
        tree=ast.parse(Path("handlers/profile.py").read_text())
        prompts={node.targets[0].id:ast.literal_eval(node.value)
                 for node in tree.body if isinstance(node,ast.Assign)
                 and isinstance(node.targets[0],ast.Name)
                 and node.targets[0].id in ("DEPOSIT_PROMPT","PROMO_PROMPT")}
        self.assertEqual(set(prompts),{"DEPOSIT_PROMPT","PROMO_PROMPT"})
        for value in prompts.values():
            self.assertNotIn("/cancel",value)
            self.assertEqual(value,value.rstrip())

    def test_admin_fallback_is_last(self):
        tree=ast.parse(Path("handlers/admin.py").read_text())
        callbacks=[]
        for node in tree.body:
            if isinstance(node,ast.AsyncFunctionDef):
                for dec in node.decorator_list:
                    if isinstance(dec,ast.Call) and ast.unparse(dec.func)=="router.callback_query":
                        callbacks.append((node.name,len(dec.args),len(dec.keywords)))
        self.assertEqual(callbacks[-1],("unknown_callback_help",0,0))
        source = Path("handlers/admin.py").read_text()
        self.assertLess(source.index("import admin_sync as"), source.index("async def unknown_callback_help"))
        self.assertIn("async def admin_sync_menu", Path("handlers/admin_sync.py").read_text())
        self.assertEqual(sum(not a and not k for _,a,k in callbacks),1)

if __name__=="__main__":
    unittest.main()
