"""Whole-tree guard for retiring unused legacy helpers."""
import ast
import re
import subprocess
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parent

class LegacyDependencies(unittest.TestCase):
    def test_removed_helpers_are_not_referenced(self):
        names=("find_subid_by_email","get_promocode_discount","get_applied_promocode","apply_discount")
        # Scan the exact checked-out revision, including deployment scripts and tests.
        files=subprocess.check_output(["git","ls-files","-z"],cwd=ROOT).decode().split("\0")
        pattern=re.compile(r"\b(?:"+"|".join(names)+r")\b")
        hits=[]
        for name in files:
            path=ROOT/name
            if not name or path.name==Path(__file__).name or path.suffix not in {
                ".py",".sh",".service",".md",".yml",".yaml",".html",".json"
            }:
                continue
            for line_number,line in enumerate(path.read_text(encoding="utf-8").splitlines(),1):
                if pattern.search(line):
                    hits.append(f"{name}:{line_number}: {pattern.search(line).group()}")
        self.assertFalse(hits,"Legacy dependencies remain:\n"+"\n".join(hits))

    def test_compatibility_wrappers_are_retained(self):
        tree=ast.parse((ROOT/"utils/helpers.py").read_text())
        defined={n.name for n in tree.body if isinstance(n,ast.FunctionDef)}
        self.assertTrue({"create_vpn_client","extend_subscription","get_server_link",
                         "get_subscription_details","generate_short_email"}<=defined)
