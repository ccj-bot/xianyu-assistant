"""Run the offline suite without using stored game accounts or server sessions."""
from __future__ import annotations
import datetime as dt
import io
import json
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT))

if __name__=='__main__':
    suite=unittest.defaultTestLoader.discover(str(ROOT/'tests'))
    stream=io.StringIO()
    result=unittest.TextTestRunner(stream=stream,verbosity=1).run(suite)
    report={'checkedAt':dt.datetime.now(dt.timezone.utc).isoformat(),
            'testsRun':result.testsRun,'failures':len(result.failures),
            'errors':len(result.errors),'skipped':len(result.skipped),
            'passed':result.wasSuccessful(),'scope':'offline fixtures only; no stored game accounts',
            'failedTests':[str(test) for test,_ in result.failures+result.errors]}
    (ROOT/'offline_verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    print(stream.getvalue(),end='')
    print(json.dumps(report,ensure_ascii=True))
    raise SystemExit(0 if result.wasSuccessful() else 1)
